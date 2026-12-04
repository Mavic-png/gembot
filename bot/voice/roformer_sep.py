"""本地 SOTA Roformer 人声分离 + 无损去混响工作脚本（支持 balanced / ultra 双档，按需子进程不占常驻显存）。"""
from __future__ import annotations

import argparse
import gc
import inspect
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_RUNTIME_CANDIDATES = (
    r"F:\rvc\GPT-SoVITS-v2-240821\runtime\python.exe",
    r"F:\rvc\GPT-SoVITS v2Pro\runtime\python.exe",
)
_BS_EP317_CKPTS = (
    r"F:\rvc\GPT-SoVITS-v2-240821\tools\uvr5\uvr5_weights\model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    r"F:\zuoc\qq-bot\models\separator\model_bs_roformer_ep_317_sdr_12.9755.ckpt",
)
_BS_EP317_YAMLS = (
    r"F:\rvc\GPT-SoVITS-v2-240821\tools\uvr5\uvr5_weights\model_bs_roformer_ep_317_sdr_12.9755.yaml",
    r"F:\zuoc\qq-bot\models\separator\model_bs_roformer_ep_317_sdr_12.9755.yaml",
)
_KIM_MELBAND_CKPTS = (
    r"F:\rvc\pymss_models\models\vocal\vocal_extraction\Kim_MelBandRoformer.ckpt",
    r"F:\rvc\pymss_models\models\vocal\vocal_extraction\bs_roformer_vocals_gabox.ckpt",
)
_DEREVERB_CKPTS = (
    r"F:\rvc\pymss_models\models\reverb_echo_control\dereverb\dereverb_bs_roformer_anvuew_sdr_22.5050.ckpt",
)
_FALLBACK_EP317_CFG: dict[str, Any] = {
    "audio": {"chunk_size": 352800, "hop_length": 441, "n_fft": 2048, "num_channels": 2, "sample_rate": 44100},
    "model": {
        "dim": 512, "depth": 12, "stereo": True, "num_stems": 1,
        "time_transformer_depth": 1, "freq_transformer_depth": 1,
        "freqs_per_bands": (
            2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
            4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4,
            12, 12, 12, 12, 12, 12, 12, 12,
            24, 24, 24, 24, 24, 24, 24, 24,
            48, 48, 48, 48, 48, 48, 48, 48, 128, 129,
        ),
        "dim_head": 64, "heads": 8, "attn_dropout": 0.1, "ff_dropout": 0.1,
        "flash_attn": True, "dim_freqs_in": 1025, "stft_n_fft": 2048,
        "stft_hop_length": 441, "stft_win_length": 2048, "stft_normalized": False,
        "mask_estimator_depth": 2, "multi_stft_resolution_loss_weight": 1.0,
        "multi_stft_resolutions_window_sizes": (4096, 2048, 1024, 512, 256),
        "multi_stft_hop_size": 147, "multi_stft_normalized": False,
    },
}


def find_roformer_runtime() -> str:
    env_py = os.environ.get("ROFORMER_PYTHON", "").strip()
    if env_py and Path(env_py).is_file():
        return env_py
    for cand in _RUNTIME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return ""


def _first_file(paths: tuple[str, ...]) -> str:
    for p in paths:
        if Path(p).is_file():
            return p
    return ""


