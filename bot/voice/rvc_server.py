"""常驻多音色热切换 RVC HiFi 服务（集成 Mavic-png/rvc-ui- 6 项离线高音质优化，100% 兼容 :8141 接口）。

接口：
    GET  /health                       -> {"ok": true, "model": "tianmei.pth", "fp32": true, ...}
    GET  /models                       -> {"current": "tianmei", "models": [...], "indexed_models": [...]}
    POST /convert?pitch=0&model=name   -> 请求体 wav 字节，按 model 热切换音色后返回 wav 字节
    POST /separate?dereverb=1          -> UVR5 HP5 主唱干声分离 + RMVPE 测音高建议移调
"""
from __future__ import annotations

import argparse, base64, io, json, os, re, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from rvc_hifi import (  # noqa: E402
    apply_deesser,
    apply_vocal_noise_gate,
    decode_wav_to_16k,
    load_index_bundle,
    patch_pipeline_gpu_index,
    patch_rmvpe_hifi,
    patch_sinegen_hifi,
    set_rmvpe_sing_mode,
    should_use_full_fp32,
)

RVC_DIR = r"F:\rvc\RVC20240604Nvidia\RVC20240604Nvidia"
DEFAULT_VOICES_ROOT = r"F:\rvc\RVC模型库;F:\rvc\RVC20240604Nvidia\Nv Sheng"
DEFAULT_DEESSER = float(os.environ.get("RVC_DEESSER_AMOUNT", "0.35") or "0.35")
DEFAULT_INDEX_RATE = float(os.environ.get("RVC_INDEX_RATE", "0.75") or "0.75")

VC, SHARED_RMVPE = None, None
DEFAULT_MODEL, CURRENT_MODEL = "", ""
VOICES_ROOTS: list[str] = []
CURRENT_INDEX_BUNDLE = None
FP32_MODE = False
MODEL_INDEX: dict[str, str] = {}
INDEX_FILES: dict[str, str] = {}
MODEL_META: dict[str, dict[str, object]] = {}
LOCK = threading.Lock()


def _split_roots(spec: str) -> list[str]:
    out: list[str] = []
    for raw in str(spec or "").replace("|", ";").split(";"):
        p = raw.strip().strip('"').strip("'")
        if p and p not in out:
            out.append(p)
    return out


def _find_dir_index(model_path: str) -> str:
    d = os.path.dirname(model_path)
    if not os.path.isdir(d):
        return ""
    stem = os.path.splitext(os.path.basename(model_path))[0].lower()
    entries = os.listdir(d)
    cands = [f for f in entries if f.lower().endswith(".index")]
    if not cands:
        return ""
    pth_count = sum(1 for f in entries if f.lower().endswith(".pth"))
    if pth_count > 1:
        # 共享分类目录（如 01_主力常用 / 04_二次元与动漫）严格按模型名边界匹配，杜绝跨模型串索引
        pat = re.compile(rf"(?:^|[_\-\s]){re.escape(stem)}(?:[_\-\.]|$)")
        matched = [f for f in cands if f.lower() == f"{stem}.index" or pat.search(f.lower())]
        if not matched:
            return ""
        matched.sort(
            key=lambda fn: (
                0 if fn.lower().startswith("added_") else (1 if "ivf" in fn.lower() else 2),
                len(fn),
            )
        )
        return os.path.join(d, matched[0])
    cands.sort(key=lambda fn: (0 if fn.lower().startswith("added_") else (1 if stem in fn.lower() else 2), len(fn)))
    return os.path.join(d, cands[0])


def scan_models(root_dirs: str | list[str], default_path: str) -> None:
    MODEL_INDEX.clear()
    INDEX_FILES.clear()
    MODEL_META.clear()
    roots = _split_roots(root_dirs) if isinstance(root_dirs, str) else list(root_dirs or [])

    def _register(full: str, category: str) -> None:
        raw_stem = os.path.splitext(os.path.basename(full))[0]
        k = raw_stem.lower()
        idx = _find_dir_index(full)
        if k in MODEL_INDEX:
            # 同名模型跨目录并存时，优先保留带 .index 的版本
            if idx and k not in INDEX_FILES:
                MODEL_INDEX[k] = full
                INDEX_FILES[k] = idx
                MODEL_META[k] = {"stem": raw_stem, "category": category, "has_index": True}
            return
        MODEL_INDEX[k] = full
        if idx:
            INDEX_FILES[k] = idx
        MODEL_META[k] = {"stem": raw_stem, "category": category, "has_index": bool(idx)}

    for rdir in roots:
        if not rdir or not os.path.isdir(rdir):
            continue
        rbase = os.path.basename(os.path.normpath(rdir))
        for cur, _dirs, files in os.walk(rdir):
            rel = os.path.relpath(cur, rdir)
            parts = [] if rel == "." else rel.replace("\\", "/").split("/")
            cat = parts[0] if (parts and rbase == "RVC模型库") else ("其他音色" if rbase != "RVC模型库" else "未分类")
            for fn in sorted(files):
                if fn.lower().endswith(".pth"):
                    _register(os.path.join(cur, fn), cat)
    if default_path and os.path.isfile(default_path):
        _register(default_path, "默认")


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
    global VC, SHARED_RMVPE, DEFAULT_MODEL, FP32_MODE, VOICES_ROOTS
    DEFAULT_MODEL = model_path
    VOICES_ROOTS = _split_roots(voices_root)
    scan_models(VOICES_ROOTS, model_path)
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


