from __future__ import annotations

import asyncio
import datetime
import logging
import os
import random
import sys
import time
from pathlib import Path

from .channels import BaseChannel, create_channel
from .commands import handle_command, is_admin_user
from .config import BotConfig
from .humanize import (
    GroupRateLimiter,
    MessageDebouncer,
    calc_typing_delay,
    clean_reply_text,
    extract_mood_tag,
    maybe_inject_typo,
    split_reply_segments,
)
from .llm import BaseLLM, build_system_instruction, create_llm
from .llm.agy_cli import needs_image_gen
from .llm.base import is_deep_night
from .link_preview import extract_first_url, fetch_link_preview_sync
from .memes import MemeManager, should_send_sticker_only
from .memory import MemoryStore, format_time_gap
from .memory_extractor import AutoMemoryExtractor
from .models import ChatMessage, IncomingMessage
from .proactive import ProactiveScheduler
from .reminders import ReminderScheduler, parse_reminder_request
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
        self.reminders = ReminderScheduler(self.memory, self._send_reminder_due)
        self.rate_limiter = GroupRateLimiter(
            config.group_rate_limit, config.group_rate_window, config.group_rate_cooldown
        )
        self.channel.set_group_logger(self.memory.add_group_log)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._busy_sessions: set[str] = set()
        self._pending_inbox: dict[str, list[IncomingMessage]] = {}
        self.restart_requested = False
        self.hard_exit_on_restart = False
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

    def _call_host_control_sync(self, action: str) -> str:
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base) or "http://127.0.0.1:8142"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"{origin}/host/control",
            data=json.dumps({"action": action}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(req, timeout=5.0) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="replace"))
            return str(d.get("message") or "已执行")
        except Exception as exc:
            return f"远程控制宿主机失败 ({origin})：{exc}"

    async def _handle_summary(self, msg: IncomingMessage, count: int = 60) -> None:
        logs = self.memory.get_group_log(msg.session_id, limit=count)
        if not logs:
            recent = self.memory.get_recent_messages(msg.session_id, max_turns=15)
            if not recent:
                await self.channel.send_text(msg.session_id, "这儿安静得连只蚊子都没有，没啥可总结的 -_-")
                return
            lines = [f"{'用户' if m.role == 'user' else '氢基米'}：{m.content}" for m in recent]
        else:
            lines = [f"[{datetime.datetime.fromtimestamp(r['created_at']).strftime('%H:%M')}] {r['sender_name']}: {r['content']}" for r in logs]
        sys_p = (
            "[UTILITY_TASK]\n你是傲娇猫耳大小姐氢基米，请用简短毒舌、吃瓜有趣的口吻把下面的群聊记录总结成 3~5 条要点（每条不超过 28 字，带序号，不要客服腔）。"
        )
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(role="user", content="\n".join(lines[-80:])),
            )
            cleaned = clean_reply_text(res.text)
            if cleaned:
                await self.channel.send_text(msg.session_id, cleaned)
        except Exception as exc:
            logger.warning("[summary] 总结失败: %s", exc)
            await self.channel.send_text(msg.session_id, "刚才吃瓜笔记卡壳了，过两秒再让我总结一遍？")

    async def _handle_remind_cmd(self, msg: IncomingMessage, arg: str) -> None:
        low = arg.strip().lower()
        if not low or low in {"list", "列表"}:
            items = self.memory.list_reminders(msg.session_id)
            if not items:
                await self.channel.send_text(msg.session_id, "目前没有待触发的提醒，直接说「20分钟后叫我拿外卖」就能设！")
                return
            lines = [
                f"{it['id']}. {datetime.datetime.fromtimestamp(it['fire_at']).strftime('%m-%d %H:%M')} — {it['content']}"
                for it in items
            ]
            await self.channel.send_text(msg.session_id, "待触发提醒：\n" + "\n".join(lines))
            return
        if low.startswith("del ") or low.startswith("删"):
            num = "".join(ch for ch in low.split(maxsplit=1)[-1] if ch.isdigit())
            if num and self.memory.delete_reminder(msg.session_id, int(num)):
                await self.channel.send_text(msg.session_id, f"好啦，已取消第 {num} 号提醒。")
            else:
                await self.channel.send_text(msg.session_id, "没找到这条提醒（先发 `/remind list` 看编号）。")
            return
        parsed = parse_reminder_request(f"提醒我 {arg}")
        if not parsed:
            await self.channel.send_text(msg.session_id, "没听懂时间，试试：`/remind 20分钟后 拿外卖` 或直接说「明早8点半叫我起床」。")
            return
        fire_ts, body, readable = parsed
        rid = self.memory.add_reminder(msg.session_id, msg.sender_name, msg.is_group, body, fire_ts)
        await self.channel.send_text(msg.session_id, f"行吧，本小姐记下了（#{rid}）：{readable} 准时叫你「{body}」！")

    async def _handle_one_turn(self, msg: IncomingMessage) -> None:
        cmd_low = msg.text.strip().lower()
        is_admin = is_admin_user(
            self.config, sender_name=msg.sender_name, sender_id=msg.sender_id, is_group=msg.is_group
        )
        if cmd_low == "/ping" or cmd_low == "/host" or cmd_low.startswith("/host ") or cmd_low == "/update" or cmd_low.startswith("/update "):
            if not is_admin:
                await self.channel.send_text(msg.session_id, "哼，你谁啊也敢动本小姐的后台开关？一边玩去！💢")
                return
        if cmd_low == "/ping":
            excuse = self.proactive.pick_excuse(self.proactive.load_settings())
            await self._send_proactive_unlocked(msg.session_id, msg.sender_name, msg.is_group, excuse)
            return
        if cmd_low == "/host" or cmd_low.startswith("/host "):
            sub = cmd_low[5:].strip()
            if not sub or sub == "status":
                report = await asyncio.to_thread(self._fetch_host_health_sync)
                await self.channel.send_text(msg.session_id, report)
                return
            action_map = {"restart": "restart", "audio on": "audio_on", "audio off": "audio_off", "audio auto": "audio_auto"}
            act = action_map.get(sub)
            if not act:
                await self.channel.send_text(msg.session_id, "用法：/host | /host restart | /host audio on|off|auto")
                return
            reply = await asyncio.to_thread(self._call_host_control_sync, act)
            if act == "audio_on":
                self.voice.set_quiet_bypass(7200)
            elif act in {"audio_off", "audio_auto"}:
                self.voice.set_quiet_bypass(0)
            await self.channel.send_text(msg.session_id, reply)
            return
        if cmd_low == "/summary" or cmd_low.startswith("/summary "):
            arg = cmd_low[8:].strip()
            cnt = int(arg) if arg.isdigit() else 60
            await self._handle_summary(msg, count=cnt)
            return
        if cmd_low == "/remind" or cmd_low.startswith("/remind "):
            await self._handle_remind_cmd(msg, msg.text.strip()[7:].strip())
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
            try:
                import json

                flag = self.config.resolve_path("data/update_notify.json")
                flag.parent.mkdir(parents=True, exist_ok=True)
                flag.write_text(
                    json.dumps({"session_id": msg.session_id, "ts": time.time()}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass
            await asyncio.sleep(0.6)
            self.restart_requested = True
            logger.info("[update] 同步完成，立即退出 (exit=42) 交由看门狗重启新版本...")
            if self.hard_exit_on_restart:
                logging.shutdown()
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                except Exception:
                    pass
                os._exit(42)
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

        # 群聊防恶意刷屏限流（管理员与私聊豁免）
        if msg.is_group and not is_admin:
            verdict = self.rate_limiter.check(msg.session_id, msg.sender_id or msg.sender_name)
            if verdict == "drop":
                logger.info("[ratelimit] 群友 %s 冷却中，静默忽略刷屏", msg.sender_name)
                return
            if verdict == "warn":
                await self.channel.send_text(msg.session_id, f"{msg.sender_name} 刷刷刷手抽筋了？本小姐歇会儿不理你了 -_-")
                return

        # 自然语言吃瓜总结触发
        if any(p in msg.text for p in ("刚才群里聊啥了", "总结一下群聊", "群里有什么瓜", "群里刚才聊什么")):
            await self._handle_summary(msg, count=60)
            return

        # 自然语言定时提醒触发（如 "20分钟后提醒我拿外卖" / "明早8点半叫我起床"）
        rem_parsed = parse_reminder_request(msg.text)
        if rem_parsed is not None:
            fire_ts, body, readable = rem_parsed
            rid = self.memory.add_reminder(msg.session_id, msg.sender_name, msg.is_group, body, fire_ts)
            await self.channel.send_text(
                msg.session_id,
                f"真拿你没办法，记下了（#{rid}）：{readable} 准时喊你「{body}」，到时候别放本小姐鸽子！",
            )
            return

        if msg.channel != "cli":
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
        # 按需生图配额守卫（走 Antigravity Ultra 内置 generate_image，限每日配额防滥用）
        safe_raw_text = (msg.text or "").replace("[ALLOW_IMAGE_GEN]", "").replace("[allow_image_gen]", "")
        llm_user_content = stored_user_text.replace("[ALLOW_IMAGE_GEN]", "").replace("[allow_image_gen]", "")
        # 自动读取视频/分享卡片/网页链接的标题、UP主与简介（纯后台抓取，不点微信窗口）
        shared_url = extract_first_url(user_text)
        if shared_url:
            proxy = self.config.https_proxy or self.config.http_proxy
            preview = await asyncio.to_thread(
                fetch_link_preview_sync, shared_url, timeout=4.5, proxy=proxy
            )
            if preview:
                logger.info("[link] 已抓取分享视频/链接简介 (%s): %s", shared_url[:50], preview.splitlines()[0][:60])
                llm_user_content = f"{llm_user_content}\n[自动读取的视频/链接详情]\n{preview}"
        image_gen_requested = needs_image_gen(safe_raw_text)
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        if image_gen_requested:
            used_today = self.memory.get_daily_quota_used(msg.session_id, "image_gen", today_str)
            limit_today = self.config.image_gen_daily_limit
            if limit_today <= 0 or (not is_admin and used_today >= limit_today):
                await self.channel.send_text(
                    msg.session_id,
                    f"哼，今天本小姐已经画/拍满 {limit_today} 张啦，额度金贵着呢，明天再说！",
                )
                return
            llm_user_content = f"{llm_user_content}\n[ALLOW_IMAGE_GEN]"

        current = ChatMessage(
            role="user",
            content=llm_user_content,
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

        gen_images = [Path(str(p)) for p in ((result.raw_meta or {}).get("generated_images") or []) if Path(str(p)).is_file()]
        if gen_images:
            self.memory.increment_daily_quota(msg.session_id, "image_gen", today_str)

        logger.info("[%s/%s] 回复 (%d字, 生图=%d): %s", result.provider, result.model, len(cleaned), len(gen_images), cleaned[:80])
        group_scrolled = msg.is_group and (
            self.channel.group_message_seq(msg.session_id) > start_seq
            or bool(self._pending_inbox.get(msg.session_id))
        )
        delivered_record = await self._deliver_reply(
            msg.session_id,
            user_text,
            result.text,
            cleaned,
            mood,
            user_sent_audio=bool(msg.audio_paths),
            quote_target=(msg.text if group_scrolled else ""),
            extra_images=gen_images,
        )
        self.memory.add_message(msg.session_id, "user", stored_user_text)
        self.memory.add_message(msg.session_id, "assistant", delivered_record)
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
        extra_images: list[Path] | None = None,
        allow_casual_quirks: bool = True,
    ) -> str:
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
        sleepy = is_deep_night()
        effective_mood = mood or ("lazy" if sleepy else None)
        meme_path = (
            None
            if extra_images
            else self.memes.pick_meme(
                session_id=session_id,
                raw_reply=raw_reply,
                user_text=user_text,
                reply_text=reply_text,
                mood_tag=effective_mood,
            )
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

        # 斗图或极短调侃时小概率「只甩一张表情包不打字」（到点提醒等严肃场景禁用）
        sticker_only = False
        if (
            allow_casual_quirks
            and should_send_text
            and meme_path is not None
            and not extra_images
            and self.channel.channel_name != "cli"
            and should_send_sticker_only(user_text, self.memes.load_settings())
        ):
            should_send_text = False
            sticker_only = True
            logger.info("[meme] 触发克制发言：本轮仅回发透明表情包 %s", meme_path.name)

        if should_send_text:
            segments = (
                split_reply_segments(reply_text, self.config.split_max_segments)
                if self.config.split_reply and self.channel.channel_name != "cli"
                else [reply_text]
            )
            delay_scale = 1.7 if sleepy else 1.0
            typo_fix: str | None = None
            if (
                allow_casual_quirks
                and self.channel.channel_name != "cli"
                and not has_newer
                and not extra_images
                and segments
            ):
                slipped, typo_fix = maybe_inject_typo(segments[-1], prob=0.04)
                segments[-1] = slipped
            for idx, seg in enumerate(segments):
                if idx > 0 and self.channel.channel_name != "cli" and not self._pending_inbox.get(session_id):
                    delay = calc_typing_delay(
                        seg, self.config.min_reply_delay * delay_scale, self.config.max_reply_delay * delay_scale
                    )
                    await asyncio.sleep(delay)
                if idx == 0 and quote_target:
                    await self.channel.send_quoted_text(session_id, seg, quote_target)
                else:
                    await self.channel.send_text(session_id, seg)
            if typo_fix and not self._pending_inbox.get(session_id):
                await asyncio.sleep(random.uniform(0.8, 1.4))
                await self.channel.send_text(session_id, typo_fix)

        for g_img in extra_images or []:
            if self.channel.channel_name != "cli":
                await asyncio.sleep(0.35)
            await self.channel.send_image(session_id, g_img)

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
        return "[发送了一个表情包]" if sticker_only else reply_text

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

    async def _send_reminder_due(self, item: dict) -> None:
        sid = str(item["session_id"])
        sender = str(item.get("sender_name") or "")
        is_group = bool(item.get("is_group"))
        content = str(item.get("content") or "时间到了")
        prefix = f"@{sender} " if (is_group and sender) else ""
        text = f"{prefix}喂！到点了，快去「{content}」！本小姐可不会喊你第二遍啊！💢"
        async with self._lock_for(sid):
            await self._deliver_reply(sid, content, text, text, "angry", allow_casual_quirks=False)
            self.memory.add_message(sid, "assistant", text)

    async def _notify_post_update(self) -> None:
        import json

        flag = self.config.resolve_path("data/update_notify.json")
        if not flag.is_file():
            return
        try:
            data = json.loads(flag.read_text(encoding="utf-8"))
        except Exception:
            flag.unlink(missing_ok=True)
            return
        flag.unlink(missing_ok=True)
        sid = str(data.get("session_id") or "").strip()
        ts = float(data.get("ts") or 0.0)
        if not sid or (time.time() - ts) > 180:
            return
        # 等待微信桌面驱动连接就绪后再发报平安回执，避免启动稍慢时丢回执
        for _ in range(30):
            if getattr(self.channel, "_wx", True) is not None:
                break
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.2)
        try:
            await self.channel.send_text(sid, "哼，热更新重启完毕，本小姐醒过来啦~")
        except Exception as exc:
            logger.debug("[update] 重启完成回执发送失败: %s", exc)

    async def run(self) -> None:
        if self.channel.channel_name != "cli":
            self.proactive.start()
            self.reminders.start()
            asyncio.create_task(self._notify_post_update())
        await self.channel.start(self.on_incoming)

    async def stop(self) -> None:
        await self.reminders.stop()
        await self.memory_extractor.stop()
        await self.proactive.stop()
        await self.debouncer.cancel_all()
        await self.channel.stop()
        await self.llm.close()
