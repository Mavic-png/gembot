"""氢基米真人级翻唱引擎：本地歌库 / B站搜歌（男声原唱优先女声翻唱）→ 找高潮 → UVR5 分离 → 完整乐句截断 → RVC 换声 → 混伴奏。"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import logging
import math
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Cookie": "buvid3=infoc",
}
_BILI_COOKIE_LOCK = threading.Lock()
_BILI_COOKIE_CACHE: dict[str, Any] = {"cookie": "", "ts": 0.0}


def _get_bili_headers(*, force_refresh: bool = False) -> dict[str, str]:
    """复用 bot.link_preview 的 B 站访客 buvid3/buvid4 缓存请求头。"""
    from ..link_preview import get_bili_headers

    return get_bili_headers(force_refresh=force_refresh)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SING_CMD_RE = re.compile(r"^/(?:sing|唱歌|点歌)(?:\s+(.*))?$", re.IGNORECASE)
_SING_PREFIX_RE = re.compile(
    r"^(?:(?:氢基米|基米|米米|氢氢)[\s，,]*){0,1}"
    r"(?:(?:你|我)?(?:想听(?:你)?|能|可以|能不能|会不会|会|帮我|给我|给大伙|给大家|麻烦|快|再|请|赶紧|顺便)){0,3}"
    r"[\s，,]*"
)
_SING_RANDOM_RE = re.compile(
    r"^(?:(?:(?:翻|清)?唱|来|点|整)(?:一?首|个|段)?(?:歌|曲子|歌听听|歌听)|(?:(?:翻|清)?唱|来|点|整)一?首|高歌一曲|开嗓唱一?首?|唱一个|唱一段|唱一下)[吧呀啊呢哦~！!？?]*$"
)
_SING_ACTION_RE = re.compile(
    r"^(?:(?:翻|清)?唱(?:一?首|个|段|一下)?|(?:来|点|整)一?首)\s*[《「“\"']?([^\n《》「」“”\"'。！？!?，,]{1,32})[》」”\"']?[吧呀啊呢哦~！!？?]*$"
)
_SING_TAIL_STRIP_RE = re.compile(r"(?:给(?:我|大家|大伙)听(?:听)?|听听|好不好|行不行|可以吗|行吗|吧|呀|啊|呢|哦|吗)+$")
_SING_PITCH_RE = re.compile(r"\s+([+-]\d{1,2})\s*$")
_SING_PAST_NEG_RE = re.compile(r"(?:唱过|唱了|唱歌真|唱歌好|去ktv|ktv|难听|跑调|不会唱|别唱|不要唱|停唱)")

_STARTER_SONGS = (
    "恋爱循环", "起风了", "晴天", "勾指起誓", "小幸运",
    "打上花火", "稻香", "泡沫", "红莲华", "夜空中最亮的星",
)


def parse_sing_request(text: str) -> dict[str, Any] | None:
    """识别点歌/唱歌请求，返回 {'query': str, 'pitch': int|None, 'random': bool}，普通闲聊返回 None。"""
    s = (text or "").strip()
    if not s or len(s) > 48:
        return None
    m_cmd = _SING_CMD_RE.match(s)
    if m_cmd:
        body = (m_cmd.group(1) or "").strip()
        pitch: int | None = None
        mp = _SING_PITCH_RE.search(body)
        if mp:
            pitch = max(-12, min(12, int(mp.group(1))))
            body = body[: mp.start()].strip()
        body = body.strip("《》「」“”\"' ")
        return {"query": body, "pitch": pitch, "random": not bool(body)}
    if _SING_PAST_NEG_RE.search(s):
        return None
    core = _SING_PREFIX_RE.sub("", s).strip()
    if not core:
        return None
    is_acappella = core.startswith("清唱")
    if _SING_RANDOM_RE.match(core):
        res: dict[str, Any] = {"query": "", "pitch": None, "random": True}
        if is_acappella:
            res["mix_mode"] = "acappella"
        return res
    m_nat = _SING_ACTION_RE.match(core)
    if not m_nat:
        return None
    raw = _SING_TAIL_STRIP_RE.sub("", (m_nat.group(1) or "").strip()).strip("《》「」“”\"' ")
    if not raw or raw in {"歌", "首歌", "一首歌", "个歌", "曲", "曲子", "啥", "什么"}:
        res_r: dict[str, Any] = {"query": "", "pitch": None, "random": True}
        if is_acappella:
            res_r["mix_mode"] = "acappella"
        return res_r
    pitch_n: int | None = None
    mp2 = _SING_PITCH_RE.search(raw)
    if mp2:
        pitch_n = max(-12, min(12, int(mp2.group(1))))
        raw = raw[: mp2.start()].strip()
    if is_acappella and "清唱" not in raw:
        raw = f"{raw} 清唱"
    res_s: dict[str, Any] = {"query": raw, "pitch": pitch_n, "random": False}
    if is_acappella:
        res_s["mix_mode"] = "acappella"
    return res_s


def read_wav_pcm(wav_bytes: bytes) -> tuple[Any, int]:
    """纯标准库 + numpy 解码 16-bit PCM WAV -> float32 (N, C) 与采样率。"""
    import numpy as np

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    if ch > 1:
        arr = arr.reshape(-1, ch)
    else:
        arr = arr.reshape(-1, 1)
    return arr, int(sr)


def write_wav_pcm(arr: Any, sr: int) -> bytes:
    """将 float32 (N,) 或 (N, C) 写为 16-bit PCM WAV 字节。"""
    import numpy as np

    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == 1:
        ch = 1
    else:
        ch = a.shape[1]
    pcm = np.clip(a, -1.0, 1.0)
    pcm16 = (pcm * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def find_ffmpeg() -> str:
    env_ff = os.environ.get("FFMPEG_PATH", "").strip()
    if env_ff and Path(env_ff).is_file():
        return env_ff
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (
        Path.home() / "ffmpeg" / "bin" / "ffmpeg.exe",
        Path(r"F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia\ffmpeg.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return "ffmpeg"


def decode_file_to_wav44k(
    src_path: Path,
    ffmpeg_bin: str = "",
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> bytes:
    """用 ffmpeg 将任意音频/m4s 解码为 44.1kHz 立体声 16-bit PCM WAV（支持局部副歌区间极速解码）。"""
    ff = ffmpeg_bin or find_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="sing_dec_") as td:
        out_wav = Path(td) / "out.wav"
        cmd = [ff, "-y"]
        if start_sec is not None and start_sec > 0:
            cmd.extend(["-ss", f"{float(start_sec):.2f}"])
        if end_sec is not None and end_sec > (start_sec or 0.0):
            cmd.extend(["-to", f"{float(end_sec):.2f}"])
        cmd.extend(["-i", str(src_path), "-vn", "-ac", "2", "-ar", "44100", "-acodec", "pcm_s16le", str(out_wav)])
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=35,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not out_wav.is_file():
            raise RuntimeError(f"ffmpeg 解码失败: {(proc.stderr or b'').decode('utf-8', errors='ignore')[-200:]}")
        return out_wav.read_bytes()


_BAD_SONG_CUES = (
    "鬼畜", "reaction", "教学", "教程", "钢琴", "纯音乐", "伴奏", "消音", "盘点", "合集",
    "解说", "吉他谱", "简谱", "ai翻唱", "ai翻", "ai演唱", "ai歌手", "ai版", "ai孙燕姿",
    "dif-svc", "sovits", "rvc", "孙笑川", "丁真", "雷军", "科比", "宅舞", "舞蹈",
    "翻跳", "编舞", "填词", "恶搞", "整活", "空耳", "dj版", "dj", "变速", "慢放",
    "3d音效", "8d音效", "环绕音效", "立体环绕", "全景声", "空间音频", "杜比", "车载", "升调", "降调",
    "升key", "降key", "音高测量", "洒水车", "修音对比", "百万调音",
    "百万豪装", "豪装录音棚", "百万录音", "百万级录音", "百万音响", "百万设备",
    "录音棚大声听", "录音棚试听", "录音棚听", "大声听", "音响试听", "音响实录",
    "影院试听", "私人影院", "混响版", "实录", "jlrs-leofm",
    "哈曼卡顿", "柏林之声", "宝华韦健", "丹拿", "音响测试", "试音",
    "爵士鼓", "架子鼓", "打鼓", "吉他指弹", "指弹", "fingerstyle", "小提琴", "大提琴",
    "二胡", "古筝", "笛子", "萨克斯", "唢呐", "口琴", "手风琴", "贝斯翻弹",
    "日语版", "日文版", "日文翻唱", "英文版", "英语版", "方言版", "粤语改编",
    "童声版", "童声", "儿歌", "奥特曼", "混剪", "口水",
)
_MEME_REMIX_CUES = (
    "remix", "mashup", "串烧", "魔改", "抽象", "二创", "改词", "说唱版", "rap版", "喊麦", "蹦迪",
)
_ABSTRACT_REQ_CUES = (
    "抽象", "鬼畜", "恶搞", "整活", "空耳", "魔改", "remix", "mashup", "二创", "串烧", "改词", "喊麦", "蹦迪",
)
_SPEED_TAG_RE = re.compile(r"(?:^|[^0-9])(?:0\.[5-9]\d*|1\.[0-9]\d*)\s*(?:x|倍速)", re.IGNORECASE)
_AI_BRACKET_RE = re.compile(
    r"[【\[（(]\s*ai[\u4e00-\u9fa5a-z0-9_\-]{1,10}\s*[】\]）)]|(?:^|[^a-z])ai(?=$|[^a-z])|ai制作|ai生成|suno|udio",
    re.IGNORECASE,
)
_BOOK_TITLE_RE = re.compile(r"[《『「]([^《》『』「」]{1,28})[》』」]")
_NOISY_LIVE_CUES = (
    "现场", "live", "演唱会", "初舞台", "舞台", "打call", "怒吼", "大合唱",
    "合唱", "音乐节", "街头", "路演", "弹唱", "吉他弹唱", "尤克里里", "ukulele",
    "宿舍", "寝室", "浴室", "厕所", "楼道", "ktv", "车内", "车里",
    "串烧", "联唱", "改编版",
)
_STUDIO_GOOD_CUES = (
    "纯享", "无损", "hi-res", "flac", "高音质", "完整版", "官方", "原唱", "原版",
    "录音室", "ncop", "nced", "mv", "4k修复", "2160p",
)
_FEMALE_COVER_CUES = ("女声", "女生", "女版", "甜系", "甜妹", "少女", "御姐", "萝莉", "治愈女声", "翻唱", "cover")
_FEMALE_VOCAL_TAGS = ("女声", "女生", "女版", "女翻")
_FEMALE_ARTIST_CUES = (
    "邓紫棋", "王菲", "张韶涵", "孙燕姿", "梁静茹", "蔡依林", "田馥甄", "花泽香菜", "买辣椒也用券",
    "陈粒", "单依纯", "张碧晨", "郁可唯", "袁娅维", "王心凌", "杨丞琳", "陈芳语", "闻人听书", "闻人听書",
    "卓依婷", "徐佳莹", "莫文蔚", "那英", "容祖儿", "梁咏琪", "范玮琪", "郭静", "金莎", "弦子",
    "张靓颖", "许靖韵", "卫兰", "泳儿", "杨千嬅", "炎明熹", "林忆莲", "陈慧娴", "谢安琪", "薛凯琪",
    "周笔畅", "谭维维", "黄霄云", "黄绮珊", "刘惜君", "李幸倪", "希林娜依高", "彭羚", "戴佩妮",
    "本兮", "房东的猫", "程响", "任然", "阿悠悠", "等什么君", "银临", "双笙", "祖娅纳惜", "三无",
    "茶理理", "hanser", "祈inory", "黄龄", "萨顶顶", "周深", "张惠妹", "刘若英", "陈绮贞", "于文文",
    "庄心妍", "叶炫清", "司南", "封茗囧菌", "aimer", "yoasobi", "yorushika", "ado",
    "lisa", "milet", "iu", "taylor", "初音", "洛天依", "星街", "七海", "乃琳", "嘉然", "向晚",
)
_MALE_ARTIST_CUES = (
    "周杰伦", "林俊杰", "陈奕迅", "薛之谦", "陶喆", "王力宏", "方大同", "毛不易", "许嵩",
    "汪苏泷", "李荣浩", "张杰", "邓典", "林宥嘉", "李健", "朴树", "五月天", "告五人",
    "米津玄师", "藤井风", "vaundy", "髭男", "男声", "男生版", "男版", "周兴哲", "胡彦斌", "张学友",
    "gai", "周延", "华晨宇", "王嘉尔", "张震岳", "热狗", "刀郎", "赵雷", "大张伟",
    "刘德华", "郭富城", "黎明", "张国荣", "黄家驹", "beyond", "谭咏麟", "任贤齐", "伍佰", "周传雄",
    "胡夏", "张敬轩", "侧田", "古巨基", "林峰", "陈小春", "郑中基", "谢霆锋", "潘玮柏", "罗志祥",
    "周柏豪", "陈柏宇", "洪卓立", "关智斌", "林家谦", "张天赋", "姜涛", "吴业坤", "许廷铿", "冯允谦",
    "苏永康", "许志安", "梁汉文", "郑伊健", "陈百强", "林子祥", "罗文", "周国贤", "麦浚龙", "蓝奕邦",
    "曹格", "光良", "品冠", "杨宗纬", "萧敬腾", "李克勤", "陈楚生", "张远", "陆虎", "孙楠",
    "张信哲", "周华健", "齐秦", "李宗盛", "罗大佑", "王杰", "汪峰", "许巍", "林志炫", "阿杜",
    "李圣杰", "韦礼安", "卢广仲", "郭顶", "萧煌奇", "王赫野", "陈势安", "动力火车", "吴青峰", "张宇",
    "庾澄庆", "苏见信", "费玉清", "刘欢", "毕书尽", "星野源", "菅田将晖", "清水翔太",
    "逃跑计划", "痛仰", "新裤子", "万能青年旅店", "二手玫瑰", "回春丹", "焦迈奇", "颜人中",
    "队长", "郑润泽", "隔壁老樊", "马思唯", "盛宇", "阿lok",
)


def _detect_orig_gender(text_low: str) -> tuple[bool, bool]:
    """区分女原唱/女翻唱与男原唱（避免“我的少女时代”等形容词误把男歌手歌判成女声）。"""
    has_fem_artist = any(w in text_low for w in _FEMALE_ARTIST_CUES)
    has_fem_vocal = any(w in text_low for w in _FEMALE_VOCAL_TAGS)
    has_male_artist = any(w in text_low for w in _MALE_ARTIST_CUES)
    is_fem = has_fem_artist or has_fem_vocal
    is_male = (not is_fem) and has_male_artist
    return is_fem, is_male


def _parse_bili_dur(dur_str: str) -> int:
    parts = [p for p in str(dur_str or "").split(":") if p.isdigit()]
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0


_MUSIC_ZONE_TYPEIDS = frozenset({"3", "28", "29", "30", "31", "59", "130", "193", "243", "244", "265", "266", "267"})


def _is_bad_song_entry(low: str, q_ctx: str = "") -> bool:
    want_abstract = bool(q_ctx) and any(w in q_ctx for w in _ABSTRACT_REQ_CUES)
    for bad in _BAD_SONG_CUES:
        if bad in low and (not q_ctx or bad not in q_ctx):
            if want_abstract and bad in _ABSTRACT_REQ_CUES:
                continue
            return True
    if _SPEED_TAG_RE.search(low) and ("x" not in q_ctx and "倍速" not in q_ctx):
        return True
    if _AI_BRACKET_RE.search(low) and ("ai" not in q_ctx):
        return True
    return False


def _bili_search_raw(
    keyword: str,
    limit: int = 8,
    *,
    min_dur: int = 16,
    tids: int = 0,
    order: str = "",
    query_ctx: str = "",
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"search_type": "video", "keyword": keyword, "page": 1, "page_size": limit}
    if tids:
        params["tids"] = int(tids)
    if order:
        params["order"] = str(order)
    from ..link_preview import get_bili_headers, get_bili_proxy, sign_bili_wbi_params

    legacy_q = urllib.parse.urlencode(params)
    legacy_url = f"https://api.bilibili.com/x/web-interface/search/type?{legacy_q}"
    eff_proxy = get_bili_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
        if eff_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    data: dict[str, Any] = {}
    for attempt in range(2):
        wbi_q = sign_bili_wbi_params(params, force_refresh=(attempt > 0))
        hdr = get_bili_headers(force_refresh=(attempt > 0), referer="https://search.bilibili.com/")
        hit = False
        for cand_url in (f"https://api.bilibili.com/x/web-interface/wbi/search/type?{wbi_q}", legacy_url):
            try:
                req = urllib.request.Request(cand_url, headers=hdr)
                with opener.open(req, timeout=8.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("code") == 0:
                    hit = True
                    break
                logger.warning("[sing] B站搜歌返回异常 code=%s (keyword=%s attempt=%d)", data.get("code") if isinstance(data, dict) else "?", keyword, attempt + 1)
            except Exception as exc:
                logger.warning("[sing] B站搜歌异常 (keyword=%s attempt=%d): %s", keyword, attempt + 1, exc)
        if hit:
            break
        if attempt == 0:
            time.sleep(0.35)
    if not (isinstance(data, dict) and data.get("code") == 0):
        return []
    q_ctx = (query_ctx or keyword or "").lower()
    out: list[dict[str, Any]] = []
    for rank_idx, it in enumerate((data.get("data") or {}).get("result") or []):
        if not isinstance(it, dict):
            continue
        bvid = str(it.get("bvid") or "").strip()
        title = html.unescape(_HTML_TAG_RE.sub("", str(it.get("title") or ""))).strip()
        author = str(it.get("author") or "").strip()
        dur = _parse_bili_dur(str(it.get("duration") or ""))
        play = int(it.get("play") or 0)
        low = f"{title} {author}".lower()
        if not bvid or dur < min_dur or dur > 420:
            continue
        if _is_bad_song_entry(low, q_ctx):
            continue
        tid = str(it.get("typeid") or "").strip()
        out.append({
            "bvid": bvid,
            "title": title,
            "author": author,
            "duration": dur,
            "play": play,
            "rank": rank_idx,
            "music_zone": bool(tids == 3 or tid in _MUSIC_ZONE_TYPEIDS),
        })
    return out


def select_bili_song_candidates(query: str, orig_items: list[dict[str, Any]], fem_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根据原唱性别、搜索相关度与播放量排布候选：单曲男原唱优先女声翻唱，指定歌手/切片版本优先保留原版匹配。"""
    q_low = (query or "").lower()

    def _is_fem_cover(it: dict[str, Any]) -> bool:
        low = f"{it.get('title', '')} {it.get('author', '')}".lower()
        has_fem_word = any(w in low for w in ("女声", "女生", "女版", "甜系", "甜妹", "少女", "御姐", "萝莉", "女翻"))
        has_cov_word = any(w in low for w in ("翻唱", "cover"))
        has_male_only = any(w in low for w in ("男声", "男生版", "男版"))
        has_male_artist = any(m in low for m in _MALE_ARTIST_CUES)
        has_fem_artist = any(f in low for f in _FEMALE_ARTIST_CUES)
        if has_male_only:
            return False
        if has_fem_word:
            return True
        if has_fem_artist and not has_male_artist:
            return True
        if has_cov_word and not has_male_artist:
            return True
        return False

    q_tokens = [t for t in re.split(r"[\s《》「」\-—_/·|丨]+", q_low) if t]
    lead_is_male_artist = len(q_tokens) >= 2 and all(
        any(m in tk for m in _MALE_ARTIST_CUES) for tk in q_tokens[:-1]
    )

    def _matches_all_tokens(it: dict[str, Any]) -> bool:
        title_low = str(it.get("title") or "").lower()
        low = f"{title_low} {str(it.get('author') or '').lower()}"
        if q_tokens and q_tokens[-1] not in title_low:
            return False
        if len(q_tokens) < 2 or lead_is_male_artist:
            return True
        return all(tk in low for tk in q_tokens)

    def _score(it: dict[str, Any], prefer_fem: bool) -> float:
        title_low = str(it.get("title") or "").lower()
        low = f"{title_low} {str(it.get('author') or '').lower()}"
        if _is_bad_song_entry(low, q_low):
            return -50.0
        play = int(it.get("play") or 10)
        s = math.log10(max(10, play)) * 2.0
        if play < 500:
            s -= 6.0
        elif play < 5000:
            s -= 2.2
        rank = it.get("rank")
        if isinstance(rank, int) and 0 <= rank < 5:
            s += (5 - rank) * (1.35 if len(q_tokens) >= 2 else 1.0)
        dur = int(it.get("duration") or 0)
        if len(q_tokens) <= 1 and dur >= 110:
            s += 5.5
        elif len(q_tokens) <= 1 and dur >= 55:
            s += 3.5
        elif len(q_tokens) <= 1 and dur < 50:
            s -= 7.5
        if it.get("music_zone") and len(q_tokens) <= 1:
            s += 3.0
        elif it.get("music_zone"):
            s += 0.8
        if q_low and q_low in low:
            s += 4.0
        if q_tokens:
            hits = sum(1 for tk in q_tokens if tk in low)
            s += hits * 3.0
            if hits == len(q_tokens):
                s += 4.5
            elif len(q_tokens) >= 2 and hits < len(q_tokens) and not (prefer_fem and lead_is_male_artist):
                s -= 4.0
        # 书名号精确核验：命中《歌名》大幅加分；书名号写的是另一首毫不相干的歌时重罚防错配
        books = [b.strip().lower() for b in _BOOK_TITLE_RE.findall(title_low) if b.strip()]
        if books and q_tokens:
            song_tk = q_tokens[-1]
            if any(b == song_tk for b in books):
                s += 4.5
            elif len(q_tokens) == 1 and not any(song_tk in b for b in books):
                s -= 11.0
            elif len(q_tokens) == 1 and all(len(b) > len(song_tk) + 1 for b in books):
                s -= 8.0
        if any(w in low for w in _STUDIO_GOOD_CUES):
            s += 2.8
        # 默认大幅降权 remix/mashup/串烧/魔改/抽象二创，除非用户明确点名抽象/remix/鬼畜版
        if not any(w in q_low for w in _ABSTRACT_REQ_CUES):
            remix_hits = sum(1 for w in _MEME_REMIX_CUES if w in title_low)
            if remix_hits:
                s -= min(24.0, remix_hits * 18.0)
            if len(q_tokens) <= 1 and ("ft." in title_low or "feat." in title_low) and "ft" not in q_low:
                s -= 8.0
        # 优先单人独唱版：除非用户明确点名合唱/对唱，否则对男女对唱轻微降权、独唱版加分
        want_duet = any(w in q_low for w in ("合唱", "对唱", "duet", "&"))
        if not want_duet:
            if any(w in title_low for w in ("合唱", "对唱", "男女对唱", "男女合唱", "duet")):
                s -= 6.5
            if any(w in title_low for w in ("独唱", "单人版", "个人版")):
                s += 2.5
        # 惩罚现场/演唱会/怒吼/合唱/弹唱/清唱（用户明确指定时除外）
        live_hits = sum(1 for w in _NOISY_LIVE_CUES if w in low and w not in q_low)
        if live_hits:
            s -= min(16.0, live_hits * 8.0)
        if "清唱" in low and "清唱" not in q_low:
            s -= 4.5
        if prefer_fem and _is_fem_cover(it):
            s += 8.0
        if any(w in low for w in ("女声", "女生", "女版", "甜系", "少女")):
            s += 1.6 if prefer_fem else 0.5
        return s

    all_fem = [it for it in fem_items if _is_fem_cover(it) and _matches_all_tokens(it)]
    all_fem.sort(key=lambda x: _score(x, True), reverse=True)
    orig_sorted = sorted(orig_items, key=lambda x: _score(x, False), reverse=True)

    top_orig = orig_sorted[0] if orig_sorted else None
    top_low = f"{q_low} {top_orig.get('title', '') if top_orig else ''} {top_orig.get('author', '') if top_orig else ''}".lower()
    orig_is_fem, orig_is_male = _detect_orig_gender(top_low)

    picked: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(it: dict[str, Any] | None, tag: str) -> None:
        if it and it["bvid"] not in seen:
            seen.add(it["bvid"])
            picked.append({**it, "pick_kind": tag})

    if orig_is_male and all_fem:
        _add(all_fem[0], "female_cover")
        _add(all_fem[1] if len(all_fem) > 1 else None, "female_cover")
        _add(top_orig, "original")
    elif orig_is_fem:
        _add(top_orig, "original")
        _add(all_fem[0] if all_fem else None, "female_cover")
    else:
        _add(top_orig, "original")
        _add(all_fem[0] if all_fem else None, "female_cover")
        if not top_orig and fem_items:
            _add(fem_items[0], "fallback")
    return picked[:3]


