"""B 站图文记忆库：搜索 B 站视频封面与热评，提炼角色外貌与梗含义，看图聊梗都能一眼认出。"""
from __future__ import annotations

import html
import io
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .bili_surf import _BILI_HEADERS, _normalize_pic_url
from .link_preview import _fetch_bilibili_sync, _fmt_count, get_bili_headers, get_bili_proxy, sign_bili_wbi_params

logger = logging.getLogger(__name__)
_KB_LOCK = threading.Lock()
_EM_TAG_RE = re.compile(r"<[^>]+>")
_SEARCH_HEADERS = {
    **_BILI_HEADERS,
    "Referer": "https://search.bilibili.com/",
    "Cookie": "buvid3=infoc",
}


def _strip_html(text: Any) -> str:
    return html.unescape(_EM_TAG_RE.sub("", str(text or ""))).strip()


def _kb_path(root: Path) -> Path:
    return root / "data" / "bili_kb.json"


def load_bili_kb_raw(root: Path) -> list[dict[str, Any]]:
    p = _kb_path(root)
    with _KB_LOCK:
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("items"), list):
                    return [x for x in raw["items"] if isinstance(x, dict) and x.get("topic")]
            except Exception:
                pass
    return []


def load_bili_kb(root: Path) -> list[dict[str, Any]]:
    return [x for x in load_bili_kb_raw(root) if not x.get("deleted")]


def get_bili_kb_mtime(root: Path) -> float:
    p = _kb_path(root)
    try:
        return p.stat().st_mtime if p.is_file() else 0.0
    except Exception:
        return 0.0


def _write_kb_unlocked(root: Path, items: list[dict[str, Any]]) -> None:
    p = _kb_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": items[:80], "updated_at": time.time()}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def save_bili_kb_entry(root: Path, entry: dict[str, Any]) -> list[dict[str, Any]]:
    topic = str(entry.get("topic") or "").strip()[:32]
    if not topic:
        return load_bili_kb(root)
    aliases_raw = entry.get("aliases") or []
    aliases = [str(a).strip()[:24] for a in aliases_raw if str(a).strip() and str(a).strip() != topic][:8]
    clean = {
        "topic": topic,
        "aliases": aliases,
        "visual": str(entry.get("visual") or "").strip()[:120],
        "lore": str(entry.get("lore") or "").strip()[:140],
        "bvid": str(entry.get("bvid") or "").strip()[:20],
        "cover": str(entry.get("cover") or "").strip(),
        "updated_at": float(entry.get("updated_at") or time.time()),
    }
    with _KB_LOCK:
        cur = []
        p = _kb_path(root)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("items"), list):
                    cur = [x for x in raw["items"] if isinstance(x, dict) and x.get("topic")]
            except Exception:
                pass
        key = topic.lower()
        cur = [x for x in cur if str(x.get("topic") or "").strip().lower() != key]
        cur.insert(0, clean)
        _write_kb_unlocked(root, cur[:80])
        return cur[:80]


def delete_bili_kb_entry(root: Path, topic: str) -> tuple[bool, list[dict[str, Any]]]:
    key = (topic or "").strip().lower()
    if not key:
        return False, load_bili_kb(root)
    with _KB_LOCK:
        cur = []
        p = _kb_path(root)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("items"), list):
                    cur = [x for x in raw["items"] if isinstance(x, dict) and x.get("topic")]
            except Exception:
                pass
        removed = False
        updated: list[dict[str, Any]] = []
        exact_hit = any(
            str(x.get("topic") or "").strip().lower() == key and not x.get("deleted")
            for x in cur
        )
        for x in cur:
            t_low = str(x.get("topic") or "").strip().lower()
            a_lows = {str(a).strip().lower() for a in (x.get("aliases") or [])}
            is_match = (t_low == key) if exact_hit else (key in a_lows)
            if is_match and not x.get("deleted"):
                updated.append({"topic": x["topic"], "deleted": True, "updated_at": time.time()})
                removed = True
            else:
                updated.append(x)
        if removed:
            _write_kb_unlocked(root, updated)
        return removed, [x for x in updated if not x.get("deleted")]


