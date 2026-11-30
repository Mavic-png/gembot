from __future__ import annotations

from ..config import BotConfig
from .base import BaseChannel, MessageHandler
from .cli_channel import CLIChannel
from .ilink_channel import ILinkWeChatChannel
from .wx4_channel import WX4DesktopChannel


def create_channel(config: BotConfig, override: str | None = None) -> BaseChannel:
    name = (override or config.channel or "ilink").strip().lower()
    if name == "ilink":
        return ILinkWeChatChannel(config)
    if name == "wx4":
        return WX4DesktopChannel(config)
    if name == "cli":
        return CLIChannel()
    raise ValueError(f"不支持的 BOT_CHANNEL: {name}（可选: ilink / wx4 / cli）")


__all__ = [
    "BaseChannel",
    "CLIChannel",
    "ILinkWeChatChannel",
    "MessageHandler",
    "WX4DesktopChannel",
    "create_channel",
]
