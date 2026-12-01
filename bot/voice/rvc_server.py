"""常驻多音色热切换 RVC HiFi 服务（集成 Mavic-png/rvc-ui- 6 项离线高音质优化，100% 兼容 :8141 接口）。

接口：
    GET  /health                       -> {"ok": true, "model": "tianmei.pth", "fp32": true, ...}
    GET  /models                       -> {"current": "tianmei", "models": [...], "indexed_models": [...]}
    POST /convert?pitch=0&model=name   -> 请求体 wav 字节，按 model 热切换音色后返回 wav 字节
"""
from __future__ import annotations

import argparse, io, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from rvc_hifi import (  # noqa: E402
    apply_deesser,
    decode_wav_to_16k,
    load_index_bundle,
    patch_pipeline_gpu_index,
    patch_rmvpe_hifi,
    patch_sinegen_hifi,
    should_use_full_fp32,
)

RVC_DIR = r"F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia"
DEFAULT_VOICES_ROOT = r"F:\rvc\RVC20240604Nvidia\Nv Sheng"
DEFAULT_DEESSER = float(os.environ.get("RVC_DEESSER_AMOUNT", "0.35") or "0.35")
DEFAULT_INDEX_RATE = float(os.environ.get("RVC_INDEX_RATE", "0.75") or "0.75")

VC, SHARED_RMVPE = None, None
DEFAULT_MODEL, CURRENT_MODEL = "", ""
CURRENT_INDEX_BUNDLE = None
FP32_MODE = False
MODEL_INDEX: dict[str, str] = {}
INDEX_FILES: dict[str, str] = {}
LOCK = threading.Lock()


def _find_dir_index(model_path: str) -> str:
    d = os.path.dirname(model_path)
    if not os.path.isdir(d):
        return ""
    stem = os.path.splitext(os.path.basename(model_path))[0].lower()
    cands = [f for f in os.listdir(d) if f.lower().endswith(".index")]
    if not cands:
        return ""
    cands.sort(key=lambda fn: (0 if fn.lower().startswith("added_") else (1 if stem in fn.lower() else 2), len(fn)))
    return os.path.join(d, cands[0])


def scan_models(root_dir: str, default_path: str) -> None:
    MODEL_INDEX.clear()
    INDEX_FILES.clear()
    if default_path and os.path.isfile(default_path):
        k = os.path.splitext(os.path.basename(default_path))[0].lower()
        MODEL_INDEX[k] = default_path
        idx = _find_dir_index(default_path)
        if idx:
            INDEX_FILES[k] = idx
    if os.path.isdir(root_dir):
        for cur, _dirs, files in os.walk(root_dir):
            for fn in files:
                if fn.lower().endswith(".pth"):
                    full = os.path.join(cur, fn)
                    k = os.path.splitext(fn)[0].lower()
                    MODEL_INDEX[k] = full
                    idx = _find_dir_index(full)
                    if idx:
                        INDEX_FILES[k] = idx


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
    global CURRENT_MODEL, CURRENT_INDEX_BUNDLE
    if not model_path or model_path == CURRENT_MODEL or not os.path.isfile(model_path):
        return
    import torch

    d = os.path.dirname(model_path)
    os.environ["weight_root"] = os.environ["index_root"] = os.environ["outside_root"] = d
    VC.get_vc(os.path.basename(model_path), 0.5, 0.33)
    patch_sinegen_hifi(VC.net_g)
    if SHARED_RMVPE is not None and VC.pipeline is not None:
        VC.pipeline.model_rmvpe = SHARED_RMVPE

    key = os.path.splitext(os.path.basename(model_path))[0].lower()
    idx_path = INDEX_FILES.get(key) or _find_dir_index(model_path)
    if CURRENT_INDEX_BUNDLE is None or CURRENT_INDEX_BUNDLE.path != idx_path:
        CURRENT_INDEX_BUNDLE = None
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if idx_path:
            try:
                CURRENT_INDEX_BUNDLE = load_index_bundle(idx_path, VC.config.device)
            except Exception as exc:
                print(f"[rvc-server] 加载索引跳过 ({os.path.basename(idx_path)}): {exc}", flush=True)
                CURRENT_INDEX_BUNDLE = None
    if VC.pipeline is not None:
        patch_pipeline_gpu_index(VC.pipeline, CURRENT_INDEX_BUNDLE)
    CURRENT_MODEL = model_path
    idx_desc = f"{CURRENT_INDEX_BUNDLE.backend}:{os.path.basename(idx_path)}" if CURRENT_INDEX_BUNDLE else "none"
    print(f"[rvc-server] 热切换音色 -> {os.path.basename(model_path)} (fp32={FP32_MODE}, index={idx_desc})", flush=True)


