"""多模态增强工具：动图 2x2 关键帧拼图、表情原图下载、合并转发展开、短视频 3x2 故事板、文档正文提取。"""
from __future__ import annotations

import html
import logging
import re
import shutil
import subprocess
import tempfile
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .link_preview import _is_public_url

logger = logging.getLogger(__name__)

_EMOJI_CDN_RE = re.compile(r'\bcdnurl\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_TEXT_FILE_EXTS = {
    ".txt", ".md", ".log", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".h", ".go", ".rs",
    ".ps1", ".bat", ".sh", ".sql", ".html", ".css", ".xml",
}


def extract_emoji_cdn_url(xml_text: str) -> str:
    """从微信表情包 XML (<emoji cdnurl="...">) 提取原始高清动图/静图直链。"""
    raw = xml_text or ""
    if "cdnurl" not in raw.lower():
        return ""
    m = _EMOJI_CDN_RE.search(raw)
    if not m:
        return ""
    url = html.unescape(m.group(1)).strip()
    return url if (url.startswith(("http://", "https://")) and _is_public_url(url)) else ""


def _sniff_image_ext(data: bytes) -> str:
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def download_emoji_sync(cdn_url: str, save_dir: Path, timeout: float = 5.0) -> Path | None:
    """后台下载微信动态表情包原图（免 UI 截图，保留全部动画帧）。"""
    if not cdn_url or not _is_public_url(cdn_url):
        return None
    req = urllib.request.Request(
        cdn_url,
        headers={"User-Agent": "MicroMessenger Client"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(6 * 1024 * 1024 + 1)
    except Exception as exc:
        logger.debug("[media] 下载表情原图失败: %s", exc)
        return None
    if not raw or len(raw) > 6 * 1024 * 1024:
        return None
    ext = _sniff_image_ext(raw)
    if not ext:
        return None
    save_dir.mkdir(parents=True, exist_ok=True)
    out = save_dir / f"emo_{uuid.uuid4().hex[:10]}{ext}"
    out.write_bytes(raw)
    return out


def _compose_grid_image(frames: list, cols: int, rows: int, out_path: Path, tile_w: int = 360) -> Path | None:
    if not frames:
        return None
    from PIL import Image, ImageDraw, ImageFont

    first = frames[0].convert("RGB")
    ratio = first.height / max(1, first.width)
    tile_h = max(140, min(420, int(tile_w * ratio)))
    gap = 6
    canvas_w = cols * tile_w + (cols + 1) * gap
    canvas_h = rows * tile_h + (rows + 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 20, 32))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 20)
    except Exception:
        font = ImageFont.load_default()

    for idx, frame in enumerate(frames[: cols * rows]):
        r, c = divmod(idx, cols)
        x0 = gap + c * (tile_w + gap)
        y0 = gap + r * (tile_h + gap)
        im = frame.convert("RGB")
        im.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
        ox = x0 + (tile_w - im.width) // 2
        oy = y0 + (tile_h - im.height) // 2
        canvas.paste(im, (ox, oy))
        badge = str(idx + 1)
        draw.rounded_rectangle((x0 + 6, y0 + 6, x0 + 34, y0 + 32), radius=6, fill=(15, 18, 36))
        draw.text((x0 + 14, y0 + 8), badge, fill=(255, 255, 255), font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=88)
    return out_path


def make_animated_storyboard(img_path: Path, out_dir: Path, grid: tuple[int, int] = (2, 2)) -> Path | None:
    """若图片为多帧 GIF/WebP 动图，抽取关键帧拼成带序号的 2x2 连环画；静图返回 None。"""
    if not img_path or not img_path.is_file():
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(img_path) as im:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames <= 1:
                return None
            cols, rows = grid
            need = max(2, cols * rows)
            indices = [min(n_frames - 1, int(round(i * (n_frames - 1) / max(1, need - 1)))) for i in range(need)]
            frames = []
            for fi in indices:
                im.seek(fi)
                frames.append(im.convert("RGBA").copy())
    except Exception as exc:
        logger.debug("[media] 解析动图帧失败 (%s): %s", img_path.name, exc)
        return None
    out_p = out_dir / f"anim_{img_path.stem}_{uuid.uuid4().hex[:6]}.jpg"
    return _compose_grid_image(frames, cols, rows, out_p, tile_w=340)


