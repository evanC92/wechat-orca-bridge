"""SQLite persistence for iLink sync cursor, dedup, context tokens, and Orca route sessions."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path


def _now_ms() -> int:
    return int(time.time() * 1000)


class StateStore:
    """Thread-safe SQLite store for bridge runtime state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_messages (
                    dedup_key TEXT PRIMARY KEY,
                    msg_id TEXT,
                    seq INTEGER,
                    from_user_id TEXT,
                    processed_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS context_tokens (
                    user_id TEXT PRIMARY KEY,
                    context_token TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS route_sessions (
                    route_name TEXT NOT NULL,
                    wechat_user_id TEXT NOT NULL,
                    orca_session_id TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (route_name, wechat_user_id)
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- kv_state --

    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_state WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else None

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _now_ms()),
            )
            self._conn.commit()

    def delete_kv(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
            self._conn.commit()

    # -- get_updates_buf cursor --

    def get_cursor(self) -> str:
        return self.get_kv("get_updates_buf") or ""

    def set_cursor(self, cursor: str) -> None:
        if cursor:
            self.set_kv("get_updates_buf", cursor)

    # -- -14 cooldown --

    def get_cooldown_until_ms(self) -> int:
        raw = self.get_kv("cooldown_until_ms")
        if not raw:
            return 0
        try:
            return int(raw)
        except ValueError:
            return 0

    def set_cooldown_until_ms(self, until_ms: int) -> None:
        self.set_kv("cooldown_until_ms", str(until_ms))

    def clear_cooldown(self) -> None:
        self.delete_kv("cooldown_until_ms")

    # -- message deduplication --

    def is_processed(self, dedup_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            return row is not None

    def mark_processed(
        self,
        dedup_key: str,
        msg_id: str | None = None,
        seq: int | None = None,
        from_user_id: str | None = None,
    ) -> bool:
        """Record message as processed. Returns True if newly recorded, False if already seen."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (dedup_key, msg_id, seq, from_user_id, processed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (dedup_key, msg_id, seq, from_user_id, _now_ms()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # -- context_tokens --

    def set_context_token(self, user_id: str, context_token: str) -> None:
        if not user_id or not context_token:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO context_tokens (user_id, context_token, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    context_token = excluded.context_token,
                    updated_at = excluded.updated_at
                """,
                (user_id, context_token, _now_ms()),
            )
            self._conn.commit()

    def get_context_token(self, user_id: str) -> tuple[str, int] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT context_token, updated_at FROM context_tokens WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return None
            return str(row["context_token"]), int(row["updated_at"])

    def list_context_tokens(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, context_token, updated_at FROM context_tokens ORDER BY updated_at DESC"
            ).fetchall()
            return [
                {
                    "user_id": str(r["user_id"]),
                    "context_token": str(r["context_token"]),
                    "updated_at": int(r["updated_at"]),
                }
                for r in rows
            ]

    # -- route_sessions --

    def get_route_session(self, route_name: str, wechat_user_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT orca_session_id FROM route_sessions
                WHERE route_name = ? AND wechat_user_id = ?
                """,
                (route_name, wechat_user_id),
            ).fetchone()
            return str(row["orca_session_id"]) if row else None

    def set_route_session(
        self,
        route_name: str,
        wechat_user_id: str,
        orca_session_id: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO route_sessions (route_name, wechat_user_id, orca_session_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(route_name, wechat_user_id) DO UPDATE SET
                    orca_session_id = excluded.orca_session_id,
                    updated_at = excluded.updated_at
                """,
                (route_name, wechat_user_id, orca_session_id, _now_ms()),
            )
            self._conn.commit()

    def clear_route_session(self, route_name: str, wechat_user_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM route_sessions WHERE route_name = ? AND wechat_user_id = ?",
                (route_name, wechat_user_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_route_sessions(self, wechat_user_id: str | None = None) -> list[dict[str, object]]:
        with self._lock:
            if wechat_user_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT route_name, wechat_user_id, orca_session_id, updated_at
                    FROM route_sessions
                    WHERE wechat_user_id = ?
                    ORDER BY route_name
                    """,
                    (wechat_user_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT route_name, wechat_user_id, orca_session_id, updated_at
                    FROM route_sessions
                    ORDER BY route_name, wechat_user_id
                    """
                ).fetchall()
            return [
                {
                    "route_name": str(r["route_name"]),
                    "wechat_user_id": str(r["wechat_user_id"]),
                    "orca_session_id": str(r["orca_session_id"]),
                    "updated_at": int(r["updated_at"]),
                }
                for r in rows
            ]
