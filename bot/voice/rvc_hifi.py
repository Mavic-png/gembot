"""离线 TTS->RVC 高音质加速核心（移植自 Mavic-png/rvc-ui-，零修改上游 RVC 代码）。

集成 6 项离线高收益优化：
1. 显存 >= 6 GB 自动全链路原生 23-bit FP32（HuBERT + RMVPE + net_g）
2. SineGen 泛音相位锁相 + 10 ms 线性平滑 U/V 切换（运行时热补丁）
3. RMVPE 逐帧置信度防半频塌陷门控 + 仅桥接 <=30 ms 微断层 + CPU 孤立八度劈叉清洗
4. 中文路径安全加载 .index + 纯 GPU FP16 Top-8 检索（免每次请求重读磁盘）
5. 自适应齿音抑制 DeEsser（5.5–9.5 kHz 动态削峰）
6. 内存 WAV 解码与重采样到 16 kHz（免写盘临时文件与 ffmpeg 子进程启动）
"""
from __future__ import annotations

import io
import math
import os
import types
from typing import Any

import numpy as np

GPU_INDEX_MAX_BYTES = 256 * 1024 * 1024


def should_use_full_fp32(device: Any) -> bool:
    """显存 >= 6 GB 的 CUDA 显卡默认启用全链路原生 FP32，支持 RVC_FULL_FP32=0/1 显式覆写。"""
    env = os.environ.get("RVC_FULL_FP32", "").strip()
    if env in {"0", "1"}:
        return env == "1"
    try:
        import torch

        dev_str = str(getattr(device, "type", device) or "").lower()
        if not dev_str.startswith("cuda") or not torch.cuda.is_available():
            return False
        props = torch.cuda.get_device_properties(device)
        return int(getattr(props, "total_memory", 0)) >= 6 * (1024 ** 3)
    except Exception:
        return False


