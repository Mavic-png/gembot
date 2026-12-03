"""第一视角「生活视觉切片卡」纯 Pillow 渲染器（零 API 消耗，自动保留最近 25 张）。"""
from __future__ import annotations

import hashlib
import random
import uuid
from pathlib import Path
from typing import Any

_FONTS_REG = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
    Path(r"C:\Windows\Fonts\simsun.ttc"),
)
_FONTS_MONO = (
    Path(r"C:\Windows\Fonts\consola.ttf"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
)


def _load_font(size: int, *, mono: bool = False):
    from PIL import ImageFont

    for fp in (_FONTS_MONO if mono else _FONTS_REG):
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_px(draw: Any, text: str, font: Any, max_w: int, max_lines: int = 2) -> list[str]:
    s = " ".join((text or "").split())
    if not s:
        return [""]
    lines: list[str] = []
    cur = ""
    for ch in s:
        cand = cur + ch
        if cur and draw.textlength(cand, font=font) > max_w:
            if len(lines) + 1 >= max_lines:
                while cur and draw.textlength(cur + "...", font=font) > max_w:
                    cur = cur[:-1]
                lines.append(cur + "...")
                return lines
            lines.append(cur)
            cur = ch
        else:
            cur = cand
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines or [""]


def _save_and_prune(img: Any, out_dir: Path, prefix: str, *, max_keep: int = 25) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{prefix}_{uuid.uuid4().hex[:8]}.png"
    tmp_path = out_path.with_suffix(".tmp.png")
    img.save(tmp_path, format="PNG")
    tmp_path.replace(out_path)
    for old in sorted((p for p in out_dir.iterdir() if p.is_file()), key=lambda x: x.stat().st_mtime, reverse=True)[max_keep:]:
        old.unlink(missing_ok=True)
    return out_path


def render_val_match_card(
    beat: dict[str, Any], out_dir: Path, *, seed_key: str = ""
) -> Path | None:
    """深色战术电竞风瓦罗兰特战绩卡片（600x220）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    mood = str((beat or {}).get("mood") or "smug").lower()
    raw_seed = seed_key or f"{(beat or {}).get('date', '')}:{(beat or {}).get('slot', '')}:{(beat or {}).get('text', '')}"
    rng = random.Random(int(hashlib.sha256(raw_seed.encode("utf-8")).hexdigest()[:10], 16))
    win = mood in {"smug", "happy"}
    maps = ("亚海悬城", "霓虹町", "莲华古城", "日落之城", "森寒冬港", "微风岛屿")
    agents = ("霓虹 NEON", "捷风 JETT", "奇乐 KILLJOY", "幽影 OMEN", "雷兹 RAZE")
    mp = rng.choice(maps)
    agent = rng.choice(agents)
    score = rng.choice(("13 : 11", "13 : 9", "14 : 12")) if win else rng.choice(("9 : 13", "11 : 13", "8 : 13"))
    kda = (
        f"{rng.randint(19, 28)} / {rng.randint(11, 16)} / {rng.randint(4, 10)}"
        if win
        else f"{rng.randint(11, 17)} / {rng.randint(17, 22)} / {rng.randint(3, 8)}"
    )
    badge = "翻盘局 MVP" if win else "血压红温局"
    accent = (45, 212, 191) if win else (255, 70, 85)

    w, h = 600, 220
    img = Image.new("RGB", (w, h), (17, 23, 35))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 8, h), fill=accent)
    draw.rounded_rectangle((22, 18, w - 20, h - 18), radius=14, fill=(24, 33, 49), outline=(44, 58, 82), width=1)

    f_tag = _load_font(18)
    f_big = _load_font(44)
    f_mid = _load_font(22)
    f_sub = _load_font(18)
    draw.rounded_rectangle((38, 32, 178, 62), radius=8, fill=accent)
    draw.text((50, 35), badge, font=f_tag, fill=(14, 18, 28))
    draw.text((196, 35), f"竞技模式 · {mp}", font=f_sub, fill=(168, 182, 206))
    draw.text((38, 76), score, font=f_big, fill=(245, 248, 255))
    draw.text((220, 84), f"使用英雄：{agent}", font=f_mid, fill=(224, 232, 245))
    draw.text((220, 118), f"K / D / A   {kda}", font=f_sub, fill=accent)
    note = _wrap_px(draw, str((beat or {}).get("text") or "氢基米今日排位战报"), f_sub, w - 90, max_lines=1)[0]
    draw.line((38, 158, w - 38, 158), fill=(44, 58, 82), width=1)
    draw.text((38, 168), note, font=f_sub, fill=(154, 168, 192))
    return _save_and_prune(img, out_dir, "val")


def render_music_share_card(
    song_title: str, artist: str, mood_note: str, out_dir: Path
) -> Path | None:
    """暗色黑胶播放器分享小卡片（560x190）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    title = (song_title or "").strip() or "深夜单曲循环"
    singer = (artist or "").strip() or "氢基米歌单"
    note = (mood_note or "").strip() or "氢基米 · 深夜耳机单曲循环"
    w, h = 560, 190
    img = Image.new("RGB", (w, h), (22, 20, 34))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((14, 14, w - 14, h - 14), radius=16, fill=(32, 29, 48), outline=(72, 64, 108), width=1)
    # 左侧黑胶唱片圆盘
    cx, cy = 88, 95
    draw.ellipse((cx - 52, cy - 52, cx + 52, cy + 52), fill=(16, 16, 22), outline=(92, 82, 136), width=2)
    draw.ellipse((cx - 34, cy - 34, cx + 34, cy + 34), outline=(54, 50, 76), width=1)
    draw.ellipse((cx - 18, cy - 18, cx + 18, cy + 18), fill=(196, 132, 252))
    draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=(22, 20, 34))

    f_title = _load_font(26)
    f_art = _load_font(19)
    f_sm = _load_font(16)
    t_ln = _wrap_px(draw, title, f_title, 360, max_lines=1)[0]
    a_ln = _wrap_px(draw, singer, f_art, 360, max_lines=1)[0]
    draw.text((164, 34), t_ln, font=f_title, fill=(248, 245, 255))
    draw.text((164, 70), a_ln, font=f_art, fill=(176, 168, 208))
    # 进度条
    draw.rounded_rectangle((164, 108, 520, 114), radius=3, fill=(62, 56, 88))
    draw.rounded_rectangle((164, 108, 340, 114), radius=3, fill=(196, 132, 252))
    draw.text((164, 120), "01:42", font=f_sm, fill=(148, 140, 180))
    draw.text((478, 120), "03:58", font=f_sm, fill=(148, 140, 180))
    n_ln = _wrap_px(draw, note, f_sm, 360, max_lines=1)[0]
    draw.text((164, 146), n_ln, font=f_sm, fill=(210, 198, 242))
    return _save_and_prune(img, out_dir, "music")


