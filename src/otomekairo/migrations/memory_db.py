"""memory.db のバージョン移行を既存モジュールから独立して扱う分離マイグレーション。

撤去手順:
1. `src/otomekairo/migrations/` と `tests/test_memory_db_migration.py` を削除する
2. `src/otomekairo/run.py` の import と `migrate_memory_db_if_needed(root_dir)` 呼び出しを削除する
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from otomekairo.data_dir import lock_data_dir


MEMORY_DB_FILE_NAME = "memory.db"
SOURCE_VERSION = 19
TARGET_VERSION = 20

_CREATE_RUNTIME_SESSIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS runtime_sessions (
    session_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'ended', 'interrupted')),
    CHECK (
        (status = 'ended' AND ended_at IS NOT NULL)
        OR
        (status IN ('active', 'interrupted') AND ended_at IS NULL)
    )
)
"""

_CREATE_RUNTIME_SESSIONS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_runtime_sessions_started_at
ON runtime_sessions(started_at)
"""


def migrate_memory_db_if_needed(root_dir: Path) -> dict[str, Any]:
    """`root_dir/memory.db` が v19 の場合だけ単一トランザクションで v20 へ移行する。

    - DB ファイル未作成・新規 (0)・現行 (20) は変更せず no-op を返す。
    - 対象外のバージョンは変更せず残し、後続の SQLiteMemoryStore による明示拒否に委ねる。
    """
    memory_db_path = Path(root_dir) / MEMORY_DB_FILE_NAME
    if not memory_db_path.exists():
        return {
            "migrated": False,
            "from_version": None,
            "to_version": None,
        }

    # executescript を使わず明示トランザクションで DDL と user_version 更新を原子的に行う。
    conn = sqlite3.connect(memory_db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version != SOURCE_VERSION:
                conn.execute("ROLLBACK")
                return {
                    "migrated": False,
                    "from_version": version,
                    "to_version": version,
                }
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'internal_id_sequence'"
            ).fetchone() is None:
                raise RuntimeError("Invalid v19 memory.db: internal_id_sequence table is missing.")
            conn.execute(_CREATE_RUNTIME_SESSIONS_TABLE_SQL)
            conn.execute(_CREATE_RUNTIME_SESSIONS_INDEX_SQL)
            conn.execute(f"PRAGMA user_version = {TARGET_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "migrated": True,
        "from_version": SOURCE_VERSION,
        "to_version": TARGET_VERSION,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate OtomeKairo memory.db from schema version 19 to 20.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        required=True,
        help="Path to OtomeKairo data directory containing memory.db.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    with lock_data_dir(args.data_dir):
        result = migrate_memory_db_if_needed(args.data_dir)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
