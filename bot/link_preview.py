from __future__ import annotations

import gzip
import hashlib
import html
import http.cookiejar
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\）\)]+", re.IGNORECASE)
_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AVID_RE = re.compile(r"/video/av(\d+)", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_META_TAG_RE = re.compile(r"<meta\s+[^>]+>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_WX_VAR_DESC_RE = re.compile(r'var\s+msg_desc\s*=\s*["\']([^"\']+)["\']')
_WX_VAR_NICK_RE = re.compile(r'var\s+nickname\s*=\s*htmlDecode\("([^"]+)"\)|var\s+nickname\s*=\s*["\']([^"\']+)["\']')

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BILI_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cookie": "buvid3=infoc",
}
_BILI_COOKIE_LOCK = threading.Lock()
_BILI_COOKIE_CACHE: dict[str, Any] = {"cookie": "", "img_key": "", "sub_key": "", "ts": 0.0}
_WBI_MIXIN_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


def get_bili_proxy() -> str:
    """B 站接口默认直连防海外代理触发 -412，仅显式配置 BILI_PROXY 时走指定代理。"""
    return (os.environ.get("BILI_PROXY") or "").strip()


def _refresh_bili_visitor_state(*, force_refresh: bool = False) -> None:
    now = time.time()
    with _BILI_COOKIE_LOCK:
        need_fetch = (
            force_refresh
            or not _BILI_COOKIE_CACHE["cookie"]
            or not _BILI_COOKIE_CACHE["img_key"]
            or (now - float(_BILI_COOKIE_CACHE["ts"])) > 21600.0
        )
    if not need_fetch:
        return
    proxy = get_bili_proxy()
    jar = http.cookiejar.CookieJar()
    handlers: list[Any] = [urllib.request.HTTPCookieProcessor(jar)]
    handlers.append(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        if proxy
        else urllib.request.ProxyHandler({})
    )
    opener = urllib.request.build_opener(*handlers)
    base_hdr = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
    b3, b4, img_key, sub_key = "", "", "", ""
    try:
        req = urllib.request.Request("https://api.bilibili.com/x/frontend/finger/spi", headers=base_hdr)
        with opener.open(req, timeout=5.0) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="replace")).get("data") or {}
        b3 = str(d.get("b_3") or "").strip()
        b4 = str(d.get("b_4") or "").strip()
    except Exception:
        pass
    try:
        nav_hdr = dict(base_hdr)
        if b3:
            nav_hdr["Cookie"] = f"buvid3={b3}; buvid4={b4}" if b4 else f"buvid3={b3}"
        req2 = urllib.request.Request("https://api.bilibili.com/x/web-interface/nav", headers=nav_hdr)
        with opener.open(req2, timeout=5.0) as resp2:
            nd = json.loads(resp2.read().decode("utf-8", errors="replace")).get("data") or {}
        wbi = nd.get("wbi_img") or {}
        iu = str(wbi.get("img_url") or "")
        su = str(wbi.get("sub_url") or "")
        if iu and su:
            img_key = iu.rsplit("/", 1)[-1].split(".")[0]
            sub_key = su.rsplit("/", 1)[-1].split(".")[0]
    except Exception:
        pass
    ck_map: dict[str, str] = {}
    for c in jar:
        if c.name and c.value:
            ck_map[c.name] = c.value
    if b3:
        ck_map["buvid3"] = b3
    if b4:
        ck_map["buvid4"] = b4
    cookie_str = "; ".join(f"{k}={v}" for k, v in ck_map.items())
    with _BILI_COOKIE_LOCK:
        if cookie_str:
            _BILI_COOKIE_CACHE["cookie"] = cookie_str
        if img_key and sub_key:
            _BILI_COOKIE_CACHE["img_key"] = img_key
            _BILI_COOKIE_CACHE["sub_key"] = sub_key
        if cookie_str or (img_key and sub_key):
            _BILI_COOKIE_CACHE["ts"] = now


