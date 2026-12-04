from __future__ import annotations

import asyncio
import datetime
import logging
import random
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

import httpx

from ..config import BotConfig

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://\S+")
_HEX_SEQ_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}\s+){3,}[0-9A-Fa-f]{2}\b")
_KAOMOJI_RE = re.compile(r"(?:><|-_-|T_T|\^_\^|\^o\^|QAQ|Orz|o_o|O_O|>_<)", re.IGNORECASE)
_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf]")
_MD_RE = re.compile(r"[`*_#>]+")
_HHH_RE = re.compile(r"(?<![A-Za-z])h{3,}(?![A-Za-z])", re.IGNORECASE)
_LAUGH_233_RE = re.compile(r"(?<!\d)233{2,}(?!\d)")
_SIX66_RE = re.compile(r"(?<!\d)666+(?!\d)")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)%")
_CLOCK_RE = re.compile(r"(?<!\d)([01]?\d|2[0-4])[:：]([0-5]\d)(?!\d)")
_HA_RUN_RE = re.compile(r"哈{5,}")
_TEXT_ONLY_HINTS = (
    "排轴", "配队", "攻略", "手法", "教程", "代码", "报错", "怎么配", "词条", "圣遗物",
)
_EXPLICIT_TIMBRE_TOKENS = ("音", "声", "换", "恢复", "轻声说", "哄哄我")
_TIMBRE_SWITCH_VERBS = (
    "换", "切", "用", "变", "改", "模仿", "学一下", "学学", "调成", "调回",
    "恢复", "来段", "来个", "发段", "发个", "配音",
)
_TIMBRE_VOICE_CUES = _TIMBRE_SWITCH_VERBS + (
    "声音", "音色", "声线", "语音", "说话", "讲", "念", "读", "模式", "听听",
    "唱给我", "唱首", "唱一首",
)
_TIMBRE_ADJ_CUES = _TIMBRE_VOICE_CUES + ("聊", "语气", "试试", "能不能", "可以", "请", "给我")
_TIMBRE_THIRD_PARTY_CUES = (
    "他", "她", "它", "这图", "这张", "视频", "这歌", "这首", "刷到", "看到",
    "像个", "不就是", "这不是", "这不",
)
_TIMBRE_NEG_WORDS = ("别", "不要", "不用", "别用", "取消", "关掉", "不是", "不想", "讨厌", "换掉")
_BUILTIN_FORCE_VOICE_CUES = (
    "发语音", "发个语音", "发条语音", "发段语音", "来段语音", "来条语音", "来个语音",
    "要听语音", "想听语音", "听语音", "语音说", "语音讲", "语音念", "语音读", "用语音",
    "语音回复", "语音回我", "说给我听", "念给我听", "读给我听", "读出来", "念出来",
    "想听你声音", "听听你声音", "听你声音", "想听你说话", "说一遍给我听",
)
_FORCE_VOICE_NEG_CUES = (
    "别发语音", "不要发语音", "不用发语音", "别用语音", "不要语音", "不用语音", "不想听语音", "别念", "别读",
)


def _replace_clock(match: re.Match[str]) -> str:
    h, m = match.group(1), match.group(2)
    return f"{int(h)}点整" if m == "00" else f"{int(h)}点{m}"


