from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .channels import BaseChannel, create_channel
from .commands import handle_command, is_admin_user
from .config import BotConfig
from .humanize import (
    MessageDebouncer,
    calc_typing_delay,
    clean_reply_text,
    extract_mood_tag,
    split_reply_segments,
)
from .llm import BaseLLM, build_system_instruction, create_llm
from .memes import MemeManager
from .memory import MemoryStore, format_time_gap
from .memory_extractor import AutoMemoryExtractor
from .models import ChatMessage, IncomingMessage
from .proactive import ProactiveScheduler
from .voice import VoicePipeline

logger = logging.getLogger(__name__)


class BotApp:
    """核心应用编排器：串联通道、防抖、记忆、模型、拟人延迟、表情包与音频合成。"""

    def __init__(
        self,
        config: BotConfig,
        *,
        channel: BaseChannel | None = None,
        llm: BaseLLM | None = None,
        memory: MemoryStore | None = None,
        voice: VoicePipeline | None = None,
        memes: MemeManager | None = None,
    ) -> None:
        self.config = config
        self.channel = channel or create_channel(config)
        self.llm = llm or create_llm(config)
        self.memory = memory or MemoryStore(config.resolve_path(config.db_path))
        self.voice = voice or VoicePipeline(config)
        self.memes = memes or MemeManager(config)
        self.proactive = ProactiveScheduler(config, self.memory, self._send_proactive)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._busy_sessions: set[str] = set()
        self._pending_inbox: dict[str, list[IncomingMessage]] = {}
        self.restart_requested = False
        self.memory_extractor = AutoMemoryExtractor(
            config,
            self.memory,
            self.llm,
            is_busy=lambda sid: sid in self._busy_sessions,
            enabled=config.auto_memory_enabled,
        )
        debounce = 0.0 if self.channel.channel_name == "cli" else config.debounce_seconds
        self.debouncer = MessageDebouncer(debounce, self._process_message)

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    async def on_incoming(self, msg: IncomingMessage) -> None:
        logger.info("[%s] 收到消息 session=%s: %s", msg.channel, msg.session_id, msg.text[:80])
        text = (msg.text or "").strip()
        # 当前会话正在思考/发送时，把新消息合并到待处理收件箱，避免多轮串行排队导致永久滞后 1~2 轮
        if msg.session_id in self._busy_sessions and not text.startswith("/"):
            self._pending_inbox.setdefault(msg.session_id, []).append(msg)
            logger.info("[app] 会话 %s 繁忙中，已合并暂存新消息（当前待合并 %d 条）", msg.session_id, len(self._pending_inbox[msg.session_id]))
            return
        await self.debouncer.submit(msg)

    async def _process_message(self, msg: IncomingMessage) -> None:
        sid = msg.session_id
        async with self._lock_for(sid):
            self._busy_sessions.add(sid)
            try:
                cur: IncomingMessage | None = msg
                while cur is not None:
                    await self._handle_one_turn(cur)
                    pending = self._pending_inbox.pop(sid, [])
                    if not pending:
                        break
                    cur = self.debouncer._merge_batch(pending)
                    logger.info("[app] 立刻跟进处理期间合并的 %d 条最新消息 (session=%s)", len(pending), sid)
            finally:
                self._busy_sessions.discard(sid)

    def _fetch_host_health_sync(self) -> str:
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base) or "http://127.0.0.1:8142"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"{origin}/health", timeout=3.5) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            return f"宿主机网关不可达 ({origin})：{exc}"
        up = int(d.get("uptime_sec") or 0)
        up_txt = f"{up // 3600}h{(up % 3600) // 60}m" if up >= 3600 else f"{up // 60}m{up % 60}s"
        gpu = d.get("gpu") or {}
        gpu_txt = (
            f"{gpu.get('name', 'GPU')} | 显存 {gpu.get('vram_used_mb', 0)/1024:.1f}/{gpu.get('vram_total_mb', 0)/1024:.1f} GB | {gpu.get('temp_c', '?')}°C"
            if gpu
            else "未检测到 NVIDIA GPU 数据"
        )
        sessions = "、".join(d.get("active_sessions") or []) or "待预热"
        return (
            f"宿主机体检（{origin} | 运行 {up_txt}）\n"
            f"- agy 引擎：{'在线' if d.get('agy_ready') else '离线'}（热会话：{sessions}）\n"
            f"- 语音服务：Breeze {'在线' if d.get('breeze_8137') else '休眠/离线'} | RVC {'在线' if d.get('rvc_8141') else '休眠/离线'}\n"
            f"- 宿主机看门狗：{'守护中' if d.get('watchdog_alive') else '未运行'}\n"
            f"- 显卡状态：{gpu_txt}"
        )

    async def _handle_one_turn(self, msg: IncomingMessage) -> None:
        cmd_low = msg.text.strip().lower()
        is_admin = is_admin_user(
            self.config, sender_name=msg.sender_name, sender_id=msg.sender_id, is_group=msg.is_group
        )
        if cmd_low in {"/ping", "/host"} or cmd_low == "/update" or cmd_low.startswith("/update "):
            if not is_admin:
                await self.channel.send_text(msg.session_id, "哼，你谁啊也敢动本小姐的后台开关？一边玩去！💢")
                return
        if cmd_low == "/ping":
            excuse = self.proactive.pick_excuse(self.proactive.load_settings())
            await self._send_proactive_unlocked(msg.session_id, msg.sender_name, msg.is_group, excuse)
            return
        if cmd_low == "/host":
            report = await asyncio.to_thread(self._fetch_host_health_sync)
            await self.channel.send_text(msg.session_id, report)
            return
        if cmd_low == "/update" or cmd_low.startswith("/update "):
            from .sync_client import derive_gateway_origin, sync_from_gateway

            force = "force" in cmd_low.split()[1:]
            origin = derive_gateway_origin(self.config.openai_api_base)
            ok, updated, summary = await asyncio.to_thread(sync_from_gateway, self.config.root_dir, origin)
            if not ok:
                await self.channel.send_text(msg.session_id, f"同步跳过：{summary}")
                return
            if not updated and not force:
                await self.channel.send_text(msg.session_id, "已经是最新版本啦，无需重启~（发 `/update force` 可强制重启）")
                return
            await self.channel.send_text(
                msg.session_id,
                f"已从宿主机增量同步 {len(updated)} 个文件，正在自动重启生效~" if updated else "正在强制重启刷新~",
            )
            self.restart_requested = True
            asyncio.create_task(self.stop())
            return

        cmd_reply = handle_command(
            session_id=msg.session_id,
            text=msg.text,
            config=self.config,
            memory=self.memory,
            voice=self.voice,
            provider_name=self.llm.provider_name,
            channel_name=self.channel.channel_name,
            llm=self.llm,
            memes=self.memes,
            proactive=self.proactive,
            memory_extractor=self.memory_extractor,
            sender_name=msg.sender_name,
            sender_id=msg.sender_id,
            is_group=msg.is_group,
        )
        if cmd_reply is not None:
            await self.channel.send_text(msg.session_id, cmd_reply)
            return

        self.memory.touch_user_activity(
            msg.session_id, is_group=msg.is_group, sender_name=msg.sender_name
        )

        user_text = msg.text
        if msg.quoted_text:
            user_text = f"[引用:{msg.quoted_text}]\n{user_text}"
        stored_user_text = (
            f"[群友 {msg.sender_name}]: {user_text}"
            if msg.is_group and msg.sender_name
            else user_text
        )

        raw_history = self.memory.get_recent_messages(
            msg.session_id, max_turns=self.config.max_history_turns
        )
        now_ts = time.time()
        history: list[ChatMessage] = []
        prev_ts = 0.0
        for hmsg in raw_history:
            gap = format_time_gap(prev_ts, hmsg.created_at) if prev_ts > 0 else ""
            content_with_gap = f"[隔了{gap}后] {hmsg.content}" if gap else hmsg.content
            history.append(ChatMessage(role=hmsg.role, content=content_with_gap, created_at=hmsg.created_at))
            if hmsg.created_at > 0:
                prev_ts = hmsg.created_at
        last_gap_hint = format_time_gap(prev_ts, now_ts) if prev_ts > 0 else ""

        rel_subject = msg.sender_name or msg.session_id
        rel_hint = self.memory.format_relationship_hint(msg.session_id, rel_subject)
        memories = self.memory.recall_memories(
            msg.session_id,
            user_text,
            sender_name=msg.sender_name,
            is_group=msg.is_group,
        )
        system_prompt = build_system_instruction(
            self.config.load_persona(),
            memories,
            sender_name=msg.sender_name,
            is_group=msg.is_group,
            extra_hint=self.memes.build_prompt_hint(msg.session_id),
            ambient_context=msg.ambient_context,
            last_gap_hint=last_gap_hint,
            relationship_hint=rel_hint,
        )
        current = ChatMessage(
            role="user",
            content=stored_user_text,
            image_paths=msg.image_paths,
            audio_paths=msg.audio_paths,
            created_at=now_ts,
            session_id=msg.session_id,
        )

        start_seq = self.channel.group_message_seq(msg.session_id) if msg.is_group else 0
        await self.channel.send_typing(msg.session_id, True)
        try:
            result = await self.llm.generate(
                system_prompt=system_prompt,
                history=history,
                user_message=current,
            )
        except Exception as exc:
            logger.error("[app] 生成回复失败 (session=%s): %s", msg.session_id, exc)
            if not msg.is_group:
                await self.channel.send_text(
                    msg.session_id,
                    "嘶，刚才网有点卡没收到，再说一遍？",
                )
            return
        finally:
            await self.channel.send_typing(msg.session_id, False)

        mood = extract_mood_tag(result.text)
        cleaned = clean_reply_text(result.text)
        if not cleaned:
            return

        logger.info("[%s/%s] 回复 (%d字): %s", result.provider, result.model, len(cleaned), cleaned[:80])
        group_scrolled = msg.is_group and (
            self.channel.group_message_seq(msg.session_id) > start_seq
            or bool(self._pending_inbox.get(msg.session_id))
        )
        await self._deliver_reply(
            msg.session_id,
            user_text,
            result.text,
            cleaned,
            mood,
            user_sent_audio=bool(msg.audio_paths),
            quote_target=(msg.text if group_scrolled else ""),
        )
        self.memory.add_message(msg.session_id, "user", stored_user_text)
        self.memory.add_message(msg.session_id, "assistant", cleaned)
        self.memory.update_relationship_state(
            msg.session_id, rel_subject, user_text=msg.text, reply_mood=mood
        )
        self.memory_extractor.record_turn(
            msg.session_id, is_group=msg.is_group, sender_name=msg.sender_name
        )

    async def _deliver_reply(
        self,
        session_id: str,
        user_text: str,
        raw_reply: str,
        reply_text: str,
        mood: str | None,
        *,
        user_sent_audio: bool = False,
        quote_target: str = "",
    ) -> None:
        vconf = self.config.load_voice_config()
        send_text_with_voice = bool(vconf.get("send_text_with_voice", True))
        synth_kwargs: dict[str, object] = {
            "session_id": session_id,
            "user_text": user_text,
            "reply_text": reply_text,
            "mood_tag": mood,
        }
        if user_sent_audio:
            synth_kwargs["user_sent_audio"] = True
        voice_task = asyncio.create_task(self.voice.synthesize(**synth_kwargs))
        meme_path = self.memes.pick_meme(
            session_id=session_id,
            raw_reply=raw_reply,
            user_text=user_text,
            reply_text=reply_text,
            mood_tag=mood,
        )

        has_newer = bool(self._pending_inbox.get(session_id))
        audio_path: Path | None = None
        should_send_text = True
        voice_sent = False
        if not send_text_with_voice:
            # 若用户在等回复期间又发了新消息且语音还没合成完，立刻改发文字不拖慢下一轮追赶
            if has_newer and not voice_task.done():
                voice_task.cancel()
            else:
                audio_path = await voice_task
                if audio_path is not None:
                    voice_sent = await self.channel.send_voice(session_id, audio_path)
                    should_send_text = not voice_sent

        if should_send_text:
            segments = (
                split_reply_segments(reply_text, self.config.split_max_segments)
                if self.config.split_reply and self.channel.channel_name != "cli"
                else [reply_text]
            )
            for idx, seg in enumerate(segments):
                if idx > 0 and self.channel.channel_name != "cli" and not self._pending_inbox.get(session_id):
                    delay = calc_typing_delay(
                        seg, self.config.min_reply_delay, self.config.max_reply_delay
                    )
                    await asyncio.sleep(delay)
                if idx == 0 and quote_target:
                    await self.channel.send_quoted_text(session_id, seg, quote_target)
                else:
                    await self.channel.send_text(session_id, seg)

        if meme_path is not None:
            if self.channel.channel_name != "cli" and not self._pending_inbox.get(session_id):
                await asyncio.sleep(0.45)
            await self.channel.send_image(session_id, meme_path)

        if send_text_with_voice:
            audio_path = await voice_task
            if audio_path is not None:
                voice_sent = await self.channel.send_voice(session_id, audio_path)
        if audio_path is not None and not voice_sent:
            logger.info("[voice] 当前通道不支持发语音，音频已保存至 %s", audio_path)

    async def _send_proactive(
        self, session_id: str, sender_name: str, is_group: bool, excuse: str
    ) -> None:
        async with self._lock_for(session_id):
            await self._send_proactive_unlocked(session_id, sender_name, is_group, excuse)

    async def _send_proactive_unlocked(
        self, session_id: str, sender_name: str, is_group: bool, excuse: str
    ) -> None:
        history = self.memory.get_recent_messages(
            session_id, max_turns=min(8, self.config.max_history_turns)
        )
        rel_subject = sender_name or session_id
        memories = self.memory.recall_memories(
            session_id, excuse, limit=8, sender_name=sender_name, is_group=is_group
        )
        rel_hint = self.memory.format_relationship_hint(session_id, rel_subject)
        system_prompt = build_system_instruction(
            self.config.load_persona(),
            memories,
            sender_name=sender_name,
            is_group=is_group,
            extra_hint=self.memes.build_prompt_hint(session_id),
            relationship_hint=rel_hint,
        )
        trigger_prompt = (
            f"（系统触发：距离用户上次发消息已经过了一段时间。请优先结合你对这位用户的已知记忆池和当前真实时间点，"
            f"自然地找个傲娇蹩脚借口主动发 1~2 句简短微信搭话；若记忆池暂无可聊的近事，再参考「{excuse}」。绝对不要承认自己在等对方或粘人。）"
        )
        result = await self.llm.generate(
            system_prompt=system_prompt,
            history=history,
            user_message=ChatMessage(role="user", content=trigger_prompt, session_id=session_id),
        )
        mood = extract_mood_tag(result.text)
        cleaned = clean_reply_text(result.text)
        if not cleaned:
            return
        logger.info("[proactive] 主动搭话 session=%s: %s", session_id, cleaned[:80])
        await self._deliver_reply(session_id, "", result.text, cleaned, mood)
        self.memory.add_message(session_id, "assistant", cleaned)

    async def run(self) -> None:
        if self.channel.channel_name != "cli":
            self.proactive.start()
        await self.channel.start(self.on_incoming)

    async def stop(self) -> None:
        await self.memory_extractor.stop()
        await self.proactive.stop()
        await self.debouncer.cancel_all()
        await self.channel.stop()
        await self.llm.close()