def decode_wav_to_16k(wav_bytes: bytes) -> np.ndarray:
    """纯内存解码 WAV 并多相重采样到 16 kHz 单声道 float32，省掉临时文件落盘与 ffmpeg 子进程。"""
    import soundfile as sf
    from scipy.signal import resample_poly

    audio, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr.mean(axis=1, dtype=np.float32)
    arr = np.ascontiguousarray(arr.reshape(-1), dtype=np.float32)
    sr_int = int(sr)
    if sr_int != 16000 and arr.size > 0:
        g = math.gcd(16000, sr_int)
        arr = resample_poly(arr, 16000 // g, sr_int // g).astype(np.float32, copy=False)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak > 0.95:
        arr = arr / (peak / 0.95)
    return arr


def apply_deesser(audio: np.ndarray, sr: int, amount: float = 0.35) -> np.ndarray:
    """频段自适应齿音抑制（5.5–9.5 kHz 动态削峰，保留 10 kHz+ 空气感，零相位涂抹）。"""
    amt = max(0.0, min(1.0, float(amount or 0.0)))
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if amt <= 0.001 or x.size < 64 or sr < 16000:
        return x
    from scipy.signal import butter, lfilter, sosfilt

    sr_i = int(sr)
    nyq = max(1000.0, sr_i * 0.5)
    lo = min(5500.0, nyq * 0.55)
    hi = min(9500.0, nyq * 0.88)
    bp = butter(2, [lo, hi], btype="bandpass", fs=sr_i, output="sos")
    x64 = x.astype(np.float64, copy=False)
    sib = sosfilt(bp, x64)
    a_fast = 1.0 - math.exp(-1.0 / (0.003 * sr_i))
    a_broad = 1.0 - math.exp(-1.0 / (0.025 * sr_i))
    a_gain = 1.0 - math.exp(-1.0 / (0.045 * sr_i))
    sib_env = lfilter([a_fast], [1.0, -(1.0 - a_fast)], np.abs(sib))
    full_env = lfilter([a_broad], [1.0, -(1.0 - a_broad)], np.abs(x64))
    thr = np.maximum(0.006, 0.20 * full_env)
    excess = np.maximum(sib_env - thr, 0.0) / (sib_env + 1e-6)
    red_db = 12.0 * amt * excess
    gain = np.power(10.0, -red_db / 20.0)
    gain, _ = lfilter([a_gain], [1.0, -(1.0 - a_gain)], gain, zi=np.array([1.0 - a_gain], dtype=np.float64))
    y = x64 - sib * (1.0 - gain)
    return np.clip(y, -1.0, 1.0).astype(np.float32)


def apply_vocal_noise_gate(
    audio: np.ndarray,
    sr: int = 16000,
    thresh_db: float = -46.0,
    ratio: float = 4.0,
) -> np.ndarray:
    """平滑下行软噪声门（15ms Attack / 90ms Release），清除分离干声静音段的残余镲片与混响底噪。"""
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if x.size < 320 or sr < 8000:
        return x
    hop = max(1, int(sr * 0.01))
    nf = x.size // hop
    if nf < 8:
        return x
    frames = x[: nf * hop].reshape(nf, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak_rms = float(np.percentile(rms, 95))
    if peak_rms <= 1e-4:
        return x
    thr = max(10.0 ** (float(thresh_db) / 20.0), peak_rms * 0.018)
    gains = np.ones(nf, dtype=np.float32)
    below = rms < thr
    if np.any(below):
        gains[below] = np.clip((rms[below] / thr) ** max(1.0, float(ratio) - 1.0), 0.05, 1.0)
    att = math.exp(-1.0 / 1.5)   # ~15ms
    rel = math.exp(-1.0 / 9.0)   # ~90ms
    cur = float(gains[0])
    for i in range(nf):
        target = float(gains[i])
        coeff = att if target > cur else rel
        cur = coeff * cur + (1.0 - coeff) * target
        gains[i] = cur
    sample_idx = np.arange(x.size, dtype=np.float32) / float(hop)
    frame_idx = np.arange(nf, dtype=np.float32)
    env = np.interp(sample_idx, frame_idx, gains).astype(np.float32)
    return (x * env).astype(np.float32)


def gate_rmvpe_f0_by_conf(f0: np.ndarray, max_prob: np.ndarray) -> np.ndarray:
    """说话模式：基于 RMVPE 逐帧置信度（max_prob）抑制气声/弱音段的半频塌陷。"""
    out = np.asarray(f0, dtype=np.float32).copy()
    prob = np.asarray(max_prob, dtype=np.float32)
    hi_mask = (out > 50.0) & (prob >= 0.12)
    if not np.any(hi_mask):
        return out
    ref_semi = float(np.median(12.0 * np.log2(out[hi_mask])))
    voiced = out > 0.0
    lo_mask = voiced & (prob < 0.10)
    if not np.any(lo_mask):
        return out
    semi = np.where(voiced, 12.0 * np.log2(np.maximum(out, 1.0)), 0.0)
    diff = semi - ref_semi
    bad = lo_mask & (
        (diff < -4.0)
        | (np.abs(diff) > 8.5)
        | ((prob < 0.055) & (np.abs(diff) > 3.5))
    )
    if np.any(bad):
        out[bad] = 0.0
    return out


def gate_rmvpe_f0_singing(f0: np.ndarray, max_prob: np.ndarray) -> np.ndarray:
    """唱歌模式宽音域门控：保留假声高音与弱混长尾音，仅拦截超低频底噪与极低置信度八度塌陷。"""
    out = np.asarray(f0, dtype=np.float32).copy()
    prob = np.asarray(max_prob, dtype=np.float32)
    out[(out > 0.0) & ((out < 62.0) | (out > 1100.0))] = 0.0
    hi_mask = (out >= 65.0) & (prob >= 0.10)
    if not np.any(hi_mask):
        return out
    ref_semi = float(np.median(12.0 * np.log2(out[hi_mask])))
    voiced = out > 0.0
    semi = np.where(voiced, 12.0 * np.log2(np.maximum(out, 1.0)), 0.0)
    diff = semi - ref_semi
    bad = voiced & (prob < 0.038) & ((diff < -10.5) | (diff > 18.0))
    if np.any(bad):
        out[bad] = 0.0
    return out


def bridge_short_unvoiced(f0: np.ndarray, max_gap: int = 3, max_jump_semi: float = 5.0) -> np.ndarray:
    """桥接浊音内部微断层（说话 <=30ms，唱歌 <=50ms），保留真实清辅音/气口 f0=0。"""
    out = np.asarray(f0, dtype=np.float32).copy()
    n = out.shape[0]
    if n < 3:
        return out
    i = 0
    while i < n:
        if out[i] > 0.0:
            i += 1
            continue
        j = i
        while j < n and out[j] <= 0.0:
            j += 1
        gap = j - i
        if i > 0 and j < n and gap <= max_gap:
            lf, rf = float(out[i - 1]), float(out[j])
            if lf > 20.0 and rf > 20.0 and abs(12.0 * math.log2(rf / lf)) <= max_jump_semi:
                for k in range(gap):
                    out[i + k] = lf + ((k + 1.0) / (gap + 1.0)) * (rf - lf)
        i = j
    return out


def clean_f0_spikes(f0: np.ndarray, spike_semi: float = 5.5) -> np.ndarray:
    """在 CPU numpy 侧抑制 1–2 帧孤立八度劈叉。"""
    out = np.asarray(f0, dtype=np.float32).copy()
    n = out.shape[0]
    if n < 5:
        return out
    valid = out > 20.0
    if int(np.count_nonzero(valid)) < 5:
        return out
    semi = np.where(valid, 12.0 * np.log2(np.maximum(out, 1.0)), 0.0)
    s2_thr = spike_semi + 0.5
    for i in range(2, n - 2):
        if not (valid[i - 1] and valid[i] and valid[i + 1]):
            continue
        left = 0.5 * (semi[i - 2] + semi[i - 1]) if valid[i - 2] else semi[i - 1]
        right = 0.5 * (semi[i + 1] + semi[i + 2]) if valid[i + 2] else semi[i + 1]
        if abs(left - right) <= 3.5:
            ref = 0.5 * (left + right)
            if abs(semi[i] - ref) >= spike_semi:
                semi[i] = ref
                out[i] = float(2.0 ** (ref / 12.0))
    for i in range(1, n - 3):
        if not (valid[i - 1] and valid[i] and valid[i + 1] and valid[i + 2]):
            continue
        if abs(semi[i - 1] - semi[i + 2]) <= 3.5:
            ref = 0.5 * (semi[i - 1] + semi[i + 2])
            if abs(semi[i] - ref) >= s2_thr and abs(semi[i + 1] - ref) >= s2_thr:
                s1 = semi[i - 1] + (semi[i + 2] - semi[i - 1]) / 3.0
                s2 = semi[i - 1] + 2.0 * (semi[i + 2] - semi[i - 1]) / 3.0
                semi[i], semi[i + 1] = s1, s2
                out[i] = float(2.0 ** (s1 / 12.0))
                out[i + 1] = float(2.0 ** (s2 / 12.0))
    return out


def set_rmvpe_sing_mode(rmvpe: Any, enabled: bool) -> None:
    if rmvpe is not None:
        rmvpe._rvc_sing_mode = bool(enabled)


def patch_rmvpe_hifi(rmvpe: Any) -> Any:
    """为上游 RMVPE 实例注入置信度门控（自动区分说话窄窗与唱歌宽音域）+ 微断层桥接 + 孤立八度清洗。"""
    if rmvpe is None or getattr(rmvpe, "_rvc_hifi_patched", False):
        return rmvpe
    import torch

    rmvpe._rvc_sing_mode = False

    def _hifi_infer_from_audio(self, audio, thred=0.03):
        is_sing = bool(getattr(self, "_rvc_sing_mode", False))
        eff_thred = min(float(thred), 0.025) if is_sing else float(thred)
        if not torch.is_tensor(audio):
            audio = torch.from_numpy(np.asarray(audio, dtype=np.float32))
        mel = self.mel_extractor(audio.float().to(self.device).unsqueeze(0), center=True)
        hidden = self.mel2hidden(mel)
        if "privateuseone" not in str(self.device):
            hidden_np = hidden.squeeze(0).float().cpu().numpy()
        else:
            hidden_np = np.asarray(hidden[0], dtype=np.float32)
        max_prob = np.max(hidden_np, axis=1)
        f0 = self.decode(hidden_np, thred=eff_thred)
        if is_sing:
            f0 = gate_rmvpe_f0_singing(f0, max_prob)
            f0 = bridge_short_unvoiced(f0, max_gap=5, max_jump_semi=6.5)
            f0 = clean_f0_spikes(f0, spike_semi=7.5)
        else:
            f0 = gate_rmvpe_f0_by_conf(f0, max_prob)
            f0 = bridge_short_unvoiced(f0, max_gap=3, max_jump_semi=5.0)
            f0 = clean_f0_spikes(f0, spike_semi=5.5)
        return f0

    rmvpe.infer_from_audio = types.MethodType(_hifi_infer_from_audio, rmvpe)
    rmvpe._rvc_hifi_patched = True
    return rmvpe


def patch_sinegen_hifi(net_g: Any) -> bool:
    """运行时为上游 SineGen 注入泛音相位锁相 + 10 ms 线性平滑 U/V 切换（幂等、零改上游）。"""
    sin_gen = getattr(getattr(getattr(net_g, "dec", None), "m_source", None), "l_sin_gen", None)
    if sin_gen is None:
        return False
    if getattr(sin_gen, "_rvc_hifi_patched", False):
        return True
    import torch
    import torch.nn.functional as F

    def _hifi_forward(self, f0, upp):
        with torch.no_grad():
            f0_t = f0[:, None].transpose(1, 2)
            f0_buf = torch.zeros(f0_t.shape[0], f0_t.shape[1], self.dim, device=f0_t.device)
            f0_buf[:, :, 0] = f0_t[:, :, 0]
            for idx in range(self.harmonic_num):
                f0_buf[:, :, idx + 1] = f0_buf[:, :, 0] * (idx + 2)
            rad_values = (f0_buf / self.sampling_rate) % 1
            tmp_over_one = torch.cumsum(rad_values, 1) * upp
            tmp_over_one = F.interpolate(
                tmp_over_one.transpose(2, 1), scale_factor=float(upp), mode="linear", align_corners=True
            ).transpose(2, 1)
            rad_values = F.interpolate(
                rad_values.transpose(2, 1), scale_factor=float(upp), mode="nearest"
            ).transpose(2, 1)
            tmp_over_one %= 1
            tmp_over_one_idx = (tmp_over_one[:, 1:, :] - tmp_over_one[:, :-1, :]) < 0
            cumsum_shift = torch.zeros_like(rad_values)
            cumsum_shift[:, 1:, :] = tmp_over_one_idx * -1.0
            sine_waves = torch.sin(torch.cumsum(rad_values + cumsum_shift, dim=1) * 2 * torch.pi)
            sine_waves = sine_waves * self.sine_amp
            uv = self._f02uv(f0_t)
            if uv.shape[1] > 1:
                uv = F.interpolate(
                    uv.transpose(2, 1), scale_factor=float(upp), mode="linear", align_corners=False
                ).transpose(2, 1)
            else:
                uv = F.interpolate(uv.transpose(2, 1), scale_factor=float(upp), mode="nearest").transpose(2, 1)
            noise_amp = uv * self.noise_std + (1 - uv) * self.sine_amp / 3
            noise = noise_amp * torch.randn_like(sine_waves)
            sine_waves = sine_waves * uv + noise
        return sine_waves, uv, noise

    sin_gen.forward = types.MethodType(_hifi_forward, sin_gen)
    sin_gen._rvc_hifi_patched = True
    return True


class IndexBundle:
    """已加载的 .index 索引资源包（支持中文路径安全反序列化与 GPU FP16 检索）。"""

    __slots__ = (
        "path", "backend", "ntotal", "dim",
        "cpu_index", "big_npy", "gpu_db", "gpu_half_n2", "gpu_n2_f32", "use_fp16_dist",
    )

    def __init__(self, path: str = "", backend: str = "none") -> None:
        self.path = path
        self.backend = backend
        self.ntotal = 0
        self.dim = 0
        self.cpu_index = None
        self.big_npy = None
        self.gpu_db = None
        self.gpu_half_n2 = None
        self.gpu_n2_f32 = None
        self.use_fp16_dist = True


def load_index_bundle(index_path: str, device: Any, max_gpu_bytes: int = GPU_INDEX_MAX_BYTES) -> IndexBundle | None:
    """安全读取中文/非 ASCII 路径 .index，并在显存预算内构建 GPU FP16 检索矩阵。"""
    p = (index_path or "").strip()
    if not p or not os.path.isfile(p):
        return None
    import faiss
    import torch

    with open(p, "rb") as f:
        raw = np.frombuffer(f.read(), dtype=np.uint8)
    idx = faiss.deserialize_index(raw)
    ntotal = int(getattr(idx, "ntotal", 0) or 0)
    dim = int(getattr(idx, "d", 0) or 0)
    if ntotal <= 0 or dim <= 0:
        return None
    big_npy = np.ascontiguousarray(idx.reconstruct_n(0, ntotal), dtype=np.float32)
    bundle = IndexBundle(path=p, backend="cpu_faiss")
    bundle.ntotal = ntotal
    bundle.dim = dim
    bundle.cpu_index = idx
    bundle.big_npy = big_npy

    dev_str = str(getattr(device, "type", device) or "").lower()
    if dev_str.startswith("cuda") and (ntotal * dim * 2) <= int(max_gpu_bytes):
        try:
            n2 = np.einsum("ij,ij->i", big_npy, big_npy).astype(np.float32)
            use_fp16_dist = bool(float(np.max(n2)) < 30000.0)
            bundle.gpu_db = torch.from_numpy(big_npy).to(device=device, dtype=torch.float16)
            bundle.gpu_n2_f32 = torch.from_numpy(n2).to(device=device, dtype=torch.float32).unsqueeze(0)
            if use_fp16_dist:
                bundle.gpu_half_n2 = (0.5 * bundle.gpu_n2_f32).to(torch.float16)
            bundle.use_fp16_dist = use_fp16_dist
            bundle.backend = "gpu_fp16"
            bundle.cpu_index = None
            bundle.big_npy = None
        except Exception:
            bundle.gpu_db = bundle.gpu_half_n2 = bundle.gpu_n2_f32 = None
            bundle.backend = "cpu_faiss"
    return bundle


def search_index_gpu(bundle: IndexBundle, q_slice: Any) -> Any:
    """纯 GPU FP16 精确 Top-8 检索与反距离平方加权，零 GPU↔CPU 同步。"""
    import torch

    db = bundle.gpu_db
    k = min(8, db.shape[0])
    q_f16 = q_slice.to(torch.float16)
    dot = torch.matmul(q_f16, db.t())
    if bundle.use_fp16_dist and bundle.gpu_half_n2 is not None:
        score_proxy = bundle.gpu_half_n2 - dot
        top_proxy, ix = torch.topk(score_proxy, k=k, dim=1, largest=False, sorted=False)
        q_n2 = (q_slice.float() ** 2).sum(dim=1, keepdim=True)
        d2 = torch.clamp(q_n2 + 2.0 * top_proxy.float(), min=1e-6)
    else:
        q_n2 = (q_slice.float() ** 2).sum(dim=1, keepdim=True)
        d2 = torch.clamp(q_n2 + bundle.gpu_n2_f32 - 2.0 * dot.float(), min=1e-6)
        d2, ix = torch.topk(d2, k=k, dim=1, largest=False, sorted=False)
    w = torch.reciprocal(d2).square()
    w = w / w.sum(dim=1, keepdim=True)
    mixed = torch.sum(db[ix].float() * w.unsqueeze(-1), dim=1)
    return mixed.to(q_slice.dtype)


def patch_pipeline_gpu_index(pipeline: Any, bundle: IndexBundle | None) -> None:
    """为上游 Pipeline 注入常驻 GPU FP16 / 缓存 CPU FAISS 检索，避免每次请求重读磁盘 .index。"""
    pipeline._hifi_index_bundle = bundle
    if getattr(pipeline, "_rvc_hifi_vc_patched", False):
        return
    from time import time as ttime
    import torch
    import torch.nn.functional as F

    def _hifi_vc(
        self, model, net_g, sid, audio0, pitch, pitchf, times,
        index, big_npy, index_rate, version, protect,
    ):
        feats = torch.from_numpy(audio0)
        feats = feats.half() if self.is_half else feats.float()
        if feats.dim() == 2:
            feats = feats.mean(-1)
        feats = feats.view(1, -1)
        padding_mask = torch.zeros(feats.shape, dtype=torch.bool, device=self.device)
        inputs = {
            "source": feats.to(self.device),
            "padding_mask": padding_mask,
            "output_layer": 9 if version == "v1" else 12,
        }
        t0 = ttime()
        with torch.no_grad():
            logits = model.extract_features(**inputs)
            feats = model.final_proj(logits[0]) if version == "v1" else logits[0]
        if protect < 0.5 and pitch is not None and pitchf is not None:
            feats0 = feats.clone()

        b: IndexBundle | None = getattr(self, "_hifi_index_bundle", None)
        rate = float(index_rate or 0.0)
        if b is not None and rate > 0.0 and b.dim == feats.shape[-1]:
            if b.backend == "gpu_fp16" and b.gpu_db is not None:
                mixed = search_index_gpu(b, feats[0])
                feats = mixed.unsqueeze(0) * rate + (1.0 - rate) * feats
            elif b.cpu_index is not None and b.big_npy is not None:
                npy = feats[0].float().cpu().numpy()
                score, ix = b.cpu_index.search(npy, k=8)
                if (ix >= 0).all():
                    w = np.square(1.0 / np.maximum(score, 1e-6))
                    w /= w.sum(axis=1, keepdims=True)
                    npy = np.sum(b.big_npy[ix] * np.expand_dims(w, axis=2), axis=1)
                    feats = (
                        torch.from_numpy(npy).unsqueeze(0).to(device=self.device, dtype=feats.dtype) * rate
                        + (1.0 - rate) * feats
                    )

        feats = F.interpolate(feats.permute(0, 2, 1), scale_factor=2).permute(0, 2, 1)
        if protect < 0.5 and pitch is not None and pitchf is not None:
            feats0 = F.interpolate(feats0.permute(0, 2, 1), scale_factor=2).permute(0, 2, 1)
        t1 = ttime()
        p_len = audio0.shape[0] // self.window
        if feats.shape[1] < p_len:
            p_len = feats.shape[1]
            if pitch is not None and pitchf is not None:
                pitch = pitch[:, :p_len]
                pitchf = pitchf[:, :p_len]
        if protect < 0.5 and pitch is not None and pitchf is not None:
            pitchff = pitchf.clone()
            pitchff[pitchf > 0] = 1
            pitchff[pitchf < 1] = protect
            pitchff = pitchff.unsqueeze(-1)
            feats = (feats * pitchff + feats0 * (1 - pitchff)).to(feats0.dtype)
        p_len_t = torch.tensor([p_len], device=self.device).long()
        with torch.no_grad():
            hasp = pitch is not None and pitchf is not None
            arg = (feats, p_len_t, pitch, pitchf, sid) if hasp else (feats, p_len_t, sid)
            audio1 = (net_g.infer(*arg)[0][0, 0]).data.cpu().float().numpy()
        del feats, p_len_t, padding_mask
        t2 = ttime()
        times[0] += t1 - t0
        times[2] += t2 - t1
        return audio1

    pipeline.vc = types.MethodType(_hifi_vc, pipeline)
    pipeline._rvc_hifi_vc_patched = True