def clean_text_for_tts(text: str) -> str:
    """清洗并口语化待朗读文本：去颜文字/emoji/网址/隐藏标签，保留句号与自然换气停顿，转写常见网语和符号。"""
    s = re.sub(r"\[\s*UMOOD\s*[:：]\s*[^\]]+\]", "", text or "", flags=re.IGNORECASE)
    s = _URL_RE.sub("", s)
    s = _HEX_SEQ_RE.sub("", s)
    s = _KAOMOJI_RE.sub("", s)
    s = _EMOJI_RE.sub("", s)
    s = _MD_RE.sub("", s)
    # 换行代表微信分句/换气泡：转为句号「。」给 Breeze TTS 明确句间停顿，避免两句粘连或半途喘大气吞字
    s = re.sub(r"(?<![。！？!?，,;；…\s])\r?\n+", "。", s)
    s = re.sub(r"\r?\n+", " ", s)
    # 常见微信网语/数字/时间口语化，防止 TTS 机械念字母或吞符号
    s = _HHH_RE.sub("哈哈哈", s)
    s = _LAUGH_233_RE.sub("哈哈哈哈", s)
    s = _SIX66_RE.sub("六六六", s)
    s = re.sub(r"(?<![A-Za-z])xswl(?![A-Za-z])", "笑死我了", s, flags=re.IGNORECASE)
    s = re.sub(r"(?<![A-Za-z])yyds(?![A-Za-z])", "永远的神", s, flags=re.IGNORECASE)
    s = _PCT_RE.sub(r"百分之\1", s)
    s = _CLOCK_RE.sub(_replace_clock, s)
    s = _HA_RUN_RE.sub("哈哈哈哈", s)
    # 省略号转自然停顿；单字后的波浪号（如「饿~咕咕嘎嘎」）直接平滑连接不强插硬逗号，多字后波浪号转逗号
    s = re.sub(r"(?:……|\.{3,})(?=\s*[\u4e00-\u9fffA-Za-z0-9])", "，", s)
    s = re.sub(r"(?<=[\u4e00-\u9fffA-Za-z0-9]{2})[~～]+(?=\s*[\u4e00-\u9fffA-Za-z0-9])", "，", s)
    s = re.sub(r"[~～]+", "", s)
    s = re.sub(r"[ \t]+", " ", s).strip()
    # 微信日常常用空格分句，中文之间空格转逗号保证 Breeze TTS 自然换气
    s = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "，", s)
    s = re.sub(r"(?<=[。！？!?，,;；]) (?=[\u4e00-\u9fff])", "", s)
    s = re.sub(r"[，,]{2,}", "，", s)
    s = re.sub(r"([。！？!?])[，,]+", r"\1", s)
    # 若单句超过 24 字且全靠逗号串了 3 个以上分句，在中段提拔一个句号防止一口气喘不上来吞字
    if len(s) >= 24 and not re.search(r"[。！？!?]", s[:-1]):
        commas = [m.start() for m in re.finditer(r"[，,]", s)]
        if len(commas) >= 3:
            mid_idx = min(commas, key=lambda pos: abs(pos - len(s) * 0.45))
            if 8 <= mid_idx <= len(s) - 6:
                s = s[:mid_idx] + "。" + s[mid_idx + 1 :]
    return s.strip(" ，,")


def _find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    cand = Path.home() / "ffmpeg" / "bin" / "ffmpeg.exe"
    return str(cand) if cand.exists() else None


