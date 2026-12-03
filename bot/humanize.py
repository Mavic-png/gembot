from __future__ import annotations

import asyncio
from collections import deque
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable

from .models import IncomingMessage

logger = logging.getLogger(__name__)

# 借鉴「大肥鱼」输出清洗：去掉偶发漏出的内部标签/工具标记/情绪标签
_INTERNAL_TAG_RE = re.compile(
    r"<(?:system_reminder|thought|thinking|analysis)[^>]*>.*?</(?:system_reminder|thought|thinking|analysis)>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_RE = re.compile(r"</?[|｜]DSML[|｜][^>]*>", re.IGNORECASE)
_MOOD_TAG_RE = re.compile(r"&&\s*([A-Za-z\u4e00-\u9fa5]+)\s*&&")
_MEME_TAG_RE = re.compile(r"\[\s*meme\s*:\s*([A-Za-z0-9_\-\u4e00-\u9fa5]+)\s*\]", re.IGNORECASE)
_SING_TAG_RE = re.compile(r"\[\s*SING(?:\s*[:：]\s*([^\[\]\n]{0,60})|\s*)\]", re.IGNORECASE)
_SING_TAG_PITCH_RE = re.compile(r"\s+([+-]\d{1,2})\s*$")
_BILI_TAG_RE = re.compile(r"\[\s*BILI\s*[:：]\s*([^\[\]\n]{1,40})\]", re.IGNORECASE)
_PACING_TAG_RE = re.compile(r"\[\s*PACING\s*[:：]\s*[A-Za-z_]+\s*\]", re.IGNORECASE)
_UMOOD_TAG_RE = re.compile(r"\[\s*UMOOD\s*[:：]\s*([^\]]+?)\s*\]", re.IGNORECASE)


def extract_user_mood_tag(text: str) -> str | None:
    """提取模型顺带附在末尾的隐性对方情绪标签 [UMOOD:distressed|excited]。"""
    m = _UMOOD_TAG_RE.search(text or "")
    if not m:
        return None
    val = m.group(1).strip().lower()
    if val in {"distressed", "excited"}:
        return val
    return None
_NO_REPLY_RE = re.compile(r"^\s*\[?\s*(?:NO_REPLY|SKIP_REPLY|SILENT)\s*\]?\s*$", re.IGNORECASE)
_SPLIT_PAT = re.compile(r"(?:(?<=[。！？!?~～\n])|(?<=……)|(?<=\.\.\.))\s*")
_CLAUSE_PAT = re.compile(r"(?<=[，；：,;])\s*")
_END_PUNCT = ("。", "！", "？", "!", "?", "……", "...")
_EXPECTS_MEDIA_HINTS = (
    "排轴", "排个", "个轴", "调轴", "打轴", "输出轴", "循环轴", "配队", "配个队",
    "阵容", "面板", "手法", "攻略", "评价", "帮我看", "看看这", "帮我选",
    "这张", "这个图", "看图", "截图", "哪个强", "哪个高", "含金量",
    "怎么打", "选哪个", "对比一下", "配字", "这是什么", "这啥", "这是谁",
)
_COMMON_TYPOS: tuple[tuple[str, str], ...] = (
    ("知道", "直到"), ("确实", "确是"), ("刚才", "钢材"), ("怎么", "这么"),
    ("以为", "一为"), ("原来", "元来"), ("应该", "因该"), ("现在", "先在"),
    ("已经", "一经"), ("时候", "时后"), ("其实", "气实"), ("可能", "客能"),
    ("没有", "每有"), ("觉得", "绝得"), ("喜欢", "洗欢"), ("今天", "进天"),
    ("明天", "名天"), ("真的", "针的"), ("本来", "本赖"), ("麻烦", "麻反"),
    ("晚上", "晚尚"), ("睡觉", "水觉"), ("厉害", "力害"), ("不行", "不形"),
)


def maybe_inject_typo(
    text: str, *, prob: float = 0.04, roll: float | None = None
) -> tuple[str, str | None]:
    """极低概率模拟真人拼音手滑同音错别字，返回 (发出去的错字版, 紧随其后的自然自纠消息)。"""
    cleaned = (text or "").strip()
    if (
        prob <= 0
        or len(cleaned) < 6
        or len(cleaned) > 45
        or "```" in cleaned
        or "http://" in cleaned
        or "https://" in cleaned
        or cleaned.startswith("/")
    ):
        return cleaned, None
    r = roll if roll is not None else random.random()
    if r >= prob:
        return cleaned, None
    for orig, typo in _COMMON_TYPOS:
        if orig in cleaned:
            slipped = cleaned.replace(orig, typo, 1)
            fix = random.choice((
                f"打错了 是{orig}",
                f"手滑，是{orig}",
                f"{orig} 哈哈打错了",
                orig,
            ))
            return slipped, fix
    return cleaned, None


def calc_dynamic_debounce(msg: IncomingMessage, base_window: float, buffered_count: int = 1) -> float:
    """动态防抖：疑似紧跟截图的文本多等 ~4.5s；短碎句多等 2.5~3.5s；媒体到达后快速响应。"""
    if base_window <= 0 or base_window < 0.2:
        return max(0.0, base_window)
    text = (msg.text or "").strip()
    if msg.image_paths or msg.audio_paths or msg.file_paths:
        return min(max(base_window, 0.7), 1.2)
    if buffered_count < 3 and not msg.quoted_text and any(h in text for h in _EXPECTS_MEDIA_HINTS):
        return min(4.8, max(base_window * 5.0, 4.5))
    if buffered_count >= 3:
        return min(max(base_window, 1.0), 1.4)
    has_end = text.endswith(_END_PUNCT)
    if len(text) <= 10 and not has_end:
        return min(3.5, max(base_window * 3.8, 2.6))
    if len(text) <= 18 and not has_end:
        return min(2.2, max(base_window * 2.2, 1.5))
    return min(max(base_window, 0.8), 1.3)


def extract_mood_tag(text: str) -> str | None:
    """提取模型回复中的隐藏情绪标签（如 &&happy&&），用于驱动语音语气与表情包。"""
    match = _MOOD_TAG_RE.search(text or "")
    return match.group(1).strip().lower() if match else None


def extract_sing_tag(text: str) -> dict[str, object] | None:
    """提取模型回复中的点歌技能标签（如 [SING:GAI 兰花草] / [SING:晴天 +2] / [SING:random]）。"""
    match = _SING_TAG_RE.search(text or "")
    if not match:
        return None
    body = (match.group(1) or "").strip()
    pitch: int | None = None
    mp = _SING_TAG_PITCH_RE.search(body)
    if mp:
        pitch = max(-12, min(12, int(mp.group(1))))
        body = body[: mp.start()].strip()
    body = body.strip("《》「」“”\"' ")
    is_rand = (not body) or (body.lower() in {"random", "rand", "随机", "随便", "任意"})
    return {"query": "" if is_rand else body, "pitch": pitch, "random": is_rand}


def extract_bili_tag(text: str) -> str:
    """提取模型回复中的 B 站搜视频技能标签（如 [BILI:明日方舟新干员]）。"""
    match = _BILI_TAG_RE.search(text or "")
    return (match.group(1) or "").strip("《》「」“”\"' ") if match else ""


def strip_casual_periods(text: str) -> str:
    """去掉微信日常回复中的中文句号「。」（保留代码块与英文小数点/序号），更像真人打字。"""
    s = (text or "").strip()
    if not s or "。" not in s or "```" in s:
        return s
    # 行尾句号直接删除，句中句号换成自然停顿空格，避免词句粘连
    s = re.sub(r"。+(?=\s*(?:\n|$))", "", s)
    s = re.sub(r"。+", " ", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def is_no_reply(text: str) -> bool:
    """检测大模型是否输出了静默跳过暗号（如 [NO_REPLY]），用于群聊读空气闭嘴。"""
    raw = _INTERNAL_TAG_RE.sub("", text or "")
    raw = _DSML_RE.sub("", raw)
    raw = _MOOD_TAG_RE.sub("", raw)
    raw = _MEME_TAG_RE.sub("", raw)
    raw = _SING_TAG_RE.sub("", raw)
    raw = _BILI_TAG_RE.sub("", raw)
    raw = _UMOOD_TAG_RE.sub("", raw).strip(" \t\r\n。.,!！~～`\"'“”")
    return bool(raw and _NO_REPLY_RE.match(raw))


def clean_reply_text(text: str, *, strip_periods: bool = True) -> str:
    """清洗模型回复：剥离内部思考标签、情绪标签、[meme:xxx]/[SING:...]/[BILI:...]/[UMOOD:...] 标记；发文字时默认去中文句号，语音可保留句号。"""
    cleaned = _INTERNAL_TAG_RE.sub("", text or "")
    cleaned = _DSML_RE.sub("", cleaned)
    cleaned = _MOOD_TAG_RE.sub("", cleaned)
    cleaned = _MEME_TAG_RE.sub("", cleaned)
    cleaned = _SING_TAG_RE.sub("", cleaned)
    cleaned = _BILI_TAG_RE.sub("", cleaned)
    cleaned = _PACING_TAG_RE.sub("", cleaned)
    cleaned = _UMOOD_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return strip_casual_periods(cleaned) if strip_periods else cleaned


def _split_long_clause(seg: str, target_len: int = 38) -> list[str]:
    """仅当单句确实很长(>38字)时按逗号/冒号拆成 2 段，避免把短回复切得太碎刷屏。"""
    if len(seg) <= target_len or "http://" in seg or "https://" in seg:
        return [seg]
    clauses = [c.strip() for c in _CLAUSE_PAT.split(seg) if c.strip()]
    if len(clauses) <= 1:
        return [seg]
    out: list[str] = []
    cur = ""
    for c in clauses:
        if cur and len(cur) + len(c) > target_len and len(cur) >= 12:
            out.append(cur.rstrip("，,;；"))
            cur = c
        else:
            cur = f"{cur}{c}"
    if cur:
        out.append(cur)
    return [x for x in out if x]


def split_reply_segments(text: str, max_segments: int = 3) -> list[str]:
    """像真人微信打字一样自然拆成 1~3 条短气泡，不把短词拆成刷屏碎片。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    cap = min(max(1, max_segments), 3)
    if "```" in cleaned or len(cleaned) <= 16 or cap <= 1:
        res = strip_casual_periods(cleaned)
        return [res] if res else []

    strong_parts = [p.strip() for p in _SPLIT_PAT.split(cleaned) if p.strip()]
    expanded: list[str] = []
    for part in strong_parts:
        expanded.extend(_split_long_clause(part, target_len=38))

    if len(expanded) <= 1:
        res = strip_casual_periods(cleaned)
        return [res] if res else []

    merged: list[str] = []
    for part in expanded:
        if merged and (len(merged[-1]) < 8 or len(part) < 6) and len(merged[-1]) + len(part) <= 28:
            joiner = " " if (merged[-1][-1].isascii() and merged[-1][-1].isalnum() and part[0].isascii() and part[0].isalnum()) else ""
            merged[-1] = f"{merged[-1]}{joiner}{part}"
        else:
            merged.append(part)

    if len(merged) <= cap:
        return [strip_casual_periods(x) for x in merged if strip_casual_periods(x)]

    head = merged[: cap - 1]
    tail = "".join(merged[cap - 1 :])
    return [strip_casual_periods(x) for x in (*head, tail) if strip_casual_periods(x)]


def split_media_comment_segments(comment: str, url: str = "") -> list[str]:
    """主动分享卡片/图片后的「先图后话」分片策略：1~2 条轻吐槽再附短链，告别一大段播报腔。"""
    body = strip_casual_periods((comment or "").strip())
    link = (url or "").strip()
    segs = split_reply_segments(body, max_segments=2) if body else []
    if link:
        if not segs:
            return [link]
        if link not in "\n".join(segs):
            if len(segs[-1]) <= 14:
                segs[-1] = f"{segs[-1]}\n{link}"
            else:
                segs.append(link)
    return segs[:3]


_STARTER_RE = re.compile(r"^[\s，,。！？!?\-—~～]*([\u4e00-\u9fff]{2,3})")
_TRAILING_PARTICLES = ("啦", "呢", "呀", "吧", "嘛", "哦", "噢")


def build_style_variety_hint(recent_assistant_texts: list[str]) -> str:
    """检测最近 3 条回复是否出现「~」过载、开头词或句尾语气词复读，仅在命中时返回 1 句轻提醒防风格塌缩。"""
    samples = [
        (t or "").strip()
        for t in (recent_assistant_texts or [])
        if (t or "").strip() and not (t or "").strip().startswith("[")
    ][-3:]
    if len(samples) < 2:
        return ""
    tips: list[str] = []
    tilde_hits = sum(1 for s in samples if ("~" in s or "～" in s))
    if tilde_hits >= 2:
        tips.append("最近几句已经连着用了「~」，这句干脆自然收尾，别再加波浪号")
    starters: list[str] = []
    for s in samples:
        m = _STARTER_RE.match(s)
        if m:
            tok = m.group(1)
            starters.append(tok[:2] if tok.startswith(("哈哈", "行吧", "哪有", "确实", "少来", "好嘞", "可以")) else tok)
    if len(starters) >= 2 and (starters[-1] == starters[-2] or starters.count(starters[-1]) >= 2):
        tips.append(f"刚用过「{starters[-1]}」开头，这句换个自然起手别复读")
    if len(samples) >= 3:
        ends = [s.rstrip(" ~～!！?？。.")[-1:] for s in samples]
        if ends[0] in _TRAILING_PARTICLES and ends[0] == ends[1] == ends[2]:
            tips.append(f"连续三句都以「{ends[0]}」结尾了，这句换个收尾语气")
    if not tips:
        return ""
    return "## 句式微调（保持活人多变，不要机械复读）\n- " + "；".join(tips)


def calc_typing_delay(text: str, min_delay: float, max_delay: float) -> float:
    """按字数估算真人微信手机打字停顿间隔。"""
    if max_delay <= 0:
        return 0.0
    base = min(max_delay, min_delay + len(text) * 0.095)
    return max(min_delay, base) * random.uniform(0.85, 1.2)


def calc_shortcut_delay(text: str, min_delay: float, max_delay: float) -> float:
    """为规则直出的快捷回复计算「看消息 + 打字」自然缓冲，避免 0.1 秒瞬发长句露馅。"""
    if max_delay <= 0:
        return 0.0
    lo = max(0.85, min_delay)
    hi = max(lo + 0.4, min(max_delay, 2.8))
    base = min(hi, lo + len(text or "") * 0.065)
    return base * random.uniform(0.85, 1.18)


class MessageDebouncer:
    """借鉴大肥鱼 merge_debounce：短时间内连发多条微信消息合并成一条再请求模型。"""

    def __init__(
        self,
        window_seconds: float,
        handler: Callable[[IncomingMessage], Awaitable[None]],
        max_merged_chars: int = 1200,
    ) -> None:
        self.window = max(0.0, window_seconds)
        self.handler = handler
        self.max_merged_chars = max_merged_chars
        self._buffers: dict[str, list[IncomingMessage]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def submit(self, msg: IncomingMessage) -> None:
        text = (msg.text or "").strip()
        # 斜杠指令或关闭防抖时立即处理
        if self.window <= 0 or text.startswith("/"):
            await self.handler(msg)
            return

        sid = msg.session_id
        buf = self._buffers.setdefault(sid, [])
        buf.append(msg)
        old = self._tasks.get(sid)
        if old and not old.done():
            old.cancel()
        wait_sec = calc_dynamic_debounce(msg, self.window, buffered_count=len(buf))
        self._tasks[sid] = asyncio.create_task(self._flush_later(sid, wait_sec))

    async def _flush_later(self, sid: str, wait_sec: float) -> None:
        try:
            await asyncio.sleep(wait_sec)
        except asyncio.CancelledError:
            return
        batch = self._buffers.pop(sid, [])
        self._tasks.pop(sid, None)
        if not batch:
            return
        merged = self._merge_batch(batch)
        try:
            await self.handler(merged)
        except Exception:
            logger.exception("[debounce] 处理防抖批次消息异常 (session=%s)", sid)

    def _merge_batch(self, batch: list[IncomingMessage]) -> IncomingMessage:
        if len(batch) == 1:
            return batch[0]
        last = batch[-1]
        multi_sender = last.is_group and len({m.sender_name for m in batch if m.sender_name}) > 1
        texts = [
            f"[{m.sender_name}]: {m.text.strip()}" if multi_sender and m.sender_name else m.text.strip()
            for m in batch
            if (m.text or "").strip()
        ]
        # 若合并总长超限，先按单条截断避免某一条超长文本/XML 把前面短提问整段挤掉
        if sum(len(t) for t in texts) + len(texts) > self.max_merged_chars and len(texts) > 1:
            per_cap = max(120, self.max_merged_chars // len(texts))
            texts = [t[:per_cap] for t in texts]
        merged_text = "\n".join(texts)[-self.max_merged_chars :]
        images = [p for m in batch for p in m.image_paths]
        audios = [p for m in batch for p in m.audio_paths]
        files = [p for m in batch for p in m.file_paths]
        quotes = [m.quoted_text for m in batch if m.quoted_text]
        ambient: list[str] = []
        for m in batch:
            for line in m.ambient_context:
                if line not in ambient:
                    ambient.append(line)
        merged_raw = dict(last.raw) if isinstance(last.raw, dict) else ({} if multi_sender else last.raw)
        if isinstance(merged_raw, dict) and "allow_no_reply" in merged_raw:
            # 批次中只要有一条是直接 @ 或喊名字的，整批都不应被静默跳过
            merged_raw["allow_no_reply"] = all(
                isinstance(m.raw, dict) and bool(m.raw.get("allow_no_reply")) for m in batch
            )
        if multi_sender and isinstance(merged_raw, dict):
            merged_raw["multi_sender"] = True
            merged_raw["all_senders"] = [(m.sender_name, m.sender_id, m.text) for m in batch]
            merged_raw["last_sender_text"] = last.text
        return IncomingMessage(
            channel=last.channel,
            session_id=last.session_id,
            sender_id=last.sender_id,
            sender_name=last.sender_name,
            text=merged_text,
            is_group=last.is_group,
            message_id=last.message_id,
            image_paths=images,
            audio_paths=audios,
            file_paths=files,
            quoted_text=quotes[-1] if quotes else "",
            ambient_context=ambient[-10:],
            raw=merged_raw,
        )

    async def cancel_all(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._buffers.clear()


class GroupRateLimiter:
    """群聊单人防恶意刷屏限流器（管理员与私聊豁免，超限怼一句后静默冷却）。"""

    def __init__(self, limit: int = 5, window_sec: float = 60.0, cooldown_sec: float = 60.0) -> None:
        self.limit = max(1, limit)
        self.window = max(5.0, window_sec)
        self.cooldown = max(5.0, cooldown_sec)
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._cooldown_until: dict[tuple[str, str], float] = {}

    def check(self, session_id: str, user_key: str, *, now_ts: float | None = None) -> str:
        """返回 'allow' | 'warn'（首次超限提醒一次） | 'drop'（冷却中静默忽略）。"""
        now = now_ts if now_ts is not None else time.time()
        key = (session_id, (user_key or "unknown").strip().lower())
        until = self._cooldown_until.get(key, 0.0)
        if now < until:
            return "drop"
        buf = self._hits.setdefault(key, deque())
        cutoff = now - self.window
        while buf and buf[0] < cutoff:
            buf.popleft()
        if len(buf) >= self.limit:
            self._cooldown_until[key] = now + self.cooldown
            buf.clear()
            return "warn"
        buf.append(now)
        return "allow"