def merge_bili_kb_items(root: Path, incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 topic + updated_at 双向无损合并宿主机与虚拟机的 B 站图文记忆。"""
    with _KB_LOCK:
        cur_map: dict[str, dict[str, Any]] = {}
        p = _kb_path(root)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                for x in (raw.get("items") or []):
                    if isinstance(x, dict) and x.get("topic"):
                        cur_map[str(x["topic"]).strip().lower()] = dict(x)
            except Exception:
                pass
        changed = False
        for it in incoming or []:
            if not isinstance(it, dict) or not it.get("topic"):
                continue
            k = str(it["topic"]).strip().lower()
            prev = cur_map.get(k)
            if prev is None or float(it.get("updated_at") or 0) > float(prev.get("updated_at") or 0):
                cur_map[k] = dict(it)
                changed = True
        merged = sorted(cur_map.values(), key=lambda x: -float(x.get("updated_at") or 0))[:80]
        if changed:
            _write_kb_unlocked(root, merged)
        return merged


def _download_cover_file(pic_url: str, out_path: Path, *, proxy: str = "", timeout: float = 5.5) -> Path | None:
    url = _normalize_pic_url(pic_url)
    if not url.startswith("http"):
        return None
    eff_proxy = get_bili_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
        if eff_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    try:
        req = urllib.request.Request(url, headers=get_bili_headers())
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
        if not raw:
            return None
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as im:
                rgb = im.convert("RGB")
                if max(rgb.size) > 640:
                    rgb.thumbnail((640, 640), Image.Resampling.LANCZOS)
                rgb.save(out_path, format="JPEG", quality=86)
        except Exception:
            out_path.write_bytes(raw)
        try:
            for old in sorted((p for p in out_path.parent.iterdir() if p.is_file()), key=lambda x: x.stat().st_mtime, reverse=True)[60:]:
                old.unlink(missing_ok=True)
        except Exception:
            pass
        return out_path
    except Exception as exc:
        logger.debug("[bili_kb] 封面下载失败 %s: %s", url, exc)
        return None


def search_bili_videos_sync(
    keyword: str,
    root: Path | None = None,
    *,
    limit: int = 5,
    fetch_covers: bool = True,
    proxy: str = "",
    timeout: float = 6.5,
) -> list[dict[str, Any]]:
    """按关键词搜索 B 站视频，优先挑「梗指南/科普/高播放」视频并附带封面图与热评。"""
    q = (keyword or "").strip()
    if not q:
        return []
    page_sz = max(3, min(10, limit))
    params = {"search_type": "video", "keyword": q, "page_size": page_sz}
    legacy_url = f"https://api.bilibili.com/x/web-interface/search/type?search_type=video&keyword={urllib.parse.quote(q)}&page_size={page_sz}"
    eff_proxy = get_bili_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
        if eff_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    payload: dict[str, Any] = {}
    try:
        for attempt in range(2):
            qs = sign_bili_wbi_params(params, force_refresh=(attempt > 0))
            cand_urls = [f"https://api.bilibili.com/x/web-interface/wbi/search/type?{qs}", legacy_url]
            hdr = get_bili_headers(force_refresh=(attempt > 0), referer="https://search.bilibili.com/")
            hit = False
            for cand_u in cand_urls:
                req = urllib.request.Request(cand_u, headers=hdr)
                try:
                    with opener.open(req, timeout=timeout) as resp:
                        payload = json.loads(resp.read(524288).decode("utf-8", errors="replace"))
                    if isinstance(payload, dict) and payload.get("code") == 0:
                        hit = True
                        break
                except urllib.error.HTTPError as exc:
                    if exc.code == 412:
                        continue
            if hit:
                break
    except Exception as exc:
        logger.warning("[bili_kb] 搜索 B 站失败 (%s): %s", q, exc)
        return []

    rows = (payload.get("data") or {}).get("result") or []
    videos: list[dict[str, Any]] = []
    for raw in rows:
        bvid = str(raw.get("bvid") or "").strip()
        title = _strip_html(raw.get("title"))[:90]
        if not bvid or not title:
            continue
        play = int(raw.get("play") or 0)
        guide_bonus = 2_000_000 if any(k in title for k in ("梗指南", "是什么梗", "科普", "是谁", "解析", "全解析")) else 0
        videos.append({
            "bvid": bvid,
            "title": title,
            "owner": _strip_html(raw.get("author"))[:32],
            "views": _fmt_count(play),
            "play_num": play,
            "desc": _strip_html(raw.get("description"))[:140],
            "pic": _normalize_pic_url(raw.get("pic")),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "_rank": play + guide_bonus,
        })
    videos.sort(key=lambda x: -int(x.get("_rank") or 0))
    chosen = videos[:limit]

    cover_dir = (root / "data" / "bili_kb" / "covers") if root is not None else None
    for idx, v in enumerate(chosen[:2]):
        try:
            det = _fetch_bilibili_sync(v["url"], timeout=4.2)
            if det:
                v["detail"] = det
        except Exception:
            pass
        if fetch_covers and cover_dir is not None and v.get("pic"):
            cpath = _download_cover_file(v["pic"], cover_dir / f"{v['bvid']}.jpg", proxy=proxy)
            if cpath is not None:
                v["cover_path"] = str(cpath)
    return chosen


def build_kb_distill_prompt(keyword: str, videos: list[dict[str, Any]], *, has_user_img: bool = False) -> tuple[str, str]:
    sys_p = (
        "[UTILITY_TASK]\n你是一个多模态图文记忆整理助手。请结合附带的封面图/表情包图片与下面的 B 站搜索结果（标题、简介、热评），"
        "提炼出一条精准的「视觉+文字」记忆卡片，以便未来聊天看到类似图片或提到相关词时能一眼认出。\n"
        "严格只输出一个 JSON 对象，不要包含 Markdown 代码块或多余文字：\n"
        '{"topic":"核心词/角色名(<=16字)","aliases":["常见别名1","别名2"],'
        '"visual":"纯客观画面外貌记忆点：发色、发型/呆毛、头饰/耳饰、服装颜色款式、标志性元素(30~70字)",'
        '"lore":"一句话概括该梗/角色的来源、含义与常见玩梗方式(30~80字)"}'
    )
    blocks: list[str] = [f"要记住的关键词/角色：{keyword}"]
    if has_user_img:
        blocks.append("（注意：第 1 张附带图是用户刚发来的参考图，请优先以用户图中的外貌特征为准；如果下方 B 站视频与用户图明显无关，请忽略无关视频！）")
    for i, v in enumerate(videos[:3], 1):
        det = str(v.get("detail") or "").strip()
        if det:
            blocks.append(f"[视频{i}] {det}")
        else:
            blocks.append(f"[视频{i}] 《{v.get('title')}》 UP:{v.get('owner')} ({v.get('views')}播) 简介:{v.get('desc')}")
    return sys_p, "\n\n".join(blocks)


def parse_kb_distill_json(raw_text: str, keyword: str, videos: list[dict[str, Any]]) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    m = re.search(r"\{.*\}", txt, re.S)
    obj: dict[str, Any] = {}
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            obj = {}
    top = videos[0] if videos else {}
    topic = str(obj.get("topic") or keyword).strip()[:28]
    aliases = [str(a).strip() for a in (obj.get("aliases") or []) if str(a).strip()]
    if keyword.strip() and keyword.strip() != topic and keyword.strip() not in aliases:
        aliases.insert(0, keyword.strip())
    visual = str(obj.get("visual") or "").strip()
    lore = str(obj.get("lore") or "").strip()
    if not lore and top:
        lore = f"B站热门梗/角色，相关视频《{top.get('title', '')[:40]}》({top.get('owner', '')})"
    return {
        "topic": topic,
        "aliases": aliases[:8],
        "visual": visual[:120],
        "lore": lore[:140],
        "bvid": str(top.get("bvid") or ""),
        "cover": str(top.get("cover_path") or ""),
        "updated_at": time.time(),
    }


def format_bili_kb_prompt_hint(root: Path, *, query_text: str = "", has_image: bool = False) -> str:
    """将已记住的 B 站图文梗注入系统提示词：看图时优先提供全量视觉速查，纯文字时按关键词+近期注入。"""
    items = load_bili_kb(root)
    if not items:
        return ""
    qlow = (query_text or "").strip().lower()
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    if has_image:
        # 发图/表情包时，优先注入所有含视觉特征的记忆卡片，让多模态模型一眼认出是谁！
        for it in items:
            if it.get("visual") or it.get("lore"):
                selected.append(it)
                seen.add(str(it["topic"]).lower())
                if len(selected) >= 16:
                    break
    else:
        for it in items:
            keys = [str(it.get("topic") or "").lower(), *(str(a).lower() for a in (it.get("aliases") or []))]
            if qlow and any(k and k in qlow for k in keys):
                selected.append(it)
                seen.add(str(it["topic"]).lower())
        for it in items[:5]:
            k = str(it.get("topic") or "").lower()
            if k not in seen:
                selected.append(it)
                seen.add(k)
            if len(selected) >= 8:
                break
    if not selected:
        return ""
    lines: list[str] = []
    for it in selected:
        al = f"（别名：{'/'.join(it['aliases'][:3])}）" if it.get("aliases") else ""
        vis = f" 视觉：{it['visual']}" if it.get("visual") else ""
        lor = f" 梗：{it['lore']}" if it.get("lore") else ""
        lines.append(f"- 【{it['topic']}】{al}{vis}{lor}")
    header = (
        "## 你在 B 站记住的图文角色与梗记忆（看图/表情包时先对照下面的视觉特征认人！如果图里正好是其中某个角色，一眼认出来自然吐槽或接梗，别认错成你自己）"
        if has_image
        else "## 你在 B 站查过并记住的梗与角色笔记（聊到相关词时自然接梗，不用生硬背书）"
    )
    return header + "\n" + "\n".join(lines)