def convert(
    wav_bytes: bytes,
    pitch: int,
    model_name: str = "",
    deesser: float | None = None,
    rms_mix: float = 1.0,
    protect: float = 0.33,
    filter_radius: int = 3,
    index_rate: float | None = None,
    sing_mode: bool = False,
) -> bytes:
    import numpy as np, soundfile as sf

    target = resolve_model(model_name)
    audio_16k = decode_wav_to_16k(wav_bytes)
    if sing_mode:
        audio_16k = apply_vocal_noise_gate(audio_16k, 16000)
    rm = max(0.0, min(1.0, float(rms_mix)))
    pr = max(0.0, min(0.5, float(protect)))
    fr = max(0, min(7, int(filter_radius)))
    ir = DEFAULT_INDEX_RATE if index_rate is None else max(0.0, min(1.0, float(index_rate)))
    with LOCK:
        switch_weight_locked(target)
        set_rmvpe_sing_mode(SHARED_RMVPE, sing_mode)
        try:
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
                ir if CURRENT_INDEX_BUNDLE is not None else 0.0,
                VC.if_f0,
                fr,
                VC.tgt_sr,
                0,
                rm,
                VC.version,
                pr,
                None,
            )
            tgt_sr = int(VC.tgt_sr)
        finally:
            set_rmvpe_sing_mode(SHARED_RMVPE, False)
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


def estimate_f0(wav_bytes: bytes) -> dict:
    """使用常驻 RMVPE（歌唱宽音域态）快速测干声 p10 / 中位 / p90 音高。"""
    import numpy as np

    p10_f0, med_f0, p90_f0, v_ratio = 0.0, 0.0, 0.0, 0.0
    if SHARED_RMVPE is not None:
        a16 = decode_wav_to_16k(wav_bytes)
        with LOCK:
            set_rmvpe_sing_mode(SHARED_RMVPE, True)
            try:
                f0 = np.asarray(SHARED_RMVPE.infer_from_audio(a16, thred=0.025), dtype=np.float32)
            finally:
                set_rmvpe_sing_mode(SHARED_RMVPE, False)
        voiced = f0[(f0 >= 62.0) & (f0 <= 1050.0)]
        v_ratio = float(voiced.size / max(1, f0.size))
        if voiced.size >= 8:
            p10_f0 = float(np.percentile(voiced, 10))
            med_f0 = float(np.median(voiced))
            p90_f0 = float(np.percentile(voiced, 90))
    sugg_pitch = 12 if (62.0 < med_f0 < 175.0 and (p90_f0 <= 0.0 or p90_f0 * 2.0 <= 500.0)) else 0
    return {
        "ok": True,
        "p10_f0": round(p10_f0, 1),
        "median_f0": round(med_f0, 1),
        "p90_f0": round(p90_f0, 1),
        "voiced_ratio": round(v_ratio, 3),
        "suggested_pitch": sugg_pitch,
    }


def _uvr5_weight_path(name: str) -> str:
    p = os.path.join(RVC_DIR, "assets", "uvr5_weights", name)
    return p if os.path.isfile(p) else ""


