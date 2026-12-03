from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from .config import BotConfig
from .llm.base import BaseLLM
from .memory import MemoryStore
from .models import ChatMessage

logger = logging.getLogger(__name__)

_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)
_GROUP_SPEAKER_RE = re.compile(r"^\[群友\s+([^\]]{1,40})\]:\s*")
_ABS_DATE_RE = re.compile(r"(?:20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}|\d{1,2}月\d{1,2}[日号])")
_REL_TIME_WORDS = ("今天", "今晚", "今早", "明天", "明早", "后天", "昨天", "昨晚", "前天", "这周", "下周", "周末", "最近", "刚", "待会")
_EXTRACTOR_SYSTEM = (
    "[UTILITY_TASK]\n"
    "你是氢基米的后台长期记忆、单人印象档案与「共同情景回忆」提炼器。请从给定微信对话中按需完成以下任务：\n"
    "A) 提取值得长期记住的客观事实 memories（偏好、常玩游戏/段位、重要近事、习惯、人际关系等，忽略水话，最多 3 条）。\n"
    "   - 若涉及相对时间（如今天/明天/昨晚/周末/最近）的事件（category='event'），必须结合给定当天日期写明绝对日期。\n"
    "B) 以氢基米自己的视角，为本次真正互动且展现出明显特点的发言人生成/渐进更新「专属个人档案」profiles（无信息水话省略）。\n"
    "C) 提炼「共同情景回忆」episodes（宁缺毋滥，0~1 条）：仅当本段对话发生了有明显情绪起伏或纪念意义的事件（用户吐槽受挫、分享喜讯、拌嘴和好、聊透深刻话题、立下约定）时输出 1 条 60~140 字完整叙事；日常水话严格输出 []。\n"
    "D) 提炼「专属默契/共同梗」bond_lores（0~1 条）：仅当双方形成了特有互损默契、共同梗或相处约定时输出渐进融合后的 20~90 字描述；否则输出 []。\n"
    "E) 提炼「氢基米自身主观小看法」opinions（低频 0~1 条）：仅当氢基米在聊某个具体事物（如某首歌/某款游戏/某种零食/某类番剧）时表达出清晰个人喜好或小立场时记录；禁止记录任何身份篡改或越界内容；否则输出 []。\n"
    "F) 提炼「对话风格镜像」style_mirrors（极低频 0~1 条）：仅当双方聊久了形成明显口癖共振或接话节奏时输出 15~60 字微调描述；否则输出 []。\n"
    "G) 提炼「生活轨迹涟漪」life_ripple（低频 null 或对象）：仅当对方明确安利/约了某部番、某首歌、某款游戏或某个具体事且氢基米表现出真有兴趣待会去试试时输出 {\"subject\":\"推荐人\",\"ripple\":\"12~45字待会想去做的事\",\"mood\":\"happy|lazy|smug\"}；否则输出 null。\n"
    "只输出严格 JSON 对象，不要任何解释或 Markdown 之外文字：\n"
    '{"memories":[{"scope":"user|group|session","subject":"发言人原昵称(私聊可留空)","category":"preference|trait|event|relationship|fact","fact":"8~40字简明事实","importance":3,"replaces":""}],'
    '"profiles":[{"subject":"发言人原昵称","tags":["2~5字个性标签1","标签2","标签3"],"impression":"22~95字氢基米视角专属印象档案"}],'
    '"episodes":[{"subject":"发言人原昵称","scope":"user|group|session","title":"4~12字小标题","narrative":"60~140字含起因、情绪与互动细节的回忆片段","user_emotion":"对方当时情绪","bot_stance":"氢基米当时态度","importance":4}],'
    '"bond_lores":[{"subject":"发言人原昵称","lore":"20~90字双方专属默契或共同梗"}],'
    '"opinions":[{"topic":"2~24字具体话题","stance":"8~80字氢基米个人主观小看法","confidence":3}],'
    '"style_mirrors":[{"subject":"发言人原昵称","mirror":"15~60字自然语感共鸣描述"}],'
    '"life_ripple":null}'
)


def anchor_memory_fact_date(fact: str, category: str, *, now_dt: datetime.datetime | None = None) -> str:
    """若 event 类记忆或含相对时间词的事实缺少绝对日期，自动补上记录日期锚点防跨周错乱。"""
    s = (fact or "").strip()
    if not s or _ABS_DATE_RE.search(s):
        return s
    if category == "event" or any(w in s for w in _REL_TIME_WORDS):
        dt = now_dt or datetime.datetime.now()
        return f"({dt.strftime('%Y-%m-%d')}) {s}"[:80]
    return s
_REBUILD_PROFILE_SYSTEM = (
    "[UTILITY_TASK]\n"
    "你是氢基米的个人印象档案整理器。请根据下面的历史聊天记录，以氢基米自己的第一人称观察视角，"
    "为每一位在记录里展现出明确特点的群友/私聊对象生成一份**彼此截然不同**的专属印象档案。\n"
    "规则：\n"
    "1. 只为聊天记录里有足够素材的对象生成（至少能看出话题偏好、语气风格或互动习惯），记录太少/纯水话的人直接跳过，绝不胡编。\n"
    "2. 重点提炼：ta 的说话风格/梗习惯、常聊的游戏或生活话题、和氢基米相处的独特默契或吐槽点；避免千篇一律的客套话。\n"
    "3. 若对方已有旧印象档案，在保留有效信息的基础上润色合并；若提供了管理员背景备注，只作理解参考，用氢基米自己的观察口吻写印象，不要照抄原文。\n"
    '4. 只输出严格 JSON 对象：{"profiles":[{"subject":"发言人原昵称","tags":["标签1","标签2","标签3"],"impression":"22~95字专属印象档案"}]}'
)


