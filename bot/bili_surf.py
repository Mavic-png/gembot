"""个性化 B 站后台悄悄冲浪模块：基于用户小圈子画像抓取热门与热搜，零登录免验证码。"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from .link_preview import _UA, _fmt_count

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
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    req = urllib.request.Request(url, headers=_BILI_HEADERS)
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read(524288).decode("utf-8", errors="replace"))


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


class BiliSurfScheduler:
    """后台静默刷 B 站调度器：定时刷新本地冲浪缓存，零大模型 Token 消耗。"""

    def __init__(self, root: Path, *, proxy: str = "") -> None:
        self.root = root
        self.proxy = proxy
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
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[bili] 定时冲浪异常: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=300.0)
            except asyncio.TimeoutError:
                pass