def find_local_song(root: Path, query: str) -> Path | None:
    """在 assets/songs/ 优先查找本地歌库文件（精确或子串匹配；空 query 随机选一首）。"""
    sdir = root / "assets" / "songs"
    if not sdir.is_dir():
        return None
    exts = {".mp3", ".wav", ".flac", ".m4a", ".ogg"}
    files = sorted(
        p for p in sdir.iterdir()
        if p.is_file() and p.suffix.lower() in exts and not p.stem.lower().endswith(("_vocal", "_inst"))
    )
    if not files:
        return None
    q = (query or "").strip().lower()
    if not q:
        return random.choice(files)
    for p in files:
        if p.stem.lower() == q:
            return p
    for p in files:
        if q in p.stem.lower():
            return p
    return None


def download_bili_audio_wav44k(bvid: str, ffmpeg_bin: str = "") -> bytes:
    """拉取 B 站 DASH 纯音频流并用 ffmpeg 解码为 44.1kHz 立体声 WAV。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    hdr = _get_bili_headers()
    vreq = urllib.request.Request(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", headers=hdr)
    with opener.open(vreq, timeout=10.0) as resp:
        vdata = json.loads(resp.read().decode("utf-8", errors="replace"))
    cid = (vdata.get("data") or {}).get("cid")
    if not cid:
        raise RuntimeError(f"无法获取 B 站视频 cid ({bvid})")
    from ..link_preview import sign_bili_wbi_params

    play_params = {"bvid": bvid, "cid": cid, "fnval": 16, "try_look": 1}
    wbi_pqs = sign_bili_wbi_params(play_params)
    pdata: dict[str, Any] = {}
    for purl in (
        f"https://api.bilibili.com/x/player/wbi/playurl?{wbi_pqs}",
        f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=16&try_look=1",
    ):
        try:
            preq = urllib.request.Request(purl, headers=hdr)
            with opener.open(preq, timeout=10.0) as resp:
                cand = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(cand, dict) and ((cand.get("data") or {}).get("dash") or {}).get("audio"):
                pdata = cand
                break
            if not pdata and isinstance(cand, dict):
                pdata = cand
        except Exception:
            continue
    dash = (pdata.get("data") or {}).get("dash") or {}
    auds = dash.get("audio") or []
    urls: list[str] = []
    media_ext = ".m4s"
    if auds:
        auds.sort(key=lambda a: int(a.get("bandwidth") or 0), reverse=True)
        for a in auds[:2]:
            u = a.get("baseUrl") or a.get("base_url")
            if u:
                urls.append(str(u))
            for bu in (a.get("backupUrl") or a.get("backup_url") or []):
                if bu:
                    urls.append(str(bu))
    else:
        # 兜底：部分老视频/无 DASH 轨时回退 html5 durl 直链并由 ffmpeg 抽取 44.1kHz WAV
        dreq = urllib.request.Request(
            f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=0&platform=html5&high_quality=1",
            headers=hdr,
        )
        try:
            with opener.open(dreq, timeout=10.0) as dresp:
                ddata = json.loads(dresp.read().decode("utf-8", errors="replace"))
            durls = (ddata.get("data") or {}).get("durl") or []
            if durls and isinstance(durls[0], dict):
                if durls[0].get("url"):
                    urls.append(str(durls[0]["url"]))
                for bu in (durls[0].get("backup_url") or []):
                    if bu:
                        urls.append(str(bu))
                media_ext = ".mp4"
        except Exception as exc:
            logger.warning("[sing] durl 兜底拉取失败 (%s): %s", bvid, exc)
    if not urls:
        raise RuntimeError(f"该 B 站视频未提供公开音频流 ({bvid})")

    raw_bytes = b""
    last_err = ""
    for u in urls[:4]:
        try:
            req = urllib.request.Request(u, headers=hdr)
            with opener.open(req, timeout=22.0) as resp:
                raw_bytes = resp.read()
            if len(raw_bytes) > 16384:
                break
        except Exception as exc:
            last_err = str(exc)
    if len(raw_bytes) <= 16384:
        raise RuntimeError(f"下载 B 站音频失败 ({bvid}): {last_err}")

    with tempfile.TemporaryDirectory(prefix="sing_dl_") as td:
        m4s = Path(td) / f"{bvid}{media_ext}"
        m4s.write_bytes(raw_bytes)
        return decode_file_to_wav44k(m4s, ffmpeg_bin=ffmpeg_bin)


def slice_chorus_candidate(wav_bytes: bytes, cand_sec: float = 46.0) -> bytes:
    """按人声主频段能量找到全曲副歌高潮中心，切出 46s 候选段供 UVR5 分离（短曲直接整首返回）。"""
    import numpy as np

    arr, sr = read_wav_pcm(wav_bytes)
    n = arr.shape[0]
    dur = n / float(sr)
    if dur <= cand_sec + 4.0:
        return wav_bytes
    mono = arr.mean(axis=1)
    try:
        from scipy.signal import butter, sosfilt

        bp = butter(2, [260.0, 3400.0], btype="bandpass", fs=sr, output="sos")
        vm = sosfilt(bp, mono).astype(np.float32)
    except Exception:
        vm = mono
    hop = sr
    sec_n = int(dur)
    rms = np.array([float(np.sqrt(np.mean(vm[i * hop : (i + 1) * hop] ** 2))) for i in range(sec_n)], dtype=np.float32)
    # 避开前奏（前 15% 或 14s）与尾奏（后 10s），寻找能量最饱满的 26s 副歌窗口
    lo_s = min(max(12, int(dur * 0.14)), max(0, sec_n - 32))
    hi_s = max(lo_s + 1, sec_n - 10)
    win = min(26, max(12, hi_s - lo_s))
    best_s, best_val = lo_s, -1.0
    for s in range(lo_s, max(lo_s + 1, hi_s - win + 1)):
        val = float(np.mean(rms[s : s + win]))
        # 略微偏好全曲中段（第一/第二副歌）
        mid_bias = 1.0 - 0.12 * abs((s + win * 0.5) / dur - 0.45)
        if val * mid_bias > best_val:
            best_val = val * mid_bias
            best_s = s
    start_s = max(0.0, best_s - 8.0)
    end_s = min(dur, start_s + cand_sec)
    if end_s - start_s < cand_sec:
        start_s = max(0.0, end_s - cand_sec)
    i0, i1 = int(start_s * sr), int(end_s * sr)
    return write_wav_pcm(arr[i0:i1], sr)


def _resample_1d(arr: Any, src_sr: int, dst_sr: int) -> Any:
    import numpy as np

    x = np.asarray(arr, dtype=np.float32).reshape(-1)
    if src_sr == dst_sr or x.size == 0:
        return x
    try:
        from scipy.signal import resample_poly

        g = math.gcd(int(dst_sr), int(src_sr))
        return resample_poly(x, int(dst_sr) // g, int(src_sr) // g).astype(np.float32, copy=False)
    except Exception:
        new_n = max(1, int(round(x.size * float(dst_sr) / float(src_sr))))
        xp = np.linspace(0.0, 1.0, x.size, dtype=np.float32)
        fp = np.linspace(0.0, 1.0, new_n, dtype=np.float32)
        return np.interp(fp, xp, x).astype(np.float32)


def trim_to_complete_phrases(
    vocal_wav: bytes,
    inst_wav: bytes,
    *,
    min_sec: float = 18.0,
    ideal_sec: float = 27.0,
    max_sec: float = 38.0,
    anchor_start_sec: float | None = None,
) -> tuple[bytes, bytes, float]:
    """在分离后的干声上检测乐句气口/停顿，按完整高潮乐句起止裁剪（绝不在句子中间突然断开）。"""
    import numpy as np

    voc, sr = read_wav_pcm(vocal_wav)
    ins, sr_i = read_wav_pcm(inst_wav)
    if sr_i != sr and ins.shape[0] > 0:
        ins = np.stack([_resample_1d(ins[:, c], sr_i, sr) for c in range(ins.shape[1])], axis=1).astype(np.float32)
    n = min(voc.shape[0], ins.shape[0])
    voc, ins = voc[:n], ins[:n]
    dur = n / float(sr)
    if dur <= min_sec + 1.0:
        return write_wav_pcm(voc, sr), write_wav_pcm(ins, sr), round(dur, 2)

    mono_v = voc.mean(axis=1)
    hop = max(1, int(sr * 0.02))  # 20ms 帧
    n_fr = n // hop
    if n_fr < 50:
        return write_wav_pcm(voc, sr), write_wav_pcm(ins, sr), round(dur, 2)
    frames = mono_v[: n_fr * hop].reshape(n_fr, hop)
    env = np.sqrt(np.mean(frames * frames, axis=1)).astype(np.float32)
    # 5 帧滑动平滑（100ms）消除单帧抖动
    kernel = np.ones(5, dtype=np.float32) / 5.0
    env_s = np.convolve(env, kernel, mode="same")

    active = env_s[env_s > 0.012]
    med_v = float(np.median(active)) if active.size >= 10 else float(np.max(env_s) * 0.35 + 1e-4)
    sil_thr = max(0.010, min(0.055, med_v * 0.16))
    is_sil = env_s < sil_thr

    # 收集所有静默停顿区间 (start_sec, end_sec, dur_sec)
    pauses: list[tuple[float, float, float]] = []
    i = 0
    while i < n_fr:
        if is_sil[i]:
            j = i
            while j < n_fr and is_sil[j]:
                j += 1
            s_t, e_t = i * 0.02, j * 0.02
            pauses.append((s_t, e_t, e_t - s_t))
            i = j
        else:
            i += 1

    # 本身已经是短切片（<=36s，例如 29s 直播名场面切片）且未指定 LRC 锚点时仅裁头尾纯静音，绝不截掉开头段落
    if anchor_start_sec is None and dur <= max_sec - 2.0:
        voiced_idx = np.where(~is_sil)[0]
        if voiced_idx.size >= 10:
            s0 = max(0.0, float(voiced_idx[0]) * 0.02 - 0.25)
            e0 = min(dur, float(voiced_idx[-1]) * 0.02 + 0.40)
            if e0 - s0 >= 8.0:
                i0, i1 = int(s0 * sr), int(e0 * sr)
                return write_wav_pcm(voc[i0:i1], sr), write_wav_pcm(ins[i0:i1], sr), round((i1 - i0) / float(sr), 2)
        return write_wav_pcm(voc, sr), write_wav_pcm(ins, sr), round(dur, 2)

    # 1) 起点：有 LRC 锚点时围绕锚点找最近气口；否则在 2s~14s 内找停顿结束点
    start_s = 0.0
    if anchor_start_sec is not None:
        lo_a = max(0.15, float(anchor_start_sec) - 2.6)
        hi_a = min(float(anchor_start_sec) + 3.2, max(1.0, dur - min_sec))
        anchor_cands = [p for p in pauses if lo_a <= p[1] <= hi_a and p[2] >= 0.12]
        if anchor_cands:
            best_p = max(
                anchor_cands,
                key=lambda p: min(p[2], 1.0) * 1.8 - abs(p[1] - float(anchor_start_sec)) * 0.45,
            )
            start_s = max(0.0, best_p[1] - 0.25)
        else:
            v_lo = max(0.0, float(anchor_start_sec) - 1.5)
            v_hi = min(max(0.5, dur - min_sec), float(anchor_start_sec) + 1.8)
            f0_a = min(n_fr - 1, int(v_lo / 0.02))
            f1_a = min(n_fr, max(f0_a + 1, int(v_hi / 0.02)))
            if f1_a > f0_a:
                valley_a = f0_a + int(np.argmin(env_s[f0_a:f1_a]))
                start_s = max(0.0, valley_a * 0.02)
            else:
                start_s = max(0.0, float(anchor_start_sec) - 0.25)
    else:
        start_cands = [
            p for p in pauses
            if 1.5 <= p[1] <= min(14.0, max(3.0, dur - min_sec)) and p[2] >= 0.16
        ]
        if start_cands:
            # 选离候选高潮前缘 (~7s) 最近且停顿明显的乐句开头
            best_p = max(start_cands, key=lambda p: min(p[2], 1.2) * 2.0 - abs(p[1] - 7.5) * 0.15)
            start_s = max(0.0, best_p[1] - 0.28)
        else:
            voiced_idx = np.where(~is_sil)[0]
            if voiced_idx.size > 0:
                start_s = max(0.0, float(voiced_idx[0]) * 0.02 - 0.25)

    # 2) 终点：在 [start + min_sec, min(dur, start + max_sec)] 内寻找完整乐句结束后的气口/尾音停顿
    lo_end = min(dur, start_s + min_sec)
    hi_end = min(dur, start_s + max_sec)
    end_cands = [p for p in pauses if lo_end <= p[0] <= hi_end and p[2] >= 0.20]
    if end_cands:
        best_e = max(
            end_cands,
            key=lambda p: min(p[2], 1.8) * 3.0 - abs((p[0] - start_s) - ideal_sec) * 0.12,
        )
        # 在上一句唱完后留 0.35s 尾音自然衰减，但绝不越过下一句开口
        end_s = min(dur, best_e[0] + min(0.35, best_e[2] * 0.65))
    else:
        # 极连贯无明显长停顿时，取理想区间内干声能量最低的换气谷底
        f0 = min(n_fr - 1, int(lo_end / 0.02))
        f1 = min(n_fr, max(f0 + 1, int(hi_end / 0.02)))
        valley_fr = f0 + int(np.argmin(env_s[f0:f1]))
        end_s = min(dur, valley_fr * 0.02 + 0.15)

    if end_s - start_s < 8.0:
        start_s, end_s = 0.0, min(dur, ideal_sec)
    i0, i1 = int(start_s * sr), int(end_s * sr)
    return write_wav_pcm(voc[i0:i1], sr), write_wav_pcm(ins[i0:i1], sr), round((i1 - i0) / float(sr), 2)


def _light_vocal_reverb(mono: Any, sr: int, wet: float = 0.025) -> Any:
    """抗微信降噪超短早期反射（无长尾混响，避免被微信麦克风 ANS 当底噪涂抹发糊）。"""
    import numpy as np

    x = np.asarray(mono, dtype=np.float32).reshape(-1)
    if wet <= 0.001 or x.size < 256:
        return x
    taps = ((0.019, 0.45), (0.031, 0.30), (0.047, 0.18))
    rev = np.zeros_like(x)
    for delay_s, gain in taps:
        d = int(delay_s * sr)
        if 0 < d < x.size:
            rev[d:] += x[:-d] * gain
    try:
        from scipy.signal import butter, sosfilt

        lp = butter(2, min(4800.0, sr * 0.42), btype="lowpass", fs=sr, output="sos")
        rev = sosfilt(lp, rev).astype(np.float32)
    except Exception:
        pass
    return (x * (1.0 - wet * 0.35) + rev * wet).astype(np.float32)


def _slow_phrase_envelope(mono: Any, sr: int, attack_ms: float = 60.0, release_ms: float = 650.0) -> Any:
    import numpy as np

    hop = max(1, int(sr * 0.02))
    nf = mono.size // hop
    if nf < 4:
        return np.zeros_like(mono)
    rms = np.sqrt(np.mean(mono[: nf * hop].reshape(nf, hop) ** 2, axis=1) + 1e-12)
    att = math.exp(-20.0 / max(5.0, attack_ms))
    rel = math.exp(-20.0 / max(20.0, release_ms))
    env_f = np.zeros(nf, dtype=np.float32)
    cur = 0.0
    for idx in range(nf):
        t = float(np.clip((rms[idx] - 0.018) / 0.085, 0.0, 1.0))
        c = att if t > cur else rel
        cur = c * cur + (1.0 - c) * t
        env_f[idx] = cur
    return np.interp(
        np.arange(mono.size, dtype=np.float32) / float(hop),
        np.arange(nf, dtype=np.float32),
        env_f,
    ).astype(np.float32)


def _shape_sing_eq(v_mono: Any, i_mono: Any, sr: int) -> tuple[Any, Any]:
    """微信绿条抗 WebRTC ANS 特调 EQ：保留伴奏 125Hz 温暖根音，克制高频嚓声防 ANS 涂抹成水声。"""
    import numpy as np

    v = np.asarray(v_mono, dtype=np.float32)
    i = np.asarray(i_mono, dtype=np.float32)
    if v.size < 256 or sr < 16000:
        return v, i
    try:
        from scipy.signal import butter, sosfiltfilt

        if i.size >= 256:
            hp_i = butter(2, 125.0, btype="highpass", fs=sr, output="sos")
            i = sosfiltfilt(hp_i, i).astype(np.float32)
            lp_i = butter(2, min(5400.0, sr * 0.42), btype="lowpass", fs=sr, output="sos")
            i = sosfiltfilt(lp_i, i).astype(np.float32)
            bp_i = butter(2, [1100.0, min(3200.0, sr * 0.42)], btype="bandpass", fs=sr, output="sos")
            i = (i - 0.18 * sosfiltfilt(bp_i, i)).astype(np.float32)

        hp_v = butter(2, 110.0, btype="highpass", fs=sr, output="sos")
        v = sosfiltfilt(hp_v, v).astype(np.float32)
        mud_v = butter(2, [260.0, 460.0], btype="bandpass", fs=sr, output="sos")
        v = (v - 0.12 * sosfiltfilt(mud_v, v)).astype(np.float32)
        bp_v = butter(2, [2400.0, min(4800.0, sr * 0.42)], btype="bandpass", fs=sr, output="sos")
        v = (v + 0.18 * sosfiltfilt(bp_v, v)).astype(np.float32)
        lp_v = butter(2, min(8200.0, sr * 0.42), btype="lowpass", fs=sr, output="sos")
        v = sosfiltfilt(lp_v, v).astype(np.float32)
    except Exception:
        pass
    return v, i


def mix_singing_wav(
    rvc_vocal_wav: bytes,
    inst_wav: bytes,
    orig_vocal_wav: bytes | None = None,
    *,
    mode: str = "clear_bubble",
) -> bytes:
    """微信绿条混音：支持 'acappella'（纯清唱零水声）与 'clear_bubble'（慢包络微伴奏 + 260ms 防吞字前导）。"""
    import numpy as np

    voc, sr_v = read_wav_pcm(rvc_vocal_wav)
    ins, sr_i = read_wav_pcm(inst_wav) if inst_wav else (np.zeros_like(voc), sr_v)
    sr = sr_i if sr_i > 0 else (sr_v if sr_v > 0 else 44100)
    v_mono = voc.mean(axis=1).astype(np.float32)
    if sr_v != sr and v_mono.size > 0:
        v_mono = _resample_1d(v_mono, sr_v, sr)
    i_mono = ins.mean(axis=1).astype(np.float32) if ins.size > 0 else np.zeros_like(v_mono)

    n = v_mono.size if mode == "acappella" or i_mono.size == 0 else min(v_mono.size, i_mono.size)
    if n <= 0:
        return rvc_vocal_wav
    v_mono = v_mono[:n]
    i_mono = i_mono[:n] if i_mono.size >= n else np.pad(i_mono, (0, n - i_mono.size))
    v_mono, i_mono = _shape_sing_eq(v_mono, i_mono, sr)

    v_rms = float(np.sqrt(np.mean(v_mono[np.abs(v_mono) > 0.015] ** 2))) if np.any(np.abs(v_mono) > 0.015) else 0.1
    target_v_rms = 0.20
    if orig_vocal_wav:
        ov, _ = read_wav_pcm(orig_vocal_wav)
        om = ov.mean(axis=1)
        if np.any(np.abs(om) > 0.015):
            target_v_rms = float(np.clip(np.sqrt(np.mean(om[np.abs(om) > 0.015] ** 2)), 0.17, 0.23))

    v_scaled = v_mono * min(2.4, target_v_rms / max(v_rms, 1e-4))
    v_glued = (np.tanh(v_scaled * 1.10) / 1.10).astype(np.float32)
    v_wet = _light_vocal_reverb(v_glued, sr, wet=0.032 if mode == "acappella" else 0.022)

    if mode == "acappella" or not np.any(np.abs(i_mono) > 1e-4):
        mix = v_wet
    else:
        i_rms = float(np.sqrt(np.mean(i_mono ** 2))) + 1e-6
        slow_duck = _slow_phrase_envelope(v_glued, sr, attack_ms=60.0, release_ms=650.0)
        base_i_gain = min(0.85, (target_v_rms * 0.19) / i_rms)
        i_ducked = i_mono * base_i_gain * (1.0 - 0.22 * slow_duck)
        mix = v_wet + i_ducked

    fi = min(int(0.18 * sr), n // 8)
    fo = min(int(0.55 * sr), n // 5)
    if fi > 1:
        mix[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
    if fo > 1:
        mix[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)

    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0.0:
        mix = mix / peak * 0.72

    lead_n, tail_n, wake_n = int(0.26 * sr), int(0.16 * sr), int(0.08 * sr)
    lead = np.zeros(lead_n, dtype=np.float32)
    if lead_n > wake_n > 0:
        lead[-wake_n:] = np.random.default_rng(42).normal(0.0, 0.0004, size=wake_n).astype(np.float32)
    full_mix = np.concatenate([lead, mix, np.zeros(tail_n, dtype=np.float32)])
    return write_wav_pcm(full_mix, sr)


def mix_singing_studio_wav(rvc_vocal_wav: bytes, inst_wav: bytes) -> bytes:
    """满血双声道立体声混音（供黑胶歌词MV使用，不经过微信麦克风降噪）。"""
    import numpy as np

    voc, sr_v = read_wav_pcm(rvc_vocal_wav)
    ins, sr_i = read_wav_pcm(inst_wav)
    sr = sr_i if sr_i > 0 else 44100
    v_mono = voc.mean(axis=1).astype(np.float32)
    if sr_v != sr and v_mono.size > 0:
        v_mono = _resample_1d(v_mono, sr_v, sr)
    ins_st = np.repeat(ins, 2, axis=1).astype(np.float32) if ins.shape[1] == 1 else ins[:, :2].astype(np.float32)
    n = min(v_mono.size, ins_st.shape[0])
    if n <= 0:
        return rvc_vocal_wav
    v_mono, ins_st = v_mono[:n], ins_st[:n]
    v_rms = float(np.sqrt(np.mean(v_mono[np.abs(v_mono) > 0.015] ** 2))) if np.any(np.abs(v_mono) > 0.015) else 0.1
    i_rms = float(np.sqrt(np.mean(ins_st ** 2))) + 1e-6
    v_glued = (np.tanh(v_mono * min(2.4, 0.21 / max(v_rms, 1e-4)) * 1.1) / 1.1).astype(np.float32)
    v_wet = _light_vocal_reverb(v_glued, sr, wet=0.055)
    slow_duck = _slow_phrase_envelope(v_glued, sr, attack_ms=50.0, release_ms=550.0)
    st_mix = ins_st * (min(1.1, (0.21 * 0.58) / i_rms) * (1.0 - 0.18 * slow_duck))[:, None] + v_wet[:, None]
    fi, fo = min(int(0.22 * sr), n // 8), min(int(0.65 * sr), n // 5)
    if fi > 1:
        st_mix[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
    if fo > 1:
        st_mix[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
    peak = float(np.max(np.abs(st_mix))) if st_mix.size else 0.0
    if peak > 0.0:
        st_mix = st_mix / peak * 0.88
    return write_wav_pcm(st_mix, sr)


def plan_sing_pitch_shift(
    median_f0: float,
    p90_f0: float = 0.0,
    *,
    target_f0: float = 250.0,
    explicit_pitch: int | None = None,
    is_male_timbre: bool = False,
) -> tuple[int, int]:
    """KTV 模 12 同调折返移调规划，返回 (vocal_pitch, inst_shift_semitones)：
    - 强制满足 (vocal_pitch - inst_shift) in {-12, 0, +12}，绝对同调零跑调；
    - 伴奏移调限制在 [-4, +4] 半音内防乐器发飘，同时将女声 p90 限制在 <=495Hz 防高音破音。
    """
    if explicit_pitch is not None:
        p = max(-12, min(12, int(explicit_pitch)))
        if abs(p) in {0, 12}:
            return p, 0
        inst_p = ((p + 6) % 12) - 6
        return p, inst_p

    f0 = float(median_f0 or 0.0)
    p90 = float(p90_f0 or 0.0)
    if f0 <= 55.0:
        return 0, 0

    if is_male_timbre:
        if 105.0 <= f0 <= 185.0 and (p90 <= 0.0 or p90 <= 320.0):
            return 0, 0
        tgt = 145.0
        ceil_hz = 315.0
        lo_band, hi_band = 105.0, 190.0
    else:
        if 215.0 <= f0 <= 355.0 and (p90 <= 0.0 or p90 <= 495.0):
            return 0, 0
        tgt = max(210.0, min(290.0, float(target_f0)))
        ceil_hz = 495.0
        lo_band, hi_band = 200.0, 355.0

    best_pair = (0, 0)
    best_cost = 1e9
    for inst_s in (0, -1, 1, -2, 2, -3, 3, -4, 4):
        for oct_k in (0, 12, -12):
            v_s = inst_s + oct_k
            if v_s < -12 or v_s > 12:
                continue
            ratio = 2.0 ** (v_s / 12.0)
            f_new = f0 * ratio
            p90_new = (p90 * ratio) if p90 > 0.0 else (f_new * 1.55)
            cost = abs(12.0 * math.log2(max(f_new, 1.0) / tgt)) + 0.38 * abs(inst_s)
            if p90_new > ceil_hz:
                cost += (12.0 * math.log2(p90_new / ceil_hz)) * 6.5 + 8.0
            if f_new < lo_band:
                cost += (12.0 * math.log2(lo_band / max(f_new, 1.0))) * 2.5
            elif f_new > hi_band:
                cost += (12.0 * math.log2(f_new / hi_band)) * 2.5
            if cost < best_cost:
                best_cost = cost
                best_pair = (v_s, inst_s)

    if abs(best_pair[0]) <= 1 and abs(best_pair[1]) <= 1:
        return 0, 0
    return best_pair


def shift_inst_wav_semitones(
    inst_wav: bytes,
    semitones: int,
    *,
    ffmpeg_bin: str | None = None,
) -> bytes:
    """使用 ffmpeg rubberband（无则回退 asetrate+atempo）对伴奏做保时长移调，与人声半音严格对齐。"""
    st = int(semitones or 0)
    if st == 0 or not inst_wav:
        return inst_wav
    ff = ffmpeg_bin or find_ffmpeg()
    if not ff:
        return inst_wav
    ratio = 2.0 ** (st / 12.0)
    try:
        _, sr_in = read_wav_pcm(inst_wav)
        sr_in = int(sr_in) if sr_in > 0 else 44100
    except Exception:
        sr_in = 44100
    with tempfile.TemporaryDirectory(prefix="sing_inst_") as td:
        in_p = Path(td) / "inst_in.wav"
        out_p = Path(td) / "inst_out.wav"
        in_p.write_bytes(inst_wav)
        for af in (
            f"rubberband=pitch={ratio:.6f}:tempo=1.0:pitchq=quality",
            f"asetrate={sr_in}*{ratio:.6f},aresample=44100,atempo={1.0 / ratio:.6f}",
        ):
            proc = subprocess.run(
                [ff, "-y", "-i", str(in_p), "-af", af, "-ar", "44100", "-ac", "2", str(out_p)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            if proc.returncode == 0 and out_p.is_file() and out_p.stat().st_size > 4096:
                return out_p.read_bytes()
    return inst_wav


def split_vocal_phrases_for_duet(
    vocal_wav: bytes,
    *,
    min_sil_sec: float = 0.25,
    min_phrase_sec: float = 1.5,
) -> list[tuple[int, int]]:
    """按静音气口中点将干声切分为连续无重叠的乐句样本区间 [(start, end), ...]，用于男女对唱分段变调。"""
    import numpy as np

    audio, sr = read_wav_pcm(vocal_wav)
    mono = audio.mean(axis=1) if audio.ndim > 1 else audio
    n = mono.shape[0]
    if n < int(sr * 3.0):
        return [(0, n)]
    hop = max(1, int(sr * 0.02))
    nf = n // hop
    if nf < 20:
        return [(0, n)]
    rms = np.sqrt(np.mean(mono[: nf * hop].reshape(nf, hop) ** 2, axis=1) + 1e-12)
    thresh = max(0.008, float(np.percentile(rms, 95)) * 0.05)
    is_sil = rms < thresh
    min_sil_f = max(2, int(round(min_sil_sec * sr / hop)))
    cuts: list[int] = [0]
    i = 0
    while i < nf:
        if not is_sil[i]:
            i += 1
            continue
        j = i
        while j < nf and is_sil[j]:
            j += 1
        if (j - i) >= min_sil_f and i > 4 and j < nf - 4:
            cuts.append(((i + j) // 2) * hop)
        i = j
    cuts.append(n)
    min_p = int(min_phrase_sec * sr)
    phrases: list[tuple[int, int]] = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        if phrases and (b - a) < min_p:
            phrases[-1] = (phrases[-1][0], b)
        else:
            phrases.append((a, b))
    if len(phrases) >= 2 and (phrases[-1][1] - phrases[-1][0]) < min_p:
        phrases[-2] = (phrases[-2][0], phrases[-1][1])
        phrases.pop()
    return phrases or [(0, n)]


def detect_duet_phrase_pitches(
    vocal_wav: bytes,
    phrases: list[tuple[int, int]],
    *,
    rvc_base: str = "http://127.0.0.1:8141",
    is_male_timbre: bool = False,
    strict_acoustic: bool = False,
) -> list[tuple[int, int, int]] | None:
    """逐句检测基频：仅当确认存在明显男女双峰对唱时，
    返回合并相邻同音高后的整八度分段 [(start, end, pitch), ...]；单人歌返回 None。"""
    if len(phrases) < (3 if strict_acoustic else 2):
        return None
    audio, sr = read_wav_pcm(vocal_wav)
    f0s: list[float] = []
    for a, b in phrases:
        seg_wav = write_wav_pcm(audio[a:b], sr)
        info = _call_rvc_f0(seg_wav, rvc_base=rvc_base)
        f0s.append(float(info.get("median_f0") or 0.0))
    valid_f0s = [f for f in f0s if f > 55.0]
    if strict_acoustic:
        if len(valid_f0s) < 2:
            return None
        has_male = any(55.0 < f < 160.0 for f in valid_f0s)
        has_fem = any(f > 335.0 for f in valid_f0s)
        if not (has_male and has_fem and (max(valid_f0s) / min(valid_f0s) >= 1.95)):
            return None
    else:
        has_male = any(55.0 < f < 185.0 for f in f0s)
        has_fem = any(f > 245.0 for f in f0s)
        if not (has_male and has_fem):
            return None
    merged: list[tuple[int, int, int]] = []
    for (a, b), f in zip(phrases, f0s):
        if f <= 55.0:
            p = merged[-1][2] if merged else 0
        elif is_male_timbre:
            p = -12 if f >= 215.0 else 0
        else:
            p = 12 if f < 210.0 else 0
        if merged and merged[-1][2] == p:
            merged[-1] = (merged[-1][0], b, p)
        else:
            merged.append((a, b, p))
    return merged if len({s[2] for s in merged}) >= 2 else None


def convert_duet_vocal_segmented(
    vocal_wav: bytes,
    segments: list[tuple[int, int, int]],
    *,
    model: str = "",
    rvc_base: str = "http://127.0.0.1:8141",
) -> bytes:
    """按整八度分段逐段过 RVC 并用 25ms Hann 窗交叉淡化无缝拼回原时间轴（伴奏零移调、零跑调）。"""
    import numpy as np

    audio, sr = read_wav_pcm(vocal_wav)
    n = audio.shape[0]
    pad = int(sr * 0.10)
    xfade = int(sr * 0.025)
    out = np.zeros(n, dtype=np.float32)
    weight = np.zeros(n, dtype=np.float32)
    for a, b, seg_pitch in segments:
        pa = max(0, a - pad)
        pb = min(n, b + pad)
        seg_in = write_wav_pcm(audio[pa:pb], sr)
        seg_rvc = _call_rvc_convert(
            seg_in,
            pitch=seg_pitch,
            model=model,
            deesser=0.22,
            rms_mix=0.25,
            protect=0.33,
            rvc_base=rvc_base,
        )
        conv, csr = read_wav_pcm(seg_rvc)
        if conv.ndim > 1:
            conv = conv.mean(axis=1)
        if csr != sr and conv.size > 1:
            conv = _resample_1d(conv, csr, sr)
        trim_l = a - pa
        tgt_len = b - a
        piece = conv[trim_l : trim_l + tgt_len]
        if piece.size < tgt_len:
            piece = np.pad(piece, (0, tgt_len - piece.size))
        w = np.ones(tgt_len, dtype=np.float32)
        fi = min(xfade, tgt_len // 4)
        if a > 0 and fi > 1:
            w[:fi] = np.linspace(0.0, 1.0, fi, dtype=np.float32)
        if b < n and fi > 1:
            w[-fi:] = np.linspace(1.0, 0.0, fi, dtype=np.float32)
        out[a:b] += piece * w
        weight[a:b] += w
    nz = weight > 1e-4
    out[nz] /= weight[nz]
    return write_wav_pcm(out, sr)


def _call_rvc_f0(vocal_wav: bytes, *, rvc_base: str = "http://127.0.0.1:8141") -> dict[str, Any]:
    url = f"{rvc_base.rstrip('/')}/f0"
    req = urllib.request.Request(url, data=vocal_wav, headers={"Content-Type": "audio/wav"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15.0) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="replace"))
        if d.get("ok"):
            return {
                "median_f0": float(d.get("median_f0") or 0.0),
                "p90_f0": float(d.get("p90_f0") or 0.0),
                "voiced_ratio": float(d.get("voiced_ratio") or 0.0),
                "suggested_pitch": int(d.get("suggested_pitch") or 0),
            }
    except Exception:
        pass
    return {"median_f0": 0.0, "p90_f0": 0.0, "voiced_ratio": 0.0, "suggested_pitch": 0}


def _emit_prog(on_progress: Any, pct: int, stage: str) -> None:
    if callable(on_progress):
        try:
            on_progress(max(0, min(100, int(pct))), str(stage))
        except Exception:
            pass


def _port_listening(port: int = 8143) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _ensure_roformer_daemon(runtime_py: str, worker_py: Path, port: int = 8143) -> bool:
    if _port_listening(port):
        return True
    root_dir = worker_py.resolve().parents[2]
    from .roformer_sep import _is_audio_off_flag

    if _is_audio_off_flag(str(root_dir)):
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            [runtime_py, str(worker_py), "--serve", "--port", str(port), "--root-dir", str(root_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception as exc:
        logger.debug("[sing] 拉起 Roformer 驻留服务失败: %s", exc)
        return False
    deadline = time.time() + 8.0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.time() < deadline:
        time.sleep(0.3)
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=0.6) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            continue
    return _port_listening(port)


def _call_roformer_separate(
    wav_bytes: bytes,
    *,
    sep_quality: str = "balanced",
    rvc_base: str = "http://127.0.0.1:8141",
    dereverb: bool = True,
    on_progress: Any = None,
) -> dict[str, Any] | None:
    """优先调用本地 SOTA Roformer（BS-Roformer / Kim Mel-Band + Anvuew 去混响），不可用时返回 None 回退 UVR5。"""
    from .roformer_sep import resolve_roformer_models

    info = resolve_roformer_models(sep_quality)
    if not info.get("ready"):
        return None
    worker = Path(__file__).with_name("roformer_sep.py")
    if not worker.is_file():
        return None
    q_lbl = "极致 Mel-Band" if info["quality"] == "ultra" else "均衡 BS-Roformer"
    _emit_prog(on_progress, 28, f"加载 {q_lbl} 分离人声")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryDirectory(prefix="sing_rof_") as td:
        in_p = Path(td) / "in.wav"
        voc_p = Path(td) / "vocal.wav"
        ins_p = Path(td) / "inst.wav"
        in_p.write_bytes(wav_bytes)
        daemon_ok = False
        daemon_url = os.environ.get("ROFORMER_DAEMON_URL", "http://127.0.0.1:8143").strip().rstrip("/")
        if daemon_url:
            if daemon_url.endswith(":8143"):
                _ensure_roformer_daemon(str(info["runtime"]), worker, 8143)
            try:
                payload = json.dumps({
                    "in_wav": str(in_p),
                    "out_vocal": str(voc_p),
                    "out_inst": str(ins_p),
                    "quality": str(info["quality"]),
                    "dereverb": bool(dereverb),
                }).encode("utf-8")
                dreq = urllib.request.Request(
                    f"{daemon_url}/separate",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                d_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with d_opener.open(dreq, timeout=90.0) as dresp:
                    dres = json.loads(dresp.read().decode("utf-8", errors="replace"))
                if dres.get("ok") and voc_p.is_file() and ins_p.is_file():
                    daemon_ok = True
                    _emit_prog(on_progress, 72, f"{q_lbl} 热驻留分离完成")
            except Exception:
                daemon_ok = False
        if not daemon_ok:
            cmd = [
                str(info["runtime"]),
                str(worker),
                "--in", str(in_p),
                "--out-vocal", str(voc_p),
                "--out-inst", str(ins_p),
                "--quality", str(info["quality"]),
            ]
            if not dereverb:
                cmd.append("--no-dereverb")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=flags,
            )
            t_dead = time.time() + 120.0
            try:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        s = line.strip()
                        if s.startswith("PROGRESS:"):
                            parts = s.split(":")
                            if len(parts) == 3 and parts[2].isdigit():
                                p_val = max(0, min(100, int(parts[2])))
                                if parts[1] == "vocal":
                                    _emit_prog(on_progress, 30 + int(p_val * 0.26), f"{q_lbl} 人声分离 ({p_val}%)")
                                elif parts[1] == "dereverb":
                                    _emit_prog(on_progress, 58 + int(p_val * 0.16), f"Anvuew 无损去混响 ({p_val}%)")
                        if time.time() > t_dead:
                            proc.kill()
                            return None
                rc = proc.wait(timeout=max(1.0, t_dead - time.time()))
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                return None
            if rc != 0 or not voc_p.is_file() or not ins_p.is_file():
                return None
        voc_bytes = voc_p.read_bytes()
        ins_bytes = ins_p.read_bytes()
    _emit_prog(on_progress, 76, "检测干声音高与乐句气口")
    f0_info = _call_rvc_f0(voc_bytes, rvc_base=rvc_base)
    return {
        "vocal_wav": voc_bytes,
        "inst_wav": ins_bytes,
        "median_f0": f0_info["median_f0"],
        "p90_f0": f0_info.get("p90_f0", 0.0),
        "voiced_ratio": f0_info["voiced_ratio"],
        "suggested_pitch": f0_info["suggested_pitch"],
        "sep_engine": f"roformer:{info['quality']}:{Path(info['vocal_ckpt']).stem}",
    }


def _call_rvc_separate(
    wav_bytes: bytes,
    *,
    rvc_base: str = "http://127.0.0.1:8141",
    dereverb: bool = True,
    sep_quality: str = "balanced",
    on_progress: Any = None,
) -> dict[str, Any]:
    rof = _call_roformer_separate(
        wav_bytes, sep_quality=sep_quality, rvc_base=rvc_base, dereverb=dereverb, on_progress=on_progress
    )
    if rof is not None:
        return rof
    _emit_prog(on_progress, 38, "UVR5 分离人声与伴奏")
    url = f"{rvc_base.rstrip('/')}/separate?dereverb={'1' if dereverb else '0'}"
    req = urllib.request.Request(url, data=wav_bytes, headers={"Content-Type": "audio/wav"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=75.0) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or "UVR5 分离失败"))
    return {
        "vocal_wav": base64.b64decode(data["vocal_b64"]),
        "inst_wav": base64.b64decode(data["inst_b64"]),
        "median_f0": float(data.get("median_f0") or 0.0),
        "voiced_ratio": float(data.get("voiced_ratio") or 0.0),
        "suggested_pitch": int(data.get("suggested_pitch") or 0),
        "sep_engine": "uvr5:hp5",
    }


def _call_rvc_convert(
    vocal_wav: bytes,
    *,
    pitch: int = 0,
    model: str = "",
    deesser: float = 0.08,
    rms_mix: float = 0.25,
    protect: float = 0.45,
    index_rate: float = 0.32,
    sing_mode: bool = True,
    rvc_base: str = "http://127.0.0.1:8141",
) -> bytes:
    qs = urllib.parse.urlencode({
        "pitch": str(int(pitch)),
        "model": model,
        "deesser": f"{deesser:.2f}",
        "rms_mix": f"{rms_mix:.2f}",
        "protect": f"{protect:.2f}",
        "index_rate": f"{index_rate:.2f}",
        "sing_mode": "1" if sing_mode else "0",
    })
    url = f"{rvc_base.rstrip('/')}/convert?{qs}"
    req = urllib.request.Request(url, data=vocal_wav, headers={"Content-Type": "audio/wav"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=75.0) as resp:
        return resp.read()


def _song_cache_key(query: str, sep_quality: str = "balanced") -> str:
    q = "ultra" if str(sep_quality or "").strip().lower() == "ultra" else "balanced"
    norm = re.sub(r"[\s《》「」“”\"'·\-_]+", "", (query or "").strip().lower())
    return f"v4_{q}_{hashlib.sha1(norm.encode('utf-8')).hexdigest()[:12]}"


def _prune_song_cache(cache_root: Path, max_keep: int = 25) -> None:
    if not cache_root.is_dir():
        return
    dirs = sorted((d for d in cache_root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
    for old in dirs[max_keep:]:
        shutil.rmtree(old, ignore_errors=True)


def _merge_bili_items(*lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for items in lists:
        for it in items:
            bv = str(it.get("bvid") or "")
            if not bv:
                continue
            if bv not in merged:
                merged[bv] = dict(it)
            else:
                cur = merged[bv]
                cur["music_zone"] = bool(cur.get("music_zone") or it.get("music_zone"))
                cur["play"] = max(int(cur.get("play") or 0), int(it.get("play") or 0))
                if isinstance(it.get("rank"), int) and (not isinstance(cur.get("rank"), int) or it["rank"] < cur["rank"]):
                    cur["rank"] = it["rank"]
    return list(merged.values())


def _search_bili_dual_route(query: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """智能双路由搜歌：全站热梗/切片路由 + 音乐区原版路由；仅在男原唱或未知性别时附带原唱名定向搜高清女声翻唱。"""
    q_clean = (query or "").strip()
    q_tokens = [t for t in re.split(r"[\s《》「」\-—_/·|丨]+", q_clean.lower()) if t]
    orig_all = _bili_search_raw(q_clean, limit=10, query_ctx=q_clean)
    orig_mus = _bili_search_raw(q_clean, limit=10, tids=3, query_ctx=q_clean) if len(q_tokens) <= 1 else []
    orig_items = _merge_bili_items(orig_all, orig_mus)
    if len(q_tokens) <= 1:
        probe0 = select_bili_song_candidates(q_clean, orig_items, [])
        if (not probe0) or int(probe0[0].get("duration") or 0) < 90:
            orig_items = _merge_bili_items(orig_items, _bili_search_raw(f"{q_clean} 无损", limit=8, tids=3, query_ctx=q_clean))

    # 有了 KTV 模 12 同调移调与歌唱态 F0 门控，未显式要求女声/翻唱时直接用干净原盘，省一半搜歌请求并防业余跑调翻唱
    if not any(w in q_clean.lower() for w in ("女声", "女生", "女版", "翻唱", "cover")):
        return orig_items, []

    # 若原版已明确命中女声原唱（如王心凌/杨丞琳/花泽香菜/邓紫棋/田馥甄/闻人听书）或非男歌手多词切片，跳过冗余女声搜请求
    if orig_items:
        probe = select_bili_song_candidates(q_clean, orig_items, [])
        top_p = probe[0] if probe else None
        top_low = f"{q_clean} {top_p.get('title', '') if top_p else ''} {top_p.get('author', '') if top_p else ''}".lower()
        is_fem, is_male = _detect_orig_gender(top_low)
        if is_fem or (len(q_tokens) >= 2 and not is_male):
            return orig_items, []

    # 若命中主流男原唱（如搜“十年”命中陈奕迅、搜“陈奕迅 白玫瑰”），定向在音乐区搜女声翻唱，同时补搜纯歌名女声版防漏张靓颖/许靖韵等专业翻唱
    fem_kw = f"{q_clean} 女声 翻唱"
    lead_is_male = len(q_tokens) >= 2 and all(any(m in tk for m in _MALE_ARTIST_CUES) for tk in q_tokens[:-1])
    if len(q_tokens) == 1 and orig_items:
        sample_low = " ".join(f"{it.get('title', '')} {it.get('author', '')}" for it in orig_items[:4]).lower()
        for ma in _MALE_ARTIST_CUES:
            if len(ma) >= 2 and ma not in {"男声", "男生版", "男版", "阿lok"} and ma in sample_low:
                fem_kw = f"{ma} {q_clean} 女声 翻唱"
                break

    fem_items = _bili_search_raw(fem_kw, limit=10, tids=3, query_ctx=q_clean)
    if lead_is_male:
        fem_song_only = _bili_search_raw(f"{q_tokens[-1]} 女声 翻唱", limit=8, tids=3, query_ctx=q_clean)
        fem_items = _merge_bili_items(fem_items, fem_song_only)
    if not fem_items and fem_kw != f"{q_clean} 女声 翻唱":
        fem_items = _bili_search_raw(f"{q_clean} 女声 翻唱", limit=8, tids=3, query_ctx=q_clean)
    if not fem_items:
        fem_items = _bili_search_raw(f"{q_clean} 女声 翻唱", limit=8, query_ctx=q_clean)
    return orig_items, fem_items


def _prepare_stems_from_bili(
    query: str, *, rvc_base: str, ffmpeg_bin: str, sep_quality: str = "balanced", on_progress: Any = None
) -> dict[str, Any]:
    q_tokens = [t for t in re.split(r"[\s《》「」\-—_/·|丨]+", (query or "").strip().lower()) if t]
    lrc_meta: dict[str, Any] | None = None
    lrc_chorus: tuple[float, float, list[str]] | None = None
    try:
        from .sing_lrc import search_netease_with_lrc, try_download_netease_mp3

        lrc_meta = search_netease_with_lrc(query, timeout=3.5)
        if lrc_meta and isinstance(lrc_meta.get("chorus"), tuple):
            lrc_chorus = lrc_meta["chorus"]
            # 免 VIP 官方曲目且严格匹配原唱/歌名时，才走局部解码副歌直链（避免多词特定人物/切片被截胡）
            q_norm = re.sub(r"[\s《》「」\-—_/·|丨]+", "", (query or "").strip().lower())
            ne_name_norm = re.sub(r"[\s《》「」\-—_/·|丨]+", "", str(lrc_meta.get("name") or "").strip().lower())
            name_eq_tail = bool(
                ne_name_norm
                and (
                    ne_name_norm == q_norm
                    or (q_tokens and ne_name_norm == q_tokens[-1])
                    or (len(ne_name_norm) >= 3 and q_norm.endswith(ne_name_norm))
                )
            )
            if (
                int(lrc_meta.get("fee") or 0) in {0, 8}
                and (len(q_tokens) <= 1 or bool(lrc_meta.get("all_tokens_matched")))
                and name_eq_tail
            ):
                mp3_raw = try_download_netease_mp3(int(lrc_meta["id"]), timeout=7.5)
                if mp3_raw:
                    _emit_prog(on_progress, 18, f"LRC 精准切副歌 ({lrc_meta['name'][:16]})")
                    with tempfile.TemporaryDirectory(prefix="sing_ne_") as td:
                        mp3_p = Path(td) / "song.mp3"
                        mp3_p.write_bytes(mp3_raw)
                        c_start, c_end, c_lyrics = lrc_chorus
                        ne_pad_s = max(0.0, float(c_start) - 1.5)
                        ne_pad_e = float(c_end) + 1.5
                        clip_wav = decode_file_to_wav44k(mp3_p, ffmpeg_bin=ffmpeg_bin, start_sec=ne_pad_s, end_sec=ne_pad_e)
                    ne_sep = _call_rvc_separate(
                        clip_wav, rvc_base=rvc_base, dereverb=(sep_quality == "ultra"), sep_quality=sep_quality, on_progress=on_progress
                    )
                    ne_voc, ne_ins, dur_ne = trim_to_complete_phrases(
                        ne_sep["vocal_wav"],
                        ne_sep["inst_wav"],
                        min_sec=11.0,
                        ideal_sec=max(14.0, float(c_end) - float(c_start)),
                        max_sec=25.0,
                        anchor_start_sec=max(0.0, float(c_start) - ne_pad_s),
                    )
                    return {
                        "vocal_wav": ne_voc,
                        "inst_wav": ne_ins,
                        "duration": dur_ne,
                        "title": str(lrc_meta.get("name") or query)[:48],
                        "artist": str(lrc_meta.get("artist") or ""),
                        "lyrics": list(c_lyrics or []),
                        "source": f"netease:{lrc_meta['id']}",
                        "median_f0": ne_sep["median_f0"],
                        "p90_f0": float(ne_sep.get("p90_f0") or 0.0),
                        "suggested_pitch": ne_sep["suggested_pitch"],
                        "sep_engine": str(ne_sep.get("sep_engine") or ""),
                    }
    except Exception:
        pass

    _emit_prog(on_progress, 8, f"B 站双路由搜歌匹配《{query}》")
    orig_items, fem_items = _search_bili_dual_route(query)
    cands = select_bili_song_candidates(query, orig_items, fem_items)
    if not cands:
        raise RuntimeError(f"B 站暂未搜到合适的《{query}》歌曲素材")

    chosen: dict[str, Any] | None = None
    sep_res: dict[str, Any] | None = None
    lrc_ideal_sec: float | None = None
    lrc_anchor_sec: float | None = None
    last_err = ""
    for idx, cand in enumerate(cands):
        try:
            _emit_prog(on_progress, 18, f"下载音频并定位高潮 ({cand['title'][:16]})")
            full_wav = download_bili_audio_wav44k(cand["bvid"], ffmpeg_bin=ffmpeg_bin)
            use_lrc_slice = bool(
                lrc_chorus is not None
                and abs(int(cand.get("duration") or 0) - float((lrc_meta or {}).get("duration_sec") or 0)) <= 6.0
            )
            if use_lrc_slice and lrc_chorus is not None:
                c_start, c_end, _c_lyrics = lrc_chorus
                arr_f, sr_f = read_wav_pcm(full_wav)
                total_s = arr_f.shape[0] / float(sr_f)
                pad_s = max(0.0, float(c_start) - 3.5)
                pad_e = min(total_s, float(c_end) + 3.5)
                i0 = max(0, min(arr_f.shape[0], int(pad_s * sr_f)))
                i1 = max(i0, min(arr_f.shape[0], int(pad_e * sr_f)))
                if i1 - i0 >= int(sr_f * 8.0):
                    cand_wav = write_wav_pcm(arr_f[i0:i1], sr_f)
                    lrc_ideal_sec = max(15.0, float(c_end) - float(c_start))
                    lrc_anchor_sec = max(0.0, float(c_start) - pad_s)
                else:
                    cand_wav = slice_chorus_candidate(full_wav, cand_sec=46.0)
                    lrc_ideal_sec = None
                    lrc_anchor_sec = None
            else:
                cand_wav = slice_chorus_candidate(full_wav, cand_sec=46.0)
                lrc_ideal_sec = None
                lrc_anchor_sec = None
            need_dereverb = (sep_quality == "ultra") or (cand.get("pick_kind") == "female_cover")
            cur_sep = _call_rvc_separate(
                cand_wav, rvc_base=rvc_base, dereverb=need_dereverb, sep_quality=sep_quality, on_progress=on_progress
            )
            chosen, sep_res = cand, cur_sep
            # 声学兜底：如果首个原唱实测是男声 (<205Hz)，而备选里存在女声翻唱，自动切女声翻唱素材！
            med_f0 = float(cur_sep.get("median_f0") or 0.0)
            if cand.get("pick_kind") != "female_cover" and 55.0 < med_f0 < 205.0:
                fem_alt = next((c for c in cands[idx + 1 :] if c.get("pick_kind") == "female_cover"), None)
                if fem_alt is not None:
                    try:
                        _emit_prog(on_progress, 26, "检测到男声原唱，切换女声翻唱重分离")
                        fw2 = download_bili_audio_wav44k(fem_alt["bvid"], ffmpeg_bin=ffmpeg_bin)
                        cw2 = slice_chorus_candidate(fw2, cand_sec=46.0)
                        sep2 = _call_rvc_separate(
                            cw2, rvc_base=rvc_base, dereverb=True, sep_quality=sep_quality, on_progress=on_progress
                        )
                        if float(sep2.get("median_f0") or 0.0) >= 205.0 or float(sep2.get("median_f0") or 0.0) > med_f0 + 35.0:
                            chosen, sep_res, lrc_ideal_sec, lrc_anchor_sec = fem_alt, sep2, None, None
                    except Exception:
                        pass
            break
        except Exception as exc:
            last_err = str(exc)
            continue

    if chosen is None or sep_res is None:
        raise RuntimeError(f"拉取或分离《{query}》失败: {last_err}")

    _emit_prog(on_progress, 79, "按完整乐句气口精剪高潮")
    if lrc_ideal_sec is not None:
        voc_trim, ins_trim, dur_s = trim_to_complete_phrases(
            sep_res["vocal_wav"],
            sep_res["inst_wav"],
            min_sec=12.0,
            ideal_sec=lrc_ideal_sec,
            max_sec=26.0,
            anchor_start_sec=lrc_anchor_sec,
        )
    else:
        voc_trim, ins_trim, dur_s = trim_to_complete_phrases(sep_res["vocal_wav"], sep_res["inst_wav"])
    ne_name_l = str((lrc_meta or {}).get("name") or "").strip().lower()
    bili_title_l = str(chosen.get("title") or "").lower()
    lrc_same_song = bool(
        lrc_chorus is not None
        and (bool((lrc_meta or {}).get("all_tokens_matched")) or (ne_name_l and ne_name_l in bili_title_l))
    )
    return {
        "vocal_wav": voc_trim,
        "inst_wav": ins_trim,
        "duration": dur_s,
        "title": chosen["title"][:48],
        "artist": str((lrc_meta or {}).get("artist") or chosen.get("author") or ""),
        "lyrics": list(lrc_chorus[2]) if (lrc_same_song and lrc_chorus) else [],
        "source": f"bili:{chosen['bvid']}:{chosen.get('pick_kind', 'original')}",
        "median_f0": sep_res["median_f0"],
        "p90_f0": float(sep_res.get("p90_f0") or 0.0),
        "suggested_pitch": sep_res["suggested_pitch"],
        "sep_engine": str(sep_res.get("sep_engine") or ""),
    }


def sing_song_sync(
    root: Path,
    *,
    query: str = "",
    rvc_model: str = "",
    pitch: int | None = None,
    rvc_base: str = "http://127.0.0.1:8141",
    ffmpeg_bin: str = "",
    sep_quality: str = "balanced",
    on_progress: Any = None,
    mix_mode: str = "clear_bubble",
    timbre_label: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """端到端翻唱入口：缓存/本地库/B站女声优先 → Roformer/UVR5分离 → 完整乐句高潮 → RVC 换声 → 清晰度混音。"""
    q = (query or "").strip()
    sq = "ultra" if str(sep_quality or "").strip().lower() == "ultra" else "balanced"
    cache_root = root / "data" / "song_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    local_p: Path | None = None
    if not q:
        local_p = find_local_song(root, "")
        if local_p is not None:
            q = local_p.stem
        else:
            cached = [d for d in cache_root.iterdir() if d.is_dir() and d.name.startswith("v4_") and (d / "meta.json").is_file()]
            if cached and random.random() < 0.45:
                try:
                    q = str(json.loads((random.choice(cached) / "meta.json").read_text(encoding="utf-8")).get("query") or "")
                except Exception:
                    q = ""
            if not q:
                q = random.choice(_STARTER_SONGS)
    else:
        local_p = find_local_song(root, q)

    cdir = cache_root / _song_cache_key(q, sq)
    stems: dict[str, Any] | None = None
    if (cdir / "vocal.wav").is_file() and (cdir / "inst.wav").is_file() and (cdir / "meta.json").is_file():
        try:
            meta_c = json.loads((cdir / "meta.json").read_text(encoding="utf-8"))
            cached_title = str(meta_c.get("title") or q)
            # 若历史缓存命中了后续拉黑的回响/坏源（如百万豪装录音棚），自动作废重拉干净原盘
            if _is_bad_song_entry(cached_title.lower(), q.lower()):
                stems = None
            else:
                stems = {
                    "vocal_wav": (cdir / "vocal.wav").read_bytes(),
                    "inst_wav": (cdir / "inst.wav").read_bytes(),
                    "duration": float(meta_c.get("duration") or 24.0),
                    "title": cached_title,
                    "artist": str(meta_c.get("artist") or ""),
                    "lyrics": list(meta_c.get("lyrics") or []),
                    "source": str(meta_c.get("source") or "cache"),
                    "median_f0": float(meta_c.get("median_f0") or 0.0),
                    "p90_f0": float(meta_c.get("p90_f0") or 0.0),
                    "suggested_pitch": int(meta_c.get("suggested_pitch") or 0),
                    "sep_engine": str(meta_c.get("sep_engine") or ""),
                    "cached": True,
                }
                os.utime(cdir, None)
                _emit_prog(on_progress, 45, f"命中分离缓存《{stems['title'][:16]}》")
        except Exception:
            stems = None

    if stems is None and local_p is not None:
        voc_p = local_p.with_name(f"{local_p.stem}_vocal.wav")
        ins_p = local_p.with_name(f"{local_p.stem}_inst.wav")
        if voc_p.is_file() and ins_p.is_file():
            _emit_prog(on_progress, 45, f"读取本地干声《{local_p.stem}》")
            voc_t, ins_t, dur_s = trim_to_complete_phrases(voc_p.read_bytes(), ins_p.read_bytes())
            stems = {"vocal_wav": voc_t, "inst_wav": ins_t, "duration": dur_s, "title": local_p.stem, "source": "local_stems", "median_f0": 0.0, "suggested_pitch": 0, "sep_engine": "local_stems"}
        else:
            _emit_prog(on_progress, 16, f"解码本地曲目《{local_p.stem}》")
            full_w = decode_file_to_wav44k(local_p, ffmpeg_bin=ffmpeg_bin)
            cand_w = slice_chorus_candidate(full_w, cand_sec=46.0)
            sep = _call_rvc_separate(cand_w, rvc_base=rvc_base, dereverb=True, sep_quality=sq, on_progress=on_progress)
            voc_t, ins_t, dur_s = trim_to_complete_phrases(sep["vocal_wav"], sep["inst_wav"])
            stems = {"vocal_wav": voc_t, "inst_wav": ins_t, "duration": dur_s, "title": local_p.stem, "source": f"local:{local_p.name}", "median_f0": sep["median_f0"], "suggested_pitch": sep["suggested_pitch"], "sep_engine": str(sep.get("sep_engine") or "")}

    if stems is None:
        stems = _prepare_stems_from_bili(q, rvc_base=rvc_base, ffmpeg_bin=ffmpeg_bin, sep_quality=sq, on_progress=on_progress)

    med_f0 = float(stems.get("median_f0") or 0.0)
    p90_f0 = float(stems.get("p90_f0") or 0.0)
    if med_f0 <= 0.0 or p90_f0 <= 0.0:
        f0_fix = _call_rvc_f0(stems["vocal_wav"], rvc_base=rvc_base)
        if med_f0 <= 0.0:
            med_f0 = float(f0_fix.get("median_f0") or 0.0)
            stems["median_f0"] = med_f0
        if p90_f0 <= 0.0:
            p90_f0 = float(f0_fix.get("p90_f0") or 0.0)
            stems["p90_f0"] = p90_f0

    if not stems.get("cached"):
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "vocal.wav").write_bytes(stems["vocal_wav"])
        (cdir / "inst.wav").write_bytes(stems["inst_wav"])
        (cdir / "meta.json").write_text(
            json.dumps({
                "query": q, "title": stems["title"], "artist": str(stems.get("artist") or ""),
                "lyrics": list(stems.get("lyrics") or []), "source": stems["source"],
                "duration": stems["duration"], "median_f0": stems["median_f0"],
                "p90_f0": float(stems.get("p90_f0") or 0.0),
                "suggested_pitch": stems["suggested_pitch"],
                "sep_quality": sq, "sep_engine": stems.get("sep_engine", ""),
                "ts": time.time(),
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _prune_song_cache(cache_root, max_keep=25)

    is_male_timbre = bool(rvc_model and (Path(r"F:\rvc\RVC模型库\06_男声") / f"{rvc_model}.pth").is_file())
    title_low_s = str(stems.get("title") or "").lower()
    has_duet_cue = bool(
        re.search(r"(?:合唱|对唱|duet|feat\.?|ft\.?)", f"{q} {title_low_s}", re.IGNORECASE)
        or ("/" in str(stems.get("artist") or ""))
    )
    maybe_duet = (
        pitch is None
        and (
            has_duet_cue
            or (med_f0 > 62.0 and p90_f0 > 380.0 and p90_f0 / med_f0 >= 2.15)
        )
    )
    duet_segs: list[tuple[int, int, int]] | None = None
    if maybe_duet:
        try:
            phrases = split_vocal_phrases_for_duet(stems["vocal_wav"])
            duet_segs = detect_duet_phrase_pitches(
                stems["vocal_wav"],
                phrases,
                rvc_base=rvc_base,
                is_male_timbre=is_male_timbre,
                strict_acoustic=(not has_duet_cue),
            )
        except Exception:
            duet_segs = None

    if duet_segs:
        use_pitch, inst_shift = 0, 0
        _emit_prog(on_progress, 84, f"男女对唱按乐句分段 RVC ({len(duet_segs)} 段整八度)")
        rvc_voc = convert_duet_vocal_segmented(
            stems["vocal_wav"], duet_segs, model=rvc_model, rvc_base=rvc_base
        )
    else:
        use_pitch, inst_shift = plan_sing_pitch_shift(
            med_f0, p90_f0, explicit_pitch=pitch, is_male_timbre=is_male_timbre
        )
        stage_lbl = f"RVC 声线转换 ({use_pitch:+d} key" + (f", 伴奏同步 {inst_shift:+d})" if inst_shift else ")")
        _emit_prog(on_progress, 84, stage_lbl)
        rvc_voc = _call_rvc_convert(
            stems["vocal_wav"],
            pitch=use_pitch,
            model=rvc_model,
            deesser=0.22,
            rms_mix=0.38,
            protect=(0.20 if abs(use_pitch) >= 5 else 0.28),
            index_rate=0.32,
            sing_mode=True,
            rvc_base=rvc_base,
        )
    inst_for_mix = (
        shift_inst_wav_semitones(stems["inst_wav"], inst_shift, ffmpeg_bin=ffmpeg_bin)
        if inst_shift != 0
        else stems["inst_wav"]
    )
    mm = str(mix_mode or "clear_bubble").strip().lower()
    if mm not in {"clear_bubble", "acappella", "vinyl_mp4"}:
        mm = "clear_bubble"
    out_fmt = "wav"
    out_bytes = b""
    preview_wav: bytes | None = None
    if mm == "vinyl_mp4":
        _emit_prog(on_progress, 94, "立体声混音与渲染黑胶歌词 MV")
        from .sing_lrc import render_sing_vinyl_mp4

        studio_wav = mix_singing_studio_wav(rvc_voc, inst_for_mix)
        mp4_b = render_sing_vinyl_mp4(
            studio_wav,
            title=str(stems["title"]),
            artist=str(stems.get("artist") or ""),
            timbre=timbre_label or rvc_model or "氢基米",
            lyrics=list(stems.get("lyrics") or []),
            ffmpeg_bin=ffmpeg_bin or find_ffmpeg(),
        )
        if mp4_b:
            out_bytes = mp4_b
            out_fmt = "mp4"
            preview_wav = studio_wav
    if not out_bytes:
        _emit_prog(on_progress, 94, "抗微信降噪 EQ 混音与响度对齐")
        out_bytes = mix_singing_wav(
            rvc_voc,
            inst_for_mix,
            orig_vocal_wav=stems["vocal_wav"],
            mode=("acappella" if mm == "acappella" else "clear_bubble"),
        )
        out_fmt = "wav"
    out_meta = {
        "query": q,
        "title": stems["title"],
        "artist": str(stems.get("artist") or ""),
        "lyrics": list(stems.get("lyrics") or []),
        "source": stems["source"],
        "duration": stems["duration"],
        "pitch": use_pitch,
        "inst_shift": inst_shift,
        "median_f0": stems["median_f0"],
        "rvc_model": rvc_model,
        "sep_quality": sq,
        "sep_engine": stems.get("sep_engine", ""),
        "cached": bool(stems.get("cached")),
        "format": out_fmt,
        "mix_mode": mm,
    }
    if preview_wav is not None:
        out_meta["preview_wav"] = preview_wav
    return out_bytes, out_meta
