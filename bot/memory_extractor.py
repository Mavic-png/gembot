from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from typing import Any

from .config import BotConfig
from .llm.base import BaseLLM
from .memory import MemoryStore
from .models import ChatMessage

logger = logging.getLogger(__name__)

_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)
_EXTRACTOR_SYSTEM = (
    "[UTILITY_TASK]\n"
    "你是一个后台长期记忆提炼器。请从给定微信对话中提取真正值得长期记住的事实"
    "（用户偏好、性格特点、常用昵称、游戏段位/常玩游戏、重要近期事件、人际关系等）。\n"
    "严格规则：\n"
    "1. 忽略无营养寒暄（如「在吗」「哈哈」「好的」「傻猫」等），没有值得记住的信息就返回空数组 []。\n"
    "2. 每次最多提取 3 条，每条 fact 简洁自然（8~40 字），不要编造。\n"
    "3. 若新信息更新了已有记忆（例如段位变化、换工作、改喜好），在 replaces 中填旧记忆里的关键片段以便覆盖。\n"
    "4. 只输出严格 JSON 数组，不要任何解释或多余文字，格式：\n"
    '[{"scope":"user|group|session","subject":"发言人昵称(私聊可留空)","category":"preference|trait|event|relationship|fact","fact":"简明事实","importance":3,"replaces":""}]'
)


def parse_extracted_memories(raw_text: str) -> list[dict[str, Any]]:
    """从模型输出中稳健解析 JSON 记忆数组，异常时安全返回空列表。"""
    text = (raw_text or "").strip()
    if not text:
        return []
    m = _JSON_ARRAY_RE.search(text)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data[:4]:
        if not isinstance(item, dict):
            continue
        fact = str(item.get("fact") or "").strip()
        if len(fact) < 4 or len(fact) > 80:
            continue
        scope = str(item.get("scope") or "session").strip().lower()
        if scope not in {"user", "group", "session"}:
            scope = "session"
        cat = str(item.get("category") or "fact").strip().lower()
        if cat not in {"preference", "trait", "event", "relationship", "fact"}:
            cat = "fact"
        try:
            imp = max(1, min(5, int(item.get("importance", 3))))
        except (TypeError, ValueError):
            imp = 3
        out.append(
            {
                "scope": scope,
                "subject": str(item.get("subject") or "").strip()[:32],
                "category": cat,
                "fact": fact,
                "importance": imp,
                "replaces": str(item.get("replaces") or "").strip()[:40],
            }
        )
    return out


class AutoMemoryExtractor:
    """后台异步自动记忆提炼器：每 N 轮或空闲后零延迟提炼长期事实并去重更新。"""

    def __init__(
        self,
        config: BotConfig,
        memory: MemoryStore,
        llm: BaseLLM,
        *,
        is_busy: Callable[[str], bool] | None = None,
        enabled: bool = True,
        batch_turns: int = 4,
        idle_seconds: float = 90.0,
    ) -> None:
        self.config = config
        self.memory = memory
        self.llm = llm
        self._is_busy = is_busy or (lambda _sid: False)
        self.default_enabled = enabled
        self.batch_turns = max(1, batch_turns)
        self.idle_seconds = max(5.0, idle_seconds)
        self._overrides: dict[str, bool] = {}
        self._pending_turns: dict[str, int] = {}
        self._last_ctx: dict[str, tuple[bool, str]] = {}
        self._idle_tasks: dict[str, asyncio.Task[None]] = {}
        self._running: set[str] = set()

    def is_enabled(self, session_id: str) -> bool:
        return self._overrides.get(session_id, self.default_enabled)

    def set_enabled(self, session_id: str, enabled: bool) -> None:
        self._overrides[session_id] = enabled

    def record_turn(self, session_id: str, *, is_group: bool, sender_name: str) -> None:
        if not self.is_enabled(session_id):
            return
        self._last_ctx[session_id] = (is_group, sender_name)
        cnt = self._pending_turns.get(session_id, 0) + 1
        self._pending_turns[session_id] = cnt
        old_timer = self._idle_tasks.pop(session_id, None)
        if old_timer and not old_timer.done():
            old_timer.cancel()

        if cnt >= self.batch_turns:
            asyncio.create_task(self._run_bg(session_id))
        elif cnt >= 2:
            self._idle_tasks[session_id] = asyncio.create_task(self._idle_flush(session_id))

    async def _idle_flush(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self.idle_seconds)
        except asyncio.CancelledError:
            return
        self._idle_tasks.pop(session_id, None)
        if self._pending_turns.get(session_id, 0) >= 2:
            await self._run_bg(session_id)

    async def _run_bg(self, session_id: str) -> None:
        try:
            await self.extract_now(session_id)
        except Exception as exc:
            logger.debug("[memory] 后台记忆提炼跳过 (session=%s): %s", session_id, exc)

    async def extract_now(self, session_id: str) -> int:
        if session_id in self._running or self._is_busy(session_id):
            return 0
        self._running.add(session_id)
        try:
            turns = self._pending_turns.get(session_id, 0)
            is_group, sender_name = self._last_ctx.get(session_id, (False, ""))
            recent = self.memory.get_recent_messages(session_id, max_turns=max(4, min(8, turns + 2)))
            user_chars = sum(len(m.content) for m in recent if m.role == "user")
            if len(recent) < 2 or user_chars < 12:
                self._pending_turns[session_id] = 0
                return 0

            existing = self.memory.list_memories(session_id, limit=25)
            lines = [f"场景：{'微信群聊' if is_group else '微信私聊'}（会话={session_id}，最近发言人={sender_name or '未知'}）"]
            if existing:
                lines.append("【已有记忆（不要重复输出，如信息已变化请用 replaces 覆盖）】")
                lines.extend(f"- {m}" for m in existing)
            lines.append("【待提炼的近期对话】")
            for m in recent:
                lines.append(f"{'用户' if m.role == 'user' else '机器人'}：{m.content}")
            lines.append("请输出 JSON 数组：")

            res = await self.llm.generate(
                system_prompt=_EXTRACTOR_SYSTEM,
                history=[],
                user_message=ChatMessage(role="user", content="\n".join(lines)),
            )
            items = parse_extracted_memories(res.text)
            self._pending_turns[session_id] = 0
            changed = 0
            for it in items:
                subj = it["subject"] or (sender_name if (is_group and it["scope"] == "user") else "")
                scope = it["scope"] if is_group else "session"
                status = self.memory.upsert_memory(
                    session_id,
                    it["fact"],
                    scope=scope,
                    subject=subj,
                    category=it["category"],
                    importance=it["importance"],
                    replaces=it["replaces"],
                )
                if status in {"added", "updated"}:
                    changed += 1
            if changed:
                logger.info("[memory] 后台自动提炼写入/更新 %d 条长期记忆 (session=%s)", changed, session_id)
            return changed
        finally:
            self._running.discard(session_id)

    async def stop(self) -> None:
        for t in list(self._idle_tasks.values()):
            t.cancel()
        self._idle_tasks.clear()
