"""LRC 歌词时间轴副歌定位、音乐平台标准元数据检索与黑胶歌词小视频渲染。"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_NETEASE_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://music.163.com/",
    "Content-Type": "application/x-www-form-urlencoded",
}
_LRC_TS_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")
_META_LINE_RE = re.compile(
    r"^(?:作词|作曲|编曲|制作人|混音|母带|和声|吉他|贝斯|鼓|弦乐|录音|统筹|出品|监制|发行|演唱|原唱|"
    r"词|曲|op|sp|lyricist|composer|arranger|producer)\s*[:：/]",
    re.IGNORECASE,
)
_NOISE_TITLE_WORDS = ("伴奏", "纯音乐", "instrumental", "karaoke", "off vocal", "dj版", "dj", "串烧")


def _music_opener() -> urllib.request.OpenerDirector:
    proxy = (os.environ.get("MUSIC_PROXY") or "").strip()
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _norm_lyric_text(s: str) -> str:
    s = re.sub(r"[（(【\[].*?[）)】\]]", "", s or "")
    s = re.sub(r"[^\u4e00-\u9fffa-zA-Z0-9]+", "", s).lower()
    return s


def _bigram_sim(a: str, b: str) -> float:
    na, nb = _norm_lyric_text(a), _norm_lyric_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) < 3 or len(nb) < 3:
        return 0.0
    sa = {na[i : i + 2] for i in range(len(na) - 1)}
    sb = {nb[i : i + 2] for i in range(len(nb) - 1)}
    union = len(sa | sb)
    return len(sa & sb) / float(union) if union else 0.0


def parse_lrc_lines(lrc_text: str) -> list[tuple[float, str]]:
    """解析 LRC 歌词（兼容一行多时间戳 [00:21.10][01:38.50]），按时间升序返回 [(sec, text), ...]。"""
    entries: list[tuple[float, str]] = []
    for raw_line in (lrc_text or "").splitlines():
        matches = list(_LRC_TS_RE.finditer(raw_line))
        if not matches:
            continue
        body = _LRC_TS_RE.sub("", raw_line).strip()
        if not body or _META_LINE_RE.search(body):
            continue
        if len(_norm_lyric_text(body)) < 2:
            continue
        for m in matches:
            mm = int(m.group(1))
            ss = int(m.group(2))
            frac_s = m.group(3) or "0"
            frac = int(frac_s) / (1000.0 if len(frac_s) == 3 else (100.0 if len(frac_s) == 2 else 10.0))
            entries.append((mm * 60.0 + ss + frac, body))
    entries.sort(key=lambda x: x[0])
    dedup: list[tuple[float, str]] = []
    for ts, txt in entries:
        if dedup and abs(ts - dedup[-1][0]) < 0.15 and txt == dedup[-1][1]:
            continue
        dedup.append((ts, txt))
    return dedup


def locate_chorus_from_lrc(
    lrc_text: str,
    total_dur_sec: float = 0.0,
    *,
    min_clip_sec: float = 14.5,
    ideal_clip_sec: float = 18.5,
    max_clip_sec: float = 22.5,
) -> tuple[float, float, list[str]] | None:
    """利用流行歌副歌歌词跨段重复特性定位第一段完整副歌起止秒数与歌词列表。"""
    lines = parse_lrc_lines(lrc_text)
    if len(lines) < 6:
        return None
    est_dur = float(total_dur_sec) if total_dur_sec > 20.0 else (lines[-1][0] + 8.0)
    n = len(lines)
    line_ends: list[float] = []
    for i in range(n):
        if i + 1 < n:
            nxt = max(lines[i][0] + 0.8, lines[i + 1][0] - 0.12)
            line_ends.append(min(nxt, lines[i][0] + 5.5))
        else:
            line_ends.append(min(est_dur, lines[i][0] + 4.5))

    min_start = min(max(10.0, est_dur * 0.12), max(0.0, est_dur - max_clip_sec - 4.0))
    best_idx = -1
    best_score = -1.0

    for i in range(n - 2):
        ts_i = lines[i][0]
        if ts_i < min_start or ts_i > est_dur - min_clip_sec:
            continue
        repeats = 0
        for j in range(i + 3, n - 1):
            if abs(lines[j][0] - ts_i) < 18.0:
                continue
            if _bigram_sim(lines[i][1], lines[j][1]) >= 0.72 and _bigram_sim(lines[i + 1][1], lines[j + 1][1]) >= 0.65:
                repeats += 1
        if repeats > 0:
            prev_also_rep = False
            if i > 0 and (ts_i - line_ends[i - 1]) < 1.2:
                for j in range(i + 2, n):
                    if abs(lines[j][0] - lines[i - 1][0]) >= 18.0 and _bigram_sim(lines[i - 1][1], lines[j][1]) >= 0.72:
                        prev_also_rep = True
                        break
            if prev_also_rep:
                continue
            pos_ratio = ts_i / max(1.0, est_dur)
            pos_bonus = 2.0 if 0.18 <= pos_ratio <= 0.55 else 0.5
            sc = repeats * 4.0 + pos_bonus - pos_ratio * 0.8
            if sc > best_score:
                best_score = sc
                best_idx = i

    if best_idx < 0:
        for i in range(n - 3):
            ts_i = lines[i][0]
            if not (est_dur * 0.20 <= ts_i <= est_dur * 0.65):
                continue
            span = line_ends[min(n - 1, i + 3)] - ts_i
            if 10.0 <= span <= max_clip_sec:
                best_idx = i
                break
    if best_idx < 0:
        return None

    picked_lyrics: list[str] = []
    start_ts = lines[best_idx][0]
    end_ts = line_ends[best_idx]
    for k in range(best_idx, min(n, best_idx + 9)):
        cur_start = lines[k][0]
        cur_end = line_ends[k]
        if k > best_idx:
            gap = cur_start - end_ts
            if gap >= 3.8 and (end_ts - start_ts) >= 11.0:
                break
            if (cur_end - start_ts) > max_clip_sec and (end_ts - start_ts) >= 11.5:
                break
        picked_lyrics.append(lines[k][1])
        end_ts = cur_end
        if (end_ts - start_ts) >= ideal_clip_sec and len(picked_lyrics) >= 4:
            break

    if (end_ts - start_ts) < 9.5 or len(picked_lyrics) < 2:
        return None
    clip_start = max(0.0, start_ts - 0.35)
    last_k = best_idx + len(picked_lyrics) - 1
    clip_end = min(est_dur, lines[last_k + 1][0] - 0.08 if last_k + 1 < n else end_ts + 0.35)
    return round(clip_start, 2), round(clip_end, 2), picked_lyrics[:6]


def search_netease_with_lrc(query: str, *, timeout: float = 3.8) -> dict[str, Any] | None:
    """检索网易云标准曲目元数据与公开 LRC 歌词，并探测是否有免 VIP 音频直链。"""
    import json

    q = (query or "").strip()
    if not q:
        return None
    q_low = q.lower()
    opener = _music_opener()
    body = urllib.parse.urlencode({"s": q, "type": 1, "offset": 0, "total": "true", "limit": 8}).encode("utf-8")
    songs: list[dict[str, Any]] = []
    for api_url in ("https://music.163.com/api/cloudsearch/pc", "http://music.163.com/api/search/get/web"):
        try:
            req = urllib.request.Request(api_url, data=body, headers=_NETEASE_HEADERS, method="POST")
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
            songs = ((data.get("result") or {}).get("songs")) or []
            if songs:
                break
        except Exception as exc:
            logger.debug("[sing/lrc] 网易云搜索跳过 (%s): %s", api_url, exc)
    if not songs:
        return None

    chosen: dict[str, Any] | None = None
    best_sc = -1e9
    q_tokens = [t for t in re.split(r"[\s《》「」\-—_/·|丨]+", q_low) if t]
    for idx, s in enumerate(songs):
        if not isinstance(s, dict) or not s.get("id"):
            continue
        name = str(s.get("name") or "").strip()
        ar_list = s.get("ar") or s.get("artists") or []
        artist = "/".join(str(a.get("name") or "").strip() for a in ar_list[:2] if isinstance(a, dict) and a.get("name"))
        dur_ms = int(s.get("dt") or s.get("duration") or 0)
        dur_s = dur_ms / 1000.0
        if dur_s < 45.0 or dur_s > 420.0:
            continue
        hay = f"{name} {artist}".lower()
        if any(bad in hay and bad not in q_low for bad in _NOISE_TITLE_WORDS):
            continue
        sc_pen = -5.0 if (("live" in hay or "现场" in hay) and not ("live" in q_low or "现场" in q_low)) else 0.0
        hits = sum(1 for tk in q_tokens if tk in hay)
        fee = int(s.get("fee") or 0)
        free_bonus = 0.4 if fee in {0, 8} else 0.0
        sc = (8 - idx) * 1.5 + hits * 4.0 + free_bonus + sc_pen
        if q_tokens and q_tokens[-1] == name.lower():
            sc += 5.0
        if sc > best_sc:
            best_sc = sc
            chosen = {
                "id": int(s["id"]),
                "name": name,
                "artist": artist,
                "duration_sec": round(dur_s, 2),
                "fee": fee,
                "all_tokens_matched": bool(q_tokens and all(tk in hay for tk in q_tokens)),
            }

    if chosen is None:
        return None

    lrc_text = ""
    try:
        lreq = urllib.request.Request(
            f"https://music.163.com/api/song/lyric?os=pc&id={chosen['id']}&lv=-1&kv=-1&tv=-1",
            headers={"User-Agent": _UA, "Referer": "https://music.163.com/"},
        )
        with opener.open(lreq, timeout=timeout) as lresp:
            ldata = json.loads(lresp.read(262144).decode("utf-8", errors="replace"))
        lrc_text = str(((ldata.get("lrc") or {}).get("lyric")) or "")
    except Exception as exc:
        logger.debug("[sing/lrc] 拉取 LRC 失败 (id=%s): %s", chosen["id"], exc)

    chorus = locate_chorus_from_lrc(lrc_text, chosen["duration_sec"]) if lrc_text else None
    chosen["lrc"] = lrc_text
    chosen["chorus"] = chorus
    return chosen


def try_download_netease_mp3(song_id: int, *, timeout: float = 8.0) -> bytes | None:
    """尝试直下非 VIP 网易云官方音频流；若重定向至 /404 或试听残片则立即返回 None 交由 B 站原盘兜底。"""
    if not song_id:
        return None
    opener = _music_opener()
    url = f"https://music.163.com/song/media/outer/url?id={int(song_id)}.mp3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": "https://music.163.com/"})
        with opener.open(req, timeout=timeout) as resp:
            final_u = (resp.geturl() or "").lower()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if final_u.endswith("/404") or "text/html" in ctype:
                return None
            raw = resp.read(16 * 1024 * 1024)
        if len(raw) < 96 * 1024:
            return None
        return raw
    except Exception:
        return None


_FONTS = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
)


def _load_font(size: int) -> Any:
    from PIL import ImageFont

    for fp in _FONTS:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def render_sing_vinyl_mp4(
    stereo_wav: bytes,
    *,
    title: str,
    artist: str = "",
    timbre: str = "氢基米",
    lyrics: list[str] | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> bytes | None:
    """将满血立体声翻唱 WAV + 黑胶副歌歌词卡合成为轻量高音质 MP4（720x420 偶数分辨率，192kbps AAC）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    w, h = 720, 420
    img = Image.new("RGB", (w, h), (15, 17, 32))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((14, 14, w - 14, h - 14), radius=20, fill=(23, 25, 46), outline=(88, 80, 145), width=2)

    cx, cy = 138, 210
    draw.ellipse((cx - 92, cy - 92, cx + 92, cy + 92), fill=(12, 13, 20), outline=(124, 108, 255), width=3)
    for r_ring in (74, 58, 42):
        draw.ellipse((cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring), outline=(42, 45, 68), width=1)
    draw.ellipse((cx - 28, cy - 28, cx + 28, cy + 28), fill=(167, 139, 250))
    draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=(15, 17, 32))

    f_title = _load_font(28)
    f_sub = _load_font(18)
    f_lyr = _load_font(20)
    f_tag = _load_font(15)

    clean_t = (title or "精选副歌").strip()[:22]
    sub_t = f"{artist} · 声线：{timbre or '氢基米'}" if artist else f"翻唱声线：{timbre or '氢基米'}"
    draw.text((262, 42), clean_t, font=f_title, fill=(248, 250, 255))
    draw.text((262, 82), sub_t[:32], font=f_sub, fill=(165, 180, 252))
    draw.line((262, 118, w - 38, 118), fill=(52, 58, 92), width=1)

    lyr_lines = [str(x).strip()[:24] for x in (lyrics or []) if str(x).strip()][:5]
    if not lyr_lines:
        lyr_lines = ["♪ 氢基米高潮翻唱纯享版 ♪", "立体声原盘伴奏 · 无损人声混音"]
    y = 138
    for idx, ln in enumerate(lyr_lines):
        col = (244, 244, 255) if idx == 0 else (182, 192, 226)
        draw.text((262, y), ln, font=f_lyr, fill=col)
        y += 40

    draw.text((262, h - 46), "Hydrogen Vocal Studio · 44.1kHz Stereo", font=f_tag, fill=(112, 122, 162))

    import io
    import wave

    dur_sec = 0.0
    try:
        with wave.open(io.BytesIO(stereo_wav), "rb") as wf:
            fr = wf.getframerate()
            if fr > 0:
                dur_sec = max(1.0, wf.getnframes() / float(fr))
    except Exception:
        dur_sec = 0.0

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryDirectory(prefix="sing_mp4_") as td:
        td_p = Path(td)
        card_p = td_p / "card.png"
        wav_p = td_p / "mix.wav"
        mp4_p = td_p / "out.mp4"
        img.save(card_p, format="PNG")
        wav_p.write_bytes(stereo_wav)
        t_args = ["-t", f"{dur_sec:.2f}"] if dur_sec > 0.0 else []
        for vcodec in (
            ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-crf", "25"],
            ["-c:v", "mpeg4", "-q:v", "5"],
        ):
            cmd = [
                ffmpeg_bin, "-y",
                "-loop", "1", "-framerate", "2", "-i", str(card_p),
                "-i", str(wav_p),
                *vcodec,
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                "-shortest", *t_args, "-movflags", "+faststart",
                str(mp4_p),
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=25, check=False, creationflags=flags)
            if proc.returncode == 0 and mp4_p.is_file() and mp4_p.stat().st_size > 8192:
                return mp4_p.read_bytes()
    return None
