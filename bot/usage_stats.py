"""宿主机网关额度与用量统计（按日/按模型持久化到 data/usage_stats.json，支持 DeepSeek 余额查询）。"""
from __future__ import annotations

import datetime as _dt
import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


def estimate_tokens(text: str) -> int:
    """估算中英混合文本 Token 数（中文约 1.5 字/tok，英文约 4 字符/tok）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk * 0.72 + other * 0.28))


def estimate_messages_tokens(messages: list[Any]) -> int:
    """估算 OpenAI messages 列表输入 Token（绝不把图片/音频 Base64 字节当成文本计数）。"""
    total = 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            total += estimate_tokens(c)
        elif isinstance(c, list):
            for part in c:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").lower()
                if ptype == "text":
                    total += estimate_tokens(str(part.get("text") or ""))
                elif ptype == "image_url":
                    total += 260
                elif ptype == "input_audio":
                    total += 160
    return total


def _today_str() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d")


def _empty_day() -> dict[str, Any]:
    return {
        "chat_calls": 0,
        "agy_calls": 0,
        "ds_calls": 0,
        "image_gen": 0,
        "voice_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "quota_429": 0,
        "by_model": {},
    }


def _stats_path(root: Path) -> Path:
    return root / "data" / "usage_stats.json"


def _load_unlocked(root: Path) -> dict[str, Any]:
    p = _stats_path(root)
    if p.is_file():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("days"), dict):
                return obj
        except Exception:
            pass
    return {"days": {}, "total": _empty_day()}


def _save_unlocked(root: Path, obj: dict[str, Any]) -> None:
    p = _stats_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 仅保留近 30 天明细防止文件膨胀
    days = obj.get("days") or {}
    if len(days) > 30:
        for old_k in sorted(days.keys())[:-30]:
            days.pop(old_k, None)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _bump_bucket(
    bucket: dict[str, Any],
    *,
    model: str,
    is_ds: bool,
    in_tok: int,
    out_tok: int,
    gen_imgs: int,
) -> None:
    bucket["chat_calls"] = int(bucket.get("chat_calls", 0)) + 1
    key_b = "ds_calls" if is_ds else "agy_calls"
    bucket[key_b] = int(bucket.get(key_b, 0)) + 1
    bucket["image_gen"] = int(bucket.get("image_gen", 0)) + max(0, int(gen_imgs))
    bucket["input_tokens"] = int(bucket.get("input_tokens", 0)) + max(0, int(in_tok))
    bucket["output_tokens"] = int(bucket.get("output_tokens", 0)) + max(0, int(out_tok))
    if model:
        bm = bucket.setdefault("by_model", {})
        cur = bm.setdefault(model, {"calls": 0, "in_tok": 0, "out_tok": 0})
        cur["calls"] = int(cur.get("calls", 0)) + 1
        cur["in_tok"] = int(cur.get("in_tok", 0)) + max(0, int(in_tok))
        cur["out_tok"] = int(cur.get("out_tok", 0)) + max(0, int(out_tok))


def record_chat_usage(
    root: Path,
    *,
    model: str,
    in_tokens: int,
    out_tokens: int,
    gen_images: int = 0,
) -> None:
    is_ds = (model or "").lower().startswith("ds/") or "deepseek" in (model or "").lower()
    day = _today_str()
    with _LOCK:
        obj = _load_unlocked(root)
        d = obj["days"].setdefault(day, _empty_day())
        t = obj.setdefault("total", _empty_day())
        _bump_bucket(d, model=model, is_ds=is_ds, in_tok=in_tokens, out_tok=out_tokens, gen_imgs=gen_images)
        _bump_bucket(t, model=model, is_ds=is_ds, in_tok=in_tokens, out_tok=out_tokens, gen_imgs=gen_images)
        _save_unlocked(root, obj)


def record_voice_usage(root: Path) -> None:
    day = _today_str()
    with _LOCK:
        obj = _load_unlocked(root)
        d = obj["days"].setdefault(day, _empty_day())
        t = obj.setdefault("total", _empty_day())
        d["voice_calls"] = int(d.get("voice_calls", 0)) + 1
        t["voice_calls"] = int(t.get("voice_calls", 0)) + 1
        _save_unlocked(root, obj)


def record_quota_429(root: Path) -> None:
    day = _today_str()
    with _LOCK:
        obj = _load_unlocked(root)
        d = obj["days"].setdefault(day, _empty_day())
        t = obj.setdefault("total", _empty_day())
        d["quota_429"] = int(d.get("quota_429", 0)) + 1
        t["quota_429"] = int(t.get("quota_429", 0)) + 1
        _save_unlocked(root, obj)


def get_usage_summary(root: Path, *, cooling: dict[str, int] | None = None) -> dict[str, Any]:
    today = _today_str()
    with _LOCK:
        obj = _load_unlocked(root)
    days_map: dict[str, dict] = obj.get("days") or {}
    today_data = dict(_empty_day(), **(days_map.get(today) or {}))
    total_data = dict(_empty_day(), **(obj.get("total") or {}))

    trend: list[dict[str, Any]] = []
    now_d = _dt.date.today()
    for offset in range(6, -1, -1):
        ds = (now_d - _dt.timedelta(days=offset)).strftime("%Y-%m-%d")
        row = days_map.get(ds) or {}
        trend.append({
            "date": ds[5:],
            "calls": int(row.get("chat_calls", 0)),
            "tokens": int(row.get("input_tokens", 0)) + int(row.get("output_tokens", 0)),
        })
    return {
        "date": today,
        "today": today_data,
        "total": total_data,
        "trend": trend,
        "cooling": cooling or {},
    }


def reset_today_usage(root: Path) -> dict[str, Any]:
    today = _today_str()
    with _LOCK:
        obj = _load_unlocked(root)
        obj.setdefault("days", {})[today] = _empty_day()
        _save_unlocked(root, obj)
    return get_usage_summary(root)


def query_deepseek_balance(api_base: str, api_key: str, timeout: float = 6.0) -> tuple[bool, str]:
    key = (api_key or "").strip()
    if not key:
        return False, "未配置 Key"
    base = (api_base or "https://api.deepseek.com/v1").strip().rstrip("/")
    if base.endswith("/v1"):
        root_url = base[:-3]
    elif base.endswith("/chat/completions"):
        root_url = base.rsplit("/v1", 1)[0]
    else:
        root_url = base
    req = urllib.request.Request(
        f"{root_url}/user/balance",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        infos = data.get("balance_infos") or []
        if infos:
            parts = []
            for item in infos[:2]:
                cur = str(item.get("currency") or "CNY")
                sym = "¥" if cur == "CNY" else ("$" if cur == "USD" else cur + " ")
                parts.append(f"{sym}{item.get('total_balance', '0')}")
            return True, " / ".join(parts)
        return False, "接口不支持查余额"
    except Exception as exc:
        return False, f"暂不支持 ({type(exc).__name__})"