_DATA_ITEM_RE = re.compile(r"<dataitem\b([^>]*)>(.*?)</dataitem>", re.DOTALL | re.IGNORECASE)
_DATATYPE_MAP = {
    "2": "[图片]",
    "3": "[语音]",
    "4": "[视频]",
    "5": "[链接]",
    "6": "[位置]",
    "7": "[音乐]",
    "8": "[文件]",
    "17": "[嵌套聊天记录]",
    "19": "[合并聊天记录]",
}


def _inner_tag(xml_s: str, tag: str) -> str:
    m = re.search(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", xml_s, re.DOTALL | re.IGNORECASE)
    if not m:
        return ""
    val = m.group(1).strip()
    if val.startswith("<![CDATA[") and val.endswith("]]>"):
        val = val[9:-3]
    return html.unescape(val).strip()


def parse_merged_chat_record(xml_text: str, max_items: int = 18) -> str:
    """展开微信合并转发的聊天记录 (<recorditem> / <recordinfo>) 为干净的多行对话摘录。"""
    raw = xml_text or ""
    low = raw.lower()
    if "<recorditem" not in low and "<recordinfo" not in low:
        return ""
    rec_inner = _inner_tag(raw, "recorditem") or raw
    # 微信会把 <recordinfo> 二次 HTML 转义嵌套在 <recorditem> 里
    if "&lt;" in rec_inner:
        rec_inner = html.unescape(rec_inner)
    title = _inner_tag(rec_inner, "title") or _inner_tag(raw, "title") or "合并转发的聊天记录"
    lines: list[str] = []
    for attrs, body in _DATA_ITEM_RE.findall(rec_inner):
        if len(lines) >= max_items:
            break
        m_dt = re.search(r'datatype\s*=\s*["\'](\d+)["\']', attrs, re.IGNORECASE)
        dtype = m_dt.group(1) if m_dt else "1"
        who = _inner_tag(body, "sourcename") or "群友"
        desc = re.sub(r"\s+", " ", _inner_tag(body, "datadesc")).strip()
        if not desc:
            t_title = _inner_tag(body, "datatitle")
            desc = f"{_DATATYPE_MAP.get(dtype, '[消息]')} {t_title}".strip()
        elif dtype != "1" and dtype in _DATATYPE_MAP and _DATATYPE_MAP[dtype] not in desc:
            desc = f"{_DATATYPE_MAP[dtype]} {desc}"
        if desc:
            lines.append(f"- {who}: {desc[:120]}")
    if not lines:
        return ""
    header = f"[合并转发聊天记录: {title[:60]}（共提取 {len(lines)} 条）]"
    return header + "\n" + "\n".join(lines)


def _locate_ffmpeg(ffmpeg_bin: str = "") -> str:
    if ffmpeg_bin and Path(ffmpeg_bin).exists():
        return ffmpeg_bin
    found = shutil.which("ffmpeg")
    if found:
        return found
    cand = Path(r"C:\Users\74005\ffmpeg\bin\ffmpeg.exe")
    return str(cand) if cand.exists() else ""


def _probe_video_duration(video_path: Path, ffmpeg_path: str) -> float:
    ffprobe = str(Path(ffmpeg_path).with_name("ffprobe.exe" if ffmpeg_path.lower().endswith(".exe") else "ffprobe"))
    if not Path(ffprobe).exists():
        ffprobe = shutil.which("ffprobe") or ""
    if ffprobe:
        try:
            p = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                capture_output=True, text=True, timeout=5, check=False,
            )
            val = float((p.stdout or "").strip() or 0.0)
            if val > 0:
                return val
        except Exception:
            pass
    return 0.0


