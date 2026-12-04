"""宿主机跨网桥接网关（绑定 0.0.0.0:8142，供 VMware 虚拟机调用本机 agy 额度与 Breeze+RVC）。

不修改 F:\\zuoc\\qq-bot 任何文件；仅限本机与私网/VMware 网段访问。
接口：
    GET  /health               -> 检查本机 agy CLI、Breeze(:8137) 与 RVC(:8141) 在线状态
    POST /v1/chat/completions  -> OpenAI 兼容聊天桥接，转发到宿主机官方 agy CLI 多模型池
    POST /synthesize           -> JSON {text, instruction, voice, rvc_enabled, rvc_pitch, convert_to_mp3}
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

BREEZE_URL = "http://127.0.0.1:8137/v1/audio/speech"
RVC_URL = "http://127.0.0.1:8141/convert"
RVC_HEALTH = "http://127.0.0.1:8141/health"

_AGY_LOCK = threading.Lock()
_AGY_LLM = None
_STARTED_AT = time.time()
_GPU_CACHE: tuple[float, dict] = (0.0, {})
_CHAT_CFG_LOCK = threading.Lock()
_CHAT_CFG: dict[str, str] | None = None
_VM_HB_LOCK = threading.Lock()
_VM_HB: dict = {"ts": 0.0, "channel": "", "chats": [], "ip": ""}
_VM_SYNC_TOKEN: int = 0
_BILI_SHARE_NOW_TOKEN: int = 0
_REL_REBUILD_TOKEN: int = 0
_REL_LOCK = threading.Lock()
_SING_LOCK = threading.Lock()
_AUDIO_JOB_LOCK = threading.Lock()
_AUDIO_JOB: dict = {
    "job_id": 0,
    "state": "idle",
    "kind": "",
    "title": "",
    "stage": "待机中",
    "progress": 0,
    "started_at": 0.0,
    "finished_at": 0.0,
    "duration_sec": 0.0,
    "timbre": "",
    "detail": "",
    "error": "",
    "has_audio": False,
}
_LAST_AUDIO_OUT: dict = {"bytes": b"", "ctype": "audio/wav", "job_id": 0}


def _estimate_wav_sec(wav_bytes: bytes) -> float:
    import wave

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            fr = wf.getframerate()
            return round(wf.getnframes() / float(fr), 2) if fr > 0 else 0.0
    except Exception:
        return 0.0


def begin_audio_job(kind: str, title: str, *, timbre: str = "", detail: str = "", stage: str = "准备中", progress: int = 5) -> int:
    with _AUDIO_JOB_LOCK:
        jid = int(_AUDIO_JOB.get("job_id") or 0) + 1
        _AUDIO_JOB.update({
            "job_id": jid,
            "state": "running",
            "kind": kind,
            "title": (title or "")[:36],
            "stage": stage,
            "progress": max(0, min(100, int(progress))),
            "started_at": time.time(),
            "finished_at": 0.0,
            "duration_sec": 0.0,
            "timbre": timbre,
            "detail": detail,
            "error": "",
        })
        return jid


def update_audio_job(job_id: int, *, progress: int | None = None, stage: str | None = None, title: str | None = None, detail: str | None = None) -> None:
    with _AUDIO_JOB_LOCK:
        if int(_AUDIO_JOB.get("job_id") or 0) != job_id or _AUDIO_JOB.get("state") != "running":
            return
        if progress is not None:
            _AUDIO_JOB["progress"] = max(0, min(100, int(progress)))
        if stage is not None:
            _AUDIO_JOB["stage"] = str(stage)[:60]
        if title:
            _AUDIO_JOB["title"] = str(title)[:36]
        if detail is not None:
            _AUDIO_JOB["detail"] = str(detail)[:40]


def finish_audio_job(
    job_id: int,
    *,
    ok: bool,
    stage: str = "",
    title: str = "",
    duration_sec: float = 0.0,
    detail: str = "",
    error: str = "",
    audio_bytes: bytes | None = None,
    ctype: str = "audio/wav",
) -> None:
    with _AUDIO_JOB_LOCK:
        if int(_AUDIO_JOB.get("job_id") or 0) != job_id:
            return
        _AUDIO_JOB["state"] = "done" if ok else "error"
        _AUDIO_JOB["progress"] = 100 if ok else int(_AUDIO_JOB.get("progress") or 0)
        _AUDIO_JOB["finished_at"] = time.time()
        if stage:
            _AUDIO_JOB["stage"] = stage[:60]
        if title:
            _AUDIO_JOB["title"] = title[:36]
        if duration_sec > 0:
            _AUDIO_JOB["duration_sec"] = round(float(duration_sec), 2)
        if detail:
            _AUDIO_JOB["detail"] = detail[:40]
        _AUDIO_JOB["error"] = (error or "")[:120]
        if ok and audio_bytes:
            _LAST_AUDIO_OUT["bytes"] = audio_bytes
            _LAST_AUDIO_OUT["ctype"] = ctype or "audio/wav"
            _LAST_AUDIO_OUT["job_id"] = job_id
            _AUDIO_JOB["has_audio"] = True


def get_audio_job_snapshot() -> dict:
    with _AUDIO_JOB_LOCK:
        snap = dict(_AUDIO_JOB)
        has_audio = bool(_LAST_AUDIO_OUT.get("bytes"))
    st = float(snap.get("started_at") or 0.0)
    ft = float(snap.get("finished_at") or 0.0)
    if snap.get("state") == "running" and st > 0:
        snap["elapsed_sec"] = round(max(0.0, time.time() - st), 1)
    elif st > 0 and ft >= st:
        snap["elapsed_sec"] = round(ft - st, 1)
    else:
        snap["elapsed_sec"] = 0.0
    snap["has_audio"] = has_audio
    return snap


def get_last_audio_output() -> tuple[bytes, str]:
    with _AUDIO_JOB_LOCK:
        return bytes(_LAST_AUDIO_OUT.get("bytes") or b""), str(_LAST_AUDIO_OUT.get("ctype") or "audio/wav")


def _rel_cache_path(root: Path | None = None) -> Path:
    return (root or ROOT_DIR) / "data" / "relationships_cache.json"


def _affinity_label_local(aff: int) -> str:
    if aff >= 80:
        return "极度偏爱/嘴硬心软"
    if aff >= 65:
        return "熟络信任/关系很铁"
    if aff >= 45:
        return "普通熟人/轻松拌嘴"
    if aff >= 25:
        return "略带嫌弃/有点冷淡"
    return "拉黑边缘/懒得搭理"


def load_relationships_cache(root: Path | None = None) -> dict:
    p = _rel_cache_path(root)
    with _REL_LOCK:
        if p.is_file():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                    return obj
            except Exception:
                pass
    return {"items": [], "updated_at": 0, "source": "", "pending_edits": []}


def _write_rel_cache_unlocked(obj: dict, root: Path | None = None) -> None:
    p = _rel_cache_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def save_relationships_from_vm(
    items: list[dict],
    *,
    ack_edit_id: int = 0,
    persona_growth: dict | None = None,
    root: Path | None = None,
) -> dict:
    with _REL_LOCK:
        cur = {"items": [], "updated_at": 0, "source": "", "pending_edits": [], "persona_growth": {}}
        p = _rel_cache_path(root)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cur.update(raw)
            except Exception:
                pass
        pending = [
            e for e in (cur.get("pending_edits") or [])
            if isinstance(e, dict) and int(e.get("edit_id") or 0) > int(ack_edit_id or 0)
        ]
        merged = [dict(it) for it in (items or []) if isinstance(it, dict)][:100]
        # 尚未被虚拟机确认落库的控制台微调覆盖在快照之上，防止 UI 短暂回弹闪烁
        for ed in pending:
            sid = str(ed.get("session_id") or "")
            subj = str(ed.get("subject") or "")
            aff_raw = ed.get("affinity")
            aff = None if aff_raw is None else max(0, min(100, int(aff_raw)))
            ang = ed.get("anger")
            clear_ai = bool(ed.get("clear_ai_profile"))
            clear_lore = bool(ed.get("clear_bond_lore"))
            clear_mirror = bool(ed.get("clear_style_mirror"))
            hit = False
            for it in merged:
                if str(it.get("session_id") or "") == sid and str(it.get("subject") or "") == subj:
                    if aff is not None:
                        it["affinity"] = aff
                        it["label"] = _affinity_label_local(aff)
                        it["last_event"] = "控制台手动调整"
                    if ang is not None:
                        it["anger"] = float(ang)
                    if clear_ai:
                        it["ai_profile"] = ""
                        it["ai_tags"] = []
                    if clear_lore:
                        it["bond_lore"] = ""
                    if clear_mirror:
                        it["style_mirror"] = ""
                    hit = True
                    break
            if not hit and sid and subj and aff is not None:
                merged.append({
                    "session_id": sid, "subject": subj, "affinity": aff,
                    "anger": 0.0 if ang is None else float(ang), "mood": "neutral",
                    "last_event": "控制台手动调整", "label": _affinity_label_local(aff),
                    "ai_profile": "", "ai_tags": [], "ai_updated_at": 0.0,
                    "updated_at": time.time(),
                })
        merged.sort(key=lambda x: (-int(x.get("affinity") or 0), -float(x.get("updated_at") or 0)))
        cur["items"] = merged
        if isinstance(persona_growth, dict):
            cur["persona_growth"] = persona_growth
        cur["updated_at"] = time.time()
        cur["source"] = "vm"
        cur["pending_edits"] = pending
        _write_rel_cache_unlocked(cur, root)
        return dict(cur)


def queue_relationship_edit(
    session_id: str,
    subject: str,
    affinity: int | None = None,
    *,
    anger: float | None = None,
    clear_ai_profile: bool = False,
    clear_bond_lore: bool = False,
    clear_style_mirror: bool = False,
    root: Path | None = None,
) -> dict:
    sid = (session_id or "").strip()
    subj = (subject or sid).strip()
    aff = None if affinity is None else max(0, min(100, int(affinity)))
    ang = None if anger is None else max(0.0, min(10.0, round(float(anger), 2)))
    with _REL_LOCK:
        cur = {"items": [], "updated_at": 0, "source": "", "pending_edits": []}
        p = _rel_cache_path(root)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cur.update(raw)
            except Exception:
                pass
        pending = list(cur.get("pending_edits") or [])
        prev_max = max((int(e.get("edit_id") or 0) for e in pending if isinstance(e, dict)), default=0)
        eid = max(int(time.time() * 1000), prev_max + 1)
        pending.append({
            "edit_id": eid, "session_id": sid, "subject": subj,
            "affinity": aff, "anger": ang, "clear_ai_profile": bool(clear_ai_profile),
            "clear_bond_lore": bool(clear_bond_lore), "clear_style_mirror": bool(clear_style_mirror),
        })
        cur["pending_edits"] = pending[-30:]
        items = list(cur.get("items") or [])
        hit = False
        for it in items:
            if str(it.get("session_id") or "") == sid and str(it.get("subject") or "") == subj:
                if aff is not None:
                    it["affinity"] = aff
                    it["label"] = _affinity_label_local(aff)
                    it["last_event"] = "控制台手动调整"
                if ang is not None:
                    it["anger"] = ang
                if clear_ai_profile:
                    it["ai_profile"] = ""
                    it["ai_tags"] = []
                if clear_bond_lore:
                    it["bond_lore"] = ""
                if clear_style_mirror:
                    it["style_mirror"] = ""
                it["updated_at"] = time.time()
                hit = True
                break
        if not hit and sid and subj and aff is not None:
            items.append({
                "session_id": sid, "subject": subj, "affinity": aff,
                "anger": 0.0 if ang is None else ang, "mood": "neutral",
                "last_event": "控制台手动调整", "label": _affinity_label_local(aff),
                "ai_profile": "", "ai_tags": [], "ai_updated_at": 0.0,
                "updated_at": time.time(),
            })
        items.sort(key=lambda x: (-int(x.get("affinity") or 0), -float(x.get("updated_at") or 0)))
        cur["items"] = items
        cur["updated_at"] = time.time()
        _write_rel_cache_unlocked(cur, root)
        return dict(cur)


def trigger_vm_sync_token() -> int:
    global _VM_SYNC_TOKEN
    with _VM_HB_LOCK:
        _VM_SYNC_TOKEN = max(_VM_SYNC_TOKEN + 1, int(time.time() * 1000))
        return _VM_SYNC_TOKEN


def get_vm_sync_token() -> int:
    with _VM_HB_LOCK:
        return _VM_SYNC_TOKEN


_PROACTIVE_TEST_LOCK = threading.Lock()
_PROACTIVE_TEST_STATE: dict = {"token": 0, "target": "", "kind": "auto"}


def trigger_proactive_test_token(target: str = "", kind: str = "auto") -> int:
    with _PROACTIVE_TEST_LOCK:
        tok = max(int(_PROACTIVE_TEST_STATE["token"]) + 1, int(time.time() * 1000))
        _PROACTIVE_TEST_STATE["token"] = tok
        _PROACTIVE_TEST_STATE["target"] = (target or "").strip()
        _PROACTIVE_TEST_STATE["kind"] = (kind or "auto").strip() or "auto"
        return tok


def get_proactive_test_state() -> dict:
    with _PROACTIVE_TEST_LOCK:
        return dict(_PROACTIVE_TEST_STATE)


def trigger_bili_share_now_token() -> int:
    global _BILI_SHARE_NOW_TOKEN
    with _VM_HB_LOCK:
        _BILI_SHARE_NOW_TOKEN = max(_BILI_SHARE_NOW_TOKEN + 1, int(time.time() * 1000))
        return _BILI_SHARE_NOW_TOKEN


def get_bili_share_now_token() -> int:
    with _VM_HB_LOCK:
        return _BILI_SHARE_NOW_TOKEN


def trigger_rel_rebuild_token() -> int:
    global _REL_REBUILD_TOKEN
    with _VM_HB_LOCK:
        _REL_REBUILD_TOKEN = max(_REL_REBUILD_TOKEN + 1, int(time.time() * 1000))
        return _REL_REBUILD_TOKEN


def get_rel_rebuild_token() -> int:
    with _VM_HB_LOCK:
        return _REL_REBUILD_TOKEN


def _record_vm_heartbeat(ip: str, *, channel: str = "", chats: list[str] | None = None) -> None:
    with _VM_HB_LOCK:
        _VM_HB["ts"] = time.time()
        _VM_HB["ip"] = ip or _VM_HB.get("ip", "")
        if channel:
            _VM_HB["channel"] = channel
        if chats is not None:
            _VM_HB["chats"] = [c for c in chats if c]


def get_vm_heartbeat_status() -> dict:
    with _VM_HB_LOCK:
        ts = float(_VM_HB.get("ts") or 0.0)
        age = (time.time() - ts) if ts > 0 else -1.0
        return {
            "online": (ts > 0 and age <= 18.0),
            "last_seen_sec": round(age, 1) if age >= 0 else -1,
            "channel": str(_VM_HB.get("channel") or ""),
            "chats": list(_VM_HB.get("chats") or []),
            "ip": str(_VM_HB.get("ip") or ""),
        }


def _read_dotenv_map(root: Path | None = None) -> dict[str, str]:
    env_p = (root or ROOT_DIR) / ".env"
    out: dict[str, str] = {}
    if not env_p.is_file():
        return out
    for line in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _get_chat_cfg(reload_env: bool = False) -> dict[str, str]:
    global _CHAT_CFG
    with _CHAT_CFG_LOCK:
        if _CHAT_CFG is None or reload_env:
            env = _read_dotenv_map()
            _CHAT_CFG = {
                "backend": (env.get("HOST_CHAT_BACKEND") or "agy").strip().lower(),
                "ds_api_base": (env.get("DEEPSEEK_API_BASE") or "https://api.deepseek.com/v1").strip().rstrip("/"),
                "ds_api_key": (env.get("DEEPSEEK_API_KEY") or "").strip(),
                "ds_model": (env.get("DEEPSEEK_MODEL") or "deepseek-chat").strip(),
            }
        return dict(_CHAT_CFG)


def _update_chat_cfg(**kwargs: str) -> dict[str, str]:
    cfg = _get_chat_cfg()
    with _CHAT_CFG_LOCK:
        assert _CHAT_CFG is not None
        for k, v in kwargs.items():
            if v is not None and k in _CHAT_CFG:
                _CHAT_CFG[k] = str(v).strip()
        if _CHAT_CFG["ds_api_base"]:
            _CHAT_CFG["ds_api_base"] = _CHAT_CFG["ds_api_base"].rstrip("/")
        return dict(_CHAT_CFG)


def _query_gpu_info() -> dict:
    global _GPU_CACHE
    now = time.time()
    if now - _GPU_CACHE[0] < 10.0 and _GPU_CACHE[1]:
        return _GPU_CACHE[1]
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2.5, check=False,
        )
        line = (proc.stdout or "").strip().splitlines()[0]
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 4:
            info = {
                "name": parts[0],
                "vram_used_mb": int(float(parts[1])),
                "vram_total_mb": int(float(parts[2])),
                "temp_c": int(float(parts[3])),
            }
            _GPU_CACHE = (now, info)
            return info
    except Exception:
        pass
    return {}


def _is_watchdog_alive() -> bool:
    pid_file = ROOT_DIR / "data" / "watchdog.pid"
    if not pid_file.is_file():
        return False
    raw = pid_file.read_text(encoding="ascii", errors="ignore").strip().splitlines()
    if not raw or not raw[0].strip().isdigit():
        return False
    pid_int = int(raw[0].strip())
    if sys.platform == "win32":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid_int)
            if handle:
                code = ctypes.c_ulong()
                ok = bool(k32.GetExitCodeProcess(handle, ctypes.byref(code)))
                k32.CloseHandle(handle)
                if ok:
                    return code.value == 259  # STILL_ACTIVE
        except Exception:
            pass
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid_int}", "/NH"],
            capture_output=True, timeout=2.5, check=False,
        )
        return str(pid_int).encode("ascii") in (proc.stdout or b"")
    except Exception:
        return False


def _is_allowed_client(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def _get_agy_llm():
    global _AGY_LLM
    with _AGY_LOCK:
        if _AGY_LLM is None:
            import atexit
            from bot.config import load_config
            from bot.llm.agy_cli import AgyCLILLM

            _AGY_LLM = AgyCLILLM(load_config(ROOT_DIR))
            atexit.register(_AGY_LLM.close_sync)
        return _AGY_LLM


_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)


def _save_data_url_image(url: str) -> Path | None:
    m = _DATA_URL_RE.match((url or "").strip())
    if not m:
        return None
    subtype = m.group(1).lower()
    ext = {"jpeg": ".jpg", "jpg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp"}.get(subtype, ".png")
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        return None
    if not raw or len(raw) > 10 * 1024 * 1024:
        return None
    img_dir = ROOT_DIR / "data" / "agy_sandbox" / "incoming_images"
    img_dir.mkdir(parents=True, exist_ok=True)
    out = img_dir / f"img_{uuid.uuid4().hex[:10]}{ext}"
    out.write_bytes(raw)
    # 若为多帧 GIF/WebP 动图，宿主机直接合成 2x2 带序号关键帧连环画供视觉模型看懂整段剧情
    if ext in {".gif", ".webp"}:
        try:
            from bot.media_tools import make_animated_storyboard

            sb = make_animated_storyboard(out, img_dir)
            if sb is not None and sb.is_file():
                out.unlink(missing_ok=True)
                out = sb
        except Exception:
            pass
    files = sorted((p for p in img_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[40:]:
        old.unlink(missing_ok=True)
    return out


def _save_input_audio(aud_obj: dict) -> Path | None:
    if not isinstance(aud_obj, dict):
        return None
    b64 = str(aud_obj.get("data") or "").strip()
    fmt = str(aud_obj.get("format") or "wav").strip().lower()
    ext = {"wav": ".wav", "mp3": ".mp3", "ogg": ".ogg", "m4a": ".m4a", "flac": ".flac"}.get(fmt, ".wav")
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception:
        return None
    if not raw or len(raw) > 12 * 1024 * 1024:
        return None
    media_dir = ROOT_DIR / "data" / "agy_sandbox" / "incoming_images"
    media_dir.mkdir(parents=True, exist_ok=True)
    out = media_dir / f"aud_{uuid.uuid4().hex[:10]}{ext}"
    out.write_bytes(raw)
    files = sorted((p for p in media_dir.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[40:]:
        old.unlink(missing_ok=True)
    return out


def chat_via_agy(req_obj: dict, llm=None) -> dict:
    from bot.models import ChatMessage

    messages = req_obj.get("messages") or []
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")

    sys_parts: list[str] = []
    conv: list[ChatMessage] = []
    for item in messages:
        role = str(item.get("role") or "user").strip().lower()
        raw_c = item.get("content")
        img_paths: list[Path] = []
        aud_paths: list[Path] = []
        if isinstance(raw_c, list):
            txt_parts: list[str] = []
            for p in raw_c:
                if not isinstance(p, dict):
                    continue
                ptype = str(p.get("type") or "").lower()
                if ptype == "image_url":
                    u = p.get("image_url")
                    url_str = u.get("url", "") if isinstance(u, dict) else str(u or "")
                    saved = _save_data_url_image(url_str)
                    if saved is not None:
                        img_paths.append(saved)
                elif ptype == "input_audio":
                    saved = _save_input_audio(p.get("input_audio") or {})
                    if saved is not None:
                        aud_paths.append(saved)
                else:
                    t = str(p.get("text") or "").strip()
                    if t:
                        txt_parts.append(t)
            content = "\n".join(txt_parts).strip()
        else:
            content = str(raw_c or "").strip()
        if not content and not img_paths and not aud_paths:
            continue
        if role == "system":
            if content:
                sys_parts.append(content)
        else:
            fallback = "[发送了一条语音消息]" if aud_paths and not img_paths else "[发送了一张图片]"
            conv.append(
                ChatMessage(
                    role="assistant" if role == "assistant" else "user",
                    content=content or fallback,
                    image_paths=img_paths,
                    audio_paths=aud_paths,
                )
            )

    if not conv:
        raise ValueError("no user/assistant messages provided")
    user_msg = conv[-1]
    req_session = str(req_obj.get("user") or "").strip()
    if req_session:
        user_msg.session_id = req_session
    history = conv[:-1]

    engine = llm or _get_agy_llm()
    req_model = str(req_obj.get("model") or "").strip()
    req_low = req_model.lower()
    is_non_agy_model = req_low.startswith(("deepseek", "ds/", "gpt-", "o1", "o3"))
    if req_model and req_low not in {"agy", "auto", "default"} and not is_non_agy_model and hasattr(engine, "set_primary_model"):
        engine.set_primary_model(req_model)

    res = asyncio.run(
        engine.generate(
            system_prompt="\n\n".join(sys_parts),
            history=history,
            user_message=user_msg,
        )
    )
    resp_obj: dict = {
        "id": f"chatcmpl-agy-{uuid.uuid4().hex[:10]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": res.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": res.text},
                "finish_reason": "stop",
            }
        ],
    }
    gen_paths = (res.raw_meta or {}).get("generated_images") or []
    encoded_gen: list[dict[str, str]] = []
    for raw_p in gen_paths[:2]:
        gp = Path(str(raw_p))
        if gp.is_file() and gp.stat().st_size <= 8 * 1024 * 1024:
            ext = gp.suffix.lower().lstrip(".")
            mime = f"image/{'jpeg' if ext == 'jpg' else (ext or 'png')}"
            encoded_gen.append({"mime": mime, "data": base64.b64encode(gp.read_bytes()).decode("ascii")})
    if encoded_gen:
        resp_obj["generated_images"] = encoded_gen
    return resp_obj


def _req_needs_multimodal(req_obj: dict) -> bool:
    for item in req_obj.get("messages") or []:
        raw_c = item.get("content")
        if isinstance(raw_c, list):
            for p in raw_c:
                if isinstance(p, dict) and str(p.get("type") or "").lower() in {"image_url", "input_audio"}:
                    return True
                low_t = str(p.get("text") or "").lower() if isinstance(p, dict) else ""
                if "[allow_image_gen]" in low_t or "[allow_web_search]" in low_t:
                    return True
        else:
            low_s = str(raw_c or "").lower()
            if "[allow_image_gen]" in low_s or "[allow_web_search]" in low_s:
                return True
    return False


def chat_via_deepseek(req_obj: dict, cfg: dict[str, str]) -> dict:
    base = (cfg.get("ds_api_base") or "https://api.deepseek.com/v1").rstrip("/")
    api_key = (cfg.get("ds_api_key") or "").strip()
    model = (cfg.get("ds_model") or "deepseek-chat").strip()
    if not api_key:
        raise ValueError("未配置 DEEPSEEK_API_KEY")
    clean_msgs: list[dict[str, str]] = []
    for item in req_obj.get("messages") or []:
        role = str(item.get("role") or "user").strip().lower()
        raw_c = item.get("content")
        if isinstance(raw_c, list):
            text = "\n".join(str(p.get("text") or "").strip() for p in raw_c if isinstance(p, dict) and p.get("text")).strip()
        else:
            text = str(raw_c or "").strip()
        if text:
            clean_msgs.append({"role": role if role in {"system", "user", "assistant"} else "user", "content": text})
    if not clean_msgs:
        raise ValueError("no messages for deepseek")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    payload: dict = {"model": model, "messages": clean_msgs, "stream": False}
    if "reasoner" not in model.lower():
        payload["temperature"] = 0.85
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = str(msg.get("content") or "").strip()
    if not content:
        raise RuntimeError("DeepSeek 返回了空内容")
    used = str(data.get("model") or model)
    out_obj: dict = {
        "id": str(data.get("id") or f"chatcmpl-ds-{uuid.uuid4().hex[:10]}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": f"ds/{used}",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }
    if isinstance(data.get("usage"), dict):
        out_obj["usage"] = data["usage"]
    return out_obj


def chat_dispatch(req_obj: dict) -> dict:
    cfg = _get_chat_cfg()
    if cfg.get("backend") == "deepseek" and cfg.get("ds_api_key"):
        if _req_needs_multimodal(req_obj):
            print("[host-gateway] 多模态/生图请求自动借用 agy 引擎处理", flush=True)
            return chat_via_agy(req_obj)
        try:
            return chat_via_deepseek(req_obj, cfg)
        except Exception as exc:
            print(f"[host-gateway] DeepSeek 调用异常，自动回退 agy: {exc}", flush=True)
            return chat_via_agy(req_obj)
    return chat_via_agy(req_obj)


def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    cand = Path.home() / "ffmpeg" / "bin" / "ffmpeg.exe"
    return str(cand) if cand.exists() else ""


def _http_post(url: str, data: bytes, content_type: str, timeout: int = 120) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": content_type}, method="POST"
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _collect_sync_files(root: Path | None = None) -> dict[str, Path]:
    """收集允许同步给虚拟机的代码、人设、表情包与虚拟机脚本（严禁包含 .env / data / logs / .git）。"""
    base = (root or ROOT_DIR).resolve()
    out: dict[str, Path] = {}
    for single in ("main.py", "requirements.txt"):
        p = base / single
        if p.is_file():
            out[single] = p
    for folder in ("bot", "config", "scripts/vm_guest"):
        d = base / folder
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(base).as_posix()
            parts = set(p.relative_to(base).parts)
            if "__pycache__" in parts or ".git" in parts or p.suffix.lower() in {".pyc", ".pyo"}:
                continue
            if p.name == ".env" or (p.name.startswith(".env.") and not p.name.endswith(".example")):
                continue
            out[rel] = p
    return out


def build_sync_manifest(root: Path | None = None) -> dict[str, str]:
    files = _collect_sync_files(root)
    return {
        rel: hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        for rel, p in files.items()
    }


def build_sync_bundle(paths: list[str] | None = None, root: Path | None = None) -> bytes:
    allowed = _collect_sync_files(root)
    chosen = [p for p in (paths or list(allowed.keys())) if p in allowed]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in chosen:
            zf.write(allowed[rel], arcname=rel)
    return buf.getvalue()


def load_host_group_settings(root: Path | None = None) -> dict:
    base = root or ROOT_DIR
    defaults: dict = {
        "group_at_only": True,
        "group_reply_mode": "at_only",
        "group_chime_in": True,
        "group_chime_level": "medium",
        "group_chime_prob": 0.40,
        "recall_catch_mode": "expose",
        "pat_reply_enabled": True,
        "split_reply": True,
        "voice_probability": 0.38,
        "sing_sep_quality": "balanced",
        "sing_mix_mode": "clear_bubble",
        "image_gen_daily_limit": 3,
        "bili_surf_group": True,
        "bili_surf_dm": True,
        "bili_auto_share": True,
        "bili_share_daily_limit": 2,
        "bili_share_target": "",
        "bili_share_at": "",
        "user_remarks": {},
        "user_profiles": {},
        "group_remarks": {},
        "group_notes": {},
        "updated_at": 0,
    }
    data_p = base / "data" / "group_settings.json"
    legacy_p = base / "config" / "group_settings.json"
    p = data_p if data_p.is_file() else legacy_p
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update(raw)
                if "group_reply_mode" not in raw:
                    defaults["group_reply_mode"] = "at_only" if defaults.get("group_at_only", True) else "free"
                if "group_chime_level" not in raw:
                    defaults["group_chime_level"] = "medium" if defaults.get("group_chime_in", True) else "off"
        except Exception:
            pass
    vp = base / "config" / "voice_style.json"
    if vp.is_file():
        try:
            vraw = json.loads(vp.read_text(encoding="utf-8"))
            if vraw.get("default_timbre"):
                defaults["default_timbre"] = str(vraw["default_timbre"])
            if vraw.get("voice_hotkey"):
                defaults["voice_hotkey"] = str(vraw["voice_hotkey"]).strip().lower()
        except Exception:
            pass
    af = base / "data" / "audio_override.flag"
    if af.is_file():
        raw_a = af.read_text(encoding="ascii", errors="ignore").strip().splitlines()
        if raw_a:
            parts = raw_a[0].strip().split("|")
            mode = parts[0].lower()
            exp = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if mode in {"on", "off"} and (exp == 0 or time.time() <= exp):
                defaults["audio_mode"] = mode
    from bot.bili_kb import get_bili_kb_mtime

    defaults["vm_sync_token"] = get_vm_sync_token()
    defaults["bili_share_now_token"] = get_bili_share_now_token()
    defaults["rel_profile_refresh_token"] = get_rel_rebuild_token()
    defaults["bili_kb_updated_at"] = get_bili_kb_mtime(base)
    defaults["rel_pending_count"] = len(load_relationships_cache(base).get("pending_edits") or [])
    pp = base / "config" / "proactive.json"
    if pp.is_file():
        try:
            defaults["proactive_config"] = json.loads(pp.read_text(encoding="utf-8-sig"))
            defaults["proactive_mtime"] = round(pp.stat().st_mtime, 3)
        except Exception:
            pass
    defaults["proactive_test"] = get_proactive_test_state()
    return defaults


def handle_host_control(action: str, root: Path | None = None) -> tuple[bool, str, bool]:
    """处理来自私网/虚拟机的宿主机远程控制指令；返回 (ok, 提示文本, 是否需要退出以触发看门狗重启)。"""
    act = (action or "").strip().lower()
    data_dir = (root or ROOT_DIR) / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    flag = data_dir / "audio_override.flag"
    if act == "restart":
        return True, "宿主机网关正在重启，看门狗将在 15 秒内自动拉起最新版本~", True
    if act == "audio_on":
        expire = int(time.time() + 7200)
        flag.write_text(f"on|{expire}\n", encoding="ascii")
        return True, "已下发「临时开启音频」指令（有效期 2 小时），看门狗将在 15 秒内后台隐藏唤醒 Breeze + RVC~", False
    if act == "audio_off":
        expire = int(time.time() + 7200)
        flag.write_text(f"off|{expire}\n", encoding="ascii")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(urllib.request.Request("http://127.0.0.1:8143/unload", data=b"{}", method="POST"), timeout=1.0).close()
        except Exception:
            pass
        return True, "已下发「临时关闭音频」指令（有效期 2 小时），看门狗将在 15 秒内关闭 Breeze + RVC 释放显存~", False
    if act == "audio_auto":
        flag.unlink(missing_ok=True)
        return True, "已恢复音频自动作息计划（01:00–08:00 休眠省显存，08:00 自动唤醒）。", False
    return False, f"未知控制指令：{act}（可选：restart / audio_on / audio_off / audio_auto）", False


def _probe_port(port: int) -> bool:
    import socket

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def _trim_tail_ghost_breath(pcm: "object", sr: int) -> "object":
    """裁掉自回归 TTS 句尾「主语音结束 -> 静音停顿 -> 突然吸一下气」的弱气声残留，同时绝不误伤正常收尾字。"""
    import numpy as np

    n = pcm.shape[0]
    if n < int(sr * 0.6):
        return pcm
    mono = pcm if pcm.ndim == 1 else pcm.mean(axis=1)
    win = max(1, int(sr * 0.02))  # 20ms 帧
    n_frames = n // win
    if n_frames < 20:
        return pcm
    frames = mono[: n_frames * win].reshape(n_frames, win)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    peak = np.max(np.abs(frames), axis=1)

    # 1. 先定位尾部最后一个非极静音帧
    active = np.where((rms > 0.004) | (peak > 0.015))[0]
    if active.size == 0:
        return pcm
    end_idx = int(active[-1])

    # 2. 从尾部往前扫描：若最后一段独立微弱孤岛（时长<=0.5s、rms<0.038、peak<0.13）前有 >=100ms 静音，则判定为幽灵吸气并裁掉
    for _ in range(2):
        island_start = end_idx
        while island_start > 0 and (rms[island_start - 1] > 0.0035 or peak[island_start - 1] > 0.014):
            island_start -= 1
        island_len = end_idx - island_start + 1
        island_max_rms = float(np.max(rms[island_start : end_idx + 1]))
        island_max_pk = float(np.max(peak[island_start : end_idx + 1]))
        # 向前找静音间隔与前一段主语音结束位置
        gap_start = island_start
        while gap_start > 0 and rms[gap_start - 1] <= 0.004 and peak[gap_start - 1] <= 0.015:
            gap_start -= 1
        gap_len = island_start - gap_start
        # 仅当孤岛在最后 1.4s 内、前面确有主语音、静音间隔>=100ms(5帧) 且孤岛微弱短促时才裁掉
        near_tail = (n_frames - island_start) <= int(1.4 / 0.02)
        if near_tail and gap_start > 5 and gap_len >= 5 and island_len <= 25 and island_max_rms < 0.038 and island_max_pk < 0.13:
            end_idx = gap_start - 1
            continue
        break

    # 保留约 90ms 自然余韵，同时裁掉过长无意义尾静音
    keep_samples = min(n, (end_idx + 1) * win + int(sr * 0.09))
    if keep_samples < n - int(sr * 0.12):
        return pcm[:keep_samples]
    return pcm


def _polish_voice_bubble_wav(wav_bytes: bytes, *, volume_gain: float = 1.0, lead_silence_ms: float = 0.0) -> bytes:
    """为日常聊天语音去句尾幽灵吸气，做情绪音量微调，并加轻微首尾柔化淡入淡出与极微弱室温底噪(-60dBFS)。"""
    import wave

    try:
        import numpy as np
    except Exception:
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nch, sw, sr, nframes = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
            if sw != 2 or sr < 8000 or nframes < 160:
                return wav_bytes
            raw = wf.readframes(nframes)
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if nch > 1:
            pcm = pcm.reshape(-1, nch)
        pcm = _trim_tail_ghost_breath(pcm, sr)
        vg = max(0.75, min(1.20, float(volume_gain or 1.0)))
        if abs(vg - 1.0) >= 0.02:
            pcm = pcm * vg
            over = np.abs(pcm) > 0.92
            if np.any(over):
                pcm[over] = np.sign(pcm[over]) * (0.92 + 0.07 * np.tanh((np.abs(pcm[over]) - 0.92) / 0.07))
        n = pcm.shape[0]
        rng = np.random.default_rng()
        noise = rng.normal(0.0, 0.0009, size=pcm.shape).astype(np.float32)
        # 简易滑动平滑让底噪偏暖低频，避免高频白噪沙沙声
        if n > 4:
            noise[1:] = 0.65 * noise[1:] + 0.35 * noise[:-1]
            noise[2:] = 0.70 * noise[2:] + 0.30 * noise[:-2]
        out = pcm + noise
        fi = min(int(sr * 0.008), n // 4)
        fo = min(int(sr * 0.028), n // 4)
        if fi > 1:
            ramp = np.linspace(0.0, 1.0, fi, dtype=np.float32)
            out[:fi] *= ramp if nch == 1 else ramp[:, None]
        if fo > 1:
            ramp = np.linspace(1.0, 0.0, fo, dtype=np.float32)
            out[-fo:] *= ramp if nch == 1 else ramp[:, None]
        # 按需在句首补前导静音，防止微信按住快捷键启动录音瞬间吞掉第一个字
        lead_n = int(sr * max(0.0, float(lead_silence_ms)) / 1000.0)
        if lead_n > 0:
            lead = np.zeros((lead_n, nch) if nch > 1 else (lead_n,), dtype=np.float32)
            out = np.concatenate([lead, out], axis=0)
        out_i16 = np.clip(out * 32767.0, -32768.0, 32767.0).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wo:
            wo.setnchannels(nch)
            wo.setsampwidth(2)
            wo.setframerate(sr)
            wo.writeframes(out_i16.tobytes())
        return buf.getvalue()
    except Exception:
        return wav_bytes


def _pick_breeze_cfg_scale(instruction: str, explicit: object = None) -> float:
    """为 Breeze-TTS-2 选定自然的情绪引导强度（默认 1.0 等于无引导、朗读发平）。"""
    if explicit is not None and str(explicit).strip() != "":
        try:
            v = float(explicit)
            if v > 0:
                return round(max(1.0, min(4.0, v)), 2)
        except Exception:
            pass
    ins = (instruction or "").strip()
    if not ins:
        return 1.0
    if any(k in ins for k in ("温柔", "疲惫", "犯困", "慵懒", "轻声", "倦意", "冷淡")):
        return 1.0
    if any(k in ins for k in ("炸毛", "撒娇", "开心", "活泼", "笑意", "俏皮", "得意", "眉飞色舞")):
        return 1.2
    return 1.1


def _ensure_tts_terminal_punct(text: str) -> str:
    """补齐聊天口语缺失的句末标点，避免 TTS 读到结尾缺乏自然收尾语调。"""
    s = (text or "").strip()
    if len(s) < 6 or s[-1] in "。！？!?…~～":
        return s
    q_cues = ("怎么", "干嘛", "干啥", "为啥", "什么", "几点", "哪", "是不是", "有没有", "能不能", "好不好", "对不对", "还不错")
    if s.endswith(("吗", "么", "呢", "啥", "谁", "咋")) or (s.endswith(("吧", "嘛", "呀", "啊")) and any(q in s for q in q_cues)):
        return s + "？"
    return s + "。"


def synthesize_audio(req_obj: dict, *, on_progress=None) -> tuple[bytes, str, float]:
    import random
    from urllib.parse import urlencode
    from bot.voice.pipeline import clean_text_for_tts
    from bot.voice.prosody import apply_pcm_prosody, shape_text_for_natural_prosody

    raw_text = str(req_obj.get("text") or "").strip()
    if not raw_text:
        raise ValueError("empty text")
    mood_hint = str(req_obj.get("mood") or "").strip() or None
    text = shape_text_for_natural_prosody(
        _ensure_tts_terminal_punct(clean_text_for_tts(raw_text) or raw_text),
        mood=mood_hint,
    )
    instruction = str(req_obj.get("instruction") or "").strip()
    cfg_scale = _pick_breeze_cfg_scale(instruction, req_obj.get("cfg_scale"))
    seed_raw = req_obj.get("seed")
    seed = int(seed_raw) if (seed_raw is not None and str(seed_raw).strip().lstrip("-").isdigit()) else random.randint(1, 2_000_000)
    if callable(on_progress):
        on_progress(18, "Breeze TTS 文本转语音")
    breeze_body = json.dumps(
        {
            "model": str(req_obj.get("tts_model") or "tts-1"),
            "input": text,
            "voice": str(req_obj.get("voice") or "dafeiyu"),
            "response_format": "wav",
            "instructions": instruction,
            "cfg_scale": cfg_scale,
            "seed": seed,
        }
    ).encode("utf-8")

    wav = b""
    for attempt in range(4):
        try:
            wav = _http_post(BREEZE_URL, breeze_body, "application/json")
            break
        except Exception as exc:
            if "409" in str(exc) and attempt < 3:
                time.sleep(2.0)
                continue
            raise

    pause_scale = float(req_obj.get("pause_scale") or 1.0)
    volume_gain = float(req_obj.get("volume_gain") or 1.0)
    # 仅在 RVC 前做纯静音段停顿微调（绝不对人声主体跑简易 WSOLA 变速，防止破坏中文辅音清晰度导致口齿不清）
    if abs(pause_scale - 1.0) >= 0.03:
        wav = apply_pcm_prosody(wav, speed=1.0, pause_scale=pause_scale, volume_gain=1.0)

    if req_obj.get("rvc_enabled", True) and _probe_port(8141):
        if callable(on_progress):
            on_progress(62, "RVC 声线转换")
        raw_pitch = req_obj.get("rvc_pitch")
        pitch_delta = int(req_obj.get("pitch_delta") or 0)
        auto_oct = bool(req_obj["rvc_auto_octave"]) if "rvc_auto_octave" in req_obj else (raw_pitch is None)
        base_pitch = int(raw_pitch or 0)
        rvc_model = str(req_obj.get("rvc_model") or "").strip()
        if auto_oct and base_pitch == 0 and rvc_model and (Path(r"F:\rvc\RVC模型库\06_男声") / f"{rvc_model}.pth").is_file():
            base_pitch = -12
        pitch = base_pitch + pitch_delta
        rms_mix = float(req_obj.get("rvc_rms_mix") if req_obj.get("rvc_rms_mix") is not None else 0.25)
        protect = float(req_obj.get("rvc_protect") if req_obj.get("rvc_protect") is not None else 0.45)
        deesser = float(req_obj.get("rvc_deesser") if req_obj.get("rvc_deesser") is not None else 0.25)
        filter_radius = int(req_obj.get("rvc_filter_radius") if req_obj.get("rvc_filter_radius") is not None else 1)
        params: dict[str, str] = {
            "pitch": str(pitch),
            "rms_mix": f"{max(0.0, min(1.0, rms_mix)):.2f}",
            "protect": f"{max(0.0, min(0.5, protect)):.2f}",
            "deesser": f"{max(0.0, min(1.0, deesser)):.2f}",
            "filter_radius": str(max(0, min(7, filter_radius))),
        }
        if req_obj.get("rvc_index_rate") is not None:
            params["index_rate"] = f"{max(0.0, min(1.0, float(req_obj['rvc_index_rate']))):.2f}"
        if rvc_model:
            params["model"] = rvc_model
        rvc_url = f"{RVC_URL}?{urlencode(params)}"
        try:
            wav = _http_post(rvc_url, wav, "application/octet-stream")
        except Exception:
            pass

    wav = _polish_voice_bubble_wav(wav, volume_gain=volume_gain, lead_silence_ms=180.0)
    dur_sec = _estimate_wav_sec(wav)
    if req_obj.get("convert_to_mp3", True):
        if callable(on_progress):
            on_progress(88, "音频编码封装输出")
        ffmpeg = _find_ffmpeg()
        if ffmpeg:
            with tempfile.TemporaryDirectory() as td:
                w_in = Path(td) / "in.wav"
                m_out = Path(td) / "out.mp3"
                w_in.write_bytes(wav)
                proc = subprocess.run(
                    [ffmpeg, "-y", "-i", str(w_in), "-b:a", "96k", str(m_out)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if proc.returncode == 0 and m_out.exists():
                    return m_out.read_bytes(), "audio/mpeg", dur_sec
    return wav, "audio/wav", dur_sec


def _resolve_sing_timbre(req_timbre: str = "") -> tuple[str, str]:
    """根据 voice_style.json 返回 (音色名, RVC 模型 stem)。"""
    vp = ROOT_DIR / "config" / "voice_style.json"
    timbre = (req_timbre or "").strip()
    rvc_model = ""
    if vp.is_file():
        try:
            vraw = json.loads(vp.read_text(encoding="utf-8"))
            if not timbre:
                timbre = str(vraw.get("default_timbre") or "").strip()
            profs = vraw.get("timbre_profiles") or {}
            if timbre in profs and isinstance(profs[timbre], dict):
                rvc_model = str(profs[timbre].get("rvc_model") or "").strip()
            elif timbre:
                rvc_model = timbre
        except Exception:
            pass
    return timbre or "默认", rvc_model


class GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def _send(self, code: int, body: bytes, ctype: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for hk, hv in (extra_headers or {}).items():
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not _is_allowed_client(self.client_address[0]):
            self.send_error(403)
            return
        if self.path.startswith("/health"):
            agy_ok = False
            agy_models: list[str] = []
            active_sessions: list[str] = []
            try:
                llm = _get_agy_llm()
                agy_ok = Path(llm.agy_bin).exists() or bool(shutil.which(llm.agy_bin))
                agy_models = list(llm.models)
                with llm._pool_lock:
                    active_sessions = [k for k, w in llm._workers.items() if w.alive]
            except Exception:
                pass
            chat_cfg = _get_chat_cfg()
            payload = {
                "ok": agy_ok or _probe_port(8137) or bool(chat_cfg.get("ds_api_key")),
                "agy_ready": agy_ok,
                "agy_models": agy_models,
                "chat_backend": chat_cfg.get("backend", "agy"),
                "ds_model": chat_cfg.get("ds_model", "deepseek-chat"),
                "active_sessions": active_sessions,
                "breeze_8137": _probe_port(8137),
                "rvc_8141": _probe_port(8141),
                "watchdog_alive": _is_watchdog_alive(),
                "vm_bot": get_vm_heartbeat_status(),
                "uptime_sec": int(time.time() - _STARTED_AT),
                "gpu": _query_gpu_info(),
                "audio_job": get_audio_job_snapshot(),
            }
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/audio_status"):
            self._send(200, json.dumps(get_audio_job_snapshot(), ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/last_audio"):
            raw_a, ctype_a = get_last_audio_output()
            if not raw_a:
                self._send(404, b'{"ok":false,"message":"no audio"}', "application/json")
                return
            self._send(200, raw_a, ctype_a)
            return
        if self.path.startswith("/host/relationships"):
            data = load_relationships_cache()
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/bili_kb"):
            from bot.bili_kb import get_bili_kb_mtime, load_bili_kb_raw

            data = {"items": load_bili_kb_raw(ROOT_DIR), "updated_at": get_bili_kb_mtime(ROOT_DIR)}
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/usage"):
            from bot.usage_stats import get_usage_summary

            cooling: dict[str, int] = {}
            try:
                if _AGY_LLM is not None:
                    now_t = time.time()
                    for m, until in getattr(_AGY_LLM, "_cooldown_until", {}).items():
                        rem = int(until - now_t)
                        if rem > 0:
                            cooling[m] = rem
            except Exception:
                pass
            data = get_usage_summary(ROOT_DIR, cooling=cooling)
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/group_settings"):
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            if (qs.get("bot_alive") or [""])[0] == "1":
                ch_name = (qs.get("channel") or [""])[0]
                raw_chats = (qs.get("chats") or [""])[0]
                chat_list = [x.strip() for x in raw_chats.split(",") if x.strip()] if raw_chats else None
                _record_vm_heartbeat(self.client_address[0], channel=ch_name, chats=chat_list)
            data = load_host_group_settings()
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/vm_log"):
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            try:
                n_lines = max(10, min(300, int((qs.get("lines") or ["100"])[0])))
            except Exception:
                n_lines = 100
            lp = ROOT_DIR / "logs" / "vm_bot.log"
            lines_out: list[str] = []
            mtime_val = 0.0
            if lp.is_file():
                try:
                    mtime_val = lp.stat().st_mtime
                    lines_out = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-n_lines:]
                except Exception:
                    pass
            body = json.dumps({"ok": True, "lines": lines_out, "updated_at": mtime_val}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json")
            return
        if self.path.startswith("/sync/manifest"):
            manifest = build_sync_manifest()
            body = json.dumps({"ok": True, "count": len(manifest), "files": manifest}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json")
            return
        self.send_error(404)

    def do_POST(self):
        if not _is_allowed_client(self.client_address[0]):
            self.send_error(403)
            return
        if self.path.startswith("/host/vm_log"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                raw_lines = req_obj.get("lines") if isinstance(req_obj.get("lines"), list) else []
                clean_lines = [str(x).rstrip("\r\n") for x in raw_lines[-200:]]
                lp = ROOT_DIR / "logs" / "vm_bot.log"
                lp.parent.mkdir(parents=True, exist_ok=True)
                tmp = lp.with_suffix(".tmp")
                tmp.write_text("\n".join(clean_lines) + ("\n" if clean_lines else ""), encoding="utf-8")
                tmp.replace(lp)
                self._send(200, json.dumps({"ok": True, "count": len(clean_lines)}).encode("utf-8"), "application/json")
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/relationships/set"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                raw_aff = req_obj.get("affinity")
                data = queue_relationship_edit(
                    str(req_obj.get("session_id") or ""),
                    str(req_obj.get("subject") or ""),
                    (None if raw_aff is None else int(raw_aff)),
                    anger=(None if req_obj.get("anger") is None else float(req_obj.get("anger"))),
                    clear_ai_profile=bool(req_obj.get("clear_ai_profile")),
                    clear_bond_lore=bool(req_obj.get("clear_bond_lore")),
                    clear_style_mirror=bool(req_obj.get("clear_style_mirror")),
                )
                self._send(200, json.dumps({"ok": True, **data}, ensure_ascii=False).encode("utf-8"), "application/json")
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/relationships"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                items = req_obj.get("items") if isinstance(req_obj.get("items"), list) else []
                ack_id = int(req_obj.get("ack_edit_id") or 0)
                pg = req_obj.get("persona_growth") if isinstance(req_obj.get("persona_growth"), dict) else None
                data = save_relationships_from_vm(items, ack_edit_id=ack_id, persona_growth=pg)
                self._send(200, json.dumps({"ok": True, "pending_edits": data.get("pending_edits") or []}, ensure_ascii=False).encode("utf-8"), "application/json")
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/usage/reset"):
            from bot.usage_stats import reset_today_usage

            data = reset_today_usage(ROOT_DIR)
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/bili_kb"):
            try:
                from bot.bili_kb import get_bili_kb_mtime, merge_bili_kb_items

                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                items = req_obj.get("items") if isinstance(req_obj.get("items"), list) else []
                merged = merge_bili_kb_items(ROOT_DIR, items)
                body = json.dumps({"ok": True, "items": merged, "updated_at": get_bili_kb_mtime(ROOT_DIR)}, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json")
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if self.path.startswith("/host/control"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                act = str(req_obj.get("action") or "").strip().lower()
                if act == "set_model":
                    target_m = str(req_obj.get("model") or "").strip()
                    if not target_m:
                        self._send(400, json.dumps({"ok": False, "message": "缺少 model 参数"}, ensure_ascii=False).encode("utf-8"), "application/json")
                        return
                    _update_chat_cfg(backend="agy")
                    llm = _get_agy_llm()
                    chosen = llm.set_primary_model(target_m)
                    print(f"[host-gateway] 热切换主力模型 -> {chosen} (候选链: {llm.models})", flush=True)
                    body = json.dumps({"ok": True, "model": chosen, "models": list(llm.models), "message": f"网关已实时切换主力模型为 {chosen}"}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                if act == "sync_vm":
                    tok = trigger_vm_sync_token()
                    print(f"[host-gateway] 已下发虚拟机远程代码同步指令 token={tok}", flush=True)
                    body = json.dumps({"ok": True, "token": tok, "message": "已通知虚拟机拉取最新代码并重启（约 5 秒内自动执行，无需在微信发 /update）。"}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                if act == "bili_share_now":
                    tok = trigger_bili_share_now_token()
                    print(f"[host-gateway] 已下发主动推 B 站视频指令 token={tok}", flush=True)
                    body = json.dumps({"ok": True, "token": tok, "message": "已通知虚拟机立刻刷一条新鲜 B 站视频发卡片并 @你（约 5~10 秒送达）。"}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                if act == "proactive_test_now":
                    p_tgt = str(req_obj.get("target") or "").strip()
                    p_kind = str(req_obj.get("kind") or "auto").strip() or "auto"
                    tok = trigger_proactive_test_token(p_tgt, p_kind)
                    print(f"[host-gateway] 已下发主动冒泡实测指令 token={tok} target={p_tgt or '默认'} kind={p_kind}", flush=True)
                    body = json.dumps({"ok": True, "token": tok, "message": f"已通知虚拟机立刻向「{p_tgt or '默认活跃会话'}」发一次 {p_kind} 冒泡（约 5 秒内送达）。"}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                if act == "rel_rebuild_profiles":
                    tok = trigger_rel_rebuild_token()
                    print(f"[host-gateway] 已下发批量提炼 AI 印象档案指令 token={tok}", flush=True)
                    body = json.dumps({"ok": True, "token": tok, "message": "已通知虚拟机根据历史聊天记录为每个人提炼专属 AI 印象档案（约 10~15 秒后自动回传）。"}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                if act == "set_deepseek":
                    upd: dict[str, str] = {}
                    if req_obj.get("activate"):
                        upd["backend"] = "deepseek"
                    if req_obj.get("api_base") is not None:
                        upd["ds_api_base"] = str(req_obj.get("api_base") or "")
                    if req_obj.get("api_key"):
                        upd["ds_api_key"] = str(req_obj.get("api_key") or "")
                    if req_obj.get("model") is not None:
                        upd["ds_model"] = str(req_obj.get("model") or "deepseek-chat")
                    cur = _update_chat_cfg(**upd)
                    print(f"[host-gateway] 热更新 DeepSeek 配置 backend={cur['backend']} model={cur['ds_model']}", flush=True)
                    body = json.dumps({"ok": True, "backend": cur["backend"], "ds_model": cur["ds_model"]}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json")
                    return
                ok, msg, should_exit = handle_host_control(act)
                body = json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8")
                self._send(200 if ok else 400, body, "application/json")
                if should_exit:
                    print("[host-gateway] 收到远程 restart 指令，0.6s 后退出等待看门狗自动拉起...", flush=True)

                    def _clean_exit() -> None:
                        try:
                            if _AGY_LLM is not None:
                                _AGY_LLM.close_sync()
                        finally:
                            os._exit(0)

                    threading.Timer(0.6, _clean_exit).start()
            except Exception as exc:
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
        if self.path.startswith("/media/video_storyboard"):
            try:
                from bot.media_tools import make_video_storyboard

                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > 25 * 1024 * 1024:
                    self._send(400, b"video size invalid (max 25MB)", "text/plain; charset=utf-8")
                    return
                raw_vid = self.rfile.read(length)
                with tempfile.TemporaryDirectory() as td:
                    td_p = Path(td)
                    v_in = td_p / "clip.mp4"
                    v_in.write_bytes(raw_vid)
                    sb = make_video_storyboard(v_in, td_p, ffmpeg_bin=_find_ffmpeg())
                    if sb is None or not sb.is_file():
                        self._send(422, b"failed to extract video frames", "text/plain; charset=utf-8")
                        return
                    jpg = sb.read_bytes()
                print(f"[host-gateway] /media/video_storyboard OK ({len(raw_vid)}B -> {len(jpg)}B)", flush=True)
                self._send(200, jpg, "image/jpeg")
            except Exception as exc:
                print(f"[host-gateway] /media/video_storyboard ERR: {exc}", flush=True)
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
        if self.path.startswith("/sync/bundle"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                req_paths = req_obj.get("paths") if isinstance(req_obj, dict) else None
                zbytes = build_sync_bundle(req_paths if isinstance(req_paths, list) else None)
                print(
                    f"[host-gateway] /sync/bundle OK {len(req_paths) if isinstance(req_paths, list) else 'all'} files ({len(zbytes)}B)",
                    flush=True,
                )
                self._send(200, zbytes, "application/zip")
            except Exception as exc:
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
        if self.path.startswith("/v1/chat/completions") or self.path.startswith("/chat/completions"):
            if self.client_address[0] not in {"127.0.0.1", "::1"}:
                _record_vm_heartbeat(self.client_address[0])
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8"))
                t0 = time.time()
                result = chat_dispatch(req_obj)
                gen_n = len(result.get("generated_images") or [])
                try:
                    from bot.usage_stats import estimate_messages_tokens, estimate_tokens, record_chat_usage

                    u = result.get("usage") if isinstance(result.get("usage"), dict) else {}
                    in_t = int(u.get("prompt_tokens") or 0)
                    out_t = int(u.get("completion_tokens") or 0)
                    if in_t <= 0:
                        in_t = estimate_messages_tokens(req_obj.get("messages") or [])
                    if out_t <= 0:
                        reply_txt = str(((result.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                        out_t = estimate_tokens(reply_txt)
                    record_chat_usage(
                        ROOT_DIR,
                        model=str(result.get("model") or ""),
                        in_tokens=in_t,
                        out_tokens=out_t,
                        gen_images=gen_n,
                    )
                except Exception:
                    pass
                print(
                    f"[host-gateway] /chat OK model={result.get('model')} gen_imgs={gen_n} ({time.time()-t0:.1f}s)",
                    flush=True,
                )
                self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"), "application/json")
            except Exception as exc:
                low_e = str(exc).lower()
                if any(k in low_e for k in ("429", "quota", "resource_exhausted")):
                    try:
                        from bot.usage_stats import record_quota_429

                        record_quota_429(ROOT_DIR)
                    except Exception:
                        pass
                print(f"[host-gateway] /chat ERR: {exc}", flush=True)
                err_body = json.dumps({"error": {"message": str(exc)}}, ensure_ascii=False).encode("utf-8")
                self._send(500, err_body, "application/json")
            return
        if self.path.startswith("/sing"):
            import urllib.parse as _up

            if not _probe_port(8141):
                err = json.dumps(
                    {"ok": False, "code": "rvc_offline", "message": "RVC 语音服务 (:8141) 当前休眠或未运行"},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send(503, err, "application/json")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                query = str(req_obj.get("query") or "").strip()
                raw_pitch = req_obj.get("pitch")
                pitch = None if raw_pitch is None else max(-12, min(12, int(raw_pitch)))
                timbre, rvc_model = _resolve_sing_timbre(str(req_obj.get("timbre") or ""))
                gs_cur = load_host_group_settings(ROOT_DIR)
                sep_quality = str(
                    req_obj.get("sep_quality") or gs_cur.get("sing_sep_quality") or "balanced"
                ).strip().lower()
                if sep_quality not in {"balanced", "ultra"}:
                    sep_quality = "balanced"
                mix_mode = str(
                    req_obj.get("mix_mode") or gs_cur.get("sing_mix_mode") or "clear_bubble"
                ).strip().lower()
                if mix_mode not in {"clear_bubble", "acappella", "vinyl_mp4"}:
                    mix_mode = "clear_bubble"
                t0 = time.time()
                from bot.voice.sing import sing_song_sync

                q_lbl = "极致 · Mel-Band" if sep_quality == "ultra" else "均衡 · BS-Roformer"
                jid = begin_audio_job(
                    "sing",
                    query or "随机翻唱",
                    timbre=timbre,
                    detail=q_lbl,
                    stage="启动翻唱引擎",
                    progress=5,
                )
                try:
                    with _SING_LOCK:
                        wav_bytes, meta = sing_song_sync(
                            ROOT_DIR,
                            query=query,
                            rvc_model=rvc_model,
                            pitch=pitch,
                            rvc_base="http://127.0.0.1:8141",
                            ffmpeg_bin=_find_ffmpeg() or "",
                            sep_quality=sep_quality,
                            on_progress=lambda p, st: update_audio_job(jid, progress=p, stage=st),
                            mix_mode=mix_mode,
                            timbre_label=timbre,
                        )
                    out_fmt = str(meta.get("format") or "wav").lower()
                    out_ctype = "video/mp4" if out_fmt == "mp4" else "audio/wav"
                    dur_v = float(meta.get("duration") or (_estimate_wav_sec(wav_bytes) if out_fmt == "wav" else 0.0))
                    preview_bytes = meta.pop("preview_wav", None) or wav_bytes
                    preview_ctype = "audio/wav" if (out_fmt == "wav" or preview_bytes is not wav_bytes) else out_ctype
                    finish_audio_job(
                        jid,
                        ok=True,
                        stage="翻唱输出完成",
                        title=str(meta.get("title") or query or "随机翻唱"),
                        duration_sec=dur_v,
                        detail=q_lbl,
                        audio_bytes=preview_bytes,
                        ctype=preview_ctype,
                    )
                except Exception as exc_s:
                    finish_audio_job(jid, ok=False, stage="翻唱生成失败", error=str(exc_s))
                    raise
                try:
                    from bot.usage_stats import record_voice_usage

                    record_voice_usage(ROOT_DIR)
                except Exception:
                    pass
                print(
                    f"[host-gateway] /sing OK title={meta.get('title')} dur={meta.get('duration')}s "
                    f"src={meta.get('source')} sep={meta.get('sep_engine') or sep_quality} "
                    f"timbre={timbre} pitch={meta.get('pitch'):+d} fmt={out_fmt} mode={mix_mode} ({time.time()-t0:.1f}s)",
                    flush=True,
                )
                hdrs = {
                    "X-Sing-Title": _up.quote(str(meta.get("title") or query), safe=""),
                    "X-Sing-Query": _up.quote(str(meta.get("query") or query), safe=""),
                    "X-Sing-Source": _up.quote(str(meta.get("source") or ""), safe=""),
                    "X-Sing-Duration": str(meta.get("duration") or ""),
                    "X-Sing-Pitch": str(meta.get("pitch") or 0),
                    "X-Sing-Timbre": _up.quote(timbre, safe=""),
                    "X-Sing-Quality": sep_quality,
                    "X-Sing-Format": out_fmt,
                    "X-Sing-Mix-Mode": mix_mode,
                }
                self._send(200, wav_bytes, out_ctype, extra_headers=hdrs)
            except Exception as exc:
                print(f"[host-gateway] /sing ERR: {exc}", flush=True)
                err = json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False).encode("utf-8")
                self._send(500, err, "application/json")
            return
        if not self.path.startswith("/synthesize"):
            self.send_error(404)
            return
        jid_tts = 0
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req_obj = json.loads(self.rfile.read(length).decode("utf-8"))
            t0 = time.time()
            tts_txt = str(req_obj.get("text") or "").strip()
            tts_timbre = str(req_obj.get("timbre") or req_obj.get("rvc_model") or "默认").strip()
            jid_tts = begin_audio_job(
                "tts",
                tts_txt[:22] or "语音回复",
                timbre=tts_timbre,
                detail="Breeze + RVC" if req_obj.get("rvc_enabled", True) else "Breeze",
                stage="准备语音合成",
                progress=8,
            )
            audio, ctype, dur_s = synthesize_audio(
                req_obj,
                on_progress=lambda p, st: update_audio_job(jid_tts, progress=p, stage=st),
            )
            finish_audio_job(
                jid_tts,
                ok=True,
                stage="语音输出完成",
                duration_sec=dur_s,
                audio_bytes=audio,
                ctype=ctype,
            )
            try:
                from bot.usage_stats import record_voice_usage

                record_voice_usage(ROOT_DIR)
            except Exception:
                pass
            print(f"[host-gateway] /synthesize OK {ctype} {len(audio)}B ({time.time()-t0:.1f}s)", flush=True)
            self._send(200, audio, ctype)
        except Exception as exc:
            if jid_tts:
                finish_audio_job(jid_tts, ok=False, stage="语音合成失败", error=str(exc))
            print(f"[host-gateway] /synthesize ERR: {exc}", flush=True)
            self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")


def _bg_warmup() -> None:
    try:
        llm = _get_agy_llm()
        ok, info, cost = llm.warmup()
        if ok:
            print(f"[host-gateway] agy 预热完成 model={info} ({cost:.1f}s)，首条消息免冷启动", flush=True)
        else:
            print(f"[host-gateway] agy 预热未完成: {info} ({cost:.1f}s)", flush=True)
    except Exception as exc:
        print(f"[host-gateway] agy 预热跳过: {exc}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Host Unified Gateway (agy CLI + Breeze/RVC)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8142)
    args = parser.parse_args()
    os.environ.setdefault("PYTHONUTF8", "1")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    print(f"[host-gateway] 监听 {args.host}:{args.port} -> agy CLI + Breeze(:8137) + RVC(:8141)", flush=True)
    threading.Thread(target=_bg_warmup, daemon=True).start()
    ThreadingHTTPServer((args.host, args.port), GatewayHandler).serve_forever()


if __name__ == "__main__":
    main()
