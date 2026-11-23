import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.service.app import OtomeKairoService


class WebUiHttpBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = OtomeKairoService(root_dir=Path(self.temp_dir.name))
        self.server = OtomeKairoHttpServer(("127.0.0.1", 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.temp_dir.cleanup()

    def request(self, path: str) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def post_json(self, path: str, body: dict) -> tuple[int, dict]:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request(
                "POST",
                path,
                body=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            connection.close()

    def test_root_redirects_to_web_ui(self) -> None:
        status, headers, body = self.request("/")

        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/ui/")
        self.assertEqual(body, b"")

    def test_web_ui_assets_are_served_without_token(self) -> None:
        for path, content_type in (
            ("/ui/", "text/html"),
            ("/ui/favicon.ico", "image/x-icon"),
            ("/ui/app.js", "text/javascript"),
            ("/ui/audio-worklet.js", "text/javascript"),
            ("/ui/logs", "text/html"),
            ("/ui/logs.html", "text/html"),
            ("/ui/logs.js", "text/javascript"),
            ("/ui/cycles", "text/html"),
            ("/ui/cycles.html", "text/html"),
            ("/ui/cycles.js", "text/javascript"),
            ("/ui/styles.css", "text/css"),
        ):
            status, headers, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertIn(content_type, headers["Content-Type"])
            self.assertTrue(body)

    def test_web_ui_api_uses_server_token_without_browser_token(self) -> None:
        status, headers, body = self.request("/ui/api/status")
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertTrue(payload["ok"])

    def test_web_ui_current_state_resolves_affect_targets_by_reference(self) -> None:
        store = self.service.store
        memory_set_id = store.read_state()["selected_memory_set_id"]
        observed_at = "2026-11-23T18:00:00+09:00"
        known_ref = "person:console:console-00000000-0000-4000-8000-000000000001"
        unknown_ref = "person:console:console-00000000-0000-4000-8000-000000000002"
        store.register_interaction_participants(
            memory_set_id=memory_set_id,
            participants=[{"person_ref": known_ref, "display_name": "田中さん"}],
            observed_at=observed_at,
            evidence_event_ids=[],
        )
        store.update_entity_registry_from_turn(
            memory_set_id=memory_set_id,
            observed_at=observed_at,
            recall_hint={"mentioned_entities": [unknown_ref]},
        )
        store.persist_affect_state_updates(affect_state_updates=[
            {
                "affect_state_id": store.allocate_id("affect_state"),
                "memory_set_id": memory_set_id,
                "target_scope_type": "relationship",
                "target_scope_key": f"self|{ref}",
                "affect_label": "curiosity",
                "summary_text": f"self|{ref} の関係文脈に対する curiosity",
                "support_episode_count": 2,
                "intensity": 0.6,
                "confidence": 0.7,
                "observed_at": observed_at,
                "created_at": observed_at,
                "updated_at": observed_at,
            }
            for ref in (known_ref, unknown_ref)
        ])

        status, _, body = self.request("/ui/api/inspection/current-state")

        self.assertEqual(status, 200)
        states = {
            item["target_scope_key"]: item
            for item in json.loads(body)["data"]["current_state"]["affect_states"]
        }
        self.assertEqual(states[f"self|{known_ref}"]["target_display_name"], "田中さん")
        self.assertEqual(states[f"self|{known_ref}"]["support_episode_count"], 2)
        self.assertIsNone(states[f"self|{unknown_ref}"]["target_display_name"])

    def test_web_ui_environment_settings_round_trip(self) -> None:
        path = "/ui/api/config/environment/editor-state"
        status, _, body = self.request(path)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        definition = payload["data"]
        definition["image_max_age_seconds"] = 180
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request("PUT", path, body=json.dumps(definition),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"ok": True, "data": definition})
        finally:
            connection.close()
        status, _, body = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"], definition)

    def test_web_ui_manual_background_thinking_route(self) -> None:
        result = {"cycle_id": "cycle:test", "result_kind": "noop"}
        with patch.object(
            self.service,
            "trigger_background_thinking_once",
            return_value=result,
        ) as trigger:
            status, payload = self.post_json("/ui/api/background-thinking/run-once", {})
            self.assertEqual(status, 200)
            self.assertEqual(payload, {"ok": True, "data": result})
            trigger.assert_called_once_with(self.service.store.read_state()["console_access_token"])

            status, payload = self.post_json(
                "/ui/api/background-thinking/run-once",
                {"unexpected": True},
            )
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"]["code"], "unsupported_background_thinking_run_fields")
            trigger.assert_called_once()

    def test_web_ui_loads_last_thirty_messages_for_interaction(self) -> None:
        state = self.service.store.read_state()
        memory_set_id = state["selected_memory_set_id"]
        events = []
        for index in range(35):
            events.append({
                "event_id": f"event:history-{index}",
                "cycle_id": f"cycle:history-{index}",
                "memory_set_id": memory_set_id,
                "kind": "conversation_input" if index % 2 == 0 else "speech",
                "role": "person" if index % 2 == 0 else "assistant",
                "text": f"message-{index}",
                "interaction_ref": "interaction:web:test",
                "speaker_ref": "person:test" if index % 2 == 0 else "self",
                "participant_refs": ["person:test"],
                "created_at": f"2026-08-16T12:{index:02d}:00+09:00",
                "display_name": "利用者" if index % 2 == 0 else "おとめ",
            })
        self.service.store.append_events(events=events)

        status, _, body = self.request(
            "/ui/api/conversation/history?interaction_ref=interaction%3Aweb%3Atest"
        )
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(status, 200)
        messages = payload["data"]["messages"]
        self.assertEqual(len(messages), 30)
        self.assertEqual(messages[0]["message"], "message-5")
        self.assertEqual(messages[-1]["message"], "message-34")
        self.assertEqual(messages[-1]["display_name"], "利用者")

    def test_web_ui_reads_saved_avatar_speech_settings_without_browser_token(self) -> None:
        state = self.service.store.read_state()
        state["microphone_settings"]["vad_probability_threshold"] = 0.7
        state["microphone_settings"]["speaker_recognition_threshold"] = 0.75
        self.service.store.write_state(state)

        status, headers, body = self.request("/ui/api/config/avatar-speech")
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(
            payload["data"]["microphone_settings"]["vad_probability_threshold"],
            0.7,
        )
        self.assertEqual(
            payload["data"]["microphone_settings"]["speaker_recognition_threshold"],
            0.75,
        )

    def test_existing_api_still_requires_token(self) -> None:
        status, headers, body = self.request("/api/status")
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(status, 401)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "bootstrap_required")

    def test_web_ui_cycle_inspection_routes_without_browser_token(self) -> None:
        # 一覧は token をブラウザへ渡さず読める。
        status, headers, body = self.request("/ui/api/inspection/cycle-summaries?limit=5")
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertTrue(payload["ok"])
        self.assertIn("cycle_summaries", payload["data"])

        # 存在しない cycle は wire と同じ cycle_not_found。
        missing_status, _, missing_body = self.request(
            "/ui/api/inspection/cycles/cycle%3Amissing/cognitive-context"
        )
        missing_payload = json.loads(missing_body.decode("utf-8"))
        self.assertEqual(missing_status, 404)
        self.assertFalse(missing_payload["ok"])
        self.assertEqual(missing_payload["error"]["code"], "cycle_not_found")

        missing_trace_status, _, missing_trace_body = self.request(
            "/ui/api/inspection/cycles/cycle%3Amissing"
        )
        missing_trace_payload = json.loads(missing_trace_body.decode("utf-8"))
        self.assertEqual(missing_trace_status, 404)
        self.assertEqual(missing_trace_payload["error"]["code"], "cycle_not_found")


if __name__ == "__main__":
    unittest.main()