class VoicePipeline:
    """音频模型管线：情绪选语气 -> 本地/自定义 TTS（如 Breeze :8137）-> 可选 RVC 换声（:8141）。"""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self._session_override: dict[str, bool] = {}
        self._session_timbre: dict[str, str] = {}
        self._quiet_bypass_until: float = 0.0
        self._prob_override: float | None = None
        self._default_timbre_override: str = ""

    def set_runtime_overrides(
        self,
        *,
        probability: float | None = None,
        default_timbre: str | None = None,
    ) -> None:
        if probability is not None:
            self._prob_override = max(0.0, min(1.0, float(probability)))
        if default_timbre is not None:
            self._default_timbre_override = str(default_timbre).strip()

    def set_quiet_bypass(self, duration_sec: float) -> None:
        """联动 /host audio on|off|auto：临时绕过本地夜间静音时段（<=0 表示立即取消）。"""
        import time

        self._quiet_bypass_until = (time.time() + duration_sec) if duration_sec > 0 else 0.0

    def set_session_enabled(self, session_id: str, enabled: bool) -> None:
        self._session_override[session_id] = enabled

    def set_session_timbre(self, session_id: str, timbre_name: str) -> None:
        if timbre_name:
            self._session_timbre[session_id] = timbre_name
        else:
            self._session_timbre.pop(session_id, None)

    def get_session_timbre(self, session_id: str, conf: dict[str, Any] | None = None) -> str:
        cfg = conf if conf is not None else self.config.load_voice_config()
        base = self._default_timbre_override or str(cfg.get("default_timbre") or "")
        return self._session_timbre.get(session_id, base)

    @staticmethod
    def detect_timbre_request(user_text: str, conf: dict[str, Any]) -> str | None:
        text = (user_text or "").strip().lower()
        if not text:
            return None
        has_switch_verb = any(c in text for c in _TIMBRE_SWITCH_VERBS)
        has_voice_cue = any(c in text for c in _TIMBRE_VOICE_CUES)
        has_adj_cue = any(c in text for c in _TIMBRE_ADJ_CUES)
        compact = re.sub(r"[\s，,。！？!?~～]+", "", text)
        for rk in ("默认音色", "换回原来", "恢复音色", "恢复默认"):
            ridx = text.find(rk)
            if ridx >= 0:
                clause_start = max((text.rfind(p, 0, ridx) for p in "，,。！？!?；;"), default=-1) + 1
                prefix = text[max(clause_start, ridx - 6) : ridx]
                if any(neg in prefix for neg in _TIMBRE_NEG_WORDS):
                    return None
                def_t = str(conf.get("default_timbre") or "").strip()
                if def_t:
                    return def_t
        profiles: dict[str, Any] = conf.get("timbre_profiles") or {}
        for name, spec in profiles.items():
            if not isinstance(spec, dict):
                continue
            negated = False
            matched = False
            for kw in spec.get("keywords") or []:
                k = str(kw or "").lower()
                if not k:
                    continue
                idx = text.find(k)
                if idx < 0:
                    continue
                clause_start = max((text.rfind(p, 0, idx) for p in "，,。！？!?；;"), default=-1) + 1
                clause_end_cands = [p for p in (text.find(ch, idx + len(k)) for ch in "，,。！？!?；;") if p >= 0]
                clause_end = min(clause_end_cands) if clause_end_cands else len(text)
                clause = text[clause_start:clause_end]
                prefix = text[max(clause_start, idx - 6) : idx]
                if any(neg in prefix for neg in _TIMBRE_NEG_WORDS):
                    negated = True
                    break
                # 防止“好温柔一点都不凶”“可爱一点也不像”把“一点都不”截断成音色关键词
                suffix = text[idx + len(k) :]
                if k.endswith(("一点", "点")) and suffix.startswith(("都不", "也没", "也没有", "都")):
                    continue
                # 谈论第三方角色/别人声音（如“这不丑企鹅吗”“她御姐音真好听”）且无显式切换动词时跳过
                if any(tp in clause for tp in _TIMBRE_THIRD_PARTY_CUES) and not has_switch_verb:
                    continue
                # “低音”常出现在耳机/音乐讨论中，必须配合显式切换或说话意图才切音色
                is_explicit_kw = (k != "低音") and any(tok in k for tok in _EXPLICIT_TIMBRE_TOKENS)
                if not is_explicit_kw:
                    if k.endswith(("一点", "点")):
                        if not (has_adj_cue or len(compact) <= len(k) + 2):
                            continue
                    elif not has_voice_cue:
                        continue
                matched = True
            if matched and not negated:
                return name
        return None

    def _in_quiet_hours(self, conf: dict[str, Any]) -> bool:
        import time

        if self._quiet_bypass_until > time.time():
            return False
        hours = conf.get("quiet_hours")
        if not isinstance(hours, list) or len(hours) != 2:
            return False
        start_h, end_h = int(hours[0]), int(hours[1])
        now_h = datetime.datetime.now().hour
        if start_h > end_h:
            return now_h >= start_h or now_h < end_h
        return start_h <= now_h < end_h

    @staticmethod
    def _is_text_better_than_voice(reply_text: str, *, user_sent_audio: bool = False) -> bool:
        """真人微信习惯：极短字(<8字)不发1秒折磨绿条，含网址/多条序号/密集数字型号一律打字方便看。"""
        raw = (reply_text or "").strip()
        if not raw:
            return True
        if "http://" in raw or "https://" in raw:
            return True
        if ("1." in raw and "2." in raw) or ("1、" in raw and "2、" in raw) or ("①" in raw and "②" in raw):
            return True
        if len(re.findall(r"\d{4,}", raw)) >= 2 or len(re.findall(r"\d+(?:\.\d+)?", raw)) >= 4:
            return True
        spoken = clean_text_for_tts(raw)
        if not user_sent_audio and len(spoken) < 8:
            return True
        return False

    def should_synthesize(
        self,
        *,
        session_id: str,
        user_text: str,
        reply_text: str,
        conf: dict[str, Any],
        force: bool = False,
        force_proactive: bool = False,
        user_sent_audio: bool = False,
        mood_tag: str | None = None,
        user_mood: str = "neutral",
        affinity: int = 55,
    ) -> bool:
        enabled = self._session_override.get(session_id, bool(conf.get("enabled", False)))
        if not enabled:
            return False
        if not reply_text or "```" in reply_text:
            return False
        max_chars = int(conf.get("max_chars", 120))
        if len(reply_text) > max_chars:
            return False
        utxt = (user_text or "").strip()
        force_kws = tuple(conf.get("force_keywords") or ()) + _BUILTIN_FORCE_VOICE_CUES
        if force or (
            utxt
            and not any(neg in utxt for neg in _FORCE_VOICE_NEG_CUES)
            and any(kw in utxt for kw in force_kws if kw)
        ):
            return True
        if any(kw in (user_text or "") for kw in _TEXT_ONLY_HINTS):
            logger.debug("[voice] 攻略/排轴/技术类问答优先发可读文字，跳过随机语音")
            return False
        if self._is_text_better_than_voice(reply_text, user_sent_audio=user_sent_audio):
            logger.debug("[voice] 超短句/含链接/数字列表更适合打字，跳过随机语音")
            return False
        if self._in_quiet_hours(conf):
            logger.info("[voice] 当前处于静音时段 quiet_hours=%s，跳过随机语音（发「发语音」或音色词仍可强制触发）", conf.get("quiet_hours"))
            return False
        if force_proactive:
            return True
        prob = self._prob_override if self._prob_override is not None else float(conf.get("probability", 0.38))
        if 0.0 < prob < 0.85 and mood_tag in {"happy", "shy", "angry", "tender"} and 12 <= len(reply_text) <= 58:
            prob = min(0.85, prob * 1.18)
        if 0.0 < prob < 0.85 and user_mood == "distressed" and int(affinity or 0) >= 65 and 12 <= len(reply_text) <= 75:
            prob = min(0.85, max(prob * 1.25, 0.55))
        if user_sent_audio:
            prob = max(prob, float(conf.get("mirror_audio_probability", 0.75)))
        hit = random.random() < prob
        if not hit:
            logger.debug("[voice] 本轮随机概率(%.2f)未触发语音，改发文字", prob)
        return hit

    def _effective_voice_conf(self, conf: dict[str, Any]) -> dict[str, Any]:
        """若在 VM 里误拷了宿主机 127.0.0.1:8137 配置，自动切换到合法私网宿主机语音网关（拒绝公网 API 域名）。"""
        from ..sync_client import derive_gateway_origin

        provider = str(conf.get("provider") or "openai_tts").lower()
        tts_url = str(conf.get("tts_url") or "")
        if provider == "voice_gateway":
            return conf
        if not any(h in tts_url for h in ("127.0.0.1", "localhost")):
            return conf
        origin = derive_gateway_origin(self.config.openai_api_base)
        if origin:
            gw_url = f"{origin}/synthesize"
            patched = dict(conf)
            patched["provider"] = "voice_gateway"
            patched["tts_url"] = gw_url
            patched["convert_to_mp3"] = False
            logger.info("[voice] 检测到跨网网关环境，自动将语音请求路由至宿主机 %s", gw_url)
            return patched
        return conf

    @staticmethod
    def infer_fallback_mood(
        reply_text: str,
        *,
        anger: float = 0.0,
        deep_night: bool = False,
    ) -> str | None:
        """当模型未输出 &&mood&& 标签时，按深夜作息、关系怒气值与正文情绪词/标点自动兜底推断语音情绪。"""
        txt = (reply_text or "").strip()
        if not txt:
            return None
        if deep_night:
            return "sad"
        if anger >= 3.5 or any(k in txt for k in ("💢", "找打", "闭嘴", "滚", "气死", "有病", "扬了", "照照镜子", "谁稀罕", "不准叫")):
            return "angry"
        if any(k in txt for k in ("><", "才、才没有", "才不是", "笨蛋", "别乱说", "红温", "讨厌啦", "少来", "少贫", "别夸", "肉麻", "不好意思")):
            return "shy"
        if any(k in txt for k in ("哈哈", "嘿嘿", "笑死", "好耶", "不错嘛", "冠军级", "厉害嘛", "可以嘛", "太乐了")):
            return "happy"
        if any(k in txt for k in ("-_-", "无语", "懒得理", "切，", "切 ", "啧", "敷衍", "行吧行吧")):
            return "cold"
        if any(k in txt for k in ("早点睡", "记得吃饭", "注意休息", "辛苦啦", "辛苦了", "真拿你没办法", "别难过", "摸摸", "抱抱", "好好休息", "趁热吃")):
            return "tender"
        return None

    @staticmethod
    def pick_tone_instruction(
        mood_tag: str | None,
        conf: dict[str, Any],
        preferred_tone: str = "",
        *,
        force_preferred: bool = False,
    ) -> str:
        """选语气优先级：用户当轮点名音色语气(force_preferred) > 当轮情绪标签(mood_tag) > 音色基准语气 > 默认语气。"""
        tones: dict[str, str] = conf.get("tones") or {}
        mood_map: dict[str, str] = conf.get("mood_map") or {}
        if force_preferred and preferred_tone and preferred_tone in tones:
            return tones[preferred_tone]
        if mood_tag:
            mapped = mood_map.get(mood_tag.lower()) or mood_map.get(mood_tag)
            if mapped and mapped in tones:
                return tones[mapped]
        if preferred_tone and preferred_tone in tones:
            return tones[preferred_tone]
        tone_name = str(conf.get("default_tone") or "温柔")
        return tones.get(tone_name, "")

    async def _call_tts(
        self,
        text: str,
        instruction: str,
        conf: dict[str, Any],
        *,
        rvc_model: str = "",
        rvc_pitch: int | None = None,
        pitch_delta: int = 0,
        rvc_auto_octave: bool | None = None,
        prosody_plan: dict[str, Any] | None = None,
    ) -> bytes:
        provider = str(conf.get("provider") or "openai_tts").lower()
        url = str(conf.get("tts_url") or "http://127.0.0.1:8137/v1/audio/speech")
        headers = {"Content-Type": "application/json"}
        api_key = str(conf.get("tts_api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        pp = prosody_plan or {}
        if provider == "voice_gateway":
            gw_payload: dict[str, Any] = {
                "text": text,
                "instruction": instruction,
                "voice": str(conf.get("voice") or "dafeiyu"),
                "tts_model": str(conf.get("tts_model") or "tts-1"),
                "rvc_enabled": bool(conf.get("rvc_enabled", True)),
                "rvc_pitch": int(conf.get("rvc_pitch", 0) if rvc_pitch is None else rvc_pitch),
                "pitch_delta": int(pitch_delta),
                "rvc_model": rvc_model,
                "rvc_rms_mix": float(pp.get("rvc_rms_mix", conf.get("rvc_rms_mix", 0.25))),
                "rvc_protect": float(pp.get("rvc_protect", conf.get("rvc_protect", 0.45))),
                "rvc_deesser": float(conf.get("rvc_deesser", 0.25)),
                "rvc_filter_radius": int(conf.get("rvc_filter_radius", 1)),
                "convert_to_mp3": bool(conf.get("convert_to_mp3", True)),
                "mood": str(pp.get("emotion_key") or ""),
                "speed": float(pp.get("speed", 1.0)),
                "pause_scale": float(pp.get("pause_scale", 1.0)),
                "volume_gain": float(pp.get("volume_gain", 1.0)),
            }
            if rvc_auto_octave is not None:
                gw_payload["rvc_auto_octave"] = bool(rvc_auto_octave)
            if pp.get("rvc_index_rate") is not None:
                gw_payload["rvc_index_rate"] = float(pp["rvc_index_rate"])
            if pp.get("cfg_scale") is not None:
                gw_payload["cfg_scale"] = float(pp["cfg_scale"])
            elif conf.get("breeze_cfg_scale") is not None:
                gw_payload["cfg_scale"] = float(conf["breeze_cfg_scale"])
            async with httpx.AsyncClient(timeout=150.0, trust_env=False) as client:
                resp = await client.post(url, json=gw_payload, headers=headers)
                resp.raise_for_status()
                return resp.content

        if provider == "gpt_sovits":
            payload: dict[str, Any] = {
                "text": text,
                "text_lang": str(conf.get("text_lang") or "zh"),
                "ref_audio_path": str(conf.get("ref_audio_path") or ""),
                "prompt_text": str(conf.get("prompt_text") or ""),
                "prompt_lang": str(conf.get("prompt_lang") or "zh"),
                "media_type": "wav",
            }
        else:
            payload = {
                "model": str(conf.get("tts_model") or "tts-1"),
                "input": text,
                "voice": str(conf.get("voice") or "dafeiyu"),
                "response_format": str(conf.get("response_format") or "wav"),
                "instructions": instruction,
                "cfg_scale": float(conf.get("breeze_cfg_scale", 1.1)),
                "seed": random.randint(1, 2_000_000),
            }

        async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
            for attempt in range(4):
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 409 and attempt < 3:
                    await asyncio.sleep(2.0)
                    continue
                resp.raise_for_status()
                return resp.content
        raise RuntimeError("TTS 服务持续繁忙（409）。")

    async def _call_rvc(
        self,
        wav_bytes: bytes,
        conf: dict[str, Any],
        *,
        rvc_model: str = "",
        rvc_pitch: int | None = None,
    ) -> bytes:
        if not conf.get("rvc_enabled", True):
            return wav_bytes
        url = str(conf.get("rvc_url") or "").strip()
        if not url:
            return wav_bytes
        pitch = int(conf.get("rvc_pitch", 0) if rvc_pitch is None else rvc_pitch)
        rms_mix = float(conf.get("rvc_rms_mix", 0.25))
        protect = float(conf.get("rvc_protect", 0.45))
        deesser = float(conf.get("rvc_deesser", 0.25))
        filter_radius = int(conf.get("rvc_filter_radius", 1))
        sep = "&" if "?" in url else "?"
        target = (
            f"{url}{sep}pitch={pitch}"
            f"&rms_mix={rms_mix:.2f}&protect={protect:.2f}&deesser={deesser:.2f}&filter_radius={filter_radius}"
        )
        if rvc_model:
            from urllib.parse import quote

            target += f"&model={quote(rvc_model)}"
        try:
            async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
                resp = await client.post(
                    target,
                    content=wav_bytes,
                    headers={"Content-Type": "audio/wav"},
                )
                resp.raise_for_status()
                return resp.content
        except Exception as exc:
            logger.warning("[voice] RVC 换声服务不可用，保留原 TTS 音频: %s", exc)
            return wav_bytes

    async def _maybe_to_mp3(self, wav_path: Path, conf: dict[str, Any]) -> Path:
        mode = str(conf.get("voice_send_mode") or "auto").strip().lower()
        if self.config.channel == "wx4" and mode != "file" and conf.get("convert_to_mp3") is not True:
            return wav_path
        if not conf.get("convert_to_mp3", True):
            return wav_path
        ffmpeg = _find_ffmpeg()
        if not ffmpeg:
            return wav_path
        mp3_path = wav_path.with_suffix(".mp3")
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y", "-i", str(wav_path), "-b:a", "96k", str(mp3_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        if proc.returncode == 0 and mp3_path.exists():
            wav_path.unlink(missing_ok=True)
            return mp3_path
        return wav_path

    @staticmethod
    def _prune_old_files(out_dir: Path, max_keep: int) -> None:
        if max_keep <= 0:
            return
        files = sorted(
            (p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() in {".wav", ".mp3"}),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[max_keep:]:
            old.unlink(missing_ok=True)

    async def synthesize(
        self,
        *,
        session_id: str,
        user_text: str,
        reply_text: str,
        mood_tag: str | None = None,
        user_sent_audio: bool = False,
        force_proactive: bool = False,
        user_mood: str = "neutral",
        affinity: int = 55,
    ) -> Path | None:
        from .prosody import apply_pcm_prosody, plan_voice_emotion, shape_text_for_natural_prosody

        conf = self._effective_voice_conf(self.config.load_voice_config())
        requested_timbre = self.detect_timbre_request(user_text, conf)
        if requested_timbre:
            self._session_timbre[session_id] = requested_timbre
            logger.info("[voice] 触发自然音色切换 session=%s -> %s", session_id, requested_timbre)

        spoken = clean_text_for_tts(reply_text)
        if len(spoken) < 2:
            return None
        if not self.should_synthesize(
            session_id=session_id,
            user_text=user_text,
            reply_text=spoken,
            conf=conf,
            force=bool(requested_timbre),
            force_proactive=force_proactive,
            user_sent_audio=user_sent_audio,
            mood_tag=mood_tag,
            user_mood=user_mood,
            affinity=affinity,
        ):
            return None

        timbre_name = self.get_session_timbre(session_id, conf)
        profiles = conf.get("timbre_profiles") or {}
        profile = profiles.get(timbre_name) if isinstance(profiles.get(timbre_name), dict) else {}
        rvc_model = str(profile.get("rvc_model") or (timbre_name if timbre_name and not profile else "")).strip()
        now_h = datetime.datetime.now().hour
        prosody_plan = plan_voice_emotion(
            mood_tag,
            user_mood=user_mood,
            affinity=affinity,
            deep_night=(now_h >= 23 or now_h < 6),
            conf=conf,
            profile=profile,
        )
        eff_mood = "tender" if user_mood == "distressed" else mood_tag
        has_explicit_pitch = ("pitch" in profile) or (
            not profile and timbre_name == conf.get("default_timbre") and int(conf.get("rvc_pitch", 0)) != 0
        )
        base_pitch = (
            int(profile["pitch"])
            if "pitch" in profile
            else (int(conf.get("rvc_pitch", 0)) if timbre_name == conf.get("default_timbre") else 0)
        )
        pitch_delta = int(prosody_plan.get("pitch_delta") or 0)
        preferred_tone = str(profile.get("tone") or "") if (requested_timbre or timbre_name != conf.get("default_timbre")) else ""
        instruction = self.pick_tone_instruction(
            eff_mood, conf, preferred_tone=preferred_tone, force_preferred=bool(requested_timbre)
        )
        provider = str(conf.get("provider") or "openai_tts").lower()
        shaped_spoken = shape_text_for_natural_prosody(spoken, mood=eff_mood)
        logger.info(
            "[voice] 开始合成语音 (provider=%s, 音色=%s, 情绪=%s, 语速=%.2f, 字数=%d)",
            provider, timbre_name or "默认", eff_mood or (preferred_tone or "默认"),
            float(prosody_plan.get("speed", 1.0)), len(shaped_spoken),
        )
        try:
            raw_audio = await self._call_tts(
                shaped_spoken,
                instruction,
                conf,
                rvc_model=rvc_model,
                rvc_pitch=base_pitch,
                pitch_delta=pitch_delta,
                rvc_auto_octave=(not has_explicit_pitch),
                prosody_plan=prosody_plan,
            )
            out_dir = self.config.resolve_path(conf.get("output_dir") or "data/voice_out")
            out_dir.mkdir(parents=True, exist_ok=True)
            if provider == "voice_gateway":
                ext = ".mp3" if raw_audio[:3] == b"ID3" or raw_audio[:2] == b"\xff\xfb" else ".wav"
                out_path = out_dir / f"voice_{uuid.uuid4().hex[:10]}{ext}"
                out_path.write_bytes(raw_audio)
            else:
                raw_audio = apply_pcm_prosody(
                    raw_audio,
                    speed=float(prosody_plan.get("speed", 1.0)),
                    pause_scale=float(prosody_plan.get("pause_scale", 1.0)),
                    volume_gain=1.0,
                )
                final_audio = await self._call_rvc(
                    raw_audio, conf, rvc_model=rvc_model, rvc_pitch=base_pitch + pitch_delta
                )
                final_audio = apply_pcm_prosody(
                    final_audio, speed=1.0, pause_scale=1.0, volume_gain=float(prosody_plan.get("volume_gain", 1.0))
                )
                wav_path = out_dir / f"voice_{uuid.uuid4().hex[:10]}.wav"
                wav_path.write_bytes(final_audio)
                out_path = await self._maybe_to_mp3(wav_path, conf)
            self._prune_old_files(out_dir, int(conf.get("max_cached_files", 50)))
            return out_path
        except Exception as exc:
            logger.warning("[voice] 音频合成跳过（不影响文字回复）: %s", exc)
            return None
