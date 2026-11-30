from __future__ import annotations

import base64
import hashlib
import random
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_URL = "https://novac2c.cdn.weixin.qq.com/c2c"


def _aes_ecb_transform(key: bytes, data: bytes, *, encrypt: bool) -> bytes:
    """按需延迟加载 AES-ECB（优先 pycryptodome，其次 cryptography）。"""
    try:
        from Crypto.Cipher import AES  # type: ignore[import-untyped]

        cipher = AES.new(key, AES.MODE_ECB)
        return cipher.encrypt(data) if encrypt else cipher.decrypt(data)
    except Exception:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(key), modes.ECB())
        worker = cipher.encryptor() if encrypt else cipher.decryptor()
        return worker.update(data) + worker.finalize()


class ILinkClient:
    """精简纯 Python 微信个人号官方 iLink/ClawBot 协议客户端（基于 httpx）。"""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cdn_base_url: str = DEFAULT_CDN_URL,
        token: str = "",
        api_timeout_s: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cdn_base_url = cdn_base_url.rstrip("/")
        self.token = token
        self.api_timeout_s = api_timeout_s
        self._client: httpx.AsyncClient | None = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # 微信官方国内接口直连，避免走海外代理造成长轮询抖动
            self._client = httpx.AsyncClient(trust_env=False, timeout=self.api_timeout_s)
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _headers(self, token_required: bool = False) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": base64.b64encode(
                str(random.getrandbits(32)).encode("utf-8")
            ).decode("utf-8"),
        }
        if token_required and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def request_json(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        token_required: bool = False,
        timeout_s: float | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        client = self._ensure_client()
        headers = self._headers(token_required=token_required)
        if extra_headers:
            headers.update(extra_headers)
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        resp = await client.request(
            method,
            url,
            params=params,
            json=payload,
            headers=headers,
            timeout=timeout_s or self.api_timeout_s,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"{method} {endpoint} HTTP {resp.status_code}: {resp.text[:240]}")
        return resp.json() if resp.text else {}

    @staticmethod
    def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
        pad = block - (len(data) % block)
        return data + bytes([pad]) * pad

    @staticmethod
    def _pkcs7_unpad(data: bytes, block: int = 16) -> bytes:
        if not data:
            return data
        pad = data[-1]
        if 0 < pad <= block and data[-pad:] == bytes([pad]) * pad:
            return data[:-pad]
        return data

    @staticmethod
    def _parse_aes_key(aes_b64: str) -> bytes:
        s = aes_b64.strip()
        raw = base64.b64decode(s + "=" * (-len(s) % 4))
        if len(raw) == 16:
            return raw
        text = raw.decode("ascii", errors="ignore")
        if len(raw) == 32 and all(c in "0123456789abcdefABCDEF" for c in text):
            return bytes.fromhex(text)
        raise ValueError("不支持的媒体 AES 密钥格式")

    async def download_media(self, encrypted_param: str, aes_b64: str = "") -> bytes:
        client = self._ensure_client()
        url = f"{self.cdn_base_url}/download?encrypted_query_param={quote(encrypted_param)}"
        resp = await client.get(url, timeout=self.api_timeout_s)
        if resp.status_code >= 400:
            raise RuntimeError(f"CDN 下载失败 HTTP {resp.status_code}")
        data = resp.content
        if not aes_b64:
            return data
        return self._pkcs7_unpad(_aes_ecb_transform(self._parse_aes_key(aes_b64), data, encrypt=False))

    async def _upload_media(
        self, to_user_id: str, file_path: Path, *, media_type: int
    ) -> tuple[dict[str, Any], int, int]:
        raw = file_path.read_bytes()
        padded = self._pkcs7_pad(raw)
        file_key = uuid.uuid4().hex
        aes_hex = uuid.uuid4().bytes.hex()
        meta = await self.request_json(
            "POST",
            "ilink/bot/getuploadurl",
            payload={
                "filekey": file_key,
                "media_type": media_type,
                "to_user_id": to_user_id,
                "rawsize": len(raw),
                "rawfilemd5": hashlib.md5(raw).hexdigest(),
                "filesize": len(padded),
                "no_need_thumb": True,
                "aeskey": aes_hex,
                "base_info": {"channel_version": "gemini-bot"},
            },
            token_required=True,
        )
        upload_full = str(meta.get("upload_full_url") or "").strip()
        upload_param = str(meta.get("upload_param") or "").strip()
        cdn_url = upload_full or (
            f"{self.cdn_base_url}/upload?encrypted_query_param={quote(upload_param)}&filekey={quote(file_key)}"
        )
        encrypted = _aes_ecb_transform(bytes.fromhex(aes_hex), padded, encrypt=True)
        client = self._ensure_client()
        resp = await client.post(
            cdn_url,
            content=encrypted,
            headers={"Content-Type": "application/octet-stream"},
            timeout=self.api_timeout_s,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"CDN 上传失败 HTTP {resp.status_code}")
        dl_param = resp.headers.get("x-encrypted-param") or ""
        if not dl_param:
            raise RuntimeError("CDN 上传缺少 x-encrypted-param")
        aes_b64 = base64.b64encode(aes_hex.encode("utf-8")).decode("utf-8")
        media = {"encrypt_query_param": dl_param, "aes_key": aes_b64, "encrypt_type": 1}
        return media, len(raw), len(padded)

    async def prepare_file_item(self, to_user_id: str, file_path: Path) -> dict[str, Any]:
        """将本地音频/文件 AES 加密上传至微信 CDN 并返回 sendmessage item。"""
        media, raw_size, _ = await self._upload_media(to_user_id, file_path, media_type=3)
        return {
            "type": 4,
            "file_item": {"media": media, "file_name": file_path.name, "len": str(raw_size)},
        }

    async def prepare_image_item(self, to_user_id: str, image_path: Path) -> dict[str, Any]:
        """将本地图片/表情包 AES 加密上传至微信 CDN 并返回原生图片 sendmessage item。"""
        media, _, cipher_size = await self._upload_media(to_user_id, image_path, media_type=1)
        return {
            "type": 2,
            "image_item": {"media": media, "mid_size": cipher_size},
        }
