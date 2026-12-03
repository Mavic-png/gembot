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
        *,
        on_daily_life_refresh: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.memory = memory
        self.on_trigger = on_trigger
        self.on_daily_life_refresh = on_daily_life_refresh
        self.config_file = config.resolve_path("config/proactive.json")
        self._session_override: dict[str, bool] = {}
        self._next_idle_sec: dict[str, float] = {}
        self._pending_impulse: dict[str, dict[str, Any]] = {}
        self._deferred_impulses: dict[str, tuple[float, dict[str, Any]]] = {}
        self._afterthought_checked: dict[str, int] = {}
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

    def _pick_idle_threshold(
        self,
        session_id: str,
        conf: dict[str, Any],
        *,
        is_group: bool = False,
        sender_name: str = "",
    ) -> float:
        if session_id not in self._next_idle_sec:
            if is_group:
                lo_min = max(10.0, float(conf.get("group_idle_min_minutes", conf.get("idle_min_minutes", 100))))
                hi_min = max(lo_min, float(conf.get("group_idle_max_minutes", conf.get("idle_max_minutes", 210))))
                scale = 1.0
            else:
                lo_min = max(5.0, float(conf.get("idle_min_minutes", 60)))
                hi_min = max(lo_min, float(conf.get("idle_max_minutes", 145)))
                scale = 1.0
                try:
                    rel = self.memory.get_relationship_state(session_id, sender_name or session_id)
                    aff = int(rel.get("affinity") or 55)
                    if aff >= 70:
                        scale = 0.75
                    elif aff <= 35:
                        scale = 1.4
                except Exception:
                    pass
            self._next_idle_sec[session_id] = random.uniform(lo_min * 60.0, hi_min * 60.0) * scale
        return self._next_idle_sec[session_id]

    @staticmethod
    def pick_excuse(conf: dict[str, Any]) -> str:
        excuses = conf.get("excuses") or [
            "刚好无聊顺手点进来看看你有没有在偷懒",
            "刚才差点发错消息，顺嘴问一句你在干嘛",
        ]
        return str(random.choice(excuses))

    def pop_pending_impulse(self, session_id: str) -> dict[str, Any] | None:
        return self._pending_impulse.pop(session_id, None)

    def stash_deferred_impulse(
        self, session_id: str, impulse: dict[str, Any], *, ttl_sec: float = 2700.0, now_ts: float | None = None
    ) -> None:
        """两段式「先甩图戳人，回话再倒苦水」：暂存待续冲动，超时自动作废。"""
        now = now_ts if now_ts is not None else time.time()
        self._deferred_impulses[session_id] = (now + max(60.0, float(ttl_sec)), dict(impulse))

    def peek_deferred_impulse(
        self, session_id: str, *, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        """只查看不删除待续冲动，防止群聊 [NO_REPLY] 误清掉待讲的内容。"""
        item = self._deferred_impulses.get(session_id)
        if not item:
            return None
        exp_ts, imp = item
        now = now_ts if now_ts is not None else time.time()
        if now > exp_ts:
            self._deferred_impulses.pop(session_id, None)
            return None
        return dict(imp)

    def pop_deferred_impulse(
        self, session_id: str, *, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        item = self._deferred_impulses.pop(session_id, None)
        if not item:
            return None
        exp_ts, imp = item
        now = now_ts if now_ts is not None else time.time()
        return imp if now <= exp_ts else None

    def _pick_memory_surf_target(self, session_id: str, is_group: bool) -> dict[str, str] | None:
        """从好友具体兴趣词（过滤性格/作息标签）、preference 记忆或常看 UP 中抽取关键词，用于野生安利 B 站视频。"""
        stop = {"喜欢", "经常", "平时", "最近", "群友", "视频", "这个", "那个", "聊天", "熬夜", "摸鱼", "开心", "无聊"}
        trait_cues = (
            "党", "狂魔", "冠军", "老哥", "损友", "潜水", "话痨", "嘴硬",
            "傲娇", "夜猫", "社畜", "水群", "窥屏", "风格", "性格", "大佬", "战神", "大师",
        )
        cands: list[tuple[int, str, str]] = []
        try:
            for rel in self.memory.list_all_relationships(limit=40):
                if str(rel.get("session_id") or "") != session_id:
                    continue
                aff = int(rel.get("affinity") or 55)
                subj = str(rel.get("subject") or "").strip()
                for tag in (rel.get("ai_tags") or []):
                    t = str(tag or "").strip()
                    if 2 <= len(t) <= 10 and t not in stop and not any(tc in t for tc in trait_cues):
                        cands.append((aff + 15 if aff >= 60 else aff, t, subj))
        except Exception:
            pass
        if not cands:
            try:
                import re

                for entry in self.memory.list_memory_entries(session_id, limit=25):
                    if str(entry.get("category") or "") not in {"preference", "event"}:
                        continue
                    fact = str(entry.get("fact") or "")
                    subj = str(entry.get("subject") or "").strip()
                    for tok in re.findall(r"[A-Za-z0-9]{3,12}|[\u4e00-\u9fff]{2,5}", fact):
                        if tok not in stop and not any(tc in tok for tc in trait_cues):
                            cands.append((58, tok, subj))
                            break
            except Exception:
                pass
        if not cands:
            try:
                lp = self.config.root_dir / "data" / "bili_learned.json"
                if lp.is_file():
                    lraw = json.loads(lp.read_text(encoding="utf-8"))
                    for up in (lraw.get("ups") or [])[:6]:
                        u = str(up or "").strip()
                        if len(u) >= 2:
                            cands.append((50, u, ""))
            except Exception:
                pass
        if not cands:
            return None
        cands.sort(key=lambda x: -x[0])
        top = cands[: min(5, len(cands))]
        _sc, kw, subj = random.choice(top)
        return {"keyword": kw, "target_user": subj if is_group else ""}

    def _pick_hot_gossip(self, session_id: str, *, now_ts: float) -> dict[str, str] | None:
        try:
            from .bili_surf import load_bili_surf_cache

            cache = load_bili_surf_cache(self.config.root_dir)
        except Exception:
            return None
        upd = float(cache.get("updated_at") or 0.0)
        if upd <= 0 or (now_ts - upd) > 12 * 3600:
            return None
        try:
            used = set(json.loads(self.memory.get_kv(f"proactive_hot_used:{session_id}") or "[]"))
        except Exception:
            used = set()
        for v in (cache.get("matched") or [])[:6]:
            title = str(v.get("title") or "").strip()
            circle = str(v.get("circle") or v.get("tname") or "B站圈子").strip()
            owner = str(v.get("owner") or "").strip()
            key = str(v.get("bvid") or title[:20]).strip()
            if title and key and key not in used:
                return {"key": key, "topic": f"[{circle}] {owner} 的《{title[:36]}》", "source": "bili_matched"}
        for hw in (cache.get("hot_words") or [])[:8]:
            w = str(hw or "").strip()
            if len(w) >= 3 and w not in used:
                return {"key": w, "topic": f"B站热搜「{w}」", "source": "bili_hot"}
        return None

    def mark_hot_gossip_used(self, session_id: str, key: str) -> None:
        if not key:
            return
        try:
            cur = json.loads(self.memory.get_kv(f"proactive_hot_used:{session_id}") or "[]")
            if not isinstance(cur, list):
                cur = []
        except Exception:
            cur = []
        cur = [str(x) for x in cur if str(x) != key]
        cur.append(key)
        self.memory.set_kv(f"proactive_hot_used:{session_id}", json.dumps(cur[-40:], ensure_ascii=False))

    def pick_impulse(
        self,
        session_id: str,
        sender_name: str,
        is_group: bool,
        conf: dict[str, Any],
        *,
        now_ts: float | None = None,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """按「挂念回访 / 今日微剧场 / 圈子吃瓜 / 练歌或语音碎碎念 / 常规轻搭话」选一条真实分享冲动。"""
        ts = now_ts if now_ts is not None else time.time()
        dt = now_dt or datetime.datetime.now()
        day_str = dt.strftime("%Y-%m-%d")
        excuse = self.pick_excuse(conf)

        # 1. 最高优先级：挂念回访（4小时~5天内对方提过的未完待续小事）
        min_age_h = max(1.0, float(conf.get("followup_min_age_hours", 4.0)))
        evs = self.memory.get_recent_followup_events(
            session_id,
            sender_name=sender_name,
            is_group=is_group,
            now_ts=ts,
            min_age_hours=min_age_h,
            max_age_days=5.0,
            limit=1,
        )
        if evs and random.random() < 0.72:
            ev = evs[0]
            return {
                "kind": "followup",
                "excuse": excuse,
                "event_id": int(ev["id"]),
                "event_date": str(ev["date_str"]),
                "event_fact": str(ev["fact"]),
                "prefer_voice": False,
            }

        # 2. 构建候选冲动池（加权抽选，告别永远只问“你在干嘛”）
        pool: list[tuple[float, dict[str, Any]]] = []
        try:
            from .daily_life import get_current_life_beat

            beat = get_current_life_beat(self.config.root_dir, now_dt=dt)
        except Exception:
            beat = {}
        slot = str(beat.get("slot") or "")
        beat_key = f"life_arc_shared:{session_id}:{day_str}:{slot}"
        if beat.get("text") and not self.memory.get_kv(beat_key):
            pool.append((
                3.2 if beat.get("is_arc") else 1.8,
                {
                    "kind": "life_arc",
                    "excuse": excuse,
                    "beat": beat,
                    "beat_kv_key": beat_key,
                    "mood": str(beat.get("mood") or "happy"),
                    "meme_cat": str(beat.get("meme_cat") or ""),
                },
            ))

        if bool(conf.get("hot_gossip_enabled", True)):
            gossip = self._pick_hot_gossip(session_id, now_ts=ts)
            if gossip:
                pool.append((
                    2.8 if is_group else 1.9,
                    {
                        "kind": "hot_gossip",
                        "excuse": excuse,
                        "hot_key": gossip["key"],
                        "hot_topic": gossip["topic"],
                        "mood": "smug",
                    },
                ))

        if bool(conf.get("memory_surf_enabled", True)):
            last_ms_ts = float(self.memory.get_kv(f"proactive_mem_surf_ts:{session_id}") or 0.0)
            if (ts - last_ms_ts) >= 18 * 3600:
                ms_target = self._pick_memory_surf_target(session_id, is_group)
                if ms_target:
                    pool.append((
                        2.3,
                        {
                            "kind": "memory_surf",
                            "excuse": excuse,
                            "keyword": ms_target["keyword"],
                            "target_user": ms_target["target_user"],
                            "mood": "happy",
                        },
                    ))

        # 3. 偶发练歌小片段（白天/傍晚，最多每 2 天 1 次）
        sing_prob = max(0.0, min(0.35, float(conf.get("sing_share_probability", 0.08))))
        last_sing_ts = float(self.memory.get_kv(f"proactive_sing_ts:{session_id}") or 0.0)
        if sing_prob > 0 and 10 <= dt.hour <= 21 and (ts - last_sing_ts) >= 36 * 3600:
            if random.random() < sing_prob:
                return {
                    "kind": "sing_snippet",
                    "excuse": excuse,
                    "mood": "shy",
                    "prefer_voice": False,
                }

        # 4. 保底轻搭话
        pool.append((1.0 if is_group else 1.5, {"kind": "casual", "excuse": excuse}))
        total_w = sum(w for w, _ in pool)
        pick_r = random.uniform(0.0, total_w)
        chosen = pool[-1][1]
        acc = 0.0
        for w, item in pool:
            acc += w
            if pick_r <= acc:
                chosen = item
                break

        # 5. 白天/傍晚按概率升级为「突发短语音碎碎念」或「两段式先甩图戳人」
        v_prob = max(0.0, min(0.6, float(conf.get("voice_share_probability", 0.25))))
        chosen["prefer_voice"] = bool(
            v_prob > 0
            and 9 <= dt.hour <= 22
            and chosen.get("kind") in {"life_arc", "casual", "followup"}
            and random.random() < v_prob
        )
        poke_prob = max(0.0, min(0.5, float(conf.get("poke_first_probability", 0.22))))
        chosen["poke_first"] = bool(
            poke_prob > 0
            and not chosen["prefer_voice"]
            and chosen.get("kind") in {"life_arc", "casual"}
            and random.random() < poke_prob
        )
        return chosen

    @staticmethod
    def _in_morning_stagger(
        conf: dict[str, Any], session_id: str, now_dt: datetime.datetime
    ) -> bool:
        """quiet_hours 刚结束后的早间错峰：按日期+会话稳定生成 15~95 分钟起床偏移，避免早八整点群发感。"""
        hours = conf.get("quiet_hours")
        if not isinstance(hours, list) or len(hours) != 2:
            return False
        end_h = int(hours[1])
        cur_min = now_dt.hour * 60 + now_dt.minute
        end_min = end_h * 60
        if not (end_min <= cur_min < end_min + 95):
            return False
        import hashlib

        day_str = now_dt.strftime("%Y-%m-%d")
        digest = hashlib.sha256(f"{day_str}:{session_id}".encode("utf-8")).hexdigest()
        offset_min = 15 + (int(digest[:6], 16) % 81)  # 15 ~ 95 分钟
        return cur_min < end_min + offset_min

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
        max_unreplied_dm = int(conf.get("max_consecutive_unreplied", 1))
        max_unreplied_grp = int(conf.get("group_max_consecutive_unreplied", max_unreplied_dm))
        max_daily_dm = int(conf.get("max_daily_per_session", 3))
        max_daily_grp = int(conf.get("group_max_daily", min(2, max_daily_dm)))
        grp_avoid_busy = max(0.0, float(conf.get("group_avoid_busy_minutes", 12))) * 60.0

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
            max_unreplied = max_unreplied_grp if is_group else max_unreplied_dm
            if int(meta["unreplied_proactive"]) >= max_unreplied:
                continue
            max_daily = max_daily_grp if is_group else max_daily_dm
            daily_cnt = int(meta["daily_count"]) if meta["daily_date"] == day_str else 0
            if daily_cnt >= max_daily:
                continue
            last_act = max(float(meta["last_user_at"]), float(meta["last_proactive_at"]))
            if last_act <= 0:
                continue
            if is_group and grp_avoid_busy > 0:
                grp_recent = self.memory.get_last_chat_activity_ts(sid)
                if grp_recent > 0 and 0.0 <= (ts - grp_recent) < grp_avoid_busy:
                    continue
            if self._in_morning_stagger(conf, sid, dt):
                continue
            if ts - last_act >= self._pick_idle_threshold(
                sid, conf, is_group=is_group, sender_name=str(meta.get("sender_name") or "")
            ):
                due.append(meta)
        return due

    def evaluate_afterthought_sessions(
        self,
        *,
        now_ts: float | None = None,
        now_dt: datetime.datetime | None = None,
        roll: float | None = None,
    ) -> list[dict[str, Any]]:
        """第一层「余温回马枪」：刚热聊完 4~12 分钟内，每天最多 1 次自然补一句回过味来的短话。"""
        conf = self.load_settings()
        dt = now_dt or datetime.datetime.now()
        ts = now_ts if now_ts is not None else time.time()
        if self._in_quiet_hours(conf, dt):
            return []
        prob = max(0.0, min(1.0, float(conf.get("afterthought_probability", 0.18))))
        if prob <= 0:
            return []
        day_str = dt.strftime("%Y-%m-%d")
        allow_groups = bool(conf.get("allow_groups", False))
        targets = set(conf.get("target_sessions") or [])
        wx4_whitelist = (
            set(self.config.wx4_listen_chats)
            if (self.config.channel == "wx4" and self.config.wx4_listen_chats)
            else set()
        )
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
            if int(meta["unreplied_proactive"]) > 0:
                continue
            if self.memory.get_kv(f"afterthought_day:{sid}") == day_str:
                continue
            recent = self.memory.get_recent_messages(sid, max_turns=6)
            if not recent:
                continue
            anchor_ts = float(recent[-1].created_at or 0.0)
            if anchor_ts <= 0 or not (240.0 <= (ts - anchor_ts) <= 720.0):
                continue
            if is_group:
                grp_recent = self.memory.get_last_chat_activity_ts(sid)
                if grp_recent > 0 and 0.0 <= (ts - grp_recent) < 90.0:
                    continue
            anchor_sec = int(anchor_ts)
            if roll is None and self._afterthought_checked.get(sid) == anchor_sec:
                continue
            user_recent_20m = sum(
                1 for m in recent if m.role == "user" and m.created_at > 0 and (ts - m.created_at) <= 1200.0
            )
            if user_recent_20m < 2:
                continue
            if roll is None:
                self._afterthought_checked[sid] = anchor_sec
            r = roll if roll is not None else random.random()
            if r < prob:
                due.append(meta)
        return due

    async def check_once(self) -> int:
        conf = self.load_settings()
        now_dt = datetime.datetime.now()
        now_ts = time.time()
        day_str = now_dt.strftime("%Y-%m-%d")
        if self.on_daily_life_refresh is not None and 8 <= now_dt.hour <= 22:
            try:
                await self.on_daily_life_refresh()
            except Exception as exc:
                logger.debug("[proactive] LLM 日常微剧本后台生成跳过: %s", exc)
        sent = 0
        fired_sids: set[str] = set()
        for meta in self.evaluate_afterthought_sessions(now_ts=now_ts, now_dt=now_dt):
            sid = str(meta["session_id"])
            sender = str(meta["sender_name"])
            is_group = bool(meta["is_group"])
            self._pending_impulse[sid] = {"kind": "afterthought", "excuse": "刚才聊着聊着突然回过味来"}
            try:
                await self.on_trigger(sid, sender, is_group, "刚才聊着聊着突然回过味来")
                self.memory.set_kv(f"afterthought_day:{sid}", day_str)
                self.memory.touch_proactive_timestamp(sid, now_ts=now_ts)
                fired_sids.add(sid)
                sent += 1
            except Exception as exc:
                self._pending_impulse.pop(sid, None)
                logger.warning("[proactive] 余温回马枪发送失败 session=%s: %s", sid, exc)
        due = self.evaluate_due_sessions(now_ts=now_ts, now_dt=now_dt)
        for meta in due:
            sid = str(meta["session_id"])
            if sid in fired_sids:
                continue
            sender = str(meta["sender_name"])
            is_group = bool(meta["is_group"])
            impulse = self.pick_impulse(
                sid, sender, is_group, conf, now_ts=now_ts, now_dt=now_dt
            )
            self._pending_impulse[sid] = impulse
            excuse = str(impulse.get("excuse") or self.pick_excuse(conf))
            try:
                await self.on_trigger(sid, sender, is_group, excuse)
                self.memory.record_proactive_sent(sid, day_str)
                self._next_idle_sec.pop(sid, None)
                sent += 1
            except Exception as exc:
                self._pending_impulse.pop(sid, None)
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
