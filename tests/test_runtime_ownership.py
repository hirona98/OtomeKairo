from unittest.mock import patch

import pytest

from otomekairo.data_dir import lock_data_dir
from otomekairo.service.app import OtomeKairoService
from otomekairo.store.file_store import SQLiteMemoryStore
from runtime_server import launch_server


def test_data_dir_lock_rejects_second_process_and_releases_on_exit(tmp_path):
    root = tmp_path / "data"
    store = SQLiteMemoryStore(root)
    with lock_data_dir(root):
        store.start_runtime_session(started_at="2026-12-22T12:00:00+09:00")
        second = launch_server(root, 0)
        assert second.returncode != 0 and "data directory already in use" in second.stderr
        assert [s["status"] for s in store.list_recent_runtime_sessions()] == ["active"]

    restarted = launch_server(root, 0)
    assert restarted.returncode == 0, restarted.stderr
    sessions = store.list_recent_runtime_sessions()
    assert {s["status"] for s in sessions} == {"interrupted", "ended"}
    assert next(s for s in sessions if s["status"] == "ended")["end_reason"] == "stdin_eof"


@pytest.fixture
def running_service(tmp_path):
    service = OtomeKairoService(tmp_path)
    state = service.store.read_state()
    for preset in state["model_presets"].values():
        preset["model"] = "mock-test"
    for memory in state["memory_sets"].values():
        memory["embedding"].update(model="mock-embedding", embedding_dimension=3)
    service.store.write_state(state)
    service.begin_runtime_session()
    return service


def _conversation(service):
    token = service.acquire_console_access_token()["console_access_token"]
    return service.handle_conversation(token, {
        "message_id": "chat_message:test",
        "text": "こんにちは。",
        "interaction_context": {
            "interaction_ref": "interaction:direct:person:1",
            "speaker_ref": "person:1",
            "participants": [{"person_ref": "person:1", "display_name": "テスト"}],
        },
    })


def test_lost_session_rolls_back_entire_cycle(running_service):
    service = running_service
    service.store.start_runtime_session(started_at=service._now_iso())
    with pytest.raises(RuntimeError, match="Active runtime session not found"):
        _conversation(service)
    with service.store._memory_db_read() as db:
        for table in ("events", "cycle_summaries", "cycle_traces", "retrieval_runs"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_delivery_failure_does_not_commit_a_second_input(running_service):
    service = running_service
    with patch.object(service, "_attach_response_audio_delivery", side_effect=ValueError("delivery")):
        with pytest.raises(ValueError, match="delivery"):
            _conversation(service)
    with service.store._memory_db_read() as db:
        assert db.execute("SELECT failed FROM cycle_summaries").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM events WHERE kind='conversation_input'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM events WHERE kind='recall_hint_failure'").fetchone()[0] == 0
