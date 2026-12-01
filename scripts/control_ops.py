"""氢基米控制台后端：无弹窗状态检测与脚本流式执行（仅用标准库）。"""
from __future__ import annotations

import ctypes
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
    if not vmx_path:
        return False
    lck = Path(vmx_path + ".lck")
    return lck.exists() and has_process_name("vmware-vmx.exe")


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
    return {
        "gateway_port": gw_port,
        "gateway": port_open(gw_port),
        "watchdog_pid": _read_pid_alive(root / "data" / "watchdog.pid"),
        "bot_pid": _read_pid_alive(root / "data" / "bot.pid"),
        "breeze": port_open(8137),
        "rvc": port_open(8141),
        "vm_enabled": vm_enabled,
        "vm_running": is_vm_running(vmx_path) if vm_enabled else False,
        "vm_password_set": bool(env.get("VMWARE_PASSWORD")),
        "vm_only": env.get("VMWARE_ONLY", "true").lower() != "false",
        "quiet": quiet,
        "quiet_label": quiet_label,
    }


def run_ps_script(
    script_name: str,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
    root: Path = ROOT_DIR,
) -> int:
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
    proc = subprocess.Popen(
        cmd,
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if line and on_line:
            on_line(line)
    return proc.wait()
