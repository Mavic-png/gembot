from __future__ import annotations

import base64
import ipaddress
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ..config import BotConfig
from ..models import ChatMessage, LLMResult
from .base import BaseLLM


def is_local_or_lan_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


class OpenAICompatLLM(BaseLLM):
    """OpenAI 兼容接口后端（支持宿主机 agy 桥接网关、第三方中转、DeepSeek、Ollama 等）。"""

    provider_name = "openai_compat"

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.api_key = config.openai_api_key
        self.api_base = config.openai_api_base.rstrip("/")
        self.model = config.openai_model
        self.last_used_model: str = ""
        self._client: httpx.AsyncClient | None = None

    def describe_model(self) -> str:
        if self.last_used_model:
            return f"{self.last_used_model}（桥接默认: {self.model}）"
        if self.model.lower() in {"agy", "auto", "default"} and is_local_or_lan_url(self.api_base):
            try:
                import json
                import urllib.request

                p = urlparse(self.api_base)
                health_url = f"{p.scheme}://{p.netloc}/health"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(health_url, timeout=1.5) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                models = data.get("agy_models") or []
                if models:
                    return f"{models[0]}（宿主机回退链: {' → '.join(models)}）"
            except Exception:
                pass
        return self.model

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        is_local = is_local_or_lan_url(self.api_base)
        if not is_local and (not self.api_key or "your-openai" in self.api_key):
            raise RuntimeError("尚未配置有效的 OPENAI_API_KEY，请在 .env 中填写。")
        proxy = "" if is_local else (self.config.https_proxy or self.config.http_proxy)
        kwargs: dict[str, Any] = {"timeout": 150.0}
        if is_local:
            kwargs["trust_env"] = False
        elif proxy:
            kwargs["proxy"] = proxy
            kwargs["trust_env"] = False
        self._client = httpx.AsyncClient(**kwargs)
        return self._client

    @staticmethod
    def _encode_user_content(user_message: ChatMessage) -> Any:
        valid_imgs = [
            p for p in (user_message.image_paths or [])[:3]
            if isinstance(p, Path) and p.exists() and p.is_file() and p.stat().st_size <= 8 * 1024 * 1024
        ]
        valid_auds = [
            p for p in (user_message.audio_paths or [])[:2]
            if isinstance(p, Path) and p.exists() and p.is_file() and p.stat().st_size <= 10 * 1024 * 1024
        ]
        if not valid_imgs and not valid_auds:
            return user_message.content
        fallback = "[发送了一条语音消息]" if valid_auds and not valid_imgs else "[发送了一张图片]"
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": user_message.content or fallback}
        ]
        for img_path in valid_imgs:
            mime = mimetypes.guess_type(img_path.name)[0] or "image/png"
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        for aud_path in valid_auds:
            fmt = aud_path.suffix.lstrip(".").lower() or "wav"
            b64 = base64.b64encode(aud_path.read_bytes()).decode("ascii")
            parts.append({"type": "input_audio", "input_audio": {"data": b64, "format": fmt}})
        return parts

    async def generate(
        self,
        *,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> LLMResult:
        client = self._ensure_client()
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for item in history:
            messages.append({"role": item.role, "content": item.content})
        messages.append({"role": "user", "content": self._encode_user_content(user_message)})

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        import asyncio

        body: dict[str, Any] = {"model": self.model, "messages": messages}
        if user_message.session_id:
            body["user"] = user_message.session_id

        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                resp = await client.post(
                    f"{self.api_base}/chat/completions",
                    headers=headers,
                    json=body,
                )
                if resp.status_code in {500, 502, 503, 504} and attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                resp.raise_for_status()
                data = resp.json()
                text = str(data["choices"][0]["message"]["content"] or "").strip()
                if not text:
                    raise RuntimeError("OpenAI 兼容接口返回了空回复。")
                used_model = str(data.get("model") or self.model)
                self.last_used_model = used_model
                gen_saved: list[Path] = []
                raw_gen = data.get("generated_images") or []
                if isinstance(raw_gen, list) and raw_gen:
                    import uuid

                    gdir = self.config.resolve_path("data/generated_images")
                    gdir.mkdir(parents=True, exist_ok=True)
                    for item in raw_gen[:2]:
                        if not isinstance(item, dict) or not item.get("data"):
                            continue
                        mime = str(item.get("mime") or "image/png").lower()
                        ext = ".jpg" if "jpeg" in mime or "jpg" in mime else (".webp" if "webp" in mime else ".png")
                        out_p = gdir / f"gen_{uuid.uuid4().hex[:10]}{ext}"
                        out_p.write_bytes(base64.b64decode(str(item["data"]), validate=False))
                        gen_saved.append(out_p)
                    for old in sorted((p for p in gdir.iterdir() if p.is_file()), key=lambda x: x.stat().st_mtime, reverse=True)[20:]:
                        old.unlink(missing_ok=True)
                meta = {"generated_images": gen_saved} if gen_saved else {}
                return LLMResult(text=text, provider=self.provider_name, model=used_model, raw_meta=meta)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                raise
        raise last_exc or RuntimeError("OpenAI 兼容接口请求失败。")

    def set_primary_model(self, model_name: str) -> str:
        self.model = model_name.strip() or self.model
        return self.model

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
