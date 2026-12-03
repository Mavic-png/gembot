from __future__ import annotations

import logging

from ..config import BotConfig
from ..models import ChatMessage, LLMResult
from .agy_cli import AgyCLILLM
from .base import BaseLLM, build_system_instruction
from .gemini_api import GeminiAPILLM
from .openai_compat import OpenAICompatLLM

logger = logging.getLogger(__name__)


class FallbackLLM(BaseLLM):
    """主后端失败时自动降级到备用后端。"""

    def __init__(self, primary: BaseLLM, fallback: BaseLLM) -> None:
        self.primary = primary
        self.fallback = fallback
        self.provider_name = f"{primary.provider_name}->{fallback.provider_name}"

    async def generate(
        self,
        *,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> LLMResult:
        try:
            return await self.primary.generate(
                system_prompt=system_prompt,
                history=history,
                user_message=user_message,
            )
        except Exception as primary_err:
            logger.warning(
                "[llm] 主后端 %s 失败，自动切换兜底后端 %s: %s",
                self.primary.provider_name,
                self.fallback.provider_name,
                primary_err,
            )
            return await self.fallback.generate(
                system_prompt=system_prompt,
                history=history,
                user_message=user_message,
            )

    def reset_session(self, session_id: str) -> None:
        for backend in (self.primary, self.fallback):
            if hasattr(backend, "reset_session"):
                try:
                    backend.reset_session(session_id)
                except Exception:
                    pass

    async def close(self) -> None:
        await self.primary.close()
        await self.fallback.close()


def _create_single(name: str, config: BotConfig) -> BaseLLM:
    key = (name or "").strip().lower()
    if key == "agy_cli":
        return AgyCLILLM(config)
    if key == "gemini_api":
        return GeminiAPILLM(config)
    if key == "openai_compat":
        return OpenAICompatLLM(config)
    raise ValueError(f"不支持的 LLM_PROVIDER: {name}（可选: agy_cli / gemini_api / openai_compat）")


def create_llm(config: BotConfig) -> BaseLLM:
    primary = _create_single(config.llm_provider, config)
    fb_name = config.llm_fallback_provider
    if fb_name and fb_name != config.llm_provider:
        return FallbackLLM(primary, _create_single(fb_name, config))
    return primary


__all__ = [
    "AgyCLILLM",
    "BaseLLM",
    "FallbackLLM",
    "GeminiAPILLM",
    "OpenAICompatLLM",
    "build_system_instruction",
    "create_llm",
]
