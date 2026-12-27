from __future__ import annotations

import sqlite3
from typing import Any

from otomekairo.memory.utils import parse_iso


def _row_to_runtime_session(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"],
        "started_at": row["started_at"],
        "last_seen_at": row["last_seen_at"],
        "ended_at": row["ended_at"],
        "end_reason": row["end_reason"],
        "status": row["status"],
    }


def _require_offset_timestamp(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty offset ISO timestamp.")
    parse_iso(value)
    return value


class StoreRuntimeSessionMixin:
    def start_runtime_session(self, *, started_at: str) -> dict[str, Any]:
        # 起動時に未終了のまま残った active 行を interrupted へ遷移させ、新規 active 行を作成する。
        timestamp = _require_offset_timestamp(started_at, "started_at")
        with self._memory_db() as conn:
            conn.execute(
                """
                UPDATE runtime_sessions
                SET status = 'interrupted'
                WHERE status = 'active'
                """
            )
            session_id = self._allocate_id(conn, "runtime_session")
            conn.execute(
                """
                INSERT INTO runtime_sessions (
                    session_id,
                    started_at,
                    last_seen_at,
                    ended_at,
                    end_reason,
                    status
                )
                VALUES (?, ?, ?, NULL, NULL, 'active')
                """,
                (session_id, timestamp, timestamp),
            )
            row = conn.execute(
                """
                SELECT session_id, started_at, last_seen_at, ended_at, end_reason, status
                FROM runtime_sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError(f"Failed to persist runtime session: {session_id}")
        return _row_to_runtime_session(row)

    def touch_runtime_session(self, *, session_id: str, seen_at: str) -> None:
        with self._memory_db() as conn:
            self._touch_runtime_session(conn, session_id=session_id, seen_at=seen_at)

    def _touch_runtime_session(
        self, conn: sqlite3.Connection, *, session_id: str, seen_at: str,
    ) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string.")
        timestamp = _require_offset_timestamp(seen_at, "seen_at")
        cursor = conn.execute(
            """
            UPDATE runtime_sessions
            SET last_seen_at = ?
            WHERE session_id = ? AND status = 'active'
            """,
            (timestamp, session_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Active runtime session not found: {session_id}")

    def end_runtime_session(
        self,
        *,
        session_id: str,
        ended_at: str,
        end_reason: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string.")
        timestamp = _require_offset_timestamp(ended_at, "ended_at")
        normalized_reason = (
            end_reason.strip()
            if isinstance(end_reason, str) and end_reason.strip()
            else None
        )
        with self._memory_db() as conn:
            cursor = conn.execute(
                """
                UPDATE runtime_sessions
                SET status = 'ended',
                    ended_at = ?,
                    last_seen_at = ?,
                    end_reason = ?
                WHERE session_id = ? AND status = 'active'
                """,
                (timestamp, timestamp, normalized_reason, session_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Active runtime session not found: {session_id}")
            row = conn.execute(
                """
                SELECT session_id, started_at, last_seen_at, ended_at, end_reason, status
                FROM runtime_sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError(f"Runtime session disappeared after update: {session_id}")
        return _row_to_runtime_session(row)

    def list_recent_runtime_sessions(self, *, limit: int = 5) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT session_id, started_at, last_seen_at, ended_at, end_reason, status
                FROM runtime_sessions
                ORDER BY started_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_row_to_runtime_session(row) for row in rows]
