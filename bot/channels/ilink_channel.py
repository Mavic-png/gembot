from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import httpx
import qrcode

from ..config import BotConfig
from ..models import IncomingMessage
from .base import BaseChannel, MessageHandler
from .ilink_client import DEFAULT_BASE_URL, ILinkClient

logger = logging.getLogger(__name__)


class ILinkWeChatChannel(BaseChannel):
    """个人微信官方 iLink/ClawBot 通道：后台静默长轮询，完全不干扰日常 PC 微信使用。"""

    channel_name = "ilink"

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.state_file = config.resolve_path("data/ilink_state.json")
        self.qr_file = config.resolve_path("data/weixin_login_qr.png")
        self.temp_dir = config.resolve_path("data/temp")
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

        self.token = ""
        self.account_id = ""
        self.base_url = DEFAULT_BASE_URL
        self.sync_buf = ""
        self.context_tokens: dict[str, str] = {}
        self._typing_tickets: dict[str, str] = {}
        self._stop_event = asyncio.Event()
        self._load_state()
        self.client = ILinkClient(base_url=self.base_url, token=self.token)

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        self.token = str(data.get("token") or "")
        self.account_id = str(data.get("account_id") or "")
        self.base_url = str(data.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.sync_buf = str(data.get("sync_buf") or "")
        raw_ctx = data.get("context_tokens")
        if isinstance(raw_ctx, dict):
            self.context_tokens = {str(k): str(v) for k, v in raw_ctx.items() if k and v}

    def _save_state(self) -> None:
        payload = {
            "token": self.token,
            "account_id": self.account_id,
            "base_url": self.base_url,
            "sync_buf": self.sync_buf,
            "context_tokens": self.context_tokens,
        }
        self.state_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.client.token = self.token
        self.client.base_url = self.base_url

    @staticmethod
    def _ok(data: dict[str, Any]) -> bool:
        return int(data.get("ret") or 0) == 0 and int(data.get("errcode") or 0) == 0

    def _save_qr_image(self, url: str) -> None:
        qr = qrcode.QRCode(border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(str(self.qr_file))
        buf = io.StringIO()
        qr.print_ascii(out=buf, tty=False)
        logger.info("请用手机微信扫码登录（二维码图片已保存到 %s）：\n%s", self.qr_file, buf.getvalue())

    async def _ensure_logged_in(self) -> None:
        while not self.token and not self._stop_event.is_set():
            try:
                data = await self.client.request_json(
                    "GET", "ilink/bot/get_bot_qrcode", params={"bot_type": "3"}, timeout_s=15.0
                )
                code = str(data.get("qrcode") or "").strip()
                qr_url = str(data.get("qrcode_img_content") or "").strip()
                if not code or not qr_url:
                    raise RuntimeError("获取微信登录二维码失败")
                self._save_qr_image(qr_url)
            except Exception as exc:
                logger.error("[ilink] 请求二维码失败，5 秒后重试: %s", exc)
                await asyncio.sleep(5)
                continue

            while not self.token and not self._stop_event.is_set():
                try:
                    st = await self.client.request_json(
                        "GET",
                        "ilink/bot/get_qrcode_status",
                        params={"qrcode": code},
                        timeout_s=35.0,
                        extra_headers={"iLink-App-ClientVersion": "1"},
                    )
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    continue
                except Exception as exc:
                    logger.warning("[ilink] 查询扫码状态失败: %s", exc)
                    await asyncio.sleep(2)
                    continue

                status = str(st.get("status") or "wait").strip()
                if status == "confirmed":
                    self.token = str(st.get("bot_token") or "").strip()
                    self.account_id = str(st.get("ilink_bot_id") or "").strip()
                    if st.get("baseurl"):
                        self.base_url = str(st["baseurl"]).strip().rstrip("/")
                    self._save_state()
                    self.qr_file.unlink(missing_ok=True)
                    logger.info("[ilink] 个人微信扫码登录成功，账号: %s", self.account_id)
                    return
                if status in {"expired", "cancel", "canceled", "denied"}:
                    logger.warning("[ilink] 二维码状态=%s，正在刷新二维码...", status)
                    break
                await asyncio.sleep(1.5)

    async def _parse_inbound(self, msg: dict[str, Any]) -> IncomingMessage | None:
        uid = str(msg.get("from_user_id") or "").strip()
        if not uid:
            return None
        ctx = str(msg.get("context_token") or "").strip()
        if ctx and self.context_tokens.get(uid) != ctx:
            self.context_tokens[uid] = ctx
            self._save_state()

        texts: list[str] = []
        images: list[Path] = []
        for item in msg.get("item_list") or []:
            itype = int(item.get("type") or 0)
            if itype == 1:
                t = str(item.get("text_item", {}).get("text") or "").strip()
                if t:
                    texts.append(t)
            elif itype == 3:
                vt = str(item.get("voice_item", {}).get("text") or "").strip()
                texts.append(vt or "[语音]")
            elif itype == 2:
                img_path = await self._download_image(item.get("image_item") or {})
                if img_path:
                    images.append(img_path)
                texts.append("[图片]")
        if not texts and not images:
            return None
        return IncomingMessage(
            channel=self.channel_name,
            session_id=uid,
            sender_id=uid,
            sender_name=uid,
            text="\n".join(texts).strip(),
            message_id=str(msg.get("message_id") or msg.get("msg_id") or uuid.uuid4().hex),
            image_paths=images,
            raw=msg,
        )

    async def _download_image(self, image_item: dict[str, Any]) -> Path | None:
        media = image_item.get("media") or {}
        enc = str(media.get("encrypt_query_param") or "").strip()
        if not enc:
            return None
        aes_hex = str(image_item.get("aeskey") or "").strip()
        aes_b64 = (
            base64.b64encode(bytes.fromhex(aes_hex)).decode("utf-8")
            if aes_hex
            else str(media.get("aes_key") or "").strip()
        )
        try:
            raw = await self.client.download_media(enc, aes_b64)
            out = self.temp_dir / f"img_{uuid.uuid4().hex[:10]}.jpg"
            out.write_bytes(raw)
            return out
        except Exception as exc:
            logger.warning("[ilink] 下载入站图片失败: %s", exc)
            return None

    async def start(self, on_message: MessageHandler) -> None:
        logger.info("[ilink] 正在启动个人微信后台静默通道...")
        try:
            while not self._stop_event.is_set():
                if not self.token:
                    await self._ensure_logged_in()
                    if self._stop_event.is_set():
                        break
                try:
                    data = await self.client.request_json(
                        "POST",
                        "ilink/bot/getupdates",
                        payload={
                            "base_info": {"channel_version": "gemini-bot"},
                            "get_updates_buf": self.sync_buf,
                        },
                        token_required=True,
                        timeout_s=40.0,
                    )
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    continue
                except Exception as exc:
                    logger.warning("[ilink] 长轮询波动，5 秒后重连: %s", exc)
                    await asyncio.sleep(5)
                    continue

                if not self._ok(data):
                    errcode = int(data.get("errcode") or 0)
                    logger.warning("[ilink] getupdates 返回异常: %s", data)
                    if errcode == -14:
                        logger.warning("[ilink] 登录态已过期，清空状态重新生成扫码...")
                        self.token = ""
                        self.sync_buf = ""
                        self._save_state()
                    else:
                        await asyncio.sleep(5)
                    continue

                if data.get("get_updates_buf"):
                    self.sync_buf = str(data["get_updates_buf"])
                    self._save_state()

                for raw_msg in data.get("msgs") or []:
                    if self._stop_event.is_set() or not isinstance(raw_msg, dict):
                        continue
                    parsed = await self._parse_inbound(raw_msg)
                    if parsed is not None:
                        asyncio.create_task(on_message(parsed))
        finally:
            await self.client.close()

    async def stop(self) -> None:
        self._stop_event.set()
        await self.client.close()

    async def _send_items(self, session_id: str, items: list[dict[str, Any]]) -> bool:
        ctx = self.context_tokens.get(session_id)
        if not self.token or not ctx:
            logger.warning("[ilink] 缺少 token 或 context_token，无法回复 %s", session_id)
            return False
        resp = await self.client.request_json(
            "POST",
            "ilink/bot/sendmessage",
            payload={
                "base_info": {"channel_version": "gemini-bot"},
                "msg": {
                    "from_user_id": "",
                    "to_user_id": session_id,
                    "client_id": uuid.uuid4().hex,
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": ctx,
                    "item_list": items,
                },
            },
            token_required=True,
        )
        return self._ok(resp)

    async def send_text(self, session_id: str, text: str) -> None:
        await self._send_items(session_id, [{"type": 1, "text_item": {"text": text}}])

    async def send_file(self, session_id: str, file_path: Path) -> bool:
        try:
            item = await self.client.prepare_file_item(session_id, file_path)
            return await self._send_items(session_id, [item])
        except Exception as exc:
            logger.warning("[ilink] 发送音频/文件失败: %s", exc)
            return False

    async def send_image(self, session_id: str, image_path: Path) -> bool:
        try:
            item = await self.client.prepare_image_item(session_id, image_path)
            return await self._send_items(session_id, [item])
        except Exception as exc:
            logger.warning("[ilink] 发送图片/表情包失败: %s", exc)
            return False

    async def send_typing(self, session_id: str, active: bool) -> None:
        ctx = self.context_tokens.get(session_id)
        if not self.token or not ctx:
            return
        try:
            ticket = self._typing_tickets.get(session_id)
            if not ticket:
                cfg = await self.client.request_json(
                    "POST",
                    "ilink/bot/getconfig",
                    payload={
                        "ilink_user_id": session_id,
                        "context_token": ctx,
                        "base_info": {"channel_version": "gemini-bot"},
                    },
                    token_required=True,
                )
                ticket = str(cfg.get("typing_ticket") or "").strip()
                if ticket:
                    self._typing_tickets[session_id] = ticket
            if ticket:
                await self.client.request_json(
                    "POST",
                    "ilink/bot/sendtyping",
                    payload={
                        "ilink_user_id": session_id,
                        "typing_ticket": ticket,
                        "status": 1 if active else 2,
                        "base_info": {"channel_version": "gemini-bot"},
                    },
                    token_required=True,
                )
        except Exception:
            pass