def init_rvc(model_path: str, voices_root: str) -> None:
    global VC, SHARED_RMVPE, DEFAULT_MODEL, FP32_MODE
    DEFAULT_MODEL = model_path
    scan_models(voices_root, model_path)
    sys.argv = [sys.argv[0]]
    os.chdir(RVC_DIR)
    sys.path.insert(0, RVC_DIR)
    os.environ["rmvpe_root"] = os.path.join(RVC_DIR, "assets", "rmvpe")
    from configs.config import Config
    from infer.lib.rmvpe import RMVPE
    from infer.modules.vc.modules import VC as VCClass
    from infer.modules.vc.utils import load_hubert

    cfg = Config()
    FP32_MODE = should_use_full_fp32(cfg.device)
    if FP32_MODE:
        cfg.is_half = False
        print(f"[rvc-server] 已启用全链路原生 23-bit FP32 (device={cfg.device})", flush=True)
    VC = VCClass(cfg)
    VC.hubert_model = load_hubert(cfg)
    rmvpe_pt = os.path.join(RVC_DIR, "assets", "rmvpe", "rmvpe.pt")
    if os.path.isfile(rmvpe_pt):
        SHARED_RMVPE = patch_rmvpe_hifi(RMVPE(rmvpe_pt, is_half=cfg.is_half, device=cfg.device))
    switch_weight_locked(model_path)


def convert(wav_bytes: bytes, pitch: int, model_name: str = "", deesser: float | None = None) -> bytes:
    import numpy as np, soundfile as sf

    target = resolve_model(model_name)
    audio_16k = decode_wav_to_16k(wav_bytes)
    with LOCK:
        switch_weight_locked(target)
        audio_opt = VC.pipeline.pipeline(
            VC.hubert_model,
            VC.net_g,
            0,
            audio_16k,
            "",
            [0, 0, 0],
            int(pitch),
            "rmvpe",
            "",
            DEFAULT_INDEX_RATE if CURRENT_INDEX_BUNDLE is not None else 0.0,
            VC.if_f0,
            3,
            VC.tgt_sr,
            0,
            1.0,
            VC.version,
            0.33,
            None,
        )
        tgt_sr = int(VC.tgt_sr)
    audio = np.asarray(audio_opt, dtype=np.float32)
    if np.issubdtype(np.asarray(audio_opt).dtype, np.integer):
        audio = audio / 32768.0
    ds_amt = DEFAULT_DEESSER if deesser is None else float(deesser)
    audio = apply_deesser(audio, tgt_sr, amount=ds_amt)
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak > 0.0:
        audio = audio / peak * 0.89
    buf = io.BytesIO()
    sf.write(buf, audio, tgt_sr, format="WAV")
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
            sin_gen = getattr(getattr(getattr(getattr(VC, "net_g", None), "dec", None), "m_source", None), "l_sin_gen", None)
            payload = {
                "ok": VC is not None,
                "model": os.path.basename(CURRENT_MODEL),
                "current": cur,
                "fp32": FP32_MODE,
                "sinegen_hifi": bool(getattr(sin_gen, "_rvc_hifi_patched", False)),
                "rmvpe_hifi": bool(getattr(SHARED_RMVPE, "_rvc_hifi_patched", False)),
                "index_backend": CURRENT_INDEX_BUNDLE.backend if CURRENT_INDEX_BUNDLE else "none",
                "index_file": os.path.basename(CURRENT_INDEX_BUNDLE.path) if CURRENT_INDEX_BUNDLE else "",
                "deesser": DEFAULT_DEESSER,
                "models": sorted(MODEL_INDEX.keys()),
                "indexed_models": sorted(INDEX_FILES.keys()),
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
            ds_raw = (qs.get("deesser") or [""])[0]
            ds = float(ds_raw) if ds_raw else None
            out = convert(data, pitch, model_name=model_name, deesser=ds)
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
