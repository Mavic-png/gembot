from __future__ import annotations

import ctypes
import logging
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_HOTKEY_MAP: dict[str, tuple[int, int, bool]] = {
    "ralt": (0xA5, 0x38, True),
    "lalt": (0xA4, 0x38, False),
    "alt": (0xA5, 0x38, True),
    "f8": (0x77, 0x42, False),
    "f9": (0x78, 0x43, False),
    "f10": (0x79, 0x44, False),
}


def has_vb_cable_device() -> bool:
    """检测系统是否安装了 VB-CABLE 虚拟声卡播放设备（纯 Windows API，零依赖）。"""
    if sys.platform != "win32":
        return False
    try:
        winmm = ctypes.windll.winmm
        count = winmm.waveOutGetNumDevs()

        class _WAVEOUTCAPSW(ctypes.Structure):
            _fields_ = [
                ("wMid", ctypes.c_ushort),
                ("wPid", ctypes.c_ushort),
                ("vDriverVersion", ctypes.c_uint),
                ("szPname", ctypes.c_wchar * 32),
                ("dwFormats", ctypes.c_uint),
                ("wChannels", ctypes.c_ushort),
                ("wReserved1", ctypes.c_ushort),
                ("dwSupport", ctypes.c_uint),
            ]

        for idx in range(count):
            caps = _WAVEOUTCAPSW()
            if winmm.waveOutGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                if "cable" in (caps.szPname or "").lower():
                    return True
    except Exception:
        return False
    return False


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint),
        ("time", ctypes.c_uint),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("_pad", ctypes.c_ubyte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint), ("union", _INPUT_UNION)]


def _send_key_event(vk: int, scan: int, extended: bool, key_up: bool) -> None:
    flags = 0x0001 if extended else 0x0000
    if key_up:
        flags |= 0x0002
    inp = _INPUT(type=1, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)))
    sent = ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
    if not sent:
        ctypes.windll.user32.keybd_event(vk, scan, flags, 0)


def _release_stuck_modifiers() -> None:
    """发语音快捷键前先抬起可能因 send_image/Ctrl+V 残留的修饰键，防 Qt 忽略右 Alt。"""
    u32 = ctypes.windll.user32
    for vk, scan, ext in (
        (0x11, 0x1D, False),  # Ctrl
        (0xA2, 0x1D, False),  # LCtrl
        (0xA3, 0x1D, True),   # RCtrl
        (0x10, 0x2A, False),  # Shift
        (0x12, 0x38, False),  # Alt
        (0xA4, 0x38, False),  # LAlt
        (0xA5, 0x38, True),   # RAlt
    ):
        if u32.GetAsyncKeyState(vk) & 0x8000:
            _send_key_event(vk, scan, ext, key_up=True)


def record_and_send_wav(wav_path: Path, hotkey: str = "ralt") -> bool:
    """按住微信语音快捷键 -> 通过 winsound 向默认输出(VB-CABLE)播完 WAV -> 松开发送语音条。"""
    if sys.platform != "win32":
        return False
    import winsound

    abs_wav = str(Path(wav_path).resolve())
    vk, scan, ext = _HOTKEY_MAP.get((hotkey or "ralt").lower(), _HOTKEY_MAP["ralt"])
    _release_stuck_modifiers()
    time.sleep(0.15)
    _send_key_event(vk, scan, ext, key_up=False)
    try:
        time.sleep(0.35)
        winsound.PlaySound(abs_wav, winsound.SND_FILENAME)
        time.sleep(0.25)
    finally:
        _send_key_event(vk, scan, ext, key_up=True)
    time.sleep(0.50)
    return True
