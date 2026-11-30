"""常驻多音色热切换 RVC 服务（100% 兼容 qq-bot :8141 接口，支持按请求热切换 .pth 音色）。

接口：
    GET  /health                       -> {"ok": true, "model": "tianmei.pth", "models": [...]}
    GET  /models                       -> {"current": "tianmei", "models": [...]}
    POST /convert?pitch=0&model=name   -> 请求体 wav 字节，按 model 热切换音色后返回 wav 字节
"""
import argparse, io, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

RVC_DIR = r"F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia"
DEFAULT_VOICES_ROOT = r"F:\rvc\RVC20240604Nvidia\Nv Sheng"
VC, DEFAULT_MODEL, CURRENT_MODEL = None, "", ""
MODEL_INDEX: dict[str, str] = {}
LOCK = threading.Lock()


def scan_models(root_dir: str, default_path: str) -> None:
    MODEL_INDEX.clear()
    if default_path and os.path.isfile(default_path):
        MODEL_INDEX[os.path.splitext(os.path.basename(default_path))[0].lower()] = default_path
    if os.path.isdir(root_dir):
        for cur, _dirs, files in os.walk(root_dir):
            for fn in files:
                if fn.lower().endswith(".pth"):
                    full = os.path.join(cur, fn)
                    MODEL_INDEX[os.path.splitext(fn)[0].lower()] = full


def resolve_model(name: str) -> str:
    key = (name or "").strip().lower()
    if key.endswith(".pth"):
        key = key[:-4]
    if not key:
        return DEFAULT_MODEL
    if key in MODEL_INDEX:
        return MODEL_INDEX[key]
    for k, path in MODEL_INDEX.items():
        if key in k:
            return path
    return DEFAULT_MODEL


def switch_weight_locked(model_path: str) -> None:
    global CURRENT_MODEL
    if not model_path or model_path == CURRENT_MODEL or not os.path.isfile(model_path):
        return
    d = os.path.dirname(model_path)
    os.environ["weight_root"] = os.environ["index_root"] = os.environ["outside_root"] = d
    VC.get_vc(os.path.basename(model_path), 0.5, 0.33)
    CURRENT_MODEL = model_path
    print(f"[rvc-server] 热切换音色 -> {os.path.basename(model_path)}", flush=True)


def init_rvc(model_path: str, voices_root: str) -> None:
    global VC, DEFAULT_MODEL
    DEFAULT_MODEL = model_path
    scan_models(voices_root, model_path)
    sys.argv = [sys.argv[0]]
    os.chdir(RVC_DIR)
    sys.path.insert(0, RVC_DIR)
    os.environ["rmvpe_root"] = os.path.join(RVC_DIR, "assets", "rmvpe")
    from configs.config import Config
    from infer.modules.vc.modules import VC as VCClass

    VC = VCClass(Config())
    switch_weight_locked(model_path)


def convert(wav_bytes: bytes, pitch: int, model_name: str = "") -> bytes:
    import numpy as np, soundfile as sf

    target = resolve_model(model_name)
    with LOCK:
        switch_weight_locked(target)
        tmp_in = os.path.join(RVC_DIR, "_tts_in.wav")
        with open(tmp_in, "wb") as f:
            f.write(wav_bytes)
        _i, opt = VC.vc_single(0, tmp_in, pitch, None, "rmvpe", "", "", 0.75, 3, 0, 1.0, 0.33)
        audio = np.asarray(opt[1], dtype=np.float32)
        audio = audio / (float(np.max(np.abs(audio))) or 1.0) * 0.89
        buf = io.BytesIO()
        sf.write(buf, audio, opt[0], format="WAV")
        return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/health") or self.path.startswith("/models"):
            cur = os.path.splitext(os.path.basename(CURRENT_MODEL))[0] if CURRENT_MODEL else ""
            payload = {
                "ok": VC is not None,
                "model": os.path.basename(CURRENT_MODEL),
                "current": cur,
                "models": sorted(MODEL_INDEX.keys()),
            }
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return
        self.send_error(404)

    def do_POST(self):
        if not self.path.startswith("/convert"):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(length)
            qs = parse_qs(urlparse(self.path).query)
            pitch = int((qs.get("pitch") or ["0"])[0])
            model_name = (qs.get("model") or [""])[0]
            out = convert(data, pitch, model_name=model_name)
            self._send(200, out, "audio/wav")
        except Exception as exc:
            self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="Multi-timbre Hot-Swap RVC Server")
    ap.add_argument("--model", required=True)
    ap.add_argument("--voices-root", default=DEFAULT_VOICES_ROOT)
    ap.add_argument("--port", type=int, default=8141)
    args = ap.parse_args()
    init_rvc(args.model, args.voices_root)
    print(f"[rvc-server] 多音色热切换就绪 127.0.0.1:{args.port} | 已索引 {len(MODEL_INDEX)} 个音色", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
