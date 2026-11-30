from __future__ import annotations

import json
import random
import re
from collections import deque
from pathlib import Path
from typing import Any

from .config import BotConfig

_MEME_TAG_RE = re.compile(r"\[\s*meme\s*:\s*([A-Za-z0-9_\-\u4e00-\u9fa5]+)\s*\]", re.IGNORECASE)
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_QUESTION_CUES = ("怎么", "为什么", "为啥", "多少", "几点", "哪", "帮我", "教我", "能不能", "可以吗", "查一下")


def should_send_sticker_only(
    user_text: str, settings: dict[str, Any], *, roll: float | None = None
) -> bool:
    """遇到斗图/极短调侃时小概率只甩一张表情包不啰嗦，彻底去客服味。"""
    base_prob = float(settings.get("sticker_only_probability", 0.0) or 0.0)
    if base_prob <= 0:
        return False
    text = (user_text or "").strip()
    if not text or text.startswith("/") or any(q in text for q in _QUESTION_CUES):
        return False
    is_sticker_duel = "[发送了一个表情包]" in text
    if not is_sticker_duel and len(text) > 10:
        return False
    prob = min(0.45, base_prob * 1.6) if is_sticker_duel else base_prob
    r = roll if roll is not None else random.random()
    return r < prob


def extract_meme_tag(text: str) -> str | None:
    match = _MEME_TAG_RE.search(text or "")
    return match.group(1).strip() if match else None


def strip_meme_tags(text: str) -> str:
    return _MEME_TAG_RE.sub("", text or "")


class MemeManager:
    """语境表情包管理器：目录即分类、模型自主选图 + 情绪关键词兜底 + 冷却去重。"""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.config_file = config.resolve_path("config/memes_config.json")
        self._session_override: dict[str, bool] = {}
        self._turn_counter: dict[str, int] = {}
        self._last_sent_turn: dict[str, int] = {}
        self._recent_files: dict[str, deque[str]] = {}

    def load_settings(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {"enabled": True, "memes_dir": "config/memes"}
        try:
            return json.loads(self.config_file.read_text(encoding="utf-8-sig"))
        except Exception:
            return {"enabled": True, "memes_dir": "config/memes"}

    def set_session_enabled(self, session_id: str, enabled: bool) -> None:
        self._session_override[session_id] = enabled

    def is_enabled(self, session_id: str, settings: dict[str, Any] | None = None) -> bool:
        cfg = settings if settings is not None else self.load_settings()
        return self._session_override.get(session_id, bool(cfg.get("enabled", True)))

    def scan_catalog(self, settings: dict[str, Any] | None = None) -> dict[str, list[Path]]:
        cfg = settings if settings is not None else self.load_settings()
        base = self.config.resolve_path(cfg.get("memes_dir") or "config/memes")
        if not base.exists():
            return {}
        catalog: dict[str, list[Path]] = {}
        for sub in sorted(base.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            files = sorted(
                p for p in sub.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
            )
            if files:
                catalog[sub.name] = files
        return catalog

    def build_prompt_hint(self, session_id: str) -> str:
        settings = self.load_settings()
        if not self.is_enabled(session_id, settings):
            return ""
        catalog = self.scan_catalog(settings)
        if not catalog:
            return ""
        cats = "、".join(catalog.keys())
        return (
            "## 表情包（可选）\n"
            f"当前可用表情包分类：{cats}。\n"
            "仅在情绪起伏明显、吐槽或调戏互动时，可在回复末尾附带一个标签（如 `[meme:angry]`），"
            "系统会自动配发对应图片并隐藏标签；平时普通对话不用每句都发。"
        )

    def _resolve_category(
        self,
        catalog: dict[str, list[Path]],
        *,
        meme_tag: str | None,
        mood_tag: str | None,
        user_text: str,
        reply_text: str,
        settings: dict[str, Any],
    ) -> tuple[str | None, bool, bool]:
        lower_map = {k.lower(): k for k in catalog}
        if meme_tag and meme_tag.lower() in lower_map:
            return lower_map[meme_tag.lower()], True, False

        combined_lower = f"{user_text}\n{reply_text}".lower()
        exact_map: dict[str, str] = settings.get("exact_keyword_to_category") or {}
        for kw, cat in exact_map.items():
            if kw.lower() in combined_lower and cat.lower() in lower_map:
                return lower_map[cat.lower()], True, True

        mood_map: dict[str, str] = settings.get("mood_to_category") or {}
        if mood_tag:
            mapped = mood_map.get(mood_tag.lower()) or mood_map.get(mood_tag)
            if mapped and mapped.lower() in lower_map:
                return lower_map[mapped.lower()], False, False

        kw_map: dict[str, str] = settings.get("keyword_to_category") or {}
        for kw, cat in kw_map.items():
            if kw.lower() in combined_lower and cat.lower() in lower_map:
                return lower_map[cat.lower()], False, False
        return None, False, False

    def pick_meme(
        self,
        *,
        session_id: str,
        raw_reply: str,
        user_text: str,
        reply_text: str,
        mood_tag: str | None = None,
    ) -> Path | None:
        settings = self.load_settings()
        if not self.is_enabled(session_id, settings):
            return None
        turn = self._turn_counter.get(session_id, 0) + 1
        self._turn_counter[session_id] = turn

        catalog = self.scan_catalog(settings)
        if not catalog:
            return None

        meme_tag = extract_meme_tag(raw_reply)
        category, is_explicit, bypass_cooldown = self._resolve_category(
            catalog,
            meme_tag=meme_tag,
            mood_tag=mood_tag,
            user_text=user_text,
            reply_text=reply_text,
            settings=settings,
        )
        if not category:
            return None

        cooldown = int(settings.get("cooldown_turns", 1))
        last_sent = self._last_sent_turn.get(session_id, -999)
        if not bypass_cooldown and turn - last_sent <= cooldown:
            return None

        prob = float(
            settings.get("tag_probability", 0.85)
            if is_explicit
            else settings.get("fallback_probability", 0.25)
        )
        if random.random() > prob:
            return None

        candidates = catalog[category]
        recent = self._recent_files.setdefault(
            session_id, deque(maxlen=max(1, int(settings.get("avoid_repeat", 4))))
        )
        fresh = [p for p in candidates if str(p) not in recent]
        chosen = random.choice(fresh or candidates)
        recent.append(str(chosen))
        self._last_sent_turn[session_id] = turn
        return chosen
