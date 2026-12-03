from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

from .config import BotConfig
from .memory import MemoryStore

logger = logging.getLogger(__name__)


def daily_jitter_minute(day_str: str, salt: str, max_jitter: int) -> int:
    """按日期+任务盐值生成稳定的每日随机分钟偏移，避免每天整点秒发像定时脚本。"""
    cap = max(0, min(40, int(max_jitter or 0)))
    if cap <= 0:
        return 0
    digest = hashlib.sha256(f"{day_str}:{salt}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % (cap + 1)


def format_wttr_json(city: str, data: dict[str, Any]) -> str:
    """将 wttr.in JSON 解析为简洁中文天气事实，供氢基米用傲娇口吻播报。"""
    cur = ((data.get("current_condition") or [{}])[0]) if isinstance(data.get("current_condition"), list) else {}
    today = ((data.get("weather") or [{}])[0]) if isinstance(data.get("weather"), list) else {}
    lang_zh = cur.get("lang_zh") or cur.get("weatherDesc") or []
    desc = str((lang_zh[0] or {}).get("value") or "").strip() if isinstance(lang_zh, list) and lang_zh else ""
    temp_c = str(cur.get("temp_C") or "").strip()
    feels = str(cur.get("FeelsLikeC") or "").strip()
    lo = str(today.get("mintempC") or "").strip()
    hi = str(today.get("maxtempC") or "").strip()
    rain_chances = [
        int(h.get("chanceofrain") or 0)
        for h in (today.get("hourly") or [])
        if isinstance(h, dict) and str(h.get("chanceofrain") or "").isdigit()
    ]
    max_rain = max(rain_chances) if rain_chances else 0
    if not (desc or temp_c or hi):
        return ""
    bits = [f"城市：{city}"]
    if desc:
        bits.append(f"天气：{desc}")
    if lo and hi:
        bits.append(f"气温：{lo}~{hi}°C" + (f"（当前 {temp_c}°C，体感 {feels}°C）" if temp_c else ""))
    elif temp_c:
        bits.append(f"当前气温：{temp_c}°C")
    if max_rain >= 30:
        bits.append(f"最高降雨概率：{max_rain}%（建议带伞）")
    return " | ".join(bits)


def fetch_weather_sync(city: str, *, timeout: float = 5.5, proxy: str = "") -> str:
    """免 Key 查询实时与今日天气（wttr.in JSON，超时安全回退空串）。"""
    c = (city or "").strip()
    if not c:
        return ""
    enc = urllib.parse.quote(c, safe="")
    url = f"https://wttr.in/{enc}?format=j1&lang=zh"
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read(131072).decode("utf-8", errors="replace"))
        return format_wttr_json(c, payload)
    except Exception as exc:
        logger.debug("[weather] 查询 wttr.in 失败 (%s): %s", c, exc)
        return ""