def get_bili_headers(
    *, force_refresh: bool = False, referer: str = "https://www.bilibili.com/"
) -> dict[str, str]:
    """获取带有效访客 Cookie（buvid3/buvid4 + nav 访客态）的 B 站 GET 请求头，不含多余 Origin。"""
    _refresh_bili_visitor_state(force_refresh=force_refresh)
    hdr = dict(_BILI_HEADERS)
    if referer:
        hdr["Referer"] = referer
    with _BILI_COOKIE_LOCK:
        if _BILI_COOKIE_CACHE["cookie"]:
            hdr["Cookie"] = str(_BILI_COOKIE_CACHE["cookie"])
    return hdr


def sign_bili_wbi_params(params: dict[str, Any], *, force_refresh: bool = False) -> str:
    """为 B 站 WBI 接口参数计算 wts + w_rid 签名，返回完整 URL query string（密钥缺失时退回普通编码）。"""
    _refresh_bili_visitor_state(force_refresh=force_refresh)
    with _BILI_COOKIE_LOCK:
        img_key = str(_BILI_COOKIE_CACHE.get("img_key") or "")
        sub_key = str(_BILI_COOKIE_CACHE.get("sub_key") or "")
    clean: dict[str, str] = {}
    for k, v in (params or {}).items():
        if v is None:
            continue
        clean[str(k)] = re.sub(r"[!'()*]", "", str(v))
    if not (img_key and sub_key):
        return urllib.parse.urlencode(clean)
    raw_key = img_key + sub_key
    mixin = "".join(raw_key[i] for i in _WBI_MIXIN_TAB if i < len(raw_key))[:32]
    clean["wts"] = str(int(time.time()))
    ordered = sorted(clean.items())
    qs = urllib.parse.urlencode(ordered, safe="", quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((qs + mixin).encode("utf-8")).hexdigest()
    return f"{qs}&w_rid={w_rid}"


def extract_first_url(text: str) -> str:
    m = _URL_RE.search(text or "")
    if not m:
        return ""
    return m.group(0).rstrip(".,;!?。，；！？）】」》")


_BLOCKED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in net for net in _BLOCKED_NETS)


def _is_public_url(url: str) -> bool:
    """拒绝私网/回环地址（兼容代理 TUN 198.18.x.x Fake-IP），防止群友发内网链接探测宿主机。"""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            return not _is_blocked_ip(ip)
        except ValueError:
            pass
        try:
            for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP):
                ip = ipaddress.ip_address(info[4][0])
                if _is_blocked_ip(ip):
                    return False
        except OSError:
            return True
        return True
    except Exception:
        return False


def _fmt_count(n: Any) -> str:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return ""
    if v >= 10000:
        return f"{v / 10000:.1f}万"
    return str(v)


def _fmt_duration(sec: Any) -> str:
    try:
        s = max(0, int(sec))
    except (TypeError, ValueError):
        return ""
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m:02d}:{r:02d}"


