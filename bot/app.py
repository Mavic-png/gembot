from __future__ import annotations

import asyncio
import datetime
import logging
import os
import random
import re
import sys
import time
from pathlib import Path

from .bili_kb import (
    build_kb_distill_prompt,
    delete_bili_kb_entry,
    format_bili_kb_prompt_hint,
    load_bili_kb,
    load_bili_kb_raw,
    merge_bili_kb_items,
    parse_kb_distill_json,
    save_bili_kb_entry,
    search_bili_videos_sync,
)
from .bili_surf import (
    BiliSurfScheduler,
    format_surf_prompt_hint,
    learn_from_bili_share,
    load_sent_bvids,
    pick_best_target_member,
    pick_bili_recommendations,
    pick_unshared_bili_video,
    record_sent_bvid,
    render_bili_card_image,
)
from .channels import BaseChannel, create_channel
from .commands import handle_command, is_admin_user
from .config import BotConfig
from .daily_brief import DailyBriefScheduler, fetch_weather_sync
from .daily_life import format_daily_life_prompt_hint, maybe_generate_llm_daily_life
from .hot_surf import pick_rich_hot_gossip
from .life_cards import (
    render_code_terminal_card,
    render_gossip_card,
    render_life_note_card,
    render_music_share_card,
    render_val_match_card,
)
from .humanize import (
    GroupRateLimiter,
    MessageDebouncer,
    extract_user_mood_tag,
    build_style_variety_hint,
    calc_shortcut_delay,
    calc_typing_delay,
    clean_reply_text,
    extract_bili_tag,
    extract_mood_tag,
    extract_sing_tag,
    is_no_reply,
    maybe_inject_typo,
    split_media_comment_segments,
    split_reply_segments,
)
from .llm import BaseLLM, build_system_instruction, create_llm
from .llm.agy_cli import needs_detailed_reply, needs_image_gen
from .llm.base import is_deep_night
from .link_preview import extract_first_url, fetch_link_preview_sync, fetch_tldr_source_sync
from .meme_maker import make_auto_reaction_meme, make_captioned_meme
from .memes import MemeManager, should_send_sticker_only
from .memory import MemoryStore, format_time_gap
from .memory_extractor import AutoMemoryExtractor
from .models import ChatMessage, IncomingMessage
from .proactive import ProactiveScheduler
from .reminders import ReminderScheduler, format_natural_time, parse_reminder_request
from .soul import SoulEngine
from .voice import VoicePipeline
from .voice.sing import parse_sing_request

