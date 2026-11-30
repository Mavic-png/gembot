from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class IncomingMessage:
    """统一入站消息对象，屏蔽底层微信通道差异。"""

    channel: str
    session_id: str
    sender_id: str
    sender_name: str
    text: str
    is_group: bool = False
    message_id: str = ""
    image_paths: list[Path] = field(default_factory=list)
    audio_paths: list[Path] = field(default_factory=list)
    file_paths: list[Path] = field(default_factory=list)
    quoted_text: str = ""
    ambient_context: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatMessage:
    """统一多轮对话记录条目。"""

    role: str  # "user" | "assistant"
    content: str
    image_paths: list[Path] = field(default_factory=list)
    audio_paths: list[Path] = field(default_factory=list)
    created_at: float = 0.0
    session_id: str = ""


@dataclass
class LLMResult:
    """统一模型生成结果。"""

    text: str
    provider: str
    model: str
    raw_meta: dict[str, Any] = field(default_factory=dict)
