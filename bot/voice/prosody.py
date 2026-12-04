"""真人级语音情感韵律与微节奏引擎（v1.0 Phase 2）：文本口语换气塑形 · 多维情感参数联动 · 纯 NumPy WSOLA 变速与停顿微调。"""
from __future__ import annotations

import io
import re
import wave
from typing import Any

_DISCOURSE_STARTERS = (
    "说实话", "讲道理", "老实说", "说真的", "诶对了", "坦白说", "其实", "不过", "不是", "你看",
)
_CONJUNCTIONS = ("没想到", "但是", "结果", "不然", "而且", "所以", "明明")
_MID_ADVERBIALS = ("刚才", "刚刚", "今天", "昨晚", "晚上", "下午", "中午", "平时", "反正", "本来", "感觉", "好像", "突然")
_PUNCT_SET = set("，,。！？!?；;：:…~～、")
_STUTTER_RE = re.compile(r"(才、才|我[…\.]{1,3}我|唔[…\.]{1,3}|呃[…\.]{1,3}|那[…\.]{1,3}那个)")
_UMOOD_TAG_RE = re.compile(r"\[\s*UMOOD\s*[:：]\s*[^\]]+\]", re.IGNORECASE)
_ROBOTIC_LAUGH_RE = re.compile(r"[，,\s]*哈{2,6}[！!？?]*")

_EMOTION_PRESETS: dict[str, dict[str, float]] = {
    "neutral": {
        "speed": 1.00, "pause_scale": 1.00, "cfg_scale": 1.10, "pitch_delta": 0,
        "rvc_rms_mix": 0.25, "rvc_protect": 0.45, "rvc_index_rate": 0.75, "volume_gain": 1.00,
    },
    "happy": {
        "speed": 1.05, "pause_scale": 0.90, "cfg_scale": 1.20, "pitch_delta": 1,
        "rvc_rms_mix": 0.28, "rvc_protect": 0.42, "rvc_index_rate": 0.75, "volume_gain": 1.04,
    },
    "smug": {
        "speed": 1.04, "pause_scale": 0.92, "cfg_scale": 1.22, "pitch_delta": 1,
        "rvc_rms_mix": 0.28, "rvc_protect": 0.42, "rvc_index_rate": 0.76, "volume_gain": 1.04,
    },
    "shy": {
        "speed": 0.96, "pause_scale": 1.12, "cfg_scale": 1.14, "pitch_delta": 1,
        "rvc_rms_mix": 0.22, "rvc_protect": 0.48, "rvc_index_rate": 0.68, "volume_gain": 0.94,
    },
    "angry": {
        "speed": 1.07, "pause_scale": 0.86, "cfg_scale": 1.24, "pitch_delta": 1,
        "rvc_rms_mix": 0.32, "rvc_protect": 0.38, "rvc_index_rate": 0.78, "volume_gain": 1.08,
    },
    "lazy": {
        "speed": 0.92, "pause_scale": 1.20, "cfg_scale": 1.02, "pitch_delta": -1,
        "rvc_rms_mix": 0.20, "rvc_protect": 0.48, "rvc_index_rate": 0.66, "volume_gain": 0.90,
    },
    "tender": {
        "speed": 0.93, "pause_scale": 1.16, "cfg_scale": 1.04, "pitch_delta": 0,
        "rvc_rms_mix": 0.20, "rvc_protect": 0.48, "rvc_index_rate": 0.68, "volume_gain": 0.93,
    },
    "surprised": {
        "speed": 1.06, "pause_scale": 0.88, "cfg_scale": 1.22, "pitch_delta": 1,
        "rvc_rms_mix": 0.30, "rvc_protect": 0.40, "rvc_index_rate": 0.76, "volume_gain": 1.06,
    },
}


