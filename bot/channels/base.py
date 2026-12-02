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

    async def send_quoted_text(self, session_id: str, text: str, quote_target: str) -> None:
        """可选：带微信引用回复发送文本（不支持或匹配失败时默认回退 send_text）。"""
        await self.send_text(session_id, text)

    async def send_text_at(self, session_id: str, text: str, at_user: str = "") -> None:
        """可选：在群聊中真正 @ 指定成员发送文本（不支持时自动回退普通文本 @）。"""
        who = (at_user or "").strip()
        await self.send_text(session_id, f"@{who} {text}" if who else text)

    def group_message_seq(self, session_id: str) -> int:
        """返回指定群聊最新消息序号，用于判断思考期间是否有新群聊刷屏。"""
        return 0

    def set_group_logger(self, fn: Callable[[str, str, str], None] | None) -> None:
        """可选：注册群聊全量旁听落库回调，供 /summary 吃瓜总结使用。"""
        return None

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
