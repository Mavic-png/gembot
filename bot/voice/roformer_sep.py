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
_KARAOKE_CKPTS = (
    r"F:\rvc\pymss_models\models\karaoke\mel_band_roformer_karaoke_gabox_v2.ckpt",
    r"F:\rvc\pymss_models\models\karaoke\mel_band_roformer_karaoke_becruily.ckpt",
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
    kar_ckpt = _first_file(_KARAOKE_CKPTS)
    kar_yaml = str(Path(kar_ckpt).with_suffix(".yaml")) if kar_ckpt and Path(kar_ckpt).with_suffix(".yaml").is_file() else ""
    derev_ckpt = _first_file(_DEREVERB_CKPTS)
    derev_yaml = str(Path(derev_ckpt).with_suffix(".yaml")) if derev_ckpt and Path(derev_ckpt).with_suffix(".yaml").is_file() else ""

    if q == "ultra" and kim_ckpt and kim_yaml:
        v_ckpt, v_yaml, v_ov, k_ov, d_ov = kim_ckpt, kim_yaml, 3, 3, 2
    elif bs_ckpt:
        v_ckpt, v_yaml, v_ov, k_ov, d_ov = bs_ckpt, bs_yaml, 2, 2, 2
    elif kim_ckpt and kim_yaml:
        v_ckpt, v_yaml, v_ov, k_ov, d_ov = kim_ckpt, kim_yaml, 2, 2, 2
    else:
        v_ckpt, v_yaml, v_ov, k_ov, d_ov = "", "", 2, 2, 2

    return {
        "quality": q,
        "runtime": find_roformer_runtime(),
        "vocal_ckpt": v_ckpt,
        "vocal_yaml": v_yaml,
        "vocal_overlap": v_ov,
        "karaoke_ckpt": kar_ckpt if kar_yaml else "",
        "karaoke_yaml": kar_yaml,
        "karaoke_overlap": k_ov,
        "dereverb_ckpt": derev_ckpt if derev_yaml else "",
        "dereverb_yaml": derev_yaml,
        "dereverb_overlap": d_ov,
        "ready": bool(find_roformer_runtime() and v_ckpt),
        "ultra_ready": bool(find_roformer_runtime() and kim_ckpt and kim_yaml),
        "balanced_ready": bool(find_roformer_runtime() and bs_ckpt),
        "karaoke_ready": bool(find_roformer_runtime() and kar_ckpt and kar_yaml),
    }


def _load_cfg(yaml_path: str) -> dict[str, Any]:
    if yaml_path and Path(yaml_path).is_file():
        import yaml

        with open(yaml_path, "r", encoding="utf-8") as f:
            return yaml.load(f, Loader=yaml.FullLoader)
    return _FALLBACK_EP317_CFG


def _run_roformer_chunked(
    mix_np: Any,
    ckpt_path: str,
    yaml_path: str,
    *,
    overlap: int = 2,
    device: str = "cuda",
    stage_tag: str = "",
) -> Any:
    import numpy as np
    import torch
    from audio_separator.separator.uvr_lib_v5.bs_roformer import BSRoformer
    from audio_separator.separator.uvr_lib_v5.mel_band_roformer import MelBandRoformer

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
        del model, out, acc, win, mix_t
        gc.collect()
        if device == "cuda" and torch.cuda.is_available():
            torch.cuda.empty_cache()
    return res


def _main() -> None:
    ap = argparse.ArgumentParser(description="Roformer vocal/karaoke/dereverb separation worker")
    ap.add_argument("--in", dest="in_wav", required=True)
    ap.add_argument("--out-vocal", required=True)
    ap.add_argument("--out-inst", required=True)
    ap.add_argument("--quality", default="balanced", choices=("balanced", "ultra"))
    ap.add_argument("--no-karaoke", action="store_true")
    ap.add_argument("--no-dereverb", action="store_true")
    args = ap.parse_args()

    import numpy as np
    import soundfile as sf
    import torch

    t0 = time.time()
    info = resolve_roformer_models(args.quality)
    if not info["vocal_ckpt"]:
        raise FileNotFoundError(f"未找到 Roformer 分离权重 (quality={args.quality})")
    dev = "cuda" if torch.cuda.is_available() else "cpu"

    audio, sr = sf.read(args.in_wav, dtype="float32", always_2d=True)
    if audio.shape[1] == 1:
        audio = np.repeat(audio, 2, axis=1)
    elif audio.shape[1] > 2:
        audio = audio[:, :2]
    mix = audio.T  # (2, N)

    voc = _run_roformer_chunked(
        mix, info["vocal_ckpt"], info["vocal_yaml"], overlap=int(info["vocal_overlap"]), device=dev, stage_tag="vocal"
    )
    inst = mix - voc

    kar_used = ""
    back_ratio = 0.0
    if (not args.no_karaoke) and info["karaoke_ckpt"]:
        lead = _run_roformer_chunked(
            voc, info["karaoke_ckpt"], info["karaoke_yaml"], overlap=int(info["karaoke_overlap"]), device=dev, stage_tag="karaoke"
        )
        backing = voc - lead
        lead_rms = float(np.sqrt(np.mean(lead * lead)))
        back_rms = float(np.sqrt(np.mean(backing * backing)))
        back_ratio = back_rms / max(lead_rms, 1e-6)
        # 仅当存在明显和声/伴唱能量 (>2.5%) 时把和声回融进伴奏，纯独唱曲目保持伴奏绝对干净
        if back_ratio > 0.025:
            inst = inst + backing
        voc = lead
        kar_used = Path(info["karaoke_ckpt"]).name

    derev_used = ""
    if (not args.no_dereverb) and info["dereverb_ckpt"]:
        voc = _run_roformer_chunked(
            voc, info["dereverb_ckpt"], info["dereverb_yaml"], overlap=int(info["dereverb_overlap"]), device=dev, stage_tag="dereverb"
        )
        derev_used = Path(info["dereverb_ckpt"]).name

    sf.write(args.out_vocal, np.clip(voc.T, -1.0, 1.0), int(sr), subtype="PCM_16")
    sf.write(args.out_inst, np.clip(inst.T, -1.0, 1.0), int(sr), subtype="PCM_16")
    print(
        json.dumps(
            {
                "ok": True,
                "quality": info["quality"],
                "device": dev,
                "vocal_model": Path(info["vocal_ckpt"]).name,
                "karaoke_model": kar_used,
                "backing_ratio": round(back_ratio, 3),
                "dereverb_model": derev_used,
                "elapsed_sec": round(time.time() - t0, 2),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    _main()
