from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .models import ChatMessage

_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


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

    def list_memory_entries(self, session_id: str, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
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
                    SELECT id, session_id, scope, subject, category, fact, importance, updated_at
                    FROM memories WHERE session_id = ? ORDER BY updated_at DESC, id DESC LIMIT 100
                    """,
                    (session_id,),
                ).fetchall()
            )
            # 私聊时允许单向参考群里学到的该对象公开画像，但群聊绝不读取任何私聊记忆！
            if not is_group and subj:
                extra = conn.execute(
                    """
                    SELECT m.id, m.session_id, m.scope, m.subject, m.category, m.fact, m.importance, m.updated_at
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

            q_words, q_bigrams = _extract_features(query or "")
            q_chars = {ch for ch in (query or "") if ch.strip()}
            scored: list[tuple[float, float, sqlite3.Row]] = []
            for r in rows:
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
                total = rel + imp * 0.45 + decay + subj_boost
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

    def delete_memory(self, session_id: str, selector: str) -> int:
        """按 1-based 序号或关键词删除单条/匹配记忆。"""
        sel = (selector or "").strip()
        if not sel:
            return 0
        entries = self.list_memory_entries(session_id, limit=50)
        with self._lock, self._connect() as conn:
            if sel.isdigit():
                idx = int(sel) - 1
                if 0 <= idx < len(entries):
                    cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(entries[idx]["id"]),))
                    return cur.rowcount
                return 0
            cur = conn.execute(
                "DELETE FROM memories WHERE session_id = ? AND (fact LIKE ? OR subject LIKE ?)",
                (session_id, f"%{sel}%", f"%{sel}%"),
            )
            return cur.rowcount

    def count_memories(self, session_id: str) -> int:
        with self._lock, self._connect() as conn:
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

    def list_sessions_meta(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM session_meta").fetchall()
        return [dict(r) for r in rows]
