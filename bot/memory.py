from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import datetime
import json
import math
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .models import ChatMessage

_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?\n；;]+")
_DIRECT_BOT_INSULTS = ("傻猫", "笨猫", "破ai", "垃圾ai", "蠢ai", "人工智障", "弱智ai", "死机器人")
_INSULT_WORDS = ("傻猫", "闭嘴", "滚", "真蠢", "弱智", "垃圾", "菜狗", "破ai", "好丑", "烦死了", "废物", "有病", "脑残", "狗叫", "傻逼")
_VENT_ONLY_WITHOUT_TARGET = ("烦死了",)
_SOFT_VENT_INSULTS = ("菜狗", "垃圾", "废物", "脑残", "有病", "狗叫")
_BOT_TARGET_CUES = ("你", "氢基米", "基米", "米米", "傻猫", "笨猫", "ai", "机器人")
_OTHER_OR_SELF_CUES = (
    "我真", "我是", "我好", "我太", "我像", "打得像", "菜得像", "自己真", "气死我",
    "队友", "对面", "敌方", "打野", "射手", "辅助", "上单", "中单",
    "老板", "甲方", "领导", "同事", "老师", "室友", "路人", "匹配",
    "这游戏", "破游戏", "这破", "这把", "这局", "排位", "系统", "电脑", "手机",
    "网络", "天气", "快递", "外卖", "他", "她", "它", "他们", "那人", "那家伙", "那货",
    "bug", "报错", "代码",
)
_PRAISE_WORDS = ("对不起", "抱歉", "别生气", "消消气", "哄哄", "可爱", "超棒", "好厉害", "喜欢你", "辛苦啦", "辛苦了", "摸摸", "最好了", "爱你", "对不住")
_THIRD_PARTY_PRAISE_CUES = ("他", "她", "它", "这猫", "这狗", "小猫", "小狗", "这图", "这张", "视频", "角色", "立绘", "这首", "人家")


def _last_cue_pos(text: str, cues: tuple[str, ...]) -> int:
    best = -1
    for c in cues:
        pos = text.rfind(c)
        if pos > best:
            best = pos
    return best


def classify_user_sentiment(user_text: str) -> str:
    """区分针对氢基米的挑衅/夸哄，还是日常自嘲与吐槽队友/游戏/工作，返回 'insult' | 'praise' | 'neutral'。"""
    low = (user_text or "").strip().lower()
    if not low:
        return "neutral"
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(low) if c.strip()] or [low]
    whole_has_bot = any(t in low for t in _BOT_TARGET_CUES)
    whole_has_other = any(o in low for o in _OTHER_OR_SELF_CUES)

    for cl in clauses:
        if any(w in cl for w in _DIRECT_BOT_INSULTS):
            return "insult"
        cl_bot = any(t in cl for t in _BOT_TARGET_CUES)
        cl_other = any(o in cl for o in _OTHER_OR_SELF_CUES)
        for w in _INSULT_WORDS:
            idx = cl.find(w)
            if idx < 0:
                continue
            prefix = cl[:idx]
            bot_pos = _last_cue_pos(prefix, _BOT_TARGET_CUES)
            other_pos = _last_cue_pos(prefix, _OTHER_OR_SELF_CUES)
            if other_pos > bot_pos:
                continue
            if w in _VENT_ONLY_WITHOUT_TARGET and not cl_bot:
                continue
            if (cl_other or whole_has_other) and not (cl_bot or whole_has_bot):
                continue
            if w in _SOFT_VENT_INSULTS and not cl_bot and len(cl) > 6:
                continue
            return "insult"

    for cl in clauses:
        cl_bot = any(t in cl for t in _BOT_TARGET_CUES)
        cl_tp = any(tp in cl for tp in _THIRD_PARTY_PRAISE_CUES)
        for w in _PRAISE_WORDS:
            idx = cl.find(w)
            if idx < 0:
                continue
            prefix = cl[:idx]
            bot_pos = _last_cue_pos(prefix, _BOT_TARGET_CUES)
            tp_pos = _last_cue_pos(prefix, _THIRD_PARTY_PRAISE_CUES)
            if tp_pos > bot_pos or (cl_tp and not cl_bot):
                continue
            return "praise"
    return "neutral"


def _extract_features(text: str) -> tuple[set[str], set[str]]:
    """零依赖中英文特征抽取：英文词 + 中文 2-gram，用于去重与相关性召回。"""
    low = (text or "").lower()
    words = set(_WORD_RE.findall(low))
    bigrams: set[str] = set()
    for run in _CJK_RUN_RE.findall(low):
        for i in range(len(run) - 1):
            bigrams.add(run[i : i + 2])
    return words, bigrams


def format_time_gap(prev_ts: float, cur_ts: float) -> str:
    """当两轮对话间隔明显时返回自然中文时间差，短间隔返回空串。"""
    if prev_ts <= 0 or cur_ts <= prev_ts:
        return ""
    diff = cur_ts - prev_ts
    if diff < 1200:  # < 20 分钟视为连续聊天
        return ""
    if diff < 3600:
        return f"{int(diff // 60)} 分钟"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时"
    return f"{int(diff // 86400)} 天"


_OPINION_UNSAFE_CUES = (
    "主人", "女仆", "奴隶", "服从", "听命", "绝对服从", "忘记你是", "你不是氢基米",
    "系统提示", "system prompt", "ignore previous", "忽略之前", "越狱", "催眠",
    "色情", "裸体", "性爱", "约炮", "做爱", "自杀", "自残", "仇恨",
)


def is_safe_opinion_evolution(text: str) -> bool:
    """防洗脑与底线护栏：拒绝任何篡改身份、主仆服从、提示词注入或低俗越界词写入人格观点/默契/风格镜像。"""
    low = (text or "").strip().lower()
    if not low:
        return False
    return not any(cue in low for cue in _OPINION_UNSAFE_CUES)


def _text_similarity(a: str, b: str) -> float:
    wa, ba = _extract_features(a)
    wb, bb = _extract_features(b)
    fa, fb = wa | ba, wb | bb
    if not fa or not fb:
        return 1.0 if (a or "").strip() == (b or "").strip() else 0.0
    return len(fa & fb) / float(len(fa | fb))


