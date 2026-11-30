from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import Any

import httpx

from ..config import BotConfig
from ..models import ChatMessage, LLMResult
from .base import BaseLLM

logger = logging.getLogger(__name__)


class GeminiAPILLM(BaseLLM):
    """Google 官方 `google-genai` SDK 后端（支持代理、多模态看图、Google 联网搜索）。"""

    provider_name = "gemini_api"

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.model = config.gemini_model
        self.api_key = config.gemini_api_key
        self.enable_search = config.gemini_enable_search
        self._http_client: httpx.AsyncClient | None = None
        self._client: Any = None

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self.api_key or "your-gemini-api-key" in self.api_key:
            raise RuntimeError("尚未配置有效的 GEMINI_API_KEY，请在 .env 中填写。")

        proxy = self.config.https_proxy or self.config.http_proxy
        client_kwargs: dict[str, Any] = {"timeout": 120.0}
        if self.config.gemini_api_base:
            client_kwargs["base_url"] = self.config.gemini_api_base.rstrip("/")
        if proxy:
            client_kwargs["proxy"] = proxy
            client_kwargs["trust_env"] = False
        self._http_client = httpx.AsyncClient(**client_kwargs)

        from google import genai
        from google.genai import types

        http_options = types.HttpOptions(
            base_url=self.config.gemini_api_base.rstrip("/") or None,
            timeout=120_000,
            httpx_async_client=self._http_client,
        )
        self._client = genai.Client(api_key=self.api_key, http_options=http_options).aio
        return self._client

    @staticmethod
    def _to_parts(msg: ChatMessage, types_mod: Any) -> list[Any]:
        parts: list[Any] = []
        if msg.content:
            parts.append(types_mod.Part.from_text(text=msg.content))
        for img_path in msg.image_paths:
            path = Path(img_path)
            if not path.exists():
                continue
            mime, _ = mimetypes.guess_type(str(path))
            parts.append(
                types_mod.Part.from_bytes(
                    data=path.read_bytes(),
                    mime_type=mime or "image/jpeg",
                )
            )
        return parts or [types_mod.Part.from_text(text="（空消息）")]

    async def generate(
        self,
        *,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> LLMResult:
        from google.genai import types

        client = self._ensure_client()
        contents: list[Any] = []
        for msg in history:
            role = "model" if msg.role == "assistant" else "user"
            contents.append(types.Content(role=role, parts=self._to_parts(msg, types)))
        contents.append(types.Content(role="user", parts=self._to_parts(user_message, types)))

        tools = [types.Tool(google_search=types.GoogleSearch())] if self.enable_search else None
        gen_cfg = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=tools,
        )
        resp = await client.models.generate_content(
            model=self.model,
            contents=contents,
            config=gen_cfg,
        )
        text = (getattr(resp, "text", None) or "").strip()
        if not text:
            raise RuntimeError("Gemini API 返回了空回复。")
        return LLMResult(text=text, provider=self.provider_name, model=self.model)

    async def close(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
            self._client = None