def render_code_terminal_card(
    title: str, snippet_lines: list[str], is_fixed: bool, out_dir: Path
) -> Path | None:
    """仿 macOS/VSCode 暗色终端小窗卡片。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    lines = [str(x).strip() for x in (snippet_lines or []) if str(x).strip()][:5]
    if not lines:
        lines = ["$ python run.py", "✔ fixed in 1 line (missing comma)"] if is_fixed else ["$ python run.py", "SyntaxError: invalid syntax"]
    w = 580
    h = 74 + len(lines) * 30 + 28
    img = Image.new("RGB", (w, h), (24, 26, 36))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((10, 10, w - 10, h - 10), radius=14, fill=(30, 33, 46), outline=(56, 62, 86), width=1)
    # 红黄绿窗口圆点
    for idx, col in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
        cx = 34 + idx * 22
        draw.ellipse((cx - 6, 26, cx + 6, 38), fill=col)
    f_hdr = _load_font(17)
    f_code = _load_font(18, mono=True)
    hdr = _wrap_px(draw, (title or "terminal — zsh").strip(), f_hdr, w - 140, max_lines=1)[0]
    draw.text((104, 21), hdr, font=f_hdr, fill=(148, 158, 186))
    draw.line((10, 52, w - 10, 52), fill=(48, 54, 74), width=1)
    y = 66
    for ln in lines:
        col = (74, 222, 128) if (is_fixed and (ln.startswith(("✔", "OK", "PASS")) or "fixed" in ln.lower())) else (
            (248, 113, 113) if (not is_fixed and ("error" in ln.lower() or "traceback" in ln.lower() or "fail" in ln.lower())) else (226, 232, 244)
        )
        txt = _wrap_px(draw, ln, f_code, w - 56, max_lines=1)[0]
        draw.text((28, y), txt, font=f_code, fill=col)
        y += 30
    return _save_and_prune(img, out_dir, "code")


def render_gossip_card(
    source_label: str, title: str, highlights: list[str], out_dir: Path
) -> Path | None:
    """清爽手机吃瓜截图风卡片（白底 + 来源角标 + 加粗标题 + 1~2 条精选神评气泡）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    main_title = (title or "").strip()
    if not main_title:
        return None
    hlist = [str(x).strip() for x in (highlights or []) if str(x).strip()][:2]
    w, pad = 580, 26
    f_tag = _load_font(17)
    f_title = _load_font(26)
    f_hl = _load_font(20)

    probe = ImageDraw.Draw(Image.new("RGB", (w, 100)))
    t_lines = _wrap_px(probe, main_title, f_title, w - pad * 2, max_lines=2)
    hl_blocks = [_wrap_px(probe, hl, f_hl, w - pad * 2 - 28, max_lines=2) for hl in hlist]

    y_cur = 62 + len(t_lines) * 36 + 12
    for blk in hl_blocks:
        y_cur += len(blk) * 28 + 26
    h = max(148, y_cur + 18)

    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((1, 1, w - 2, h - 2), radius=14, fill=(255, 255, 255), outline=(228, 232, 240), width=2)
    tag_txt = (source_label or "今日热议").strip()[:14]
    tw = int(draw.textlength(tag_txt, font=f_tag)) + 22
    draw.rounded_rectangle((pad, 18, pad + tw, 46), radius=8, fill=(254, 242, 242), outline=(252, 165, 165), width=1)
    draw.text((pad + 11, 22), tag_txt, font=f_tag, fill=(220, 38, 38))

    y = 60
    for ln in t_lines:
        draw.text((pad, y), ln, font=f_title, fill=(24, 24, 27))
        y += 36
    y += 10
    for blk in hl_blocks:
        bh = len(blk) * 28 + 16
        draw.rounded_rectangle((pad, y, w - pad, y + bh), radius=10, fill=(244, 245, 248))
        by = y + 8
        for ln in blk:
            draw.text((pad + 14, by), ln, font=f_hl, fill=(75, 85, 99))
            by += 28
        y += bh + 10
    return _save_and_prune(img, out_dir, "gossip")