logger = logging.getLogger(__name__)
_HOF_CUES = ("入典", "记入史册", "留个底", "载入史册", "收录语录", "钉在耻辱柱")
_TLDR_CUES = ("太长不看", "帮我总结", "总结一下这个", "省流")
_TEACH_SLANG_RE = re.compile(
    r"(?:记住(?:以后)?(?:群里)?(?:说的?|叫的?)|黑话[：:\s]+|记住[「“\"])"
    r"[「“\"']?([^「」“”\"'\s，,。：:]{1,16})[」”\"']?\s*(?:就是|指的是?|意思是|代表|=|＝)\s*(.+)"
)
_CAPTION_RE = re.compile(r"(?:帮我)?(?:给(?:这张图|图片|它))?(?:配字|做成表情包|加字)[：:\s]+(.+)")
_BILI_CUES = ("刷下b站", "刷一下b站", "去刷b站", "去刷下b站", "b站有啥好看", "b站今天有啥", "b站有什么好看", "刷b站看看", "推个b站")
_BILI_LEARN_RE = re.compile(
    r"(?:(?:去|帮我去?|麻烦去?)[bB]站(?:搜|查)(?!了|过)(?:一下|下)?[：:\s]*|记住(?:这个)?[bB]站(?:梗|角色)?[：:\s]*)"
    r"[「“\"']?([^\s，,。！？!?\n「」“”\"']{2,24})[」”\"']?"
    r"|(?:去?[bB]站)?(?:查|搜|学)(?!了|过)(?:一下|下)?[「“\"']?([^\s，,。！？!?\n「」“”\"']{2,20})[」”\"']?(?:是什么梗|的梗|长什么样|长啥样)"
)
_BILI_LEARN_TAIL_RE = re.compile(r"(?:是什么梗|是谁|长什么样|长啥样|的梗|记住|记一下|学一下|吧|呀|哦)+$")
_IMG_LEARN_RE = re.compile(
    r"记住(?:这个|这张|图里|她|他|它){1,2}(?:就是|是|叫)[「“\"']?([^\s，,。！？!?\n「」“”\"']{2,18})[」”\"']?"
)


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
        self.soul = SoulEngine(config, self.memory)
        self.voice = voice or VoicePipeline(config)
        self.memes = memes or MemeManager(config)
        self.proactive = ProactiveScheduler(
            config,
            self.memory,
            self._send_proactive,
            on_daily_life_refresh=self._refresh_llm_daily_life,
        )
        self.reminders = ReminderScheduler(self.memory, self._send_reminder_due)
        self.daily_brief = DailyBriefScheduler(
            config,
            self.memory,
            on_newspaper=self._send_daily_newspaper,
            on_weather=self._send_morning_weather,
            on_subscription=self._send_subscription_update,
        )
        self.bili_surf_group: bool = True
        self.bili_surf_dm: bool = True
        self.bili_auto_share: bool = True
        self.bili_share_daily_limit: int = 2
        self.bili_share_target: str = ""
        self.bili_share_at: str = ""
        self._last_auto_meme_ts: dict[str, float] = {}
        self._seen_proactive_mtime: float = 0.0
        self._seen_proactive_test_token: int | None = None
        self.user_remarks: dict[str, str] = {}
        self.user_profiles: dict[str, dict] = {}
        self.group_remarks: dict[str, str] = {}
        self.group_notes: dict[str, str] = {}
        self.bili_surf = BiliSurfScheduler(
            config.root_dir,
            proxy=config.https_proxy or config.http_proxy,
            memory=self.memory,
            on_auto_share=self._send_bili_auto_share,
            get_share_config=lambda: {
                "enabled": self.bili_auto_share,
                "daily_limit": self.bili_share_daily_limit,
            },
            is_chat_busy=self._is_bili_share_target_busy,
        )
        self.rate_limiter = GroupRateLimiter(
            config.group_rate_limit, config.group_rate_window, config.group_rate_cooldown
        )
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._busy_sessions: set[str] = set()
        self._pending_inbox: dict[str, list[IncomingMessage]] = {}
        self._last_chat_image: dict[str, Path] = {}
        self._last_chat_raw_media: dict[str, Path] = {}
        self.restart_requested = False
        self.hard_exit_on_restart = False
        self._group_sync_task: asyncio.Task | None = None
        self._last_group_sync_sig: str = ""
        self._last_group_updated_at: int = -1
        self._seen_sync_token: int | None = None
        self._seen_bili_share_token: int | None = None
        self._seen_rel_rebuild_token: int | None = None
        self._last_bili_kb_ts: float = 0.0
        self._bili_share_lock = asyncio.Lock()
        self._sing_lock = asyncio.Lock()
        self._rel_rebuild_lock = asyncio.Lock()
        self._rel_sync_lock = __import__("threading").Lock()
        self.memory_extractor = AutoMemoryExtractor(
            config,
            self.memory,
            self.llm,
            is_busy=lambda sid: sid in self._busy_sessions,
            on_profiles_updated=self._schedule_relationships_sync,
            get_owner_bio=self._get_owner_bio,
            enabled=config.auto_memory_enabled,
        )
        self.channel.set_group_logger(self._on_group_log_message)
        debounce = 0.0 if self.channel.channel_name == "cli" else config.debounce_seconds
        self.debouncer = MessageDebouncer(debounce, self._process_message)

    def _has_host_gateway(self) -> bool:
        from .sync_client import derive_gateway_origin

        return bool(derive_gateway_origin(self.config.openai_api_base))

    def _on_group_log_message(self, session_id: str, sender_name: str, content: str) -> None:
        """记录全量群聊吃瓜日志，并异步触发静默窥屏自动提炼群友档案。"""
        self.memory.add_group_log(session_id, sender_name, content)
        self.memory_extractor.record_ambient_message(session_id, sender_name, content)
        if self.channel.channel_name not in {"cli", "fake"} and session_id:
            self.memory.touch_user_activity(session_id, is_group=True, sender_name=sender_name)

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _can_human_delay(self) -> bool:
        return self.channel.channel_name not in {"cli", "fake"} and self.config.max_reply_delay > 0

    async def _interruptible_sleep(self, session_id: str, seconds: float) -> None:
        """可被同会话新消息打断的拟人等待，避免正在等发消息时滞后追赶。"""
        rem = max(0.0, float(seconds))
        while rem > 0.0 and not self._pending_inbox.get(session_id):
            step = min(0.25, rem)
            await asyncio.sleep(step)
            rem -= step

    async def _send_human_text(self, session_id: str, text: str) -> None:
        """规则直出快捷回复专用：模拟看消息 + 打字间隔后再发，避免 0.1 秒瞬发露馅。"""
        if self._can_human_delay():
            delay = calc_shortcut_delay(text, self.config.min_reply_delay, self.config.max_reply_delay)
            if is_deep_night():
                delay *= 1.35
            await self._interruptible_sleep(session_id, delay)
        await self.channel.send_text(session_id, text)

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

    def _call_host_sing_sync(
        self, query: str, pitch: int | None = None, timbre: str = "", mix_mode: str = ""
    ) -> tuple[bool, bytes, dict, str]:
        import json
        import urllib.error
        import urllib.parse
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base) or "http://127.0.0.1:8142"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        payload: dict = {"query": query}
        if pitch is not None:
            payload["pitch"] = int(pitch)
        if timbre:
            payload["timbre"] = timbre
        if mix_mode:
            payload["mix_mode"] = mix_mode
        req = urllib.request.Request(
            f"{origin}/sing",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(req, timeout=95.0) as resp:
                wav = resp.read()
                meta = {
                    "title": urllib.parse.unquote(resp.headers.get("X-Sing-Title", "") or query),
                    "query": urllib.parse.unquote(resp.headers.get("X-Sing-Query", "") or query),
                    "source": urllib.parse.unquote(resp.headers.get("X-Sing-Source", "")),
                    "duration": resp.headers.get("X-Sing-Duration", ""),
                    "timbre": urllib.parse.unquote(resp.headers.get("X-Sing-Timbre", "")),
                    "format": (
                        resp.headers.get("X-Sing-Format")
                        or ("mp4" if "video/mp4" in (resp.headers.get("Content-Type") or "").lower() else "wav")
                    ).strip().lower(),
                }
                return True, wav, meta, ""
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                err_d = json.loads(body)
                if err_d.get("code") == "rvc_offline":
                    return False, b"", {}, "rvc_offline"
                detail = str(err_d.get("message") or body[:160])
                return False, b"", {}, f"http_{exc.code}: {detail}"
            except Exception:
                return False, b"", {}, f"http_{exc.code}: {body[:160] or exc}"
        except Exception as exc:
            return False, b"", {}, str(exc)

    async def _handle_sing_request(
        self,
        msg: IncomingMessage,
        req: dict,
        *,
        is_admin: bool,
        warmup_text: str | None = None,
        warmup_already_sent: bool = False,
    ) -> bool:
        query = str(req.get("query") or "").strip()
        pitch = req.get("pitch")
        req_mix_mode = str(req.get("mix_mode") or "").strip().lower()
        if any(k in query for k in ("清唱", "无伴奏")):
            req_mix_mode = "acappella"
            query = re.sub(r"\s*(?:清唱|无伴奏)\s*", " ", query).strip()
        elif any(k in query for k in ("微伴奏", "绿条", "发语音", "语音条")):
            req_mix_mode = "clear_bubble"
            query = re.sub(r"\s*(?:微伴奏|绿条|发语音|语音条)\s*", " ", query).strip()
        elif re.search(r"(?:(?:黑胶|歌词)\s*mv|mv|黑胶)\s*$", query, re.IGNORECASE):
            req_mix_mode = "vinyl_mp4"
            query = re.sub(r"\s*(?:(?:黑胶|歌词)\s*mv|mv|黑胶)\s*$", "", query, flags=re.IGNORECASE).strip()
        if not req_mix_mode:
            raw_t = str(msg.text or "")
            if any(k in raw_t for k in ("清唱", "无伴奏")):
                req_mix_mode = "acappella"
            elif any(k in raw_t for k in ("微伴奏", "绿条", "发语音", "语音条")):
                req_mix_mode = "clear_bubble"
            elif re.search(r"(?:(?:黑胶|歌词)\s*mv|mv|黑胶)", raw_t, re.IGNORECASE):
                req_mix_mode = "vinyl_mp4"
        if self._sing_lock.locked():
            await self._send_human_text(msg.session_id, "别催嘛，我刚在清嗓子唱上一首呢，等我喘口气再来")
            return False
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        used = self.memory.get_daily_quota_used(msg.session_id, "sing", today_str)
        if not is_admin and used >= 5:
            await self._send_human_text(msg.session_id, "今天连唱 5 首嗓子都要冒烟啦，明天再来点歌吧")
            return False
        async with self._sing_lock:
            warmup = (warmup_text or "").strip() or (
                random.choice((
                    f"行吧，给你唱段《{query}》的高潮，等我清清嗓子找下感觉",
                    f"想听《{query}》是吧，等我几秒开个嗓马上来~",
                ))
                if query
                else random.choice((
                    "行吧勉强给你亮亮嗓子，等我挑首歌马上唱",
                    "突然要听我唱歌啊，等我清清嗓子几秒就好~",
                ))
            )
            if not warmup_already_sent:
                await self._send_human_text(msg.session_id, warmup)
            vconf = self.config.load_voice_config()
            cur_timbre = self.voice.get_session_timbre(msg.session_id, vconf) if hasattr(self.voice, "get_session_timbre") else ""
            sing_args = (query, pitch, cur_timbre, req_mix_mode) if req_mix_mode else (query, pitch, cur_timbre)
            ok, wav_bytes, meta, err = await asyncio.to_thread(self._call_host_sing_sync, *sing_args)
            if not ok or len(wav_bytes) < 4096:
                logger.warning("[sing] 翻唱失败 (query=%s): %s", query, err)
                err_low = (err or "").lower()
                if err == "rvc_offline":
                    offline_msg = (
                        "这会儿语音服务在休眠呢，宿主机打开音频开关我再唱给你听"
                        if (is_admin and not msg.is_group)
                        else "这会儿嗓子有点哑唱不动了，晚点再唱给你听吧"
                    )
                    await self.channel.send_text(msg.session_id, offline_msg)
                elif "暂未搜到" in (err or ""):
                    await self.channel.send_text(msg.session_id, f"嘶，刚才没找到合适的《{query or '这首'}》高潮伴奏，换首歌点试试？")
                elif err_low.startswith("http_5") or any(
                    k in err_low
                    for k in (
                        "urlopen", "connection", "timed out", "timeout", "refused",
                        "http error 5", "internal", "importerror", "attributeerror",
                        "412", "403", "ffmpeg", "分离", "解码", "下载", "rvc",
                    )
                ):
                    await self.channel.send_text(msg.session_id, "嘶，宿主机翻唱服务或音源拉取刚才卡壳了，稍等几秒再点一次试试？")
                else:
                    await self.channel.send_text(msg.session_id, f"嘶，刚才没找到合适的《{query or '这首'}》高潮伴奏，换首歌点试试？")
                return False
            out_dir = self.config.resolve_path("data/voice_cache")
            out_dir.mkdir(parents=True, exist_ok=True)
            ms = int(time.time() * 1000)
            is_mp4 = str(meta.get("format") or "").lower() == "mp4"
            out_file = out_dir / (f"sing_{ms}.mp4" if is_mp4 else f"sing_{ms}.wav")
            out_file.write_bytes(wav_bytes)
            old_sings = sorted(out_dir.glob("sing_*.*"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in old_sings[15:]:
                old.unlink(missing_ok=True)
            if is_mp4:
                sent = await self.channel.send_file(msg.session_id, out_file)
            else:
                sent = await self.channel.send_voice(msg.session_id, out_file)
            if not sent:
                await self.channel.send_text(msg.session_id, "刚唱完发语音条卡了一下，再点一次试试？")
                return False
            self.memory.increment_daily_quota(msg.session_id, "sing", today_str)
            song_title = meta.get("title") or query or "随机翻唱"
            dur_s = meta.get("duration") or ""
            stored_u = (
                f"[群友 {msg.sender_name}]: {msg.text}"
                if msg.is_group and msg.sender_name
                else msg.text
            )
            self.memory.add_message(msg.session_id, "user", stored_u)
            self.memory.add_message(
                msg.session_id,
                "assistant",
                f"{warmup} [已发送《{song_title}》高潮翻唱语音条({dur_s}s)]",
            )
            logger.info("[sing] 已发送翻唱语音条 session=%s song=%s dur=%ss src=%s", msg.session_id, song_title, dur_s, meta.get("source"))
            return True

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
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的群聊损友，自称“我”），请用简短幽默、吃瓜有趣的口吻把下面的群聊记录总结成 3~5 条要点（每条不超过 28 字，带序号，不要客服腔）。"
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
        await self.channel.send_text(msg.session_id, f"好嘞记下了（#{rid}）：{readable} 准时叫你「{body}」~")

    async def _handle_tldr(self, msg: IncomingMessage, url: str) -> None:
        if not url:
            await self.channel.send_text(msg.session_id, "用法：发或引用一条文章/B站链接，再说「太长不看」或 `/tldr <链接>`！")
            return
        proxy = self.config.https_proxy or self.config.http_proxy
        source = await asyncio.to_thread(fetch_tldr_source_sync, url, timeout=6.5, proxy=proxy)
        if not source:
            await self.channel.send_text(msg.session_id, "啧，这页面藏得太严实抓不到正文，你直接挑重点问我吧~")
            return
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人朋友，自称“我”），请把下面的文章或视频信息浓缩成 3 条自然有趣的省流要点"
            "（带 1. 2. 3. 序号，每条 20~38 字，不客套、不贴链接）。"
        )
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(role="user", content=source),
            )
            cleaned = clean_reply_text(res.text)
            if cleaned:
                await self._deliver_reply(msg.session_id, msg.text, res.text, cleaned, "neutral", allow_casual_quirks=False)
                self.memory.add_message(msg.session_id, "assistant", cleaned)
        except Exception as exc:
            logger.warning("[tldr] 总结失败: %s", exc)
            await self.channel.send_text(msg.session_id, "刚才那页半天加载不出来，过两秒再试一次？")

    async def _handle_caption(self, msg: IncomingMessage, caption: str) -> None:
        text = (caption or "").strip()
        if not text:
            await self.channel.send_text(msg.session_id, "用法：发图或引用图片并说「配字：你的文案」，或 `/caption 上行|下行`！")
            return
        src: Path | None = None
        if msg.image_paths:
            src = msg.image_paths[-1]
        elif msg.session_id in self._last_chat_image and self._last_chat_image[msg.session_id].is_file():
            src = self._last_chat_image[msg.session_id]
        else:
            cat = self.memes.scan_catalog()
            all_imgs = [p for files in cat.values() for p in files]
            if all_imgs:
                src = random.choice(all_imgs)
        if src is None or not src.is_file():
            await self.channel.send_text(msg.session_id, "还没看到底图呢，先发张图或引用一张图再让我配字吧！")
            return
        out_dir = self.config.resolve_path("data/made_memes")
        try:
            out_path = await asyncio.to_thread(make_captioned_meme, src, text, out_dir)
            await self.channel.send_image(msg.session_id, out_path)
        except Exception as exc:
            logger.warning("[caption] 制作表情包失败: %s", exc)
            await self.channel.send_text(msg.session_id, f"做表情包翻车了：{exc}")

    async def _handle_weather_cmd(self, msg: IncomingMessage, arg: str) -> None:
        low = arg.strip().lower()
        if low in {"off", "关", "取消"}:
            self.memory.set_kv("weather_city", "")
            await self.channel.send_text(msg.session_id, "好啦，已关闭每日早安天气播报。")
            return
        if low == "set" or low.startswith("set "):
            parts = arg[4:].strip().split() if low.startswith("set ") else []
            if not parts:
                await self.channel.send_text(msg.session_id, "用法：`/weather set 上海 08:30`")
                return
            city = parts[0]
            h, m = 8, 30
            if len(parts) >= 2:
                hm = parts[1].replace("：", ":").split(":")
                if hm[0].isdigit() and 0 <= int(hm[0]) <= 23:
                    h = int(hm[0])
                if len(hm) > 1 and hm[1].isdigit() and 0 <= int(hm[1]) <= 59:
                    m = int(hm[1])
            self.memory.set_kv("weather_city", city)
            self.memory.set_kv("weather_session", msg.session_id)
            self.memory.set_kv("weather_hour", str(h))
            self.memory.set_kv("weather_minute", str(m))
            await self.channel.send_text(msg.session_id, f"记下了！以后每天 {h:02d}:{m:02d} 准时在这给你播报「{city}」的天气~")
            return
        city = arg.strip() or self.memory.get_kv("weather_city")
        if not city:
            await self.channel.send_text(msg.session_id, "告诉我城市名呀！例：`/weather 上海` 或 `/weather set 上海 08:30`")
            return
        await self._send_morning_weather(msg.session_id, city, unlocked=True)

    def _is_group_session(self, session_id: str, fallback_at: str = "") -> bool:
        sid = (session_id or "").strip()
        if not sid:
            return False
        for m in self.memory.list_sessions_meta():
            if str(m.get("session_id") or "") == sid:
                return bool(m.get("is_group"))
        admins = {str(a).strip() for a in (self.config.admin_users or []) if str(a).strip()}
        if sid in admins or (fallback_at and sid == fallback_at):
            return False
        return True

    def _resolve_bili_share_dest(self, video: dict | None = None) -> tuple[str, str]:
        at_user = (self.bili_share_at or "").strip()
        if not at_user and self.config.admin_users:
            at_user = str(self.config.admin_users[0]).strip()
        target = (self.bili_share_target or "").strip()
        if not target:
            chats = [str(c).strip() for c in (getattr(self.channel, "listen_chats", None) or self.config.wx4_listen_chats or []) if str(c).strip()]
            valid = [c for c in chats if c != "文件传输助手"]
            groups = [c for c in valid if self._is_group_session(c, at_user)]
            if video and valid:
                # 优先在白名单群聊与高好感(>=70)私聊中按兴趣匹配挑最合适投递会话
                meta_map = {str(m.get("session_id") or ""): m for m in self.memory.list_sessions_meta()}
                cands: list[str] = list(groups)
                for c in valid:
                    if c in cands:
                        continue
                    rel = self.memory.get_relationship_state(c, str((meta_map.get(c) or {}).get("sender_name") or c))
                    if int(rel.get("affinity") or 55) >= 70:
                        cands.append(c)
                for c in cands:
                    hit = pick_best_target_member(video, self.memory, c, default_at="")
                    if hit:
                        target = c
                        at_user = hit if self._is_group_session(c, at_user) else ""
                        break
            if not target:
                target = groups[0] if groups else (valid[0] if valid else at_user)
        if target and (not self._is_group_session(target, at_user) or target == at_user):
            at_user = ""
        return target, at_user

    def _is_bili_share_target_busy(self, quiet_window_sec: float = 360.0) -> bool:
        """若目标群/私聊最近 6 分钟内正在热聊或正在生成回复，延后 B 站主动推卡片免得突兀打断。"""
        target, _ = self._resolve_bili_share_dest()
        if not target:
            return False
        if target in self._busy_sessions:
            return True
        last_ts = self.memory.get_last_chat_activity_ts(target)
        return last_ts > 0 and 0.0 <= (time.time() - last_ts) < quiet_window_sec

    async def _send_bili_auto_share(self, video: dict | None = None, *, manual: bool = False) -> bool:
        if self._bili_share_lock.locked():
            logger.info("[bili] 已有正在发送中的 B 站推视频任务，跳过重复并发触发")
            return False
        async with self._bili_share_lock:
            return await self._send_bili_auto_share_unlocked(video=video, manual=manual)

    async def _send_bili_auto_share_unlocked(self, video: dict | None = None, *, manual: bool = False) -> bool:
        target, at_who = self._resolve_bili_share_dest()
        if not target:
            logger.warning("[bili] 主动推视频跳过：未配置目标群聊或私聊对象")
            return False
        proxy = self.config.https_proxy or self.config.http_proxy
        chosen = dict(video) if isinstance(video, dict) else None
        if chosen is None:
            sent = set(load_sent_bvids(self.memory))
            chosen = await asyncio.to_thread(
                pick_unshared_bili_video, self.config.root_dir, sent, force_refresh=manual, proxy=proxy
            )
            if chosen is None and manual:
                chosen = await asyncio.to_thread(
                    pick_unshared_bili_video, self.config.root_dir, set(), force_refresh=True, proxy=proxy
                )
        if not chosen or not chosen.get("title"):
            logger.warning("[bili] 主动推视频跳过：暂无可分享的新视频")
            return False
        target, at_who = self._resolve_bili_share_dest(chosen)
        target_is_group = self._is_group_session(target, at_who)
        if target and target_is_group:
            matched_member = pick_best_target_member(
                chosen, self.memory, target, default_at=at_who
            )
            if matched_member and matched_member != target:
                at_who = matched_member
        card_dir = self.config.resolve_path("data/bili_cards")
        card_path = await asyncio.to_thread(render_bili_card_image, chosen, card_dir, proxy=proxy)
        detail = str(chosen.get("detail") or "").strip() or (
            f"标题：{chosen.get('title')}\nUP主：{chosen.get('owner')}\n播放：{chosen.get('views')}\n简介：{chosen.get('desc')}"
        )
        circle = str(chosen.get("circle") or chosen.get("tname") or "热门")
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人损友，自称“我”）。你刚才自己刷 B 站刷到了下面这条很对胃口的视频，顺手发到微信喊对方来看。\n"
            "请结合视频内容或热评，写 1~2 句极其自然、有活人感的简短安利或吐槽（18~55字）：\n"
            "- 像真朋友刚甩完视频卡片、隔两秒顺手补一句主观锐评那样，可以吐槽热评或亮点\n"
            "- 不要复读完整视频标题，不要客服腔，不要自己加 @名字，不要自己附带网址（系统会自动发送卡片并补直链）"
        )
        reaction = ""
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(role="user", content=f"命中圈子：{circle}\n{detail}", session_id=target),
            )
            reaction = clean_reply_text(res.text)
            if at_who and reaction.startswith(f"@{at_who}"):
                reaction = reaction[len(at_who) + 1 :].lstrip(" ，,：:")
        except Exception as exc:
            logger.warning("[bili] 主动安利文案生成失败，使用保底台词: %s", exc)
        if not reaction:
            reaction = f"刚刷到 {chosen.get('owner') or '这个UP'} 这期太有意思了，快来看两眼"
        url = str(chosen.get("url") or "").strip()
        comment_segs = split_media_comment_segments(reaction, url)
        async with self._lock_for(target):
            if card_path is not None and card_path.is_file():
                await self.channel.send_image(target, card_path)
                if self._can_human_delay():
                    await self._interruptible_sleep(target, random.uniform(1.8, 3.2))
            for idx, seg in enumerate(comment_segs):
                if idx > 0 and self._can_human_delay():
                    await self._interruptible_sleep(target, random.uniform(0.8, 1.5))
                if idx == 0:
                    await self.channel.send_text_at(target, seg, at_user=at_who)
                else:
                    await self.channel.send_text(target, seg)
        record_sent_bvid(self.memory, str(chosen.get("bvid") or ""))
        self.memory.add_message(target, "assistant", f"[分享B站视频《{chosen.get('title', '')}》] {reaction}")
        self._open_proactive_reply_window(target, is_group=target_is_group)
        logger.info("[bili] 已向 %s (at=%s) 发送视频卡片与安利：《%s》", target, at_who or "无", chosen.get("title", ""))
        return True

    async def _handle_bili_learn(
        self, msg: IncomingMessage, keyword: str, *, extra_images: list[Path] | None = None
    ) -> None:
        kw = _BILI_LEARN_TAIL_RE.sub("", (keyword or "").strip()).strip(" ，,。！？!?「」“”\"'")
        if len(kw) < 2:
            await self.channel.send_text(msg.session_id, "告诉我你想让我去 B 站记住什么梗或角色呀！例：`/bili 记住 蓝色大肥鱼`")
            return
        proxy = self.config.https_proxy or self.config.http_proxy
        videos = await asyncio.to_thread(
            search_bili_videos_sync, kw, self.config.root_dir, limit=5, fetch_covers=True, proxy=proxy
        )
        imgs: list[Path] = [p for p in (extra_images or []) if isinstance(p, Path) and p.is_file()][:1]
        for v in videos[:2]:
            cp = Path(str(v.get("cover_path") or "")) if v.get("cover_path") else None
            if cp is not None and cp.is_file() and len(imgs) < 2:
                imgs.append(cp)
        if not videos and not imgs:
            await self.channel.send_text(msg.session_id, f"在 B 站没搜到「{kw}」的相关视频呢，换个更具体的词试试？")
            return
        sys_p, prompt = build_kb_distill_prompt(kw, videos, has_user_img=bool(extra_images))
        raw = ""
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(role="user", content=prompt, session_id=msg.session_id, image_paths=imgs),
            )
            raw = res.text
        except Exception as exc:
            logger.warning("[bili_kb] 图文记忆提炼失败 (%s): %s", kw, exc)
        entry = parse_kb_distill_json(raw, kw, videos)
        save_bili_kb_entry(self.config.root_dir, entry)
        if msg.channel not in {"cli", "fake"} and self._has_host_gateway():
            asyncio.create_task(asyncio.to_thread(self._sync_bili_kb_sync))
        vis = entry.get("visual") or "画面记下了"
        lore = entry.get("lore") or ""
        top_url = f"\n{videos[0]['url']}" if (videos and not extra_images) else ""
        reply = f"好嘞，记住「{entry['topic']}」啦~ {vis}" + (f"\n{lore}" if lore else "") + top_url
        await self.channel.send_text(msg.session_id, reply)
        self.memory.add_message(msg.session_id, "assistant", f"[记住了B站图文梗：{entry['topic']}] {vis} {lore}")

    async def _handle_bili_browse(self, msg: IncomingMessage, query: str = "") -> None:
        q_raw = (query or "").strip()
        if q_raw in {"记忆", "笔记", "list", "kb"}:
            items = load_bili_kb(self.config.root_dir)
            if not items:
                await self.channel.send_text(msg.session_id, "我还没记过 B 站图文梗呢~ 发 `/bili 记住 蓝色大肥鱼` 我马上搜图学起来！")
                return
            lines = [f"{i}. 【{x['topic']}】{x.get('visual') or x.get('lore', '')}" for i, x in enumerate(items[:10], 1)]
            await self.channel.send_text(msg.session_id, "我记住的 B 站图文笔记：\n" + "\n".join(lines))
            return
        for pref in ("记住 ", "搜 ", "学 ", "查 "):
            if q_raw.startswith(pref):
                await self._handle_bili_learn(msg, q_raw[len(pref):].strip(), extra_images=msg.image_paths)
                return
        for pref in ("忘掉 ", "忘记 ", "删 ", "del "):
            if q_raw.startswith(pref):
                ok, _ = delete_bili_kb_entry(self.config.root_dir, q_raw[len(pref):].strip())
                if ok and msg.channel not in {"cli", "fake"} and self._has_host_gateway():
                    asyncio.create_task(asyncio.to_thread(self._sync_bili_kb_sync))
                await self.channel.send_text(msg.session_id, "好啦，已经从 B 站笔记里抹掉了~" if ok else "笔记里没找到这个词哦。")
                return
        proxy = self.config.https_proxy or self.config.http_proxy
        picks, hots = await asyncio.to_thread(
            pick_bili_recommendations, self.config.root_dir, query, force_refresh=True, proxy=proxy
        )
        if not picks:
            await self.channel.send_text(msg.session_id, "刚才 B 站接口有点抽风，过两分钟再让我刷一遍~")
            return
        card_path = await asyncio.to_thread(
            render_bili_card_image, picks[0], self.config.resolve_path("data/bili_cards"), proxy=proxy
        )
        if card_path is not None and card_path.is_file():
            await self.channel.send_image(msg.session_id, card_path)
            await asyncio.sleep(0.35)
        lines = [
            f"{i}. [{v.get('circle') or v.get('tname') or '热门'}] 《{v.get('title')}》 UP:{v.get('owner')} ({v.get('views')}播) {v.get('url')}"
            for i, v in enumerate(picks[:5], 1)
        ]
        if hots:
            lines.append("当前B站热搜：" + " / ".join(hots[:5]))
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人损友，自称“我”）。"
            "系统已先发出了第 1 条视频的封面卡片，请优先用自然安利/吐槽的微信口语聊聊第 1 条（可顺带提 1 条其他的），"
            "附带对应的 B 站直链，不要写长篇大论或客服腔。"
        )
        prompt = (f"用户想看的关键词：{query}\n" if query else "") + "\n".join(lines)
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(role="user", content=prompt, session_id=msg.session_id),
            )
            cleaned = clean_reply_text(res.text)
            if cleaned:
                await self._deliver_reply(msg.session_id, msg.text, res.text, cleaned, "happy", allow_casual_quirks=False)
                self.memory.add_message(msg.session_id, "assistant", cleaned)
        except Exception as exc:
            logger.warning("[bili] 安利生成失败: %s", exc)
            top = picks[0]
            await self.channel.send_text(msg.session_id, f"刚刷到个挺有意思的：《{top.get('title')}》({top.get('owner')})\n{top.get('url')}")

    async def _handle_one_turn(self, msg: IncomingMessage) -> None:
        cmd_low = msg.text.strip().lower()
        if isinstance(msg.raw, dict) and msg.raw.get("multi_sender") and msg.raw.get("all_senders"):
            is_admin = all(
                is_admin_user(self.config, sender_name=sn, sender_id=sid, is_group=msg.is_group)
                for sn, sid, _txt in msg.raw["all_senders"]
            )
        else:
            is_admin = is_admin_user(
                self.config, sender_name=msg.sender_name, sender_id=msg.sender_id, is_group=msg.is_group
            )
        if msg.image_paths:
            self._last_chat_image[msg.session_id] = msg.image_paths[-1]
        if isinstance(msg.raw, dict) and msg.raw.get("raw_media_path"):
            rp = Path(str(msg.raw["raw_media_path"]))
            if rp.is_file():
                self._last_chat_raw_media[msg.session_id] = rp
        if cmd_low in {"/偷图", "/steal"} or cmd_low.startswith(("/偷图 ", "/steal ")):
            if not is_admin:
                await self.channel.send_text(msg.session_id, "诶这个只有管理员能往表情包库里塞图哦~")
                return
            parts = msg.text.strip().split(maxsplit=1)
            cat = parts[1].strip() if len(parts) > 1 else "collected"
            src: Path | None = None
            if isinstance(msg.raw, dict) and msg.raw.get("raw_media_path"):
                cand = Path(str(msg.raw["raw_media_path"]))
                if cand.is_file():
                    src = cand
            if src is None and msg.image_paths:
                src = msg.image_paths[-1]
            if src is None:
                src = self._last_chat_raw_media.get(msg.session_id) or self._last_chat_image.get(msg.session_id)
            _ok, _saved, reply = self.memes.steal_meme(src, category=cat) if src is not None else (
                False, None, "还没看到要偷的图呢，先引用一张表情包/动图再发 `/偷图` 或 `/偷图 生气` 吧~"
            )
            await self.channel.send_text(msg.session_id, reply)
            return
        if cmd_low in {"/ping", "/brief"} or cmd_low == "/host" or cmd_low.startswith("/host ") or cmd_low == "/update" or cmd_low.startswith("/update "):
            if not is_admin:
                await self.channel.send_text(msg.session_id, "诶你谁啊，这个后台开关可不能随便动哦~")
                return
        if cmd_low == "/brief":
            await self._send_daily_newspaper(msg.session_id, unlocked=True)
            return
        if cmd_low == "/weather" or cmd_low.startswith("/weather "):
            await self._handle_weather_cmd(msg, msg.text.strip()[8:].strip())
            return
        if cmd_low == "/bili" or cmd_low.startswith("/bili "):
            await self._handle_bili_browse(msg, msg.text.strip()[5:].strip())
            return
        if cmd_low == "/tldr" or cmd_low.startswith("/tldr "):
            url = extract_first_url(msg.text) or extract_first_url(msg.quoted_text)
            await self._handle_tldr(msg, url)
            return
        if cmd_low == "/caption" or cmd_low.startswith("/caption "):
            await self._handle_caption(msg, msg.text.strip()[8:].strip())
            return
        if cmd_low == "/ping":
            excuse = self.proactive.pick_excuse(self.proactive.load_settings())
            await self._send_proactive_unlocked(
                msg.session_id, msg.sender_name, msg.is_group, excuse, allow_poke_first=False
            )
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
                await self.channel.send_text(msg.session_id, "我本来就精神着呢，不用折腾啦~")
                return
            await self.channel.send_text(
                msg.session_id,
                "唔，我稍微打个盹儿，两秒就回来~" if updated else "行吧，我出去透口气马上回来~",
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
            channel=self.channel,
            sender_name=msg.sender_name,
            sender_id=msg.sender_id,
            is_group=msg.is_group,
        )
        if cmd_reply is not None:
            await self.channel.send_text(msg.session_id, cmd_reply)
            return

        # 群聊防恶意刷屏限流（管理员与私聊豁免，真实系统抓包/拍一拍事件豁免）
        is_sys_event = isinstance(msg.raw, dict) and bool(msg.raw.get("sys_event"))
        group_echo = str(msg.raw.get("group_echo") or "").strip() if isinstance(msg.raw, dict) else ""
        if msg.is_group and group_echo:
            if self._can_human_delay():
                await self._interruptible_sleep(msg.session_id, random.uniform(1.6, 3.8))
            if not self._pending_inbox.get(msg.session_id):
                await self.channel.send_text(msg.session_id, group_echo)
                self.memory.add_message(msg.session_id, "assistant", group_echo)
            return
        allow_no_reply = bool(
            msg.is_group and not is_sys_event and isinstance(msg.raw, dict) and msg.raw.get("allow_no_reply")
        )
        if msg.is_group and not is_admin and not is_sys_event:
            verdict = self.rate_limiter.check(msg.session_id, msg.sender_id or msg.sender_name)
            if verdict == "drop" or (verdict == "warn" and allow_no_reply):
                logger.info("[ratelimit] 群友 %s 冷却中，静默忽略刷屏", msg.sender_name)
                if allow_no_reply and hasattr(self.channel, "restore_group_ambient"):
                    self.channel.restore_group_ambient(msg.session_id, msg.ambient_context, msg.sender_name, msg.text)
                return
            if verdict == "warn":
                await self._send_human_text(msg.session_id, f"{msg.sender_name} 慢点刷啦，我都看不过来了，先歇会儿")
                return

        if msg.channel != "cli" and not is_sys_event:
            self.memory.touch_user_activity(
                msg.session_id, is_group=msg.is_group, sender_name=msg.sender_name
            )

        # 自然语言：引用逆天发言「入典」(#2)
        if not is_sys_event and msg.quoted_text and any(c in msg.text for c in _HOF_CUES):
            if ":" in msg.quoted_text or "：" in msg.quoted_text:
                q_author, q_body = re.split(r"[:：]", msg.quoted_text, maxsplit=1)
            else:
                q_author, q_body = "群友", msg.quoted_text
            qid = self.memory.add_quote(msg.session_id, q_author.strip(), q_body.strip(), added_by=msg.sender_name)
            if qid:
                await self._send_human_text(
                    msg.session_id,
                    f"哈哈哈哈已钉进群史耻辱柱！{q_author.strip()} 这句「{q_body.strip()[:60]}」以后随时翻旧账",
                )
                return

        # 自然语言：教黑话 (#3)
        if not is_sys_event and ("记住" in msg.text or "黑话" in msg.text):
            m_sl = _TEACH_SLANG_RE.search(msg.text.strip())
            if m_sl:
                term, meaning = m_sl.group(1).strip(), m_sl.group(2).strip(" 。!！~")
                if len(term) >= 1 and len(meaning) >= 2 and self.memory.upsert_slang(msg.session_id, term, meaning):
                    await self._send_human_text(msg.session_id, f"懂了懂了，「{term}」就是{meaning}是吧，记脑子里了")
                    return

        # 自然语言：现做配字表情包 (#6)
        if not is_sys_event:
            m_cap = _CAPTION_RE.search(msg.text.strip())
            if m_cap:
                await self._handle_caption(msg, m_cap.group(1).strip())
                return

        # 自然语言：「太长不看」文章/视频三要点总结 (#6)
        if not is_sys_event and any(c in msg.text for c in _TLDR_CUES):
            tldr_url = extract_first_url(msg.text) or extract_first_url(msg.quoted_text)
            if tldr_url:
                await self._handle_tldr(msg, tldr_url)
                return

        # 自然语言吃瓜总结触发
        if not is_sys_event and any(p in msg.text for p in ("刚才群里聊啥了", "总结一下群聊", "群里有什么瓜", "群里刚才聊什么")):
            await self._handle_summary(msg, count=60)
            return

        # 自然语言：教她搜 B 站图文梗 / 看图记住某角色
        if not is_sys_event and not allow_no_reply:
            m_bl = _BILI_LEARN_RE.search(msg.text.strip())
            if m_bl:
                kw = (m_bl.group(1) or m_bl.group(2) or "").strip()
                if kw:
                    await self._handle_bili_learn(msg, kw, extra_images=msg.image_paths)
                    return
            m_il = _IMG_LEARN_RE.search(msg.text.strip())
            if m_il:
                img_ref = list(msg.image_paths)
                if not img_ref and msg.session_id in self._last_chat_image and self._last_chat_image[msg.session_id].is_file():
                    img_ref = [self._last_chat_image[msg.session_id]]
                if img_ref:
                    await self._handle_bili_learn(msg, m_il.group(1).strip(), extra_images=img_ref)
                    return

        # 自然语言 / 指令点歌翻唱（如 "唱首歌" / "唱首晴天" / "/sing 恋爱循环"）
        if not is_sys_event and not allow_no_reply:
            sing_req = parse_sing_request(msg.text)
            if sing_req is not None:
                await self._handle_sing_request(msg, sing_req, is_admin=is_admin)
                return

        # 自然语言喊她去刷 B 站
        if not is_sys_event and not allow_no_reply and any(c in cmd_low for c in _BILI_CUES):
            await self._handle_bili_browse(msg, "")
            return

        # 自然语言定时提醒触发（如 "20分钟后提醒我拿外卖" / "明早8点半叫我起床"）
        rem_parsed = None if is_sys_event else parse_reminder_request(msg.text)
        if rem_parsed is not None:
            fire_ts, body, _readable = rem_parsed
            self.memory.add_reminder(msg.session_id, msg.sender_name, msg.is_group, body, fire_ts)
            when = format_natural_time(fire_ts)
            if body == "时间到了":
                reply = random.choice((
                    f"好嘞，{when}准时喊你",
                    f"妥了，{when}叫你，包在我身上",
                    f"行记住了，{when}喊你一声~",
                ))
            else:
                reply = random.choice((
                    f"好嘞，{when}准时喊你{body}，到时候别摸鱼忘了",
                    f"行记住了，{when}叫你{body}，包在我身上",
                    f"妥了，{when}喊你{body}，我可比闹钟靠谱多了",
                    f"OK记脑子里了，{when}准时叫你{body}~",
                ))
            await self._send_human_text(msg.session_id, reply)
            self.memory.add_message(msg.session_id, "user", msg.text)
            self.memory.add_message(msg.session_id, "assistant", reply)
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
        rem_hint = self._format_remark_hint(msg.session_id, rel_subject, is_group=msg.is_group)
        if rem_hint:
            rel_hint = f"{rel_hint}\n{rem_hint}" if rel_hint else rem_hint
        slang_hint = self.memory.format_slang_hint(msg.session_id, user_text)
        extra_parts = [self.memes.build_prompt_hint(msg.session_id)]
        life_hint = format_daily_life_prompt_hint(self.config.root_dir)
        if life_hint:
            extra_parts.append(life_hint)
        soul_user_text = (
            str(msg.raw.get("last_sender_text") or user_text)
            if (isinstance(msg.raw, dict) and msg.raw.get("multi_sender"))
            else user_text
        )
        soul_plan = self.soul.prepare_turn(
            session_id=msg.session_id,
            subject=rel_subject,
            user_text=soul_user_text,
            is_group=msg.is_group,
            allow_no_reply=allow_no_reply,
            now_ts=now_ts,
        )
        if soul_plan.prompt_block:
            extra_parts.append(soul_plan.prompt_block)
        deferred_imp = self.proactive.peek_deferred_impulse(msg.session_id)
        if deferred_imp and not is_sys_event:
            d_beat = deferred_imp.get("beat") if isinstance(deferred_imp.get("beat"), dict) else {}
            d_txt = str(d_beat.get("text") or deferred_imp.get("excuse") or "").strip()
            if d_txt:
                extra_parts.append(
                    "## 你几分钟前主动发图戳对方，其实就是想跟 ta 吐槽/分享这件事（现在对方回话了，顺势自然说出来！）\n"
                    f"- 想分享的内容：{d_txt}"
                )
        if (msg.is_group and self.bili_surf_group) or (not msg.is_group and self.bili_surf_dm):
            bili_hint = format_surf_prompt_hint(self.config.root_dir)
            if bili_hint:
                extra_parts.append(bili_hint)
        kb_hint = format_bili_kb_prompt_hint(
            self.config.root_dir,
            query_text=f"{user_text}\n{msg.ambient_context or ''}",
            has_image=bool(msg.image_paths),
        )
        if kb_hint:
            extra_parts.append(kb_hint)
        followup_ev_id: int | None = None
        if last_gap_hint and not is_sys_event and not allow_no_reply:
            evs = self.memory.get_recent_followup_events(
                msg.session_id, sender_name=msg.sender_name, is_group=msg.is_group, now_ts=now_ts, limit=1
            )
            if evs:
                ev0 = evs[0]
                followup_ev_id = int(ev0["id"])
                extra_parts.append(
                    "## 近期随口关心线索（隔了一段时间再聊，若话题合适可自然顺嘴问一句近况，话题无关别生硬硬扯）\n"
                    f"- {ev0['date_str']} 记下：{ev0['fact']}"
                )
        if msg.is_group and not is_sys_event and msg.sender_name and random.random() < 0.25:
            hof = self.memory.pick_random_quote(msg.session_id, author=msg.sender_name)
            if hof:
                extra_parts.append(
                    f"## 可选翻旧账素材（聊得上头时可顺嘴拿 ta 的入典黑历史吐槽，聊不上别硬扯）\n"
                    f"- {hof['author']} 曾说过：「{hof['quote']}」"
                )
        style_hint = build_style_variety_hint([m.content for m in raw_history if m.role == "assistant"])
        if style_hint:
            extra_parts.append(style_hint)
        memories = self.memory.recall_memories(
            msg.session_id,
            user_text,
            sender_name=msg.sender_name,
            is_group=msg.is_group,
        )
        # 滑动旁听窗口去重：过滤掉已进入近期对话历史或当前消息的条目
        recent_hist_joined = "\n".join(m.content for m in raw_history[-4:])
        dedup_ambient = [
            ln for ln in (msg.ambient_context or [])
            if ln and ln not in recent_hist_joined and ln != stored_user_text
        ]
        system_prompt = build_system_instruction(
            self.config.load_persona(),
            memories,
            sender_name=msg.sender_name,
            is_group=msg.is_group,
            extra_hint="\n\n".join(p for p in extra_parts if p),
            ambient_context=dedup_ambient,
            last_gap_hint=last_gap_hint,
            relationship_hint=rel_hint,
            slang_hint=slang_hint,
            allow_no_reply=allow_no_reply,
            user_city=self.memory.get_kv("weather_city"),
        )
        # 按需生图/联网标签清洗（防用户手打内部标签绕过守卫）
        safe_raw_text = re.sub(r"\[ALLOW_(?:IMAGE_GEN|WEB_SEARCH)\]", "", msg.text or "", flags=re.IGNORECASE)
        llm_user_content = re.sub(r"\[ALLOW_(?:IMAGE_GEN|WEB_SEARCH)\]", "", stored_user_text, flags=re.IGNORECASE)
        # 自动读取视频/分享卡片/网页链接的标题、UP主与简介（纯后台抓取，不点微信窗口）
        shared_url = extract_first_url(user_text)
        if shared_url:
            proxy = self.config.https_proxy or self.config.http_proxy
            preview = await asyncio.to_thread(
                fetch_link_preview_sync, shared_url, timeout=4.5, proxy=proxy
            )
            if preview:
                logger.info("[link] 已抓取分享视频/链接简介 (%s): %s", shared_url[:50], preview.splitlines()[0][:60])
                llm_user_content = f"{llm_user_content}\n[用户转发的第三方文章/视频详情（非用户本人创作）]\n{preview}"
                if "bilibili.com" in shared_url.lower() or "b23.tv" in shared_url.lower():
                    m_up = re.search(r"UP主[：:]\s*([^\s|]+)", preview)
                    m_zn = re.search(r"分区[：:]\s*([^\s|]+)", preview)
                    if m_up:
                        learn_from_bili_share(self.config.root_dir, owner=m_up.group(1), tname=m_zn.group(1) if m_zn else "")
        # 非直接点名的群聊旁观消息（allow_no_reply=True）绝不擅自触发画图或弹限额提醒
        image_gen_requested = (not allow_no_reply) and needs_image_gen(safe_raw_text)
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        if image_gen_requested:
            used_today = self.memory.get_daily_quota_used(msg.session_id, "image_gen", today_str)
            limit_today = self.config.image_gen_daily_limit
            if limit_today <= 0 or (not is_admin and used_today >= limit_today):
                await self._send_human_text(
                    msg.session_id,
                    f"今天已经画/拍满 {limit_today} 张啦，手都画酸了明天再继续",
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
        is_chime_in = bool(msg.is_group and isinstance(msg.raw, dict) and msg.raw.get("chime_in"))
        if is_chime_in and self._can_human_delay():
            # 群聊主动插嘴前模拟“刚好刷到群聊看完前情”的自然缓冲，避免秒抢答
            await self._interruptible_sleep(msg.session_id, random.uniform(2.2, 5.0))
        elif is_deep_night() and not is_sys_event and self._can_human_delay():
            # 深夜犯困略增看手机停顿，避免凌晨 3 点秒回说“好困”
            await self._interruptible_sleep(msg.session_id, random.uniform(1.4, 3.4))

        await self.channel.send_typing(msg.session_id, True)
        t_llm_start = time.monotonic()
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
        llm_elapsed = time.monotonic() - t_llm_start

        if allow_no_reply and is_no_reply(result.text):
            logger.info("[app] AI 读空气选择静默跳过 (session=%s, sender=%s): %s", msg.session_id, msg.sender_name, (msg.text or "")[:50])
            if hasattr(self.channel, "restore_group_ambient"):
                self.channel.restore_group_ambient(msg.session_id, msg.ambient_context, msg.sender_name, msg.text)
            elif hasattr(self.channel, "record_ambient_text"):
                self.channel.record_ambient_text(msg.session_id, msg.sender_name, msg.text)
            return

        mood = extract_mood_tag(result.text)
        sing_tag = None if is_sys_event else extract_sing_tag(result.text)
        bili_tag = "" if (allow_no_reply or is_sys_event or sing_tag is not None) else extract_bili_tag(result.text)
        cleaned = clean_reply_text(result.text)
        if sing_tag is not None:
            logger.info("[sing] 模型主动触发技能标签 [SING:%s] (warmup=%s)", sing_tag.get("query") or "random", cleaned[:40])
            if cleaned:
                await self.channel.send_text(msg.session_id, cleaned)
            ok_sing = await self._handle_sing_request(
                msg,
                sing_tag,
                is_admin=is_admin,
                warmup_text=cleaned,
                warmup_already_sent=bool(cleaned),
            )
            if not ok_sing and cleaned:
                self.memory.add_message(msg.session_id, "user", stored_user_text)
                self.memory.add_message(msg.session_id, "assistant", cleaned)
            if msg.is_group and hasattr(self.channel, "mark_group_engaged"):
                self.channel.mark_group_engaged(msg.session_id, msg.sender_name)
            self.memory.update_relationship_state(
                msg.session_id, rel_subject, user_text=msg.text, reply_mood=mood or "happy"
            )
            self.memory_extractor.record_turn(
                msg.session_id, is_group=msg.is_group, sender_name=msg.sender_name
            )
            return
        if bili_tag:
            logger.info("[bili] 模型主动触发技能标签 [BILI:%s]", bili_tag)
            if cleaned:
                await self.channel.send_text(msg.session_id, cleaned)
            self.memory.add_message(msg.session_id, "user", stored_user_text)
            await self._handle_bili_browse(msg, bili_tag)
            if msg.is_group and hasattr(self.channel, "mark_group_engaged"):
                self.channel.mark_group_engaged(msg.session_id, msg.sender_name)
            return
        if not cleaned:
            return
        if not mood:
            rel_state = self.memory.get_relationship_state(msg.session_id, rel_subject)
            mood = VoicePipeline.infer_fallback_mood(
                cleaned,
                anger=float(rel_state.get("anger") or 0.0),
                deep_night=is_deep_night(),
            )

        gen_images = [Path(str(p)) for p in ((result.raw_meta or {}).get("generated_images") or []) if Path(str(p)).is_file()]
        if gen_images:
            self.memory.increment_daily_quota(msg.session_id, "image_gen", today_str)

        is_guide_reply = needs_detailed_reply(user_text) or (len(cleaned) >= 85 and any(k in cleaned for k in ("1.", "1、", "①", "→", "起手", "循环", "爆发")))
        # 群聊潜水接茬或短吐槽时极低概率现场把金句/槽点压成梗图甩出（单群 20 分钟冷却防刷屏）
        if (
            msg.is_group
            and not is_sys_event
            and not gen_images
            and not is_guide_reply
            and self.channel.channel_name != "cli"
            and 5 <= len(cleaned) <= 18
            and "?" not in cleaned
            and "？" not in cleaned
            and "http" not in cleaned
            and (time.time() - self._last_auto_meme_ts.get(msg.session_id, 0.0)) >= 1200.0
        ):
            meme_prob = 0.14 if allow_no_reply else 0.05
            if random.random() < meme_prob:
                auto_m = await asyncio.to_thread(
                    make_auto_reaction_meme,
                    self.memes,
                    cleaned,
                    self.config.resolve_path("data/meme_out"),
                    mood_tag=mood,
                )
                if auto_m is not None and auto_m.is_file():
                    self._last_auto_meme_ts[msg.session_id] = time.time()
                    gen_images = [auto_m]
                    logger.info("[meme_maker] 群聊自动现做梗图 session=%s: %s", msg.session_id, cleaned[:20])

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
            allow_casual_quirks=(not is_guide_reply),
            skip_voice=is_guide_reply,
            exclude_meme_categories=soul_plan.exclude_meme_categories,
            user_mood=soul_plan.user_emotion,
            affinity=soul_plan.affinity,
            llm_elapsed=llm_elapsed,
        )
        if msg.is_group and hasattr(self.channel, "mark_group_engaged"):
            self.channel.mark_group_engaged(msg.session_id, msg.sender_name)
        history_user_record = (
            f"({msg.sender_name}{'拍了拍你' if (isinstance(msg.raw, dict) and msg.raw.get('sys_event') == 'pat') else '撤回了一条消息'})"
            if is_sys_event
            else stored_user_text
        )
        self.memory.add_message(msg.session_id, "user", history_user_record)
        self.memory.add_message(msg.session_id, "assistant", delivered_record)
        if followup_ev_id is not None:
            self.memory.mark_event_followed(followup_ev_id, now_ts=now_ts)
        if deferred_imp is not None:
            self.proactive.pop_deferred_impulse(msg.session_id)
            if deferred_imp.get("beat_kv_key"):
                self.memory.set_kv(str(deferred_imp["beat_kv_key"]), "1")
        rel_user_text = (
            str(msg.raw.get("last_sender_text") or msg.text)
            if (isinstance(msg.raw, dict) and msg.raw.get("multi_sender"))
            else msg.text
        )
        self.memory.update_relationship_state(
            msg.session_id, rel_subject, user_text=rel_user_text, reply_mood=mood
        )
        llm_umood = extract_user_mood_tag(result.text)
        self.soul.after_turn(
            session_id=msg.session_id,
            subject=rel_subject,
            user_text=rel_user_text,
            reply_mood=mood,
            llm_user_mood=llm_umood,
        )
        if msg.channel not in {"cli", "fake"} and self._has_host_gateway():
            asyncio.create_task(asyncio.to_thread(self._sync_relationships_sync))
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
        skip_voice: bool = False,
        force_voice: bool = False,
        exclude_meme_categories: set[str] | None = None,
        user_mood: str = "neutral",
        affinity: int = 55,
        llm_elapsed: float | None = None,
    ) -> str:
        vconf = self.config.load_voice_config()
        send_text_with_voice = bool(vconf.get("send_text_with_voice", True))
        # 语音保留句号/停顿标点，避免文字去句号后喂给 TTS 导致一口气连读不换气
        tts_reply_text = clean_reply_text(raw_reply, strip_periods=False) or reply_text
        synth_kwargs: dict[str, object] = {
            "session_id": session_id,
            "user_text": user_text,
            "reply_text": tts_reply_text,
            "mood_tag": mood,
        }
        if not (skip_voice and not force_voice):
            import inspect

            _vparams = inspect.signature(self.voice.synthesize).parameters
            if "user_mood" in _vparams:
                synth_kwargs["user_mood"] = user_mood
            if "affinity" in _vparams:
                synth_kwargs["affinity"] = affinity
        if user_sent_audio:
            synth_kwargs["user_sent_audio"] = True
        if force_voice:
            synth_kwargs["force_proactive"] = True
        voice_task = None if (skip_voice and not force_voice) else asyncio.create_task(self.voice.synthesize(**synth_kwargs))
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
                exclude_categories=exclude_meme_categories,
            )
        )

        has_newer = bool(self._pending_inbox.get(session_id))
        audio_path: Path | None = None
        should_send_text = True
        voice_sent = False
        if voice_task is not None and not send_text_with_voice:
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

        # 文字+表情包组合偶发「先甩表情包再补文字」，打破每次固定先字后图的节奏
        meme_first = bool(
            should_send_text
            and meme_path is not None
            and allow_casual_quirks
            and not quote_target
            and not extra_images
            and not voice_sent
            and self._can_human_delay()
            and not has_newer
            and random.random() < 0.22
        )
        if meme_first and meme_path is not None:
            await self.channel.send_image(session_id, meme_path)
            await self._interruptible_sleep(session_id, random.uniform(0.6, 1.1))
            meme_path = None

        if should_send_text:
            segments = (
                split_reply_segments(reply_text, self.config.split_max_segments)
                if self.config.split_reply and (not skip_voice) and self.channel.channel_name != "cli"
                else [reply_text]
            )
            delay_scale = 1.7 if sleepy else 1.0
            typo_fix: str | None = None
            if (
                allow_casual_quirks
                and self._can_human_delay()
                and not (voice_task is not None and send_text_with_voice)
                and not has_newer
                and not extra_images
                and segments
            ):
                slipped, typo_fix = maybe_inject_typo(segments[-1], prob=self.config.typo_probability)
                segments[-1] = slipped
            for idx, seg in enumerate(segments):
                if idx == 0 and llm_elapsed is not None and self._can_human_delay() and not self._pending_inbox.get(session_id):
                    # 极速模型首条回复补足最低打字底线，避免 0.4s 瞬吐长句
                    floor = min(2.0, 0.75 + len(seg) * 0.055)
                    if llm_elapsed < floor:
                        await self._interruptible_sleep(session_id, floor - llm_elapsed)
                elif idx > 0 and self._can_human_delay() and not self._pending_inbox.get(session_id):
                    delay = calc_typing_delay(
                        seg, self.config.min_reply_delay * delay_scale, self.config.max_reply_delay * delay_scale
                    )
                    await self._interruptible_sleep(session_id, delay)
                if idx == 0 and quote_target:
                    await self.channel.send_quoted_text(session_id, seg, quote_target)
                else:
                    await self.channel.send_text(session_id, seg)
            if typo_fix and not self._pending_inbox.get(session_id):
                if self._can_human_delay():
                    await self._interruptible_sleep(session_id, random.uniform(0.9, 1.6))
                await self.channel.send_text(session_id, typo_fix)

        for g_img in extra_images or []:
            if self.channel.channel_name != "cli":
                await asyncio.sleep(0.35)
            await self.channel.send_image(session_id, g_img)

        if meme_path is not None:
            if self.channel.channel_name != "cli" and not self._pending_inbox.get(session_id):
                await asyncio.sleep(0.45)
            await self.channel.send_image(session_id, meme_path)

        if voice_task is not None and send_text_with_voice:
            audio_path = await voice_task
            if audio_path is not None:
                voice_sent = await self.channel.send_voice(session_id, audio_path)
        if audio_path is not None and not voice_sent:
            logger.info("[voice] 当前通道不支持发语音，音频已保存至 %s", audio_path)
        return "[发送了一个表情包]" if sticker_only else reply_text

    async def _refresh_llm_daily_life(self) -> None:
        from .bili_surf import load_bili_surf_cache

        city = (self.memory.get_kv("weather_city") or "").strip()
        w_hint = ""
        if city:
            proxy = self.config.https_proxy or self.config.http_proxy
            w_hint = await asyncio.to_thread(fetch_weather_sync, city, timeout=4.0, proxy=proxy)
        cache = load_bili_surf_cache(self.config.root_dir)
        hots = list(cache.get("hot_words") or [])[:5]
        await maybe_generate_llm_daily_life(
            self.config.root_dir, self.llm, weather_hint=w_hint, bili_hots=hots
        )

    def _maybe_render_life_card(self, beat: dict) -> Path | None:
        ck = str((beat or {}).get("card_kind") or "").strip().lower()
        out_dir = self.config.resolve_path("data/life_cards")
        if ck == "val":
            return render_val_match_card(beat, out_dir)
        if ck == "code":
            txt = str(beat.get("text") or "")
            is_fixed = any(k in txt for k in ("搞定", "天才", "跑通", "修顺", "舒适"))
            lines = (
                ["$ python tool.py", "✔ fixed in 1 line (missing comma)", "All checks passed in 0.42s"]
                if is_fixed
                else ["$ python tool.py", "Traceback (most recent call last):", "SyntaxError: invalid syntax at line 42"]
            )
            return render_code_terminal_card(str(beat.get("arc_topic") or "kimi — terminal"), lines, is_fixed, out_dir)
        if ck == "music":
            return render_music_share_card(
                str(beat.get("arc_topic") or "深夜单曲循环"),
                "氢基米耳机电台",
                str(beat.get("text") or "单曲循环中")[:26],
                out_dir,
            )
        return render_life_note_card(
            str(beat.get("label") or "此刻"),
            str(beat.get("arc_topic") or "今日碎片"),
            str(beat.get("text") or ""),
            str(beat.get("mood") or "happy"),
            out_dir,
        )

    async def _try_send_poke_first(self, session_id: str, is_group: bool, impulse: dict) -> bool:
        """第二层「先甩图戳人，回话再倒苦水」：先发一张表情包或短戳词，把完整冲动暂存待续。"""
        if self.channel.channel_name == "cli":
            return False
        mood = str(impulse.get("mood") or "happy")
        meme_cat = str(impulse.get("meme_cat") or mood)
        meme_p = (
            self.memes.pick_poke_meme(session_id, mood_tag=meme_cat)
            if hasattr(self.memes, "pick_poke_meme")
            else self.memes.pick_meme(
                session_id=session_id,
                raw_reply=f"[meme:{meme_cat}]",
                user_text="",
                reply_text="",
                mood_tag=mood,
            )
        )
        if meme_p is not None and meme_p.is_file():
            await self.channel.send_image(session_id, meme_p)
            self.memory.add_message(session_id, "assistant", "[发了张表情包探头戳人]")
        else:
            poke = random.choice(("喂喂", "人呢", "在不在呀", "戳戳"))
            await self.channel.send_text(session_id, poke)
            self.memory.add_message(session_id, "assistant", poke)
        self.proactive.stash_deferred_impulse(session_id, impulse, ttl_sec=2700.0)
        self._open_proactive_reply_window(session_id, is_group=is_group)
        logger.info("[proactive/poke_first] 已先发图戳人并暂存冲动 session=%s", session_id)
        return True

    async def _try_send_memory_surf(self, session_id: str, is_group: bool, impulse: dict) -> bool:
        """第三层「顺着好友记忆野生安利 B 站视频」：搜未发过的高播视频，先甩卡片再补带挂念感的吐槽。"""
        kw = str(impulse.get("keyword") or "").strip()
        if not kw or self.channel.channel_name == "cli":
            return False
        videos = await asyncio.to_thread(
            search_bili_videos_sync, kw, self.config.root_dir, limit=6, fetch_covers=False
        )
        sent_set = set(load_sent_bvids(self.memory))
        chosen = next((v for v in videos if v.get("bvid") and str(v["bvid"]) not in sent_set), None)
        if not chosen:
            return False
        card_path = await asyncio.to_thread(
            render_bili_card_image, chosen, self.config.resolve_path("data/bili_cards")
        )
        target_user = str(impulse.get("target_user") or "").strip() if is_group else ""
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人损友，自称“我”）。你刷 B 站时碰巧刷到一条很对对方胃口的视频，顺手发过来。\n"
            "写 1~2 句极其自然的简短安利/吐槽（18~45字），严禁把系统给的兴趣词加引号生硬念出来穿帮，不要复读完整标题，不要自己加 @ 或网址。"
        )
        reaction = ""
        try:
            res = await self.llm.generate(
                system_prompt=sys_p,
                history=[],
                user_message=ChatMessage(
                    role="user",
                    content=f"参考方向：{kw}\n视频标题：{chosen.get('title')}\nUP主：{chosen.get('owner')}",
                    session_id=session_id,
                ),
            )
            reaction = clean_reply_text(res.text)
        except Exception:
            pass
        if not reaction:
            reaction = "刚摸鱼刷到这期感觉巨对胃口，顺手甩给你看两眼"
        url = str(chosen.get("url") or "").strip()
        segs = split_media_comment_segments(reaction, url)
        if card_path is not None and card_path.is_file():
            await self.channel.send_image(session_id, card_path)
            if self._can_human_delay():
                await self._interruptible_sleep(session_id, random.uniform(1.6, 2.8))
        for idx, seg in enumerate(segs):
            if idx > 0 and self._can_human_delay():
                await self._interruptible_sleep(session_id, random.uniform(0.8, 1.4))
            if idx == 0 and target_user:
                await self.channel.send_text_at(session_id, seg, at_user=target_user)
            else:
                await self.channel.send_text(session_id, seg)
        record_sent_bvid(self.memory, str(chosen.get("bvid") or ""))
        self.memory.set_kv(f"proactive_mem_surf_ts:{session_id}", f"{time.time():.0f}")
        self.memory.add_message(session_id, "assistant", f"[顺着记忆安利B站视频《{chosen.get('title', '')}》] {reaction}")
        self._open_proactive_reply_window(session_id, is_group=is_group)
        logger.info("[proactive/memory_surf] 已顺着记忆(%s)野生安利 session=%s", kw, session_id)
        return True

    def _open_proactive_reply_window(self, session_id: str, *, is_group: bool) -> None:
        if not is_group:
            return
        if hasattr(self.channel, "mark_proactive_window"):
            self.channel.mark_proactive_window(session_id, 150.0)
        if hasattr(self.channel, "get_group_mode") and hasattr(self.channel, "mark_group_engaged"):
            if self.channel.get_group_mode(session_id) in {"smart", "free"}:
                self.channel.mark_group_engaged(session_id)

    async def _try_send_proactive_sing(self, session_id: str, *, is_group: bool = False) -> bool:
        """偶发主动分享一段 15 秒左右练歌副歌片段（宿主机 RVC 在线才发，离线静默回退文字）。"""
        if self.channel.channel_name in {"cli", "fake"} or self._sing_lock.locked():
            return False
        timbre = self.voice.get_session_timbre(session_id)
        async with self._sing_lock:
            ok, wav_bytes, meta, _err = await asyncio.to_thread(
                self._call_host_sing_sync, "", None, timbre, "acappella"
            )
        if not ok or not wav_bytes:
            return False
        out_dir = self.config.resolve_path("data/sing_out")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"proactive_sing_{int(time.time())}.wav"
        out_path.write_bytes(wav_bytes)
        old_pro = sorted(out_dir.glob("proactive_sing_*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in old_pro[10:]:
            old.unlink(missing_ok=True)
        title = str(meta.get("title") or meta.get("query") or "").strip()
        intro = random.choice((
            f"刚顺了一遍《{title}》副歌，你听听怪不怪" if title else "刚偷摸顺了段副歌，你听听怪不怪",
            f"突然手痒录了段《{title}》，给你听两耳" if title else "突然手痒哼了一小段，给你听两耳",
            f"刚才在哼《{title}》感觉这段还行，发你验收下" if title else "刚才在哼歌感觉这段还行，发你验收下",
        ))
        sent_v = await self.channel.send_voice(session_id, out_path)
        if not sent_v:
            return False
        if self._can_human_delay():
            await self._interruptible_sleep(session_id, random.uniform(1.2, 2.2))
        await self.channel.send_text(session_id, intro)
        self.memory.set_kv(f"proactive_sing_ts:{session_id}", f"{time.time():.0f}")
        self.memory.add_message(session_id, "assistant", f"[主动分享练歌片段] {intro}")
        self._open_proactive_reply_window(session_id, is_group=is_group)
        logger.info("[proactive] 已主动分享练歌片段 session=%s title=%s", session_id, title or "随机")
        return True

    async def _trigger_proactive_test_now(self, target: str = "", kind: str = "auto") -> None:
        """响应宿主机控制台「立刻冒个泡试试」指令，按指定会话与冲动类型在微信发出真实测试冒泡。"""
        sid = (target or "").strip()
        if not sid:
            chats = [str(c).strip() for c in (getattr(self.channel, "listen_chats", None) or self.config.wx4_listen_chats or []) if str(c).strip() and str(c).strip() != "文件传输助手"]
            sid = chats[0] if chats else ""
        if not sid:
            metas = sorted(
                (m for m in self.memory.list_sessions_meta() if str(m.get("session_id") or "").lower() not in {"local_user", "cli", "__warmup__"}),
                key=lambda m: float(m.get("last_user_at") or 0.0),
                reverse=True,
            )
            sid = str(metas[0]["session_id"]) if metas else ""
        if not sid:
            logger.warning("[proactive/test] 未找到可用目标会话")
            return
        is_group = self._is_group_session(sid)
        sender_name = ""
        for m in self.memory.list_sessions_meta():
            if str(m.get("session_id") or "") == sid:
                sender_name = str(m.get("sender_name") or "")
                break
        conf = self.proactive.load_settings()
        k = (kind or "auto").strip().lower()
        excuse = self.proactive.pick_excuse(conf)
        if k and k != "auto":
            from .daily_life import get_current_life_beat

            imp: dict = {"kind": k, "excuse": excuse}
            if k == "life_arc":
                beat = get_current_life_beat(self.config.root_dir)
                imp.update({"beat": beat, "mood": beat.get("mood") or "happy", "meme_cat": beat.get("meme_cat") or "", "force_card": True})
            elif k == "poke_first":
                beat = get_current_life_beat(self.config.root_dir)
                imp = {"kind": "life_arc", "poke_first": True, "beat": beat, "excuse": excuse, "mood": beat.get("mood") or "happy", "meme_cat": beat.get("meme_cat") or ""}
            elif k == "memory_surf":
                ms = self.proactive._pick_memory_surf_target(sid, is_group) or {"keyword": "瓦罗兰特", "target_user": ""}
                imp.update(ms)
            self.proactive._pending_impulse[sid] = imp
        await self._send_proactive(sid, sender_name or sid, is_group, excuse)

    async def _send_proactive(
        self, session_id: str, sender_name: str, is_group: bool, excuse: str
    ) -> None:
        async with self._lock_for(session_id):
            await self._send_proactive_unlocked(session_id, sender_name, is_group, excuse)

    async def _send_proactive_unlocked(
        self,
        session_id: str,
        sender_name: str,
        is_group: bool,
        excuse: str,
        *,
        allow_poke_first: bool = True,
    ) -> None:
        impulse = self.proactive.pop_pending_impulse(session_id) or self.proactive.pick_impulse(
            session_id, sender_name, is_group, self.proactive.load_settings()
        )
        kind = str(impulse.get("kind") or "casual")
        if kind == "sing_snippet":
            if await self._try_send_proactive_sing(session_id, is_group=is_group):
                return
            kind = "casual"
        if kind == "memory_surf":
            if await self._try_send_memory_surf(session_id, is_group, impulse):
                return
            kind = "casual"
        if allow_poke_first and impulse.get("poke_first") and kind in {"life_arc", "casual"}:
            if await self._try_send_poke_first(session_id, is_group, impulse):
                return

        history = self.memory.get_recent_messages(
            session_id, max_turns=min(8, self.config.max_history_turns)
        )
        rel_subject = sender_name or session_id
        memories = self.memory.recall_memories(
            session_id, excuse, limit=8, sender_name=sender_name, is_group=is_group
        )
        rel_hint = self.memory.format_relationship_hint(session_id, rel_subject)
        rem_hint = self._format_remark_hint(session_id, rel_subject, is_group=is_group)
        if rem_hint:
            rel_hint = f"{rel_hint}\n{rem_hint}" if rel_hint else rem_hint
        p_extras = [self.memes.build_prompt_hint(session_id)]
        p_life = format_daily_life_prompt_hint(self.config.root_dir)
        if p_life:
            p_extras.append(p_life)

        p_ev_id: int | None = None
        pre_card_path: Path | None = None
        rich_gossip_key = ""
        if kind == "afterthought":
            trigger_prompt = (
                "（系统触发：余温回马枪。你和对方几分钟前刚聊完，现在突然回过味来想补一句短话，"
                "例如「诶对了刚突然想起来……」「越想刚才你说的那个越好笑」或补一个精准槽点。"
                "控制在 1 句 10~32 字，极度自然，绝不寒暄问好。）"
            )
        elif kind == "followup" and impulse.get("event_id"):
            p_ev_id = int(impulse["event_id"])
            p_extras.append(
                "## 可优先随口关心的近事（对方刚提过不久，顺嘴追问一句最自然）\n"
                f"- {impulse.get('event_date', '')} 记下：{impulse.get('event_fact', '')}"
            )
            trigger_prompt = (
                "（系统触发：想起对方之前提过的近事。请像熟人朋友突然想起来一样，用 1~2 句轻松口语自然顺嘴问一句进展，"
                "不要像客服回访，不要写长篇大论。）"
            )
        elif kind == "life_arc" and isinstance(impulse.get("beat"), dict):
            beat = impulse["beat"]
            card_prob = float(self.proactive.load_settings().get("life_card_probability", 0.70))
            if self.channel.channel_name != "cli" and (impulse.get("force_card") or random.random() < card_prob):
                pre_card_path = await asyncio.to_thread(self._maybe_render_life_card, beat)
            meme_tip = "" if pre_card_path else (f"，情绪对得上可在末尾附 `[meme:{beat.get('meme_cat')}]`" if beat.get("meme_cat") else "")
            rip_from = str(beat.get("ripple_from") or "").strip()
            rip_line = f"\n- 因果来源：之前和「{rip_from}」聊起后被种草才打算去做的（顺口自然呼应一下）" if rip_from else ""
            p_extras.append(
                "## 此刻刚发生想吐槽/炫耀的日常小事\n"
                f"- 主题：{beat.get('arc_topic') or '今日碎片'}\n"
                f"- 刚发生：{beat.get('text', '')}{rip_line}"
            )
            trigger_prompt = (
                f"（系统触发：分享欲上来了。请顺着「此刻刚发生的日常小事」用 1~2 句活人微信口语随口吐槽、炫耀或碎碎念"
                f"（不要生硬问「你在干嘛」{meme_tip}），像真朋友冒泡一样松弛。）"
            )
        elif kind == "hot_gossip":
            rich = await asyncio.to_thread(pick_rich_hot_gossip, self.config.root_dir, self.memory, session_id)
            if rich:
                rich_gossip_key = str(rich.get("key") or "")
                hls = list(rich.get("hot_comments") or []) or ([str(rich.get("summary") or "")] if rich.get("summary") else [])
                if self.channel.channel_name != "cli":
                    pre_card_path = await asyncio.to_thread(
                        render_gossip_card,
                        str(rich.get("source_label") or "今日热议"),
                        str(rich.get("title") or ""),
                        hls,
                        self.config.resolve_path("data/life_cards"),
                    )
                p_extras.append(
                    f"## 刚刷到的有血有肉吃瓜素材（{rich.get('source_label', '')}）\n"
                    f"- 标题：{rich.get('title', '')}\n"
                    + (f"- 摘要：{rich.get('summary', '')}\n" if rich.get("summary") else "")
                    + ("- 神评：" + " / ".join(hls) if hls else "")
                )
            elif impulse.get("hot_topic"):
                p_extras.append(f"## 刚刷到的热梗/圈子瓜\n- {impulse['hot_topic']}")
            trigger_prompt = (
                "（系统触发：刚刷到一个好玩的瓜想开团。你刚把吃瓜截图甩进了聊天里，紧接着补 1~2 句主观锐评或吐槽，"
                "像损友顺手吃瓜一样自然，绝不写成新闻播报或附带网址。）"
            )
        else:
            p_evs = self.memory.get_recent_followup_events(
                session_id, sender_name=sender_name, is_group=is_group, limit=1
            )
            if p_evs:
                p_ev_id = int(p_evs[0]["id"])
                p_extras.append(
                    "## 可优先随口关心的近事（对方前几天刚提过，用来自然开场极佳）\n"
                    f"- {p_evs[0]['date_str']} 记下：{p_evs[0]['fact']}"
                )
            trigger_prompt = (
                f"（系统触发：距离上次聊天过了一会儿。请结合日常状态或参考「{excuse}」自然发 1~2 句简短微信冒泡，"
                "保持熟人朋友的松弛感，绝不写长篇大论。）"
            )

        prefer_voice = bool(impulse.get("prefer_voice"))
        if prefer_voice:
            trigger_prompt += "（本条打算直接发 3~6 秒短语音碎碎念，控制在 14~36 字纯口语，不要颜文字和网址。）"

        system_prompt = build_system_instruction(
            self.config.load_persona(),
            memories,
            sender_name=sender_name,
            is_group=is_group,
            extra_hint="\n\n".join(p for p in p_extras if p),
            relationship_hint=rel_hint,
        )
        result = await self.llm.generate(
            system_prompt=system_prompt,
            history=history,
            user_message=ChatMessage(role="user", content=trigger_prompt, session_id=session_id),
        )
        mood = extract_mood_tag(result.text) or str(impulse.get("mood") or "") or None
        cleaned = clean_reply_text(result.text)
        if not cleaned:
            return
        if not mood:
            rel_state = self.memory.get_relationship_state(session_id, rel_subject)
            mood = VoicePipeline.infer_fallback_mood(
                cleaned,
                anger=float(rel_state.get("anger") or 0.0),
                deep_night=is_deep_night(),
            )
        logger.info("[proactive/%s] 主动分享 session=%s (voice=%s, card=%s): %s", kind, session_id, prefer_voice, bool(pre_card_path), cleaned[:80])
        if pre_card_path is not None and pre_card_path.is_file():
            await self.channel.send_image(session_id, pre_card_path)
            if self._can_human_delay():
                await self._interruptible_sleep(session_id, random.uniform(1.5, 2.8))
        await self._deliver_reply(
            session_id, "", result.text, cleaned, mood, force_voice=prefer_voice
        )
        self._open_proactive_reply_window(session_id, is_group=is_group)
        self.memory.add_message(session_id, "assistant", cleaned)
        if p_ev_id is not None:
            self.memory.mark_event_followed(p_ev_id)
        if kind == "life_arc" and impulse.get("beat_kv_key"):
            self.memory.set_kv(str(impulse["beat_kv_key"]), "1")
        if kind == "hot_gossip":
            hk = rich_gossip_key or str(impulse.get("hot_key") or "")
            if hk:
                self.proactive.mark_hot_gossip_used(session_id, hk)

    async def _send_reminder_due(self, item: dict) -> None:
        sid = str(item["session_id"])
        sender = str(item.get("sender_name") or "")
        is_group = bool(item.get("is_group"))
        content = str(item.get("content") or "时间到了")
        if content == "时间到了":
            body = random.choice(("喂到点啦，别忘了你刚才定好的事", "时间到啦，快去忙你说的那事吧"))
        else:
            body = random.choice((
                f"喂到点啦，快去{content}吧，别又忘了",
                f"时间到！快去{content}，我可准时喊你了",
                f"叮~ 到点该{content}了，别摸鱼啦",
            ))
        async with self._lock_for(sid):
            if is_group and sender:
                await self.channel.send_text_at(sid, body, at_user=sender)
            else:
                await self._deliver_reply(sid, content, body, body, "happy", allow_casual_quirks=False)
            self.memory.add_message(sid, "assistant", body)

    async def _send_daily_newspaper(self, sid: str, *, unlocked: bool = False) -> None:
        now = datetime.datetime.now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        logs = self.memory.get_group_log(sid, limit=120, since_ts=day_start)
        if not logs:
            if unlocked:
                await self.channel.send_text(sid, "今天群里安静得像荒漠，连小报都编不出来 -_-")
            return
        top = self.memory.get_group_top_speakers(sid, day_start, limit=3)
        top_txt = "、".join(f"{name}({cnt}条)" for name, cnt in top)
        quotes = self.memory.list_quotes(sid, limit=3)
        q_txt = "；".join(f"【{q['author']}】「{q['quote']}」" for q in quotes if q["created_at"] >= day_start)
        body = [f"今日发言排行：{top_txt}"]
        if q_txt:
            body.append(f"今日新入典黑历史：{q_txt}")
        body.append("今日群聊摘录：")
        body.extend(f"{r['sender_name']}: {r['content']}" for r in logs[-60:])
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的群聊损友，自称“我”），请写一份简短轻松有趣的《今日群聊小报》（总计 4~6 行）：\n"
            "1) 调侃今日水群王；2) 2~3 条今天群里的主要乐子/大瓜；3) 如有今日黑历史顺嘴提一句；末尾自然催睡。"
        )
        res = await self.llm.generate(
            system_prompt=sys_p,
            history=[],
            user_message=ChatMessage(role="user", content="\n".join(body)),
        )
        cleaned = clean_reply_text(res.text)
        if not cleaned:
            return
        if unlocked:
            await self.channel.send_text(sid, cleaned)
        else:
            async with self._lock_for(sid):
                await self.channel.send_text(sid, cleaned)
        self.memory.add_message(sid, "assistant", cleaned)

    async def _send_morning_weather(self, sid: str, city: str, *, unlocked: bool = False) -> None:
        proxy = self.config.https_proxy or self.config.http_proxy
        fact = await asyncio.to_thread(fetch_weather_sync, city, timeout=5.5, proxy=proxy)
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人朋友，自称“我”），请用 1~2 句简短微信口语播报今日天气并给穿衣/带伞提醒，"
            "自然暖心，绝不要客服腔。"
        )
        prompt = f"天气实况：{fact}" if fact else f"请查一下「{city}」今天的天气并简短提醒穿衣带伞\n[ALLOW_WEB_SEARCH]"
        res = await self.llm.generate(
            system_prompt=sys_p,
            history=[],
            user_message=ChatMessage(role="user", content=prompt, session_id=sid),
        )
        cleaned = clean_reply_text(res.text)
        if not cleaned:
            return
        if unlocked:
            await self.channel.send_text(sid, cleaned)
        else:
            async with self._lock_for(sid):
                await self.channel.send_text(sid, cleaned)
        self.memory.add_message(sid, "assistant", cleaned)

    async def _send_subscription_update(self, sub: dict) -> None:
        sid = str(sub["session_id"])
        topic = str(sub["topic"])
        sys_p = (
            "[UTILITY_TASK]\n你是氢基米（俏皮随和的活人朋友，自称“我”）。请联网查询该订阅话题今天或近期是否有真正值得播报的新赛程/大新闻：\n"
            "- 如果有明确最新动态或即将开打的比赛，用 1~2 句简短微信口语提醒群友/用户（不贴网址）。\n"
            "- 如果今天没有新消息或无关紧要，只输出 `[NO_NEWS]` 三个字，绝不硬凑废话！"
        )
        res = await self.llm.generate(
            system_prompt=sys_p,
            history=[],
            user_message=ChatMessage(role="user", content=f"订阅话题：{topic}\n[ALLOW_WEB_SEARCH]", session_id=sid),
        )
        cleaned = clean_reply_text(res.text)
        if not cleaned or "[NO_NEWS]" in cleaned.upper() or "NO_NEWS" in cleaned.upper():
            return
        async with self._lock_for(sid):
            await self.channel.send_text(sid, cleaned)
        self.memory.add_message(sid, "assistant", cleaned)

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
            await self.channel.send_text(sid, "哈欠~ 刚刚去补了个妆，我回来啦！")
        except Exception as exc:
            logger.debug("[update] 重启完成回执发送失败: %s", exc)

    def _get_owner_bio(self, session_id: str, subject: str) -> str:
        sid = str(session_id or "").strip()
        subj = str(subject or "").strip()
        prof = self.user_profiles.get(f"{sid}::{subj}") or self.user_profiles.get(subj) or {}
        return str(prof.get("bio") or "").strip() if isinstance(prof, dict) else ""

    def _schedule_relationships_sync(self) -> None:
        if self.channel.channel_name in {"cli", "fake"} or not self._has_host_gateway():
            return
        try:
            asyncio.get_running_loop().create_task(asyncio.to_thread(self._sync_relationships_sync))
        except RuntimeError:
            pass

    async def _run_rel_profile_rebuild(self) -> None:
        if self._rel_rebuild_lock.locked():
            return
        async with self._rel_rebuild_lock:
            n = await self.memory_extractor.rebuild_all_profiles()
            logger.info("[rel] 批量提炼 AI 印象档案完成，共更新 %d 份", n)
            if self.channel.channel_name not in {"cli", "fake"} and self._has_host_gateway():
                await asyncio.to_thread(self._sync_relationships_sync)

    def _format_remark_hint(self, session_id: str, subject: str, *, is_group: bool) -> str:
        """生成允许称呼的自定义备注、人物设定与群氛围提示（默认不暴露仅面板用的备注名，并明确填写者视角）。"""
        parts: list[str] = []
        sid = str(session_id or "").strip()
        subj = str(subject or "").strip()
        key = f"{sid}::{subj}"
        u_rem = self.user_remarks.get(key) or self.user_remarks.get(subj) or ""
        prof = self.user_profiles.get(key) or self.user_profiles.get(subj) or {}
        call_ok = bool(prof.get("call_in_chat")) if isinstance(prof, dict) else False
        bio = str(prof.get("bio") or "").strip() if isinstance(prof, dict) else ""
        admins = [str(a).strip() for a in (self.config.admin_users or []) if str(a).strip()]
        owner_ref = f"「{'/'.join(admins)}」" if admins else "后台管理员"
        if u_rem and call_ok and u_rem != subj:
            parts.append(f"- 聊天时你可以自然用「{u_rem}」来称呼当前说话的对方（原微信名 {subj}）")
        if bio:
            parts.append(
                f"- 关于当前说话人（{subj}）的背景档案（由{owner_ref}在后台按自己口吻填写，供你氢基米认识对方；"
                f"若档案里写到“我/我的”，指的是{owner_ref}本人而不是你氢基米自己，例如“我的高中同学”即“{owner_ref}的高中同学”；"
                f"请自然内化对方的身份、兴趣爱好与相处分寸，绝不要把{owner_ref}的亲友同学认成你自己的，也不要生硬念出档案原文）：{bio}"
            )
        if is_group:
            roster: list[str] = []
            prefix = f"{sid}::"
            for rk, rv in self.user_remarks.items():
                if not rk.startswith(prefix):
                    continue
                mem_nick = rk[len(prefix) :].strip()
                if not mem_nick or mem_nick == subj:
                    continue
                mprof = self.user_profiles.get(rk) or self.user_profiles.get(mem_nick) or {}
                if not (isinstance(mprof, dict) and bool(mprof.get("call_in_chat"))):
                    continue
                mbio = str(mprof.get("bio") or "").strip()[:48]
                item = f"微信名「{mem_nick}」= {rv}" + (f"（{mbio}）" if mbio else "")
                roster.append(item)
                if len(roster) >= 8:
                    break
            if roster:
                parts.append(
                    f"- 本群其他熟人对照（群友互相喊真名/外号或前情里出现时据此认人，括号内“我/我的”指{owner_ref}本人，不要念出对照表）："
                    + "；".join(roster)
                )
            g_note = self.group_notes.get(sid) or ""
            if g_note:
                parts.append(
                    f"- 当前群聊的定位与氛围设定（由{owner_ref}按自己口吻填写，其中“我/我的”指{owner_ref}本人）：{g_note}"
                    "（自然贴合群氛围聊天即可，不要念出设定本身）"
                )
        return "\n".join(parts)

    def apply_group_settings(self, data: dict, *, is_initial: bool = False) -> None:
        if not isinstance(data, dict):
            return
        ch = self.channel
        upd_at = int(data.get("updated_at") or 0)
        group_changed = (upd_at != self._last_group_updated_at) and not (is_initial and upd_at == 0)
        self._last_group_updated_at = upd_at
        if group_changed:
            raw_mode = str(data.get("group_reply_mode") or "").strip().lower()
            if raw_mode in {"at_only", "smart", "free"}:
                if hasattr(ch, "group_reply_mode"):
                    ch.group_reply_mode = raw_mode
                if hasattr(ch, "group_at_only"):
                    ch.group_at_only = (raw_mode == "at_only")
                if hasattr(ch, "_group_free_chat") and isinstance(ch._group_free_chat, dict):
                    ch._group_free_chat.clear()
                if hasattr(ch, "_group_mode_overrides") and isinstance(ch._group_mode_overrides, dict):
                    ch._group_mode_overrides.clear()
            elif "group_at_only" in data and hasattr(ch, "group_at_only"):
                new_at_only = bool(data["group_at_only"])
                if getattr(ch, "group_at_only", None) != new_at_only or upd_at > 0:
                    ch.group_at_only = new_at_only
                    if hasattr(ch, "group_reply_mode"):
                        ch.group_reply_mode = "at_only" if new_at_only else "free"
                    if hasattr(ch, "_group_free_chat") and isinstance(ch._group_free_chat, dict):
                        ch._group_free_chat.clear()
                    if hasattr(ch, "_group_mode_overrides") and isinstance(ch._group_mode_overrides, dict):
                        ch._group_mode_overrides.clear()
            if isinstance(data.get("group_overrides"), dict):
                for gname, val in data["group_overrides"].items():
                    g = str(gname or "").strip()
                    if not g:
                        continue
                    if isinstance(val, str) and val.lower() in {"at_only", "smart", "free"}:
                        m = val.lower()
                        if hasattr(ch, "_group_mode_overrides"):
                            ch._group_mode_overrides[g] = m
                        if hasattr(ch, "_group_free_chat"):
                            ch._group_free_chat[g] = (m == "free")
                    elif isinstance(val, bool):
                        if hasattr(ch, "_group_mode_overrides"):
                            ch._group_mode_overrides[g] = "free" if val else "at_only"
                        if hasattr(ch, "_group_free_chat"):
                            ch._group_free_chat[g] = val
        if "group_chime_level" in data and hasattr(ch, "set_chime_level"):
            ch.set_chime_level(str(data["group_chime_level"]))
        else:
            if "group_chime_in" in data and hasattr(ch, "group_chime_in"):
                ch.group_chime_in = bool(data["group_chime_in"])
            if "group_chime_prob" in data and hasattr(ch, "group_chime_prob"):
                ch.group_chime_prob = max(0.0, min(1.0, float(data["group_chime_prob"])))
        if "recall_catch_mode" in data and hasattr(ch, "set_recall_mode"):
            ch.set_recall_mode(str(data["recall_catch_mode"]))
        if "pat_reply_enabled" in data and hasattr(ch, "_pat_enabled"):
            ch._pat_enabled = bool(data["pat_reply_enabled"])
        if "split_reply" in data:
            self.config.split_reply = bool(data["split_reply"])
        if "image_gen_daily_limit" in data:
            self.config.image_gen_daily_limit = max(0, int(data["image_gen_daily_limit"]))
        if "bili_surf_group" in data:
            self.bili_surf_group = bool(data["bili_surf_group"])
        if "bili_surf_dm" in data:
            self.bili_surf_dm = bool(data["bili_surf_dm"])
        if "bili_auto_share" in data:
            self.bili_auto_share = bool(data["bili_auto_share"])
        if "bili_share_daily_limit" in data:
            self.bili_share_daily_limit = max(0, min(5, int(data["bili_share_daily_limit"])))
        if "bili_share_target" in data:
            self.bili_share_target = str(data.get("bili_share_target") or "").strip()
        if "bili_share_at" in data:
            self.bili_share_at = str(data.get("bili_share_at") or "").strip()
        if isinstance(data.get("user_remarks"), dict):
            self.user_remarks = {
                str(k).strip(): str(v).strip()
                for k, v in data["user_remarks"].items()
                if str(k).strip() and str(v).strip()
            }
        if isinstance(data.get("user_profiles"), dict):
            cleaned_prof: dict[str, dict] = {}
            for k, v in data["user_profiles"].items():
                kk = str(k or "").strip()
                if kk and isinstance(v, dict):
                    call_on = bool(v.get("call_in_chat", False))
                    bio = str(v.get("bio") or "").strip()
                    if call_on or bio:
                        cleaned_prof[kk] = {"call_in_chat": call_on, "bio": bio}
            self.user_profiles = cleaned_prof
        if isinstance(data.get("group_remarks"), dict):
            self.group_remarks = {
                str(k).strip(): str(v).strip()
                for k, v in data["group_remarks"].items()
                if str(k).strip() and str(v).strip()
            }
        if isinstance(data.get("group_notes"), dict):
            self.group_notes = {
                str(k).strip(): str(v).strip()
                for k, v in data["group_notes"].items()
                if str(k).strip() and str(v).strip()
            }
        prob = float(data["voice_probability"]) if "voice_probability" in data else None
        timbre = str(data["default_timbre"]) if data.get("default_timbre") else None
        if prob is not None or timbre is not None:
            self.voice.set_runtime_overrides(probability=prob, default_timbre=timbre)
        if data.get("voice_hotkey") and hasattr(self.channel, "voice_hotkey_override"):
            self.channel.voice_hotkey_override = str(data["voice_hotkey"]).strip().lower()
        am = str(data.get("audio_mode") or "").lower()
        if am == "on":
            self.voice.set_quiet_bypass(7200.0)
        elif am in {"off", "auto"}:
            self.voice.set_quiet_bypass(0.0)

    def _fetch_group_settings_sync(self) -> dict | None:
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base)
        if origin:
            from urllib.parse import urlencode

            chats_csv = ",".join(getattr(self.channel, "listen_chats", None) or self.config.wx4_listen_chats or [])
            qs = urlencode({"bot_alive": "1", "channel": self.channel.channel_name, "chats": chats_csv})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(f"{origin}/host/group_settings?{qs}", timeout=2.5) as resp:
                    if resp.status == 200:
                        return json.loads(resp.read().decode("utf-8", errors="replace"))
            except Exception:
                return None
        for rel_p in ("data/group_settings.json", "config/group_settings.json"):
            local_p = self.config.resolve_path(rel_p)
            if local_p.is_file():
                try:
                    return json.loads(local_p.read_text(encoding="utf-8"))
                except Exception:
                    return None
        return None

    def _sync_relationships_sync(self) -> None:
        """向宿主机网关上报全部用户好感度快照，并拉取控制台发出的手动微调指令。"""
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base)
        if not origin:
            return
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def _post(ack_id: int) -> list[dict]:
            from .daily_life import get_ongoing_hobbies
            from .soul import compute_relationship_stage

            raw_items = self.memory.list_all_relationships()
            for it in raw_items:
                sid_i = str(it.get("session_id") or "")
                subj_i = str(it.get("subject") or "")
                aff_i = int(it.get("affinity") or 55)
                turns_i = int(it.get("total_turns") or 0)
                ep_cnt = self.memory.count_episodic_memories(
                    sid_i, subj_i if sid_i != subj_i else "", is_group=(sid_i != subj_i)
                )
                leg_cnt = self.memory.count_session_history(sid_i) if (aff_i >= 75 and turns_i < 10) else 0
                st_code, st_lbl = compute_relationship_stage(aff_i, turns_i, ep_cnt, legacy_history_count=leg_cnt)
                it["stage"] = st_code
                it["stage_label"] = st_lbl
                if leg_cnt > turns_i:
                    it["total_turns"] = leg_cnt
            payload = {
                "items": raw_items,
                "persona_growth": {
                    "opinions": self.memory.list_bot_opinions(limit=12),
                    "hobbies": get_ongoing_hobbies(self.config.root_dir),
                },
                "ack_edit_id": ack_id,
            }
            req = urllib.request.Request(
                f"{origin}/host/relationships",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=2.5) as resp:
                if resp.status == 200:
                    d = json.loads(resp.read().decode("utf-8", errors="replace"))
                    return list(d.get("pending_edits") or [])
            return []

        try:
            with self._rel_sync_lock:
                pending = _post(0)
                if pending:
                    max_eid = 0
                    for ed in pending:
                        if not isinstance(ed, dict):
                            continue
                        eid = int(ed.get("edit_id") or 0)
                        max_eid = max(max_eid, eid)
                        sid = str(ed.get("session_id") or "").strip()
                        subj = str(ed.get("subject") or "").strip()
                        if sid and subj:
                            if ed.get("clear_ai_profile"):
                                self.memory.clear_user_ai_profile(sid, subj)
                                logger.info("[rel] 已同步宿主机控制台清除 AI 印象档案: %s/%s", sid, subj)
                            if ed.get("clear_bond_lore") or ed.get("clear_style_mirror"):
                                self.memory.update_soul_state(
                                    sid,
                                    subj,
                                    bond_lore=("" if ed.get("clear_bond_lore") else None),
                                    style_mirror=("" if ed.get("clear_style_mirror") else None),
                                )
                            if ed.get("affinity") is not None:
                                self.memory.set_relationship_affinity(
                                    sid,
                                    subj,
                                    int(ed.get("affinity", 55)),
                                    anger=(None if ed.get("anger") is None else float(ed.get("anger"))),
                                )
                                logger.info("[rel] 已同步宿主机控制台好感度调整: %s/%s -> %s", sid, subj, ed.get("affinity"))
                    if max_eid > 0:
                        _post(max_eid)
        except Exception:
            pass

    def _sync_bili_kb_sync(self) -> bool:
        """与宿主机网关双向合并 B 站图文记忆库（宿主机控制台学的梗与微信里学的梗 5 秒互通）。"""
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base)
        if not origin:
            return False
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            payload = {"items": load_bili_kb_raw(self.config.root_dir)}
            req = urllib.request.Request(
                f"{origin}/host/bili_kb",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=2.5) as resp:
                if resp.status == 200:
                    d = json.loads(resp.read().decode("utf-8", errors="replace"))
                    items = d.get("items") or []
                    if isinstance(items, list):
                        merge_bili_kb_items(self.config.root_dir, items)
                    self._last_bili_kb_ts = float(d.get("updated_at") or time.time())
                    return True
        except Exception:
            pass
        return False

    def _push_vm_log_sync(self) -> None:
        """增量把本机 logs/bot.log 最近 120 行镜像到宿主机 logs/vm_bot.log，方便宿主机免切屏排障。"""
        import json
        import urllib.request
        from .sync_client import derive_gateway_origin

        origin = derive_gateway_origin(self.config.openai_api_base)
        if not origin:
            return
        lp = self.config.root_dir / "logs" / "bot.log"
        if not lp.is_file():
            return
        try:
            st = lp.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if getattr(self, "_last_vm_log_sig", None) == sig:
                return
            with lp.open("rb") as f:
                f.seek(max(0, st.st_size - 40960))
                chunk = f.read().decode("utf-8", errors="replace")
            lines = chunk.splitlines()[-120:]
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                f"{origin}/host/vm_log",
                data=json.dumps({"lines": lines}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=2.0) as resp:
                if resp.status == 200:
                    self._last_vm_log_sig = sig
        except Exception:
            pass

    async def _group_settings_sync_loop(self) -> None:
        import json

        rel_pushed_once = False
        kb_synced_once = False
        while True:
            try:
                data = await asyncio.to_thread(self._fetch_group_settings_sync)
                await asyncio.to_thread(self._push_vm_log_sync)
                if isinstance(data, dict):
                    if (not rel_pushed_once) or int(data.get("rel_pending_count") or 0) > 0:
                        await asyncio.to_thread(self._sync_relationships_sync)
                        rel_pushed_once = True
                    host_kb_ts = float(data.get("bili_kb_updated_at") or 0.0)
                    if (not kb_synced_once) or host_kb_ts > self._last_bili_kb_ts:
                        if await asyncio.to_thread(self._sync_bili_kb_sync):
                            kb_synced_once = True
                    sync_tok = int(data.get("vm_sync_token") or 0)
                    if self._seen_sync_token is None:
                        self._seen_sync_token = sync_tok
                    elif sync_tok > self._seen_sync_token and not self._busy_sessions:
                        self._seen_sync_token = sync_tok
                        from .sync_client import derive_gateway_origin, sync_from_gateway

                        origin = derive_gateway_origin(self.config.openai_api_base)
                        ok_s, updated_s, summary_s = await asyncio.to_thread(
                            sync_from_gateway, self.config.root_dir, origin
                        )
                        logger.info("[sync] 收到宿主机远程推送更新: ok=%s updated=%d (%s)", ok_s, len(updated_s), summary_s)
                        if ok_s and updated_s:
                            self.restart_requested = True
                            if self.hard_exit_on_restart:
                                logging.shutdown()
                                os._exit(42)
                            asyncio.create_task(self.stop())
                            return
                    clean_for_sig = {
                        k: v for k, v in data.items()
                        if k not in {
                            "vm_sync_token", "rel_pending_count",
                            "bili_share_now_token", "bili_kb_updated_at", "rel_profile_refresh_token",
                            "proactive_config", "proactive_mtime", "proactive_test",
                        }
                    }
                    sig = json.dumps(clean_for_sig, sort_keys=True, ensure_ascii=False)
                    if sig != self._last_group_sync_sig:
                        first = not self._last_group_sync_sig
                        self._last_group_sync_sig = sig
                        self.apply_group_settings(data, is_initial=first)
                        logger.info(
                            "[sync] 已热同步宿主机群聊设置: at_only=%s chime=%s recall=%s pat=%s split=%s voice=%.0f%%",
                            data.get("group_at_only"), data.get("group_chime_in"),
                            data.get("recall_catch_mode"), data.get("pat_reply_enabled"),
                            data.get("split_reply"), float(data.get("voice_probability", 0.38)) * 100,
                        )
                    share_tok = int(data.get("bili_share_now_token") or 0)
                    if self._seen_bili_share_token is None:
                        self._seen_bili_share_token = share_tok
                    elif share_tok > self._seen_bili_share_token:
                        self._seen_bili_share_token = share_tok
                        logger.info("[bili] 收到宿主机控制台「立刻推一条视频」指令 token=%d", share_tok)
                        asyncio.create_task(self._send_bili_auto_share(manual=True))
                    rel_tok = int(data.get("rel_profile_refresh_token") or 0)
                    if self._seen_rel_rebuild_token is None:
                        self._seen_rel_rebuild_token = rel_tok
                    elif rel_tok > self._seen_rel_rebuild_token:
                        self._seen_rel_rebuild_token = rel_tok
                        logger.info("[rel] 收到宿主机控制台「立即提炼 AI 印象档案」指令 token=%d", rel_tok)
                        asyncio.create_task(self._run_rel_profile_rebuild())
                    p_mtime = float(data.get("proactive_mtime") or 0.0)
                    p_cfg = data.get("proactive_config")
                    if isinstance(p_cfg, dict) and p_mtime > 0 and p_mtime != self._seen_proactive_mtime:
                        self._seen_proactive_mtime = p_mtime
                        try:
                            p_file = self.config.resolve_path("config/proactive.json")
                            p_file.parent.mkdir(parents=True, exist_ok=True)
                            tmp_p = p_file.with_suffix(".tmp")
                            tmp_p.write_text(json.dumps(p_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                            tmp_p.replace(p_file)
                            self.proactive._next_idle_sec.clear()
                            logger.info("[sync] 已免重启热同步宿主机 proactive.json (mtime=%.3f)", p_mtime)
                        except Exception as exc:
                            logger.debug("[sync] 热写入 proactive.json 失败: %s", exc)
                    pt_obj = data.get("proactive_test") if isinstance(data.get("proactive_test"), dict) else {}
                    pt_tok = int(pt_obj.get("token") or 0)
                    if self._seen_proactive_test_token is None:
                        self._seen_proactive_test_token = pt_tok
                    elif pt_tok > self._seen_proactive_test_token:
                        self._seen_proactive_test_token = pt_tok
                        p_tgt = str(pt_obj.get("target") or "").strip()
                        p_kind = str(pt_obj.get("kind") or "auto").strip() or "auto"
                        logger.info("[proactive] 收到宿主机控制台「立刻冒个泡试试」token=%d target=%s kind=%s", pt_tok, p_tgt or "默认", p_kind)
                        asyncio.create_task(self._trigger_proactive_test_now(p_tgt, p_kind))
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(5.0)

    async def run(self) -> None:
        self.memory_extractor.set_loop(asyncio.get_running_loop())
        if self.channel.channel_name != "cli":
            self.proactive.start()
            self.reminders.start()
            self.daily_brief.start()
            self.bili_surf.start()
            asyncio.create_task(self._notify_post_update())
            self._group_sync_task = asyncio.create_task(self._group_settings_sync_loop())
        await self.channel.start(self.on_incoming)

    async def stop(self) -> None:
        if self._group_sync_task is not None:
            self._group_sync_task.cancel()
            try:
                await self._group_sync_task
            except asyncio.CancelledError:
                pass
            self._group_sync_task = None
        await self.bili_surf.stop()
        await self.daily_brief.stop()
        await self.reminders.stop()
        await self.memory_extractor.stop()
        await self.proactive.stop()
        await self.debouncer.cancel_all()
        await self.channel.stop()
        await self.llm.close()