def separate_vocals(wav_bytes: bytes, *, dereverb: bool = True) -> dict:
    """使用 UVR5 HP5_only_main_vocal 分离主唱干声与伴奏，可选去混响，并用 RMVPE 测中位音高。"""
    import numpy as np, torch
    from infer.modules.uvr5.vr import AudioPre, AudioPreDeEcho

    hp5_path = _uvr5_weight_path("HP5_only_main_vocal.pth") or _uvr5_weight_path("HP2_all_vocals.pth")
    if not hp5_path:
        raise FileNotFoundError("未找到 UVR5 人声分离权重 (HP5_only_main_vocal.pth)")
    deecho_path = _uvr5_weight_path("VR-DeEchoNormal.pth") if dereverb else ""

    with tempfile.TemporaryDirectory(prefix="rvc_uvr_") as td:
        in_wav = os.path.join(td, "clip.wav")
        voc_dir = os.path.join(td, "voc")
        ins_dir = os.path.join(td, "ins")
        dry_dir = os.path.join(td, "dry")
        with open(in_wav, "wb") as f:
            f.write(wav_bytes)

        with LOCK:
            pre, deecho = None, None
            try:
                dev = VC.config.device
                pre = AudioPre(agg=10, model_path=hp5_path, device=dev, is_half=False)
                pre._path_audio_(in_wav, ins_root=ins_dir, vocal_root=voc_dir, format="wav", is_hp3=False)
                del pre
                pre = None
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

                voc_files = [os.path.join(voc_dir, fn) for fn in os.listdir(voc_dir) if fn.lower().endswith(".wav")]
                ins_files = [os.path.join(ins_dir, fn) for fn in os.listdir(ins_dir) if fn.lower().endswith(".wav")]
                if not voc_files or not ins_files:
                    raise RuntimeError("UVR5 分离未生成完整干声/伴奏文件")
                final_voc = voc_files[0]
                final_ins = ins_files[0]

                if deecho_path:
                    try:
                        deecho = AudioPreDeEcho(agg=10, model_path=deecho_path, device=dev, is_half=False)
                        deecho._path_audio_(final_voc, vocal_root=None, ins_root=dry_dir, format="wav")
                        dry_files = [os.path.join(dry_dir, fn) for fn in os.listdir(dry_dir) if fn.lower().endswith(".wav")]
                        if dry_files:
                            final_voc = dry_files[0]
                    except Exception as exc:
                        print(f"[rvc-server] 去混响跳过，保留原干声: {exc}", flush=True)
                    finally:
                        del deecho
                        deecho = None
                        if torch.cuda.is_available():
                            torch.cuda.empty_cache()

                with open(final_voc, "rb") as f:
                    voc_bytes = f.read()
                with open(final_ins, "rb") as f:
                    ins_bytes = f.read()

                med_f0, v_ratio = 0.0, 0.0
                if SHARED_RMVPE is not None:
                    a16 = decode_wav_to_16k(voc_bytes)
                    f0 = np.asarray(SHARED_RMVPE.infer_from_audio(a16, thred=0.03), dtype=np.float32)
                    voiced = f0[(f0 >= 55.0) & (f0 <= 950.0)]
                    v_ratio = float(voiced.size / max(1, f0.size))
                    if voiced.size >= 8:
                        med_f0 = float(np.median(voiced))
            finally:
                if pre is not None:
                    del pre
                if deecho is not None:
                    del deecho
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

    sugg_pitch = 12 if (55.0 < med_f0 < 205.0) else 0
    print(
        f"[rvc-server] UVR5 分离完成: med_f0={med_f0:.1f}Hz voiced={v_ratio*100:.0f}% sugg_pitch={sugg_pitch:+d}",
        flush=True,
    )
    return {
        "ok": True,
        "vocal_b64": base64.b64encode(voc_bytes).decode("ascii"),
        "inst_b64": base64.b64encode(ins_bytes).decode("ascii"),
        "median_f0": round(med_f0, 1),
        "voiced_ratio": round(v_ratio, 3),
        "suggested_pitch": sugg_pitch,
    }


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
                "uvr5_ready": bool(_uvr5_weight_path("HP5_only_main_vocal.pth") or _uvr5_weight_path("HP2_all_vocals.pth")),
                "models": sorted(MODEL_INDEX.keys()),
                "indexed_models": sorted(INDEX_FILES.keys()),
                "catalog": sorted(
                    MODEL_META.values(),
                    key=lambda x: (str(x.get("category") or ""), str(x.get("stem") or "").lower()),
                ),
            }
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return
        self.send_error(404)

    def do_POST(self):
        if self.path.startswith("/rescan"):
            with LOCK:
                scan_models(VOICES_ROOTS or DEFAULT_VOICES_ROOT, DEFAULT_MODEL)
            self._send(
                200,
                json.dumps({"ok": True, "count": len(MODEL_INDEX), "indexed": len(INDEX_FILES)}, ensure_ascii=False).encode("utf-8"),
                "application/json",
            )
            return
        if self.path.startswith("/f0"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length)
                res = estimate_f0(data)
                self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json")
            except Exception as exc:
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
        if self.path.startswith("/separate"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length)
                qs = parse_qs(urlparse(self.path).query)
                derev = (qs.get("dereverb") or ["1"])[0].strip().lower() not in {"0", "false", "no"}
                res = separate_vocals(data, dereverb=derev)
                self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json")
            except Exception as exc:
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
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
            rm_raw = (qs.get("rms_mix") or [""])[0]
            pr_raw = (qs.get("protect") or [""])[0]
            fr_raw = (qs.get("filter_radius") or [""])[0]
            ir_raw = (qs.get("index_rate") or [""])[0]
            sm_raw = (qs.get("sing_mode") or ["0"])[0].strip().lower()
            rm = float(rm_raw) if rm_raw else 1.0
            pr = float(pr_raw) if pr_raw else 0.33
            fr = int(fr_raw) if fr_raw else 3
            ir = float(ir_raw) if ir_raw else None
            sm = sm_raw in {"1", "true", "yes"}
            out = convert(
                data,
                pitch,
                model_name=model_name,
                deesser=ds,
                rms_mix=rm,
                protect=pr,
                filter_radius=fr,
                index_rate=ir,
                sing_mode=sm,
            )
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