def shape_text_for_natural_prosody(text: str, mood: str | None = None) -> str:
    """在送入 Breeze TTS 前对口语文本做轻量换气与标点塑形，消除机器人平读感。"""
    s = _UMOOD_TAG_RE.sub("", text or "").strip()
    if len(s) < 4:
        return s
    # 0. 剥离句中/句尾纯文字笑声词「哈哈/哈哈哈」（TTS 直读「哈哈」极像人机，笑意改由语气指令自然传达）
    no_laugh = _ROBOTIC_LAUGH_RE.sub("", s).strip("，, ")
    if len(no_laugh) >= 4:
        s = no_laugh
    # 1. 保留傲娇/害羞小口吃为短气口逗号
    s = _STUTTER_RE.sub(lambda m: m.group(0).replace("、", "，").replace("…", "，").replace("...", "，"), s)
    # 2. 话语起始词后若紧跟 >=6 个汉字且无停顿，加自然气口逗号
    for st in _DISCOURSE_STARTERS:
        if s.startswith(st) and len(s) >= len(st) + 6 and s[len(st)] not in _PUNCT_SET:
            s = f"{st}，{s[len(st):]}"
            break
    # 3. 逐分句插入长句转折/状语换气点
    parts = re.split(r"([，,。！？!?；;])", s)
    rebuilt: list[str] = []
    for seg in parts:
        if len(seg) >= 15 and seg not in _PUNCT_SET:
            inserted = False
            for cj in _CONJUNCTIONS:
                idx = seg.find(cj, 4)
                if 4 <= idx <= len(seg) - 4 and seg[idx - 1] not in _PUNCT_SET:
                    seg = f"{seg[:idx]}，{seg[idx:]}"
                    inserted = True
                    break
            if not inserted and len(seg) >= 20:
                for adv in _MID_ADVERBIALS:
                    idx = seg.find(adv, 4)
                    end_i = idx + len(adv)
                    if 4 <= idx <= len(seg) - 6 and seg[end_i] not in _PUNCT_SET:
                        seg = f"{seg[:end_i]}，{seg[end_i:]}"
                        break
        rebuilt.append(seg)
    s = "".join(rebuilt)
    # 4. 情绪句末标点轻度微调
    m = (mood or "").strip().lower()
    if m in {"angry", "surprised"} and s[-1] not in "！？!?":
        s = (s[:-1] if s[-1] in "。，," else s) + "！"
    elif s[-1] not in "。！？!?…~～":
        s = s + ("？" if s.endswith(("吗", "么", "呢", "啥", "谁", "咋")) else "。")
    return s


_INDEX_DELTAS: dict[str, float] = {
    "neutral": 0.00,
    "happy": 0.03,
    "smug": 0.03,
    "surprised": 0.03,
    "angry": 0.05,
    "shy": -0.04,
    "tender": -0.04,
    "lazy": -0.06,
}