def parse_html_metadata(raw_html: str) -> dict[str, str]:
    """从网页头部提取 title / og:title / og:description / 公众号简介，零外部依赖。"""
    metas: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(raw_html or ""):
        attrs = {k.lower(): html.unescape(v1 or v2 or "").strip() for k, v1, v2 in _ATTR_RE.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if key and content and key not in metas:
            metas[key] = content
    title = metas.get("og:title") or metas.get("twitter:title") or ""
    if not title:
        mt = _TITLE_RE.search(raw_html or "")
        if mt:
            title = html.unescape(re.sub(r"\s+", " ", mt.group(1))).strip()
    desc = metas.get("og:description") or metas.get("description") or metas.get("twitter:description") or ""
    if not desc:
        md = _WX_VAR_DESC_RE.search(raw_html or "")
        if md:
            desc = html.unescape(md.group(1)).strip()
    author = metas.get("author") or ""
    if not author:
        mn = _WX_VAR_NICK_RE.search(raw_html or "")
        if mn:
            author = html.unescape(mn.group(1) or mn.group(2) or "").strip()
    return {"title": title[:120], "desc": desc[:260], "author": author[:40]}


def format_bilibili_view(data: dict[str, Any]) -> str:
    """将 B 站 view API 的 data 字段格式化为简洁可读的视频详情摘要。"""
    if not isinstance(data, dict) or not data.get("title"):
        return ""
    title = str(data.get("title") or "").strip()[:100]
    owner = str((data.get("owner") or {}).get("name") or "").strip()
    tname = str(data.get("tname") or "").strip()
    dur = _fmt_duration(data.get("duration"))
    stat = data.get("stat") or {}
    views = _fmt_count(stat.get("view"))
    likes = _fmt_count(stat.get("like"))
    desc = re.sub(r"\s+", " ", str(data.get("desc") or "")).strip()
    dyn = re.sub(r"\s+", " ", str(data.get("dynamic") or "")).strip()
    if desc in {"-", "无"}:
        desc = ""
    parts = [f"标题：{title}"]
    meta_bits = []
    if owner:
        meta_bits.append(f"UP主：{owner}")
    if tname:
        meta_bits.append(f"分区：{tname}")
    if dur:
        meta_bits.append(f"时长：{dur}")
    if views:
        meta_bits.append(f"播放：{views}" + (f" / 点赞：{likes}" if likes else ""))
    if meta_bits:
        parts.append(" | ".join(meta_bits))
    if desc:
        parts.append(f"简介：{desc[:220]}")
    if dyn and dyn != desc and dyn not in title:
        parts.append(f"动态附言：{dyn[:140]}")
    return "\n".join(parts)


def _build_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read_decoded_resp(resp: Any, limit: int = 65536) -> str:
    """稳健读取 HTTP 响应体：兼容 gzip 压缩与 GBK/GB18030 中文网页编码。"""
    raw_bytes = resp.read(limit)
    cenc = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in cenc or raw_bytes[:2] == b"\x1f\x8b":
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except Exception:
            pass
    ctype = str(resp.headers.get("Content-Type") or "")
    m_cs = re.search(r"charset=([a-zA-Z0-9_-]+)", ctype, re.IGNORECASE)
    enc = m_cs.group(1) if m_cs else ""
    if not enc:
        head_ascii = raw_bytes[:1024].decode("ascii", errors="ignore")
        m_meta = re.search(r'charset=["\']?([a-zA-Z0-9_-]+)', head_ascii, re.IGNORECASE)
        enc = m_meta.group(1) if m_meta else "utf-8"
    try:
        return raw_bytes.decode(enc, errors="replace")
    except LookupError:
        return raw_bytes.decode("utf-8", errors="replace")


def _resolve_bilibili_id(url: str, opener: urllib.request.OpenerDirector, timeout: float) -> tuple[str, str]:
    """解析 b23.tv 短链或 bilibili.com 链接，返回 (bvid, aid)。"""
    mb = _BVID_RE.search(url)
    ma = _AVID_RE.search(url)
    if mb or ma:
        return (mb.group(1) if mb else ""), (ma.group(1) if ma else "")
    req = urllib.request.Request(url, headers={"User-Agent": _UA}, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl() or ""
    if final_url and not _is_public_url(final_url):
        return "", ""
    mb = _BVID_RE.search(final_url)
    ma = _AVID_RE.search(final_url)
    return (mb.group(1) if mb else ""), (ma.group(1) if ma else "")


def _fetch_bilibili_hot_comments(aid: Any, opener: urllib.request.OpenerDirector, timeout: float = 2.2) -> list[str]:
    if not aid:
        return []
    try:
        req = urllib.request.Request(
            f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={aid}&mode=3&ps=3",
            headers=get_bili_headers(),
        )
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(_read_decoded_resp(resp, 65536))
        replies = ((payload.get("data") or {}).get("replies") or [])[:3]
        out: list[str] = []
        for r in replies:
            msg = re.sub(r"\s+", " ", str(((r.get("content") or {}).get("message")) or "")).strip()
            likes = _fmt_count(r.get("like"))
            if msg:
                out.append(f"「{msg[:75]}」" + (f"({likes}赞)" if likes else ""))
        return out
    except Exception:
        return []


def _fetch_bilibili_sync(url: str, timeout: float = 4.5) -> str:
    opener = _build_opener(get_bili_proxy())
    bvid, aid = _resolve_bilibili_id(url, opener, timeout)
    if not bvid and not aid:
        return ""
    query = f"bvid={bvid}" if bvid else f"aid={aid}"
    api_url = f"https://api.bilibili.com/x/web-interface/view?{query}"
    req = urllib.request.Request(api_url, headers=get_bili_headers())
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(_read_decoded_resp(resp, 262144))
    if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
        vdata = payload["data"]
        base_txt = format_bilibili_view(vdata)
        extras: list[str] = []
        pages = vdata.get("pages") or []
        if isinstance(pages, list) and len(pages) > 1:
            parts = [str(p.get("part") or "").strip() for p in pages[:4] if p.get("part")]
            if parts:
                extras.append("分P：" + " / ".join(parts))
        hots = _fetch_bilibili_hot_comments(vdata.get("aid") or aid, opener, min(2.2, timeout))
        if hots:
            extras.append("热评：" + " | ".join(hots))
        return (base_txt + "\n" + "\n".join(extras)) if extras else base_txt
    return ""


def _fetch_youtube_sync(url: str, timeout: float = 4.0, proxy: str = "") -> str:
    opener = _build_opener(proxy)
    enc = urllib.parse.quote(url, safe="")
    req = urllib.request.Request(
        f"https://www.youtube.com/oembed?url={enc}&format=json",
        headers={"User-Agent": _UA},
    )
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(_read_decoded_resp(resp, 32768))
    title = str(data.get("title") or "").strip()
    author = str(data.get("author_name") or "").strip()
    if not title:
        return ""
    return f"标题：{title}" + (f"\n作者：{author}" if author else "")


def _fetch_generic_page_sync(url: str, timeout: float = 4.0, proxy: str = "") -> str:
    opener = _build_opener(proxy)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl() or ""
        if final_url and not _is_public_url(final_url):
            return ""
        ctype = str(resp.headers.get("Content-Type") or "").lower()
        if ctype and not any(k in ctype for k in ("text/html", "application/xhtml", "text/plain")):
            return ""
        raw = _read_decoded_resp(resp, 65536)
    meta = parse_html_metadata(raw)
    if not meta["title"] and not meta["desc"]:
        return ""
    lines = []
    if meta["title"]:
        lines.append(f"标题：{meta['title']}")
    if meta["author"]:
        lines.append(f"作者：{meta['author']}")
    if meta["desc"] and meta["desc"] != meta["title"]:
        lines.append(f"简介：{meta['desc']}")
    body_snip = extract_article_body(raw, max_chars=460)
    if body_snip and body_snip not in (meta["desc"] or "") and len(body_snip) >= 40:
        lines.append(f"正文摘录：{body_snip}")
    return "\n".join(lines)


def fetch_link_preview_sync(url: str, *, timeout: float = 4.5, proxy: str = "") -> str:
    """拉取 B 站 / YouTube / 公众号 / 网页的视频或文章简介（带私网防护与严格超时）。"""
    clean_url = (url or "").strip()
    if not clean_url or not _is_public_url(clean_url):
        return ""
    host = (urllib.parse.urlparse(clean_url).hostname or "").lower()
    try:
        if any(d in host for d in ("bilibili.com", "b23.tv")):
            try:
                res = _fetch_bilibili_sync(clean_url, timeout=timeout)
                if res:
                    return res
            except Exception as exc_b:
                logger.debug("[link] B站 API 抓取失败，降级抓网页元数据: %s", exc_b)
        if any(d in host for d in ("youtube.com", "youtu.be")):
            try:
                res = _fetch_youtube_sync(clean_url, timeout=timeout, proxy=proxy)
                if res:
                    return res
            except Exception as exc_y:
                logger.debug("[link] YouTube oEmbed 失败，降级抓网页元数据: %s", exc_y)
        return _fetch_generic_page_sync(clean_url, timeout=timeout, proxy=proxy)
    except Exception as exc:
        logger.debug("[link] 抓取链接简介跳过 (%s): %s", host, exc)
        return ""


_STRIP_TAG_RE = re.compile(r"<(?:script|style|noscript|svg)[^>]*>.*?</(?:script|style|noscript|svg)>", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_JS_CONTENT_RE = re.compile(r'<div[^>]+id=["\']js_content["\'][^>]*>(.*?)</div>\s*(?:<script|<div[^>]+class=["\']ct_mpda)', re.DOTALL | re.IGNORECASE)
_P_TAG_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL | re.IGNORECASE)


def extract_article_body(raw_html: str, max_chars: int = 2400) -> str:
    """从公众号或普通新闻网页 HTML 中提取干净正文片段，供「太长不看」深度总结使用。"""
    cleaned = _STRIP_TAG_RE.sub(" ", raw_html or "")
    m_wx = _JS_CONTENT_RE.search(cleaned)
    block = m_wx.group(1) if m_wx else cleaned
    paras = []
    for p in _P_TAG_RE.findall(block):
        t = html.unescape(re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", p))).strip()
        if len(t) >= 8:
            paras.append(t)
    if paras:
        return "\n".join(paras)[:max_chars]
    plain = html.unescape(re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", block))).strip()
    return plain[:max_chars]


def fetch_tldr_source_sync(url: str, *, timeout: float = 6.0, proxy: str = "", max_chars: int = 2400) -> str:
    """「太长不看」深度内容抓取：B 站补抓分 P/标签+完整简介，公众号/网页抽取正文。"""
    clean_url = (url or "").strip()
    if not clean_url or not _is_public_url(clean_url):
        return ""
    host = (urllib.parse.urlparse(clean_url).hostname or "").lower()
    try:
        if any(d in host for d in ("bilibili.com", "b23.tv")):
            opener = _build_opener(get_bili_proxy())
            bvid, aid = _resolve_bilibili_id(clean_url, opener, timeout)
            if not bvid and not aid:
                return ""
            q = f"bvid={bvid}" if bvid else f"aid={aid}"
            bili_hdr = get_bili_headers()
            req = urllib.request.Request(
                f"https://api.bilibili.com/x/web-interface/view?{q}",
                headers=bili_hdr,
            )
            with opener.open(req, timeout=timeout) as resp:
                data = (json.loads(_read_decoded_resp(resp, 262144)) or {}).get("data") or {}
            lines = [format_bilibili_view(data)] if data else []
            pages = [str(p.get("part") or "").strip() for p in (data.get("pages") or [])[:8] if isinstance(p, dict)]
            if len(pages) > 1:
                lines.append("分P目录：" + " / ".join(pages))
            if bvid:
                try:
                    treq = urllib.request.Request(
                        f"https://api.bilibili.com/x/tag/archive/tags?bvid={bvid}",
                        headers=bili_hdr,
                    )
                    with opener.open(treq, timeout=3.0) as tresp:
                        tdata = (json.loads(_read_decoded_resp(tresp, 32768)) or {}).get("data") or []
                    tags = [str(x.get("tag_name") or "").strip() for x in tdata[:8] if isinstance(x, dict) and x.get("tag_name")]
                    if tags:
                        lines.append("标签：" + "、".join(tags))
                except Exception:
                    pass
            return "\n".join(x for x in lines if x)[:max_chars]

        opener = _build_opener(proxy)
        req = urllib.request.Request(
            clean_url,
            headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
            if final_url and not _is_public_url(final_url):
                return ""
            raw = _read_decoded_resp(resp, 262144)
        meta = parse_html_metadata(raw)
        body = extract_article_body(raw, max_chars=max_chars - 240)
        head = "\n".join(x for x in (f"标题：{meta['title']}" if meta["title"] else "", f"作者：{meta['author']}" if meta["author"] else "") if x)
        return f"{head}\n正文：\n{body}".strip()[:max_chars]
    except Exception as exc:
        logger.debug("[tldr] 深度抓取失败 (%s): %s", host, exc)
        return ""