def render_life_note_card(
    slot_label: str, topic: str, text: str, mood: str, out_dir: Path
) -> Path | None:
    """通用日常状态便签卡（精致暗色圆角便签，展示时段角标、心情色点与日常碎碎念）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    body = (text or "").strip()
    if not body:
        return None
    mood_pal = {
        "happy": ((56, 189, 248), "元气"),
        "smug": ((167, 139, 250), "小得意"),
        "angry": ((251, 113, 133), "炸毛中"),
        "lazy": ((148, 163, 184), "摸鱼中"),
        "shy": ((244, 114, 182), "碎碎念"),
    }
    accent, mood_zh = mood_pal.get((mood or "happy").strip().lower(), ((167, 139, 250), "日常"))
    w, pad = 560, 26
    f_tag = _load_font(17)
    f_topic = _load_font(23)
    f_body = _load_font(20)
    probe = ImageDraw.Draw(Image.new("RGB", (w, 100)))
    lines = _wrap_px(probe, body, f_body, w - pad * 2 - 20, max_lines=3)
    h = max(160, 88 + len(lines) * 30 + 28)

    img = Image.new("RGB", (w, h), (20, 22, 36))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((10, 10, w - 10, h - 10), radius=16, fill=(28, 31, 49), outline=(62, 68, 102), width=1)
    draw.rounded_rectangle((10, 10, 17, h - 10), radius=4, fill=accent)

    tag_txt = f"{(slot_label or '此刻').strip()} · {mood_zh}"
    tw = int(draw.textlength(tag_txt, font=f_tag)) + 26
    draw.rounded_rectangle((pad + 6, 24, pad + 6 + tw, 52), radius=10, fill=(39, 43, 68), outline=accent, width=1)
    draw.ellipse((pad + 15, 34, pad + 23, 42), fill=accent)
    draw.text((pad + 28, 27), tag_txt, font=f_tag, fill=(235, 240, 255))

    ttl = _wrap_px(draw, (topic or "今日碎片").strip(), f_topic, w - pad * 2 - tw - 24, max_lines=1)[0]
    draw.text((pad + 18 + tw, 25), ttl, font=f_topic, fill=accent)
    draw.line((pad + 6, 64, w - pad, 64), fill=(48, 54, 82), width=1)

    y = 78
    for ln in lines:
        draw.text((pad + 8, y), ln, font=f_body, fill=(228, 234, 248))
        y += 30
    return _save_and_prune(img, out_dir, "note")
