from __future__ import annotations

import asyncio
import datetime
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .config import BotConfig
from .memory import MemoryStore

logger = logging.getLogger(__name__)

ProactiveTrigger = Callable[[str, str, bool, str], Awaitable[None]]
_NON_WECHAT_SESSIONS = {"local_user", "cli", "__warmup__"}


class ProactiveScheduler:
    """轻量「暗戳戳主动搭话」调度器：随机间隔、夜间安静、未回不连发。"""

    def __init__(
        self,
        config: BotConfig,
        memory: MemoryStore,
        on_trigger: ProactiveTrigger,
    ) -> None:
        self.config = config
        self.memory = memory
        self.on_trigger = on_trigger
        self.config_file = config.resolve_path("config/proactive.json")
        self._session_override: dict[str, bool] = {}
        self._next_idle_sec: dict[str, float] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def load_settings(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {"enabled": False}
        try:
            return json.loads(self.config_file.read_text(encoding="utf-8-sig"))
        except Exception:
            return {"enabled": False}

    def set_session_enabled(self, session_id: str, enabled: bool) -> None:
        self._session_override[session_id] = enabled

    def is_enabled(self, session_id: str, conf: dict[str, Any] | None = None) -> bool:
        cfg = conf if conf is not None else self.load_settings()
        return self._session_override.get(session_id, bool(cfg.get("enabled", False)))

    @staticmethod
    def _in_quiet_hours(conf: dict[str, Any], now_dt: datetime.datetime) -> bool:
        hours = conf.get("quiet_hours")
        if not isinstance(hours, list) or len(hours) != 2:
            return False
        start_h, end_h = int(hours[0]), int(hours[1])
        h = now_dt.hour
        return (h >= start_h or h < end_h) if start_h > end_h else (start_h <= h < end_h)

    def _pick_idle_threshold(self, session_id: str, conf: dict[str, Any]) -> float:
        if session_id not in self._next_idle_sec:
            lo_min = max(5.0, float(conf.get("idle_min_minutes", 90)))
            hi_min = max(lo_min, float(conf.get("idle_max_minutes", 210)))
            self._next_idle_sec[session_id] = random.uniform(lo_min * 60.0, hi_min * 60.0)
        return self._next_idle_sec[session_id]

    @staticmethod
    def pick_excuse(conf: dict[str, Any]) -> str:
        excuses = conf.get("excuses") or [
            "刚好无聊顺手点进来看看你有没有在偷懒",
            "刚才差点发错消息，顺嘴问一句你在干嘛",
        ]
        return str(random.choice(excuses))

    def evaluate_due_sessions(
        self, *, now_ts: float | None = None, now_dt: datetime.datetime | None = None
    ) -> list[dict[str, Any]]:
        conf = self.load_settings()
        dt = now_dt or datetime.datetime.now()
        ts = now_ts if now_ts is not None else time.time()
        if self._in_quiet_hours(conf, dt):
            return []

        day_str = dt.strftime("%Y-%m-%d")
        allow_groups = bool(conf.get("allow_groups", False))
        targets = set(conf.get("target_sessions") or [])
        wx4_whitelist = (
            set(self.config.wx4_listen_chats)
            if (self.config.channel == "wx4" and self.config.wx4_listen_chats)
            else set()
        )
        max_unreplied = int(conf.get("max_consecutive_unreplied", 1))
        max_daily = int(conf.get("max_daily_per_session", 3))

        due: list[dict[str, Any]] = []
        for meta in self.memory.list_sessions_meta():
            sid = str(meta["session_id"])
            if sid.strip().lower() in _NON_WECHAT_SESSIONS:
                continue
            if wx4_whitelist and sid not in wx4_whitelist:
                continue
            if not self.is_enabled(sid, conf):
                continue
            is_group = bool(meta["is_group"])
            if targets and sid not in targets:
                continue
            if is_group and not allow_groups and sid not in targets:
                continue
            if int(meta["unreplied_proactive"]) >= max_unreplied:
                continue
            daily_cnt = int(meta["daily_count"]) if meta["daily_date"] == day_str else 0
            if daily_cnt >= max_daily:
                continue
            last_act = max(float(meta["last_user_at"]), float(meta["last_proactive_at"]))
            if last_act <= 0:
                continue
            if ts - last_act >= self._pick_idle_threshold(sid, conf):
                due.append(meta)
        return due

    async def check_once(self) -> int:
        conf = self.load_settings()
        day_str = datetime.datetime.now().strftime("%Y-%m-%d")
        due = self.evaluate_due_sessions()
        sent = 0
        for meta in due:
            sid = str(meta["session_id"])
            excuse = self.pick_excuse(conf)
            try:
                await self.on_trigger(sid, str(meta["sender_name"]), bool(meta["is_group"]), excuse)
                self.memory.record_proactive_sent(sid, day_str)
                self._next_idle_sec.pop(sid, None)
                sent += 1
            except Exception as exc:
                logger.warning("[proactive] 主动搭话发送失败 session=%s: %s", sid, exc)
        return sent

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            conf = self.load_settings()
            interval = max(30, int(conf.get("check_interval_sec", 300)))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                await self.check_once()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
