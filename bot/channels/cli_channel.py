from __future__ import annotations

import asyncio
from pathlib import Path

from ..models import IncomingMessage
from .base import BaseChannel, MessageHandler


class CLIChannel(BaseChannel):
    """本地终端调试通道：不碰微信，立刻体验人格、记忆、模型与音频合成。"""

    channel_name = "cli"

    def __init__(self, session_id: str = "local_user") -> None:
        self.session_id = session_id
        self._stop_event = asyncio.Event()

    async def start(self, on_message: MessageHandler) -> None:
        print("=== 本地终端调试模式已启动 ===")
        print("输入内容直接聊天；支持指令: /help /clear /remember <事实> /memories /voice on|off /status")
        print("输入 /quit 或按 Ctrl+C 退出。\n")
        loop = asyncio.get_running_loop()
        while not self._stop_event.is_set():
            try:
                text = await loop.run_in_executor(None, lambda: input("你> "))
            except (EOFError, KeyboardInterrupt):
                break
            cleaned = text.strip()
            if not cleaned:
                continue
            if cleaned.lower() in {"/quit", "/exit"}:
                break
            msg = IncomingMessage(
                channel=self.channel_name,
                session_id=self.session_id,
                sender_id=self.session_id,
                sender_name="本地用户",
                text=cleaned,
            )
            await on_message(msg)

    async def stop(self) -> None:
        self._stop_event.set()

    async def send_text(self, session_id: str, text: str) -> None:
        print(f"助手> {text}")

    async def send_file(self, session_id: str, file_path: Path) -> bool:
        print(f"助手[音频/文件]> {file_path}")
        return True

    async def send_image(self, session_id: str, image_path: Path) -> bool:
        print(f"助手[表情包:{image_path.parent.name}]> {image_path}")
        return True