class DailyBriefScheduler:
    """统一轻量定时调度：每日 23:00 毒舌群报 + 每日早安天气 + 话题/赛事订阅推送。"""

    def __init__(
        self,
        config: BotConfig,
        memory: MemoryStore,
        *,
        on_newspaper: Callable[[str], Awaitable[None]],
        on_weather: Callable[[str, str], Awaitable[None]],
        on_subscription: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self.config = config
        self.memory = memory
        self.on_newspaper = on_newspaper
        self.on_weather = on_weather
        self.on_subscription = on_subscription
        self.config_file = config.resolve_path("config/daily_brief.json")
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def load_settings(self) -> dict[str, Any]:
        if not self.config_file.is_file():
            return {}
        try:
            return json.loads(self.config_file.read_text(encoding="utf-8-sig"))
        except Exception:
            return {}

    def _is_allowed_session(self, sid: str) -> bool:
        s = (sid or "").strip()
        if not s or s.lower() in {"local_user", "cli", "__warmup__"}:
            return False
        if self.config.channel == "wx4" and self.config.wx4_listen_chats:
            return s in self.config.wx4_listen_chats
        return True

    async def check_once(self, *, now_dt: datetime.datetime | None = None) -> dict[str, int]:
        conf = self.load_settings()
        dt = now_dt or datetime.datetime.now()
        day_str = dt.strftime("%Y-%m-%d")
        stats = {"newspaper": 0, "weather": 0, "subs": 0}
        jitter = max(0, min(35, int(conf.get("jitter_minutes", 0) or 0)))
        avoid_busy_min = max(0, min(20, int(conf.get("avoid_busy_minutes", 0) or 0)))

        # 1. 每日 23:00 毒舌群报（支持随机分钟抖动 + 避让正在热聊的群）
        if conf.get("group_newspaper_enabled", True):
            np_hour = int(conf.get("group_newspaper_hour", 23))
            min_msgs = max(1, int(conf.get("group_newspaper_min_msgs", 8)))
            np_min = daily_jitter_minute(day_str, "newspaper", jitter)
            if dt.hour == np_hour and dt.minute >= np_min:
                day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                now_ts = dt.timestamp()
                for sid in self.memory.list_active_group_sessions(day_start, min_msgs=min_msgs):
                    if not self._is_allowed_session(sid):
                        continue
                    kv_key = f"newspaper_sent:{sid}"
                    if self.memory.get_kv(kv_key) == day_str:
                        continue
                    if avoid_busy_min > 0 and dt.minute < 48:
                        last_act = self.memory.get_last_chat_activity_ts(sid)
                        if last_act > 0 and 0.0 <= (now_ts - last_act) < avoid_busy_min * 60.0:
                            continue
                    self.memory.set_kv(kv_key, day_str)
                    try:
                        await self.on_newspaper(sid)
                        stats["newspaper"] += 1
                    except Exception as exc:
                        logger.warning("[brief] 发送群报失败 session=%s: %s", sid, exc)

        # 2. 每日早安天气（优先读 SQLite /weather set 持久化配置，其次读 config/daily_brief.json）
        if conf.get("weather_enabled", True):
            city = (self.memory.get_kv("weather_city") or str(conf.get("weather_city") or "")).strip()
            wsid = (self.memory.get_kv("weather_session") or str(conf.get("weather_session_id") or "")).strip()
            w_hour = int(self.memory.get_kv("weather_hour") or conf.get("weather_hour", 8))
            w_min = int(self.memory.get_kv("weather_minute") or conf.get("weather_minute", 30))
            w_target_min = min(58, w_min + daily_jitter_minute(day_str, "weather", min(jitter, 15)))
            if city and wsid and self._is_allowed_session(wsid):
                if dt.hour == w_hour and dt.minute >= w_target_min:
                    kv_key = f"weather_sent:{wsid}"
                    if self.memory.get_kv(kv_key) != day_str:
                        self.memory.set_kv(kv_key, day_str)
                        try:
                            await self.on_weather(wsid, city)
                            stats["weather"] += 1
                        except Exception as exc:
                            logger.warning("[brief] 发送早安天气失败 session=%s: %s", wsid, exc)

        # 3. 电竞 / 自定义话题订阅
        if conf.get("subscriptions_enabled", True):
            for sub in self.memory.list_subscriptions():
                sid = str(sub["session_id"])
                if not self._is_allowed_session(sid):
                    continue
                if str(sub.get("last_sent_date") or "") == day_str:
                    continue
                sub_min = daily_jitter_minute(day_str, f"sub:{sub.get('id', 0)}", jitter)
                if dt.hour == int(sub.get("check_hour", 18)) and dt.minute >= sub_min:
                    self.memory.mark_subscription_sent(int(sub["id"]), day_str)
                    try:
                        await self.on_subscription(sub)
                        stats["subs"] += 1
                    except Exception as exc:
                        logger.warning("[brief] 订阅检查失败 topic=%s: %s", sub.get("topic"), exc)
        return stats

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            conf = self.load_settings()
            interval = max(20, int(conf.get("check_interval_sec", 60)))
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
