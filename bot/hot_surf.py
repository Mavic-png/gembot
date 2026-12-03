"""轻量多源吃瓜采集：B站圈子热评瓜单 + 免 Key 公开热榜兜底（严格超时与异常静默）。"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .bili_surf import load_bili_surf_cache
from .link_preview import _UA, _fetch_bilibili_sync, get_bili_headers, get_bili_proxy

logger = logging.getLogger(__name__)
_HOT_COMMENT_RE = re.compile(r"热评\d*[:：]\s*(.+)")


def _extract_hot_comments(detail: str) -> list[str]:
    out: list[str] = []
    for line in (detail or "").splitlines():
        s = line.strip()
        m = _HOT_COMMENT_RE.search(s)
        if m:
            raw_body = m.group(1).strip()
            for part in raw_body.split(" | "):
                txt = part.strip().strip("「」\"'“”").strip()
                if txt and txt not in out:
                    out.append(txt[:72])
                if len(out) >= 2:
                    return out
        elif s.startswith(("- ", "• ")) and len(s) > 8 and "标题" not in s and "UP" not in s:
            txt = s[2:].strip()
            if txt and txt not in out:
                out.append(txt[:72])
        if len(out) >= 2:
            break
    return out


def _fetch_public_hot_fallback(*, timeout: float = 4.0) -> list[dict[str, Any]]:
    """免 Key 公开热榜兜底（知乎热榜 / 百度热搜），严格 4 秒超时且失败静默返回空。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # 1. 知乎公开热榜摘要
    try:
        req = urllib.request.Request(
            "https://www.zhihu.com/api/v3/feed/topstory/hot-lists/total?limit=10",
            headers={"User-Agent": _UA, "Referer": "https://www.zhihu.com/hot"},
        )
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(262144).decode("utf-8", errors="replace"))
        rows = data.get("data") or []
        out: list[dict[str, Any]] = []
        for r in rows[:8]:
            tgt = r.get("target") or {}
            title = str(tgt.get("title") or "").strip()
            excerpt = str(tgt.get("excerpt") or "").strip()[:90]
            qid = str(tgt.get("id") or "").strip()
            if title:
                out.append({
                    "key": f"zhihu:{qid or title[:18]}",
                    "source_label": "知乎热议",
                    "title": title[:68],
                    "summary": excerpt,
                    "hot_comments": [excerpt] if excerpt else [],
                    "url": f"https://www.zhihu.com/question/{qid}" if qid else "",
                })
        if out:
            return out
    except Exception as exc:
        logger.debug("[hot_surf] 知乎热榜兜底跳过: %s", exc)
    return []


def pick_rich_hot_gossip(
    root: Path,
    memory: Any,
    session_id: str,
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """挑选一条带真实详情与热评的吃瓜瓜单（优先 B 站圈子/热门，不足则回退免 Key 公开热榜）。"""
    ts = now_ts if now_ts is not None else time.time()
    try:
        used = set(json.loads(memory.get_kv(f"proactive_hot_used:{session_id}") or "[]")) if memory else set()
    except Exception:
        used = set()

    cache = load_bili_surf_cache(root)
    upd = float(cache.get("updated_at") or 0.0)
    if upd > 0 and (ts - upd) <= 12 * 3600:
        pool = list(cache.get("matched") or [])[:6] + list(cache.get("general") or [])[:4]
        for v in pool:
            bvid = str(v.get("bvid") or "").strip()
            title = str(v.get("title") or "").strip()
            if not title:
                continue
            key = bvid or title[:20]
            if key in used:
                continue
            url = str(v.get("url") or (f"https://www.bilibili.com/video/{bvid}" if bvid else "")).strip()
            detail = ""
            if url:
                try:
                    detail = _fetch_bilibili_sync(url, timeout=4.0) or ""
                except Exception:
                    detail = ""
            hot_comments = _extract_hot_comments(detail)
            desc = str(v.get("desc") or "").strip()[:90]
            circle = str(v.get("circle") or v.get("tname") or "B站热议").strip()
            owner = str(v.get("owner") or "").strip()
            summary = desc or (f"UP主：{owner} · {v.get('views', '')}播放" if owner else "")
            return {
                "key": key,
                "source_label": f"B站 · {circle}"[:14],
                "title": title[:68],
                "summary": summary,
                "hot_comments": hot_comments,
                "url": url,
            }

    # 兜底：公开热榜（带 4 秒严格超时）
    for item in _fetch_public_hot_fallback(timeout=4.0):
        if item["key"] not in used:
            return item

    # 最后回退 B 站热搜词
    if upd > 0 and (ts - upd) <= 12 * 3600:
        for hw in (cache.get("hot_words") or [])[:8]:
            w = str(hw or "").strip()
            if len(w) >= 3 and w not in used:
                return {
                    "key": w,
                    "source_label": "B站热搜",
                    "title": w,
                    "summary": f"B站实时热搜榜正在热议「{w}」",
                    "hot_comments": [],
                    "url": "",
                }
    return None