def resolve_roformer_models(quality: str = "balanced") -> dict[str, Any]:
    q = "ultra" if str(quality or "").strip().lower() == "ultra" else "balanced"
    bs_ckpt = _first_file(_BS_EP317_CKPTS)
    bs_yaml = _first_file(_BS_EP317_YAMLS)
    kim_ckpt = _first_file(_KIM_MELBAND_CKPTS)
    kim_yaml = str(Path(kim_ckpt).with_suffix(".yaml")) if kim_ckpt and Path(kim_ckpt).with_suffix(".yaml").is_file() else ""
    derev_ckpt = _first_file(_DEREVERB_CKPTS)
    derev_yaml = str(Path(derev_ckpt).with_suffix(".yaml")) if derev_ckpt and Path(derev_ckpt).with_suffix(".yaml").is_file() else ""

    if q == "ultra" and kim_ckpt and kim_yaml:
        v_ckpt, v_yaml, v_ov, d_ov = kim_ckpt, kim_yaml, 3, 2
    elif bs_ckpt:
        v_ckpt, v_yaml, v_ov, d_ov = bs_ckpt, bs_yaml, 2, 2
    elif kim_ckpt and kim_yaml:
        v_ckpt, v_yaml, v_ov, d_ov = kim_ckpt, kim_yaml, 2, 2
    else:
        v_ckpt, v_yaml, v_ov, d_ov = "", "", 2, 2

    return {
        "quality": q,
        "runtime": find_roformer_runtime(),
        "vocal_ckpt": v_ckpt,
        "vocal_yaml": v_yaml,
        "vocal_overlap": v_ov,
        "dereverb_ckpt": derev_ckpt if derev_yaml else "",
        "dereverb_yaml": derev_yaml,
        "dereverb_overlap": d_ov,
        "ready": bool(find_roformer_runtime() and v_ckpt),
        "ultra_ready": bool(find_roformer_runtime() and kim_ckpt and kim_yaml),
        "balanced_ready": bool(find_roformer_runtime() and bs_ckpt),
    }


def _load_cfg(yaml_path: str) -> dict[str, Any]:
    if yaml_path and Path(yaml_path).is_file():
        import yaml

        with open(yaml_path, "r", encoding="utf-8") as f:
            return yaml.load(f, Loader=yaml.FullLoader)
    return _FALLBACK_EP317_CFG


_MODEL_CACHE: dict[tuple[str, str], tuple[Any, dict[str, Any]]] = {}
_CACHE_LOCK = __import__("threading").Lock()
_LAST_USED_TS: float = 0.0


def _get_or_load_roformer(ckpt_path: str, yaml_path: str, device: str) -> tuple[Any, dict[str, Any]]:
    import torch
    from audio_separator.separator.uvr_lib_v5.bs_roformer import BSRoformer
    from audio_separator.separator.uvr_lib_v5.mel_band_roformer import MelBandRoformer

    key = (ckpt_path, device)
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    if len(_MODEL_CACHE) >= 2:
        oldest_key = next(iter(_MODEL_CACHE))
        old_model, _ = _MODEL_CACHE.pop(oldest_key)
        del old_model
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    cfg = _load_cfg(yaml_path)
    mc = dict(cfg["model"])
    cls = MelBandRoformer if "num_bands" in mc else BSRoformer
    valid_keys = set(inspect.signature(cls.__init__).parameters) - {"self"}
    for k in [k for k in mc if k not in valid_keys]:
        mc.pop(k)
    model = cls(**mc)
    sd = torch.load(ckpt_path, map_location="cpu")
    if isinstance(sd, dict) and "state_dict" in sd:
        sd = sd["state_dict"]
    model.load_state_dict(sd, strict=False)
    del sd
    model.to(device).eval()
    _MODEL_CACHE[key] = (model, cfg)
    return model, cfg


def unload_cached_models() -> int:
    import torch

    with _CACHE_LOCK:
        n = len(_MODEL_CACHE)
        _MODEL_CACHE.clear()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        return n


