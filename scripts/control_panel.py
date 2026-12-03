"""氢基米星空可视化控制台（PyQt5 无边框圆角窗口 + WebEngine 现代界面）。"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from control_ops import (
    ROOT_DIR,
    fetch_ds_balance,
    fetch_last_audio,
    get_audio_status,
    get_bili_surf_snapshot,
    get_proactive_settings,
    get_relationships_snapshot,
    get_status,
    get_usage_snapshot,
    learn_bili_kb_from_host,
    read_gateway_log_tail,
    remove_bili_kb_from_host,
    render_life_card_preview,
    reset_usage_today,
    run_ps_script,
    save_deepseek_config,
    save_dotenv_key,
    save_group_settings,
    save_proactive_settings,
    set_audio_override,
    set_default_timbre,
    set_primary_model,
    set_relationship_override,
    synthesize_preview,
    test_deepseek_connection,
    trigger_bili_share_now,
    trigger_proactive_test_now,
    trigger_rel_rebuild_profiles,
    trigger_vm_sync,
)

UI_DIR = SCRIPT_DIR / "ui"
ASSETS_DIR = ROOT_DIR / "assets"


def _classify(text: str) -> str:
    if any(k in text for k in ("[!!]", "失败", "Error", "异常")):
        return "err"
    if any(k in text for k in ("[就绪]", "[启动]", "[完成]", "已安全停止")):
        return "ok"
    if any(k in text for k in ("[停止]", "[挂起]", "[跳过]")):
        return "warn"
    if text.startswith("====="):
        return "info"
    return ""


class ConsoleState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.status: dict = get_status(ROOT_DIR)
        self.busy = False
        self.busy_label = ""
        self._logs: list[dict] = []
        self._next_id = 1
        self.add_log("氢基米控制台已就绪（关闭本窗口不会停止后台机器人）。", "dim")
        threading.Thread(target=self._poll_loop, daemon=True).start()

    def _merge_status(self, st: dict) -> None:
        with self._lock:
            old_gs = (self.status or {}).get("group_settings") or {}
            new_gs = st.get("group_settings") or {}
            if int(old_gs.get("updated_at") or 0) > int(new_gs.get("updated_at") or 0):
                st["group_settings"] = dict(old_gs)
            self.status = st

    def update_group_settings_cache(self, cur: dict) -> None:
        with self._lock:
            self.status["group_settings"] = dict(cur)

    def _poll_loop(self) -> None:
        while True:
            time.sleep(2.0)
            try:
                self._merge_status(get_status(ROOT_DIR))
            except Exception:
                pass

    def refresh_now(self) -> None:
        try:
            self._merge_status(get_status(ROOT_DIR))
        except Exception:
            pass

    def add_log(self, msg: str, cls: str = "") -> None:
        ts = _dt.datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._logs.append({"id": self._next_id, "ts": ts, "msg": msg, "cls": cls or _classify(msg)})
            self._next_id += 1
            if len(self._logs) > 400:
                self._logs = self._logs[-300:]

    def snapshot(self, since: int = 0) -> dict:
        with self._lock:
            logs = [x for x in self._logs if x["id"] > since]
            return {"status": dict(self.status), "busy": self.busy, "busy_label": self.busy_label, "logs": logs}


    def start_action(self, action: str, skip_vm: bool, vm_password: str, save_password: bool) -> bool:
        with self._lock:
            if self.busy:
                return False
            labels = {
                "start": "启动氢基米",
                "stop": "停止氢基米",
                "restart_gateway": "仅重启网关",
                "open_vm": "打开虚拟机画面",
            }
            if action not in labels:
                return False
            self.busy = True
            self.busy_label = labels[action]

        if save_password and vm_password:
            save_dotenv_key("VMWARE_PASSWORD", vm_password, ROOT_DIR)
            self.add_log("已将 VMWARE_PASSWORD 保存到 .env，后续将自动免输。", "info")

        extra_args = ["-SkipVm"] if skip_vm else []
        extra_env = {"VMWARE_PASSWORD_OVERRIDE": vm_password} if vm_password else {}
        steps_map = {
            "start": [("start.ps1", extra_args, extra_env)],
            "stop": [("stop.ps1", extra_args, extra_env)],
            "restart_gateway": [("stop.ps1", ["-SkipVm", "-KeepAudio"], {}), ("start.ps1", ["-SkipVm"], {})],
            "open_vm": [("open_vm_gui.ps1", [], {})],
        }
        steps = steps_map[action]
        label = self.busy_label
        self.add_log(f"开始执行：{label} ...", "info")

        def _worker() -> None:
            code = 0
            try:
                for script, args, env in steps:
                    code = run_ps_script(script, args, env, on_line=lambda s: self.add_log(s), root=ROOT_DIR)
            finally:
                with self._lock:
                    self.busy = False
                    self.busy_label = ""
                self.add_log(f"{label} 完成。" if code == 0 else f"{label} 结束（返回码 {code}）。", "info")
                self.refresh_now()

        threading.Thread(target=_worker, daemon=True).start()
        return True


def _start_server(state: ConsoleState, on_win_cmd) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args) -> None:
            return

        def _send_bytes(self, body: bytes, ctype: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _serve_file(self, base: Path, rel: str) -> None:
            p = (base / rel.lstrip("/")).resolve()
            if not str(p).startswith(str(base.resolve())) or not p.is_file():
                self._send_bytes(b"Not Found", "text/plain", 404)
                return
            ctype, _ = mimetypes.guess_type(str(p))
            self._send_bytes(p.read_bytes(), ctype or "application/octet-stream")

        def do_GET(self) -> None:
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                self._serve_file(UI_DIR, "console.html")
            elif u.path.startswith("/static/"):
                self._serve_file(UI_DIR, u.path[len("/static/"):])
            elif u.path.startswith("/assets/"):
                self._serve_file(ASSETS_DIR, u.path[len("/assets/"):])
            elif u.path == "/api/state":
                since = int((parse_qs(u.query).get("since") or ["0"])[0] or "0")
                self._send_bytes(json.dumps(state.snapshot(since), ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/gateway_log":
                lines = read_gateway_log_tail(140, ROOT_DIR)
                self._send_bytes(json.dumps({"lines": lines}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/usage":
                snap = get_usage_snapshot(ROOT_DIR)
                self._send_bytes(json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/relationships":
                snap = get_relationships_snapshot(ROOT_DIR)
                self._send_bytes(json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/bili":
                snap = get_bili_surf_snapshot(ROOT_DIR, refresh=False)
                self._send_bytes(json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/proactive":
                snap = get_proactive_settings(ROOT_DIR)
                self._send_bytes(json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/audio_status":
                snap = get_audio_status(ROOT_DIR)
                self._send_bytes(json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/last_audio":
                raw_a, ctype_a = fetch_last_audio(ROOT_DIR)
                if raw_a:
                    self._send_bytes(raw_a, ctype_a, 200)
                else:
                    self._send_bytes(b'{"ok":false,"message":"no audio"}', "application/json", 404)
            else:
                self._send_bytes(b"Not Found", "text/plain", 404)

        def do_POST(self) -> None:
            u = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8", errors="ignore") or "{}")
            if u.path == "/api/action":
                ok = state.start_action(
                    str(data.get("action") or ""), bool(data.get("skip_vm")),
                    str(data.get("vm_password") or ""), bool(data.get("save_password")),
                )
                self._send_bytes(json.dumps({"ok": ok}).encode("utf-8"), "application/json")
            elif u.path == "/api/model":
                ok, msg = set_primary_model(str(data.get("model") or ""), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "err")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/deepseek":
                ok, msg = save_deepseek_config(
                    api_base=str(data.get("api_base") or ""),
                    api_key=str(data.get("api_key") or ""),
                    model=str(data.get("model") or ""),
                    activate=bool(data.get("activate", True)),
                    root=ROOT_DIR,
                )
                state.add_log(msg, "ok" if ok else "err")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/deepseek/test":
                ok, msg = test_deepseek_connection(
                    api_base=str(data.get("api_base") or ""),
                    api_key=str(data.get("api_key") or ""),
                    model=str(data.get("model") or ""),
                    root=ROOT_DIR,
                )
                state.add_log(f"[DeepSeek 测速] {msg}", "ok" if ok else "err")
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/preview_voice":
                ok, wav_bytes, msg = synthesize_preview(str(data.get("timbre") or ""), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                if ok and wav_bytes:
                    self._send_bytes(wav_bytes, "audio/wav", 200)
                else:
                    self._send_bytes(json.dumps({"ok": False, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json", 400)
            elif u.path == "/api/timbre":
                ok, msg = set_default_timbre(str(data.get("timbre") or ""), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "err")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/usage/reset":
                ok, msg, snap = reset_usage_today(ROOT_DIR)
                state.add_log(msg, "info")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "usage": snap}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/usage/ds_balance":
                ok, bal = fetch_ds_balance(ROOT_DIR)
                self._send_bytes(json.dumps({"ok": ok, "balance": bal}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/relationships/set":
                raw_aff = data.get("affinity")
                ok, msg, snap = set_relationship_override(
                    str(data.get("session_id") or ""),
                    str(data.get("subject") or ""),
                    (None if raw_aff is None else int(raw_aff)),
                    anger=(None if data.get("anger") is None else float(data.get("anger"))),
                    clear_ai_profile=bool(data.get("clear_ai_profile")),
                    clear_bond_lore=bool(data.get("clear_bond_lore")),
                    clear_style_mirror=bool(data.get("clear_style_mirror")),
                    root=ROOT_DIR,
                )
                state.add_log(msg, "ok" if ok else "err")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "relationships": snap}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/relationships/rebuild":
                ok, msg = trigger_rel_rebuild_profiles(ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/sync_vm":
                ok, msg = trigger_vm_sync(ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/group_settings":
                ok, msg, cur = save_group_settings(data if isinstance(data, dict) else {}, ROOT_DIR)
                state.update_group_settings_cache(cur)
                state.add_log(msg, "ok" if ok else "err")
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "group_settings": cur}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/audio":
                ok, msg = set_audio_override(str(data.get("mode") or "auto"), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "err")
                state.refresh_now()
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/open_persona":
                persona = ROOT_DIR / "config" / "persona.md"
                if persona.is_file():
                    os.startfile(str(persona))
                self._send_bytes(b'{"ok":true}', "application/json")
            elif u.path == "/api/bili/refresh":
                snap = get_bili_surf_snapshot(ROOT_DIR, refresh=True)
                state.add_log(f"已刷新 B 站冲浪缓存：命中专属圈子 {len(snap.get('matched') or [])} 条，热搜 {len(snap.get('hot_words') or [])} 条。", "ok")
                self._send_bytes(json.dumps({"ok": True, "bili": snap}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/bili/share_now":
                ok, msg = trigger_bili_share_now(ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/bili/learn":
                ok, msg, snap = learn_bili_kb_from_host(str(data.get("keyword") or ""), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "bili": snap}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/bili/kb_delete":
                ok, msg, snap = remove_bili_kb_from_host(str(data.get("topic") or ""), ROOT_DIR)
                state.add_log(msg, "info" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "bili": snap}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/bili/open_profile":
                bp = ROOT_DIR / "config" / "bili_profile.json"
                if bp.is_file():
                    os.startfile(str(bp))
                self._send_bytes(b'{"ok":true}', "application/json")
            elif u.path == "/api/proactive":
                ok, msg, cur = save_proactive_settings(data if isinstance(data, dict) else {}, ROOT_DIR)
                if ok and bool(data.get("sync_vm")):
                    ok_s, msg_s = trigger_vm_sync(ROOT_DIR)
                    msg = f"{msg} {msg_s}" if ok_s else msg
                state.add_log(msg, "ok" if ok else "err")
                self._send_bytes(json.dumps({"ok": ok, "message": msg, "proactive": cur}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/proactive/test_now":
                ok, msg = trigger_proactive_test_now(
                    target=str(data.get("target") or ""),
                    kind=str(data.get("kind") or "auto"),
                    root=ROOT_DIR,
                )
                state.add_log(msg, "ok" if ok else "warn")
                self._send_bytes(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json")
            elif u.path == "/api/life_card/preview":
                ok, png_bytes, msg = render_life_card_preview(str(data.get("kind") or "val"), ROOT_DIR)
                state.add_log(msg, "ok" if ok else "warn")
                if ok and png_bytes:
                    self._send_bytes(png_bytes, "image/png", 200)
                else:
                    self._send_bytes(json.dumps({"ok": False, "message": msg}, ensure_ascii=False).encode("utf-8"), "application/json", 400)
            elif u.path == "/api/open_logs":
                ldir = ROOT_DIR / "logs"
                ldir.mkdir(parents=True, exist_ok=True)
                os.startfile(str(ldir))
                self._send_bytes(b'{"ok":true}', "application/json")
            elif u.path == "/api/open_dir":
                os.startfile(str(ROOT_DIR))
                self._send_bytes(b'{"ok":true}', "application/json")
            elif u.path.startswith("/api/win/"):
                on_win_cmd(u.path[len("/api/win/"):])
                self._send_bytes(b'{"ok":true}', "application/json")
            else:
                self._send_bytes(b"{}", "application/json", 404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


PORT_FILE = ROOT_DIR / "data" / "console_port.txt"


def _wake_existing_console() -> bool:
    if not PORT_FILE.is_file():
        return False
    raw = PORT_FILE.read_text(encoding="ascii", errors="ignore").strip()
    if not raw.isdigit():
        return False
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{raw}/api/win/show", data=b"{}", method="POST")
    try:
        with opener.open(req, timeout=1.2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _acquire_single_instance(title: str) -> object | None:
    if os.name != "nt":
        return object()
    k32 = ctypes.windll.kernel32
    u32 = ctypes.windll.user32
    mutex = k32.CreateMutexW(None, False, "Local\\HydrogenGeminiBotConsoleV2")
    if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        if not _wake_existing_console():
            hwnd = u32.FindWindowW(None, title)
            if hwnd:
                u32.ShowWindow(hwnd, 9)  # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
        if mutex:
            k32.CloseHandle(mutex)
        return None
    return mutex


def main() -> None:
    is_shot = "--screenshot" in sys.argv
    mutex_handle = None if is_shot else _acquire_single_instance("氢基米 控制台")
    if not is_shot and mutex_handle is None:
        return
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Hydrogen.GeminiBot.Console")
        except Exception:
            pass

    from PyQt5.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
    from PyQt5.QtGui import QColor, QIcon
    from PyQt5.QtWebEngineWidgets import QWebEngineView
    from PyQt5.QtWidgets import QAction, QApplication, QMenu, QSystemTrayIcon, QVBoxLayout, QWidget

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName("氢基米 控制台")
    if not is_shot:
        app.setQuitOnLastWindowClosed(False)

    ico_path = Path(os.path.expandvars(r"%LOCALAPPDATA%\HydrogenConsole\hydrogen_v2.ico"))
    if not ico_path.is_file():
        ico_path = ASSETS_DIR / "hydrogen_anime.ico"
    app_icon = QIcon(str(ico_path)) if ico_path.is_file() else QIcon()
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)

    class Bridge(QObject):
        win_cmd = pyqtSignal(str)

    class LauncherWindow(QWidget):
        def __init__(self, url: str, bridge: Bridge) -> None:
            super().__init__()
            self._tray_notified = False
            self._win_style_patched = False
            self.setWindowTitle("氢基米 控制台")
            self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
            if not app_icon.isNull():
                self.setWindowIcon(app_icon)
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.resize(960, 690)

            lay = QVBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            self.view = QWebEngineView(self)
            self.view.setAttribute(Qt.WA_TranslucentBackground, True)
            self.view.setStyleSheet("background: transparent;")
            self.view.page().setBackgroundColor(Qt.transparent)
            self.view.setContextMenuPolicy(Qt.NoContextMenu)
            self.view.load(QUrl(url))
            lay.addWidget(self.view)

            bridge.win_cmd.connect(self._on_win_cmd)
            self._center()

        def showEvent(self, event) -> None:
            super().showEvent(event)
            if os.name == "nt" and not self._win_style_patched:
                self._win_style_patched = True
                try:
                    class _MARGINS(ctypes.Structure):
                        _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]

                    hwnd = int(self.winId())
                    u32 = ctypes.windll.user32
                    dwm = ctypes.windll.dwmapi
                    GWL_STYLE = -16
                    WS_CAPTION = 0x00C00000
                    WS_MINIMIZEBOX = 0x00020000
                    WS_SYSMENU = 0x00080000
                    style = u32.GetWindowLongW(hwnd, GWL_STYLE)
                    u32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_CAPTION | WS_MINIMIZEBOX | WS_SYSMENU)
                    # 全客户区 DWM 透明玻璃层 + 关闭系统 8px 裁切与外描边，把 20px 大圆角交给 CSS，同时完整保留 Win11 原生最小化/弹出动画
                    m = _MARGINS(-1, -1, -1, -1)
                    dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m))
                    no_round = ctypes.c_int(1)  # DWMWCP_DONOTROUND
                    dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(no_round), ctypes.sizeof(no_round))
                    no_border = ctypes.c_uint(0xFFFFFFFE)  # DWMWA_COLOR_NONE
                    dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(no_border), ctypes.sizeof(no_border))
                    trans_off = ctypes.c_int(0)
                    dwm.DwmSetWindowAttribute(hwnd, 3, ctypes.byref(trans_off), ctypes.sizeof(trans_off))
                    u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
                    if ico_path.is_file():
                        u32.LoadImageW.argtypes = [
                            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint
                        ]
                        u32.LoadImageW.restype = ctypes.c_void_p
                        u32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
                        set_cls = getattr(u32, "SetClassLongPtrW", None) or u32.SetClassLongW
                        set_cls.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                        set_cls.restype = ctypes.c_void_p
                        h_big = u32.LoadImageW(None, str(ico_path), 1, 0, 0, 0x0010 | 0x0040)
                        h_sm = u32.LoadImageW(None, str(ico_path), 1, 32, 32, 0x0010)
                        self._win_hicons = (h_big, h_sm)
                        if h_big:
                            u32.SendMessageW(hwnd, 0x0080, 1, h_big)
                            set_cls(hwnd, -14, h_big)  # GCLP_HICON
                        if h_sm:
                            u32.SendMessageW(hwnd, 0x0080, 0, h_sm)
                            set_cls(hwnd, -34, h_sm)  # GCLP_HICONSM
                        if not app_icon.isNull():
                            QTimer.singleShot(80, lambda: self.setWindowIcon(app_icon))
                except Exception:
                    pass

        def nativeEvent(self, eventType, message):
            if os.name == "nt" and eventType == b"windows_generic_MSG":
                try:
                    import ctypes.wintypes as wt

                    msg = wt.MSG.from_address(int(message))
                    if msg.message == 0x0083:  # WM_NCCALCSIZE: 客户区占满整窗，彻底消除原生标题栏
                        return True, 0
                    if msg.message == 0x0086:  # WM_NCACTIVATE: 禁止切换焦点/最小化时闪烁绘制经典标题栏
                        return True, 1
                except Exception:
                    pass
            return super().nativeEvent(eventType, message)

        def _center(self) -> None:
            geo = QApplication.primaryScreen().availableGeometry()
            self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)

        def _minimize_native(self) -> None:
            if os.name == "nt":
                ctypes.windll.user32.PostMessageW(int(self.winId()), 0x0112, 0xF020, 0)
            else:
                self.showMinimized()

        def reveal(self) -> None:
            if os.name == "nt":
                hwnd = int(self.winId())
                u32 = ctypes.windll.user32
                if not self.isVisible():
                    self.show()
                u32.ShowWindow(hwnd, 9)  # SW_RESTORE
                # 短暂置顶再恢复，绕过 Win11 跨进程 SetForegroundWindow 限制确保稳定弹到最前
                u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003)  # HWND_TOPMOST | NOSIZE | NOMOVE
                u32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0003)  # HWND_NOTOPMOST
                u32.SetForegroundWindow(hwnd)
            else:
                self.showNormal()
            self.raise_()
            self.activateWindow()

        def toggle_visible(self, *, hide_to_tray: bool = False) -> None:
            if self.isVisible() and not self.isMinimized():
                if hide_to_tray and not is_shot and QSystemTrayIcon.isSystemTrayAvailable():
                    self.hide()
                else:
                    self._minimize_native()
            else:
                self.reveal()

        def _on_win_cmd(self, cmd: str) -> None:
            if cmd == "minimize":
                self._minimize_native()
            elif cmd == "show":
                self.reveal()
            elif cmd == "toggle":
                self.toggle_visible(hide_to_tray=False)
            elif cmd == "close":
                if not is_shot and QSystemTrayIcon.isSystemTrayAvailable():
                    self.hide()
                    if not self._tray_notified:
                        self._tray_notified = True
                        state.add_log("已收起至右下角系统托盘（双击托盘图标恢复，右键可快捷操作或彻底退出）。", "dim")
                else:
                    app.quit()
            elif cmd == "quit":
                app.quit()
            elif cmd == "drag" and os.name == "nt":
                hwnd = int(self.winId())
                ctypes.windll.user32.ReleaseCapture()
                ctypes.windll.user32.PostMessageW(hwnd, 0x00A1, 2, 0)

    state = ConsoleState()
    bridge = Bridge()
    srv, port = _start_server(state, lambda c: bridge.win_cmd.emit(c))
    if not is_shot:
        PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
        PORT_FILE.write_text(str(port), encoding="ascii")
    win = LauncherWindow(f"http://127.0.0.1:{port}/", bridge)

    tray = None
    if not is_shot and QSystemTrayIcon.isSystemTrayAvailable():
        tray = QSystemTrayIcon(app_icon, app)
        tray.setToolTip("氢基米 控制台（左键弹出/收起 · 右键快捷控制）")
        menu = QMenu()
        menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WA_TranslucentBackground, True)
        menu.setStyleSheet(
            "QMenu{"
            "background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(13,16,38,244),stop:1 rgba(24,20,54,244));"
            "color:#eef2ff;border:1px solid rgba(196,181,253,96);border-radius:14px;"
            "padding:8px 6px;font-family:'Microsoft YaHei UI';font-size:10.5pt;font-weight:500;"
            "}"
            "QMenu::item{padding:8px 24px 8px 16px;margin:2px 4px;border-radius:9px;background:transparent;}"
            "QMenu::item:selected{"
            "background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 rgba(108,92,255,225),stop:1 rgba(56,189,248,205));"
            "color:#ffffff;"
            "}"
            "QMenu::separator{height:1px;background:rgba(182,166,255,44);margin:6px 14px;}"
        )

        def _add_act(label: str, fn) -> None:
            a = QAction(label, menu)
            a.triggered.connect(fn)
            menu.addAction(a)

        _add_act("✦  打开氢基米控制台", win.reveal)
        menu.addSeparator()
        _add_act("▶  启动氢基米", lambda: state.start_action("start", False, "", False))
        _add_act("↻  仅重启网关 · 保显存", lambda: state.start_action("restart_gateway", False, "", False))
        _add_act("↑  推送最新代码到虚拟机", lambda: state.add_log(trigger_vm_sync(ROOT_DIR)[1], "ok"))
        _add_act("■  停止氢基米", lambda: state.start_action("stop", False, "", False))
        menu.addSeparator()
        _add_act("☾  游戏省显存 · 休眠语音", lambda: (state.add_log(set_audio_override("off", ROOT_DIR)[1], "ok"), state.refresh_now()))
        _add_act("♪  恢复自动作息语音", lambda: (state.add_log(set_audio_override("auto", ROOT_DIR)[1], "ok"), state.refresh_now()))
        _add_act("✦  群聊 · 智能读空气", lambda: (state.add_log(save_group_settings({"group_reply_mode": "smart"}, ROOT_DIR)[1], "ok"), state.refresh_now()))
        _add_act("◎  群聊 · 自由畅聊", lambda: (state.add_log(save_group_settings({"group_reply_mode": "free"}, ROOT_DIR)[1], "ok"), state.refresh_now()))
        _add_act("○  群聊 · 仅 @ 回复", lambda: (state.add_log(save_group_settings({"group_reply_mode": "at_only"}, ROOT_DIR)[1], "ok"), state.refresh_now()))
        menu.addSeparator()
        _add_act("×  退出控制台", lambda: (tray.hide(), app.quit()))
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda r: win.toggle_visible(hide_to_tray=True) if r == QSystemTrayIcon.Trigger else (win.reveal() if r == QSystemTrayIcon.DoubleClick else None)
        )
        tray.show()

    shot_path = ""
    if "--screenshot" in sys.argv:
        idx = sys.argv.index("--screenshot")
        if idx + 1 < len(sys.argv):
            shot_path = sys.argv[idx + 1]
    if shot_path:
        def _take_shot() -> None:
            QTimer.singleShot(900, lambda: (win.grab().save(shot_path), app.quit()))
        win.view.loadFinished.connect(lambda _ok: _take_shot())

    win.show()
    try:
        sys.exit(app.exec_())
    finally:
        if tray is not None:
            tray.hide()
        if not is_shot:
            PORT_FILE.unlink(missing_ok=True)
        srv.shutdown()


if __name__ == "__main__":
    main()
