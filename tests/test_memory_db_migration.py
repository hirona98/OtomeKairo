"""分離マイグレーション（v19 -> v20）専用テスト。

マイグレーション撤去時は `src/otomekairo/migrations/` と合わせてこのテストファイルを削除できる。
"""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from otomekairo.migrations.memory_db import migrate_memory_db_if_needed
from otomekairo.store.file_store import SQLiteMemoryStore
from otomekairo.store.schema import CURRENT_MEMORY_DB_VERSION


def _create_v19_memory_db(root_dir: Path) -> dict[str, str]:
    store = SQLiteMemoryStore(root_dir)
    cycle_id = store.allocate_id("cycle")
    event_id = store.allocate_id("event")
    episode_id = store.allocate_id("episode")
    memory_unit_id = store.allocate_id("memory_unit")
    created_at = "2026-12-10T21:31:22+09:00"

    store.persist_cycle_records(
        events=[
            {
                "event_id": event_id,
                "cycle_id": cycle_id,
                "memory_set_id": "memory_set:default",
                "kind": "conversation_input",
                "role": "person",
                "text": "おやすみ、またね。",
                "interaction_ref": "interaction:direct:person:1",
                "speaker_ref": "person:1",
                "participant_refs": ["person:1"],
                "created_at": created_at,
            }
        ],
        retrieval_run={
            "cycle_id": cycle_id,
            "selected_memory_set_id": "memory_set:default",
            "started_at": created_at,
            "finished_at": created_at,
            "result_status": "succeeded",
        },
        cycle_summary={
            "cycle_id": cycle_id,
            "server_id": "server:test",
            "trigger_kind": "user_message",
            "started_at": created_at,
            "finished_at": created_at,
            "selected_persona_id": "persona:default",
            "selected_memory_set_id": "memory_set:default",
            "selected_model_preset_id": "model_preset:default",
            "result_kind": "speech",
            "failed": False,
        },
        cycle_trace={
            "cycle_id": cycle_id,
            "cycle_summary": {
                "started_at": created_at,
                "selected_memory_set_id": "memory_set:default",
            },
        },
    )
    with store._memory_db() as conn:
        store._insert_episode(
            conn,
            {
                "episode_id": episode_id,
                "cycle_id": cycle_id,
                "memory_set_id": "memory_set:default",
                "episode_type": "conversation",
                "episode_series_id": None,
                "primary_scope_type": "entity",
                "primary_scope_key": "person:1",
                "summary_text": "挨拶を交わしてその日の会話を終えた。",
                "outcome_text": None,
                "open_loops": [],
                "salience": 0.7,
                "formed_at": created_at,
                "linked_event_ids": [event_id],
            },
        )
        store._upsert_memory_unit(
            conn,
            {
                "memory_unit_id": memory_unit_id,
                "memory_set_id": "memory_set:default",
                "memory_type": "preference",
                "scope_type": "entity",
                "scope_key": "person:1",
                "subject_ref": "person:1",
                "predicate": "likes",
                "object_ref_or_value": "tea",
                "summary_text": "マスターはお茶を好む。",
                "status": "confirmed",
                "commitment_state": None,
                "confidence": 0.9,
                "salience": 0.8,
                "formed_at": created_at,
                "last_confirmed_at": created_at,
                "valid_from": None,
                "valid_to": None,
                "evidence_event_ids": [event_id],
                "qualifiers": {},
            },
        )

    # v19 スキーマ状態へ戻す（runtime_sessions 未作成、user_version = 19）
    with closing(sqlite3.connect(root_dir / "memory.db")) as conn:
        with conn:
            conn.execute("DROP TABLE runtime_sessions")
            conn.execute("PRAGMA user_version = 19")
            last_seq = conn.execute(
                "SELECT last_value FROM internal_id_sequence WHERE id = 1"
            ).fetchone()[0]

    return {
        "cycle_id": cycle_id,
        "event_id": event_id,
        "episode_id": episode_id,
        "memory_unit_id": memory_unit_id,
        "last_seq": str(last_seq),
    }


def test_migrates_v19_memory_db_to_v20_preserving_all_existing_data(tmp_path: Path) -> None:
    seeded = _create_v19_memory_db(tmp_path)

    # 移行前は SQLiteMemoryStore が厳格に拒否する
    with pytest.raises(RuntimeError, match="Unsupported memory.db schema version: 19"):
        SQLiteMemoryStore(tmp_path)

    result = migrate_memory_db_if_needed(tmp_path)
    assert result == {
        "migrated": True,
        "from_version": 19,
        "to_version": CURRENT_MEMORY_DB_VERSION,
    }

    # 再実行は安全に no-op になる
    second = migrate_memory_db_if_needed(tmp_path)
    assert second == {
        "migrated": False,
        "from_version": CURRENT_MEMORY_DB_VERSION,
        "to_version": CURRENT_MEMORY_DB_VERSION,
    }

    # 移行後は SQLiteMemoryStore で正常に開け、既存データが一切失われていない
    store = SQLiteMemoryStore(tmp_path)
    with closing(sqlite3.connect(tmp_path / "memory.db")) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_MEMORY_DB_VERSION
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM memory_units").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM runtime_sessions").fetchone()[0] == 0
        seq_after = conn.execute("SELECT last_value FROM internal_id_sequence WHERE id = 1").fetchone()[0]
        assert seq_after == int(seeded["last_seq"])

    # 新設の runtime_sessions が共通連番で動作する
    session = store.start_runtime_session(started_at="2026-12-22T20:47:33+09:00")
    assert session["session_id"] == f"runtime_session:{int(seeded['last_seq']) + 1}"
    assert session["status"] == "active"


def test_migration_is_noop_when_memory_db_does_not_exist(tmp_path: Path) -> None:
    result = migrate_memory_db_if_needed(tmp_path)
    assert result == {
        "migrated": False,
        "from_version": None,
        "to_version": None,
    }
    assert not (tmp_path / "memory.db").exists()


def test_migration_leaves_unsupported_versions_untouched_for_store_rejection(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("PRAGMA user_version = 18")

    result = migrate_memory_db_if_needed(tmp_path)
    assert result == {
        "migrated": False,
        "from_version": 18,
        "to_version": 18,
    }
    with pytest.raises(RuntimeError, match="Unsupported memory.db schema version: 18"):
        SQLiteMemoryStore(tmp_path)


def test_migration_cli_migrates_v19_memory_db(tmp_path: Path) -> None:
    _create_v19_memory_db(tmp_path)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "otomekairo.migrations.memory_db",
            "--data-dir",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)
    assert payload == {
        "migrated": True,
        "from_version": 19,
        "to_version": CURRENT_MEMORY_DB_VERSION,
    }
    store = SQLiteMemoryStore(tmp_path)
    assert store.list_recent_runtime_sessions(limit=5) == []


def test_bind_failure_does_not_migrate_database(tmp_path):
    from runtime_server import launch_server

    root = tmp_path / "data"
    store = SQLiteMemoryStore(root)
    with closing(sqlite3.connect(store.memory_db_path)) as db:
        db.execute("DROP TABLE runtime_sessions")
        db.execute("PRAGMA user_version = 19")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            failed = launch_server(root, sock.getsockname()[1])
            assert failed.returncode == 2, failed.stderr
            assert db.execute("PRAGMA user_version").fetchone() == (19,)
            assert db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_sessions'").fetchone() is None
        success = launch_server(root, 0)
        assert success.returncode == 0, success.stderr
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert db.execute("SELECT status FROM runtime_sessions").fetchall() == [("ended",)]
