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

    _CATEGORY_DESC = {
        "angry": "气鼓鼓/炸毛吐槽",
        "coding": "写代码/修bug/肝电脑",
        "comfort": "温柔安慰/摸摸心疼",
        "disdain": "嫌弃/无语/翻白眼",
        "happy": "开心/大笑/元气",
        "lazy": "犯困/躺平/摆烂",
        "shy": "害羞/嘴硬/不好意思",
        "smug": "小得意/看热闹/嚣张",
        "collected": "收藏的通用群聊搞笑图",
        "val_aim": "瓦洛兰特马枪/瞄着不中",
        "val_brush": "瓦洛兰特B通压了/RushB",
        "val_champ": "瓦洛兰特老子是冠军",
        "val_flash": "瓦洛兰特吃闪/康哥闪",
        "val_kskbl": "瓦洛兰特kskbl/康神开播",
        "val_sleep": "熬夜排位/赢一把就睡",
    }

    def build_prompt_hint(self, session_id: str) -> str:
        settings = self.load_settings()
        if not self.is_enabled(session_id, settings):
            return ""
        catalog = self.scan_catalog(settings)
        if not catalog:
            return ""
        cats = "、".join(
            f"{k}({self._CATEGORY_DESC[k.lower()]})" if k.lower() in self._CATEGORY_DESC else k
            for k in catalog.keys()
        )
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
        exclude_categories: set[str] | None = None,
    ) -> Path | None:
        settings = self.load_settings()
        if not self.is_enabled(session_id, settings):
            return None
        turn = self._turn_counter.get(session_id, 0) + 1
        self._turn_counter[session_id] = turn

        catalog = self.scan_catalog(settings)
        if exclude_categories:
            ex_low = {str(c).strip().lower() for c in exclude_categories if c}
            catalog = {k: v for k, v in catalog.items() if k.lower() not in ex_low}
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

    def pick_poke_meme(self, session_id: str, mood_tag: str | None = None) -> Path | None:
        """两段式「先甩图戳人」专用：只要会话开启了表情包且图库非空，绕过冷却与随机丢弃直选一张近期未发过的动图。"""
        settings = self.load_settings()
        if not self.is_enabled(session_id, settings):
            return None
        catalog = self.scan_catalog(settings)
        if not catalog:
            return None
        prefs: list[str] = []
        if mood_tag and mood_tag in catalog:
            prefs.append(mood_tag)
        for fallback_cat in ("lazy", "shy", "happy", "smug", "collected"):
            if fallback_cat in catalog and fallback_cat not in prefs:
                prefs.append(fallback_cat)
        cat = prefs[0] if prefs else next(iter(catalog.keys()))
        candidates = catalog[cat]
        recent = self._recent_files.setdefault(
            session_id, deque(maxlen=max(1, int(settings.get("avoid_repeat", 4))))
        )
        fresh = [p for p in candidates if str(p) not in recent]
        chosen = random.choice(fresh or candidates)
        recent.append(str(chosen))
        return chosen


    _CAT_ALIAS = {
        "生气": "angry", "炸毛": "angry", "气": "angry", "怒": "angry",
        "开心": "happy", "笑": "happy", "乐": "happy", "哈哈": "happy",
        "得意": "smug", "嘲讽": "smug", "嚣张": "smug", "阴阳": "smug",
        "害羞": "shy", "撒娇": "shy", "贴贴": "shy",
        "摸鱼": "lazy", "摆烂": "lazy", "困": "lazy", "懒": "lazy",
        "收藏": "collected", "默认": "collected", "动图": "collected",
    }

    def steal_meme(self, src_path: Path, category: str = "collected") -> tuple[bool, Path | None, str]:
        """将群友发来的静图或 GIF 动图表情包收藏进氢基米弹药库（按 SHA-256 去重）。"""
        import hashlib
        import shutil

        if not src_path or not src_path.is_file():
            return False, None, "没找到可偷的图片或动图，先引用那张图/表情再发 `/偷图` 吧~"
        ext = src_path.suffix.lower()
        if ext not in _IMAGE_EXTS:
            return False, None, f"不支持收藏这种格式 ({ext or '未知'})。"
        raw_cat = (category or "collected").strip()
        cat = self._CAT_ALIAS.get(raw_cat, raw_cat)
        cat = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fa5]", "", cat)[:24] or "collected"

        settings = self.load_settings()
        base = self.config.resolve_path(settings.get("memes_dir") or "config/memes")
        cat_dir = base / cat
        cat_dir.mkdir(parents=True, exist_ok=True)

        data = src_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:12]
        for existing in cat_dir.iterdir():
            if existing.is_file() and existing.suffix.lower() in _IMAGE_EXTS:
                if existing.stem.endswith(digest):
                    return False, existing, f"这张图我早就偷进「{cat}」里啦，不用重复收~"
        dst = cat_dir / f"stolen_{digest}{ext}"
        shutil.copy2(src_path, dst)
        total = sum(1 for p in cat_dir.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS)
        kind = "动态表情包" if ext == ".gif" else "表情包"
        return True, dst, f"嘿嘿，这张{kind}我收下了！已放进「{cat}」分类（当前共 {total} 张）~"
