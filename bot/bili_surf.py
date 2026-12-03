"""个性化 B 站后台悄悄冲浪模块：基于用户小圈子画像抓取热门与热搜，零登录免验证码。"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .link_preview import _UA, _fetch_bilibili_sync, _fmt_count, get_bili_headers, get_bili_proxy

logger = logging.getLogger(__name__)
_LOCK = threading.Lock()
_BILI_HEADERS = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}


def load_bili_profile(root: Path) -> dict[str, Any]:
    prof: dict[str, Any] = {
        "enabled": True,
        "interval_minutes": 90,
        "max_prompt_items": 5,
        "circles": [],
        "favorite_ups": [],
    }
    p = root / "config" / "bili_profile.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                prof.update(raw)
        except Exception:
            pass
    lp = root / "data" / "bili_learned.json"
    if lp.is_file():
        try:
            lraw = json.loads(lp.read_text(encoding="utf-8"))
            ups = list(prof.get("favorite_ups") or [])
            for u in (lraw.get("ups") or []):
                if u and u not in ups:
                    ups.append(str(u))
            prof["favorite_ups"] = ups
        except Exception:
            pass
    return prof


def learn_from_bili_share(root: Path, *, owner: str = "", tname: str = "") -> None:
    """用户平时转发 B 站视频时，顺手记住常看的 UP 主（增量优化冲浪画像）。"""
    up = (owner or "").strip()
    if not up or len(up) < 2:
        return
    lp = root / "data" / "bili_learned.json"
    with _LOCK:
        cur: dict[str, Any] = {"ups": [], "zones": []}
        if lp.is_file():
            try:
                raw = json.loads(lp.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cur.update(raw)
            except Exception:
                pass
        ups = [u for u in (cur.get("ups") or []) if u != up]
        ups.insert(0, up)
        cur["ups"] = ups[:60]
        zn = (tname or "").strip()
        if zn:
            zs = [z for z in (cur.get("zones") or []) if z != zn]
            zs.insert(0, zn)
            cur["zones"] = zs[:30]
        lp.parent.mkdir(parents=True, exist_ok=True)
        tmp = lp.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(lp)


def score_video_for_profile(video: dict[str, Any], profile: dict[str, Any]) -> tuple[int, str]:
    """按用户专属小圈子关键词与常看 UP 主给单条 B 站视频打分。"""
    title = str(video.get("title") or "").strip()
    owner = str(video.get("owner") or "").strip()
    tname = str(video.get("tname") or "").strip()
    desc = str(video.get("desc") or "").strip()
    hay = f"{title} {owner} {tname} {desc}".lower()
    score = 0
    matched_circle = ""
    owner_low = owner.lower()
    for fav_up in (profile.get("favorite_ups") or []):
        fu = str(fav_up or "").strip().lower()
        if fu and (fu == owner_low or (len(fu) >= 3 and fu in owner_low)):
            score += 12
            matched_circle = matched_circle or f"常看UP:{owner}"
            break
    best_c_hits = 0
    for c in (profile.get("circles") or []):
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or "").strip()
        hits = sum(1 for kw in (c.get("keywords") or []) if str(kw or "").strip().lower() in hay)
        if hits > 0:
            score += hits * 4
            if hits > best_c_hits:
                best_c_hits = hits
                if not matched_circle:
                    matched_circle = cname
    return score, matched_circle


def _http_get_json(url: str, *, proxy: str = "", timeout: float = 6.5) -> dict[str, Any]:
    # B 站接口默认直连防海外代理 412，仅在显式配置 BILI_PROXY 时走代理
    eff_proxy = get_bili_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
        if eff_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    for attempt in range(2):
        req = urllib.request.Request(url, headers=get_bili_headers(force_refresh=(attempt > 0)))
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read(524288).decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("code") == -412 and attempt == 0:
                continue
            return data
        except urllib.error.HTTPError as exc:
            if exc.code == 412 and attempt == 0:
                continue
            raise
    return {}


def _normalize_pic_url(raw_pic: Any) -> str:
    pic = str(raw_pic or "").strip()
    if pic.startswith("//"):
        return "https:" + pic
    if pic.startswith("http://"):
        return "https://" + pic[7:]
    return pic


def _normalize_pop_item(raw: dict[str, Any]) -> dict[str, Any]:
    bvid = str(raw.get("bvid") or "").strip()
    stat = raw.get("stat") or {}
    return {
        "bvid": bvid,
        "title": str(raw.get("title") or "").strip()[:90],
        "owner": str((raw.get("owner") or {}).get("name") or "").strip()[:32],
        "tname": str(raw.get("tname") or "").strip()[:24],
        "views": _fmt_count(stat.get("view")),
        "view_num": int(stat.get("view") or 0),
        "desc": str(raw.get("desc") or "").strip()[:100],
        "pic": _normalize_pic_url(raw.get("pic")),
        "url": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
    }


def load_bili_surf_cache(root: Path) -> dict[str, Any]:
    p = root / "data" / "bili_surf_cache.json"
    with _LOCK:
        if p.is_file():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
    return {"matched": [], "general": [], "hot_words": [], "updated_at": 0.0}


def fetch_bili_surf_sync(root: Path, *, proxy: str = "", timeout: float = 6.5) -> dict[str, Any]:
    """静默抓取 B 站热门前 100 条 + 实时热搜，并按用户小圈子画像排序落盘。"""
    profile = load_bili_profile(root)
    raw_videos: list[dict[str, Any]] = []
    seen_bv: set[str] = set()
    for pn in (1, 2):
        try:
            d = _http_get_json(
                f"https://api.bilibili.com/x/web-interface/popular?ps=50&pn={pn}",
                proxy=proxy, timeout=timeout,
            )
            for item in (d.get("data") or {}).get("list") or []:
                norm = _normalize_pop_item(item)
                if norm["bvid"] and norm["bvid"] not in seen_bv:
                    seen_bv.add(norm["bvid"])
                    raw_videos.append(norm)
        except Exception as exc:
            logger.debug("[bili] 拉取热门页 %d 失败: %s", pn, exc)

    hot_words: list[str] = []
    try:
        hd = _http_get_json(
            "https://api.bilibili.com/x/web-interface/search/square?limit=15",
            proxy=proxy, timeout=timeout,
        )
        for row in ((hd.get("data") or {}).get("trending") or {}).get("list") or []:
            w = str(row.get("show_name") or row.get("keyword") or "").strip()
            if w and w not in hot_words:
                hot_words.append(w)
    except Exception as exc:
        logger.debug("[bili] 拉取 B 站热搜失败: %s", exc)

    scored: list[dict[str, Any]] = []
    for v in raw_videos:
        sc, circle = score_video_for_profile(v, profile)
        if sc > 0:
            scored.append({**v, "score": sc, "circle": circle})
    scored.sort(key=lambda x: (-int(x["score"]), -int(x.get("view_num") or 0)))
    matched = scored[:12]
    matched_bvs = {x["bvid"] for x in matched}
    general = sorted(
        [v for v in raw_videos if v["bvid"] not in matched_bvs],
        key=lambda x: -int(x.get("view_num") or 0),
    )[:6]

    if not raw_videos and not hot_words:
        return load_bili_surf_cache(root)

    result = {
        "matched": matched,
        "general": general,
        "hot_words": hot_words[:10],
        "scanned_count": len(raw_videos),
        "updated_at": time.time(),
    }
    p = root / "data" / "bili_surf_cache.json"
    with _LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    return result


def format_surf_prompt_hint(root: Path, *, max_age_hours: float = 10.0) -> str:
    """将近期悄悄刷到的 B 站动态浓缩成极简网感上下文，供聊天时自然接梗。"""
    cache = load_bili_surf_cache(root)
    upd = float(cache.get("updated_at") or 0.0)
    if upd <= 0 or (time.time() - upd) > max_age_hours * 3600:
        return ""
    prof = load_bili_profile(root)
    lim = max(2, min(8, int(prof.get("max_prompt_items") or 5)))
    matched = list(cache.get("matched") or [])[:lim]
    general = list(cache.get("general") or [])[:2]
    hots = list(cache.get("hot_words") or [])[:6]
    lines: list[str] = []
    if hots:
        lines.append("- B站实时热搜：" + " / ".join(hots))
    for v in matched:
        tag = f"[{v.get('circle')}] " if v.get("circle") else ""
        lines.append(f"- {tag}《{v.get('title', '')[:42]}》({v.get('owner', '')}, {v.get('views', '')}播)")
    if len(matched) < 3:
        for v in general[: 3 - len(matched)]:
            lines.append(f"- [全站热门] 《{v.get('title', '')[:42]}》({v.get('owner', '')}, {v.get('views', '')}播)")
    if not lines:
        return ""
    return (
        "## 最近悄悄刷 B 站看到的动态（仅供参考涨网感，聊天话题刚好搭上或对方问起 B 站/最近看啥时再自然聊起，绝不生硬念新闻稿或强行扯话题）\n"
        + "\n".join(lines)
    )


def pick_bili_recommendations(
    root: Path, query: str = "", *, force_refresh: bool = False, proxy: str = ""
) -> tuple[list[dict[str, Any]], list[str]]:
    """按用户点名（如 /bili 显卡 或「去刷下B站」）挑选最贴合的视频列表与热搜。"""
    cache = load_bili_surf_cache(root)
    stale = (time.time() - float(cache.get("updated_at") or 0.0)) > 1800
    if force_refresh or stale or (not cache.get("matched") and not cache.get("general")):
        cache = fetch_bili_surf_sync(root, proxy=proxy)
    pool = list(cache.get("matched") or []) + list(cache.get("general") or [])
    q = (query or "").strip().lower()
    if q:
        filtered = [
            v for v in pool
            if q in f"{v.get('title','')} {v.get('owner','')} {v.get('tname','')} {v.get('circle','')} {v.get('desc','')}".lower()
        ]
        if filtered:
            return filtered[:5], list(cache.get("hot_words") or [])[:6]
    return pool[:6], list(cache.get("hot_words") or [])[:6]


_CARD_FONTS_REG = (
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
    Path(r"C:\Windows\Fonts\simsun.ttc"),
)


def _load_card_font(size: int):
    from PIL import ImageFont

    for fp in _CARD_FONTS_REG:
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
    for i, ch in enumerate(s):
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


def _download_bili_cover(pic_url: str, *, proxy: str = "", timeout: float = 5.0) -> bytes:
    url = _normalize_pic_url(pic_url)
    if not url.startswith("http"):
        return b""
    eff_proxy = get_bili_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
        if eff_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    req = urllib.request.Request(url, headers=get_bili_headers())
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(2 * 1024 * 1024)


def render_bili_card_image(
    video: dict[str, Any], out_dir: Path, *, proxy: str = ""
) -> Path | None:
    """用 Pillow 渲染高仿真微信 B 站分享卡片（封面缩略图 + 标题 + UP主/播放 + 粉色小电视底栏）。"""
    try:
        from PIL import Image, ImageDraw, ImageOps
    except Exception:
        return None
    title = str(video.get("title") or "").strip()
    if not title:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    w, pad = 580, 28
    f_title = _load_card_font(28)
    f_meta = _load_card_font(22)
    f_foot = _load_card_font(20)

    probe = ImageDraw.Draw(Image.new("RGB", (w, 100)))
    t_lines = _wrap_px(probe, title, f_title, w - pad * 2, max_lines=2)
    mid_y = 22 + len(t_lines) * 38 + 14
    tw, th = 108, 94
    div_y = mid_y + th + 16
    foot_y = div_y + 13
    h = foot_y + 28 + 16

    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, w - 1, h - 1), outline=(235, 235, 235), width=1)

    for idx, ln in enumerate(t_lines):
        draw.text((pad, 22 + idx * 38), ln, font=f_title, fill=(25, 25, 25))

    meta_max_w = w - pad * 2 - tw - 18
    owner = str(video.get("owner") or "B站UP主").strip()
    views = str(video.get("views") or "").strip()
    meta1 = _wrap_px(draw, f"UP主：{owner}", f_meta, meta_max_w, max_lines=1)[0]
    meta2_raw = f"播放：{views}" if views else f"分区：{video.get('tname') or '热门'}"
    meta2 = _wrap_px(draw, meta2_raw, f_meta, meta_max_w, max_lines=1)[0]
    draw.text((pad, mid_y + 6), meta1, font=f_meta, fill=(136, 136, 136))
    draw.text((pad, mid_y + 44), meta2, font=f_meta, fill=(136, 136, 136))

    tx, ty = w - pad - tw, mid_y
    thumb: Any = None
    pic_url = str(video.get("pic") or "").strip()
    if pic_url:
        try:
            raw = _download_bili_cover(pic_url, proxy=proxy)
            if raw:
                with Image.open(io.BytesIO(raw)) as cov:
                    thumb = ImageOps.fit(cov.convert("RGB"), (tw, th), method=Image.Resampling.LANCZOS)
        except Exception as exc:
            logger.debug("[bili] 封面下载失败，使用默认占位图: %s", exc)
    if thumb is not None:
        mask = Image.new("L", (tw * 4, th * 4), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, tw * 4 - 1, th * 4 - 1), radius=24, fill=255)
        mask = mask.resize((tw, th), Image.Resampling.LANCZOS)
        img.paste(thumb, (tx, ty), mask)
    else:
        draw.rounded_rectangle((tx, ty, tx + tw, ty + th), radius=6, fill=(251, 114, 153))
        cx, cy = tx + tw // 2, ty + th // 2
        draw.polygon([(cx - 10, cy - 14), (cx - 10, cy + 14), (cx + 15, cy)], fill=(255, 255, 255))

    draw.line((pad, div_y, w - pad, div_y), fill=(238, 238, 238), width=1)
    bx, by = pad, foot_y
    badge = Image.new("RGBA", (112, 112), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge)
    bd.rounded_rectangle((0, 0, 111, 111), radius=24, fill=(251, 114, 153, 255))
    bd.line((36, 20, 48, 36), fill=(255, 255, 255, 255), width=8)
    bd.line((76, 20, 64, 36), fill=(255, 255, 255, 255), width=8)
    bd.rounded_rectangle((20, 36, 92, 88), radius=12, outline=(255, 255, 255, 255), width=8)
    bd.rounded_rectangle((38, 52, 48, 66), radius=4, fill=(255, 255, 255, 255))
    bd.rounded_rectangle((64, 52, 74, 66), radius=4, fill=(255, 255, 255, 255))
    badge_s = badge.resize((28, 28), Image.Resampling.LANCZOS)
    img.paste(badge_s, (bx, by), badge_s)
    draw.text((bx + 36, by + 1), "哔哩哔哩", font=f_foot, fill=(136, 136, 136))

    bv = str(video.get("bvid") or "card")[:16]
    out_path = out_dir / f"bili_{bv}_{uuid.uuid4().hex[:6]}.png"
    img.save(out_path, format="PNG")
    for old in sorted((p for p in out_dir.iterdir() if p.is_file()), key=lambda x: x.stat().st_mtime, reverse=True)[20:]:
        old.unlink(missing_ok=True)
    return out_path


def pick_unshared_bili_video(
    root: Path,
    sent_bvids: set[str],
    *,
    force_refresh: bool = False,
    proxy: str = "",
) -> dict[str, Any] | None:
    """挑一条尚未分享过且最贴合用户小圈子的 B 站视频，并补充详情、热评与封面图。"""
    cache = load_bili_surf_cache(root)
    stale = (time.time() - float(cache.get("updated_at") or 0.0)) > 1800
    if force_refresh or stale or (not cache.get("matched") and not cache.get("general")):
        cache = fetch_bili_surf_sync(root, proxy=proxy)
    pool = list(cache.get("matched") or []) + list(cache.get("general") or [])
    chosen: dict[str, Any] | None = None
    for v in pool:
        bv = str(v.get("bvid") or "").strip()
        if bv and bv not in sent_bvids:
            chosen = dict(v)
            break
    if chosen is None and not force_refresh:
        cache = fetch_bili_surf_sync(root, proxy=proxy)
        for v in list(cache.get("matched") or []) + list(cache.get("general") or []):
            bv = str(v.get("bvid") or "").strip()
            if bv and bv not in sent_bvids:
                chosen = dict(v)
                break
    if chosen is None:
        return None
    bvid = str(chosen.get("bvid") or "")
    if not chosen.get("pic") and bvid:
        try:
            vd = _http_get_json(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", proxy=proxy, timeout=4.5)
            pic = _normalize_pic_url((vd.get("data") or {}).get("pic"))
            if pic:
                chosen["pic"] = pic
        except Exception:
            pass
    try:
        detail = _fetch_bilibili_sync(str(chosen.get("url") or ""), timeout=4.5)
        if detail:
            chosen["detail"] = detail
    except Exception:
        pass
    return chosen


def pick_best_target_member(
    video: dict[str, Any],
    memory: Any,
    session_id: str,
    *,
    default_at: str = "",
    exclude_names: tuple[str, ...] = ("氢基米", "neon", "bot", "系统"),
) -> str:
    """结合群友的兴趣标签/画像/记忆，挑出和这条 B 站视频最对胃口的人来 @，无明显命中则回退默认对象。"""
    if memory is None or not session_id:
        return default_at
    hay = " ".join(
        str(video.get(k) or "") for k in ("circle", "title", "owner", "tname", "desc")
    ).lower()
    if not hay.strip():
        return default_at
    ex_low = {e.lower() for e in exclude_names}
    scores: dict[str, int] = {}

    _STOP_TOKS = frozenset({
        "喜欢", "经常", "平时", "最近", "群友", "视频", "这个", "那个",
        "一个", "觉得", "天天", "重度", "玩家", "有点", "比较", "非常",
    })

    def _score_blob(name: str, blob: str, weight: int) -> None:
        nm = (name or "").strip()
        if not nm or nm == session_id or nm.lower() in ex_low:
            return
        import re

        low = (blob or "").lower()
        cands: set[str] = set(re.findall(r"[a-z0-9]{2,}", low))
        for run in re.findall(r"[\u4e00-\u9fff]{2,}", low):
            if len(run) <= 4:
                cands.add(run)
            for i in range(len(run) - 1):
                cands.add(run[i : i + 2])
        hits = sum(1 for tok in cands if tok not in _STOP_TOKS and tok in hay)
        if hits > 0:
            scores[nm] = scores.get(nm, 0) + hits * weight

    try:
        for rel in memory.list_all_relationships(limit=60):
            if str(rel.get("session_id") or "") != session_id:
                continue
            subj = str(rel.get("subject") or "").strip()
            tags_list = rel.get("ai_tags") or rel.get("tags") or []
            for t in tags_list:
                ts = str(t or "").strip().lower()
                if len(ts) >= 2 and ts in hay and subj and subj != session_id and subj.lower() not in ex_low:
                    scores[subj] = scores.get(subj, 0) + 4
            _score_blob(subj, str(rel.get("ai_profile") or ""), weight=2)
    except Exception:
        pass
    try:
        for entry in memory.list_memory_entries(session_id, limit=40):
            _score_blob(str(entry.get("subject") or ""), str(entry.get("fact") or ""), weight=2)
    except Exception:
        pass
    if not scores:
        return default_at
    best_name, best_sc = max(scores.items(), key=lambda kv: kv[1])
    return best_name if best_sc >= 3 else default_at


def load_sent_bvids(memory: Any) -> list[str]:
    if memory is None:
        return []
    try:
        raw = json.loads(memory.get_kv("bili_shared_bvids") or "[]")
        if isinstance(raw, list):
            return [str(x) for x in raw if x]
    except Exception:
        pass
    return []


def record_sent_bvid(memory: Any, bvid: str) -> None:
    if memory is None or not bvid:
        return
    cur = [x for x in load_sent_bvids(memory) if x != bvid]
    cur.append(bvid)
    memory.set_kv("bili_shared_bvids", json.dumps(cur[-150:], ensure_ascii=False))


class BiliSurfScheduler:
    """后台静默刷 B 站调度器：定时刷新冲浪缓存 + 白天限量主动分享好视频（深夜免打扰）。"""

    def __init__(
        self,
        root: Path,
        *,
        proxy: str = "",
        memory: Any = None,
        on_auto_share: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        get_share_config: Callable[[], dict[str, Any]] | None = None,
        is_chat_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.root = root
        self.proxy = proxy
        self.memory = memory
        self.on_auto_share = on_auto_share
        self.get_share_config = get_share_config
        self.is_chat_busy = is_chat_busy
        self._started_at = time.time()
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def refresh_now(self) -> dict[str, Any]:
        return await asyncio.to_thread(fetch_bili_surf_sync, self.root, proxy=self.proxy)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _maybe_auto_share(self, now: datetime.datetime | None = None) -> bool:
        if self.on_auto_share is None or self.memory is None:
            return False
        cfg = self.get_share_config() if self.get_share_config else {}
        if not cfg.get("enabled", False):
            return False
        limit = max(0, min(5, int(cfg.get("daily_limit", 2))))
        if limit <= 0:
            return False
        dt = now or datetime.datetime.now()
        if not (9 <= dt.hour < 23):
            return False
        day_key = f"bili_share_day:{dt.strftime('%Y-%m-%d')}"
        sent_today = int(self.memory.get_kv(day_key) or 0)
        if sent_today >= limit:
            return False
        now_ts = dt.timestamp()
        last_ts = float(self.memory.get_kv("bili_share_last_ts") or 0.0)
        import hashlib

        gap_jitter = int(hashlib.sha256(f"{day_key}:{sent_today}".encode("utf-8")).hexdigest()[:6], 16) % 2400
        min_gap = (10800.0 if limit >= 3 else 12600.0) + float(gap_jitter)
        if last_ts > 0 and (now_ts - last_ts) < min_gap:
            return False
        if last_ts <= 0 and (now_ts - self._started_at) < 600.0:
            return False
        if self.is_chat_busy is not None and self.is_chat_busy():
            logger.debug("[bili] 目标会话正在热聊，延后自动分享 B 站视频")
            return False
        sent_set = set(load_sent_bvids(self.memory))
        video = await asyncio.to_thread(
            pick_unshared_bili_video, self.root, sent_set, force_refresh=False, proxy=self.proxy
        )
        if not video:
            return False
        ok = await self.on_auto_share(video)
        if ok:
            record_sent_bvid(self.memory, str(video.get("bvid") or ""))
            self.memory.set_kv(day_key, str(sent_today + 1))
            self.memory.set_kv("bili_share_last_ts", str(now_ts))
            logger.info("[bili] 已自动安利视频 (%d/%d): 《%s》", sent_today + 1, limit, video.get("title", ""))
        return bool(ok)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                prof = load_bili_profile(self.root)
                interval_min = max(20, int(prof.get("interval_minutes") or 90))
                if prof.get("enabled", True):
                    hr = datetime.datetime.now().hour
                    cache = load_bili_surf_cache(self.root)
                    age = time.time() - float(cache.get("updated_at") or 0.0)
                    if (hr >= 7 or age > 12 * 3600) and age >= interval_min * 60:
                        res = await self.refresh_now()
                        logger.info(
                            "[bili] 悄悄刷完 B 站：扫描 %d 条热门，命中专属圈子 %d 条，热搜 %d 条",
                            int(res.get("scanned_count") or 0),
                            len(res.get("matched") or []),
                            len(res.get("hot_words") or []),
                        )
                await self._maybe_auto_share()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[bili] 定时冲浪异常: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=300.0)
            except asyncio.TimeoutError:
                pass