def make_video_storyboard(
    video_path: Path,
    out_dir: Path,
    *,
    ffmpeg_bin: str = "",
    cols: int = 3,
    rows: int = 2,
) -> Path | None:
    """用 ffmpeg 从短视频均匀抽 6 帧拼成带序号的 3x2 故事板 JPEG。"""
    if not video_path or not video_path.is_file():
        return None
    ffmpeg = _locate_ffmpeg(ffmpeg_bin)
    if not ffmpeg:
        return None
    need = cols * rows
    dur = _probe_video_duration(video_path, ffmpeg)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_p = out_dir / f"vid_{video_path.stem}_{uuid.uuid4().hex[:6]}.jpg"

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        if dur >= 1.2:
            step = dur / (need + 1)
            for idx in range(need):
                ts = max(0.1, step * (idx + 1))
                fp = td_path / f"f_{idx + 1:02d}.jpg"
                subprocess.run(
                    [ffmpeg, "-y", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", "-q:v", "3", str(fp)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
                )
        else:
            subprocess.run(
                [ffmpeg, "-y", "-i", str(video_path), "-vf", "fps=2,scale=420:-1", "-frames:v", str(need), str(td_path / "f_%02d.jpg")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False,
            )
        frame_files = sorted(td_path.glob("f_*.jpg"))
        if not frame_files:
            return None
        try:
            from PIL import Image

            imgs = [Image.open(fp).convert("RGB") for fp in frame_files[:need]]
            return _compose_grid_image(imgs, cols, rows, out_p, tile_w=340)
        except Exception:
            # 兜底：若无 Pillow，直接返回中间关键帧
            shutil.copy2(frame_files[len(frame_files) // 2], out_p)
            return out_p


def extract_file_text(file_path: Path, max_chars: int = 2200) -> str:
    """读取群友发送的常见文档/代码/日志/DOCX/PDF 正文摘要，供模型阅读总结。"""
    if not file_path or not file_path.is_file():
        return ""
    sz = file_path.stat().st_size
    if sz <= 0 or sz > 15 * 1024 * 1024:
        return ""
    ext = file_path.suffix.lower()
    kb = f"{sz / 1024:.1f}KB"
    body = ""
    try:
        if ext in _TEXT_FILE_EXTS:
            raw = file_path.read_bytes()[:65536]
            try:
                body = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                body = raw.decode("gb18030", errors="replace")
        elif ext == ".docx":
            with zipfile.ZipFile(file_path, "r") as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            paras = ["".join(t.text or "" for t in p.iter() if t.tag.endswith("}t")) for p in root.iter() if p.tag.endswith("}p")]
            body = "\n".join(p.strip() for p in paras if p.strip())
        elif ext == ".pdf":
            pages_txt: list[str] = []
            try:
                from pypdf import PdfReader  # type: ignore

                for pg in PdfReader(str(file_path)).pages[:5]:
                    t = (pg.extract_text() or "").strip()
                    if t:
                        pages_txt.append(t)
            except ImportError:
                try:
                    import fitz  # type: ignore

                    with fitz.open(str(file_path)) as doc:
                        for i in range(min(5, len(doc))):
                            t = (doc[i].get_text() or "").strip()
                            if t:
                                pages_txt.append(t)
                except ImportError:
                    return f"[收到 PDF 文件: {file_path.name} ({kb})，虚拟机暂未安装 pypdf 无法解析正文]"
            body = "\n".join(pages_txt)
        else:
            return f"[收到文件: {file_path.name} ({kb})]"
    except Exception as exc:
        logger.debug("[media] 读取文件正文失败 (%s): %s", file_path.name, exc)
        return f"[收到文件: {file_path.name} ({kb})]"
    clean = re.sub(r"\n{3,}", "\n\n", body.strip())
    if not clean:
        return f"[收到文件: {file_path.name} ({kb})，正文为空]"
    clipped = clean[:max_chars] + ("…(已截断)" if len(clean) > max_chars else "")
    return f"[收到文件内容: {file_path.name} ({kb})]\n{clipped}"