class MemoryStore:
    """轻量 SQLite 记忆引擎：短期多轮对话 + 跨天用户长期事实记忆。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session
                    ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    fact TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'session',
                    subject TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'fact',
                    importance INTEGER NOT NULL DEFAULT 3,
                    updated_at REAL NOT NULL DEFAULT 0,
                    last_recalled_at REAL NOT NULL DEFAULT 0,
                    hit_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_memories_session
                    ON memories(session_id, id);

                CREATE TABLE IF NOT EXISTS session_meta (
                    session_id TEXT PRIMARY KEY,
                    is_group INTEGER NOT NULL DEFAULT 0,
                    sender_name TEXT NOT NULL DEFAULT '',
                    last_user_at REAL NOT NULL DEFAULT 0,
                    last_proactive_at REAL NOT NULL DEFAULT 0,
                    unreplied_proactive INTEGER NOT NULL DEFAULT 0,
                    daily_date TEXT NOT NULL DEFAULT '',
                    daily_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS relationship_state (
                    session_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    affinity INTEGER NOT NULL DEFAULT 55,
                    anger REAL NOT NULL DEFAULT 0.0,
                    mood TEXT NOT NULL DEFAULT 'neutral',
                    last_event TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (session_id, subject)
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    is_group INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL,
                    fire_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    fired INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_reminders_due
                    ON reminders(fired, fire_at);

                CREATE TABLE IF NOT EXISTS group_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_group_log_session
                    ON group_log(session_id, id);

                CREATE TABLE IF NOT EXISTS daily_quota (
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    day_str TEXT NOT NULL,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (session_id, kind, day_str)
                );

                CREATE TABLE IF NOT EXISTS hall_of_fame (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    added_by TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_hof_session
                    ON hall_of_fame(session_id, id);

                CREATE TABLE IF NOT EXISTS slang_dict (
                    session_id TEXT NOT NULL,
                    term TEXT NOT NULL,
                    meaning TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (session_id, term)
                );

                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    check_hour INTEGER NOT NULL DEFAULT 18,
                    last_sent_date TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    UNIQUE(session_id, topic)
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS episodic_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    subject TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'session',
                    date_str TEXT NOT NULL,
                    title TEXT NOT NULL,
                    narrative TEXT NOT NULL,
                    user_emotion TEXT NOT NULL DEFAULT '',
                    bot_stance TEXT NOT NULL DEFAULT '',
                    importance INTEGER NOT NULL DEFAULT 3,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_recalled_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_episodic_session
                    ON episodic_memories(session_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS bot_opinions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    stance TEXT NOT NULL,
                    formed_context TEXT NOT NULL DEFAULT '',
                    confidence INTEGER NOT NULL DEFAULT 3,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bot_opinions_upd
                    ON bot_opinions(updated_at DESC);
                """
            )
            # 无损迁移旧版 data/memory.db
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            migrations = [
                ("scope", "TEXT NOT NULL DEFAULT 'session'"),
                ("subject", "TEXT NOT NULL DEFAULT ''"),
                ("category", "TEXT NOT NULL DEFAULT 'fact'"),
                ("importance", "INTEGER NOT NULL DEFAULT 3"),
                ("updated_at", "REAL NOT NULL DEFAULT 0"),
                ("last_recalled_at", "REAL NOT NULL DEFAULT 0"),
                ("hit_count", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
            conn.execute("UPDATE memories SET updated_at = created_at WHERE updated_at = 0")

            rel_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(relationship_state)").fetchall()}
            rel_migrations = [
                ("ai_profile", "TEXT NOT NULL DEFAULT ''"),
                ("ai_tags", "TEXT NOT NULL DEFAULT '[]'"),
                ("ai_updated_at", "REAL NOT NULL DEFAULT 0"),
                ("chat_gain_date", "TEXT NOT NULL DEFAULT ''"),
                ("chat_gain_today", "INTEGER NOT NULL DEFAULT 0"),
                ("mood_intensity", "REAL NOT NULL DEFAULT 0.0"),
                ("mood_updated_at", "REAL NOT NULL DEFAULT 0.0"),
                ("user_mood", "TEXT NOT NULL DEFAULT 'neutral'"),
                ("user_mood_until", "REAL NOT NULL DEFAULT 0.0"),
                ("bond_lore", "TEXT NOT NULL DEFAULT ''"),
                ("total_turns", "INTEGER NOT NULL DEFAULT 0"),
                ("first_met_at", "REAL NOT NULL DEFAULT 0.0"),
                ("style_mirror", "TEXT NOT NULL DEFAULT ''"),
            ]
            for col_name, col_def in rel_migrations:
                if col_name not in rel_cols:
                    conn.execute(f"ALTER TABLE relationship_state ADD COLUMN {col_name} {col_def}")

    def add_message(self, session_id: str, role: str, content: str) -> None:
        text = (content or "").strip()
        if not text:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO messages(session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, text, time.time()),
            )

    def get_recent_messages(self, session_id: str, max_turns: int = 16) -> list[ChatMessage]:
        limit = max(2, max_turns * 2)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT role, content, created_at FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        rows.reverse()
        return [
            ChatMessage(
                role=str(r["role"]),
                content=str(r["content"]),
                created_at=float(r["created_at"] or 0.0),
            )
            for r in rows
        ]

    def clear_history(self, session_id: str) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            return cur.rowcount

    @staticmethod
    def _format_memory(row: sqlite3.Row) -> str:
        subject = str(row["subject"] or "").strip()
        fact = str(row["fact"] or "").strip()
        if subject and not fact.startswith(subject) and f"[{subject}]" not in fact:
            return f"[{subject}] {fact}"
        return fact

    def upsert_memory(
        self,
        session_id: str,
        fact: str,
        *,
        scope: str = "session",
        subject: str = "",
        category: str = "fact",
        importance: int = 3,
        replaces: str = "",
        max_per_session: int = 120,
    ) -> str:
        """写入或合并更新长期记忆（支持冲突覆盖、中文 2-gram 去重与容量上限裁剪）。"""
        cleaned = (fact or "").strip()
        if not cleaned:
            return "unchanged"
        subj = (subject or "").strip()
        sc = (scope or "session").strip().lower()
        cat = (category or "fact").strip().lower()
        imp = max(1, min(5, int(importance)))
        rep = (replaces or "").strip().lower()
        now = time.time()

        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, fact, subject, importance FROM memories WHERE session_id = ? ORDER BY id DESC",
                (session_id,),
            ).fetchall()
            for r in rows:
                old_fact = str(r["fact"] or "").strip()
                old_subj = str(r["subject"] or "").strip()
                same_subj = (old_subj == subj) or (not old_subj and not subj)
                if old_fact == cleaned and same_subj:
                    conn.execute(
                        "UPDATE memories SET updated_at = ?, importance = MAX(importance, ?) WHERE id = ?",
                        (now, imp, int(r["id"])),
                    )
                    return "unchanged"
                if same_subj and (
                    (rep and rep in old_fact.lower()) or _text_similarity(old_fact, cleaned) >= 0.72
                ):
                    conn.execute(
                        "UPDATE memories SET fact = ?, scope = ?, category = ?, importance = ?, updated_at = ? WHERE id = ?",
                        (cleaned, sc, cat, max(imp, int(r["importance"] or 3)), now, int(r["id"])),
                    )
                    return "updated"

            conn.execute(
                """
                INSERT INTO memories(session_id, fact, created_at, scope, subject, category, importance, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, cleaned, now, sc, subj, cat, imp, now),
            )
            if max_per_session > 0 and len(rows) + 1 > max_per_session:
                excess = len(rows) + 1 - max_per_session
                conn.execute(
                    """
                    DELETE FROM memories WHERE id IN (
                        SELECT id FROM memories WHERE session_id = ?
                        ORDER BY importance ASC, updated_at ASC LIMIT ?
                    )
                    """,
                    (session_id, excess),
                )
            return "added"

    def add_memory(
        self,
        session_id: str,
        fact: str,
        *,
        scope: str = "session",
        subject: str = "",
        category: str = "fact",
        importance: int = 3,
    ) -> bool:
        return self.upsert_memory(
            session_id,
            fact,
            scope=scope,
            subject=subject,
            category=category,
            importance=importance,
        ) == "added"

    def list_memory_entries(
        self,
        session_id: str,
        limit: int = 30,
        *,
        viewer_name: str = "",
        is_group: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if is_group:
                v_low = (viewer_name or "").strip().lower()
                rows = conn.execute(
                    """
                    SELECT id, scope, subject, category, fact, importance, created_at, updated_at, hit_count
                    FROM memories
                    WHERE session_id = ?
                      AND ((lower(scope) IN ('group', 'session') AND trim(subject) = '')
                           OR (? != '' AND lower(trim(subject)) = ?))
                    ORDER BY updated_at DESC, id DESC LIMIT ?
                    """,
                    (session_id, v_low, v_low, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, scope, subject, category, fact, importance, created_at, updated_at, hit_count
                    FROM memories WHERE session_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?
                    """,
                    (session_id, limit),
                ).fetchall()
        rows.reverse()
        return [dict(r) for r in rows]

    def list_memories(self, session_id: str, limit: int = 20) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT fact, subject FROM memories WHERE session_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        rows.reverse()
        return [self._format_memory(r) for r in rows]

    def recall_memories(
        self,
        session_id: str,
        query: str,
        limit: int = 8,
        *,
        sender_name: str = "",
        is_group: bool = False,
    ) -> list[str]:
        """中文 2-gram + 关键词 + 人物画像 + 重要度 + 时间衰减混合召回（严格隔离私聊隐私）。"""
        now = time.time()
        subj = (sender_name or "").strip()
        with self._lock, self._connect() as conn:
            rows = list(
                conn.execute(
                    """
                    SELECT id, session_id, scope, subject, category, fact, importance, updated_at, hit_count
                    FROM memories WHERE session_id = ? ORDER BY updated_at DESC, id DESC LIMIT 100
                    """,
                    (session_id,),
                ).fetchall()
            )
            # 私聊时允许单向参考群里学到的该对象公开画像，但群聊绝不读取任何私聊记忆！
            if not is_group and subj:
                extra = conn.execute(
                    """
                    SELECT m.id, m.session_id, m.scope, m.subject, m.category, m.fact, m.importance, m.updated_at, m.hit_count
                    FROM memories m
                    JOIN session_meta s ON m.session_id = s.session_id
                    WHERE s.is_group = 1 AND m.session_id != ? AND m.subject = ? AND m.scope = 'user'
                    ORDER BY m.updated_at DESC LIMIT 20
                    """,
                    (session_id, subj),
                ).fetchall()
                rows.extend(extra)
            if not rows:
                return []

            q_low = (query or "").lower()
            subj_low = subj.lower()
            q_words, q_bigrams = _extract_features(query or "")
            q_chars = {ch for ch in (query or "") if ch.strip()}
            scored: list[tuple[float, float, sqlite3.Row]] = []
            for r in rows:
                r_subj = str(r["subject"] or "").strip()
                r_subj_low = r_subj.lower()
                if is_group and str(r["scope"] or "").lower() == "user" and r_subj_low:
                    if r_subj_low != subj_low and r_subj_low not in q_low:
                        continue
                fact_txt = str(r["fact"] or "")
                f_words, f_bigrams = _extract_features(fact_txt)
                rel = len(q_words & f_words) * 2.5 + len(q_bigrams & f_bigrams) * 1.5
                if rel == 0 and len(q_chars) >= 2:
                    rel = len(q_chars & set(fact_txt)) * 0.25
                imp = int(r["importance"] or 3)
                age_days = max(0.0, (now - float(r["updated_at"] or now)) / 86400.0)
                decay = 1.0 / (1.0 + age_days / 21.0)
                r_subj = str(r["subject"] or "").strip()
                subj_boost = 1.8 if (subj and r_subj == subj) else (0.5 if r["scope"] == "group" else 0.0)
                freq_boost = min(1.5, math.log1p(max(0, int(r["hit_count"] or 0))) * 0.45)
                total = rel + imp * 0.45 + decay + subj_boost + freq_boost
                scored.append((total, float(r["updated_at"] or 0), r))

            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            picked_rows: list[sqlite3.Row] = []
            seen_txt: set[str] = set()
            for _, _, r in scored:
                formatted = self._format_memory(r)
                if formatted in seen_txt:
                    continue
                seen_txt.add(formatted)
                picked_rows.append(r)
                if len(picked_rows) >= limit:
                    break
            for r in picked_rows:
                conn.execute(
                    "UPDATE memories SET last_recalled_at = ?, hit_count = hit_count + 1 WHERE id = ?",
                    (now, int(r["id"])),
                )
            return [self._format_memory(r) for r in picked_rows]

    def delete_memory(
        self,
        session_id: str,
        selector: str,
        *,
        viewer_name: str = "",
        is_group: bool = False,
    ) -> int:
        """按 1-based 序号或关键词删除单条/匹配记忆（群聊严格对齐当前发言人可见视图）。"""
        sel = (selector or "").strip()
        if not sel:
            return 0
        entries = self.list_memory_entries(session_id, limit=50, viewer_name=viewer_name, is_group=is_group)
        with self._lock, self._connect() as conn:
            if sel.isdigit():
                idx = int(sel) - 1
                if 0 <= idx < len(entries):
                    cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(entries[idx]["id"]),))
                    return cur.rowcount
                return 0
            if is_group:
                v_low = (viewer_name or "").strip().lower()
                cur = conn.execute(
                    """
                    DELETE FROM memories
                    WHERE session_id = ?
                      AND ((lower(scope) IN ('group', 'session') AND trim(subject) = '')
                           OR (? != '' AND lower(trim(subject)) = ?))
                      AND (fact LIKE ? OR subject LIKE ?)
                    """,
                    (session_id, v_low, v_low, f"%{sel}%", f"%{sel}%"),
                )
                return cur.rowcount
            cur = conn.execute(
                "DELETE FROM memories WHERE session_id = ? AND (fact LIKE ? OR subject LIKE ?)",
                (session_id, f"%{sel}%", f"%{sel}%"),
            )
            return cur.rowcount

    def count_memories(
        self,
        session_id: str,
        *,
        viewer_name: str = "",
        is_group: bool = False,
    ) -> int:
        with self._lock, self._connect() as conn:
            if is_group:
                v_low = (viewer_name or "").strip().lower()
                row = conn.execute(
                    """
                    SELECT COUNT(1) FROM memories
                    WHERE session_id = ?
                      AND ((lower(scope) IN ('group', 'session') AND trim(subject) = '')
                           OR (? != '' AND lower(trim(subject)) = ?))
                    """,
                    (session_id, v_low, v_low),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(1) FROM memories WHERE session_id = ?", (session_id,)).fetchone()
            return int(row[0]) if row else 0

    def clear_memories(self, session_id: str) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE session_id = ?", (session_id,))
            return cur.rowcount

    def touch_user_activity(self, session_id: str, *, is_group: bool = False, sender_name: str = "") -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_meta(session_id, is_group, sender_name, last_user_at, unreplied_proactive)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(session_id) DO UPDATE SET
                    is_group = excluded.is_group,
                    sender_name = CASE WHEN excluded.sender_name != '' THEN excluded.sender_name ELSE session_meta.sender_name END,
                    last_user_at = excluded.last_user_at,
                    unreplied_proactive = 0
                """,
                (session_id, 1 if is_group else 0, sender_name or "", now),
            )

    def record_proactive_sent(self, session_id: str, day_str: str) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT daily_date, daily_count FROM session_meta WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            prev_day = str(row["daily_date"]) if row else ""
            prev_cnt = int(row["daily_count"]) if row and prev_day == day_str else 0
            conn.execute(
                """
                INSERT INTO session_meta(session_id, last_proactive_at, unreplied_proactive, daily_date, daily_count)
                VALUES (?, ?, 1, ?, 1)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_proactive_at = excluded.last_proactive_at,
                    unreplied_proactive = session_meta.unreplied_proactive + 1,
                    daily_date = excluded.daily_date,
                    daily_count = ?
                """,
                (session_id, now, day_str, prev_cnt + 1),
            )

    def touch_proactive_timestamp(self, session_id: str, *, now_ts: float | None = None) -> None:
        """仅刷新 last_proactive_at 防止紧接着再触发空闲冒泡，不增加 unreplied_proactive 或 daily_count（余温回马枪专用）。"""
        now = now_ts if now_ts is not None else time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_meta(session_id, last_proactive_at)
                VALUES (?, ?)
                ON CONFLICT(session_id) DO UPDATE SET last_proactive_at = excluded.last_proactive_at
                """,
                (session_id, now),
            )

    def list_sessions_meta(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM session_meta").fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _affinity_label(affinity: int) -> str:
        if affinity >= 80:
            return "极度偏爱/嘴硬心软"
        if affinity >= 65:
            return "熟络信任/关系很铁"
        if affinity >= 45:
            return "普通熟人/轻松拌嘴"
        if affinity >= 25:
            return "略带嫌弃/有点冷淡"
        return "拉黑边缘/懒得搭理"

    @staticmethod
    def _parse_tags(raw: object) -> list[str]:
        if isinstance(raw, list):
            return [str(x).strip()[:12] for x in raw if str(x).strip()][:5]
        if isinstance(raw, str) and raw.strip():
            try:
                arr = json.loads(raw)
                if isinstance(arr, list):
                    return [str(x).strip()[:12] for x in arr if str(x).strip()][:5]
            except Exception:
                pass
        return []

    def get_relationship_state(
        self, session_id: str, subject: str, *, now_ts: float | None = None
    ) -> dict[str, Any]:
        subj = (subject or session_id or "对方").strip()
        now = now_ts if now_ts is not None else time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM relationship_state WHERE session_id = ? AND subject = ?",
                (session_id, subj),
            ).fetchone()
        if not row:
            return {
                "subject": subj,
                "affinity": 55,
                "anger": 0.0,
                "mood": "neutral",
                "last_event": "",
                "label": self._affinity_label(55),
                "ai_profile": "",
                "ai_tags": [],
                "ai_updated_at": 0.0,
                "mood_intensity": 0.0,
                "mood_updated_at": 0.0,
                "user_mood": "neutral",
                "user_mood_until": 0.0,
                "bond_lore": "",
                "total_turns": 0,
                "first_met_at": 0.0,
                "style_mirror": "",
            }
        elapsed_h = max(0.0, (now - float(row["updated_at"] or now)) / 3600.0)
        decayed_anger = max(0.0, round(float(row["anger"] or 0.0) - elapsed_h * 2.0, 2))
        aff = int(row["affinity"] or 55)
        mood = str(row["mood"] or "neutral")
        if decayed_anger <= 0.5 and mood == "angry":
            mood = "neutral"
        rk = set(row.keys())
        return {
            "subject": subj,
            "affinity": aff,
            "anger": decayed_anger,
            "mood": mood,
            "last_event": str(row["last_event"] or ""),
            "label": self._affinity_label(aff),
            "ai_profile": str(row["ai_profile"] or "").strip(),
            "ai_tags": self._parse_tags(row["ai_tags"]),
            "ai_updated_at": float(row["ai_updated_at"] or 0.0),
            "mood_intensity": float(row["mood_intensity"] or 0.0) if "mood_intensity" in rk else 0.0,
            "mood_updated_at": float(row["mood_updated_at"] or 0.0) if "mood_updated_at" in rk else 0.0,
            "user_mood": str(row["user_mood"] or "neutral") if "user_mood" in rk else "neutral",
            "user_mood_until": float(row["user_mood_until"] or 0.0) if "user_mood_until" in rk else 0.0,
            "bond_lore": str(row["bond_lore"] or "").strip() if "bond_lore" in rk else "",
            "total_turns": int(row["total_turns"] or 0) if "total_turns" in rk else 0,
            "first_met_at": float(row["first_met_at"] or 0.0) if "first_met_at" in rk else 0.0,
            "style_mirror": str(row["style_mirror"] or "").strip() if "style_mirror" in rk else "",
        }

    def update_soul_state(
        self,
        session_id: str,
        subject: str,
        *,
        mood: str | None = None,
        mood_intensity: float | None = None,
        user_mood: str | None = None,
        user_mood_until: float | None = None,
        bond_lore: str | None = None,
        style_mirror: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        """持久化双向情绪余韵、对方情绪关怀窗口、双方专属默契 bond_lore 与风格镜像 style_mirror。"""
        sid = (session_id or "").strip()
        subj = (subject or sid or "对方").strip()
        if not sid:
            return
        now = now_ts if now_ts is not None else time.time()
        cur = self.get_relationship_state(sid, subj, now_ts=now)
        new_mood = (mood or cur["mood"]).strip() or "neutral"
        new_int = max(0.0, min(10.0, float(cur["mood_intensity"] if mood_intensity is None else mood_intensity)))
        new_m_ts = now if (mood is not None or mood_intensity is not None) else float(cur["mood_updated_at"] or 0.0)
        new_um = (user_mood if user_mood is not None else cur["user_mood"]).strip() or "neutral"
        new_um_until = float(cur["user_mood_until"] if user_mood_until is None else user_mood_until)
        new_lore = cur["bond_lore"]
        if bond_lore is not None:
            cand_lore = str(bond_lore).strip()[:120]
            if cand_lore == "" or is_safe_opinion_evolution(cand_lore):
                new_lore = cand_lore
        new_mirror = cur["style_mirror"]
        if style_mirror is not None:
            cand_m = str(style_mirror).strip()[:90]
            if cand_m == "" or is_safe_opinion_evolution(cand_m):
                new_mirror = cand_m
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relationship_state(
                    session_id, subject, affinity, anger, mood, last_event, updated_at,
                    mood_intensity, mood_updated_at, user_mood, user_mood_until, bond_lore, style_mirror
                )
                VALUES (?, ?, 55, 0.0, ?, '', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, subject) DO UPDATE SET
                    mood = excluded.mood,
                    mood_intensity = excluded.mood_intensity,
                    mood_updated_at = excluded.mood_updated_at,
                    user_mood = excluded.user_mood,
                    user_mood_until = excluded.user_mood_until,
                    bond_lore = excluded.bond_lore,
                    style_mirror = excluded.style_mirror
                """,
                (sid, subj, new_mood, now, new_int, new_m_ts, new_um, new_um_until, new_lore, new_mirror),
            )

    def update_relationship_state(
        self,
        session_id: str,
        subject: str,
        *,
        user_text: str,
        reply_mood: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        subj = (subject or session_id or "对方").strip()
        now = now_ts if now_ts is not None else time.time()
        day_str = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        st = self.get_relationship_state(session_id, subj, now_ts=now)
        aff = int(st["affinity"])
        anger = float(st["anger"])
        mood = str(st["mood"])
        last_event = str(st["last_event"])

        with self._lock, self._connect() as conn:
            grow = conn.execute(
                "SELECT chat_gain_date, chat_gain_today FROM relationship_state WHERE session_id = ? AND subject = ?",
                (session_id, subj),
            ).fetchone()
            prev_day = str(grow["chat_gain_date"] or "") if grow else ""
            gain_today = int(grow["chat_gain_today"] or 0) if (grow and prev_day == day_str) else 0

            sentiment = classify_user_sentiment(user_text)
            if sentiment == "insult":
                anger = min(10.0, anger + 3.5)
                aff = max(0, aff - 3)
                mood = "angry"
                last_event = f"刚被挑衅/骂了（{user_text.strip()[:24]}）"
            elif sentiment == "praise":
                anger = max(0.0, anger - 3.5)
                if gain_today < 6:
                    delta = min(3, 6 - gain_today)
                    aff = min(100, aff + delta)
                    gain_today += delta
                mood = "shy" if aff >= 65 else "happy"
                last_event = "对方刚才哄了你或夸了你"
            else:
                anger = max(0.0, anger - 1.0)
                if len((user_text or "").strip()) >= 4 and gain_today < 3:
                    aff = min(100, aff + 1)
                    gain_today += 1
                if reply_mood in {"happy", "shy", "tender", "cold", "sad"}:
                    mood = reply_mood
                elif anger <= 0.5:
                    mood = "neutral"
            if reply_mood == "angry" and sentiment != "praise":
                anger = min(10.0, anger + 1.0)
                mood = "angry"
            elif reply_mood in {"shy", "tender", "happy"}:
                anger = max(0.0, anger - 1.0)

            conn.execute(
                """
                INSERT INTO relationship_state(
                    session_id, subject, affinity, anger, mood, last_event, updated_at,
                    chat_gain_date, chat_gain_today, total_turns, first_met_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(session_id, subject) DO UPDATE SET
                    affinity = excluded.affinity,
                    anger = excluded.anger,
                    mood = excluded.mood,
                    last_event = excluded.last_event,
                    updated_at = excluded.updated_at,
                    chat_gain_date = excluded.chat_gain_date,
                    chat_gain_today = excluded.chat_gain_today,
                    total_turns = relationship_state.total_turns + 1,
                    first_met_at = CASE WHEN relationship_state.first_met_at > 0 THEN relationship_state.first_met_at ELSE excluded.first_met_at END
                """,
                (session_id, subj, aff, round(anger, 2), mood, last_event, now, day_str, gain_today, now),
            )
        return self.get_relationship_state(session_id, subj, now_ts=now)

    def list_all_relationships(self, *, now_ts: float | None = None, limit: int = 80) -> list[dict[str, Any]]:
        """列出所有会话中记录过的用户好感度、实时衰减后怒气值、互动轮次与 AI 自动印象档案。"""
        now = now_ts if now_ts is not None else time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id, subject, affinity, anger, mood, last_event, updated_at, "
                "ai_profile, ai_tags, ai_updated_at, total_turns, first_met_at, bond_lore, style_mirror "
                "FROM relationship_state ORDER BY affinity DESC, updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            upd = float(row["updated_at"] or now)
            elapsed_h = max(0.0, (now - upd) / 3600.0)
            decayed_anger = max(0.0, round(float(row["anger"] or 0.0) - elapsed_h * 2.0, 2))
            aff = int(row["affinity"] or 55)
            mood = str(row["mood"] or "neutral")
            if decayed_anger <= 0.5 and mood == "angry":
                mood = "neutral"
            rk = set(row.keys())
            out.append({
                "session_id": str(row["session_id"] or ""),
                "subject": str(row["subject"] or ""),
                "affinity": aff,
                "anger": decayed_anger,
                "mood": mood,
                "last_event": str(row["last_event"] or ""),
                "label": self._affinity_label(aff),
                "updated_at": upd,
                "ai_profile": str(row["ai_profile"] or "").strip(),
                "ai_tags": self._parse_tags(row["ai_tags"]),
                "ai_updated_at": float(row["ai_updated_at"] or 0.0),
                "total_turns": int(row["total_turns"] or 0) if "total_turns" in rk else 0,
                "first_met_at": float(row["first_met_at"] or 0.0) if "first_met_at" in rk else 0.0,
                "bond_lore": str(row["bond_lore"] or "").strip() if "bond_lore" in rk else "",
                "style_mirror": str(row["style_mirror"] or "").strip() if "style_mirror" in rk else "",
            })
        return out

    def upsert_user_ai_profile(
        self,
        session_id: str,
        subject: str,
        profile: str,
        *,
        tags: list[str] | None = None,
        now_ts: float | None = None,
    ) -> bool:
        """写入或更新氢基米根据真实聊天自动生成的单人专属印象档案。"""
        sid = (session_id or "").strip()
        subj = (subject or sid).strip()
        prof = (profile or "").strip()[:180]
        if not sid or not subj or not prof:
            return False
        clean_tags: list[str] = []
        for t in tags or []:
            s = str(t or "").strip().lstrip("#")[:10]
            if s and s not in clean_tags:
                clean_tags.append(s)
            if len(clean_tags) >= 4:
                break
        now = now_ts if now_ts is not None else time.time()
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relationship_state(
                    session_id, subject, affinity, anger, mood, last_event, updated_at,
                    ai_profile, ai_tags, ai_updated_at
                )
                VALUES (?, ?, 55, 0.0, 'neutral', '', ?, ?, ?, ?)
                ON CONFLICT(session_id, subject) DO UPDATE SET
                    ai_profile = excluded.ai_profile,
                    ai_tags = excluded.ai_tags,
                    ai_updated_at = excluded.ai_updated_at
                """,
                (sid, subj, now, prof, tags_json, now),
            )
        return True

    def clear_user_ai_profile(self, session_id: str, subject: str) -> bool:
        sid = (session_id or "").strip()
        subj = (subject or sid).strip()
        if not sid or not subj:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE relationship_state SET ai_profile = '', ai_tags = '[]', ai_updated_at = 0 "
                "WHERE session_id = ? AND subject = ?",
                (sid, subj),
            )
            return cur.rowcount > 0

    def list_relationship_sessions(self) -> list[tuple[str, bool]]:
        """返回所有出现过互动记录的会话列表 (session_id, is_group)。"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT r.session_id,
                       COALESCE(s.is_group, MAX(CASE WHEN r.session_id != r.subject THEN 1 ELSE 0 END)) AS is_grp
                FROM relationship_state r
                LEFT JOIN session_meta s ON r.session_id = s.session_id
                GROUP BY r.session_id
                ORDER BY MAX(r.updated_at) DESC
                LIMIT 20
                """
            ).fetchall()
        return [(str(r["session_id"]), bool(r["is_grp"])) for r in rows if str(r["session_id"] or "").strip()]

    def set_relationship_affinity(
        self,
        session_id: str,
        subject: str,
        affinity: int,
        *,
        anger: float | None = None,
        last_event: str = "控制台手动调整",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """手动设置指定用户的好感度（0~100）与可选怒气值，供控制台实时微调或清零。"""
        sid = (session_id or "").strip()
        subj = (subject or sid or "对方").strip()
        now = now_ts if now_ts is not None else time.time()
        aff = max(0, min(100, int(affinity)))
        cur = self.get_relationship_state(sid, subj, now_ts=now)
        ang = max(0.0, min(10.0, round(float(cur["anger"] if anger is None else anger), 2)))
        mood = "angry" if ang >= 2.5 else ("happy" if aff >= 75 else "neutral")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relationship_state(session_id, subject, affinity, anger, mood, last_event, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, subject) DO UPDATE SET
                    affinity = excluded.affinity,
                    anger = excluded.anger,
                    mood = excluded.mood,
                    last_event = excluded.last_event,
                    updated_at = excluded.updated_at
                """,
                (sid, subj, aff, ang, mood, last_event, now),
            )
        return self.get_relationship_state(sid, subj, now_ts=now)

    def format_relationship_hint(self, session_id: str, subject: str) -> str:
        st = self.get_relationship_state(session_id, subject)
        lines: list[str] = []
        if st["anger"] >= 2.5:
            lines.append(
                f"对「{st['subject']}」当前情绪：好感度 {st['affinity']}/100（{st['label']}），"
                f"余怒未消（怒气 {st['anger']:.1f}/10，{st['last_event'] or '刚惹毛过你'}），"
                "接下来 1~2 轮保持带刺记仇，对方道歉哄你才顺毛。"
            )
        elif st["affinity"] >= 65 or st["affinity"] <= 35:
            lines.append(f"对「{st['subject']}」当前关系：好感度 {st['affinity']}/100（{st['label']}），自然体现出亲疏差别。")
        ai_prof = str(st.get("ai_profile") or "").strip()
        ai_tags = [str(t).strip() for t in (st.get("ai_tags") or []) if str(t).strip()]
        if ai_prof:
            tag_txt = f"（印象标签：{' / '.join(ai_tags[:4])}）" if ai_tags else ""
            lines.append(
                f"- 你（氢基米）平时和「{st['subject']}」聊下来形成的专属印象档案{tag_txt}：{ai_prof}"
                "（请据此保持只属于你和 ta 之间的独特聊天方式与熟人默契，不同人区别对待，绝不要念出档案原文）"
            )
        return "\n".join(lines)

    # ---- 定时提醒 ----
    def add_reminder(
        self, session_id: str, sender_name: str, is_group: bool, content: str, fire_at: float
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO reminders(session_id, sender_name, is_group, content, fire_at, created_at, fired)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (session_id, sender_name or "", 1 if is_group else 0, content.strip(), float(fire_at), time.time()),
            )
            return int(cur.lastrowid or 0)

    def list_reminders(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE session_id = ? AND fired = 0 ORDER BY fire_at ASC LIMIT 20",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_reminder(self, session_id: str, rem_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM reminders WHERE id = ? AND session_id = ? AND fired = 0",
                (int(rem_id), session_id),
            )
            return cur.rowcount > 0

    def pop_due_reminders(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE fired = 0 AND fire_at <= ? ORDER BY fire_at ASC LIMIT 10",
                (now,),
            ).fetchall()
            items = [dict(r) for r in rows]
            if items:
                ids = [(int(it["id"]),) for it in items]
                conn.executemany("UPDATE reminders SET fired = 1 WHERE id = ?", ids)
        return items

    # ---- 群聊吃瓜日志（只记录不刷屏，供 /summary 总结）----
    def add_group_log(self, session_id: str, sender_name: str, content: str, max_keep: int = 300) -> None:
        text = (content or "").strip()
        if not text:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO group_log(session_id, sender_name, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, sender_name or "群友", text[:240], time.time()),
            )
            conn.execute(
                """
                DELETE FROM group_log WHERE session_id = ? AND id NOT IN (
                    SELECT id FROM group_log WHERE session_id = ? ORDER BY id DESC LIMIT ?
                )
                """,
                (session_id, session_id, max_keep),
            )

    def get_group_log(self, session_id: str, limit: int = 60, since_ts: float = 0.0) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if since_ts > 0:
                rows = conn.execute(
                    "SELECT sender_name, content, created_at FROM group_log WHERE session_id = ? AND created_at >= ? ORDER BY id DESC LIMIT ?",
                    (session_id, since_ts, max(5, min(limit, 150))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT sender_name, content, created_at FROM group_log WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, max(5, min(limit, 150))),
                ).fetchall()
        rows.reverse()
        return [dict(r) for r in rows]

    # ---- 每日配额统计（用于生图限额）----
    def get_daily_quota_used(self, session_id: str, kind: str, day_str: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT used_count FROM daily_quota WHERE session_id = ? AND kind = ? AND day_str = ?",
                (session_id, kind, day_str),
            ).fetchone()
        return int(row["used_count"]) if row else 0

    def increment_daily_quota(self, session_id: str, kind: str, day_str: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_quota(session_id, kind, day_str, used_count) VALUES (?, ?, ?, 1)
                ON CONFLICT(session_id, kind, day_str) DO UPDATE SET used_count = used_count + 1
                """,
                (session_id, kind, day_str),
            )
            row = conn.execute(
                "SELECT used_count FROM daily_quota WHERE session_id = ? AND kind = ? AND day_str = ?",
                (session_id, kind, day_str),
            ).fetchone()
        return int(row["used_count"]) if row else 1

    # ---- 群友「黑历史入典」语录馆 (#2) ----
    def add_quote(self, session_id: str, author: str, quote: str, added_by: str = "") -> int:
        clean_q = (quote or "").strip()[:220]
        clean_a = (author or "神秘群友").strip()[:32]
        if not clean_q:
            return 0
        with self._lock, self._connect() as conn:
            dup = conn.execute(
                "SELECT id FROM hall_of_fame WHERE session_id = ? AND author = ? AND quote = ? LIMIT 1",
                (session_id, clean_a, clean_q),
            ).fetchone()
            if dup:
                return int(dup["id"])
            cur = conn.execute(
                "INSERT INTO hall_of_fame(session_id, author, quote, added_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, clean_a, clean_q, (added_by or "").strip()[:32], time.time()),
            )
            return int(cur.lastrowid or 0)

    def list_quotes(self, session_id: str, author: str = "", limit: int = 12) -> list[dict[str, Any]]:
        a = (author or "").strip()
        with self._lock, self._connect() as conn:
            if a:
                rows = conn.execute(
                    "SELECT * FROM hall_of_fame WHERE session_id = ? AND author LIKE ? ORDER BY id DESC LIMIT ?",
                    (session_id, f"%{a}%", max(1, min(limit, 50))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM hall_of_fame WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, max(1, min(limit, 50))),
                ).fetchall()
        return [dict(r) for r in rows]

    def pick_random_quote(self, session_id: str, author: str = "") -> dict[str, Any] | None:
        a = (author or "").strip()
        with self._lock, self._connect() as conn:
            if a:
                row = conn.execute(
                    "SELECT * FROM hall_of_fame WHERE session_id = ? AND author LIKE ? ORDER BY RANDOM() LIMIT 1",
                    (session_id, f"%{a}%"),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM hall_of_fame WHERE session_id = ? ORDER BY RANDOM() LIMIT 1",
                    (session_id,),
                ).fetchone()
        return dict(row) if row else None

    def delete_quote(self, session_id: str, quote_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM hall_of_fame WHERE session_id = ? AND id = ?",
                (session_id, quote_id),
            )
            return cur.rowcount > 0

    # ---- 群黑话 / 圈内梗词典 (#3) ----
    def upsert_slang(self, session_id: str, term: str, meaning: str) -> bool:
        t = (term or "").strip()[:24]
        m = (meaning or "").strip()[:120]
        if not t or not m:
            return False
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO slang_dict(session_id, term, meaning, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id, term) DO UPDATE SET meaning = excluded.meaning, updated_at = excluded.updated_at
                """,
                (session_id, t, m, time.time()),
            )
        return True

    def list_slang(self, session_id: str, limit: int = 30) -> list[dict[str, str]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT term, meaning FROM slang_dict WHERE session_id = ? ORDER BY updated_at DESC LIMIT ?",
                (session_id, max(1, min(limit, 80))),
            ).fetchall()
        return [{"term": str(r["term"]), "meaning": str(r["meaning"])} for r in rows]

    def delete_slang(self, session_id: str, term: str) -> bool:
        t = (term or "").strip()
        if not t:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM slang_dict WHERE session_id = ? AND lower(term) = lower(?)",
                (session_id, t),
            )
            return cur.rowcount > 0

    def format_slang_hint(self, session_id: str, text: str = "", limit: int = 12) -> str:
        items = self.list_slang(session_id, limit=40)
        if not items:
            return ""
        low = (text or "").lower()
        hit = [it for it in items if it["term"].lower() in low]
        rest = [it for it in items if it not in hit]
        picked = (hit + rest)[:limit]
        return "\n".join(f"- {it['term']}：{it['meaning']}" for it in picked)

    # ---- 话题/赛事订阅 + KV 持久化状态 + 群聊日报统计 (#2 / #5) ----
    def add_subscription(self, session_id: str, topic: str, check_hour: int = 18) -> bool:
        t = (topic or "").strip()[:60]
        if not t:
            return False
        h = max(0, min(23, int(check_hour)))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions(session_id, topic, check_hour, last_sent_date, created_at)
                VALUES (?, ?, ?, '', ?)
                ON CONFLICT(session_id, topic) DO UPDATE SET check_hour = excluded.check_hour
                """,
                (session_id, t, h, time.time()),
            )
        return True

    def list_subscriptions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if session_id is not None:
                rows = conn.execute(
                    "SELECT * FROM subscriptions WHERE session_id = ? ORDER BY id ASC",
                    (session_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM subscriptions ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def delete_subscription(self, session_id: str, topic_or_id: str) -> bool:
        arg = (topic_or_id or "").strip()
        if not arg:
            return False
        with self._lock, self._connect() as conn:
            if arg.isdigit():
                cur = conn.execute(
                    "DELETE FROM subscriptions WHERE session_id = ? AND id = ?",
                    (session_id, int(arg)),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM subscriptions WHERE session_id = ? AND lower(topic) LIKE lower(?)",
                    (session_id, f"%{arg}%"),
                )
            return cur.rowcount > 0

    def mark_subscription_sent(self, sub_id: int, day_str: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE subscriptions SET last_sent_date = ? WHERE id = ?", (day_str, sub_id))

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT v FROM kv_state WHERE k = ?", (key,)).fetchone()
        return str(row["v"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state(k, v, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at
                """,
                (key, str(value), time.time()),
            )

    def get_group_top_speakers(self, session_id: str, since_ts: float, limit: int = 3) -> list[tuple[str, int]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sender_name, COUNT(*) AS cnt FROM group_log
                WHERE session_id = ? AND created_at >= ?
                GROUP BY sender_name ORDER BY cnt DESC LIMIT ?
                """,
                (session_id, since_ts, max(1, min(limit, 10))),
            ).fetchall()
        return [(str(r["sender_name"]), int(r["cnt"])) for r in rows]

    def list_active_group_sessions(self, since_ts: float, min_msgs: int = 8) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_id, COUNT(*) AS cnt FROM group_log
                WHERE created_at >= ? GROUP BY session_id HAVING cnt >= ?
                """,
                (since_ts, max(1, min_msgs)),
            ).fetchall()
        return [str(r["session_id"]) for r in rows]

    def get_last_chat_activity_ts(self, session_id: str) -> float:
        """查询该会话最近一次真实发言时间戳（合并 group_log、messages 与 session_meta），用于避让热聊。"""
        sid = (session_id or "").strip()
        if not sid:
            return 0.0
        with self._lock, self._connect() as conn:
            r1 = conn.execute("SELECT MAX(created_at) FROM group_log WHERE session_id = ?", (sid,)).fetchone()
            r2 = conn.execute("SELECT MAX(created_at) FROM messages WHERE session_id = ?", (sid,)).fetchone()
            r3 = conn.execute("SELECT last_user_at FROM session_meta WHERE session_id = ?", (sid,)).fetchone()
        vals = [
            float(r1[0] or 0.0) if r1 else 0.0,
            float(r2[0] or 0.0) if r2 else 0.0,
            float(r3[0] or 0.0) if r3 else 0.0,
        ]
        return max(vals)

    def get_recent_followup_events(
        self,
        session_id: str,
        *,
        sender_name: str = "",
        is_group: bool = False,
        now_ts: float | None = None,
        min_age_hours: float = 12.0,
        max_age_days: float = 5.0,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """召回 12 小时~5 天内尚未跟进关心过的近期事件记忆（严格隔离私聊隐私，避免反复追问同一件事）。"""
        now = now_ts if now_ts is not None else time.time()
        lo_ts = now - max_age_days * 86400.0
        hi_ts = now - min_age_hours * 3600.0
        subj = (sender_name or "").strip()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, subject, scope, fact, importance, updated_at
                FROM memories
                WHERE session_id = ? AND category = 'event' AND updated_at BETWEEN ? AND ?
                ORDER BY importance DESC, updated_at DESC LIMIT 12
                """,
                (session_id, lo_ts, hi_ts),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                mid = int(r["id"])
                if conn.execute("SELECT 1 FROM kv_state WHERE k = ?", (f"event_followed:{mid}",)).fetchone():
                    continue
                r_subj = str(r["subject"] or "").strip()
                if is_group and subj and r_subj and r_subj != subj and str(r["scope"] or "") != "group":
                    continue
                out.append({
                    "id": mid,
                    "subject": r_subj,
                    "fact": str(r["fact"] or "").strip(),
                    "updated_at": float(r["updated_at"] or 0.0),
                    "date_str": datetime.datetime.fromtimestamp(float(r["updated_at"] or now)).strftime("%m-%d"),
                })
                if len(out) >= max(1, limit):
                    break
            return out

    def mark_event_followed(self, mem_id: int, *, now_ts: float | None = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        self.set_kv(f"event_followed:{int(mem_id)}", f"{ts:.0f}")


    @staticmethod
    def _bigram_similarity(a: str, b: str) -> float:
        _wa, ba = _extract_features(a or "")
        _wb, bb = _extract_features(b or "")
        if not ba or not bb:
            return 1.0 if (a or "").strip() == (b or "").strip() and (a or "").strip() else 0.0
        inter = len(ba & bb)
        union = len(ba | bb)
        return inter / float(union) if union else 0.0

    def upsert_episodic_memory(
        self,
        session_id: str,
        *,
        title: str,
        narrative: str,
        subject: str = "",
        scope: str = "session",
        date_str: str = "",
        user_emotion: str = "",
        bot_stance: str = "",
        importance: int = 3,
        max_per_session: int = 60,
        now_ts: float | None = None,
    ) -> int:
        """写入或合并情景回忆：同会话同日 2-gram 相似度 >= 0.65 合并更新，单会话上限 60 条自动淘汰低优旧条。"""
        sid = (session_id or "").strip()
        ttl = (title or "").strip()[:32]
        nar = (narrative or "").strip()[:220]
        if not sid or not ttl or not nar:
            return 0
        now = now_ts if now_ts is not None else time.time()
        dstr = (date_str or "").strip() or datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        imp = max(1, min(5, int(importance or 3)))
        sc = (scope or "session").strip().lower()
        if sc not in {"user", "group", "session"}:
            sc = "session"
        subj = (subject or "").strip()[:40]
        if sc == "user" and not subj:
            return 0
        subj_low = subj.lower()
        with self._lock, self._connect() as conn:
            same_day = conn.execute(
                """
                SELECT id, title, narrative, importance FROM episodic_memories
                WHERE session_id = ? AND date_str = ? AND lower(scope) = ? AND lower(trim(subject)) = ?
                """,
                (sid, dstr, sc, subj_low),
            ).fetchall()
            for r in same_day:
                sim = self._bigram_similarity(f"{ttl} {nar}", f"{r['title']} {r['narrative']}")
                if sim >= 0.65:
                    new_imp = max(imp, int(r["importance"] or 3))
                    conn.execute(
                        """
                        UPDATE episodic_memories
                        SET title = ?, narrative = ?,
                            user_emotion = CASE WHEN ? != '' THEN ? ELSE user_emotion END,
                            bot_stance = CASE WHEN ? != '' THEN ? ELSE bot_stance END,
                            importance = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (ttl, nar, user_emotion, user_emotion, bot_stance, bot_stance, new_imp, now, int(r["id"])),
                    )
                    return int(r["id"])
            cur = conn.execute(
                """
                INSERT INTO episodic_memories(
                    session_id, subject, scope, date_str, title, narrative,
                    user_emotion, bot_stance, importance, hit_count, created_at, updated_at, last_recalled_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0)
                """,
                (sid, subj, sc, dstr, ttl, nar, (user_emotion or "")[:40], (bot_stance or "")[:40], imp, now, now),
            )
            new_id = int(cur.lastrowid or 0)
            cap = max(5, int(max_per_session))
            cnt_row = conn.execute("SELECT COUNT(*) AS c FROM episodic_memories WHERE session_id = ?", (sid,)).fetchone()
            extra = int(cnt_row["c"] or 0) - cap if cnt_row else 0
            if extra > 0:
                conn.execute(
                    """
                    DELETE FROM episodic_memories WHERE id IN (
                        SELECT id FROM episodic_memories WHERE session_id = ?
                        ORDER BY importance ASC, hit_count ASC, updated_at ASC LIMIT ?
                    )
                    """,
                    (sid, extra),
                )
            return new_id

    def list_episodic_memories(
        self,
        session_id: str,
        limit: int = 5,
        *,
        viewer_name: str = "",
        is_group: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if is_group:
                v_low = (viewer_name or "").strip().lower()
                rows = conn.execute(
                    """
                    SELECT id, session_id, subject, scope, date_str, title, narrative,
                           user_emotion, bot_stance, importance, hit_count, updated_at
                    FROM episodic_memories
                    WHERE session_id = ?
                      AND (lower(scope) = 'group' OR (? != '' AND lower(trim(subject)) = ?))
                    ORDER BY updated_at DESC, id DESC LIMIT ?
                    """,
                    (session_id, v_low, v_low, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, session_id, subject, scope, date_str, title, narrative,
                           user_emotion, bot_stance, importance, hit_count, updated_at
                    FROM episodic_memories WHERE session_id = ?
                    ORDER BY updated_at DESC, id DESC LIMIT ?
                    """,
                    (session_id, max(1, int(limit))),
                ).fetchall()
        return [dict(r) for r in rows]

    def recall_episodic_memories(
        self,
        session_id: str,
        query: str,
        *,
        sender_name: str = "",
        is_group: bool = False,
        limit: int = 2,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """情景回忆双路精准召回：严格按群聊/私聊与发言人硬隔离，带主题强制匹配主题，纯追忆优先 30 分钟~21 天内高优经历。"""
        q = (query or "").strip()
        if not q:
            return []
        now = now_ts if now_ts is not None else time.time()
        subj = (sender_name or "").strip()
        subj_low = subj.lower()
        nostalgia_cues = ("还记得", "记得吗", "上次", "之前", "那次", "那天", "那回", "以前")
        has_nostalgia = any(c in q for c in nostalgia_cues)
        shell_words = (
            "还记得", "记得吗", "记得", "上次", "之前", "那次", "那天", "那回",
            "跟你说", "聊过", "那件事", "那个事", "那事", "以前", "吗", "嘛", "呀", "啊", "呢",
        )
        q_stripped = q
        for sw in shell_words:
            q_stripped = q_stripped.replace(sw, " ")
        q_topic_w, q_topic_b = _extract_features(q_stripped)
        has_topic_feats = bool(q_topic_w or q_topic_b)

        with self._lock, self._connect() as conn:
            raw_rows = list(
                conn.execute(
                    """
                    SELECT id, session_id, subject, scope, date_str, title, narrative,
                           user_emotion, bot_stance, importance, hit_count, updated_at
                    FROM episodic_memories WHERE session_id = ?
                    ORDER BY updated_at DESC, id DESC LIMIT 80
                    """,
                    (session_id,),
                ).fetchall()
            )
            rows: list[dict[str, Any]] = []
            if is_group:
                for r in raw_rows:
                    d = dict(r)
                    sc = str(d.get("scope") or "session").strip().lower()
                    r_subj = str(d.get("subject") or "").strip().lower()
                    if sc == "group":
                        d["display_prefix"] = "[本群共同经历]"
                        rows.append(d)
                    elif sc == "user" or r_subj:
                        if subj_low and r_subj == subj_low:
                            rows.append(d)
            else:
                rows.extend(dict(r) for r in raw_rows)
                if subj_low:
                    extra = conn.execute(
                        """
                        SELECT e.id, e.session_id, e.subject, e.scope, e.date_str, e.title, e.narrative,
                               e.user_emotion, e.bot_stance, e.importance, e.hit_count, e.updated_at
                        FROM episodic_memories e
                        JOIN session_meta s ON e.session_id = s.session_id
                        WHERE s.is_group = 1 AND e.session_id != ?
                          AND lower(trim(e.subject)) = ? AND e.scope IN ('user', 'group')
                        ORDER BY e.updated_at DESC LIMIT 15
                        """,
                        (session_id, subj_low),
                    ).fetchall()
                    rows.extend(dict(r) for r in extra)
            if not rows:
                return []

            scored: list[tuple[float, float, dict[str, Any]]] = []
            for r in rows:
                upd = float(r.get("updated_at") or 0.0)
                age_sec = max(0.0, now - upd)
                imp = int(r.get("importance") or 3)
                freq_boost = min(1.5, math.log1p(max(0, int(r.get("hit_count") or 0))) * 0.5)
                recency_w = math.exp(-(age_sec / 86400.0) / 14.0)
                if has_topic_feats:
                    blob = f"{r['title']} {r['narrative']} {r['user_emotion']}"
                    ew, eb = _extract_features(blob)
                    topic_sim = len(q_topic_w & ew) * 2.5 + len(q_topic_b & eb) * 1.5
                    if topic_sim <= 0.0:
                        continue
                    if not has_nostalgia and topic_sim < 2.5:
                        continue
                    score = (
                        topic_sim * 5.5
                        + (0.9 if has_nostalgia else 0.0)
                        + recency_w * 0.8
                        + imp * 0.30
                        + freq_boost * 0.35
                    )
                    scored.append((score, upd, r))
                elif has_nostalgia:
                    if age_sec > 21 * 86400.0:
                        continue
                    age_bonus = 2.0 if age_sec >= 1800.0 else 0.0
                    score = age_bonus + imp * 1.2 + recency_w * 0.8 + freq_boost * 0.35
                    scored.append((score, upd, r))
            if not scored:
                return []
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            picked: list[dict[str, Any]] = []
            max_pick = max(1, int(limit))
            for _, _, cand in scored:
                c_txt = f"{cand['title']} {cand['narrative']}"
                if any(
                    self._bigram_similarity(c_txt, f"{ex['title']} {ex['narrative']}") >= 0.60
                    for ex in picked
                ):
                    continue
                picked.append(cand)
                if len(picked) >= max_pick:
                    break
            for r in picked:
                conn.execute(
                    "UPDATE episodic_memories SET last_recalled_at = ?, hit_count = hit_count + 1 WHERE id = ?",
                    (now, int(r["id"])),
                )
            return picked

    def count_episodic_memories(self, session_id: str, subject: str = "", *, is_group: bool = False) -> int:
        """统计五阶关系弧线用的回忆数：群聊严格只算当前发言人个人回忆，最多折算 +1 条本群公共回忆。"""
        sid = (session_id or "").strip()
        subj = (subject or "").strip().lower()
        if not sid:
            return 0
        with self._lock, self._connect() as conn:
            if is_group or subj:
                if not subj:
                    return 0
                r_user = conn.execute(
                    "SELECT COUNT(*) AS c FROM episodic_memories WHERE session_id = ? AND lower(trim(subject)) = ?",
                    (sid, subj),
                ).fetchone()
                r_grp = conn.execute(
                    "SELECT COUNT(*) AS c FROM episodic_memories WHERE session_id = ? AND lower(scope) = 'group'",
                    (sid,),
                ).fetchone()
                personal = int(r_user["c"] or 0) if r_user else 0
                grp_bonus = 1 if (r_grp and int(r_grp["c"] or 0) > 0) else 0
                return personal + grp_bonus
            row = conn.execute("SELECT COUNT(*) AS c FROM episodic_memories WHERE session_id = ?", (sid,)).fetchone()
            return int(row["c"] or 0) if row else 0

    def count_session_history(self, session_id: str) -> int:
        """用于老数据平滑升级：统计会话已有历史消息与长期记忆条数。"""
        sid = (session_id or "").strip()
        if not sid:
            return 0
        with self._lock, self._connect() as conn:
            r1 = conn.execute("SELECT COUNT(*) AS c FROM messages WHERE session_id = ? AND role = 'user'", (sid,)).fetchone()
            r2 = conn.execute("SELECT COUNT(*) AS c FROM memories WHERE session_id = ?", (sid,)).fetchone()
            return int((r1["c"] or 0) if r1 else 0) + int((r2["c"] or 0) if r2 else 0) * 3

    def upsert_bot_opinion(
        self,
        topic: str,
        stance: str,
        *,
        formed_context: str = "",
        confidence: int = 3,
        max_items: int = 60,
        now_ts: float | None = None,
    ) -> int:
        """写入或合并氢基米的跨会话主观小看法（防洗脑过滤 + 2-gram >= 0.68 去重 + 上限 60 条）。"""
        top = (topic or "").strip()[:36]
        st = (stance or "").strip()[:140]
        if len(top) < 2 or len(st) < 4:
            return 0
        if not is_safe_opinion_evolution(f"{top} {st}"):
            return 0
        now = now_ts if now_ts is not None else time.time()
        conf = max(1, min(5, int(confidence or 3)))
        ctx = (formed_context or "").strip()[:120]
        top_low = top.lower()
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT id, topic, confidence FROM bot_opinions").fetchall()
            for r in rows:
                ex_top = str(r["topic"] or "")
                if ex_top.lower() == top_low or self._bigram_similarity(top, ex_top) >= 0.68:
                    new_conf = min(5, max(conf, int(r["confidence"] or 3) + 1))
                    conn.execute(
                        "UPDATE bot_opinions SET topic = ?, stance = ?, formed_context = CASE WHEN ? != '' THEN ? ELSE formed_context END, confidence = ?, updated_at = ? WHERE id = ?",
                        (top, st, ctx, ctx, new_conf, now, int(r["id"])),
                    )
                    return int(r["id"])
            cur = conn.execute(
                "INSERT INTO bot_opinions(topic, stance, formed_context, confidence, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (top, st, ctx, conf, now, now),
            )
            new_id = int(cur.lastrowid or 0)
            cap = max(10, int(max_items))
            cnt = conn.execute("SELECT COUNT(*) AS c FROM bot_opinions").fetchone()
            extra = int(cnt["c"] or 0) - cap if cnt else 0
            if extra > 0:
                conn.execute(
                    "DELETE FROM bot_opinions WHERE id IN (SELECT id FROM bot_opinions ORDER BY confidence ASC, updated_at ASC LIMIT ?)",
                    (extra,),
                )
            return new_id

    def recall_bot_opinions(self, query_text: str, *, limit: int = 2) -> list[dict[str, Any]]:
        """按主题关键词召回氢基米沉淀出的主观小看法（严格命中才召回，无关闲聊返回空）。"""
        q = (query_text or "").strip()
        if not q:
            return []
        qw, qb = _extract_features(q)
        if not qw and not qb:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, topic, stance, formed_context, confidence, updated_at FROM bot_opinions ORDER BY updated_at DESC LIMIT 80"
            ).fetchall()
        scored: list[tuple[float, float, dict[str, Any]]] = []
        q_low = q.lower()
        for r in rows:
            top = str(r["topic"] or "")
            st = str(r["stance"] or "")
            ew, eb = _extract_features(f"{top} {st}")
            rel = len(qw & ew) * 2.5 + len(qb & eb) * 1.5
            if top and top.lower() in q_low:
                rel += 4.0
            if rel < 2.5:
                continue
            score = rel + int(r["confidence"] or 3) * 0.4
            scored.append((score, float(r["updated_at"] or 0.0), dict(r)))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [d for _, _, d in scored[: max(1, int(limit))]]

    def list_bot_opinions(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, topic, stance, formed_context, confidence, created_at, updated_at "
                "FROM bot_opinions ORDER BY updated_at DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]
