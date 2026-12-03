from __future__ import annotations

import asyncio
import datetime
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .memory import MemoryStore

logger = logging.getLogger(__name__)
ReminderCallback = Callable[[dict[str, Any]], Awaitable[None]]

_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_ACTION_RE = re.compile(r"(?:提醒我|叫我|喊我|通知我|闹钟|提醒)(.*)")
_REL_RE = re.compile(
    r"(?:过)?(?:(\d+|[一二两三四五六七八九十半]+)\s*(?:个)?小时)?\s*(?:(\d+|[一二两三四五六七八九十半]+)\s*分钟?)?\s*(?:(\d+)\s*秒)?\s*(?:后|之后|以后)"
)
_ABS_RE = re.compile(
    r"(明早|明天早上|明天上午|明天中午|明天下午|明天晚上|明天|后天|今晚|今天晚上|今天下午|今天上午|今早|今天|早上|上午|中午|下午|晚上|夜里|半夜|凌晨)?\s*"
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*(?:点|:|：)\s*(半|\d{1,2})?\s*分?"
)


def _to_float_num(token: str) -> float:
    s = (token or "").strip()
    if not s:
        return 0.0
    if s == "半":
        return 0.5
    if s.isdigit():
        return float(int(s))
    if s in _CN_NUM:
        return float(_CN_NUM[s])
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_NUM:
        return float(10 + _CN_NUM[s[1]])
    if len(s) == 2 and s[1] == "十" and s[0] in _CN_NUM:
        return float(_CN_NUM[s[0]] * 10)
    if len(s) == 3 and s[1] == "十" and s[0] in _CN_NUM and s[2] in _CN_NUM:
        return float(_CN_NUM[s[0]] * 10 + _CN_NUM[s[2]])
    return 0.0


_PAST_CUES = ("昨晚", "昨天", "前天", "刚才", "刚刚", "上次", "之前", "没响", "忘了叫", "没叫我")
_NEG_REMIND_RE = re.compile(r"(?:别|不要|不用|别再|千万别)\s*(?:提醒|叫我|喊我|通知我)")
_LEAD_FILLER_RE = re.compile(r"^(?:要|去|记得|别忘了|一定得|得|帮我)\s*")


def format_natural_time(fire_ts: float, *, now_dt: datetime.datetime | None = None) -> str:
    """将提醒时间戳格式化为自然微信口语（如 '12点20'、'明天8点半'，避免 '12-02 12:20' 机器人腔）。"""
    now = now_dt or datetime.datetime.now()
    dt = datetime.datetime.fromtimestamp(fire_ts)
    delta_days = (dt.date() - now.date()).days
    if delta_days == 0:
        day_txt = ""
    elif delta_days == 1:
        day_txt = "明天"
    elif delta_days == 2:
        day_txt = "后天"
    else:
        day_txt = f"{dt.month}月{dt.day}号"
    if dt.minute == 0:
        hm = f"{dt.hour}点"
    elif dt.minute == 30:
        hm = f"{dt.hour}点半"
    else:
        hm = f"{dt.hour}点{dt.minute:02d}"
    return f"{day_txt}{hm}"


def parse_reminder_request(
    text: str, *, now_dt: datetime.datetime | None = None
) -> tuple[float, str, str] | None:
    """解析自然语言定时提醒，返回 (fire_at_ts, 提醒事项, 可读时间字符串)；非提醒请求返回 None。"""
    raw = (text or "").strip()
    if not raw or not any(k in raw for k in ("提醒", "叫我", "喊我", "通知我", "闹钟")):
        return None
    if any(p in raw for p in _PAST_CUES) or _NEG_REMIND_RE.search(raw):
        return None
    now = now_dt or datetime.datetime.now()
    m_act = _ACTION_RE.search(raw)
    task_body = (m_act.group(1) if m_act else "").strip(" ，,。.!！~")
    cleaned_body = _LEAD_FILLER_RE.sub("", task_body).strip()
    if cleaned_body:
        task_body = cleaned_body
    if not task_body:
        task_body = "时间到了"

    # 1. 相对时间：如 "20分钟后提醒我拿外卖" / "半小时后叫我" / "1小时30分后..."
    for m in _REL_RE.finditer(raw):
        h = _to_float_num(m.group(1) or "")
        mins = _to_float_num(m.group(2) or "")
        secs = float(int(m.group(3))) if m.group(3) else 0.0
        if h == 0 and mins == 0 and secs == 0:
            continue
        delta = datetime.timedelta(hours=h, minutes=mins, seconds=secs)
        if delta.total_seconds() < 5 or delta.total_seconds() > 30 * 86400:
            continue
        target = now + delta
        return target.timestamp(), task_body[:60], target.strftime("%m-%d %H:%M")

    # 2. 绝对时刻：如 "明早8点半叫我起床" / "今晚20点提醒我打瓦" / "8点半叫我"
    m_abs = _ABS_RE.search(raw)
    if m_abs:
        prefix = m_abs.group(1) or ""
        hour = int(_to_float_num(m_abs.group(2) or ""))
        m_str = m_abs.group(3) or ""
        minute = 30 if m_str == "半" else (int(m_str) if m_str.isdigit() else 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        day_offset = 0
        if "后天" in prefix:
            day_offset = 2
        elif "明" in prefix:
            day_offset = 1
        if any(k in prefix for k in ("今晚", "晚上", "夜里", "半夜")) and hour == 12:
            hour = 0
            if day_offset == 0:
                day_offset = 1
        elif any(k in prefix for k in ("今晚", "夜里", "半夜")) and 1 <= hour <= 5:
            pass
        elif any(k in prefix for k in ("下午", "晚上", "今晚")) and 1 <= hour <= 11:
            hour += 12
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + datetime.timedelta(days=day_offset)
        if day_offset == 0 and target <= now:
            target += datetime.timedelta(days=1)
        return target.timestamp(), task_body[:60], target.strftime("%m-%d %H:%M")
    return None


class ReminderScheduler:
    """轻量后台定时提醒调度器：每 15 秒扫描 SQLite 到期提醒并回调触发。"""

    def __init__(self, memory: MemoryStore, on_due: ReminderCallback, interval_sec: float = 15.0) -> None:
        self.memory = memory
        self.on_due = on_due
        self.interval = max(2.0, interval_sec)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def check_once(self, now_ts: float | None = None) -> int:
        due = self.memory.pop_due_reminders(now_ts=now_ts)
        for item in due:
            try:
                await self.on_due(item)
            except Exception as exc:
                logger.warning("[reminder] 发送到期提醒失败 (id=%s): %s", item.get("id"), exc)
        return len(due)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval)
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
