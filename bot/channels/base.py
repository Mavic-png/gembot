from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..models import IncomingMessage

MessageHandler = Callable[[IncomingMessage], Awaitable[None]]


class BaseChannel(ABC):
    """消息通道抽象基类（微信 iLink / PC 微信 4.x / 终端调试统一实现此接口）。"""

    channel_name: str = "base"

    @abstractmethod
    async def start(self, on_message: MessageHandler) -> None:
        """启动消息监听循环，直到收到停止信号。"""

    @abstractmethod
    async def stop(self) -> None:
        """优雅停止通道并清理资源。"""

    @abstractmethod
    async def send_text(self, session_id: str, text: str) -> None:
        """发送纯文本消息。"""

    async def send_file(self, session_id: str, file_path: Path) -> bool:
        """发送文件/音频（不支持时返回 False）。"""
        return False

    async def send_image(self, session_id: str, image_path: Path) -> bool:
        """发送图片/表情包（默认回退到 send_file）。"""
        return await self.send_file(session_id, image_path)

    async def send_voice(self, session_id: str, audio_path: Path) -> bool:
        """发送语音消息（默认回退到 send_file，wx4+VB-CABLE 可发真·绿色语音条）。"""
        return await self.send_file(session_id, audio_path)

    async def send_typing(self, session_id: str, active: bool) -> None:
        """可选：展示/取消「正在输入」状态。"""
        return None
