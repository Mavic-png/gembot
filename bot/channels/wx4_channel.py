from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import html
import logging
import random
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import BotConfig
from ..models import IncomingMessage
from .base import BaseChannel, MessageHandler

logger = logging.getLogger(__name__)
_GROUP_PREFIX_RE = re.compile(r"^wxid_[0-9a-zA-Z_]+:\s*\n")
_GROUP_COUNT_TAIL_RE = re.compile(r"\s*[(\（]\d+[)\）]$")
_UIA_QUOTE_RE = re.compile(r"^(.*?)\s*\n引用\s+(.+?)\s+的消息\s*:\s*(.*)$", re.DOTALL)
_RECALL_ACTOR_RE = re.compile(r'^[“"「]?(.+?)[”"」]?\s*撤回了一条消息')
_PAT_ACTOR_RE = re.compile(r'^[“"「]?(.+?)[”"」]?\s*拍了拍\s*[“"「]?(.+?)[”"」]?(?:的.*)?$')
_MEDIA_REF_HINTS = (
    "图", "截", "照片", "看", "评", "评价", "上面", "刚发", "这个", "这啥",
    "语音", "听", "声音", "说的啥", "排轴", "配队", "阵容", "面板", "含金量",
    "视频", "动图", "表情", "文件", "文档", "记录", "吃瓜", "偷图",
)
_FOLLOWUP_MEDIA_TYPES = frozenset({"image", "emotion", "voice", "video", "file"})
_FOLLOWUP_MEDIA_WINDOW_SEC = 20.0
_FOLLOWUP_DEBOUNCE_GRACE_SEC = 4.9
_FOLLOWUP_PLACEHOLDERS = frozenset({
    "（在群里@了你一下）", "（引用回复了你）",
    "[发送了一张图片]", "[发送了一个表情包]", "[发送了一条语音消息]", "[发送了一段视频]",
})
_GROUP_HOT_TOGGLE_CMDS = frozenset({"/要炸就炸的暴力点", "/回家睡觉", "/智能模式"})
_BOT_WAKE_ALIASES = ("氢基米", "基米", "米米", "氢氢", "氢大小姐", "hydrogen", "neon")
_GROUP_ACTIVE_WINDOW_SEC = 300.0
_GROUP_SAME_SPEAKER_LOCK_SEC = 120.0
_TRIVIAL_ACK_WORDS = frozenset({
    "嗯", "嗯嗯", "哦", "哦哦", "行", "好的", "好", "ok", "okay", "收到", "1", "6",
    "好的呢", "好嘞", "可以", "没问题", "懂了", "知道了", "哈哈", "哈哈哈", "草", "笑死",
})
_QUOTE_UTILITY_CUES = (
    "入典", "记入史册", "留个底", "载入史册", "收录语录", "钉在耻辱柱",
    "太长不看", "帮我总结", "总结一下这个", "省流", "配字", "做成表情包", "加字",
)
_OTHER_AT_RE = re.compile(r"(?:^|[\s，。！？,!?])@([^\s@\u2005]{1,24})")
_CHIME_KEYWORDS = (
    # 游戏 / 电竞开黑
    "打瓦", "无畏契约", "cs2", "csgo", "ff7", "五排", "开黑", "上号", "上分", "掉分",
    "排位", "连跪", "十连跪", "排位连跪", "连胜", "晋级", "翻盘", "mvp", "战绩",
    "steam", "黑神话", "崩铁", "原神", "鸣潮", "绝区零", "英雄联盟", "lol", "金s", "神话",
    "康康", "zmjjkk", "edg", "xlg", "战狗", "赛程", "比赛", "fps",
    # 群常用梗 / 机器人 / AI
    "kskbl", "zdjd", "wkzkbl", "cxy", "基米", "氢基米", "克娘", "deepseek",
    # 日常吃喝 / 熬夜 / 二次元 / B站
    "吃啥", "吃什么", "夜宵", "外卖", "奶茶", "咖啡", "好困", "睡不着", "熬夜", "通宵",
    "加班", "下班", "周末", "放假", "抽卡", "歪了", "出金", "出货", "保底",
    "显卡", "电脑", "b站", "番剧", "新番", "动漫", "电影", "大肥鱼", "七海", "手办",
)
_CHIME_QUESTION_CUES = ("？", "?", "有没有", "推荐", "怎么", "咋", "谁", "吗", "么", "啥")
_CHIME_PRESETS: dict[str, dict[str, Any]] = {
    "off": {"enabled": False, "topic_prob": 0.0, "lively_prob": 0.0, "cooldown": 300, "min_len": 999, "need_lively_ctx": True},
    "low": {"enabled": True, "topic_prob": 0.30, "lively_prob": 0.0, "cooldown": 300, "min_len": 999, "need_lively_ctx": True},
    "medium": {"enabled": True, "topic_prob": 0.40, "lively_prob": 0.12, "cooldown": 240, "min_len": 6, "need_lively_ctx": True},
    "high": {"enabled": True, "topic_prob": 0.55, "lively_prob": 0.22, "cooldown": 150, "min_len": 5, "need_lively_ctx": False},
}


def _has_other_at(text: str) -> bool:
    """检查剔除 @机器人 之后，正文是否仍在明确 @ 其他群友。"""
    for m in _OTHER_AT_RE.finditer(text or ""):
        token = m.group(1).strip()
        if not token:
            continue
        low = token.lower()
        if "." in low and low.endswith((".com", ".cn", ".net", ".org", ".io")):
            continue
        return True
    return False


def _matches_name_token(low_text: str, name: str) -> bool:
    """判断小写文本中是否包含机器人名称；纯 ASCII 词加字母数字边界避免英文单词误触。"""
    sn = (name or "").strip().lower()
    if len(sn) < 2 or not low_text:
        return False
    if sn.isascii() and sn.replace("_", "").isalnum():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(sn)}(?![a-z0-9])", low_text))
    return sn in low_text


def _mentions_bot_alias(
    text: str, self_name: str = "", extra_self_names: tuple[str, ...] | list[str] | set[str] = ()
) -> bool:
    """检查群消息是否点名喊了机器人昵称、群昵称或常见别名。"""
    low = (text or "").lower()
    if not low:
        return False
    for cand in (*_BOT_WAKE_ALIASES, self_name, *extra_self_names):
        if _matches_name_token(low, cand):
            return True
    return False


def _strip_self_mentions(text: str, names: list[str]) -> tuple[bool, str]:
    """大小写不敏感地识别并剥离 @机器人（兼容 env 昵称、微信实时昵称、群昵称与内置别名）。"""
    if not text or "@" not in text or not names:
        return False, text
    cleaned = text
    mentioned = False
    seen: set[str] = set()
    ordered: list[str] = []
    for raw_n in names:
        n = (raw_n or "").strip()
        if not n or n.lower() in seen:
            continue
        seen.add(n.lower())
        ordered.append(n)
    ordered.sort(key=len, reverse=True)
    for n in ordered:
        is_ascii_tail = n[-1].isascii() and (n[-1].isalnum() or n[-1] == "_")
        pat = (
            rf"@{re.escape(n)}(?:[\u2005\u00a0\s]+|(?![a-zA-Z0-9_]))"
            if is_ascii_tail
            else rf"@{re.escape(n)}[\u2005\u00a0\s]*"
        )
        new_txt, count = re.subn(pat, "", cleaned, flags=re.IGNORECASE)
        if count > 0:
            mentioned = True
            cleaned = new_txt
    return mentioned, cleaned.strip()


def _is_trivial_ack(text: str) -> bool:
    """判断是否为群聊中无明确对话意图的纯附和短词（嗯/好的/收到/ok/1 等）。"""
    s = re.sub(r"[\s~～!！。.,，、]+", "", text or "").lower()
    return bool(s) and s in _TRIVIAL_ACK_WORDS


