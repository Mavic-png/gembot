"""氢基米控制台后端：无弹窗状态检测与脚本流式执行（仅用标准库）。"""
from __future__ import annotations

import datetime as _dt
import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Callable

ROOT_DIR = Path(__file__).resolve().parent.parent
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def read_dotenv(root: Path = ROOT_DIR) -> dict[str, str]:
    env_file = root / ".env"
    data: dict[str, str] = {}
    if not env_file.is_file():
        return data
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def save_dotenv_key(key: str, value: str, root: Path = ROOT_DIR) -> None:
    env_file = root / ".env"
    lines = env_file.read_text(encoding="utf-8", errors="ignore").splitlines() if env_file.is_file() else []
    replaced = False
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == key:
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    env_file.write_text("\n".join(out) + "\n", encoding="utf-8")


def port_open(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def has_process_name(target: str) -> bool:
    if os.name != "nt":
        return False
    import ctypes

    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32), ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32), ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32), ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (-1, 0, ctypes.c_void_p(-1).value):
        return False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        want = target.lower()
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == want:
                return True
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        return False
    finally:
        k32.CloseHandle(snap)


def is_vm_running(vmx_path: str) -> bool:
    if not vmx_path or not has_process_name("vmware-vmx.exe"):
        return False
    vmx = Path(vmx_path)
    if Path(vmx_path + ".lck").exists():
        return True
    # VMware Workstation 选择「在后台运行」关闭 GUI 后会释放 .vmx.lck，但运行中的虚拟机仍持有同目录的 .vmdk.lck / *.lck
    try:
        parent = vmx.parent
        if parent.is_dir():
            return any(parent.glob("*.lck"))
    except Exception:
        pass
    return False


def _read_pid_alive(path: Path) -> int:
    if not path.is_file():
        return 0
    raw = path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
    if raw and raw[0].strip().isdigit():
        pid = int(raw[0].strip())
        if pid_alive(pid):
            return pid
    return 0


def is_quiet_hours(root: Path = ROOT_DIR) -> tuple[bool, str]:
    qh_start, qh_end = 1, 8
    conf = root / "config" / "voice_style.json"
    if conf.is_file():
        try:
            obj = json.loads(conf.read_text(encoding="utf-8"))
            qh = obj.get("quiet_hours")
            if isinstance(qh, list) and len(qh) == 2:
                qh_start, qh_end = int(qh[0]), int(qh[1])
        except Exception:
            pass
    h = _dt.datetime.now().hour
    night = (h >= qh_start or h < qh_end) if qh_start > qh_end else (qh_start <= h < qh_end)
    return night, f"{qh_start:02d}:00-{qh_end:02d}:00"


def get_status(root: Path = ROOT_DIR) -> dict:
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    vm_enabled = env.get("VMWARE_ENABLED", "").lower() == "true"
    vmx_path = env.get("VMWARE_VMX", "")
    quiet, quiet_label = is_quiet_hours(root)
    cur_model, models = _read_models_list(root)
    family, effort = split_agy_model(cur_model)
    backend = (env.get("HOST_CHAT_BACKEND") or "agy").strip().lower()
    ds_info = get_deepseek_status(root)
    if backend == "deepseek" and not ds_info["has_key"]:
        backend = "agy"
    cur_timbre, timbres, timbre_groups = _read_voice_timbres_catalog(root)
    gw_up = port_open(gw_port)
    gw_health = _fetch_gateway_health(gw_port) if gw_up else {}
    vm_bot = gw_health.get("vm_bot") if isinstance(gw_health.get("vm_bot"), dict) else {}
    vm_bot_online = bool(vm_bot.get("online", False))
    vm_running = (is_vm_running(vmx_path) or vm_bot_online) if vm_enabled else False
    return {
        "gateway_port": gw_port,
        "gateway": gw_up,
        "watchdog_pid": _read_pid_alive(root / "data" / "watchdog.pid"),
        "bot_pid": _read_pid_alive(root / "data" / "bot.pid"),
        "breeze": port_open(8137),
        "rvc": port_open(8141),
        "vm_enabled": vm_enabled,
        "vm_running": vm_running,
        "vm_bot_online": vm_bot_online,
        "vm_bot_last_seen": vm_bot.get("last_seen_sec", -1),
        "vm_bot_chats": list(vm_bot.get("chats") or []),
        "vm_password_set": bool(env.get("VMWARE_PASSWORD")),
        "vm_only": env.get("VMWARE_ONLY", "true").lower() != "false",
        "quiet": quiet,
        "quiet_label": quiet_label,
        "audio_mode": get_audio_override(root),
        "chat_backend": backend,
        "model_family": "deepseek" if backend == "deepseek" else family,
        "thinking_effort": effort,
        "current_model": ds_info["model"] if backend == "deepseek" else cur_model,
        "agy_current_model": cur_model,
        "models": models,
        "deepseek": ds_info,
        "timbre": cur_timbre,
        "timbres": timbres,
        "timbre_groups": timbre_groups,
        "group_settings": get_group_settings(root),
        "usage_brief": _usage_brief(root),
        "rel_count": len((get_relationships_snapshot(root).get("items") or [])),
        "audio_job": (gw_health.get("audio_job") if isinstance(gw_health.get("audio_job"), dict) else {"state": "idle", "progress": 0, "stage": "待机中", "has_audio": False}),
        "gpu": query_gpu_info(),
    }