def _run_roformer_chunked(
    mix_np: Any,
    ckpt_path: str,
    yaml_path: str,
    *,
    overlap: int = 2,
    device: str = "cuda",
    stage_tag: str = "",
    keep_resident: bool = False,
) -> Any:
    global _LAST_USED_TS
    import numpy as np
    import torch

    _LAST_USED_TS = time.time()
    model, cfg = _get_or_load_roformer(ckpt_path, yaml_path, device)

    chunk_size = int(cfg["audio"]["chunk_size"])
    orig_len = int(mix_np.shape[1])
    step = max(1, chunk_size // max(2, int(overlap)))
    border = chunk_size - step
    # 官方 ZFTurbo Roformer 边界镜像填充 + 平顶线性淡入淡出窗，彻底消除分块接缝相位伪影
    if orig_len > 2 * border and border > 0:
        work = np.pad(mix_np, ((0, 0), (border, border)), mode="reflect")
    else:
        border = 0
        work = mix_np
    pad_tail = max(0, chunk_size - int(work.shape[1]))
    if pad_tail > 0:
        work = np.pad(work, ((0, 0), (0, pad_tail)), mode="constant")
    total = int(work.shape[1])

    fade_size = max(1, chunk_size // 10)
    win = torch.ones(chunk_size, device=device, dtype=torch.float32)
    win[:fade_size] = torch.linspace(0.0, 1.0, fade_size, device=device, dtype=torch.float32)
    win[-fade_size:] = torch.linspace(1.0, 0.0, fade_size, device=device, dtype=torch.float32)
    win = win.clamp(min=1e-4)

    mix_t = torch.from_numpy(np.ascontiguousarray(work, dtype=np.float32))
    out = torch.zeros((2, total), device=device, dtype=torch.float32)
    acc = torch.zeros((1, total), device=device, dtype=torch.float32)

    starts = list(range(0, max(1, total - chunk_size + 1), step))
    if not starts or starts[-1] + chunk_size < total:
        starts.append(total - chunk_size)

    try:
        n_chunks = max(1, len(starts))
        with torch.no_grad(), torch.cuda.amp.autocast(enabled=(device == "cuda")):
            for idx, st in enumerate(starts, 1):
                part = mix_t[:, st : st + chunk_size].unsqueeze(0).to(device)
                pred = model(part)
                pred_f = (pred[0, 0] if pred.ndim == 4 else pred[0]).float()
                w = win.clone()
                if st == 0:
                    w[:fade_size] = 1.0
                if st + chunk_size >= total:
                    w[-fade_size:] = 1.0
                out[:, st : st + chunk_size] += pred_f * w
                acc[:, st : st + chunk_size] += w
                del part, pred, pred_f, w
                if stage_tag:
                    print(f"PROGRESS:{stage_tag}:{int(idx * 100 / n_chunks)}", flush=True)
        res = (out / acc.clamp(min=1e-6))[:, border : border + orig_len].cpu().numpy()
    finally:
        del out, acc, win, mix_t
        if not keep_resident:
            _MODEL_CACHE.pop((ckpt_path, device), None)
            del model
            gc.collect()
            if device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()
        _LAST_USED_TS = time.time()
    return res


def separate_file_pair(
    in_wav: str,
    out_vocal: str,
    out_inst: str,
    *,
    quality: str = "balanced",
    dereverb: bool = True,
    keep_resident: bool = False,
    emit_stdout_progress: bool = False,
) -> dict[str, Any]:
    import numpy as np
    import soundfile as sf
    import torch

    t0 = time.time()
    info = resolve_roformer_models(quality)
    if not info["vocal_ckpt"]:
        raise FileNotFoundError(f"未找到 Roformer 分离权重 (quality={quality})")
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    audio, sr = sf.read(in_wav, dtype="float32", always_2d=True)
    if audio.shape[1] == 1:
        audio = np.repeat(audio, 2, axis=1)
    elif audio.shape[1] > 2:
        audio = audio[:, :2]
    mix = audio.T

    with _CACHE_LOCK:
        voc = _run_roformer_chunked(
            mix,
            info["vocal_ckpt"],
            info["vocal_yaml"],
            overlap=int(info["vocal_overlap"]),
            device=dev,
            stage_tag=("vocal" if emit_stdout_progress else ""),
            keep_resident=keep_resident,
        )
        inst = mix - voc
        derev_used = ""
        if dereverb and info["dereverb_ckpt"]:
            voc = _run_roformer_chunked(
                voc,
                info["dereverb_ckpt"],
                info["dereverb_yaml"],
                overlap=int(info["dereverb_overlap"]),
                device=dev,
                stage_tag=("dereverb" if emit_stdout_progress else ""),
                keep_resident=keep_resident,
            )
            derev_used = Path(info["dereverb_ckpt"]).name

    sf.write(out_vocal, np.clip(voc.T, -1.0, 1.0), int(sr), subtype="PCM_16")
    sf.write(out_inst, np.clip(inst.T, -1.0, 1.0), int(sr), subtype="PCM_16")
    return {
        "ok": True,
        "quality": info["quality"],
        "device": dev,
        "vocal_model": Path(info["vocal_ckpt"]).name,
        "dereverb_model": derev_used,
        "elapsed_sec": round(time.time() - t0, 2),
    }


def _is_audio_off_flag(root_dir: str) -> bool:
    if not root_dir:
        return False
    flag = Path(root_dir) / "data" / "audio_override.flag"
    if not flag.is_file():
        return False
    try:
        raw = flag.read_text(encoding="ascii", errors="ignore").strip().splitlines()
        if not raw:
            return False
        parts = raw[0].strip().split("|")
        if parts[0].lower() != "off":
            return False
        if len(parts) >= 2 and parts[1].isdigit() and time.time() > int(parts[1]):
            return False
        return True
    except Exception:
        return False


def _serve_daemon(port: int, idle_unload_sec: int, root_dir: str) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    def _reaper() -> None:
        while True:
            time.sleep(15.0)
            if not _MODEL_CACHE:
                continue
            idle = time.time() - _LAST_USED_TS
            if idle >= idle_unload_sec or _is_audio_off_flag(root_dir):
                n = unload_cached_models()
                if n > 0:
                    print(f"[roformer-daemon] 空闲/省显存自动卸载 {n} 个分离模型释放显存", flush=True)

    threading.Thread(target=_reaper, daemon=True).start()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.startswith("/health"):
                self._send_json(200, {
                    "ok": True,
                    "loaded": [Path(k[0]).name for k in _MODEL_CACHE.keys()],
                    "idle_sec": round(max(0.0, time.time() - _LAST_USED_TS), 1) if _LAST_USED_TS > 0 else -1,
                })
                return
            self.send_error(404)

        def do_POST(self) -> None:
            if self.path.startswith("/unload"):
                n = unload_cached_models()
                self._send_json(200, {"ok": True, "unloaded": n})
                return
            if self.path.startswith("/separate"):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    req = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                    res = separate_file_pair(
                        str(req["in_wav"]),
                        str(req["out_vocal"]),
                        str(req["out_inst"]),
                        quality=str(req.get("quality") or "balanced"),
                        dereverb=bool(req.get("dereverb", False)),
                        keep_resident=True,
                    )
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return
            self.send_error(404)

    print(f"[roformer-daemon] 热驻留分离服务就绪 127.0.0.1:{port} (idle_unload={idle_unload_sec}s)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), _Handler).serve_forever()


def _main() -> None:
    ap = argparse.ArgumentParser(description="Roformer vocal separation & dereverb worker")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=8143)
    ap.add_argument("--idle-unload", type=int, default=300)
    ap.add_argument("--root-dir", default="")
    ap.add_argument("--in", dest="in_wav", default="")
    ap.add_argument("--out-vocal", default="")
    ap.add_argument("--out-inst", default="")
    ap.add_argument("--quality", default="balanced", choices=("balanced", "ultra"))
    ap.add_argument("--no-dereverb", action="store_true")
    args = ap.parse_args()

    if args.serve:
        _serve_daemon(args.port, max(30, int(args.idle_unload)), args.root_dir)
        return
    if not (args.in_wav and args.out_vocal and args.out_inst):
        ap.error("--in, --out-vocal, --out-inst are required when not using --serve")
    res = separate_file_pair(
        args.in_wav,
        args.out_vocal,
        args.out_inst,
        quality=args.quality,
        dereverb=(not args.no_dereverb),
        keep_resident=False,
        emit_stdout_progress=True,
    )
    print(json.dumps(res, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    _main()
