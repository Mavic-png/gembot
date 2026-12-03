from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _load_dotenv_file(env_path: Path) -> None:
    """零依赖加载 .env（不覆盖外部已显式传入的环境变量）。"""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _as_bool(val: str | None, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _as_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass
class BotConfig:
    """全局运行配置。"""

    root_dir: Path
    channel: str = "ilink"
    llm_provider: str = "agy_cli"
    llm_fallback_provider: str = ""

    agy_bin: str = ""
    agy_models: list[str] = field(default_factory=list)
    agy_timeout_sec: int = 60
    agy_cooldown_sec: int = 300

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_api_base: str = ""
    gemini_enable_search: bool = True

    openai_api_key: str = ""
    openai_api_base: str = "https://api.deepseek.com/v1"
    openai_model: str = "deepseek-chat"

    http_proxy: str = ""
    https_proxy: str = ""

    persona_file: Path = Path("config/persona.md")
    voice_config_file: Path = Path("config/voice_style.json")
    db_path: Path = Path("data/memory.db")
    max_history_turns: int = 16
    debounce_seconds: float = 0.7
    min_reply_delay: float = 0.8
    max_reply_delay: float = 2.8
    split_reply: bool = True
    split_max_segments: int = 2
    typo_probability: float = 0.0
    auto_memory_enabled: bool = True
    admin_users: list[str] = field(default_factory=list)
    wx4_group_chime_in: bool = True
    wx4_group_chime_prob: float = 0.16
    wx4_group_chime_cooldown: int = 480
    group_rate_limit: int = 5
    group_rate_window: int = 60
    group_rate_cooldown: int = 60
    image_gen_daily_limit: int = 3
    recall_catch_mode: str = "expose"  # expose | tease | off
    pat_reply_enabled: bool = True

    voice_enabled: bool = False
    wx4_listen_chats: list[str] = field(default_factory=list)
    wx4_group_at_only: bool = True
    wx4_self_name: str = ""
    wx4_poll_interval: float = 0.4

    def resolve_path(self, p: Path | str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else (self.root_dir / path).resolve()

    def load_persona(self) -> str:
        path = self.resolve_path(self.persona_file)
        if not path.exists():
            return "你是一个自然、真诚、简练的微信智能助手。"
        return path.read_text(encoding="utf-8-sig").strip()

    def load_voice_config(self) -> dict[str, Any]:
        path = self.resolve_path(self.voice_config_file)
        if not path.exists():
            return {"enabled": self.voice_enabled}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            data = {}
        if os.environ.get("VOICE_ENABLED", "").strip() != "":
            data["enabled"] = self.voice_enabled
        return data


def load_config(root_dir: Path | None = None) -> BotConfig:
    root = (root_dir or Path(__file__).resolve().parent.parent).resolve()
    _load_dotenv_file(root / ".env")
    env = os.environ
    default_models = [
        "gemini-4-hydrogen-low",
        "gemini-4-neon-low",
        "gemini-4-carbon-low",
        "gemini-4-argon-low",
        "gemini-3.8-flash-low",
    ]
    return BotConfig(
        root_dir=root,
        channel=env.get("BOT_CHANNEL", "ilink").strip().lower() or "ilink",
        llm_provider=env.get("LLM_PROVIDER", "agy_cli").strip().lower() or "agy_cli",
        llm_fallback_provider=env.get("LLM_FALLBACK_PROVIDER", "").strip().lower(),
        agy_bin=env.get("AGY_BIN", "").strip(),
        agy_models=_as_csv(env.get("AGY_MODELS")) or default_models,
        agy_timeout_sec=max(10, int(env.get("AGY_TIMEOUT_SEC", "60") or "60")),
        agy_cooldown_sec=max(30, int(env.get("AGY_COOLDOWN_SEC", "300") or "300")),
        gemini_api_key=env.get("GEMINI_API_KEY", "").strip(),
        gemini_model=env.get("GEMINI_MODEL", "gemini-2.5-flash").strip(),
        gemini_api_base=env.get("GEMINI_API_BASE", "").strip(),
        gemini_enable_search=_as_bool(env.get("GEMINI_ENABLE_SEARCH"), True),
        openai_api_key=env.get("OPENAI_API_KEY", "").strip(),
        openai_api_base=env.get("OPENAI_API_BASE", "https://api.deepseek.com/v1").strip(),
        openai_model=env.get("OPENAI_MODEL", "deepseek-chat").strip(),
        http_proxy=env.get("HTTP_PROXY", "").strip(),
        https_proxy=env.get("HTTPS_PROXY", "").strip(),
        persona_file=Path(env.get("PERSONA_FILE", "config/persona.md")),
        voice_config_file=Path(env.get("VOICE_CONFIG_FILE", "config/voice_style.json")),
        db_path=Path(env.get("DB_PATH", "data/memory.db")),
        max_history_turns=max(2, int(env.get("MAX_HISTORY_TURNS", "16") or "16")),
        debounce_seconds=max(0.0, float(env.get("DEBOUNCE_SECONDS", "0.7") or "0.7")),
        min_reply_delay=max(0.0, float(env.get("MIN_REPLY_DELAY", "0.8") or "0.8")),
        max_reply_delay=max(0.2, float(env.get("MAX_REPLY_DELAY", "2.8") or "2.8")),
        split_reply=_as_bool(env.get("SPLIT_REPLY"), True),
        split_max_segments=max(1, int(env.get("SPLIT_MAX_SEGMENTS", "2") or "2")),
        typo_probability=min(1.0, max(0.0, float(env.get("TYPO_PROBABILITY", "0.0") or "0.0"))),
        auto_memory_enabled=_as_bool(env.get("AUTO_MEMORY"), True),
        admin_users=_as_csv(env.get("ADMIN_USERS")),
        wx4_group_chime_in=_as_bool(env.get("WX4_GROUP_CHIME_IN"), True),
        wx4_group_chime_prob=min(1.0, max(0.0, float(env.get("WX4_GROUP_CHIME_PROB", "0.16") or "0.16"))),
        wx4_group_chime_cooldown=max(30, int(env.get("WX4_GROUP_CHIME_COOLDOWN", "480") or "480")),
        group_rate_limit=max(1, int(env.get("GROUP_RATE_LIMIT", "5") or "5")),
        group_rate_window=max(10, int(env.get("GROUP_RATE_WINDOW", "60") or "60")),
        group_rate_cooldown=max(10, int(env.get("GROUP_RATE_COOLDOWN", "60") or "60")),
        image_gen_daily_limit=max(0, int(env.get("IMAGE_GEN_DAILY_LIMIT", "3") or "3")),
        recall_catch_mode=(env.get("RECALL_CATCH_MODE", "expose").strip().lower() or "expose"),
        pat_reply_enabled=_as_bool(env.get("PAT_REPLY_ENABLED"), True),
        voice_enabled=_as_bool(env.get("VOICE_ENABLED"), False),
        wx4_listen_chats=_as_csv(env.get("WX4_LISTEN_CHATS")),
        wx4_group_at_only=_as_bool(env.get("WX4_GROUP_AT_ONLY"), True),
        wx4_self_name=env.get("WX4_SELF_NAME", "").strip(),
        wx4_poll_interval=max(0.2, float(env.get("WX4_POLL_INTERVAL", "0.4") or "0.4")),
    )
