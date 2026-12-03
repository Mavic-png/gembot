from __future__ import annotations

import uuid
from pathlib import Path

_FONT_CANDIDATES = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simsun.ttc"),
)


def _load_cjk_font(size: int):
    from PIL import ImageFont

    for fp in _FONT_CANDIDATES:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_caption(text: str, max_units: int = 12) -> list[str]:
    s = (text or "").strip()
    if not s:
        return []
    lines: list[str] = []
    cur = ""
    units = 0.0
    for ch in s:
        u = 1.0 if ord(ch) > 127 else 0.55
        if cur and units + u > max_units:
            lines.append(cur)
            cur = ch
            units = u
            if len(lines) >= 2:
                break
        else:
            cur += ch
            units += u
    if cur and len(lines) < 2:
        lines.append(cur)
    return lines


def make_captioned_meme(image_path: Path, caption: str, out_dir: Path) -> Path:
    """用 Pillow 在图片上压经典白字黑边大字，现场生成专属表情包（零 GPU / 零 API 消耗）。"""
    from PIL import Image, ImageDraw, ImageOps

    raw_text = (caption or "").strip()
    if not raw_text:
        raise ValueError("配字文案不能为空")
    out_dir.mkdir(parents=True, exist_ok=True)

    with Image.open(image_path) as im:
        try:
            im.seek(0)
        except Exception:
            pass
        im = ImageOps.exif_transpose(im)
        base = im.convert("RGBA")
        bg = Image.new("RGBA", base.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, base).convert("RGB")

    w, h = img.size
    if max(w, h) > 960:
        scale = 960.0 / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    elif max(w, h) < 380:
        scale = 420.0 / max(1, max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    w, h = img.size

    norm = raw_text.replace("｜", "|").replace("／", "/")
    parts = [p.strip() for p in norm.split("|", 1)]
    if len(parts) == 1 and "/" in norm:
        parts = [p.strip() for p in norm.split("/", 1)]
    top_lines = _wrap_caption(parts[0], max_units=11) if len(parts) == 2 else []
    bot_lines = _wrap_caption(parts[-1], max_units=11)

    font_size = max(22, min(64, int(w / 10.5)))
    draw = ImageDraw.Draw(img)
    all_lines = [*top_lines, *bot_lines]
    font = _load_cjk_font(font_size)
    stroke = max(3, font_size // 10)
    while font_size > 16 and all_lines:
        widest = max((draw.textbbox((0, 0), ln, font=font, stroke_width=stroke)[2] for ln in all_lines), default=0)
        if widest <= int(w * 0.92):
            break
        font_size -= 3
        font = _load_cjk_font(font_size)
        stroke = max(2, font_size // 10)

    def _draw_block(lines: list[str], is_top: bool) -> None:
        if not lines:
            return
        line_h = int(font_size * 1.25)
        y = int(h * 0.04) if is_top else max(int(h * 0.04), h - line_h * len(lines) - int(h * 0.05))
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font, stroke_width=stroke)
            tw = bbox[2] - bbox[0]
            x = max(8, (w - tw) // 2)
            draw.text((x, y), line, font=font, fill=(255, 255, 255), stroke_width=stroke, stroke_fill=(0, 0, 0))
            y += line_h

    _draw_block(top_lines, is_top=True)
    _draw_block(bot_lines, is_top=False)

    out_path = out_dir / f"meme_{uuid.uuid4().hex[:8]}.png"
    img.save(out_path, format="PNG")
    for old in sorted((p for p in out_dir.iterdir() if p.is_file()), key=lambda x: x.stat().st_mtime, reverse=True)[25:]:
        old.unlink(missing_ok=True)
    return out_path


_REACTION_MOOD_CATS: dict[str, tuple[str, ...]] = {
    "angry": ("angry", "disdain", "smug", "collected"),
    "smug": ("smug", "disdain", "happy", "collected"),
    "disdain": ("disdain", "smug", "angry", "collected"),
    "happy": ("happy", "smug", "collected"),
    "lazy": ("lazy", "disdain", "collected"),
    "shy": ("shy", "happy", "collected"),
}


def pick_reaction_base_image(memes_mgr: object, mood_tag: str | None = None) -> Path | None:
    """从现有表情包库里挑一张底图（优先静态图，无静态图则取 GIF 首帧），供群聊偷听现场压字做梗图。"""
    import random

    scan = getattr(memes_mgr, "scan_catalog", None)
    if not callable(scan):
        return None
    catalog: dict[str, list[Path]] = scan() or {}
    if not catalog:
        return None
    static_exts = {".png", ".jpg", ".jpeg", ".webp"}
    all_exts = static_exts | {".gif"}
    prefs = _REACTION_MOOD_CATS.get((mood_tag or "").strip().lower(), ("disdain", "smug", "happy", "collected"))
    for exts in (static_exts, all_exts):
        for cat in prefs:
            cands = [p for p in (catalog.get(cat) or []) if p.suffix.lower() in exts]
            if cands:
                return random.choice(cands)
        pool = [p for files in catalog.values() for p in files if p.suffix.lower() in exts]
        if pool:
            return random.choice(pool)
    return None


def make_auto_reaction_meme(
    memes_mgr: object,
    caption: str,
    out_dir: Path,
    *,
    mood_tag: str | None = None,
) -> Path | None:
    """将一句短槽点/群友金句现场压在底图上，失败静默返回 None 不影响正常聊天。"""
    text = (caption or "").strip().strip("「」\"'“”")
    if len(text) < 3 or len(text) > 22:
        return None
    base = pick_reaction_base_image(memes_mgr, mood_tag=mood_tag)
    if base is None:
        return None
    try:
        return make_captioned_meme(base, text, out_dir)
    except Exception:
        return None