def _xml_tag(xml_text: str, tag: str) -> str:
    m = re.search(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", xml_text, re.DOTALL | re.IGNORECASE)
    if not m:
        return ""
    val = m.group(1).strip()
    if val.startswith("<![CDATA[") and val.endswith("]]>"):
        val = val[9:-3]
    return html.unescape(val).strip()


def _extract_card_url(xml_text: str) -> str:
    """提取微信卡片直链，并兼容 B 站微信小程序 (<weappinfo><pagepath>) 里的 bvid/avid。"""
    url = _xml_tag(xml_text, "url").strip()
    if url.startswith(("http://", "https://")):
        m_bv = re.search(r"\b(BV[0-9A-Za-z]{10})\b", url)
        if m_bv and "bilibili.com" in url.lower():
            return f"https://www.bilibili.com/video/{m_bv.group(1)}"
        return url[:220]
    pagepath = _xml_tag(xml_text, "pagepath").strip()
    if pagepath:
        m_bv = re.search(r"\b(BV[0-9A-Za-z]{10})\b", pagepath)
        if m_bv:
            return f"https://www.bilibili.com/video/{m_bv.group(1)}"
        m_av = re.search(r"(?:avid|aid)=(\d+)", pagepath, re.IGNORECASE)
        if m_av:
            return f"https://www.bilibili.com/video/av{m_av.group(1)}"
    return ""


def _format_appmsg_card(xml_text: str) -> str:
    """提取合并转发聊天记录、微信分享卡片 / B站(含小程序) / 公众号 / 视频号卡片摘要。"""
    from ..media_tools import parse_merged_chat_record

    merged = parse_merged_chat_record(xml_text)
    if merged:
        return merged
    low = (xml_text or "").lower()
    if "<finderfeed" in low:
        ff = _xml_tag(xml_text, "finderFeed") or xml_text
        nick = _xml_tag(ff, "nickname")
        desc = re.sub(r"\s+", " ", _xml_tag(ff, "desc")).strip()
        head = f"微信视频号(转发他人·博主:{nick})" if nick else "微信视频号(转发他人)"
        return f"[{head}: {desc[:140]}]" if desc else f"[{head}]"
    title = re.sub(r"\s+", " ", _xml_tag(xml_text, "title")).strip()
    des = re.sub(r"\s+", " ", _xml_tag(xml_text, "des")).strip()
    source = (
        _xml_tag(xml_text, "sourcedisplayname")
        or _xml_tag(xml_text, "appname")
    ).strip()
    url = _extract_card_url(xml_text)
    if not title and not des and not url:
        return ""
    bits = [f"分享卡片: {title[:90]}" if title else "分享卡片"]
    if source and source not in title:
        bits.append(f"转发自他人/公众号: {source[:24]}")
    else:
        bits.append("转发他人内容")
    if des and des != title:
        bits.append(f"简介: {des[:140]}")
    if url:
        bits.append(f"链接: {url}")
    return "[" + " | ".join(bits) + "]"


def extract_quote_media_ref(raw_content: str) -> dict[str, str]:
    """从微信引用消息 XML (<refermsg>) 提取被引用原消息的 svrid、类型(3=图,34=语音,47=表情)与作者。"""
    text = _GROUP_PREFIX_RE.sub("", raw_content or "").strip()
    if "<refermsg" not in text.lower():
        return {}
    ref_block = _xml_tag(text, "refermsg")
    if not ref_block:
        return {}
    return {
        "svrid": _xml_tag(ref_block, "svrid").strip(),
        "ref_type": _xml_tag(ref_block, "type").strip(),
        "author": _xml_tag(ref_block, "displayname").strip(),
    }


def parse_quote_and_card(
    msg: Any,
    raw_content: str,
    *,
    self_name: str = "",
    self_wxid: str = "",
    extra_self_names: tuple[str, ...] | list[str] | set[str] = (),
) -> tuple[str, str, bool]:
    """解析微信 4.x 引用消息（DB XML / UIA QuoteMessage）与分享卡片/视频号摘要。
    返回 (清洗后的正文, 引用摘要文本, 是否在引用回复机器人自己)。
    """
    text = _GROUP_PREFIX_RE.sub("", raw_content or "").strip()
    self_names = {
        n.strip().lower()
        for n in (self_name, self_wxid, *extra_self_names)
        if n and n.strip()
    }

    def _is_self_ref(author: str, usr: str = "") -> bool:
        if not self_names:
            return False
        a, u = (author or "").strip().lower(), (usr or "").strip().lower()
        return (bool(a) and a in self_names) or (bool(u) and u in self_names)

    # 1. UIA QuoteMessage 对象属性
    q_nick = str(getattr(msg, "quote_nickname", "") or "").strip()
    q_body = str(getattr(msg, "quote_content", "") or "").strip()
    if q_nick or q_body:
        quoted = f"{q_nick}: {q_body}" if q_nick else q_body
        return text, quoted[:240], _is_self_ref(q_nick)

    # 2. 纯文本 UIA 引用格式
    m_uia = _UIA_QUOTE_RE.match(text)
    if m_uia:
        body, author, qtext = m_uia.group(1).strip(), m_uia.group(2).strip(), m_uia.group(3).strip()
        quoted = f"{author}: {qtext}" if author else qtext
        return body, quoted[:240], _is_self_ref(author)

    # 3. DB XML 格式（引用 <refermsg> 或分享卡片/视频号 <appmsg>/<finderFeed>）
    low = text.lower()
    if "<appmsg" in low or "<refermsg" in low or "<finderfeed" in low:
        title = _xml_tag(text, "title")
        if "<refermsg" in low:
            ref_block = _xml_tag(text, "refermsg")
            author = _xml_tag(ref_block, "displayname")
            chatusr = _xml_tag(ref_block, "chatusr") or _xml_tag(ref_block, "fromusr")
            ref_type = _xml_tag(ref_block, "type").strip()
            ref_body = _xml_tag(ref_block, "content")
            rb_low = ref_body.lower()
            if "<appmsg" in rb_low or "<finderfeed" in rb_low:
                ref_body = _format_appmsg_card(ref_body) or "[卡片消息]"
            elif ref_type == "3" or "<img" in rb_low:
                ref_body = "[图片]"
            elif ref_type == "34" or "<voicemsg" in rb_low:
                ref_body = "[语音]"
            elif ref_type == "43" or "<videomsg" in rb_low:
                ref_body = "[视频]"
            elif ref_type == "47" or "<emoji" in rb_low:
                ref_body = "[表情包]"
            elif "<msg" in rb_low:
                inner_title = _xml_tag(ref_body, "title")
                ref_body = inner_title or "[图片/卡片消息]"
            quoted = f"{author}: {ref_body}" if author else ref_body
            q_cap = 1200 if "[合并转发聊天记录:" in ref_body else 420
            return title or text, quoted[:q_cap], _is_self_ref(author, chatusr)
        card = _format_appmsg_card(text)
        if card:
            return card, "", False

    return raw_content, "", False


def _get_hwnd_pid(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _list_pid_visible_hwnds(pid: int) -> set[int]:
    if sys.platform != "win32" or not pid:
        return set()
    try:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        out: set[int] = set()
        cb_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum(hwnd: int, _lp: int) -> bool:
            if u32.IsWindowVisible(hwnd):
                p = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                if p.value == pid:
                    out.add(int(hwnd))
            return True

        u32.EnumWindows(cb_t(_enum), 0)
        return out
    except Exception:
        return set()


def _send_shift_at_key() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        u32 = ctypes.windll.user32
        u32.keybd_event(0x10, 0x2A, 0, 0)
        time.sleep(0.02)
        u32.keybd_event(0x32, 0x03, 0, 0)
        time.sleep(0.02)
        u32.keybd_event(0x32, 0x03, 2, 0)
        time.sleep(0.02)
        u32.keybd_event(0x10, 0x2A, 2, 0)
    except Exception:
        pass


def _count_win_children(win: Any) -> int:
    try:
        return len(win.GetChildren()) if win is not None else 0
    except Exception:
        return 0


def _find_at_popup_item(win: Any, who: str, max_depth: int = 6) -> Any:
    """在微信主窗 UIA 浅层子树中查找 @ 成员弹层里匹配昵称的候选条目（跳过消息/会话列表）。"""
    if win is None or not who:
        return None
    target = who.strip().lower()
    hit: list[Any] = [None]

    def _walk(node: Any, depth: int) -> None:
        if hit[0] is not None or depth > max_depth:
            return
        try:
            children = node.GetChildren()
        except Exception:
            return
        for ch in children:
            try:
                aid = str(getattr(ch, "AutomationId", "") or "")
                if aid in {"chat_message_list", "chat_log_message_list", "session_list", "chat_input_field"}:
                    continue
                if getattr(ch, "IsOffscreen", False):
                    continue
                ctype = str(getattr(ch, "ControlTypeName", "") or "")
                cname = str(getattr(ch, "ClassName", "") or "").lower()
                nm = str(getattr(ch, "Name", "") or "").strip()
            except Exception:
                continue
            if nm and target in nm.lower() and (
                ctype == "ListItemControl" or "mention" in cname or "at" in cname or "popup" in cname
            ):
                hit[0] = ch
                return
            _walk(ch, depth + 1)

    _walk(win, 0)
    return hit[0]


def _is_blank_wxgf_image(path: Path) -> bool:
    """检测 PC 微信 4.x WXGF 双层透明图错解导致的纯白/纯色异常帧（std<2.0 或 Lavc 零尾空白 JPEG）。"""
    try:
        raw = path.read_bytes()
    except Exception:
        return False
    if not raw:
        return True
    # 1) 优先用 Pillow 精确校验像素标准差（全白/全黑/单色画布 stddev 接近 0，正常白底黑字表情包 stddev > 15）
    try:
        from PIL import Image, ImageStat

        with Image.open(path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((160, 160))
            st = ImageStat.Stat(rgb)
            return max(st.stddev) < 2.0
    except Exception:
        pass
    # 2) 无 Pillow 时的零依赖字节指纹兜底（ffmpeg Lavc 解码纯白透明层 JPEG 的典型特征）
    return (
        raw[:2] == b"\xff\xd8"
        and b"Lavc" in raw[:48]
        and raw.endswith(b"\x00" * 8 + b"\xff\xd9")
        and len(raw) < 32000
    )


def _chat_name_matches(cur: str | None, target: str) -> bool:
    """严格比对当前微信聊天窗口名与目标会话名（允许忽略群名末尾人数括号，拒绝模糊子串误发）。"""
    c = _GROUP_COUNT_TAIL_RE.sub("", (cur or "").strip()).strip()
    t = _GROUP_COUNT_TAIL_RE.sub("", (target or "").strip()).strip()
    return bool(c and t and c == t)


class WX4DesktopChannel(BaseChannel):
    """PC 微信 4.x 桌面通道：原生适配 wechatauto-replica (`wechatauto`) / wx4py / wxauto4。

    提示：该通道会操作本地 PC 微信桌面窗口，发消息时会短暂占用焦点；
    若你日常也在同一台电脑使用主号微信，建议优先用 `BOT_CHANNEL=ilink`（后台静默不抢焦点），
    或在虚拟机 / 挂机小号环境中切换到 `BOT_CHANNEL=wx4`。
    """

    channel_name = "wx4"

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.listen_chats = list(config.wx4_listen_chats)
        self.group_at_only = config.wx4_group_at_only
        self.self_name = config.wx4_self_name
        self.poll_interval = config.wx4_poll_interval
        self.group_chime_in = config.wx4_group_chime_in
        self.group_chime_level: str = "medium" if config.wx4_group_chime_in else "off"
        self.group_chime_prob = config.wx4_group_chime_prob
        self.group_chime_cooldown = config.wx4_group_chime_cooldown
        self._last_chime_kind: dict[str, str] = {}
        self._bili_kb_kw_cache: tuple[float, tuple[str, ...]] = (0.0, ())
        self._stop_event = asyncio.Event()
        self._ui_lock = asyncio.Lock()
        self._backend_name = ""
        self._wx: Any = None
        self._self_wxid: str = ""
        self._session_wxids: dict[str, str] = {}
        self.voice_hotkey_override: str = ""
        self._extra_self_names: set[str] = set()
        self._group_self_names: dict[str, tuple[float, set[str]]] = {}
        self._media_downloader: Any = None
        self._incoming_img_dir = config.resolve_path("data/incoming_images")
        self._incoming_img_dir.mkdir(parents=True, exist_ok=True)
        # 群聊旁听上下文缓冲（不回复不刷屏，被 @ 时提供前因后果）与近期媒体/引用媒体索引
        self._group_ambient: dict[str, deque[tuple[float, str, str]]] = {}
        self._group_recent_media: dict[str, deque[tuple[float, str, str, Any, Any]]] = {}
        self._recent_at_speakers: dict[tuple[str, str], tuple[float, str]] = {}
        self._chat_media_index: dict[str, deque[tuple[float, str, str, str, Any, Any]]] = {}
        self._chat_recent_msgs: dict[str, deque[tuple[float, str, str, str]]] = {}
        self._recall_mode: str = config.recall_catch_mode
        self._pat_enabled: bool = config.pat_reply_enabled
        self._recall_last_at: dict[str, float] = {}
        self._pat_last_at: dict[str, float] = {}
        self._group_last_chime: dict[str, float] = {}
        self._group_echo_recent: dict[str, deque[tuple[float, str, str]]] = {}
        self._group_last_echo: dict[str, float] = {}
        self._proactive_active_until: dict[str, float] = {}
        self._group_msg_seq: dict[str, int] = {}
        self.group_reply_mode: str = "at_only" if config.wx4_group_at_only else "free"
        self._group_free_chat: dict[str, bool] = {}
        self._group_mode_overrides: dict[str, str] = {}
        self._group_active_until: dict[str, tuple[float, str]] = {}
        self._last_raw_media: dict[str, Path] = {}
        self._group_logger: Any = None
        self._ui_executor: ThreadPoolExecutor | None = None
        self._ui_com_inited: bool = False
        self._ui_hang_streak: int = 0
        self._fatal_error: RuntimeError | None = None

    async def _run_ui(self, fn: Any, *, timeout: float = 25.0, label: str = "ui") -> Any:
        """在专用单线程 COM STA 执行器上运行微信 UIA 操作并加超时保护，防多线程 COM 闪退与永久死锁。"""
        loop = asyncio.get_running_loop()
        if self._ui_executor is None:
            self._ui_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wx4-ui")

        def _wrapped() -> Any:
            if not self._ui_com_inited and sys.platform == "win32":
                try:
                    import ctypes

                    ctypes.windll.ole32.CoInitialize(None)
                except Exception:
                    pass
                self._ui_com_inited = True
            return fn()

        try:
            res = await asyncio.wait_for(loop.run_in_executor(self._ui_executor, _wrapped), timeout=timeout)
            self._ui_hang_streak = 0
            return res
        except asyncio.TimeoutError:
            self._ui_hang_streak += 1
            logger.error(
                "[wx4] UI 操作「%s」超时 %.1fs（连续第 %d 次，可能微信弹窗或虚拟机锁屏卡死）",
                label,
                timeout,
                self._ui_hang_streak,
            )
            old_exec = self._ui_executor
            self._ui_executor = None
            self._ui_com_inited = False
            if old_exec is not None:
                old_exec.shutdown(wait=False, cancel_futures=True)
            if self._ui_hang_streak >= 3:
                self._fatal_error = RuntimeError(
                    f"wx4 UI 连续 {self._ui_hang_streak} 次超时卡死，主动退出触发看门狗重启"
                )
                self._stop_event.set()
            return None

    def _check_listener_alive(self) -> tuple[bool, str]:
        """巡检 wechatauto 后台监听线程与微信进程是否存活，防止静默假死。"""
        wx = self._wx
        if wx is None:
            return False, "WeChat 驱动句柄为空"
        for attr in ("_listen_thread", "_listener_thread", "listen_thread", "_thread"):
            t = getattr(wx, attr, None)
            if isinstance(t, threading.Thread) and not t.is_alive():
                return False, f"监听线程 {attr} 已退出"
        for flag in ("_listening", "_running", "is_listening"):
            val = getattr(wx, flag, None)
            if isinstance(val, bool) and not val:
                return False, f"监听标志 {flag}=False"
        pid = getattr(wx, "_pid", None) or getattr(getattr(wx, "_db", None), "pid", None)
        if isinstance(pid, int) and pid > 0 and sys.platform == "win32":
            try:
                import ctypes

                k32 = ctypes.windll.kernel32
                h = k32.OpenProcess(0x1000, False, pid)
                if h:
                    code = ctypes.c_ulong()
                    ok = bool(k32.GetExitCodeProcess(h, ctypes.byref(code)))
                    k32.CloseHandle(h)
                    if ok and code.value != 259:
                        return False, f"PC 微信进程 (PID={pid}) 已退出"
            except Exception:
                pass
        return True, ""

    def set_group_logger(self, fn: Any) -> None:
        self._group_logger = fn

    def set_recall_mode(self, mode: str) -> str:
        m = (mode or "expose").strip().lower()
        if m in {"on", "expose", "1", "true", "开"}:
            self._recall_mode = "expose"
        elif m in {"tease", "soft", "含蓄"}:
            self._recall_mode = "tease"
        elif m in {"off", "0", "false", "关"}:
            self._recall_mode = "off"
        return self._recall_mode

    def parse_sys_event(
        self, chat_name: str, mtype: str, raw_content: str, *, now_ts: float | None = None
    ) -> tuple[str, str, str] | None:
        """解析撤回消息与拍一拍系统事件，返回 (kind, actor, synthetic_prompt) 或 None。"""
        raw = _GROUP_PREFIX_RE.sub("", raw_content or "").strip()
        if not raw:
            return None
        now = now_ts if now_ts is not None else time.time()
        plain = re.sub(r"<[^>]+>", "", _xml_tag(raw, "replacemsg") or raw).strip()

        # 1. 撤回抓包
        if mtype == "recall" or "撤回了一条消息" in plain or "<revokemsg" in raw.lower():
            if self._recall_mode == "off":
                return None
            if plain.startswith(("你撤回", "我撤回")):
                return None
            if now - self._recall_last_at.get(chat_name, 0.0) < 25.0:
                return None
            m_act = _RECALL_ACTOR_RE.match(plain)
            actor = (m_act.group(1) if m_act else "").strip(' "\'“”「」') or "某人"
            self_lows = {n.lower() for n in self._get_self_names(chat_name)}
            if actor.lower() in self_lows:
                return None
            svrid = _xml_tag(raw, "newmsgid").strip()
            orig = ""
            cutoff = now - 300.0
            for ts, sid, s, txt in reversed(self._chat_recent_msgs.get(chat_name) or ()):
                if ts < cutoff:
                    continue
                if svrid and sid and sid == svrid:
                    orig = txt
                    break
                if not svrid and actor != "某人" and (actor in s or s in actor):
                    orig = txt
                    break
            self._recall_last_at[chat_name] = now
            if self._recall_mode == "expose" and orig:
                prompt = (
                    f"[系统事件: 「{actor}」刚刚秒撤回了一条消息，原话是「{orig[:100]}」。"
                    "请用俏皮吃瓜抓现行的口吻简短调侃一句，别写长篇大论！]"
                )
            else:
                prompt = (
                    f"[系统事件: 「{actor}」刚刚偷偷撤回了一条消息，显得有点心虚。"
                    "请用轻松看热闹的损友口吻简短起哄调侃一句！]"
                )
            return "recall", actor, prompt

        # 2. 拍一拍反击
        if "拍了拍" in plain and self._pat_enabled:
            if plain.startswith(("我拍了拍", "你拍了拍")):
                return None
            m_pat = _PAT_ACTOR_RE.match(plain)
            if not m_pat:
                return None
            actor = m_pat.group(1).strip(' "\'“”「」')
            target = m_pat.group(2).strip(' "\'“”「」')
            self_lows = {n.lower() for n in self._get_self_names(chat_name)}
            t_low = target.lower()
            hit_self = target in {"我", "自己"} or any(sl and sl in t_low for sl in self_lows)
            if not hit_self or (actor.lower() in self_lows):
                return None
            if now - self._pat_last_at.get(chat_name, 0.0) < 20.0:
                return None
            self._pat_last_at[chat_name] = now
            prompt = (
                f"[系统事件: 「{actor}」刚刚拍了拍你。"
                "请用俏皮轻傲娇的熟人损友口吻，回一句 10~25 字的自然调侃！]"
            )
            return "pat", actor, prompt
        return None

    def group_message_seq(self, session_id: str) -> int:
        return self._group_msg_seq.get(session_id, 0)

    def get_group_mode(self, chat_name: str) -> str:
        """返回指定群聊当前的触发模式：at_only / smart / free。"""
        ov = self._group_mode_overrides.get(chat_name)
        if ov in {"at_only", "smart", "free"}:
            return ov
        if chat_name in self._group_free_chat:
            return "free" if self._group_free_chat[chat_name] else "at_only"
        if self.group_reply_mode == "smart":
            return "smart"
        return "at_only" if self.group_at_only else "free"

    def set_group_mode(self, chat_name: str, mode: str) -> str:
        """按群热切换触发模式：at_only（仅@）/ smart（智能读空气）/ free（自由聊）。"""
        m = (mode or "smart").strip().lower()
        if m not in {"at_only", "smart", "free"}:
            m = "smart"
        self._group_mode_overrides[chat_name] = m
        self._group_free_chat[chat_name] = (m == "free")
        labels = {"at_only": "回家睡觉(仅@回复)", "smart": "智能读空气(喊名+连聊+AI静默)", "free": "火力全开(自由聊)"}
        logger.info("[wx4] 群聊「%s」已热切换为：%s", chat_name, labels[m])
        return m

    def is_group_free_chat(self, chat_name: str) -> bool:
        """返回指定群聊当前是否处于「火力全开」（免 @ 无差别对话）模式。"""
        return self.get_group_mode(chat_name) == "free"

    def set_group_free_chat(self, chat_name: str, enabled: bool) -> bool:
        """按群热切换无差别对话（True=火力全开，False=仅 @ 回复）。"""
        self.set_group_mode(chat_name, "free" if enabled else "at_only")
        return bool(enabled)

    def mark_group_engaged(self, chat_name: str, speaker: str = "", *, now_ts: float | None = None) -> None:
        """刷新群聊 2.5 分钟连续对话窗口（喊名/@/机器人真正回复后触发）。"""
        now = now_ts if now_ts is not None else time.time()
        self._group_active_until[chat_name] = (now + _GROUP_ACTIVE_WINDOW_SEC, speaker)

    def mark_proactive_window(
        self, chat_name: str, duration_sec: float = 150.0, *, now_ts: float | None = None
    ) -> None:
        """群聊主动分享后开启短时接茬窗口（含 at_only 模式），便于接住群友不带 @ 的回话。"""
        now = now_ts if now_ts is not None else time.time()
        self._proactive_active_until[chat_name] = max(
            self._proactive_active_until.get(chat_name, 0.0), now + max(10.0, float(duration_sec))
        )

    def record_ambient_text(self, chat_name: str, sender: str, text: str) -> None:
        """将 AI 选择静默跳过的群聊消息补记入旁听缓冲，保持后续吃瓜上下文连贯。"""
        if chat_name and text:
            self._group_ambient.setdefault(chat_name, deque(maxlen=12)).append((time.time(), sender, text[:180]))

    def restore_group_ambient(
        self, chat_name: str, prior_lines: list[str], sender: str, text: str
    ) -> None:
        """AI 输出 [NO_REPLY] 时，把本轮前情与当前发言去重放回旁听滑动缓冲，防上下文丢失或重复堆叠。"""
        if not chat_name:
            return
        now = time.time()
        buf = self._group_ambient.setdefault(chat_name, deque(maxlen=14))
        existing = list(buf)
        buf.clear()
        seen: set[tuple[str, str]] = set()

        def _push(ts: float, spk: str, body: str) -> None:
            key = (spk, body)
            if body and key not in seen:
                seen.add(key)
                buf.append((ts, spk, body))

        for ln in (prior_lines or [])[-8:]:
            s = str(ln or "").strip()
            if not s or s.startswith("（系统提示："):
                continue
            m = re.match(r"^\[群友\s+(.+?)\]:\s*(.+)$", s)
            if m:
                _push(now, m.group(1), m.group(2)[:140])
            else:
                _push(now, "群友", s[:140])
        if text:
            _push(now, sender or "群友", text[:180])
        for ts, spk, body in existing:
            _push(ts, spk, body)

    def _maybe_group_echo(
        self,
        chat_name: str,
        sender: str,
        text: str,
        *,
        now_ts: float | None = None,
        roll: float | None = None,
    ) -> str:
        """群聊自然跟风复读：2 位以上不同群友 60 秒内刷出相同短句/梗时，小概率顺手 +1 复读（0 LLM 开销）。"""
        if not self.group_chime_in or self.get_group_mode(chat_name) == "at_only":
            return ""
        cleaned = (text or "").strip()
        if (
            not cleaned
            or len(cleaned) > 12
            or cleaned.startswith(("/", "["))
            or "@" in cleaned
            or "http://" in cleaned
            or "https://" in cleaned
        ):
            return ""
        now = now_ts if now_ts is not None else time.time()
        q = self._group_echo_recent.setdefault(chat_name, deque(maxlen=8))
        while q and (now - q[0][0]) > 60.0:
            q.popleft()
        key = cleaned.lower()
        q.append((now, sender or "群友", key))
        senders = {s for _t, s, k in q if k == key}
        if len(senders) < 2:
            return ""
        if (now - self._group_last_echo.get(chat_name, 0.0)) < 600.0:
            return ""
        prob = 0.55 if len(senders) >= 3 else 0.28
        r = roll if roll is not None else random.random()
        if r >= prob:
            return ""
        self._group_last_echo[chat_name] = now
        q.clear()
        return cleaned

    def set_chime_level(self, level: str) -> str:
        """切换群聊主动插嘴挡位：off（关）/ low（克制）/ medium（适中）/ high（活跃）。"""
        lv = (level or "medium").strip().lower()
        if lv not in _CHIME_PRESETS:
            lv = "medium"
        p = _CHIME_PRESETS[lv]
        self.group_chime_level = lv
        self.group_chime_in = bool(p["enabled"])
        self.group_chime_prob = float(p["topic_prob"])
        self.group_chime_cooldown = int(p["cooldown"])
        return lv

    def _get_dynamic_chime_keywords(self, now: float) -> tuple[str, ...]:
        ts, kws = self._bili_kb_kw_cache
        if now - ts < 30.0:
            return kws
        out: list[str] = []
        try:
            from ..bili_kb import load_bili_kb

            for it in load_bili_kb(self.config.root_dir):
                for tok in [it.get("topic"), *(it.get("aliases") or [])]:
                    s = str(tok or "").strip().lower()
                    if len(s) >= 2 and s not in out:
                        out.append(s)
        except Exception:
            pass
        res = tuple(out[:40])
        self._bili_kb_kw_cache = (now, res)
        return res

    def _should_group_chime_in(
        self, chat_name: str, text: str, *, now_ts: float | None = None, roll: float | None = None
    ) -> bool:
        lv = self.group_chime_level if self.group_chime_level in _CHIME_PRESETS else ("medium" if self.group_chime_in else "off")
        if not self.group_chime_in or lv == "off" or not text:
            return False
        cleaned = text.strip()
        if not cleaned or _is_trivial_ack(cleaned):
            return False
        now = now_ts if now_ts is not None else time.time()
        last = self._group_last_chime.get(chat_name, 0.0)
        if now - last < self.group_chime_cooldown:
            return False
        preset = _CHIME_PRESETS[lv]
        low = cleaned.lower()
        dyn_kws = self._get_dynamic_chime_keywords(now)
        is_topic = any(kw in low for kw in _CHIME_KEYWORDS) or any(kw in low for kw in dyn_kws)
        r = roll if roll is not None else random.random()
        if is_topic:
            topic_p = self.group_chime_prob if self.group_chime_prob > 0 else float(preset["topic_prob"])
            if topic_p <= 0 or r >= topic_p:
                return False
            self._group_last_chime[chat_name] = now
            self._last_chime_kind[chat_name] = "topic"
            return True

        lively_p = float(preset["lively_prob"])
        if lively_p <= 0 or len(cleaned) < int(preset["min_len"]):
            return False
        if preset["need_lively_ctx"]:
            has_q = any(c in cleaned for c in _CHIME_QUESTION_CUES)
            amb = self._group_ambient.get(chat_name) or ()
            recent_amb = sum(1 for ts, _s, _t in amb if (now - ts) <= 180.0)
            if not has_q and recent_amb < 2:
                return False
        if r >= lively_p:
            return False
        self._group_last_chime[chat_name] = now
        self._last_chime_kind[chat_name] = "lively"
        return True

    def _connect_backend(self) -> None:
        errors: list[str] = []
        # wechatauto-replica 的真实导入包名是 wechatauto
        for mod_name in ("wechatauto", "wechatauto_replica", "wxauto4", "wxautox4", "wxauto"):
            try:
                mod = __import__(mod_name)
            except ImportError as exc:
                errors.append(f"{mod_name}: {exc}")
                continue
            if not hasattr(mod, "WeChat"):
                errors.append(f"{mod_name}: 缺少 WeChat 类")
                continue
            try:
                self._wx = mod.WeChat()
                self._backend_name = mod_name
                live_nick = str(getattr(self._wx, "nickname", "") or "").strip()
                if live_nick:
                    if not self.self_name:
                        self.self_name = live_nick
                    elif live_nick.lower() != self.self_name.lower():
                        self._extra_self_names.add(live_nick)
                db = getattr(self._wx, "_db", None)
                if db is not None and hasattr(db, "get_self_info"):
                    try:
                        info = db.get_self_info() or {}
                        self._self_wxid = str(info.get("username") or "").strip()
                        db_nick = str(info.get("nick_name") or info.get("nickname") or "").strip()
                        if db_nick:
                            if not self.self_name:
                                self.self_name = db_nick
                            elif db_nick.lower() != self.self_name.lower():
                                self._extra_self_names.add(db_nick)
                    except Exception:
                        pass
                logger.info(
                    "[wx4] 已连接 PC 微信桌面驱动: %s (识别昵称=%s)",
                    mod_name,
                    "/".join(self._get_self_names()) or "未知",
                )
                return
            except Exception as exc:
                errors.append(f"{mod_name}.WeChat() 初始化失败: {exc}")
                logger.warning("[wx4] 驱动 %s 初始化失败: %s", mod_name, exc)

        try:
            wx4py = __import__("wx4py")
            if hasattr(wx4py, "WeChatClient"):
                self._wx = wx4py.WeChatClient(auto_connect=True)
                self._backend_name = "wx4py"
                logger.info("[wx4] 已连接 PC 微信桌面驱动: wx4py")
                return
        except Exception as exc:
            errors.append(f"wx4py: {exc}")

        detail = " | ".join(errors[:4])
        raise RuntimeError(
            f"未能连接 PC 微信 4.x Python 驱动库（{detail}）。\n"
            "请确认：1) 已安装 pip install wechatauto-replica；2) PC 微信 4.1.12+ 已登录且窗口可见。"
        )

    def _refresh_group_self_names(self, chat_name: str, chat: Any) -> None:
        """定期从当前群成员表拉取机器人自己的群昵称（如改群名片为 Neon），兼容热改名。"""
        if not chat_name or not self._self_wxid or not hasattr(chat, "GetGroupMembers"):
            return
        now = time.time()
        cached = self._group_self_names.get(chat_name)
        if cached and (now - cached[0]) < 180.0:
            return
        found: set[str] = set()
        try:
            for mem in chat.GetGroupMembers() or []:
                if str(mem.get("username") or "").strip() != self._self_wxid:
                    continue
                for k in ("remark", "display_name", "group_nickname", "nick_name"):
                    v = str(mem.get(k) or "").strip()
                    if v:
                        found.add(v)
                break
        except Exception:
            pass
        self._group_self_names[chat_name] = (now, found)

    def _get_self_names(self, chat_name: str = "") -> list[str]:
        """汇总机器人的全部有效称呼：.env 配置名 + 微信实时昵称 + 当前群昵称。"""
        cands: list[str] = []
        if self.self_name:
            cands.append(self.self_name)
        if self._wx is not None:
            live = str(getattr(self._wx, "nickname", "") or "").strip()
            if live:
                cands.append(live)
        cands.extend(sorted(self._extra_self_names))
        if chat_name and chat_name in self._group_self_names:
            cands.extend(sorted(self._group_self_names[chat_name][1]))
        out: list[str] = []
        seen: set[str] = set()
        for raw_n in cands:
            n = (raw_n or "").strip()
            if not n or n.lower() in seen:
                continue
            seen.add(n.lower())
            out.append(n)
        out.sort(key=len, reverse=True)
        return out

    def _eval_accept(
        self,
        chat_name: str,
        sender: str,
        text: str,
        *,
        is_group_hint: bool | None = None,
        is_reply_to_self: bool = False,
        sender_id: str = "",
        quoted_text: str = "",
        now_ts: float | None = None,
    ) -> tuple[bool, str, bool, bool]:
        """判定消息是否放行；返回 (accepted, cleaned_text, is_group, allow_no_reply)。"""
        if sender in {"Self", "SYS", "Time", "Recall"}:
            return False, text, False, False
        if self.listen_chats and chat_name not in self.listen_chats:
            return False, text, False, False
        is_group = is_group_hint if is_group_hint is not None else (sender != chat_name and bool(sender))
        cleaned = _GROUP_PREFIX_RE.sub("", text or "").strip()
        self_names = self._get_self_names(chat_name)
        mention_cands = [*self_names, *_BOT_WAKE_ALIASES]
        mentioned = False
        if is_group and mention_cands:
            mentioned, cleaned = _strip_self_mentions(cleaned, mention_cands)
        if mentioned:
            cleaned = cleaned.strip() or ("（引用回复了你）" if is_reply_to_self else "（在群里@了你一下）")
        if not is_group:
            return bool(cleaned), cleaned, False, False

        cmd_head = cleaned.split(maxsplit=1)[0] if cleaned else ""
        is_hot_toggle = cmd_head in _GROUP_HOT_TOGGLE_CMDS
        if is_hot_toggle:
            admins = {u.strip().lower() for u in (self.config.admin_users or []) if u and u.strip()}
            cands = {x.strip().lower() for x in (sender, sender_id) if x and x.strip()}
            is_hot_toggle = (not admins) or bool(cands & admins)

        is_explicit_self = mentioned or is_reply_to_self or is_hot_toggle
        alias_hit = _mentions_bot_alias(cleaned, self.self_name, self_names)
        other_at = (not mentioned) and _has_other_at(cleaned)
        quoted_other = bool(quoted_text) and not is_reply_to_self
        mode = self.get_group_mode(chat_name)
        now = now_ts if now_ts is not None else time.time()

        # 硬规则 #1：明确 @ 了其他群友且没点名机器人 -> 所有模式一律静默不插嘴
        if other_at and not is_reply_to_self and not alias_hit and not is_hot_toggle:
            return False, cleaned, True, False

        if mode == "at_only":
            if self.self_name and not is_explicit_self:
                if (
                    now <= self._proactive_active_until.get(chat_name, 0.0)
                    and cleaned
                    and not other_at
                    and not quoted_other
                    and not _is_trivial_ack(cleaned)
                ):
                    return True, cleaned, True, True
                return False, cleaned, True, False
            if is_reply_to_self and not cleaned:
                cleaned = "（引用回复了你）"
            return bool(cleaned), cleaned, True, False

        if mode == "smart":
            is_slash_cmd = cleaned.startswith("/") and len(cleaned) >= 2 and not cleaned.startswith("//")
            is_quote_util = bool(quoted_text) and any(c in cleaned for c in _QUOTE_UTILITY_CUES)
            # 显式斜杠指令（如引用别人表情包发 /偷图）与引用功能口令（入典/太长不看/配字）优先放行，不被 quoted_other 误杀
            if is_explicit_self or alias_hit or is_slash_cmd or is_quote_util:
                if is_reply_to_self and not cleaned:
                    cleaned = "（引用回复了你）"
                self.mark_group_engaged(chat_name, sender, now_ts=now)
                return bool(cleaned), cleaned, True, False
            # 硬规则 #2：明确引用了别人的消息且正文没喊机器人名字 -> 静默不打断
            if quoted_other:
                return False, cleaned, True, False
            # 连续对话窗口（5 分钟免 @ 续聊；同一对话对象 2 分钟内直通必回防聊着聊着断片，其余开启 AI 读空气）
            exp_ts, last_spk = self._group_active_until.get(chat_name, (0.0, ""))
            if now <= exp_ts and cleaned:
                if _is_trivial_ack(cleaned):
                    return False, cleaned, True, False
                is_same_spk = bool(last_spk and sender and last_spk.strip().lower() == sender.strip().lower())
                engaged_at = exp_ts - _GROUP_ACTIVE_WINDOW_SEC
                if is_same_spk and (now - engaged_at) <= _GROUP_SAME_SPEAKER_LOCK_SEC:
                    self.mark_group_engaged(chat_name, sender, now_ts=now)
                    return True, cleaned, True, False
                return True, cleaned, True, True
            return False, cleaned, True, False

        # mode == "free"：高活跃自由聊，但仍自动过滤纯旁观附和短词，且非直接点名/斜杠指令时允许 AI [NO_REPLY] 读空气
        is_slash_cmd = cleaned.startswith("/") and len(cleaned) >= 2 and not cleaned.startswith("//")
        if not is_explicit_self and not alias_hit and not is_slash_cmd and _is_trivial_ack(cleaned):
            return False, cleaned, True, False
        if is_explicit_self or alias_hit or is_slash_cmd:
            self.mark_group_engaged(chat_name, sender, now_ts=now)
            return bool(cleaned), cleaned, True, False
        return bool(cleaned), cleaned, True, True

    def _should_accept(
        self,
        chat_name: str,
        sender: str,
        text: str,
        *,
        is_group_hint: bool | None = None,
        is_reply_to_self: bool = False,
        sender_id: str = "",
        quoted_text: str = "",
        now_ts: float | None = None,
    ) -> tuple[bool, str, bool]:
        ok, cleaned, is_group, _allow_nr = self._eval_accept(
            chat_name,
            sender,
            text,
            is_group_hint=is_group_hint,
            is_reply_to_self=is_reply_to_self,
            sender_id=sender_id,
            quoted_text=quoted_text,
            now_ts=now_ts,
        )
        return ok, cleaned, is_group

    @staticmethod
    def _resolve_sender_name(msg: Any, chat: Any, chat_name: str, is_group: bool) -> str:
        sender = str(getattr(msg, "sender", "") or "").strip()
        if is_group and (not sender or sender.startswith("wxid_")) and hasattr(chat, "GetGroupMembers"):
            wxid = str(getattr(msg, "sender_wxid", "") or sender).strip()
            try:
                for mem in chat.GetGroupMembers() or []:
                    if mem.get("username") == wxid:
                        disp = (mem.get("remark") or mem.get("nick_name") or "").strip()
                        if disp:
                            return disp
            except Exception:
                pass
        return sender or chat_name

    @staticmethod
    def _prune_incoming_images(img_dir: Path, max_keep: int = 40) -> None:
        try:
            files = sorted(
                (p for p in img_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[max_keep:]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

    @staticmethod
    def _normalize_media_text(mtype: str, content: str) -> str:
        raw = _GROUP_PREFIX_RE.sub("", content or "").strip()
        low = raw.lower()
        is_xml = low.startswith(("<?xml", "<msg", "<img", "<emoji", "<voicemsg", "<videomsg")) or (
            "</msg>" in low and any(t in low for t in ("<img ", "cdnthumburl=", "<emoji ", "<voicemsg", "<videomsg"))
        )
        if mtype == "image" or (is_xml and ("<img " in low or "cdnthumburl=" in low)):
            if not raw or raw == "图片" or is_xml or raw.startswith("[图片"):
                return "[发送了一张图片]"
        elif mtype == "emotion" or (is_xml and ("<emoji " in low or ("<appmsg" in low and ("<type>8</type>" in low or "<fileext>gif</fileext>" in low)))):
            if not raw or raw == "动画表情" or is_xml or raw.startswith(("[动画表情", "[表情")):
                return "[发送了一个表情包]"
        elif mtype == "voice" or (is_xml and "<voicemsg" in low):
            if not raw or raw == "语音" or is_xml or raw.startswith("[语音"):
                return "[发送了一条语音消息]"
        elif mtype == "video" or (is_xml and "<videomsg" in low):
            if not raw or raw == "视频" or is_xml or raw.startswith("[视频"):
                return "[发送了一段视频]"
        return content

    def _ensure_media_downloader(self) -> Any:
        if self._media_downloader is None:
            db = getattr(self._wx, "_db", None)
            if db is None:
                return None
            from wechatauto.media import MediaDownloader

            self._media_downloader = MediaDownloader(db, save_dir=str(self._incoming_img_dir))
        return self._media_downloader

    def _download_db_image_sync(self, wxid: str, local_id: int) -> Path | None:
        md = self._ensure_media_downloader()
        if md is None or not wxid:
            return None
        saved = md.download_image(wxid, int(local_id), save_dir=str(self._incoming_img_dir))
        return Path(saved) if (saved and Path(saved).exists()) else None

    def _download_db_image_thumb_sync(self, wxid: str, local_id: int) -> Path | None:
        """当 WXGF 原图错解成纯白透明层时，尝试拉取同消息的原生非透明层级/JFIF 缩略图 (_t.dat) 兜底。"""
        import inspect

        md = self._ensure_media_downloader()
        if md is None or not wxid:
            return None

        def _accept_or_clean(saved: Any) -> Path | None:
            if not saved:
                return None
            sp = Path(saved)
            if not sp.is_file():
                return None
            if _is_blank_wxgf_image(sp):
                sp.unlink(missing_ok=True)
                return None
            return sp

        try:
            sig = inspect.signature(md.download_image)
            if "tier" in sig.parameters:
                for tier in ("mid", "thumb"):
                    try:
                        ok = _accept_or_clean(
                            md.download_image(wxid, int(local_id), save_dir=str(self._incoming_img_dir), tier=tier)
                        )
                        if ok is not None:
                            return ok
                    except Exception:
                        pass
            for kw in ("prefer_thumb", "thumbnail", "thumb", "only_thumb", "use_thumb"):
                if kw in sig.parameters:
                    try:
                        ok = _accept_or_clean(
                            md.download_image(
                                wxid, int(local_id), save_dir=str(self._incoming_img_dir), **{kw: True}
                            )
                        )
                        if ok is not None:
                            return ok
                    except Exception:
                        pass
        except Exception:
            pass
        for fn_name in ("download_image_thumb", "download_thumbnail", "download_thumb"):
            fn = getattr(md, fn_name, None)
            if callable(fn):
                try:
                    ok = _accept_or_clean(fn(wxid, int(local_id), save_dir=str(self._incoming_img_dir)))
                    if ok is not None:
                        return ok
                except Exception:
                    pass
        return None

    def _download_db_voice_sync(self, wxid: str, local_id: int) -> Path | None:
        md = self._ensure_media_downloader()
        if md is None or not wxid or not hasattr(md, "download_voice"):
            return None
        saved = md.download_voice(
            wxid, int(local_id), save_dir=str(self._incoming_img_dir), to_wav=True
        )
        if saved and Path(saved).exists() and Path(saved).suffix.lower() in {".wav", ".mp3", ".ogg", ".m4a"}:
            return Path(saved)
        return None

    def _download_db_video_sync(self, wxid: str, local_id: int, msg: Any) -> Path | None:
        md = self._ensure_media_downloader()
        if md is not None and wxid:
            for fn_name in ("download_video", "download_media"):
                fn = getattr(md, fn_name, None)
                if callable(fn):
                    try:
                        saved = fn(wxid, int(local_id), save_dir=str(self._incoming_img_dir))
                        if saved and Path(saved).is_file():
                            return Path(saved)
                    except Exception:
                        pass
        for fn_name in ("download", "save_video"):
            fn = getattr(msg, fn_name, None)
            if callable(fn):
                try:
                    saved = fn(str(self._incoming_img_dir))
                    if saved and Path(saved).is_file():
                        return Path(saved)
                except Exception:
                    pass
        return None

    def _download_db_file_sync(self, wxid: str, local_id: int, msg: Any) -> Path | None:
        md = self._ensure_media_downloader()
        if md is not None and wxid:
            for fn_name in ("download_file", "download_attach"):
                fn = getattr(md, fn_name, None)
                if callable(fn):
                    try:
                        saved = fn(wxid, int(local_id), save_dir=str(self._incoming_img_dir))
                        if saved and Path(saved).is_file():
                            return Path(saved)
                    except Exception:
                        pass
        for fn_name in ("download", "save_file"):
            fn = getattr(msg, fn_name, None)
            if callable(fn):
                try:
                    saved = fn(str(self._incoming_img_dir))
                    if saved and Path(saved).is_file():
                        return Path(saved)
                except Exception:
                    pass
        return None

    def _video_to_storyboard_sync(self, video_path: Path) -> Path | None:
        from ..media_tools import make_video_storyboard
        from ..sync_client import derive_gateway_origin

        local_sb = make_video_storyboard(video_path, self._incoming_img_dir)
        if local_sb is not None and local_sb.is_file():
            return local_sb
        origin = derive_gateway_origin(self.config.openai_api_base)
        if not origin or video_path.stat().st_size > 24 * 1024 * 1024:
            return None
        import urllib.request

        req = urllib.request.Request(
            f"{origin}/media/video_storyboard",
            data=video_path.read_bytes(),
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=35) as resp:
                jpg = resp.read()
            if jpg[:3] == b"\xff\xd8\xff":
                out = self._incoming_img_dir / f"vid_{video_path.stem}_{uuid.uuid4().hex[:6]}.jpg"
                out.write_bytes(jpg)
                return out
        except Exception as exc:
            logger.debug("[wx4] 宿主机短视频抽帧失败: %s", exc)
        return None

    def _prepare_visual_image(self, raw_path: Path, chat_key: str = "") -> Path:
        """记住原图（供 /偷图 保留原始 GIF/高清图），若为动图则生成 2x2 关键帧连环画供视觉模型理解。"""
        if chat_key:
            self._last_raw_media[chat_key] = raw_path
        if raw_path.suffix.lower() in {".gif", ".webp"}:
            from ..media_tools import make_animated_storyboard

            sb = make_animated_storyboard(raw_path, self._incoming_img_dir)
            if sb is not None and sb.is_file():
                logger.info("[wx4] 已将动图 %s 抽帧拼为 2x2 连环画: %s", raw_path.name, sb.name)
                return sb
        return raw_path

    async def _extract_incoming_file_text(self, msg: Any, chat: Any, mtype: str) -> str:
        if mtype != "file":
            return ""
        from ..media_tools import extract_file_text

        loop = asyncio.get_running_loop()
        wxid = str(getattr(chat, "_wxid", "") or "")
        local_id = getattr(msg, "local_id", None)
        for attempt in range(3):
            p = await loop.run_in_executor(
                None, lambda: self._download_db_file_sync(wxid, int(local_id or 0), msg)
            )
            if p is not None:
                self._prune_incoming_images(self._incoming_img_dir)
                txt = await loop.run_in_executor(None, lambda: extract_file_text(p))
                if txt:
                    logger.info("[wx4] 已解析接收文件正文: %s (%d 字)", p.name, len(txt))
                    return txt
                return ""
            if attempt < 2:
                await asyncio.sleep(0.4)
        return ""

    async def _extract_incoming_media(
        self, msg: Any, chat: Any, mtype: str, chat_key: str = ""
    ) -> tuple[list[Path], list[Path]]:
        if mtype not in {"image", "emotion", "voice", "video"}:
            return [], []
        loop = asyncio.get_running_loop()
        wxid = str(getattr(chat, "_wxid", "") or "")
        local_id = getattr(msg, "local_id", None)

        if mtype == "image" and wxid and local_id is not None:
            img_waits = (0.25, 0.35, 0.5)
            blank_hit = False
            for attempt in range(len(img_waits) + 1):
                try:
                    p = await loop.run_in_executor(
                        None, lambda: self._download_db_image_sync(wxid, int(local_id))
                    )
                    if p is not None:
                        if _is_blank_wxgf_image(p):
                            logger.warning(
                                "[wx4] 检测到 DB 解密图片为纯白异常帧 (WXGF 透明层错解): %s，自动切换高清补救...",
                                p.name,
                            )
                            p.unlink(missing_ok=True)
                            blank_hit = True
                            break
                        vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(p, chat_key))
                        self._prune_incoming_images(self._incoming_img_dir)
                        logger.info("[wx4] 已解密接收图片: %s", p.name)
                        return [vis], []
                except Exception as exc:
                    logger.debug("[wx4] 图片解密尝试 %d 失败: %s", attempt + 1, exc)
                if attempt < len(img_waits):
                    await asyncio.sleep(img_waits[attempt])
            if blank_hit:
                # 补救 1：直接截取 PC 微信已原生渲染出的聊天图片（高清全彩，彻底绕过 WXGF 双层错解）
                if hasattr(msg, "capture"):
                    try:
                        async with self._ui_lock:
                            def _cap_img() -> str | None:
                                if chat_key:
                                    self._ensure_target_chat_sync(chat_key)
                                return msg.capture(save_dir=str(self._incoming_img_dir))

                            saved = await self._run_ui(_cap_img, timeout=14.0, label="capture_image_fallback")
                        if saved and Path(saved).is_file():
                            cp = Path(saved)
                            if _is_blank_wxgf_image(cp):
                                cp.unlink(missing_ok=True)
                            else:
                                vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(cp, chat_key))
                                self._prune_incoming_images(self._incoming_img_dir)
                                logger.info("[wx4] 已通过微信窗口原生截图补救纯白 WXGF 图片: %s", cp.name)
                                return [vis], []
                    except Exception as exc:
                        logger.debug("[wx4] WXGF 截图补救失败: %s", exc)
                # 补救 2：回退同消息原生 JFIF 缩略图 (_t.dat)
                th = await loop.run_in_executor(
                    None, lambda: self._download_db_image_thumb_sync(wxid, int(local_id))
                )
                if th is not None:
                    vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(th, chat_key))
                    self._prune_incoming_images(self._incoming_img_dir)
                    logger.info("[wx4] 已通过原生缩略图补救纯白 WXGF 图片: %s", th.name)
                    return [vis], []
            return [], []

        if mtype == "video" and local_id is not None:
            for attempt in range(3):
                try:
                    vp = await loop.run_in_executor(
                        None, lambda: self._download_db_video_sync(wxid, int(local_id), msg)
                    )
                    if vp is not None:
                        sb = await loop.run_in_executor(None, lambda: self._video_to_storyboard_sync(vp))
                        self._prune_incoming_images(self._incoming_img_dir)
                        if sb is not None:
                            logger.info("[wx4] 已将短视频 %s 抽帧拼为 3x2 故事板: %s", vp.name, sb.name)
                            return [sb], []
                        return [], []
                except Exception as exc:
                    logger.debug("[wx4] 短视频解析尝试 %d 失败: %s", attempt + 1, exc)
                if attempt < 2:
                    await asyncio.sleep(0.5)
            return [], []

        if mtype == "voice" and wxid and local_id is not None:
            aud_waits = (0.3, 0.5, 0.7)
            for attempt in range(len(aud_waits) + 1):
                try:
                    p = await loop.run_in_executor(
                        None, lambda: self._download_db_voice_sync(wxid, int(local_id))
                    )
                    if p is not None:
                        self._prune_incoming_images(self._incoming_img_dir)
                        logger.info("[wx4] 已解码接收语音 WAV: %s", p.name)
                        return [], [p]
                except Exception as exc:
                    logger.debug("[wx4] 语音解码尝试 %d 失败: %s", attempt + 1, exc)
                if attempt < len(aud_waits):
                    await asyncio.sleep(aud_waits[attempt])
            logger.info("[wx4] 语音消息暂未落盘到本地 VoiceInfo（需微信窗口已接收/播放该语音）")
            return [], []

        if mtype == "emotion":
            from ..media_tools import download_emoji_sync, extract_emoji_cdn_url

            raw_emo = str(getattr(msg, "content", "") or "")
            cdn_url = extract_emoji_cdn_url(raw_emo) or _xml_tag(raw_emo, "thumburl") or _xml_tag(raw_emo, "cdnthumburl")
            if cdn_url and cdn_url.startswith(("http://", "https://")):
                p = await loop.run_in_executor(
                    None, lambda: download_emoji_sync(cdn_url, self._incoming_img_dir)
                )
                if p is not None:
                    vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(p, chat_key))
                    self._prune_incoming_images(self._incoming_img_dir)
                    logger.info("[wx4] 已直下高清表情/GIF原图: %s", p.name)
                    return [vis], []
            if local_id is not None and wxid:
                md = self._ensure_media_downloader()
                for fn_name in ("download_image", "download_file", "download_attach", "download_emoji"):
                    fn = getattr(md, fn_name, None) if md is not None else None
                    if not callable(fn):
                        continue
                    try:
                        saved = await loop.run_in_executor(
                            None, lambda _f=fn: _f(wxid, int(local_id), save_dir=str(self._incoming_img_dir))
                        )
                        p = Path(saved) if (saved and Path(saved).exists()) else None
                        if p is not None and p.suffix.lower() in {".gif", ".webp", ".png", ".jpg", ".jpeg", ".bmp"} and not _is_blank_wxgf_image(p):
                            vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(p, chat_key))
                            self._prune_incoming_images(self._incoming_img_dir)
                            logger.info("[wx4] 已从微信库(%s)提取 GIF/动图: %s", fn_name, p.name)
                            return [vis], []
                    except Exception:
                        continue
            if hasattr(msg, "download"):
                try:
                    saved = await loop.run_in_executor(
                        None, lambda: msg.download(save_dir=str(self._incoming_img_dir))
                    )
                    p = Path(saved) if (saved and Path(saved).exists()) else None
                    if p is not None and p.suffix.lower() in {".gif", ".webp", ".png", ".jpg", ".jpeg", ".bmp"}:
                        vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(p, chat_key))
                        self._prune_incoming_images(self._incoming_img_dir)
                        logger.info("[wx4] 已通过 msg.download 提取 GIF/动图: %s", p.name)
                        return [vis], []
                except Exception:
                    pass
            if hasattr(msg, "capture"):
                try:
                    async with self._ui_lock:
                        if chat_key:
                            await self._run_ui(lambda: self._ensure_target_chat_sync(chat_key), timeout=10.0, label="focus_emotion")
                        saved = await self._run_ui(
                            lambda: msg.capture(save_dir=str(self._incoming_img_dir)),
                            timeout=12.0,
                            label="capture_emotion",
                        )
                    if saved and Path(saved).exists():
                        p = Path(saved)
                        if chat_key:
                            self._last_raw_media[chat_key] = p
                        self._prune_incoming_images(self._incoming_img_dir)
                        logger.info("[wx4] 已截取接收表情包: %s", p.name)
                        return [p], []
                except Exception as exc:
                    logger.debug("[wx4] 表情包截图失败: %s", exc)
            logger.info(
                "[wx4] 动图/表情包未提取到原图 (cls=%s, has_cap=%s, lid=%s, xml_head=%r)",
                type(msg).__name__, hasattr(msg, "capture"), local_id, raw_emo[:160],
            )
        return [], []

    def _record_group_ambient(
        self, chat_name: str, sender: str, text: str, quoted: str, mtype: str, msg: Any, chat: Any
    ) -> None:
        now = time.time()
        buf = self._group_ambient.setdefault(chat_name, deque(maxlen=14))
        summary = f"[引用:{quoted}] {text}" if quoted else text
        if summary.strip():
            buf.append((now, sender, summary[:120]))
        if mtype in {"image", "voice", "emotion", "video"}:
            mbuf = self._group_recent_media.setdefault(chat_name, deque(maxlen=6))
            mbuf.append((now, sender, mtype, msg, chat))

    def _pop_group_ambient(self, chat_name: str, max_age_sec: float = 600.0) -> list[str]:
        """读取近期群聊旁听上下文，并保留近 4 分钟的滑动窗口（最多 6 条），避免回复一次就瞬间忘前情。"""
        buf = self._group_ambient.get(chat_name)
        if not buf:
            return []
        now = time.time()
        cutoff = now - max_age_sec
        fresh = [(ts, s, t) for ts, s, t in buf if ts >= cutoff]
        lines = [f"[群友 {s}]: {t}" for _ts, s, t in fresh][-10:]
        keep_cutoff = now - 240.0
        kept = [(ts, s, t) for ts, s, t in fresh if ts >= keep_cutoff][-6:]
        buf.clear()
        buf.extend(kept)
        return lines

    def _pick_recent_group_media(
        self, chat_name: str, sender: str, text: str, max_age_sec: float = 45.0
    ) -> tuple[str, Any, Any] | None:
        mbuf = self._group_recent_media.get(chat_name)
        if not mbuf:
            return None
        cutoff = time.time() - max_age_sec
        fresh = [item for item in mbuf if item[0] >= cutoff]
        if not fresh:
            return None
        wants_media = (
            text in {"（在群里@了你一下）", "（引用回复了你）"}
            or any(h in text for h in _MEDIA_REF_HINTS)
        )
        if not wants_media:
            return None
        for ts, s, mt, m, c in reversed(fresh):
            if s == sender:
                mbuf.clear()
                return mt, m, c
        _, _, mt, m, c = fresh[-1]
        mbuf.clear()
        return mt, m, c

    def _record_active_speaker(
        self, chat_name: str, sender: str, text: str, *, now_ts: float | None = None
    ) -> None:
        """记录群里刚刚主动 @/引用 机器人的发言者，20s 内补发图片/语音/卡片可免 @ 自动放行。"""
        if not chat_name or not sender:
            return
        txt = (text or "").strip()
        if txt.startswith("/"):
            return
        now = now_ts if now_ts is not None else time.time()
        key = (chat_name, sender)
        if txt in _FOLLOWUP_PLACEHOLDERS:
            prev = self._recent_at_speakers.get(key)
            prev_txt = prev[1] if (prev and now - prev[0] <= _FOLLOWUP_MEDIA_WINDOW_SEC) else ""
            self._recent_at_speakers[key] = (now, prev_txt)
        else:
            self._recent_at_speakers[key] = (now, txt[:120])
        if len(self._recent_at_speakers) > 64:
            cutoff = now - max(60.0, _FOLLOWUP_MEDIA_WINDOW_SEC * 3)
            self._recent_at_speakers = {
                k: v for k, v in self._recent_at_speakers.items() if v[0] >= cutoff
            }

    def _match_followup_media(
        self,
        chat_name: str,
        sender: str,
        mtype: str,
        content: str,
        *,
        now_ts: float | None = None,
    ) -> tuple[bool, str, float]:
        """检查群友是否在刚 @ 机器人后的 20s 内补发了图片/表情/语音/分享卡片。"""
        if not chat_name or not sender:
            return False, "", 0.0
        body = (content or "").strip()
        is_media = (
            mtype in _FOLLOWUP_MEDIA_TYPES
            or body.startswith(("[分享卡片:", "[微信视频号", "[合并转发聊天记录:"))
        )
        if not is_media:
            return False, "", 0.0
        rec = self._recent_at_speakers.get((chat_name, sender))
        if rec is None:
            return False, "", 0.0
        now = now_ts if now_ts is not None else time.time()
        prev_ts, prev_text = rec
        age = now - prev_ts
        if 0.0 <= age <= _FOLLOWUP_MEDIA_WINDOW_SEC:
            return True, prev_text, age
        return False, "", age

    def _record_chat_media(
        self, chat_name: str, sender: str, mtype: str, msg: Any, chat: Any
    ) -> None:
        """全量索引近 30 分钟内每个会话的图片/语音/表情包，供后续引用消息精准回查原图。"""
        if mtype not in {"image", "voice", "emotion", "video"}:
            return
        svrid = str(
            getattr(msg, "server_id", "")
            or getattr(msg, "svr_id", "")
            or getattr(msg, "msg_svr_id", "")
            or ""
        ).strip()
        idx = self._chat_media_index.setdefault(chat_name, deque(maxlen=30))
        idx.append((time.time(), svrid, sender, mtype, msg, chat))

    def _find_local_id_by_svrid_sync(self, wxid: str, svrid: str) -> int | None:
        """按引用 XML 中的 <svrid> 反查微信本地数据库消息，获取原图的 local_id。"""
        db = getattr(self._wx, "_db", None)
        if db is None or not wxid or not svrid:
            return None
        target = str(svrid).strip()
        for fn_name in ("get_message_by_server_id", "get_msg_by_svrid"):
            fn = getattr(db, fn_name, None)
            if callable(fn):
                try:
                    row = fn(wxid, int(target)) if target.isdigit() else fn(wxid, target)
                    lid = row.get("local_id") if isinstance(row, dict) else getattr(row, "local_id", None)
                    if lid is not None:
                        return int(lid)
                except Exception:
                    pass
        if hasattr(db, "get_messages"):
            try:
                rows = db.get_messages(wxid, limit=120) or []
                for row in reversed(rows):
                    if isinstance(row, dict):
                        sid = str(row.get("server_id") or row.get("svr_id") or row.get("msg_svr_id") or "")
                        lid = row.get("local_id") or row.get("id")
                    else:
                        sid = str(getattr(row, "server_id", "") or getattr(row, "svr_id", "") or "")
                        lid = getattr(row, "local_id", None)
                    if sid == target and lid is not None:
                        return int(lid)
            except Exception as exc:
                logger.debug("[wx4] 按 svrid 反查原消息失败: %s", exc)
        return None

    async def _resolve_quoted_media(
        self, chat_name: str, chat: Any, ref_info: dict[str, str], quoted_text: str
    ) -> tuple[list[Path], list[Path]]:
        """当用户引用图片/语音/表情包时，按 svrid 缓存 -> 本地微信库 -> 作者近期缓存三层回查解密。"""
        ref_type = ref_info.get("ref_type", "")
        svrid = ref_info.get("svrid", "")
        author = ref_info.get("author", "")
        looks_img = ref_type == "3" or "[图片" in quoted_text
        looks_aud = ref_type == "34" or "[语音" in quoted_text
        looks_emo = ref_type == "47" or "[表情" in quoted_text
        looks_vid = ref_type == "43" or "[视频" in quoted_text
        if not (looks_img or looks_aud or looks_emo or looks_vid):
            return [], []

        cutoff = time.time() - 1800.0
        idx = list(self._chat_media_index.get(chat_name) or ())
        # 1. 优先精确匹配 svrid
        if svrid:
            for ts, sid, _s, mt, m, c in reversed(idx):
                if ts >= cutoff and sid and sid == svrid:
                    imgs, auds = await self._extract_incoming_media(m, c, mt, chat_key=chat_name)
                    if imgs or auds:
                        logger.info("[wx4] 已通过缓存 svrid=%s 找回被引用原媒体 (%s)", svrid, mt)
                        return imgs, auds

        # 2. 按 svrid 反查微信本地 SQLite 数据库并解密（支持更早的历史图片/语音）
        wxid = str(getattr(chat, "_wxid", "") or "")
        if svrid and wxid and (looks_img or looks_aud):
            loop = asyncio.get_running_loop()
            try:
                lid = await loop.run_in_executor(None, lambda: self._find_local_id_by_svrid_sync(wxid, svrid))
                if lid is not None:
                    if looks_img:
                        p = await loop.run_in_executor(None, lambda: self._download_db_image_sync(wxid, lid))
                        if p is not None and _is_blank_wxgf_image(p):
                            p.unlink(missing_ok=True)
                            p = await loop.run_in_executor(None, lambda: self._download_db_image_thumb_sync(wxid, lid))
                        if p is not None:
                            vis = await loop.run_in_executor(None, lambda: self._prepare_visual_image(p, chat_name))
                            self._prune_incoming_images(self._incoming_img_dir)
                            logger.info("[wx4] 已通过微信库 svrid=%s 解密被引用原图: %s", svrid, p.name)
                            return [vis], []
                    elif looks_aud:
                        p = await loop.run_in_executor(None, lambda: self._download_db_voice_sync(wxid, lid))
                        if p is not None:
                            self._prune_incoming_images(self._incoming_img_dir)
                            logger.info("[wx4] 已通过微信库 svrid=%s 解码被引用语音: %s", svrid, p.name)
                            return [], [p]
            except Exception as exc:
                logger.debug("[wx4] 按 svrid=%s 解密被引用媒体失败（不影响正文回复）: %s", svrid, exc)

        # 3. 回退：按被引用作者 + 媒体类型在近 30 分钟缓存里捞取（已知作者时严禁错捞别人的图）
        want_types = (
            {"image"} if looks_img else ({"voice"} if looks_aud else ({"video"} if looks_vid else {"emotion"}))
        )
        for ts, _sid, s, mt, m, c in reversed(idx):
            if ts < cutoff or mt not in want_types:
                continue
            if author and author not in s and s not in author:
                continue
            imgs, auds = await self._extract_incoming_media(m, c, mt, chat_key=chat_name)
            if imgs or auds:
                logger.info("[wx4] 已通过近期媒体索引找回 %s 被引用的 %s", author or s, mt)
                return imgs, auds
        return [], []

    def _make_wechatauto_cb(
        self,
        loop: asyncio.AbstractEventLoop,
        on_message: MessageHandler,
        chat_label: str | None = None,
    ):
        def _cb(msg: Any, chat: Any) -> None:
            try:
                self._handle_wechatauto_event(msg, chat, loop, on_message, chat_label)
            except Exception:
                logger.exception("[wx4] 消息回调异常（已拦截以保护后台监听线程不崩溃）")

        return _cb

    def _handle_wechatauto_event(
        self,
        msg: Any,
        chat: Any,
        loop: asyncio.AbstractEventLoop,
        on_message: MessageHandler,
        chat_label: str | None = None,
    ) -> None:
        attr = str(getattr(msg, "attr", "") or "").lower()
        mtype = str(getattr(msg, "type", "") or "").lower()
        if attr == "self" or mtype in {"self", "time"}:
            return
        chat_name = chat_label or str(getattr(chat, "nickname", None) or getattr(chat, "who", "") or "")
        wxid = str(getattr(chat, "_wxid", "") or "")
        if chat_name and wxid:
            self._session_wxids[chat_name] = wxid
        is_group = wxid.endswith("@chatroom")
        if not is_group and hasattr(chat, "ChatInfo"):
            try:
                is_group = chat.ChatInfo().get("chat_type") == "group"
            except Exception:
                pass
        raw_content = str(getattr(msg, "content", "") or "")
        raw_low = raw_content.lower()
        if mtype not in {"image", "emotion", "voice", "video"} and "<appmsg" in raw_low and (
            "<type>8</type>" in raw_low or "<fileext>gif</fileext>" in raw_low
        ):
            mtype = "emotion"
        if mtype in {"sys", "system", "recall"}:
            if not self.listen_chats or chat_name in self.listen_chats:
                ev = self.parse_sys_event(chat_name, mtype, raw_content)
                if ev is not None:
                    kind, actor, syn_prompt = ev
                    logger.info("[wx4] 捕获系统互动事件 (%s) chat=%s actor=%s", kind, chat_name, actor)
                    inc = IncomingMessage(
                        channel=self.channel_name,
                        session_id=chat_name,
                        sender_id=actor,
                        sender_name=actor,
                        text=syn_prompt,
                        is_group=is_group,
                        message_id=str(getattr(msg, "local_id", "") or uuid.uuid4().hex),
                        raw={"sys_event": kind},
                    )

                    async def _dispatch_sys(item: IncomingMessage = inc, k: str = kind) -> None:
                        try:
                            await on_message(item)
                        except Exception:
                            logger.exception("[wx4] 系统事件分发异常 (%s, session=%s)", k, chat_name)

                    if not loop.is_closed():
                        loop.call_soon_threadsafe(lambda: asyncio.create_task(_dispatch_sys()))
            return
        sender = self._resolve_sender_name(msg, chat, chat_name, is_group)
        if is_group and (not self.listen_chats or chat_name in self.listen_chats):
            self._refresh_group_self_names(chat_name, chat)
        if not self.listen_chats or chat_name in self.listen_chats:
            self._record_chat_media(chat_name, sender, mtype, msg, chat)
        parsed_text, quoted_text, is_reply_to_self = parse_quote_and_card(
            msg,
            raw_content,
            self_name=self.self_name,
            self_wxid=self._self_wxid,
            extra_self_names=self._get_self_names(chat_name),
        )
        quote_media_ref = extract_quote_media_ref(raw_content)
        content = self._normalize_media_text(mtype, parsed_text)
        if content and (not self.listen_chats or chat_name in self.listen_chats):
            svrid = str(
                getattr(msg, "server_id", "")
                or getattr(msg, "svr_id", "")
                or getattr(msg, "msg_svr_id", "")
                or ""
            ).strip()
            rc_txt = _GROUP_PREFIX_RE.sub("", content).strip()
            if rc_txt:
                self._chat_recent_msgs.setdefault(chat_name, deque(maxlen=40)).append(
                    (time.time(), svrid, sender, rc_txt[:140])
                )
        ok, cleaned, final_group, allow_no_reply = self._eval_accept(
            chat_name,
            sender,
            content,
            is_group_hint=is_group,
            is_reply_to_self=is_reply_to_self,
            sender_id=str(getattr(msg, "sender_wxid", "") or ""),
            quoted_text=quoted_text,
        )
        if final_group:
            self._group_msg_seq[chat_name] = self._group_msg_seq.get(chat_name, 0) + 1
            if self._group_logger is not None and (not self.listen_chats or chat_name in self.listen_chats):
                try:
                    log_txt = f"[引用:{quoted_text}] {cleaned}" if quoted_text else cleaned
                    self._group_logger(chat_name, sender, log_txt)
                except Exception:
                    pass
        chime_triggered = False
        echo_text = ""
        if ok and final_group and not allow_no_reply:
            self._record_active_speaker(chat_name, sender, cleaned)
        elif ok and final_group and allow_no_reply:
            # 活跃窗口内同一人 20s 内补发图/语音/卡片：补回「接刚才说的...」语境并取消静默风险
            matched_fu, prev_text, fu_age = self._match_followup_media(chat_name, sender, mtype, cleaned)
            if matched_fu:
                allow_no_reply = False
                if prev_text and fu_age >= _FOLLOWUP_DEBOUNCE_GRACE_SEC:
                    cleaned = f"（接刚才说的「{prev_text[:60]}」，补发了）{cleaned}"
                logger.info("[wx4] 活跃窗口内命中 %s 的 %.1fs 补发媒体，已绑定上文并取消静默 (%s)", sender, fu_age, chat_name)
        if not ok:
            if final_group and (not self.listen_chats or chat_name in self.listen_chats):
                matched_fu, prev_text, fu_age = self._match_followup_media(
                    chat_name, sender, mtype, cleaned
                )
                if matched_fu:
                    ok = True
                    allow_no_reply = False
                    if prev_text and fu_age >= _FOLLOWUP_DEBOUNCE_GRACE_SEC:
                        cleaned = f"（接刚才说的「{prev_text[:60]}」，补发了）{cleaned}"
                    logger.info(
                        "[wx4] 检测到 %s 在 %.1fs 内补发 %s，自动免@放行 (%s)",
                        sender,
                        fu_age,
                        mtype,
                        chat_name,
                    )
                elif (
                    mtype == "text"
                    and not _has_other_at(cleaned)
                    and not (bool(quoted_text) and not is_reply_to_self)
                    and self._should_group_chime_in(chat_name, cleaned)
                ):
                    ok = True
                    chime_triggered = True
                    chime_kind = self._last_chime_kind.get(chat_name, "topic")
                    if chime_kind == "lively":
                        allow_no_reply = True
                    logger.info(
                        "[wx4] 群聊触发自然插嘴 (挡位=%s, 类型=%s, chat=%s): %s",
                        self.group_chime_level, chime_kind, chat_name, cleaned[:40],
                    )
                else:
                    if (
                        mtype == "text"
                        and not _has_other_at(cleaned)
                        and not (bool(quoted_text) and not is_reply_to_self)
                    ):
                        echo_text = self._maybe_group_echo(chat_name, sender, cleaned)
                    if echo_text:
                        ok = True
                        allow_no_reply = False
                        logger.info("[wx4] 群聊触发跟风复读 (chat=%s): %s", chat_name, echo_text)
                    else:
                        if "@" in cleaned:
                            logger.info(
                                "[wx4] 群聊含@消息未触发回复 (chat=%s, mode=%s, self_names=%s): %s",
                                chat_name,
                                self.get_group_mode(chat_name),
                                self._get_self_names(chat_name),
                                cleaned[:60],
                            )
                        self._record_group_ambient(chat_name, sender, cleaned, quoted_text, mtype, msg, chat)
                        return
            else:
                return

        ambient_lines = self._pop_group_ambient(chat_name) if final_group else []
        if chime_triggered:
            if self._last_chime_kind.get(chat_name) == "lively":
                ambient_lines.append("（系统提示：群里聊得挺热闹，你潜水看到觉得能自然接一句就简短吐槽/搭话；若觉得插不上嘴或和自己无关，只回复 [NO_REPLY] 安静吃瓜）")
            else:
                ambient_lines.append("（系统提示：群里没人@你，但你潜水看到感兴趣的话题，简短顺嘴插一句吐槽即可）")
        recent_media = (
            self._pick_recent_group_media(chat_name, sender, cleaned)
            if (final_group and mtype not in {"image", "emotion", "voice", "video", "file"})
            else None
        )

        async def _dispatch() -> None:
            try:
                images, audios = await self._extract_incoming_media(msg, chat, mtype, chat_key=chat_name)
                file_excerpt = await self._extract_incoming_file_text(msg, chat, mtype)
                if not images and not audios and (quote_media_ref or quoted_text):
                    images, audios = await self._resolve_quoted_media(
                        chat_name, chat, quote_media_ref, quoted_text
                    )
                if not images and not audios and recent_media is not None:
                    rm_type, rm_msg, rm_chat = recent_media
                    images, audios = await self._extract_incoming_media(rm_msg, rm_chat, rm_type, chat_key=chat_name)
                    if images or audios:
                        logger.info("[wx4] 已自动关联群里 45 秒内刚发的媒体 (%s)", rm_type)
                final_text = f"{cleaned}\n{file_excerpt}".strip() if file_excerpt else cleaned
                raw_meta: dict[str, Any] = {}
                if allow_no_reply:
                    raw_meta["allow_no_reply"] = True
                if chime_triggered:
                    raw_meta["chime_in"] = True
                if echo_text:
                    raw_meta["group_echo"] = echo_text
                raw_p = self._last_raw_media.get(chat_name)
                if raw_p is not None and raw_p.is_file():
                    raw_meta["raw_media_path"] = str(raw_p)
                incoming = IncomingMessage(
                    channel=self.channel_name,
                    session_id=chat_name,
                    sender_id=str(getattr(msg, "sender_wxid", "") or sender),
                    sender_name=sender,
                    text=final_text,
                    is_group=final_group,
                    message_id=str(getattr(msg, "local_id", "") or uuid.uuid4().hex),
                    image_paths=images,
                    audio_paths=audios,
                    quoted_text=quoted_text,
                    ambient_context=ambient_lines,
                    raw=raw_meta,
                )
                await on_message(incoming)
            except Exception:
                logger.exception("[wx4] 消息异步分发异常 (session=%s)", chat_name)

        if not loop.is_closed():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(_dispatch()))

    def _log_recent_sessions_hint(self) -> None:
        db = getattr(self._wx, "_db", None)
        if db is None or not hasattr(db, "get_sessions"):
            return
        try:
            names: list[str] = []
            for s in db.get_sessions(limit=15) or []:
                u = s.get("username", "")
                n = db.get_nickname(u) if hasattr(db, "get_nickname") else u
                names.append(n or u)
            if names:
                logger.warning("[wx4] 当前微信最近会话名参考：%s", "、".join(names))
        except Exception:
            pass

    async def start(self, on_message: MessageHandler) -> None:
        self._connect_backend()
        loop = asyncio.get_running_loop()
        if self._backend_name == "wechatauto":
            try:
                from wechatauto.param import WxParam

                WxParam.LISTEN_INTERVAL = self.poll_interval
            except Exception:
                pass
            if self.listen_chats:
                registered: list[str] = []
                for name in self.listen_chats:
                    res = self._wx.AddListenChat(name, self._make_wechatauto_cb(loop, on_message, chat_label=name))
                    if hasattr(res, "is_success") and not res.is_success:
                        logger.warning("[wx4] 注册监听失败「%s」: %s", name, getattr(res, "message", res))
                    else:
                        registered.append(name)
                if not registered:
                    self._log_recent_sessions_hint()
                else:
                    logger.info("[wx4] wechatauto 实时数据库监听已启动: %s", registered)
            else:
                self._wx.AddListenAll(self._make_wechatauto_cb(loop, on_message))
                logger.info("[wx4] wechatauto 全局监听已启动（未限制白名单）")
            if hasattr(self._wx, "StartListening"):
                self._wx.StartListening()
            revive_attempts = 0
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
                    break
                except asyncio.TimeoutError:
                    alive, reason = self._check_listener_alive()
                    if alive:
                        revive_attempts = 0
                        continue
                    logger.warning("[wx4] 检测到后台监听异常: %s", reason)
                    if "进程" not in reason and revive_attempts < 2 and hasattr(self._wx, "StartListening"):
                        revive_attempts += 1
                        try:
                            self._wx.StartListening()
                            logger.info("[wx4] 已尝试重新拉起 wechatauto 监听线程（第 %d 次）", revive_attempts)
                            continue
                        except Exception as exc:
                            logger.error("[wx4] 重新拉起监听失败: %s", exc)
                    self._fatal_error = RuntimeError(f"wx4 监听异常断开 ({reason})，触发看门狗重启")
                    break
            if self._fatal_error is not None:
                raise self._fatal_error
            return

        if self._backend_name != "wx4py" and hasattr(self._wx, "AddListenChat"):
            for name in self.listen_chats:
                try:
                    self._wx.AddListenChat(who=name)
                except TypeError:
                    self._wx.AddListenChat(name)
            logger.info("[wx4] 已注册监听白名单: %s", self.listen_chats)

        while not self._stop_event.is_set():
            try:
                async with self._ui_lock:
                    items = await loop.run_in_executor(None, self._poll_once)
                for msg in items:
                    asyncio.create_task(on_message(msg))
            except Exception as exc:
                logger.warning("[wx4] 轮询消息异常: %s", exc)
            await asyncio.sleep(self.poll_interval)

    def _poll_once(self) -> list[IncomingMessage]:
        out: list[IncomingMessage] = []
        if not hasattr(self._wx, "GetListenMessage"):
            return out
        raw = self._wx.GetListenMessage() or {}
        pairs = raw.items() if isinstance(raw, dict) else [(c, getattr(c, "message", [])) for c in raw]
        for chat_obj, messages in pairs:
            chat_name = str(getattr(chat_obj, "who", None) or getattr(chat_obj, "chat", None) or chat_obj)
            for m in messages or []:
                mtype = str(getattr(m, "type", "friend")).lower()
                if mtype in {"self", "sys", "time", "recall"}:
                    continue
                sender = str(getattr(m, "sender", "") or chat_name)
                content = str(getattr(m, "content", "") or "")
                ok, cleaned, is_group = self._should_accept(chat_name, sender, content)
                if not ok:
                    continue
                out.append(
                    IncomingMessage(
                        channel=self.channel_name,
                        session_id=chat_name,
                        sender_id=sender,
                        sender_name=sender,
                        text=cleaned,
                        is_group=is_group,
                        message_id=uuid.uuid4().hex,
                    )
                )
        return out

    async def stop(self) -> None:
        self._stop_event.set()
        wx = self._wx
        if wx is not None and hasattr(wx, "StopListening"):
            # 放进 daemon 线程异步停止，避免 wechatauto.StopListening() 同步阻塞事件循环或卡死退出
            def _stop_bg() -> None:
                try:
                    wx.StopListening()
                except Exception:
                    pass

            threading.Thread(target=_stop_bg, name="wx4-stop", daemon=True).start()
        if self._ui_executor is not None:
            self._ui_executor.shutdown(wait=False, cancel_futures=True)
            self._ui_executor = None
            self._ui_com_inited = False

    def _ensure_target_chat_sync(self, session_id: str) -> bool:
        """发送前强制校验真实当前窗口：白名单拦截 + 已在目标会话跳过搜索框 + 切错坚决不误发。"""
        sid = (session_id or "").strip()
        if sid.lower() in {"local_user", "cli", "__warmup__"}:
            logger.warning("[wx4] 已拦截非微信内置会话「%s」，禁止在微信搜索框查找", sid)
            return False
        if self.listen_chats and sid and sid not in self.listen_chats:
            logger.warning("[wx4] 已拦截白名单外会话「%s」，禁止在微信搜索框查找", sid)
            return False
        gui = getattr(self._wx, "_gui", None)
        if gui is None or not sid:
            return True
        uia = gui._get_uia() if hasattr(gui, "_get_uia") else None

        def _read_cur() -> str | None:
            if uia is None:
                return None
            try:
                return uia.current_chat()
            except Exception:
                return None

        cur = _read_cur()
        if _chat_name_matches(cur, sid):
            gui._current_chat = sid
            return True

        for _ in range(2):
            if uia is not None and hasattr(uia, "open_chat"):
                uia.open_chat(sid)
            elif hasattr(gui, "open_chat"):
                gui.open_chat(sid)
            cur = _read_cur()
            if uia is None or _chat_name_matches(cur, sid):
                gui._current_chat = sid
                return True

        # 切窗失败后发一次 Esc 关闭微信搜索下拉框，防止遮挡聊天列表
        if sys.platform == "win32":
            try:
                import ctypes

                u32 = ctypes.windll.user32
                u32.keybd_event(0x1B, 0x01, 0, 0)
                u32.keybd_event(0x1B, 0x01, 2, 0)
            except Exception:
                pass
        logger.error(
            "[wx4] 安全拦截：目标会话「%s」，但当前微信停在「%s」，已拒绝发送以防回复错人！",
            sid,
            cur or "未知",
        )
        return False

    def _send_text_sync(self, session_id: str, text: str) -> Any:
        if self._backend_name == "wechatauto":
            if not self._ensure_target_chat_sync(session_id):
                return None
            gui = getattr(self._wx, "_gui", None)
            if gui is not None and hasattr(gui, "send_msg"):
                return gui.send_msg(text, who=None)
        return self._wx.SendMsg(text, who=session_id)

    async def send_text(self, session_id: str, text: str) -> None:
        async with self._ui_lock:
            if self._backend_name == "wx4py" and hasattr(self._wx, "chat_window"):
                await self._run_ui(
                    lambda: self._wx.chat_window.send_to(session_id, text),
                    timeout=20.0,
                    label="send_text",
                )
                return
            res = await self._run_ui(
                lambda: self._send_text_sync(session_id, text),
                timeout=20.0,
                label="send_text",
            )
            if res is not None and hasattr(res, "is_success") and not res.is_success:
                logger.warning("[wx4] 发送文字失败 (%s): %s", session_id, getattr(res, "message", res))

    def _send_quoted_text_sync(self, session_id: str, text: str, quote_target: str) -> bool:
        if self._backend_name != "wechatauto":
            return False
        snippet = re.sub(r"\s+", "", (quote_target or "").split("\n")[0]).strip()[:20]
        if len(snippet) < 2 or snippet.startswith("["):
            return False
        if not self._ensure_target_chat_sync(session_id):
            return False
        gui = getattr(self._wx, "_gui", None)
        if gui is None or not hasattr(gui, "quote_msg"):
            return False
        try:
            res = gui.quote_msg(text, who=None, target_text=snippet, verify=False)
            if res is not None and hasattr(res, "is_success") and res.is_success:
                logger.info("[wx4] 已使用微信引用回复群消息 (%s -> %s)", session_id, snippet[:12])
                return True
        except Exception as exc:
            logger.debug("[wx4] quote_msg 异常，回退普通发送: %s", exc)
        return False

    async def send_quoted_text(self, session_id: str, text: str, quote_target: str) -> None:
        async with self._ui_lock:
            ok = await self._run_ui(
                lambda: self._send_quoted_text_sync(session_id, text, quote_target),
                timeout=15.0,
                label="quote_msg",
            )
            if ok:
                return
            res = await self._run_ui(
                lambda: self._send_text_sync(session_id, text),
                timeout=20.0,
                label="send_text",
            )
            if res is not None and hasattr(res, "is_success") and not res.is_success:
                logger.warning("[wx4] 发送文字失败 (%s): %s", session_id, getattr(res, "message", res))

    def _send_real_at_via_uia_sync(self, gui: Any, who: str, text: str) -> bool:
        """在微信 4.x 中通过物理 Shift+2/@ + 输入昵称筛选弹层 + 回车确认 + 不清空追加粘贴，发送真正的 @提及。"""
        if not hasattr(gui, "_get_uia"):
            return False
        uia = gui._get_uia()
        if uia is None or not uia.ensure_window():
            return False
        ctrl = uia._chat_input()
        if ctrl is None:
            return False
        win = getattr(uia, "_win", None)
        main_hwnd = int(getattr(win, "NativeWindowHandle", 0) or getattr(gui, "main_hwnd", 0) or 0)
        wx_pid = _get_hwnd_pid(main_hwnd)
        before_hwnds = _list_pid_visible_hwnds(wx_pid)
        before_children = _count_win_children(win)

        if hasattr(gui, "bring_to_front"):
            try:
                gui.bring_to_front()
            except Exception:
                pass
        uia._click_ctrl(ctrl)
        time.sleep(0.12)
        ctrl.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
        time.sleep(0.08)

        _send_shift_at_key()
        time.sleep(0.32)
        val1 = uia._read_edit_value(ctrl) if hasattr(uia, "_read_edit_value") else None
        opened = bool(_list_pid_visible_hwnds(wx_pid) - before_hwnds) or (_count_win_children(win) > before_children)
        inp = getattr(gui, "_input", None)
        if (not opened) and (val1 is None or "@" not in val1):
            if inp is not None and hasattr(inp, "type_unicode"):
                ctrl.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
                time.sleep(0.06)
                inp.type_unicode("@")
                time.sleep(0.32)

        if inp is not None and hasattr(inp, "type_unicode"):
            inp.type_unicode(who)
        else:
            ctrl.SendKeys(who, waitTime=0.05)
        time.sleep(0.45)

        new_hwnds = _list_pid_visible_hwnds(wx_pid) - before_hwnds
        child_delta = _count_win_children(win) - before_children
        popup_item = None if (new_hwnds or child_delta > 0) else _find_at_popup_item(win, who)
        cur_edit = uia._read_edit_value(ctrl) if hasattr(uia, "_read_edit_value") else None
        logger.info(
            "[wx4] 真@探测 (%s): popup_hwnds=%d child_delta=%d popup_item=%s edit=%r",
            who, len(new_hwnds), child_delta, bool(popup_item), (cur_edit or "")[:30],
        )
        if popup_item is not None:
            uia._click_ctrl(popup_item)
        elif new_hwnds or child_delta > 0:
            if inp is not None and hasattr(inp, "key"):
                inp.key(0x0D)
            else:
                ctrl.SendKeys("{Enter}", waitTime=0.05)
        else:
            ctrl.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
            return False
        time.sleep(0.28)
        after_val = uia._read_edit_value(ctrl) if hasattr(uia, "_read_edit_value") else None
        if after_val == "":
            uia.send_text(text)
            return True
        if hasattr(uia, "_clip_set"):
            uia._clip_set(text)
        elif hasattr(gui, "set_clipboard"):
            gui.set_clipboard(text)
        else:
            return False
        time.sleep(0.08)
        if inp is not None and hasattr(inp, "key"):
            inp.key(0x23)
            time.sleep(0.04)
            inp.key(0x56, ctrl=True)
            time.sleep(0.25)
            inp.key(0x0D)
        else:
            ctrl.SendKeys("{End}{Ctrl}v", waitTime=0.05)
            time.sleep(0.25)
            ctrl.SendKeys("{Enter}", waitTime=0.05)
        time.sleep(0.15)
        logger.info("[wx4] 已通过 UIA 真正 @%s 发送消息 (mention=%r)", who, (after_val or "")[:24])
        return True

    def _send_text_at_sync(self, session_id: str, text: str, at_user: str) -> Any:
        who = (at_user or "").strip()
        if not who:
            return self._send_text_sync(session_id, text)
        if self._backend_name == "wechatauto":
            if not self._ensure_target_chat_sync(session_id):
                return None
            gui = getattr(self._wx, "_gui", None)
            if gui is not None:
                if hasattr(gui, "_get_uia"):
                    try:
                        if self._send_real_at_via_uia_sync(gui, who, text):
                            return True
                    except Exception as exc:
                        logger.warning("[wx4] UIA 真 @%s 异常，回退纯文本 @: %s", who, exc)
                elif hasattr(gui, "at_member"):
                    try:
                        res = gui.at_member(who, text, None)
                        if res is None or not hasattr(res, "is_success") or res.is_success:
                            logger.info("[wx4] 已在 %s 真正 @%s 发送消息", session_id, who)
                            return res
                        logger.warning("[wx4] at_member 未成功 (%s/@%s): %s，回退纯文本 @", session_id, who, getattr(res, "message", res))
                    except Exception as exc:
                        logger.warning("[wx4] at_member 异常 (%s/@%s): %s，回退纯文本 @", session_id, who, exc)
                if hasattr(gui, "send_msg"):
                    return gui.send_msg(f"@{who} {text}", who=None)
        return self._send_text_sync(session_id, f"@{who} {text}")

    async def send_text_at(self, session_id: str, text: str, at_user: str = "") -> None:
        who = (at_user or "").strip()
        if not who or self._backend_name != "wechatauto":
            await self.send_text(session_id, f"@{who} {text}" if who else text)
            return
        async with self._ui_lock:
            res = await self._run_ui(
                lambda: self._send_text_at_sync(session_id, text, who),
                timeout=25.0,
                label="send_text_at",
            )
            if res is not None and hasattr(res, "is_success") and not res.is_success:
                logger.warning("[wx4] @消息发送失败 (%s/@%s): %s", session_id, who, getattr(res, "message", res))

    async def send_image(self, session_id: str, image_path: Path) -> bool:
        abs_path = str(Path(image_path).resolve())
        gui = getattr(self._wx, "_gui", None)
        if gui is not None and hasattr(gui, "send_image"):
            try:
                async with self._ui_lock:
                    def _do_img():
                        if not self._ensure_target_chat_sync(session_id):
                            return False
                        res = gui.send_image(abs_path, who=None)
                        if hasattr(res, "is_success") and not res.is_success:
                            logger.warning("[wx4] 发送图片失败 (%s): %s", session_id, getattr(res, "message", res))
                            return False
                        return True

                    return bool(await self._run_ui(_do_img, timeout=25.0, label="send_image"))
            except Exception as exc:
                logger.warning("[wx4] 原生发送图片异常，回退文件发送: %s", exc)
        return await self.send_file(session_id, image_path)

    def _latest_chat_local_id_sync(self, session_id: str) -> int | None:
        """读取指定会话在微信本地库中的最新 local_id，用于校验绿条语音是否真正发出落库。"""
        wxid = self._session_wxids.get(session_id, "")
        db = getattr(self._wx, "_db", None)
        if not wxid or db is None or not hasattr(db, "get_messages"):
            return None
        try:
            rows = db.get_messages(wxid, limit=5) or []
            best = 0
            for r in rows:
                lid = r.get("local_id") if isinstance(r, dict) else getattr(r, "local_id", None)
                if lid is not None and int(lid) > best:
                    best = int(lid)
            return best
        except Exception:
            return None

    def _send_voice_bubble_sync(self, session_id: str, wav_path: Path, hotkey: str) -> bool:
        from ..voice.bubble import record_and_send_wav

        gui = getattr(self._wx, "_gui", None)
        if gui is None:
            return False

        def _fg_title() -> str:
            if sys.platform != "win32":
                return ""
            try:
                import ctypes

                u32 = ctypes.windll.user32
                hwnd = u32.GetForegroundWindow()
                buf = ctypes.create_unicode_buffer(128)
                u32.GetWindowTextW(hwnd, buf, 128)
                return buf.value or ""
            except Exception:
                return ""

        def _focus_input_box() -> bool:
            if not gui.ensure_visible():
                logger.warning("[wx4] 微信窗口不可见，无法录制语音条")
                return False
            if not self._ensure_target_chat_sync(session_id):
                return False
            time.sleep(0.25)
            gui.bring_to_front()
            time.sleep(0.20)
            # 优先直接物理点击实时 UIA 输入框中心激活 Qt 焦点（比旧坐标更稳），再 SetFocus 兜底
            edit = gui._uia_edit_control() if hasattr(gui, "_uia_edit_control") else None
            clicked_live = False
            if edit is not None and sys.platform == "win32":
                try:
                    rect = getattr(edit, "BoundingRectangle", None)
                    if rect is not None and (rect.right - rect.left) > 20 and (rect.bottom - rect.top) > 10:
                        import ctypes

                        cx = int((rect.left + rect.right) // 2)
                        cy = int((rect.top + rect.bottom) // 2)
                        u32 = ctypes.windll.user32
                        u32.SetCursorPos(cx, cy)
                        time.sleep(0.05)
                        u32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
                        time.sleep(0.03)
                        u32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
                        clicked_live = True
                except Exception:
                    pass
            if not clicked_live:
                box = gui.get_input_box() if hasattr(gui, "get_input_box") else None
                if box is not None and hasattr(gui, "focus_input"):
                    try:
                        gui.focus_input(box)
                    except Exception:
                        pass
            if edit is not None:
                try:
                    edit.SetFocus()
                except Exception:
                    pass
            time.sleep(0.18)
            return True

        def _wait_landed(before_lid: int | None) -> tuple[bool, int | None]:
            if before_lid is None:
                return True, None
            cur_lid: int | None = before_lid
            for _ in range(7):
                time.sleep(0.40)
                cur_lid = self._latest_chat_local_id_sync(session_id)
                if cur_lid is not None and cur_lid > before_lid:
                    return True, cur_lid
            return False, cur_lid

        before_lid = self._latest_chat_local_id_sync(session_id)
        if not _focus_input_box():
            return False
        if not record_and_send_wav(wav_path, hotkey=hotkey):
            return False
        landed, cur_lid = _wait_landed(before_lid)
        if landed:
            return True
        logger.warning(
            "[wx4] 绿条语音未检测到落库 (session=%s, fg=%r, lid=%s->%s)，重新聚焦输入框重试一次",
            session_id, _fg_title(), before_lid, cur_lid,
        )
        before_retry = self._latest_chat_local_id_sync(session_id)
        if not _focus_input_box():
            return False
        if not record_and_send_wav(wav_path, hotkey=hotkey):
            return False
        landed2, cur_lid2 = _wait_landed(before_retry)
        if landed2:
            return True
        logger.warning(
            "[wx4] 绿条语音重试后仍未落库 (session=%s, fg=%r, lid=%s->%s)，回退音频文件兜底",
            session_id, _fg_title(), before_retry, cur_lid2,
        )
        return False

    async def send_voice(self, session_id: str, audio_path: Path) -> bool:
        from ..voice.bubble import has_vb_cable_device
        from ..voice.pipeline import _find_ffmpeg

        vconf = self.config.load_voice_config()
        mode = str(vconf.get("voice_send_mode") or "auto").strip().lower()
        hotkey = (self.voice_hotkey_override or str(vconf.get("voice_hotkey") or "ralt")).strip().lower()
        ext = audio_path.suffix.lower()
        want_bubble = mode != "file" and (mode == "bubble" or has_vb_cable_device())
        temp_wav: Path | None = None
        bubble_path = audio_path
        if want_bubble and ext == ".mp3":
            ffmpeg = _find_ffmpeg()
            if ffmpeg:
                cand_wav = audio_path.with_suffix(".bubble.wav")
                try:
                    proc = await asyncio.create_subprocess_exec(
                        ffmpeg, "-y", "-i", str(audio_path), "-ar", "44100", "-ac", "1", str(cand_wav),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc.wait()
                    if proc.returncode == 0 and cand_wav.is_file():
                        temp_wav = cand_wav
                        bubble_path = cand_wav
                except Exception as exc:
                    logger.debug("[wx4] MP3 转临时 WAV 失败，回退文件发送: %s", exc)
        use_bubble = want_bubble and bubble_path.suffix.lower() == ".wav"
        try:
            if use_bubble:
                wav_sec = 0.0
                try:
                    import wave

                    with wave.open(str(bubble_path), "rb") as wf:
                        sr_w = wf.getframerate()
                        if sr_w > 0:
                            wav_sec = wf.getnframes() / float(sr_w)
                except Exception:
                    pass
                bubble_timeout = max(45.0, wav_sec + 22.0)
                try:
                    async with self._ui_lock:
                        ok = await self._run_ui(
                            lambda: self._send_voice_bubble_sync(session_id, bubble_path, hotkey),
                            timeout=bubble_timeout,
                            label="send_voice_bubble",
                        )
                    if ok:
                        logger.info("[wx4] 已通过虚拟声卡 + 按住 %s 发送绿色语音条 (%s)", hotkey, session_id)
                        return True
                except Exception as exc:
                    logger.warning("[wx4] 绿色语音条录制失败，回退音频文件发送: %s", exc)
            elif mode == "auto" and ext == ".wav":
                logger.info("[wx4] 未检测到 VB-CABLE 虚拟声卡，暂以音频文件发送（装好 VB-CABLE 后自动切绿条语音）")
        finally:
            if temp_wav is not None:
                temp_wav.unlink(missing_ok=True)
        return await self.send_file(session_id, audio_path)

    async def send_file(self, session_id: str, file_path: Path) -> bool:
        abs_path = str(Path(file_path).resolve())
        try:
            async with self._ui_lock:
                if self._backend_name == "wx4py" and hasattr(self._wx, "chat_window"):
                    res = await self._run_ui(
                        lambda: self._wx.chat_window.send_file(session_id, abs_path),
                        timeout=25.0,
                        label="send_file",
                    )
                    return res is not None
                if self._backend_name == "wechatauto":
                    gui = getattr(self._wx, "_gui", None)
                    if gui is not None and hasattr(gui, "send_file"):
                        def _do_file():
                            if not self._ensure_target_chat_sync(session_id):
                                return False
                            res = gui.send_file(abs_path, who=None)
                            if hasattr(res, "is_success") and not res.is_success:
                                logger.warning("[wx4] 发送文件失败 (%s): %s", session_id, getattr(res, "message", res))
                                return False
                            return True

                        return bool(await self._run_ui(_do_file, timeout=25.0, label="send_file"))
                if hasattr(self._wx, "SendFiles"):
                    res = await self._run_ui(
                        lambda: self._wx.SendFiles(abs_path, who=session_id),
                        timeout=25.0,
                        label="send_file",
                    )
                    if res is None:
                        return False
                    if hasattr(res, "is_success") and not res.is_success:
                        logger.warning("[wx4] 发送文件失败 (%s): %s", session_id, getattr(res, "message", res))
                        return False
                    return True
        except Exception as exc:
            logger.warning("[wx4] 发送音频/文件失败: %s", exc)
        return False