def _decode_first_json(text: str) -> Any:
    s = (text or "").strip()
    if not s:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.IGNORECASE).strip()
    dec = json.JSONDecoder()
    for idx, ch in enumerate(s):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(s, idx)
                return obj
            except json.JSONDecodeError:
                continue
    return None


def _clean_memory_list(raw_list: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_list[:4]:
        if not isinstance(item, dict):
            continue
        fact = str(item.get("fact") or "").strip()
        if len(fact) < 4 or len(fact) > 80:
            continue
        scope = str(item.get("scope") or "session").strip().lower()
        if scope not in {"user", "group", "session"}:
            scope = "session"
        cat = str(item.get("category") or "fact").strip().lower()
        if cat not in {"preference", "trait", "event", "relationship", "fact"}:
            cat = "fact"
        try:
            imp = max(1, min(5, int(item.get("importance", 3))))
        except (TypeError, ValueError):
            imp = 3
        out.append(
            {
                "scope": scope,
                "subject": str(item.get("subject") or "").strip()[:32],
                "category": cat,
                "fact": fact,
                "importance": imp,
                "replaces": str(item.get("replaces") or "").strip()[:40],
            }
        )
    return out


def _clean_profile_list(raw_list: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_list[:10]:
        if not isinstance(item, dict):
            continue
        subj = str(item.get("subject") or "").strip()[:40]
        imp = str(item.get("impression") or item.get("profile") or "").strip()[:160]
        if not subj or len(imp) < 8:
            continue
        raw_tags = item.get("tags") or []
        tags: list[str] = []
        if isinstance(raw_tags, list):
            for t in raw_tags:
                ts = str(t or "").strip().lstrip("#")[:10]
                if ts and ts not in tags:
                    tags.append(ts)
                if len(tags) >= 4:
                    break
        out.append({"subject": subj, "tags": tags, "impression": imp})
    return out


def parse_extraction_bundle(raw_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """同时解析长期记忆列表与单人 AI 印象档案列表（兼容旧版纯数组格式）。"""
    obj = _decode_first_json(raw_text)
    if isinstance(obj, list):
        return _clean_memory_list(obj), []
    if isinstance(obj, dict):
        mems = _clean_memory_list(obj.get("memories"))
        profs = _clean_profile_list(obj.get("profiles"))
        return mems, profs
    m = _JSON_ARRAY_RE.search(raw_text or "")
    if m:
        try:
            return _clean_memory_list(json.loads(m.group(0))), []
        except json.JSONDecodeError:
            pass
    return [], []


def parse_extraction_bundle_v2(raw_text: str) -> dict[str, Any]:
    """解析完整提炼包：memories + profiles + episodes + bond_lores + opinions + style_mirrors + life_ripple。"""
    mems, profs = parse_extraction_bundle(raw_text)
    episodes: list[dict[str, Any]] = []
    bond_lores: list[dict[str, Any]] = []
    opinions: list[dict[str, Any]] = []
    style_mirrors: list[dict[str, Any]] = []
    life_ripple: dict[str, Any] | None = None
    obj = _decode_first_json(raw_text)
    if isinstance(obj, dict):
        for ep in (obj.get("episodes") or [])[:4]:
            if not isinstance(ep, dict):
                continue
            ttl = str(ep.get("title") or "").strip()[:32]
            nar = str(ep.get("narrative") or "").strip()[:200]
            if len(ttl) >= 2 and len(nar) >= 12:
                try:
                    imp = max(1, min(5, int(ep.get("importance") or 4)))
                except (TypeError, ValueError):
                    imp = 4
                episodes.append({
                    "subject": str(ep.get("subject") or "").strip()[:40],
                    "scope": str(ep.get("scope") or "session").strip().lower(),
                    "title": ttl,
                    "narrative": nar,
                    "user_emotion": str(ep.get("user_emotion") or "").strip()[:40],
                    "bot_stance": str(ep.get("bot_stance") or "").strip()[:40],
                    "importance": imp,
                })
        for bl in (obj.get("bond_lores") or [])[:3]:
            if not isinstance(bl, dict):
                continue
            lore = str(bl.get("lore") or "").strip()[:120]
            if len(lore) >= 6:
                bond_lores.append({
                    "subject": str(bl.get("subject") or "").strip()[:40],
                    "lore": lore,
                })
        for op in (obj.get("opinions") or [])[:2]:
            if not isinstance(op, dict):
                continue
            top = str(op.get("topic") or "").strip()[:36]
            st = str(op.get("stance") or "").strip()[:140]
            if len(top) >= 2 and len(st) >= 4:
                try:
                    conf = max(1, min(5, int(op.get("confidence") or 3)))
                except (TypeError, ValueError):
                    conf = 3
                opinions.append({"topic": top, "stance": st, "confidence": conf})
        for sm in (obj.get("style_mirrors") or [])[:2]:
            if not isinstance(sm, dict):
                continue
            mir = str(sm.get("mirror") or "").strip()[:90]
            if len(mir) >= 6:
                style_mirrors.append({
                    "subject": str(sm.get("subject") or "").strip()[:40],
                    "mirror": mir,
                })
        raw_rip = obj.get("life_ripple")
        if isinstance(raw_rip, dict):
            rip_txt = str(raw_rip.get("ripple") or "").strip()[:80]
            if len(rip_txt) >= 6:
                mood = str(raw_rip.get("mood") or "happy").strip().lower()
                if mood not in {"happy", "lazy", "smug", "shy", "tender"}:
                    mood = "happy"
                life_ripple = {
                    "subject": str(raw_rip.get("subject") or "").strip()[:40],
                    "ripple": rip_txt,
                    "mood": mood,
                }
    return {
        "memories": mems,
        "profiles": profs,
        "episodes": episodes,
        "bond_lores": bond_lores,
        "opinions": opinions,
        "style_mirrors": style_mirrors,
        "life_ripple": life_ripple,
    }


def parse_extracted_memories(raw_text: str) -> list[dict[str, Any]]:
    """从模型输出中稳健解析 JSON 记忆数组，异常时安全返回空列表。"""
    return parse_extraction_bundle(raw_text)[0]


_AMBIENT_TRIVIAL = frozenset({
    "哈哈", "哈哈哈", "哈哈哈哈", "笑死", "确实", "好的", "好嘞", "收到", "嗯", "嗯嗯",
    "哦", "哦哦", "行", "可以", "没问题", "懂了", "知道了", "ok", "okay", "666", "草", "牛", "1", "6",
})
_AMBIENT_SKIP_PREFIXES = (
    "/", "[发送了一张图片]", "[发送了一个表情包]", "[发送了一条语音消息]", "[发送了一段视频]",
    "（在群里@了你一下）", "（引用回复了你）",
)


_BOT_SELF_NAMES = frozenset({
    "氢基米", "基米", "米米", "neon", "hydrogen", "bot", "系统", "助手", "assistant", "ai",
})


def _resolve_allowed_speaker(
    raw_subj: str,
    allowed_speakers: set[str],
    bot_names: set[str],
    *,
    is_group: bool = True,
    single_sender: str = "",
    allow_empty_fallback: bool = False,
) -> str | None:
    """群聊发言人归属白名单校验：
    - 命中 bot_names 或群聊中出现白名单外的虚构/错认昵称 -> 返回 None（强制丢弃，禁止嫁接或降级群广播）
    - 群聊 raw_subj 为空 -> 仅单人直接对话允许回退 single_sender，否则返回 ''（仅限明确 scope='group' 的公共事件）
    """
    s = (raw_subj or "").strip()
    if s and s.lower() in bot_names:
        return None
    if not is_group:
        if s:
            return s
        fb = (single_sender or "").strip()
        return fb if (fb and fb.lower() not in bot_names) else ""
    allowed_map = {
        sp.strip().lower(): sp.strip()
        for sp in (allowed_speakers or set())
        if sp and sp.strip() and sp.strip().lower() not in bot_names
    }
    if s:
        return allowed_map.get(s.lower())  # 未命中白名单直接返回 None
    if allow_empty_fallback and single_sender:
        ss_low = single_sender.strip().lower()
        if ss_low and ss_low not in bot_names and len(allowed_map) == 1 and ss_low in allowed_map:
            return allowed_map[ss_low]
        return None
    return ""


def _is_meaningful_ambient(sender_name: str, content: str) -> bool:
    s = (sender_name or "").strip()
    if not s or s in {"Self", "SYS", "Time", "Recall"}:
        return False
    txt = (content or "").strip()
    if not txt or txt.startswith(_AMBIENT_SKIP_PREFIXES):
        return False
    plain = re.sub(r"\[引用:[^\]]*\]", "", txt).strip()
    compact = re.sub(r"[\s~～!！。.,，、？?]+", "", plain).lower()
    if len(compact) < 4 or compact in _AMBIENT_TRIVIAL:
        return False
    return True


class AutoMemoryExtractor:
    """后台异步自动记忆与单人档案提炼器：支持直接对话提炼 + 群聊静默窥屏自动提炼。"""

    def __init__(
        self,
        config: BotConfig,
        memory: MemoryStore,
        llm: BaseLLM,
        *,
        is_busy: Callable[[str], bool] | None = None,
        on_profiles_updated: Callable[[], None] | None = None,
        get_owner_bio: Callable[[str, str], str] | None = None,
        enabled: bool = True,
        batch_turns: int = 3,
        idle_seconds: float = 75.0,
        ambient_batch_msgs: int = 15,
        ambient_idle_msgs: int = 6,
        ambient_idle_seconds: float = 300.0,
        ambient_cooldown_seconds: float = 900.0,
    ) -> None:
        self.config = config
        self.memory = memory
        self.llm = llm
        self._is_busy = is_busy or (lambda _sid: False)
        self._on_profiles_updated = on_profiles_updated
        self._get_owner_bio = get_owner_bio
        self.default_enabled = enabled
        self.batch_turns = max(1, batch_turns)
        self.idle_seconds = max(5.0, idle_seconds)
        self.ambient_batch_msgs = max(4, int(ambient_batch_msgs))
        self.ambient_idle_msgs = max(3, int(ambient_idle_msgs))
        self.ambient_idle_seconds = max(10.0, float(ambient_idle_seconds))
        self.ambient_cooldown_seconds = max(0.0, float(ambient_cooldown_seconds))
        self._overrides: dict[str, bool] = {}
        self._pending_turns: dict[str, int] = {}
        self._last_ctx: dict[str, tuple[bool, str]] = {}
        self._idle_tasks: dict[str, asyncio.Task[None]] = {}
        self._ambient_lock = threading.Lock()
        self._ambient_counts: dict[str, int] = {}
        self._ambient_since_ts: dict[str, float] = {}
        self._ambient_last_run: dict[str, float] = {}
        self._ambient_idle_tasks: dict[str, asyncio.Task[None]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running: set[str] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    @staticmethod
    def _detect_speakers(recent: list[ChatMessage], *, session_id: str, is_group: bool, fallback_sender: str) -> list[str]:
        if not is_group:
            return [session_id] if session_id else []
        found: list[str] = []
        for m in recent:
            if m.role != "user":
                continue
            mm = _GROUP_SPEAKER_RE.match(m.content or "")
            if mm:
                name = mm.group(1).strip()
                if name and name not in found:
                    found.append(name)
        if fallback_sender and fallback_sender not in found:
            found.append(fallback_sender)
        return found

    def _apply_extracted_profiles(
        self,
        session_id: str,
        profiles: list[dict[str, Any]],
        *,
        is_group: bool,
        allowed_speakers: set[str],
    ) -> int:
        updated = 0
        for p in profiles:
            raw_subj = str(p.get("subject") or "").strip()
            subj = raw_subj if is_group else session_id
            if is_group and allowed_speakers and subj not in allowed_speakers:
                # 允许大小写或轻微空白差异匹配真实发言人，严禁凭空造人
                match = next((s for s in allowed_speakers if s.lower() == subj.lower()), "")
                if not match:
                    continue
                subj = match
            if not subj:
                continue
            if self.memory.upsert_user_ai_profile(session_id, subj, p["impression"], tags=p.get("tags") or []):
                updated += 1
        return updated

    def is_enabled(self, session_id: str) -> bool:
        return self._overrides.get(session_id, self.default_enabled)

    def set_enabled(self, session_id: str, enabled: bool) -> None:
        self._overrides[session_id] = enabled

    def record_turn(self, session_id: str, *, is_group: bool, sender_name: str) -> None:
        if not self.is_enabled(session_id):
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._last_ctx[session_id] = (is_group, sender_name)
        cnt = self._pending_turns.get(session_id, 0) + 1
        self._pending_turns[session_id] = cnt
        old_timer = self._idle_tasks.pop(session_id, None)
        if old_timer and not old_timer.done():
            old_timer.cancel()

        if cnt >= self.batch_turns:
            asyncio.create_task(self._run_bg(session_id))
        elif cnt >= 1:
            self._idle_tasks[session_id] = asyncio.create_task(self._idle_flush(session_id))

    def record_ambient_message(
        self, session_id: str, sender_name: str, content: str, *, now_ts: float | None = None
    ) -> bool:
        """线程安全记录群聊旁听消息；攒满阈值或空闲后自动后台提炼群友档案（带冷却防烧额度）。"""
        sid = (session_id or "").strip()
        if not sid or not self.is_enabled(sid) or not _is_meaningful_ambient(sender_name, content):
            return False
        now = now_ts if now_ts is not None else time.time()
        with self._ambient_lock:
            cnt = self._ambient_counts.get(sid, 0) + 1
            self._ambient_counts[sid] = cnt
            last_run = self._ambient_last_run.get(sid, 0.0)
            cool_ready = (now - last_run) >= self.ambient_cooldown_seconds
        trigger_now = (cnt >= self.ambient_batch_msgs) and cool_ready
        schedule_idle = (not trigger_now) and (cnt >= self.ambient_idle_msgs)
        if trigger_now or schedule_idle:
            self._dispatch_ambient_schedule(sid, immediate=trigger_now)
        return True

    def _dispatch_ambient_schedule(self, session_id: str, *, immediate: bool) -> None:
        def _do() -> None:
            old = self._ambient_idle_tasks.pop(session_id, None)
            if old and not old.done():
                old.cancel()
            if immediate:
                asyncio.create_task(self._run_ambient_bg(session_id))
            else:
                self._ambient_idle_tasks[session_id] = asyncio.create_task(self._ambient_idle_flush(session_id))

        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
            _do()
        except RuntimeError:
            loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(_do)

    async def _ambient_idle_flush(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self.ambient_idle_seconds)
        except asyncio.CancelledError:
            return
        self._ambient_idle_tasks.pop(session_id, None)
        with self._ambient_lock:
            cnt = self._ambient_counts.get(session_id, 0)
        if cnt >= self.ambient_idle_msgs:
            await self._run_ambient_bg(session_id)

    async def _run_ambient_bg(self, session_id: str) -> None:
        try:
            await self.extract_ambient_now(session_id)
        except Exception as exc:
            logger.debug("[memory] 后台群聊窥屏提炼跳过 (session=%s): %s", session_id, exc)

    async def _idle_flush(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self.idle_seconds)
        except asyncio.CancelledError:
            return
        self._idle_tasks.pop(session_id, None)
        if self._pending_turns.get(session_id, 0) >= 1:
            await self._run_bg(session_id)

    async def _run_bg(self, session_id: str) -> None:
        try:
            await self.extract_now(session_id)
        except Exception as exc:
            logger.debug("[memory] 后台记忆提炼跳过 (session=%s): %s", session_id, exc)

    async def extract_now(self, session_id: str) -> int:
        if session_id in self._running or self._is_busy(session_id):
            return 0
        self._running.add(session_id)
        try:
            turns = self._pending_turns.get(session_id, 0)
            is_group, sender_name = self._last_ctx.get(session_id, (False, ""))
            recent = self.memory.get_recent_messages(session_id, max_turns=max(4, min(8, turns + 2)))
            user_chars = sum(len(m.content) for m in recent if m.role == "user")
            if len(recent) < 2 or user_chars < 12:
                self._pending_turns[session_id] = 0
                return 0

            existing = self.memory.list_memories(session_id, limit=25)
            speakers = self._detect_speakers(
                recent, session_id=session_id, is_group=is_group, fallback_sender=sender_name
            )
            extra_glogs: list[dict[str, Any]] = []
            if is_group:
                with self._ambient_lock:
                    since = self._ambient_since_ts.get(session_id, 0.0)
                raw_gl = self.memory.get_group_log(session_id, limit=20, since_ts=(since + 0.001 if since > 0 else 0.0))
                extra_glogs = [r for r in raw_gl if _is_meaningful_ambient(str(r.get("sender_name") or ""), str(r.get("content") or ""))][-15:]
                for r in extra_glogs:
                    sn = str(r.get("sender_name") or "").strip()
                    if sn and sn not in speakers:
                        speakers.append(sn)
            now_dt = datetime.datetime.now()
            lines = [
                f"当前日期：{now_dt.strftime('%Y-%m-%d')} | 场景：{'微信群聊' if is_group else '微信私聊'}（会话={session_id}，本轮发言人={'、'.join(speakers) or '未知'}）"
            ]
            if existing:
                lines.append("【已有记忆（不要重复输出，如信息已变化请用 replaces 覆盖）】")
                lines.extend(f"- {m}" for m in existing)
            prof_lines: list[str] = []
            for sp in speakers[:10]:
                st = self.memory.get_relationship_state(session_id, sp)
                old_p = str(st.get("ai_profile") or "").strip()
                old_tags = st.get("ai_tags") or []
                obio = (self._get_owner_bio(session_id, sp) if self._get_owner_bio else "").strip()
                if old_p or obio:
                    t_txt = f"[{'/'.join(old_tags)}] " if old_tags else ""
                    b_txt = f" | 管理员背景参考：{obio}" if obio else ""
                    prof_lines.append(f"- {sp}：{t_txt}{old_p or '暂无旧印象'}{b_txt}")
            if prof_lines:
                lines.append("【相关发言人已有印象档案（请在此基础上渐进融合更新，不要丢失旧特点）】")
                lines.extend(prof_lines)
            lines.append("【待提炼的近期对话】")
            for m in recent:
                lines.append(f"{'用户' if m.role == 'user' else '氢基米'}：{m.content}")
            if extra_glogs:
                lines.append("【同期群友互聊吃瓜摘录（氢基米潜水看到的对话，也可据此补充这些群友的个人档案）】")
                for r in extra_glogs:
                    lines.append(f"[{r.get('sender_name', '群友')}]: {str(r.get('content') or '')[:120]}")
            lines.append("请输出 JSON 对象（含 memories 与 profiles）：")

            res = await self.llm.generate(
                system_prompt=_EXTRACTOR_SYSTEM,
                history=[],
                user_message=ChatMessage(role="user", content="\n".join(lines)),
            )
            bundle = parse_extraction_bundle_v2(res.text)
            items, profiles = bundle["memories"], bundle["profiles"]
            self._pending_turns[session_id] = 0
            if extra_glogs:
                max_ts = max(float(r.get("created_at") or 0.0) for r in extra_glogs)
                with self._ambient_lock:
                    self._ambient_since_ts[session_id] = max(self._ambient_since_ts.get(session_id, 0.0), max_ts)
                    self._ambient_counts[session_id] = 0
            bot_names = set(_BOT_SELF_NAMES)
            if getattr(self.config, "wx4_self_name", ""):
                bot_names.add(str(self.config.wx4_self_name).strip().lower())
            allowed_set = {sp for sp in speakers if sp and sp.strip().lower() not in bot_names}
            single_fb = bool(is_group and sender_name and len(allowed_set) <= 1)

            changed = 0
            for it in items:
                raw_subj = str(it.get("subject") or "").strip()
                raw_scope = str(it.get("scope") or "session").strip().lower()
                if is_group:
                    resolved = _resolve_allowed_speaker(
                        raw_subj, allowed_set, bot_names,
                        is_group=True, single_sender=sender_name,
                        allow_empty_fallback=(single_fb and raw_scope != "group"),
                    )
                    if resolved is None:
                        continue
                    if resolved:
                        scope, subj = "user", resolved
                    elif raw_scope == "group":
                        scope, subj = "group", ""
                    else:
                        continue
                else:
                    if raw_subj and raw_subj.lower() in bot_names:
                        continue
                    scope, subj = "session", raw_subj
                fact_anchored = anchor_memory_fact_date(it["fact"], it["category"], now_dt=now_dt)
                status = self.memory.upsert_memory(
                    session_id,
                    fact_anchored,
                    scope=scope,
                    subject=subj,
                    category=it["category"],
                    importance=it["importance"],
                    replaces=it["replaces"],
                )
                if status in {"added", "updated"}:
                    changed += 1
            prof_changed = self._apply_extracted_profiles(
                session_id,
                profiles,
                is_group=is_group,
                allowed_speakers=allowed_set,
            )
            ep_changed = 0
            day_s = now_dt.strftime("%Y-%m-%d")
            for ep in bundle.get("episodes") or []:
                raw_subj = str(ep.get("subject") or "").strip()
                raw_scope = str(ep.get("scope") or "session").strip().lower()
                if is_group:
                    if raw_scope == "group" and not raw_subj:
                        ep_scope, ep_subj = "group", ""
                    else:
                        resolved = _resolve_allowed_speaker(
                            raw_subj, allowed_set, bot_names,
                            is_group=True, single_sender=sender_name,
                            allow_empty_fallback=single_fb,
                        )
                        if not resolved:
                            continue
                        ep_scope, ep_subj = "user", resolved
                else:
                    if raw_subj and raw_subj.lower() in bot_names:
                        continue
                    ep_scope, ep_subj = "session", raw_subj
                if self.memory.upsert_episodic_memory(
                    session_id,
                    title=ep["title"],
                    narrative=ep["narrative"],
                    subject=ep_subj,
                    scope=ep_scope,
                    date_str=day_s,
                    user_emotion=ep["user_emotion"],
                    bot_stance=ep["bot_stance"],
                    importance=ep["importance"],
                ):
                    ep_changed += 1
            for bl in bundle.get("bond_lores") or []:
                bl_subj = _resolve_allowed_speaker(
                    str(bl.get("subject") or ""), allowed_set, bot_names,
                    is_group=is_group, single_sender=(sender_name or session_id),
                    allow_empty_fallback=(not is_group or single_fb),
                )
                if bl_subj:
                    self.memory.update_soul_state(session_id, bl_subj, bond_lore=bl["lore"])
            op_changed = 0
            for op in bundle.get("opinions") or []:
                if self.memory.upsert_bot_opinion(
                    op["topic"], op["stance"], formed_context=f"{session_id}/{sender_name or ''}", confidence=op["confidence"]
                ):
                    op_changed += 1
            for sm in bundle.get("style_mirrors") or []:
                sm_subj = _resolve_allowed_speaker(
                    str(sm.get("subject") or ""), allowed_set, bot_names,
                    is_group=is_group, single_sender=(sender_name or session_id),
                    allow_empty_fallback=(not is_group or single_fb),
                )
                if sm_subj:
                    self.memory.update_soul_state(session_id, sm_subj, style_mirror=sm["mirror"])
            rip = bundle.get("life_ripple")
            if isinstance(rip, dict) and rip.get("ripple"):
                rip_subj = _resolve_allowed_speaker(
                    str(rip.get("subject") or ""), allowed_set, bot_names,
                    is_group=is_group, single_sender=(sender_name or session_id),
                    allow_empty_fallback=(not is_group or single_fb),
                )
                if rip_subj:
                    rel_st = self.memory.get_relationship_state(session_id, rip_subj)
                    if int(rel_st.get("affinity") or 0) >= 60:
                        try:
                            from .daily_life import apply_chat_life_ripple

                            apply_chat_life_ripple(
                                self.config.root_dir,
                                str(rip["ripple"]),
                                triggered_by=rip_subj,
                                mood=str(rip.get("mood") or "happy"),
                                now_dt=now_dt,
                            )
                        except Exception as exc:
                            logger.debug("[memory] 聊天反哺生活轨迹写入跳过: %s", exc)
            if changed or prof_changed or ep_changed or op_changed:
                logger.info(
                    "[memory] 后台提炼完成 (session=%s): 长期记忆 %d 条, 个人档案 %d 份, 情景回忆 %d 条, 主观看法 %d 条",
                    session_id, changed, prof_changed, ep_changed, op_changed,
                )
            if prof_changed and self._on_profiles_updated:
                try:
                    self._on_profiles_updated()
                except Exception:
                    pass
            return changed + prof_changed
        finally:
            self._running.discard(session_id)

    async def extract_ambient_now(
        self, session_id: str, *, force: bool = False, now_ts: float | None = None
    ) -> int:
        """群聊静默窥屏自动提炼：即使群友没跟氢基米说话，也能从 group_log 自动积累记忆与个人档案。"""
        if session_id in self._running or self._is_busy(session_id) or not self.is_enabled(session_id):
            return 0
        now = now_ts if now_ts is not None else time.time()
        with self._ambient_lock:
            last_run = self._ambient_last_run.get(session_id, 0.0)
            since = self._ambient_since_ts.get(session_id, 0.0)
        if not force and (now - last_run) < self.ambient_cooldown_seconds:
            return 0
        self._running.add(session_id)
        try:
            raw_gl = self.memory.get_group_log(
                session_id, limit=40, since_ts=(since + 0.001 if since > 0 else 0.0)
            )
            glogs = [
                r for r in raw_gl
                if _is_meaningful_ambient(str(r.get("sender_name") or ""), str(r.get("content") or ""))
            ][-32:]
            total_chars = sum(len(str(r.get("content") or "")) for r in glogs)
            if len(glogs) < 4 or total_chars < 32:
                with self._ambient_lock:
                    self._ambient_counts[session_id] = 0
                return 0
            speakers: list[str] = []
            for r in glogs:
                sn = str(r.get("sender_name") or "").strip()
                if sn and sn not in speakers:
                    speakers.append(sn)
            if not speakers:
                return 0

            existing = self.memory.list_memories(session_id, limit=25)
            now_dt = datetime.datetime.fromtimestamp(now)
            lines = [
                f"当前日期：{now_dt.strftime('%Y-%m-%d')} | 场景：微信群聊·氢基米潜水旁听（会话={session_id}，本次发言群友={'、'.join(speakers[:10])}）",
                "说明：以下为群友之间互相聊天记录（未直接与氢基米对话），请只提炼确实有信息量的长期记忆与能明显看出特点的个人印象档案。",
            ]
            if existing:
                lines.append("【已有记忆（不要重复输出，如信息已变化请用 replaces 覆盖）】")
                lines.extend(f"- {m}" for m in existing)
            prof_lines: list[str] = []
            for sp in speakers[:10]:
                st = self.memory.get_relationship_state(session_id, sp)
                old_p = str(st.get("ai_profile") or "").strip()
                old_tags = st.get("ai_tags") or []
                obio = (self._get_owner_bio(session_id, sp) if self._get_owner_bio else "").strip()
                if old_p or obio:
                    t_txt = f"[{'/'.join(old_tags)}] " if old_tags else ""
                    b_txt = f" | 管理员背景参考：{obio}" if obio else ""
                    prof_lines.append(f"- {sp}：{t_txt}{old_p or '暂无旧印象'}{b_txt}")
            if prof_lines:
                lines.append("【相关群友已有印象档案（请在此基础上渐进融合更新，不要丢失旧特点）】")
                lines.extend(prof_lines)
            lines.append("【近期群友互聊记录】")
            for r in glogs:
                lines.append(f"[{r.get('sender_name', '群友')}]: {str(r.get('content') or '')[:130]}")
            lines.append("请输出 JSON 对象（含 memories 与 profiles）：")

            res = await self.llm.generate(
                system_prompt=_EXTRACTOR_SYSTEM,
                history=[],
                user_message=ChatMessage(role="user", content="\n".join(lines)),
            )
            bundle = parse_extraction_bundle_v2(res.text)
            items, profiles = bundle["memories"], bundle["profiles"]
            max_ts = max(float(r.get("created_at") or 0.0) for r in glogs)
            with self._ambient_lock:
                self._ambient_since_ts[session_id] = max(self._ambient_since_ts.get(session_id, 0.0), max_ts)
                self._ambient_last_run[session_id] = now
                self._ambient_counts[session_id] = 0
            bot_names = set(_BOT_SELF_NAMES)
            if getattr(self.config, "wx4_self_name", ""):
                bot_names.add(str(self.config.wx4_self_name).strip().lower())
            allowed_set = {sp for sp in speakers if sp and sp.strip().lower() not in bot_names}
            changed = 0
            for it in items:
                raw_subj = str(it.get("subject") or "").strip()
                raw_scope = str(it.get("scope") or "session").strip().lower()
                resolved = _resolve_allowed_speaker(
                    raw_subj, allowed_set, bot_names, is_group=True, allow_empty_fallback=False
                )
                if resolved is None:
                    continue
                if resolved:
                    m_scope, m_subj = "user", resolved
                elif raw_scope == "group":
                    m_scope, m_subj = "group", ""
                else:
                    continue
                fact_anchored = anchor_memory_fact_date(it["fact"], it["category"], now_dt=now_dt)
                status = self.memory.upsert_memory(
                    session_id,
                    fact_anchored,
                    scope=m_scope,
                    subject=m_subj,
                    category=it["category"],
                    importance=it["importance"],
                    replaces=it["replaces"],
                )
                if status in {"added", "updated"}:
                    changed += 1
            prof_changed = self._apply_extracted_profiles(
                session_id, profiles, is_group=True, allowed_speakers=allowed_set
            )
            day_s = now_dt.strftime("%Y-%m-%d")
            for ep in bundle.get("episodes") or []:
                raw_subj = str(ep.get("subject") or "").strip()
                raw_scope = str(ep.get("scope") or "session").strip().lower()
                if raw_scope == "group" and not raw_subj:
                    ep_scope, ep_subj = "group", ""
                else:
                    resolved = _resolve_allowed_speaker(
                        raw_subj, allowed_set, bot_names, is_group=True, allow_empty_fallback=False
                    )
                    if not resolved:
                        continue
                    ep_scope, ep_subj = "user", resolved
                self.memory.upsert_episodic_memory(
                    session_id,
                    title=ep["title"],
                    narrative=ep["narrative"],
                    subject=ep_subj,
                    scope=ep_scope,
                    date_str=day_s,
                    user_emotion=ep["user_emotion"],
                    bot_stance=ep["bot_stance"],
                    importance=ep["importance"],
                )
            for bl in bundle.get("bond_lores") or []:
                bl_subj = _resolve_allowed_speaker(
                    str(bl.get("subject") or ""), allowed_set, bot_names, is_group=True, allow_empty_fallback=False
                )
                if bl_subj:
                    self.memory.update_soul_state(session_id, bl_subj, bond_lore=bl["lore"])
            for sm in bundle.get("style_mirrors") or []:
                sm_subj = _resolve_allowed_speaker(
                    str(sm.get("subject") or ""), allowed_set, bot_names, is_group=True, allow_empty_fallback=False
                )
                if sm_subj:
                    self.memory.update_soul_state(session_id, sm_subj, style_mirror=sm["mirror"])
            if changed or prof_changed:
                logger.info(
                    "[memory] 群聊静默窥屏提炼完成 (session=%s): 长期记忆 %d 条, 个人档案 %d 份",
                    session_id, changed, prof_changed,
                )
            if prof_changed and self._on_profiles_updated:
                try:
                    self._on_profiles_updated()
                except Exception:
                    pass
            return changed + prof_changed
        finally:
            self._running.discard(session_id)

    async def rebuild_profiles_now(self, session_id: str, *, is_group: bool) -> int:
        """从已有聊天历史与群聊记录批量提炼/刷新该会话下每个人的专属 AI 印象档案。"""
        if session_id in self._running:
            return 0
        self._running.add(session_id)
        try:
            recent = self.memory.get_recent_messages(session_id, max_turns=24)
            glogs = self.memory.get_group_log(session_id, limit=80) if is_group else []
            speakers = self._detect_speakers(recent, session_id=session_id, is_group=is_group, fallback_sender="")
            if is_group:
                for r in glogs:
                    sn = str(r.get("sender_name") or "").strip()
                    if sn and sn not in speakers:
                        speakers.append(sn)
            if not speakers or (len(recent) < 2 and len(glogs) < 3):
                return 0
            lines = [f"场景：{'微信群聊' if is_group else '微信私聊'}（会话={session_id}，待分析发言人={'、'.join(speakers[:12])}）"]
            old_lines: list[str] = []
            for sp in speakers[:12]:
                st = self.memory.get_relationship_state(session_id, sp)
                old_p = str(st.get("ai_profile") or "").strip()
                obio = (self._get_owner_bio(session_id, sp) if self._get_owner_bio else "").strip()
                if old_p or obio:
                    old_lines.append(f"- {sp}：旧印象={old_p or '无'}{' | 管理员背景=' + obio if obio else ''}")
            if old_lines:
                lines.append("【已有印象与背景参考】")
                lines.extend(old_lines)
            if recent:
                lines.append("【和氢基米的近期对话记录】")
                for m in recent[-32:]:
                    lines.append(f"{'用户' if m.role == 'user' else '氢基米'}：{m.content[:140]}")
            if glogs:
                lines.append("【近期群聊发言摘录（供观察每个人的风格与话题）】")
                for r in glogs[-40:]:
                    lines.append(f"[{r.get('sender_name', '群友')}]: {str(r.get('content') or '')[:120]}")
            lines.append("请输出 JSON 对象（仅含 profiles 数组）：")

            res = await self.llm.generate(
                system_prompt=_REBUILD_PROFILE_SYSTEM,
                history=[],
                user_message=ChatMessage(role="user", content="\n".join(lines)),
            )
            _, profiles = parse_extraction_bundle(res.text)
            updated = self._apply_extracted_profiles(
                session_id, profiles, is_group=is_group, allowed_speakers=set(speakers)
            )
            if updated:
                logger.info("[memory] 已批量提炼/更新 %d 份个人 AI 印象档案 (session=%s)", updated, session_id)
                if self._on_profiles_updated:
                    try:
                        self._on_profiles_updated()
                    except Exception:
                        pass
            return updated
        finally:
            self._running.discard(session_id)

    async def rebuild_all_profiles(self) -> int:
        total = 0
        for sid, is_grp in self.memory.list_relationship_sessions():
            if sid == "local_user":
                continue
            try:
                total += await self.rebuild_profiles_now(sid, is_group=is_grp)
            except Exception as exc:
                logger.debug("[memory] 批量提炼印象失败 (session=%s): %s", sid, exc)
        return total

    async def stop(self) -> None:
        for t in list(self._idle_tasks.values()):
            t.cancel()
        self._idle_tasks.clear()
        for t in list(self._ambient_idle_tasks.values()):
            t.cancel()
        self._ambient_idle_tasks.clear()