def run_ps_script(
    script_name: str,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
    root: Path = ROOT_DIR,
) -> int:
    import tempfile
    import time

    script_path = root / "scripts" / script_name
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        "-NoPause",
        *(extra_args or []),
    ]
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    # 使用临时文件捕获输出并轮询 proc.poll()，避免 start.ps1/open_vm_gui.ps1 派生后台常驻子进程继承管道导致 EOF 永久阻塞
    fd, tmp_name = tempfile.mkstemp(prefix="hb_ps_", suffix=".log")
    os.close(fd)
    tmp_path = Path(tmp_name)
    pos = 0
    buf = ""

    def _drain(flush_tail: bool = False) -> None:
        nonlocal pos, buf
        try:
            with tmp_path.open("rb") as rf:
                rf.seek(pos)
                chunk = rf.read()
                pos = rf.tell()
        except OSError:
            return
        if chunk:
            buf += chunk.decode("utf-8", errors="replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            s = line.rstrip("\r")
            if s and on_line:
                on_line(s)
        if flush_tail and buf.strip() and on_line:
            on_line(buf.strip())
            buf = ""

    try:
        with tmp_path.open("wb") as wf:
            proc = subprocess.Popen(
                cmd,
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=wf,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
        while proc.poll() is None:
            _drain(False)
            time.sleep(0.08)
        time.sleep(0.1)
        _drain(True)
        return int(proc.returncode or 0)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


_GPU_CACHE: tuple[float, dict] = (0.0, {})
_PRESET_MODELS = [
    "gemini-4-hydrogen-low",
    "gemini-4-neon-low",
    "gemini-4-carbon-low",
    "gemini-4-argon-low",
    "gemini-3.8-flash-low",
]
_DEFAULT_TIMBRE_KWS = ("默认音色", "换回原来", "恢复音色")


def query_gpu_info() -> dict:
    global _GPU_CACHE
    now = _dt.datetime.now().timestamp()
    if now - _GPU_CACHE[0] < 6.0 and _GPU_CACHE[1]:
        return _GPU_CACHE[1]
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2.5, check=False, creationflags=CREATE_NO_WINDOW,
        )
        line = (p.stdout or "").strip().splitlines()[0]
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 4:
            info = {
                "name": parts[0].replace("NVIDIA GeForce ", ""),
                "vram_used_mb": int(float(parts[1])),
                "vram_total_mb": int(float(parts[2])),
                "temp_c": int(float(parts[3])),
            }
            _GPU_CACHE = (now, info)
            return info
    except Exception:
        pass
    return _GPU_CACHE[1] if _GPU_CACHE[1] else {}


def get_audio_override(root: Path = ROOT_DIR) -> str:
    f = root / "data" / "audio_override.flag"
    if not f.is_file():
        return "auto"
    raw = f.read_text(encoding="ascii", errors="ignore").strip().splitlines()
    if not raw:
        return "auto"
    parts = raw[0].strip().split("|")
    mode = parts[0].lower()
    if len(parts) >= 2 and parts[1].isdigit():
        if _dt.datetime.now().timestamp() > int(parts[1]):
            f.unlink(missing_ok=True)
            return "auto"
    return mode if mode in ("on", "off") else "auto"


def set_audio_override(mode: str, root: Path = ROOT_DIR) -> tuple[bool, str]:
    m = (mode or "auto").strip().lower()
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    flag = data_dir / "audio_override.flag"
    if m == "auto":
        flag.unlink(missing_ok=True)
        return True, "已切回「自动作息」（01:00–08:00 休眠省显存，08:00 自动唤醒）。"
    if m in ("on", "off"):
        expire = int(_dt.datetime.now().timestamp() + 14400)
        flag.write_text(f"{m}|{expire}\n", encoding="ascii")
        tip = "强制开启音频（有效期 4 小时），看门狗约 15 秒内后台加载 Breeze + RVC。" if m == "on" else "休眠省显存（有效期 4 小时），看门狗约 15 秒内释放 Breeze + RVC 显存。"
        return True, f"已切换语音模式：{tip}"
    return False, f"无效模式：{mode}"


def _read_models_list(root: Path = ROOT_DIR) -> tuple[str, list[str]]:
    env = read_dotenv(root)
    configured = [x.strip() for x in (env.get("AGY_MODELS") or "").split(",") if x.strip()]
    merged: list[str] = []
    for m in configured + _PRESET_MODELS:
        if m not in merged:
            merged.append(m)
    current = configured[0] if configured else merged[0]
    return current, merged


def split_agy_model(model: str) -> tuple[str, str]:
    s = (model or "gemini-4-hydrogen-low").strip()
    for suf in ("-low", "-medium", "-high", "-xhigh"):
        if s.lower().endswith(suf):
            return s[: -len(suf)], suf[1:]
    return s, "low"


def _mask_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "***"
    return f"{k[:4]}***{k[-4:]}"


def get_deepseek_status(root: Path = ROOT_DIR) -> dict:
    env = read_dotenv(root)
    key = (env.get("DEEPSEEK_API_KEY") or "").strip()
    return {
        "api_base": (env.get("DEEPSEEK_API_BASE") or "https://api.deepseek.com/v1").strip(),
        "model": (env.get("DEEPSEEK_MODEL") or "deepseek-chat").strip(),
        "has_key": bool(key),
        "key_hint": _mask_key(key),
    }


def _post_gateway_control(payload: dict, root: Path = ROOT_DIR) -> bool:
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://127.0.0.1:{gw_port}/host/control",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=3.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def set_primary_model(model_name: str, root: Path = ROOT_DIR) -> tuple[bool, str]:
    target = (model_name or "").strip()
    if not target:
        return False, "模型名不能为空"
    env = read_dotenv(root)
    existing = [x.strip() for x in (env.get("AGY_MODELS") or "").split(",") if x.strip()]
    reordered = [target] + [m for m in existing if m != target]
    save_dotenv_key("HOST_CHAT_BACKEND", "agy", root)
    save_dotenv_key("AGY_MODELS", ",".join(reordered), root)

    if _post_gateway_control({"action": "set_model", "model": target}, root):
        return True, f"已实时热切 Gemini 主力模型为「{target}」并保存到 .env。"
    env2 = read_dotenv(root)
    gw_port = int(env2.get("VOICE_GATEWAY_PORT") or 8142) if str(env2.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if port_open(gw_port):
        return True, f"已保存主力模型「{target}」到 .env；请点一次「仅重启网关」使当前运行中的旧网关生效。"
    return True, f"已保存主力模型为「{target}」（启动网关后自动生效）。"


def save_deepseek_config(
    api_base: str = "",
    api_key: str = "",
    model: str = "",
    activate: bool = True,
    root: Path = ROOT_DIR,
) -> tuple[bool, str]:
    env = read_dotenv(root)
    base = (api_base or env.get("DEEPSEEK_API_BASE") or "https://api.deepseek.com/v1").strip().rstrip("/")
    mdl = (model or env.get("DEEPSEEK_MODEL") or "deepseek-chat").strip()
    effective_key = api_key.strip() or (env.get("DEEPSEEK_API_KEY") or "").strip()
    if activate and not effective_key:
        return False, "请先填写 DeepSeek API Key 再切换到 DeepSeek。"

    save_dotenv_key("DEEPSEEK_API_BASE", base, root)
    save_dotenv_key("DEEPSEEK_MODEL", mdl, root)
    if api_key.strip():
        save_dotenv_key("DEEPSEEK_API_KEY", api_key.strip(), root)
    if activate:
        save_dotenv_key("HOST_CHAT_BACKEND", "deepseek", root)

    pushed = _post_gateway_control(
        {"action": "set_deepseek", "api_base": base, "api_key": api_key.strip(), "model": mdl, "activate": activate},
        root,
    )
    if activate:
        if pushed:
            return True, f"已实时热切到 DeepSeek「{mdl}」（接口：{base}），多模态看图/生图仍自动借用 Gemini 兜底。"
        gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
        if port_open(gw_port):
            return True, f"DeepSeek「{mdl}」配置已写入 .env；请点一次「仅重启网关」让当前运行中的网关加载新代码生效。"
        return True, f"DeepSeek「{mdl}」配置已保存（启动网关后自动生效）。"
    return True, f"已保存 DeepSeek 接口配置（{base} | {mdl}）。"


_RVC_CATALOG_DEFAULT_ROOTS = (
    Path(r"F:\rvc\RVC模型库"),
    Path(r"F:\rvc\RVC20240604Nvidia\Nv Sheng"),
)
_RVC_CAT_CACHE: tuple[float, list[dict[str, object]]] = (0.0, [])


def _has_matching_index(pth_file: Path) -> bool:
    import re

    parent = pth_file.parent
    try:
        entries = [p.name for p in parent.iterdir() if p.is_file()]
    except Exception:
        return False
    idxs = [f for f in entries if f.lower().endswith(".index")]
    if not idxs:
        return False
    pth_count = sum(1 for f in entries if f.lower().endswith(".pth"))
    if pth_count <= 1:
        return True
    stem = pth_file.stem.lower()
    pat = re.compile(rf"(?:^|[_\-\s]){re.escape(stem)}(?:[_\-\.]|$)")
    return any(f.lower() == f"{stem}.index" or pat.search(f.lower()) for f in idxs)


def _scan_rvc_catalog(root: Path = ROOT_DIR, *, force: bool = False) -> list[dict[str, object]]:
    import time

    global _RVC_CAT_CACHE
    now = time.time()
    if not force and (now - _RVC_CAT_CACHE[0]) < 30.0 and _RVC_CAT_CACHE[1]:
        return _RVC_CAT_CACHE[1]
    env = read_dotenv(root)
    raw_roots = str(env.get("VOICE_RVC_ROOTS") or "").strip()
    roots = (
        [Path(x.strip().strip('"').strip("'")) for x in raw_roots.replace("|", ";").split(";") if x.strip()]
        if raw_roots
        else list(_RVC_CATALOG_DEFAULT_ROOTS)
    )
    by_key: dict[str, dict[str, object]] = {}
    order: list[str] = []
    for rdir in roots:
        if not rdir.is_dir():
            continue
        is_lib = rdir.name == "RVC模型库"
        for pth in sorted(rdir.rglob("*.pth")):
            stem = pth.stem
            key = stem.lower()
            rel_parts = pth.relative_to(rdir).parts
            cat = rel_parts[0] if (is_lib and len(rel_parts) >= 2) else ("其他音色" if not is_lib else "未分类")
            has_idx = _has_matching_index(pth)
            if key in by_key:
                if has_idx and not by_key[key]["has_index"]:
                    by_key[key]["path"] = str(pth)
                    by_key[key]["has_index"] = True
                continue
            by_key[key] = {"name": stem, "stem": stem, "category": cat, "has_index": has_idx, "path": str(pth)}
            order.append(key)
    items = [by_key[k] for k in order]
    _RVC_CAT_CACHE = (now, items)
    return items


def _read_voice_timbres(root: Path = ROOT_DIR) -> tuple[str, list[str]]:
    for rel in ("config/voice_style.json", "scripts/vm_guest/voice_style.vm.json"):
        p = root / rel
        if p.is_file():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                profs = obj.get("timbre_profiles") or {}
                if isinstance(profs, dict) and profs:
                    return str(obj.get("default_timbre") or next(iter(profs))), list(profs.keys())
            except Exception:
                pass
    return "温柔", ["温柔", "甜美", "御姐", "少萝", "少女", "低音", "高松灯"]


def _read_voice_timbres_catalog(root: Path = ROOT_DIR) -> tuple[str, list[str], list[dict[str, object]]]:
    cur, presets = _read_voice_timbres(root)
    vconf_p = root / "config" / "voice_style.json"
    profs: dict[str, dict] = {}
    if vconf_p.is_file():
        try:
            profs = json.loads(vconf_p.read_text(encoding="utf-8")).get("timbre_profiles") or {}
        except Exception:
            pass
    catalog = _scan_rvc_catalog(root)
    idx_map = {str(it["stem"]).lower(): bool(it["has_index"]) for it in catalog}
    preset_items: list[dict[str, object]] = []
    for pname in presets:
        stem = str((profs.get(pname) or {}).get("rvc_model") or "")
        preset_items.append({
            "name": pname,
            "stem": stem,
            "has_index": idx_map.get(stem.lower(), False),
            "preset": True,
        })
    groups: list[dict[str, object]] = [{"group": "常用预设", "items": preset_items}]
    by_cat: dict[str, list[dict[str, object]]] = {}
    for it in catalog:
        cat = str(it.get("category") or "其他音色")
        by_cat.setdefault(cat, []).append({
            "name": str(it["name"]),
            "stem": str(it["stem"]),
            "has_index": bool(it["has_index"]),
            "preset": False,
        })
    for cat in sorted(by_cat.keys(), key=lambda c: (1 if c == "其他音色" else 0, c)):
        groups.append({"group": cat, "items": sorted(by_cat[cat], key=lambda x: str(x["name"]).lower())})
    flat = list(presets)
    if cur and cur not in flat:
        flat.append(cur)
    return cur, flat, groups


def set_default_timbre(timbre_name: str, root: Path = ROOT_DIR) -> tuple[bool, str]:
    target = (timbre_name or "").strip()
    catalog = _scan_rvc_catalog(root)
    cat_by_low = {str(it["stem"]).lower(): it for it in catalog}
    rvc_stem = ""
    rvc_path = ""
    updated_files = 0
    for rel in ("config/voice_style.json", "scripts/vm_guest/voice_style.vm.json"):
        p = root / rel
        if not p.is_file():
            continue
        obj = json.loads(p.read_text(encoding="utf-8"))
        profs = obj.get("timbre_profiles") or {}
        if target in profs:
            obj["default_timbre"] = target
            rvc_stem = str(profs[target].get("rvc_model") or "")
            for name, cfg in profs.items():
                kws = [k for k in (cfg.get("keywords") or []) if k not in _DEFAULT_TIMBRE_KWS]
                if name == target:
                    kws.extend(_DEFAULT_TIMBRE_KWS)
                cfg["keywords"] = kws
        elif target.lower() in cat_by_low:
            entry = cat_by_low[target.lower()]
            target = str(entry["stem"])
            obj["default_timbre"] = target
            for cfg in profs.values():
                if isinstance(cfg, dict) and isinstance(cfg.get("keywords"), list):
                    cfg["keywords"] = [k for k in cfg["keywords"] if k not in _DEFAULT_TIMBRE_KWS]
            rvc_stem = target
            rvc_path = str(entry["path"])
        else:
            return False, f"未知音色：{target}"
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        updated_files += 1

    if not rvc_path and rvc_stem and rvc_stem.lower() in cat_by_low:
        rvc_path = str(cat_by_low[rvc_stem.lower()]["path"])
    if rvc_path:
        save_dotenv_key("VOICE_RVC_MODEL", rvc_path, root)
    return True, f"默认音色已切换为「{target}」（已同步宿主机与虚拟机配置共 {updated_files} 份；下次对话立即生效）。"


_GROUP_DEFAULTS = {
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
    "group_overrides": {},
    "user_remarks": {},
    "user_profiles": {},
    "group_remarks": {},
    "group_notes": {},
    "updated_at": 0,
}


def get_group_settings(root: Path = ROOT_DIR) -> dict:
    out = dict(_GROUP_DEFAULTS)
    for k in ("group_overrides", "user_remarks", "user_profiles", "group_remarks", "group_notes"):
        out[k] = {}
    data_p = root / "data" / "group_settings.json"
    legacy_p = root / "config" / "group_settings.json"
    if not data_p.is_file() and legacy_p.is_file():
        try:
            data_p.parent.mkdir(parents=True, exist_ok=True)
            data_p.write_text(legacy_p.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
    p = data_p if data_p.is_file() else legacy_p
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out.update(raw)
                if "group_reply_mode" not in raw:
                    out["group_reply_mode"] = "at_only" if out.get("group_at_only", True) else "free"
                if "group_chime_level" not in raw:
                    out["group_chime_level"] = "medium" if out.get("group_chime_in", True) else "off"
        except Exception:
            pass
    for k in ("group_overrides", "user_remarks", "user_profiles", "group_remarks", "group_notes"):
        out[k] = dict(out.get(k) or {}) if isinstance(out.get(k), dict) else {}
    return out


def save_group_settings(patch: dict, root: Path = ROOT_DIR) -> tuple[bool, str, dict]:
    cur = get_group_settings(root)
    if "group_reply_mode" in patch:
        gm = str(patch["group_reply_mode"]).strip().lower()
        if gm in ("at_only", "smart", "free"):
            cur["group_reply_mode"] = gm
            cur["group_at_only"] = (gm == "at_only")
    elif "group_at_only" in patch:
        cur["group_at_only"] = bool(patch["group_at_only"])
        cur["group_reply_mode"] = "at_only" if cur["group_at_only"] else "free"
    if "group_chime_level" in patch:
        lv = str(patch["group_chime_level"]).strip().lower()
        if lv in ("off", "low", "medium", "high"):
            cur["group_chime_level"] = lv
            cur["group_chime_in"] = (lv != "off")
            cur["group_chime_prob"] = {"off": 0.0, "low": 0.30, "medium": 0.40, "high": 0.55}[lv]
    elif "group_chime_in" in patch:
        cur["group_chime_in"] = bool(patch["group_chime_in"])
        cur["group_chime_level"] = "medium" if cur["group_chime_in"] else "off"
        if cur["group_chime_in"] and float(cur.get("group_chime_prob") or 0) <= 0:
            cur["group_chime_prob"] = 0.40
    if "group_chime_prob" in patch:
        cur["group_chime_prob"] = max(0.0, min(1.0, float(patch["group_chime_prob"])))
    if "recall_catch_mode" in patch:
        m = str(patch["recall_catch_mode"]).strip().lower()
        if m in ("expose", "tease", "off"):
            cur["recall_catch_mode"] = m
    if "pat_reply_enabled" in patch:
        cur["pat_reply_enabled"] = bool(patch["pat_reply_enabled"])
    if "split_reply" in patch:
        cur["split_reply"] = bool(patch["split_reply"])
    if "voice_probability" in patch:
        cur["voice_probability"] = max(0.0, min(1.0, round(float(patch["voice_probability"]), 2)))
    if "sing_sep_quality" in patch:
        sq = str(patch["sing_sep_quality"]).strip().lower()
        if sq in ("balanced", "ultra"):
            cur["sing_sep_quality"] = sq
    if "sing_mix_mode" in patch:
        sm = str(patch["sing_mix_mode"]).strip().lower()
        if sm in ("clear_bubble", "acappella", "vinyl_mp4"):
            cur["sing_mix_mode"] = sm
    if "image_gen_daily_limit" in patch:
        cur["image_gen_daily_limit"] = max(0, min(50, int(patch["image_gen_daily_limit"])))
    if "bili_surf_group" in patch:
        cur["bili_surf_group"] = bool(patch["bili_surf_group"])
    if "bili_surf_dm" in patch:
        cur["bili_surf_dm"] = bool(patch["bili_surf_dm"])
    if "bili_auto_share" in patch:
        cur["bili_auto_share"] = bool(patch["bili_auto_share"])
    if "bili_share_daily_limit" in patch:
        cur["bili_share_daily_limit"] = max(1, min(3, int(patch["bili_share_daily_limit"])))
    if "bili_share_target" in patch:
        cur["bili_share_target"] = str(patch.get("bili_share_target") or "").strip()[:48]
    if "bili_share_at" in patch:
        cur["bili_share_at"] = str(patch.get("bili_share_at") or "").strip()[:32]
    if isinstance(patch.get("group_overrides"), dict):
        cleaned: dict[str, object] = {}
        for k, v in patch["group_overrides"].items():
            g = str(k or "").strip()
            if not g:
                continue
            if isinstance(v, str) and v.lower() in ("at_only", "smart", "free"):
                cleaned[g] = v.lower()
            elif isinstance(v, bool):
                cleaned[g] = "free" if v else "at_only"
        cur["group_overrides"] = cleaned
    if isinstance(patch.get("user_remarks"), dict):
        ur = dict(cur.get("user_remarks") or {})
        for k, v in patch["user_remarks"].items():
            kk = str(k or "").strip()[:120]
            if not kk:
                continue
            vv = str(v or "").strip()[:32]
            if vv:
                ur[kk] = vv
            else:
                ur.pop(kk, None)
        cur["user_remarks"] = ur
    if isinstance(patch.get("user_profiles"), dict):
        up = dict(cur.get("user_profiles") or {})
        for k, v in patch["user_profiles"].items():
            kk = str(k or "").strip()[:120]
            if not kk:
                continue
            if not isinstance(v, dict):
                up.pop(kk, None)
                continue
            call_on = bool(v.get("call_in_chat", False))
            bio = str(v.get("bio") or "").strip()[:240]
            if call_on or bio:
                up[kk] = {"call_in_chat": call_on, "bio": bio}
            else:
                up.pop(kk, None)
        cur["user_profiles"] = up
    if isinstance(patch.get("group_remarks"), dict):
        gr = dict(cur.get("group_remarks") or {})
        for k, v in patch["group_remarks"].items():
            kk = str(k or "").strip()[:80]
            if not kk:
                continue
            vv = str(v or "").strip()[:32]
            if vv:
                gr[kk] = vv
            else:
                gr.pop(kk, None)
        cur["group_remarks"] = gr
    if isinstance(patch.get("group_notes"), dict):
        gn = dict(cur.get("group_notes") or {})
        for k, v in patch["group_notes"].items():
            kk = str(k or "").strip()[:80]
            if not kk:
                continue
            vv = str(v or "").strip()[:200]
            if vv:
                gn[kk] = vv
            else:
                gn.pop(kk, None)
        cur["group_notes"] = gn
    cur["updated_at"] = int(_dt.datetime.now().timestamp() * 1000)

    p = root / "data" / "group_settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)

    if "voice_probability" in patch:
        for rel in ("config/voice_style.json", "scripts/vm_guest/voice_style.vm.json"):
            vp = root / rel
            if vp.is_file():
                try:
                    vo = json.loads(vp.read_text(encoding="utf-8"))
                    vo["probability"] = cur["voice_probability"]
                    vp.write_text(json.dumps(vo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                except Exception:
                    pass

    patch_keys = set(patch.keys())
    if patch_keys and patch_keys <= {"user_remarks", "user_profiles", "group_remarks", "group_notes"}:
        parts = []
        if patch_keys & {"user_remarks", "user_profiles"}:
            parts.append("用户备注与人物设定")
        if patch_keys & {"group_remarks", "group_notes"}:
            parts.append("群聊备注与氛围设定")
        return True, f"已保存{' / '.join(parts)}并实时同步到机器人", cur

    mode_map = {"at_only": "仅 @ 回复", "smart": "智能读空气", "free": "自由畅聊"}
    mode_txt = mode_map.get(cur.get("group_reply_mode", "at_only"), "仅 @ 回复")
    rc_map = {"expose": "揭穿", "tease": "含蓄", "off": "关闭"}
    ch_map = {"off": "关", "low": "克制", "medium": "适中", "high": "活跃"}
    ch_txt = ch_map.get(cur.get("group_chime_level", "medium"), "适中")
    msg = (
        f"群聊设置已保存并实时同步：{mode_txt} | 抓撤回:{rc_map.get(cur['recall_catch_mode'])} | "
        f"语音:{int(cur['voice_probability']*100)}% | 插嘴:{ch_txt} | "
        f"拍一拍:{'开' if cur['pat_reply_enabled'] else '关'} | 分段:{'开' if cur['split_reply'] else '关'} | "
        f"点歌:{ {'clear_bubble': '微伴奏', 'acappella': '纯清唱', 'vinyl_mp4': '歌词MV'}.get(cur.get('sing_mix_mode', 'clear_bubble'), '微伴奏') }"
    )
    return True, msg, cur


def _fetch_gateway_health(gw_port: int) -> dict:
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{gw_port}/health", timeout=0.6) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return {}


def get_audio_status(root: Path = ROOT_DIR) -> dict:
    import urllib.request

    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{gw_port}/host/audio_status", timeout=0.8) as resp:
            if resp.status == 200:
                d = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(d, dict):
                    return d
    except Exception:
        pass
    return {"state": "idle", "progress": 0, "stage": "待机中", "has_audio": False}


def fetch_last_audio(root: Path = ROOT_DIR) -> tuple[bytes, str]:
    import urllib.request

    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{gw_port}/host/last_audio", timeout=3.0) as resp:
            if resp.status == 200:
                return resp.read(), str(resp.headers.get("Content-Type") or "audio/wav")
    except Exception:
        pass
    return b"", "audio/wav"


def read_gateway_log_tail(limit: int = 120, root: Path = ROOT_DIR) -> list[str]:
    p = root / "logs" / "gateway.log"
    if not p.is_file():
        return []
    raw = p.read_bytes()
    if len(raw) > 120_000:
        raw = raw[-120_000:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip()]
    return lines[-limit:]


def test_deepseek_connection(
    api_base: str = "",
    api_key: str = "",
    model: str = "",
    root: Path = ROOT_DIR,
) -> tuple[bool, str]:
    import time
    import urllib.error
    import urllib.request

    env = read_dotenv(root)
    base = (api_base or env.get("DEEPSEEK_API_BASE") or "https://api.deepseek.com/v1").strip().rstrip("/")
    key = (api_key or env.get("DEEPSEEK_API_KEY") or "").strip()
    mdl = (model or env.get("DEEPSEEK_MODEL") or "deepseek-chat").strip()
    if not key:
        return False, "请先输入 API Key 再测试连接。"
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    body = json.dumps(
        {"model": mdl, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "stream": False}
    ).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, method="POST"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ms = int((time.perf_counter() - t0) * 1000)
            used = str(data.get("model") or mdl)
            return True, f"连接成功！模型 {used} · 延迟 {ms}ms"
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:140]
        except Exception:
            pass
        return False, f"HTTP {exc.code}: {detail or exc.reason}"
    except Exception as exc:
        return False, f"连接失败: {exc}"


def synthesize_preview(timbre_name: str = "", root: Path = ROOT_DIR) -> tuple[bool, bytes, str]:
    import urllib.request

    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False, b"", "宿主机网关 (:8142) 未运行，请先启动网关。"
    if not port_open(8137):
        return False, b"", "Breeze 语音服务 (:8137) 当前处于休眠/未运行状态，请先点「强制开启」等待约 15 秒加载后再试听。"
    vconf_p = root / "config" / "voice_style.json"
    vconf = json.loads(vconf_p.read_text(encoding="utf-8")) if vconf_p.is_file() else {}
    tname = (timbre_name or vconf.get("default_timbre") or "温柔").strip()
    profs = vconf.get("timbre_profiles") or {}
    prof = profs.get(tname) if isinstance(profs.get(tname), dict) else {}
    rvc_model = str(prof.get("rvc_model") or (tname if not prof else "")).strip()
    tone_name = str(prof.get("tone") or vconf.get("default_tone") or "活泼")
    instr = str((vconf.get("tones") or {}).get(tone_name) or "")
    pitch = int(prof.get("pitch") or 0)
    if not prof and rvc_model:
        cat_hit = next((it for it in _scan_rvc_catalog(root) if str(it["stem"]).lower() == rvc_model.lower()), None)
        if cat_hit and "男声" in str(cat_hit.get("category") or ""):
            pitch = -12
    spoken_label = tname if any("\u4e00" <= ch <= "\u9fff" for ch in tname) else "新"
    payload = {
        "text": f"喂，听一下，现在换成{spoken_label}音色啦，感觉还不错吧~",
        "instruction": instr,
        "voice": str(vconf.get("voice") or "dafeiyu"),
        "rvc_enabled": bool(vconf.get("rvc_enabled", True)),
        "rvc_model": rvc_model,
        "rvc_pitch": pitch,
        "rvc_auto_octave": ("pitch" not in prof),
        "rvc_index_rate": float(prof.get("index_rate", vconf.get("rvc_index_rate", 0.58))),
        "convert_to_mp3": False,
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{gw_port}/synthesize",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=45) as resp:
            return True, resp.read(), f"已生成「{tname}」音色试听"
    except Exception as exc:
        return False, b"", f"试听合成失败: {exc}"


def trigger_vm_sync(root: Path = ROOT_DIR) -> tuple[bool, str]:
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False, "宿主机网关 (:8142) 未运行，请先点「仅重启网关」或「启动氢基米」。"
    if _post_gateway_control({"action": "sync_vm"}, root):
        return True, "已下发远程更新指令：虚拟机将在 5 秒内自动拉取最新代码并重启生效（无需微信发 /update）。"
    return False, "当前运行中的旧版网关尚未加载同步接口，请先点一次「仅重启网关」。"


def get_usage_snapshot(root: Path = ROOT_DIR) -> dict:
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if port_open(gw_port):
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"http://127.0.0.1:{gw_port}/host/usage", timeout=0.8) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            pass
    from bot.usage_stats import get_usage_summary

    return get_usage_summary(root)


def reset_usage_today(root: Path = ROOT_DIR) -> tuple[bool, str, dict]:
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.usage_stats import reset_today_usage

    data = reset_today_usage(root)
    return True, "已清零今日额度统计（历史累计已保留）。", data


def fetch_ds_balance(root: Path = ROOT_DIR) -> tuple[bool, str]:
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.usage_stats import query_deepseek_balance

    env = read_dotenv(root)
    return query_deepseek_balance(env.get("DEEPSEEK_API_BASE") or "", env.get("DEEPSEEK_API_KEY") or "")


def _usage_brief(root: Path = ROOT_DIR) -> dict:
    try:
        u = get_usage_snapshot(root)
        td = u.get("today") or {}
        tot = u.get("total") or {}
        cooling = u.get("cooling") or {}
        max_cool = max((int(v) for v in cooling.values()), default=0) if isinstance(cooling, dict) else 0
        return {
            "calls": int(td.get("chat_calls", 0)),
            "agy_calls": int(td.get("agy_calls", 0)),
            "ds_calls": int(td.get("ds_calls", 0)),
            "tokens": int(td.get("input_tokens", 0)) + int(td.get("output_tokens", 0)),
            "images": int(td.get("image_gen", 0)),
            "voice_calls": int(td.get("voice_calls", 0)),
            "quota_429": int(td.get("quota_429", 0)),
            "cooling": len(cooling),
            "cooling_max_sec": max_cool,
            "total_calls": int(tot.get("chat_calls", 0)),
        }
    except Exception:
        return {
            "calls": 0, "agy_calls": 0, "ds_calls": 0, "tokens": 0,
            "images": 0, "voice_calls": 0, "quota_429": 0,
            "cooling": 0, "cooling_max_sec": 0, "total_calls": 0,
        }


def _resolve_memory_db_path(root: Path = ROOT_DIR) -> Path:
    env = read_dotenv(root)
    raw = (env.get("DB_PATH") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (root / p)
    return root / "data" / "memory.db"


def get_relationships_snapshot(root: Path = ROOT_DIR) -> dict:
    """获取各用户好感度列表（优先读取宿主机网关/虚拟机实时缓存，若为空则回退读取本机 SQLite 记忆库）。"""
    cache_p = root / "data" / "relationships_cache.json"
    if cache_p.is_file():
        try:
            obj = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("items"), list) and obj["items"]:
                if not isinstance(obj.get("persona_growth"), dict):
                    obj["persona_growth"] = {"opinions": [], "hobbies": []}
                if not obj["persona_growth"].get("hobbies"):
                    try:
                        from bot.daily_life import get_ongoing_hobbies

                        obj["persona_growth"]["hobbies"] = get_ongoing_hobbies(root)
                    except Exception:
                        pass
                return obj
        except Exception:
            pass
    db_p = _resolve_memory_db_path(root)
    if db_p.is_file():
        try:
            import time as _t
            from bot.daily_life import get_ongoing_hobbies
            from bot.memory import MemoryStore
            from bot.soul import compute_relationship_stage

            ms = MemoryStore(db_p)
            items = ms.list_all_relationships()
            for it in items:
                sid_i = str(it.get("session_id") or "")
                subj_i = str(it.get("subject") or "")
                aff_i = int(it.get("affinity") or 55)
                turns_i = int(it.get("total_turns") or 0)
                ep_cnt = ms.count_episodic_memories(
                    sid_i, subj_i if sid_i != subj_i else "", is_group=(sid_i != subj_i)
                )
                leg_cnt = ms.count_session_history(sid_i) if (aff_i >= 75 and turns_i < 10) else 0
                st_code, st_lbl = compute_relationship_stage(aff_i, turns_i, ep_cnt, legacy_history_count=leg_cnt)
                it["stage"] = st_code
                it["stage_label"] = st_lbl
                if leg_cnt > turns_i:
                    it["total_turns"] = leg_cnt
            return {
                "items": items,
                "persona_growth": {
                    "opinions": ms.list_bot_opinions(limit=12),
                    "hobbies": get_ongoing_hobbies(root),
                },
                "updated_at": _t.time(),
                "source": "local",
            }
        except Exception:
            pass
    return {"items": [], "persona_growth": {"opinions": [], "hobbies": []}, "updated_at": 0, "source": ""}


def set_relationship_override(
    session_id: str,
    subject: str,
    affinity: int | None = None,
    *,
    anger: float | None = None,
    clear_ai_profile: bool = False,
    clear_bond_lore: bool = False,
    clear_style_mirror: bool = False,
    root: Path = ROOT_DIR,
) -> tuple[bool, str, dict]:
    """调整指定用户好感度或清除 AI 自动印象/默契/风格镜像（同步至宿主机网关队列待虚拟机 5 秒内落库）。"""
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    aff = None if affinity is None else max(0, min(100, int(affinity)))
    sid = (session_id or "").strip()
    subj = (subject or sid).strip()
    if not sid or not subj:
        return False, "缺少会话或用户名称", get_relationships_snapshot(root)
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    snap: dict | None = None
    if port_open(gw_port):
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = json.dumps(
            {
                "session_id": sid, "subject": subj,
                "affinity": aff, "anger": anger,
                "clear_ai_profile": bool(clear_ai_profile),
                "clear_bond_lore": bool(clear_bond_lore),
                "clear_style_mirror": bool(clear_style_mirror),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{gw_port}/host/relationships/set",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(req, timeout=2.0) as resp:
                if resp.status == 200:
                    snap = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            pass
    if snap is None:
        from bot.voice.gateway import queue_relationship_edit

        snap = queue_relationship_edit(
            sid, subj, aff, anger=anger,
            clear_ai_profile=clear_ai_profile,
            clear_bond_lore=clear_bond_lore,
            clear_style_mirror=clear_style_mirror,
            root=root,
        )
    db_p = _resolve_memory_db_path(root)
    if db_p.is_file():
        try:
            from bot.memory import MemoryStore

            ms = MemoryStore(db_p)
            if clear_ai_profile:
                ms.clear_user_ai_profile(sid, subj)
            if clear_bond_lore or clear_style_mirror:
                ms.update_soul_state(
                    sid, subj,
                    bond_lore=("" if clear_bond_lore else None),
                    style_mirror=("" if clear_style_mirror else None),
                )
            if aff is not None:
                ms.set_relationship_affinity(sid, subj, aff, anger=anger)
        except Exception:
            pass
    if (clear_bond_lore or clear_style_mirror) and aff is None and not clear_ai_profile:
        return True, f"已重置「{subj}」的默契/风格镜像记录", snap
    if clear_ai_profile and aff is None:
        return True, f"已清除「{subj}」的氢基米印象档案（下次聊天会重新了解 ta）", snap
    return True, f"已将「{subj}」的好感度调整为 {aff}/100（5 秒内自动同步到虚拟机）", snap


def trigger_rel_rebuild_profiles(root: Path = ROOT_DIR) -> tuple[bool, str]:
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False, "宿主机网关 (:8142) 未运行，请先启动网关或氢基米。"
    if _post_gateway_control({"action": "rel_rebuild_profiles"}, root):
        return True, "已通知虚拟机：正在根据历史聊天记录为每位群友提炼专属印象档案，约 10~15 秒后点「刷新同步」即可查看！"
    return False, "当前运行中的旧版网关尚未加载提炼接口，请先点一次「仅重启网关」。"


def trigger_bili_share_now(root: Path = ROOT_DIR) -> tuple[bool, str]:
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False, "宿主机网关 (:8142) 未运行，请先启动网关或氢基米。"
    if _post_gateway_control({"action": "bili_share_now"}, root):
        return True, "已通知虚拟机：约 5~10 秒内将刷一条新鲜 B 站视频发卡片并 @你！"
    return False, "当前运行中的旧版网关尚未加载主动推视频接口，请先点一次「仅重启网关」。"


def learn_bili_kb_from_host(keyword: str, root: Path = ROOT_DIR) -> tuple[bool, str, dict]:
    """在宿主机直接搜索 B 站封面与热评，经本机多模态网关提炼图文记忆并自动同步给虚拟机。"""
    import base64
    import sys as _sys
    import urllib.request

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.bili_kb import (
        build_kb_distill_prompt,
        parse_kb_distill_json,
        save_bili_kb_entry,
        search_bili_videos_sync,
    )

    kw = (keyword or "").strip()
    if len(kw) < 2:
        return False, "请输入至少 2 个字的 B 站梗或角色名称。", get_bili_surf_snapshot(root)
    videos = search_bili_videos_sync(kw, root, limit=5, fetch_covers=True)
    if not videos:
        return False, f"B 站暂未搜到「{kw}」的相关视频。", get_bili_surf_snapshot(root)
    sys_p, prompt = build_kb_distill_prompt(kw, videos, has_user_img=False)
    raw = ""
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if port_open(gw_port):
        content_parts: list[dict] = [{"type": "text", "text": prompt}]
        for v in videos[:2]:
            cp = Path(str(v.get("cover_path") or "")) if v.get("cover_path") else None
            if cp is not None and cp.is_file():
                b64 = base64.b64encode(cp.read_bytes()).decode("ascii")
                content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        payload = {
            "model": "agy",
            "messages": [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": content_parts},
            ],
            "stream": False,
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{gw_port}/v1/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                raw = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or "")
        except Exception:
            pass
    entry = parse_kb_distill_json(raw, kw, videos)
    save_bili_kb_entry(root, entry)
    if entry.get("visual"):
        return True, f"已记住 B 站图文梗「{entry['topic']}」：{entry['visual'][:48]}（5 秒内自动同步给虚拟机）", get_bili_surf_snapshot(root)
    return True, f"已保存「{entry['topic']}」文字线索（网关未启动暂未看封面，启动网关后再搜一次可补全视觉记忆）", get_bili_surf_snapshot(root)


def remove_bili_kb_from_host(topic: str, root: Path = ROOT_DIR) -> tuple[bool, str, dict]:
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.bili_kb import delete_bili_kb_entry

    ok, _ = delete_bili_kb_entry(root, topic)
    msg = f"已遗忘 B 站图文梗「{topic}」" if ok else f"未找到「{topic}」"
    return ok, msg, get_bili_surf_snapshot(root)


def get_bili_surf_snapshot(root: Path = ROOT_DIR, *, refresh: bool = False) -> dict:
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.bili_kb import load_bili_kb
    from bot.bili_surf import fetch_bili_surf_sync, load_bili_profile, load_bili_surf_cache

    prof = load_bili_profile(root)
    cache = fetch_bili_surf_sync(root) if refresh else load_bili_surf_cache(root)
    gs = get_group_settings(root)
    env = read_dotenv(root)
    admins = [x.strip() for x in (env.get("ADMIN_USERS") or "").split(",") if x.strip()]
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    vm_chats = ((_fetch_gateway_health(gw_port).get("vm_bot") or {}).get("chats") or []) if port_open(gw_port) else []
    chats = [str(x).strip() for x in vm_chats if str(x).strip()] or [
        x.strip() for x in (env.get("WX4_LISTEN_CHATS") or "").split(",") if x.strip()
    ]
    def_at = admins[0] if admins else "xw"
    non_helper = [c for c in chats if c != "文件传输助手"]
    groups = [c for c in non_helper if c != def_at]
    def_target = groups[0] if groups else (non_helper[0] if non_helper else "测试群")
    return {
        "bili_surf_dm": bool(gs.get("bili_surf_dm", True)),
        "bili_surf_group": bool(gs.get("bili_surf_group", True)),
        "bili_auto_share": bool(gs.get("bili_auto_share", True)),
        "bili_share_daily_limit": int(gs.get("bili_share_daily_limit", 2)),
        "bili_share_target": str(gs.get("bili_share_target") or ""),
        "bili_share_at": str(gs.get("bili_share_at") or ""),
        "default_target": def_target,
        "default_at": def_at,
        "circles": [str(c.get("name") or "") for c in (prof.get("circles") or []) if isinstance(c, dict) and c.get("name")],
        "fav_up_count": len(prof.get("favorite_ups") or []),
        "matched": list(cache.get("matched") or [])[:8],
        "general": list(cache.get("general") or [])[:4],
        "hot_words": list(cache.get("hot_words") or [])[:8],
        "kb_items": load_bili_kb(root)[:12],
        "updated_at": float(cache.get("updated_at") or 0.0),
    }


def get_proactive_settings(root: Path = ROOT_DIR) -> dict:
    """读取 config/proactive.json 分享欲引擎参数，补齐三层冲动默认值。"""
    p = root / "config" / "proactive.json"
    cfg: dict = {
        "enabled": True,
        "allow_groups": True,
        "hot_gossip_enabled": True,
        "memory_surf_enabled": True,
        "afterthought_probability": 0.18,
        "poke_first_probability": 0.22,
        "voice_share_probability": 0.25,
        "sing_share_probability": 0.08,
        "life_card_probability": 0.70,
        "idle_min_minutes": 60,
        "idle_max_minutes": 145,
        "group_idle_min_minutes": 100,
        "group_idle_max_minutes": 210,
    }
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    vm_chats = ((_fetch_gateway_health(gw_port).get("vm_bot") or {}).get("chats") or []) if port_open(gw_port) else []
    chats = [str(x).strip() for x in vm_chats if str(x).strip() and str(x).strip() != "文件传输助手"] or [
        x.strip() for x in (env.get("WX4_LISTEN_CHATS") or "").split(",") if x.strip() and x.strip() != "文件传输助手"
    ]
    if not vm_chats:
        try:
            for it in (get_relationships_snapshot(root).get("items") or []):
                sid = str(it.get("session_id") or "").strip()
                if sid and sid != "文件传输助手" and sid.lower() not in {"local_user", "cli", "__warmup__"} and sid not in chats:
                    chats.append(sid)
        except Exception:
            pass
    cfg["available_sessions"] = chats
    return cfg


def save_proactive_settings(patch: dict, root: Path = ROOT_DIR) -> tuple[bool, str, dict]:
    """更新并原子保存 config/proactive.json 中的分享欲开关与各冲动概率（虚拟机 5 秒内免重启热同步）。"""
    cur = get_proactive_settings(root)
    cur.pop("available_sessions", None)
    for k in ("enabled", "allow_groups", "hot_gossip_enabled", "memory_surf_enabled"):
        if k in patch:
            cur[k] = bool(patch[k])
    for k in (
        "afterthought_probability",
        "poke_first_probability",
        "voice_share_probability",
        "sing_share_probability",
        "life_card_probability",
    ):
        if k in patch:
            try:
                cur[k] = round(max(0.0, min(1.0, float(patch[k]))), 2)
            except Exception:
                pass
    p = root / "config" / "proactive.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return True, "已保存分享欲引擎配置（5 秒内免重启自动热同步到虚拟机生效）。", get_proactive_settings(root)


def trigger_proactive_test_now(target: str = "", kind: str = "auto", root: Path = ROOT_DIR) -> tuple[bool, str]:
    """通过宿主机网关下发一次真实的微信主动冒泡测试指令（约 5 秒内由虚拟机发出）。"""
    import urllib.request

    env = read_dotenv(root)
    gw_port = int(env.get("VOICE_GATEWAY_PORT") or 8142) if str(env.get("VOICE_GATEWAY_PORT", "")).isdigit() else 8142
    if not port_open(gw_port):
        return False, f"宿主机跨网网关 (:{gw_port}) 未运行，无法通知虚拟机冒泡。"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://127.0.0.1:{gw_port}/host/control",
        data=json.dumps(
            {"action": "proactive_test_now", "target": (target or "").strip(), "kind": (kind or "auto").strip()},
            ensure_ascii=False,
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=4.0) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="replace"))
        return bool(d.get("ok")), str(d.get("message") or "已通知虚拟机立刻冒泡")
    except Exception as exc:
        return False, f"下发主动冒泡指令失败：{exc}"


def render_life_card_preview(kind: str, root: Path = ROOT_DIR) -> tuple[bool, bytes, str]:
    """现场渲染指定类型的生活视觉切片卡供控制台预览。"""
    import sys as _sys

    if str(root) not in _sys.path:
        _sys.path.insert(0, str(root))
    from bot.daily_life import get_current_life_beat
    from bot.life_cards import (
        render_code_terminal_card,
        render_gossip_card,
        render_life_note_card,
        render_music_share_card,
        render_val_match_card,
    )

    k = (kind or "val").strip().lower()
    out_dir = root / "data" / "life_cards"
    beat = get_current_life_beat(root)
    card_path: Path | None = None
    if k == "val":
        card_path = render_val_match_card(
            {"mood": "smug", "text": "刚才那把瓦打得我血压飙升，结果最后居然翻盘了"}, out_dir
        )
    elif k == "music":
        card_path = render_music_share_card("春日影", "MyGO!!!!!", "氢基米 · 深夜耳机单曲循环", out_dir)
    elif k == "code":
        card_path = render_code_terminal_card(
            "kimi — python",
            ["$ python bot/app.py", "✔ fixed in 1 line (missing comma)", "All 50 tests passed in 11.4s"],
            True,
            out_dir,
        )
    elif k == "gossip":
        card_path = render_gossip_card(
            "B站 · 吃瓜热议",
            beat.get("text") or "这波离谱操作直接给评论区看沉默了",
            ["热评1：不是哥们，这都能被翻盘？", "热评2：像极了昨晚空枪的某人"],
            out_dir,
        )
    elif k == "note":
        card_path = render_life_note_card(
            str(beat.get("label") or "此刻"),
            str(beat.get("arc_topic") or "今日碎片"),
            str(beat.get("text") or "刚伸完懒腰发了会儿呆，耳机里刚好随机到一首老歌"),
            str(beat.get("mood") or "happy"),
            out_dir,
        )
    else:
        return False, b"", f"未知卡片类型：{k}"
    if card_path is None or not card_path.is_file():
        return False, b"", "生成生活切片卡失败（请检查 Pillow 是否可用）"
    return True, card_path.read_bytes(), f"已生成 {k} 生活切片卡预览"
