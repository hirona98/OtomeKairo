from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _rel in (
    "connectors/tapo_c220/src",
    "connectors/microphone/src",
    "watchers/tapo_c220/src",
):
    _path = str(REPO_ROOT / _rel)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from otomekairo.http_server import OtomeKairoHttpServer  # noqa: E402
from otomekairo.llm.transport import DEFAULT_COMPLETION_TIMEOUT_SECONDS, generate_embeddings  # noqa: E402
from otomekairo.service.app import OtomeKairoService  # noqa: E402
from otomekairo.service.input.activity import ServiceInputActivityMixin  # noqa: E402
from otomekairo.store.file_store import FileStore  # noqa: E402
from otomekairo_microphone_connector import config as mic_config  # noqa: E402
from otomekairo_tapo_c220_connector.ptz import OnvifPtzController, PtzError  # noqa: E402
from otomekairo_tapo_c220_watcher.app import TapoC220Watcher  # noqa: E402


def test_microphone_config_rejects_nan_and_inf() -> None:
    with pytest.raises(mic_config.ConfigError):
        mic_config._positive_number(float("nan"), default=1.0, label="timeout")
    with pytest.raises(mic_config.ConfigError):
        mic_config._positive_number(float("inf"), default=1.0, label="timeout")


def test_tapo_ptz_resets_cached_client_after_move_failure() -> None:
    config = SimpleNamespace(
        host="127.0.0.1",
        onvif_port=2020,
        camera_username="u",
        camera_password="p",
        small_move_seconds=0.01,
        medium_move_seconds=0.02,
        operation_vectors={"move_left": (-1.0, 0.0)},
    )
    controller = OnvifPtzController(config)

    failing_ptz = Mock()
    failing_ptz.create_type.side_effect = lambda _name: SimpleNamespace()
    failing_ptz.ContinuousMove.side_effect = RuntimeError("camera rebooted")
    controller._camera = object()
    controller._media = object()
    controller._ptz = failing_ptz
    controller._profile_token = "profile-1"

    with pytest.raises(PtzError, match="ptz_move_failed"):
        controller.move(operation="move_left", amount="small")

    assert controller._camera is None
    assert controller._media is None
    assert controller._ptz is None
    assert controller._profile_token is None


def test_tapo_watcher_prune_snapshots_tolerates_concurrent_deletion(tmp_path) -> None:
    watcher = TapoC220Watcher.__new__(TapoC220Watcher)
    keep = tmp_path / "snapshot-002.jpg"
    vanished = tmp_path / "snapshot-001.jpg"
    keep.write_bytes(b"a")
    vanished.write_bytes(b"b")

    original_stat = Path.stat

    def flaky_stat(self: Path, *args, **kwargs):
        if self.name == "snapshot-001.jpg":
            raise FileNotFoundError("deleted concurrently")
        return original_stat(self, *args, **kwargs)

    with patch.object(Path, "stat", flaky_stat):
        watcher._prune_snapshots(tmp_path, max_count=10, max_age_hours=24.0)

    assert keep.exists()


def test_http_inspection_invalid_integer_query_returns_400(tmp_path) -> None:
    service = OtomeKairoService(tmp_path)
    token = service.acquire_console_access_token()["console_access_token"]
    server = OtomeKairoHttpServer(("127.0.0.1", 0), service)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path in (
            "/api/inspection/memory-snapshot?unit_limit=abc",
            "/api/inspection/visual-digests?limit=notanint",
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                headers={"Authorization": f"Bearer {token}"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=5)
            assert exc_info.value.code == 400
            body = json.loads(exc_info.value.read().decode("utf-8"))
            assert body["error"]["code"] == "invalid_query_parameter"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_litellm_embedding_passes_timeout() -> None:
    captured: list[dict] = []

    def fake_embedding(**kwargs):
        captured.append(kwargs)
        return {"data": [{"index": 0, "embedding": [0.1, 0.2]}]}

    with patch("otomekairo.llm.transport._load_litellm_embedding", return_value=fake_embedding):
        vectors = generate_embeddings(
            model_config={"model": "openai/text-embedding-3-small"},
            texts=["hello"],
            expected_dimension=2,
        )
        assert vectors == [[0.1, 0.2]]
        assert captured[-1]["timeout"] == DEFAULT_COMPLETION_TIMEOUT_SECONDS

        generate_embeddings(
            model_config={"model": "openai/text-embedding-3-small", "timeout_seconds": 12.5},
            texts=["hello"],
            expected_dimension=2,
        )
        assert captured[-1]["timeout"] == 12.5


def test_like_wildcards_are_escaped_in_event_and_visual_digest_search(tmp_path) -> None:
    store = FileStore(tmp_path)
    memory_set_id = store.read_state()["selected_memory_set_id"]
    store.append_events(
        events=[
            {
                "event_id": "event:1",
                "cycle_id": "cycle:1",
                "memory_set_id": memory_set_id,
                "kind": "conversation_input",
                "role": "person",
                "text": "進捗は100%です",
                "interaction_ref": "interaction:1",
                "speaker_ref": "person:1",
                "participant_refs": ["person:1"],
                "created_at": "2026-11-22T10:00:00+09:00",
            },
            {
                "event_id": "event:2",
                "cycle_id": "cycle:2",
                "memory_set_id": memory_set_id,
                "kind": "conversation_input",
                "role": "person",
                "text": "進捗は100点です",
                "interaction_ref": "interaction:1",
                "speaker_ref": "person:1",
                "participant_refs": ["person:1"],
                "created_at": "2026-11-22T10:01:00+09:00",
            },
        ]
    )
    matched = store.search_text_events_for_evidence(
        memory_set_id=memory_set_id,
        before_iso="2026-11-22T12:00:00+09:00",
        target_actor="person",
        target_person_ref="person:1",
        target_interaction_ref="interaction:1",
        query_terms=["100%"],
        limit=10,
    )
    assert [row["event_id"] for row in matched] == ["event:1"]

    store.upsert_daily_visual_digest(
        digest={
            "digest_id": "digest:1",
            "memory_set_id": memory_set_id,
            "local_date": "2026-11-20",
            "started_at": "2026-11-20T23:00:00+09:00",
            "finished_at": "2026-11-20T23:01:00+09:00",
            "result_status": "succeeded",
            "record_count": 1,
            "summary": "rate 100%%",
        },
        updated_records=[],
    )
    store.upsert_daily_visual_digest(
        digest={
            "digest_id": "digest:2",
            "memory_set_id": memory_set_id,
            "local_date": "2026-11-21",
            "started_at": "2026-11-21T23:00:00+09:00",
            "finished_at": "2026-11-21T23:01:00+09:00",
            "result_status": "succeeded",
            "record_count": 1,
            "summary": "plain text",
        },
        updated_records=[],
    )
    digests = store.list_daily_visual_digests(
        memory_set_id=memory_set_id,
        query_text="%%",
        limit=10,
    )
    assert [row["digest_id"] for row in digests] == ["digest:1"]


def test_activity_age_label_fails_explicitly_on_invalid_timestamp() -> None:
    class _ActivityHelper(ServiceInputActivityMixin):
        def _parse_iso(self, value: str):
            from datetime import datetime

            return datetime.fromisoformat(value)

    helper = _ActivityHelper()
    with pytest.raises(ValueError):
        helper._activity_age_label("not-a-timestamp", current_time="2026-11-22T12:00:00+09:00")