def plan_voice_emotion(
    mood_tag: str | None,
    *,
    user_mood: str = "neutral",
    affinity: int = 55,
    deep_night: bool = False,
    conf: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据当轮情绪、对方低落态、好感与深夜作息，联合规划语速、停顿、cfg_scale 与 RVC 表现参数。"""
    m = (mood_tag or "").strip().lower()
    if user_mood == "distressed":
        key = "tender"
    elif deep_night and m not in {"angry", "surprised"}:
        key = "lazy" if m in {"", "neutral", "lazy", "sleepy", "sad"} else ("tender" if m == "tender" else m)
    elif m in {"sleepy", "sad", "cold"}:
        key = "lazy"
    elif m in {"empathy", "tender"}:
        key = "tender"
    elif m in _EMOTION_PRESETS:
        key = m
    else:
        key = "neutral"

    plan = dict(_EMOTION_PRESETS.get(key, _EMOTION_PRESETS["neutral"]))
    if key == "neutral" and user_mood == "excited" and not deep_night:
        plan["speed"] = 1.03
        plan["pause_scale"] = 0.94
        plan["cfg_scale"] = max(float(plan["cfg_scale"]), 1.14)
    if deep_night:
        plan["speed"] = round(max(0.88, plan["speed"] - 0.03), 3)
        plan["volume_gain"] = round(max(0.84, plan["volume_gain"] - 0.05), 3)
        plan["cfg_scale"] = round(min(plan["cfg_scale"], 1.08), 2)
    if affinity >= 75 and key in {"happy", "shy", "tender"}:
        plan["pause_scale"] = round(min(1.25, plan["pause_scale"] + 0.04), 3)
    if isinstance(conf, dict) and conf.get("breeze_cfg_scale") is not None:
        try:
            base_cfg = float(conf["breeze_cfg_scale"])
            plan["cfg_scale"] = round(max(1.00, min(1.25, (plan["cfg_scale"] + base_cfg) * 0.5)), 2)
        except Exception:
            pass
    base_idx = 0.45
    if isinstance(profile, dict) and profile.get("index_rate") is not None:
        try:
            base_idx = float(profile["index_rate"])
        except Exception:
            pass
    elif isinstance(conf, dict) and conf.get("rvc_index_rate") is not None:
        try:
            base_idx = float(conf["rvc_index_rate"])
        except Exception:
            pass
    idx_delta = float(_INDEX_DELTAS.get(key, 0.0))
    plan["rvc_index_rate"] = round(max(0.0, min(1.0, base_idx + idx_delta)), 3)
    plan["cfg_scale"] = round(max(1.00, min(1.25, float(plan["cfg_scale"]))), 2)
    plan["speed"] = round(max(0.86, min(1.12, float(plan["speed"]))), 3)
    plan["pause_scale"] = round(max(0.75, min(1.35, float(plan["pause_scale"]))), 3)
    plan["volume_gain"] = round(max(0.75, min(1.20, float(plan["volume_gain"]))), 3)
    plan["pitch_delta"] = int(max(-2, min(2, int(plan["pitch_delta"]))))
    plan["emotion_key"] = key
    return plan


def _scale_silence_gaps(mono: Any, sr: int, pause_scale: float, np: Any) -> Any:
    """仅对句内 130ms~650ms 静音停顿做比例缩放（缩放后夹紧 80ms~750ms），不伤及语音主体。"""
    if abs(pause_scale - 1.0) < 0.03 or mono.size < int(sr * 0.4):
        return mono
    hop = max(1, int(sr * 0.01))
    n_frames = mono.size // hop
    if n_frames < 20:
        return mono
    frames = mono[: n_frames * hop].reshape(n_frames, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak_rms = float(np.percentile(rms, 95))
    thresh = max(0.008, peak_rms * 0.06)
    is_sil = rms < thresh
    min_f, max_f = int(0.13 * sr / hop), int(0.65 * sr / hop)
    lo_f, hi_f = int(0.08 * sr / hop), int(0.75 * sr / hop)
    chunks: list[Any] = []
    pos, i = 0, 0
    while i < n_frames:
        if not is_sil[i]:
            i += 1
            continue
        j = i
        while j < n_frames and is_sil[j]:
            j += 1
        dur_f = j - i
        if i > 2 and j < n_frames - 2 and min_f <= dur_f <= max_f:
            start_s, end_s = i * hop, j * hop
            if start_s > pos:
                chunks.append(mono[pos:start_s])
            tgt_f = max(lo_f, min(hi_f, int(round(dur_f * pause_scale))))
            tgt_s = tgt_f * hop
            gap = mono[start_s:end_s]
            if tgt_s <= gap.size:
                chunks.append(gap[:tgt_s])
            else:
                pad = np.zeros(tgt_s - gap.size, dtype=np.float32)
                chunks.append(np.concatenate([gap, pad]))
            pos = end_s
        i = j
    if not chunks:
        return mono
    if pos < mono.size:
        chunks.append(mono[pos:])
    return np.concatenate(chunks)


def _wsola_time_stretch(mono: Any, sr: int, speed: float, np: Any) -> Any:
    """纯 NumPy 25ms Hann 窗 WSOLA 变速不变调（speed > 1 变快，< 1 变慢），无重依赖。"""
    if abs(speed - 1.0) < 0.015 or mono.size < int(sr * 0.15):
        return mono
    win_len = max(256, int(round(sr * 0.025)))
    if win_len % 2 == 1:
        win_len += 1
    hs = win_len // 2
    ha = max(1, int(round(hs * speed)))
    search = max(16, int(round(sr * 0.006)))
    win = np.hanning(win_len).astype(np.float32)
    n_in = mono.size
    out_len = max(win_len, int(round(n_in / speed)) + win_len)
    out = np.zeros(out_len, dtype=np.float32)
    norm = np.zeros(out_len, dtype=np.float32)
    in_pos, out_pos = 0, 0
    out[:win_len] += mono[:win_len] * win
    norm[:win_len] += win
    while out_pos + hs + win_len <= out_len:
        target_in = in_pos + ha
        if target_in + win_len >= n_in:
            break
        # 在 [target_in - search, target_in + search] 找与自然续接片段互相关最高的对齐点
        nat_pos = min(n_in - win_len, in_pos + hs)
        ref = mono[nat_pos : nat_pos + hs]
        lo = max(0, target_in - search)
        hi = min(n_in - win_len, target_in + search)
        best_pos = target_in
        best_corr = -1e18
        stride = max(1, search // 16)
        for cand in range(lo, hi + 1, stride):
            c = float(np.dot(ref, mono[cand : cand + hs]))
            if c > best_corr:
                best_corr = c
                best_pos = cand
        out_pos += hs
        out[out_pos : out_pos + win_len] += mono[best_pos : best_pos + win_len] * win
        norm[out_pos : out_pos + win_len] += win
        in_pos = best_pos
    valid = out_pos + win_len
    nz = norm[:valid] > 1e-4
    res = np.zeros(valid, dtype=np.float32)
    res[nz] = out[:valid][nz] / norm[:valid][nz]
    return res


def apply_pcm_prosody(
    wav_bytes: bytes,
    *,
    speed: float = 1.0,
    pause_scale: float = 1.0,
    volume_gain: float = 1.0,
) -> bytes:
    """对 16-bit WAV 做静音停顿缩放、WSOLA 变速不变调与软限幅音量微调；NumPy 不可用时安全透传。"""
    spd = max(0.86, min(1.12, float(speed or 1.0)))
    psc = max(0.75, min(1.35, float(pause_scale or 1.0)))
    vol = max(0.75, min(1.20, float(volume_gain or 1.0)))
    if abs(spd - 1.0) < 0.015 and abs(psc - 1.0) < 0.03 and abs(vol - 1.0) < 0.02:
        return wav_bytes
    try:
        import numpy as np
    except Exception:
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nch, sw, sr, nframes = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
            if sw != 2 or sr < 8000 or nframes < 320:
                return wav_bytes
            raw = wf.readframes(nframes)
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        mono = pcm.reshape(-1, nch).mean(axis=1) if nch > 1 else pcm
        mono = _scale_silence_gaps(mono, sr, psc, np)
        mono = _wsola_time_stretch(mono, sr, spd, np)
        if abs(vol - 1.0) >= 0.02:
            mono = mono * vol
            over = np.abs(mono) > 0.92
            if np.any(over):
                mono[over] = np.sign(mono[over]) * (0.92 + 0.07 * np.tanh((np.abs(mono[over]) - 0.92) / 0.07))
        if nch > 1:
            mono = np.repeat(mono[:, None], nch, axis=1).reshape(-1)
        out_i16 = np.clip(mono * 32767.0, -32768.0, 32767.0).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wo:
            wo.setnchannels(nch)
            wo.setsampwidth(2)
            wo.setframerate(sr)
            wo.writeframes(out_i16.tobytes())
        return buf.getvalue()
    except Exception:
        return wav_bytes
