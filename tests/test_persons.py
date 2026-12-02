from __future__ import annotations

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.interaction import InteractionContext, ParticipantContext
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.common import ServiceError
from otomekairo.store.config import CURRENT_CONFIG_DB_VERSION
from otomekairo.store.file_store import FileStore
from otomekairo.store.schema import CURRENT_MEMORY_DB_VERSION


class PersonsStoreAndMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.service = OtomeKairoService(root_dir=self.root)
        self.token = self.service.acquire_console_access_token()["console_access_token"]
        self.store: FileStore = self.service.store

    def tearDown(self) -> None:
        self.service.close_audio_runtime()
        self.temp_dir.cleanup()

    def test_initial_db_versions_and_initial_person_seed(self) -> None:
        with closing(sqlite3.connect(self.root / "config.db")) as conn, conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_CONFIG_DB_VERSION)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertNotIn("conversation_display_names", tables)
            self.assertNotIn("voice_speakers", tables)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(current_config)")}
            self.assertNotIn("selected_conversation_display_name_id", columns)

        with closing(sqlite3.connect(self.root / "memory.db")) as conn, conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_MEMORY_DB_VERSION)

        persons = self.service.list_persons(self.token)["persons"]
        self.assertEqual(len(persons), 1)
        self.assertEqual(persons[0]["person_ref"], "person:1")
        self.assertEqual(persons[0]["display_name"], "マスター")
        self.assertEqual(persons[0]["voice_registration"]["status"], "unregistered")
        self.assertEqual(persons[0]["direct_interaction_ref"], "interaction:direct:person:1")
        self.assertEqual(persons[0]["external_identities"], [])
        self.assertNotIn("embedding", persons[0])

    def test_list_order_prioritizes_voice_registered_then_direct_then_external(self) -> None:
        ext_person = self.store.resolve_or_create_external_person(
            source_kind="mcp",
            source_namespace="elyth",
            external_id="alice",
            display_name="アリス",
        )
        direct_second = self.service.create_person(self.token, {"display_name": "田中さん"})
        voice_target = self.service.create_person(self.token, {"display_name": "佐藤さん"})
        self.store.replace_person_voice_registration(
            person_ref=voice_target["person_ref"],
            embedding=[1.0] + [0.0] * 191,
            model_id="test-model",
        )

        ordered_refs = [item["person_ref"] for item in self.service.list_persons(self.token)["persons"]]
        self.assertEqual(
            ordered_refs,
            [
                voice_target["person_ref"],
                "person:1",
                direct_second["person_ref"],
                ext_person["person_ref"],
            ],
        )

    def test_duplicate_display_names_are_allowed_and_rename_syncs_entity_registry(self) -> None:
        first = self.service.create_person(self.token, {"display_name": "田中さん"})
        second = self.service.create_person(self.token, {"display_name": "田中さん"})
        self.assertNotEqual(first["person_ref"], second["person_ref"])

        memory_set_id = self.store.read_state()["selected_memory_set_id"]
        self.store.register_interaction_participants(
            memory_set_id=memory_set_id,
            participants=[{"person_ref": first["person_ref"], "display_name": "田中さん"}],
            observed_at="2026-11-29T10:00:00+09:00",
            evidence_event_ids=["event:100"],
        )

        updated = self.service.update_person(
            self.token,
            first["person_ref"],
            {"display_name": "田中課長"},
        )
        self.assertEqual(updated["display_name"], "田中課長")
        records = self.store.get_entity_registry_records(
            memory_set_id=memory_set_id,
            entity_refs=[first["person_ref"]],
        )
        self.assertEqual(records[0]["display_name"], "田中課長")

    def test_delete_guards_last_voice_registered_and_referenced_persons(self) -> None:
        with self.assertRaises(ServiceError) as last_exc:
            self.service.delete_person(self.token, "person:1")
        self.assertEqual(last_exc.exception.error_code, "person_last_remaining")

        second = self.service.create_person(self.token, {"display_name": "田中さん"})
        self.store.replace_person_voice_registration(
            person_ref=second["person_ref"],
            embedding=[1.0] + [0.0] * 191,
            model_id="test-model",
        )
        with self.assertRaises(ServiceError) as voice_exc:
            self.service.delete_person(self.token, second["person_ref"])
        self.assertEqual(voice_exc.exception.error_code, "person_voice_registered")

        self.service.unregister_person_voice(self.token, second["person_ref"])
        memory_set_id = self.store.read_state()["selected_memory_set_id"]
        self.store.register_interaction_participants(
            memory_set_id=memory_set_id,
            participants=[{"person_ref": second["person_ref"], "display_name": "田中さん"}],
            observed_at="2026-11-29T10:00:00+09:00",
            evidence_event_ids=[],
        )
        with self.assertRaises(ServiceError) as in_use_exc:
            self.service.delete_person(self.token, second["person_ref"])
        self.assertEqual(in_use_exc.exception.error_code, "person_in_use")

        unused = self.service.create_person(self.token, {"display_name": "一時"})
        deleted = self.service.delete_person(self.token, unused["person_ref"])
        self.assertEqual(deleted["person_ref"], unused["person_ref"])
        self.assertIsNone(self.store.get_person(unused["person_ref"]))

    def test_merge_rewrites_all_memory_tables_external_identities_and_voice_atomically(self) -> None:
        memory_set_id = self.store.read_state()["selected_memory_set_id"]
        target_ref = "person:1"
        source = self.store.resolve_or_create_external_person(
            source_kind="mcp",
            source_namespace="elyth",
            external_id="hiro",
            display_name="ひろ",
        )
        source_ref = source["person_ref"]
        self.store.replace_person_voice_registration(
            person_ref=source_ref,
            embedding=[0.5] + [0.0] * 191,
            model_id="eres2netv2-zh-cn-16k-v1",
        )

        # events（target と source の直接会話）
        t1 = "2026-11-29T09:00:00+09:00"
        t2 = "2026-11-29T09:05:00+09:00"
        self.store.append_events(
            events=[
                {
                    "event_id": self.store.allocate_id("event"),
                    "cycle_id": self.store.allocate_id("cycle"),
                    "memory_set_id": memory_set_id,
                    "kind": "conversation_input",
                    "role": "person",
                    "text": "マスターからの発言",
                    "interaction_ref": f"interaction:direct:{target_ref}",
                    "speaker_ref": target_ref,
                    "participant_refs": [target_ref],
                    "display_name": "マスター",
                    "created_at": t1,
                },
                {
                    "event_id": self.store.allocate_id("event"),
                    "cycle_id": self.store.allocate_id("cycle"),
                    "memory_set_id": memory_set_id,
                    "kind": "conversation_input",
                    "role": "person",
                    "text": "別登録からの発言",
                    "interaction_ref": f"interaction:direct:{source_ref}",
                    "speaker_ref": source_ref,
                    "participant_refs": [source_ref],
                    "display_name": "ひろ",
                    "created_at": t2,
                },
            ]
        )

        # episodes, memory_units, revisions, entity_registry, relation_index, episode_affects, affect_state
        unit_id = self.store.allocate_id("memory_unit")
        episode_id = self.store.allocate_id("episode")
        revision_id = self.store.allocate_id("revision")
        episode_affect_id = self.store.allocate_id("episode_affect")
        unit_record = {
            "memory_unit_id": unit_id,
            "memory_set_id": memory_set_id,
            "memory_type": "preference",
            "scope_type": "relationship",
            "scope_key": f"self|{source_ref}",
            "subject_ref": source_ref,
            "predicate": "likes",
            "object_ref_or_value": "food:spicy",
            "summary_text": "辛い料理が好き。",
            "status": "confirmed",
            "commitment_state": None,
            "confidence": 0.9,
            "salience": 0.8,
            "formed_at": t2,
            "last_confirmed_at": t2,
            "valid_from": None,
            "valid_to": None,
            "evidence_event_ids": [],
            "qualifiers": {
                "source_interaction_refs": [f"interaction:direct:{source_ref}"],
                "source_participant_refs": [source_ref],
            },
        }
        self.store.persist_turn_consolidation(
            episode={
                "episode_id": episode_id,
                "cycle_id": self.store.allocate_id("cycle"),
                "memory_set_id": memory_set_id,
                "episode_type": "conversation",
                "episode_series_id": None,
                "primary_scope_type": "entity",
                "primary_scope_key": source_ref,
                "summary_text": "辛い料理が好きだと話した。",
                "outcome_text": None,
                "open_loops": [],
                "salience": 0.7,
                "formed_at": t2,
                "linked_event_ids": [],
                "source_interaction_refs": [f"interaction:direct:{source_ref}"],
                "source_participant_refs": [source_ref],
            },
            memory_actions=[
                {
                    "revision_id": revision_id,
                    "memory_unit_id": unit_id,
                    "memory_set_id": memory_set_id,
                    "occurred_at": t2,
                    "operation": "create",
                    "related_memory_unit_ids": [],
                    "before_snapshot": None,
                    "after_snapshot": unit_record,
                    "reason": "test",
                    "evidence_event_ids": [],
                    "memory_unit": unit_record,
                }
            ],
            episode_affects=[
                {
                    "episode_affect_id": episode_affect_id,
                    "memory_set_id": memory_set_id,
                    "episode_id": episode_id,
                    "target_scope_type": "entity",
                    "target_scope_key": source_ref,
                    "affect_label": "warmth",
                    "intensity": 0.8,
                    "confidence": 0.9,
                    "observed_at": t2,
                    "created_at": t2,
                    "vad": {"v": 0.5, "a": 0.2, "d": 0.1},
                }
            ],
        )
        self.store.rebuild_relation_index(memory_set_id=memory_set_id, updated_at=t2)
        self.store.register_interaction_participants(
            memory_set_id=memory_set_id,
            participants=[{"person_ref": target_ref, "display_name": "マスター"}],
            observed_at=t1,
            evidence_event_ids=[],
        )

        # affect_state 衝突（target と source の両方に warmth あり）
        self.store.persist_affect_state_updates(
            affect_state_updates=[
                {
                    "affect_state_id": self.store.allocate_id("affect_state"),
                    "memory_set_id": memory_set_id,
                    "target_scope_type": "entity",
                    "target_scope_key": target_ref,
                    "affect_label": "warmth",
                    "intensity": 0.5,
                    "confidence": 0.6,
                    "support_count": 1,
                    "evidence_episode_ids": ["episode:10"],
                    "observed_at": t1,
                    "created_at": t1,
                    "updated_at": t1,
                },
                {
                    "affect_state_id": self.store.allocate_id("affect_state"),
                    "memory_set_id": memory_set_id,
                    "target_scope_type": "entity",
                    "target_scope_key": source_ref,
                    "affect_label": "warmth",
                    "intensity": 0.9,
                    "confidence": 0.85,
                    "support_count": 2,
                    "evidence_episode_ids": [episode_id],
                    "observed_at": t2,
                    "created_at": t2,
                    "updated_at": t2,
                },
            ]
        )

        # activity_states（両方に active あり -> 最新 1 件のみ active に収束）
        self.store.refresh_activity_state(
            memory_set_id=memory_set_id,
            actor_ref=target_ref,
            current_time=t1,
            activity_state={
                "activity_id": self.store.allocate_id("activity"),
                "memory_set_id": memory_set_id,
                "actor_ref": target_ref,
                "label": "working",
                "status": "active",
                "confidence": 0.8,
                "salience": 0.7,
                "started_at": t1,
                "updated_at": t1,
                "expires_at": "2026-11-29T12:00:00+09:00",
            },
        )
        self.store.refresh_activity_state(
            memory_set_id=memory_set_id,
            actor_ref=source_ref,
            current_time=t2,
            activity_state={
                "activity_id": self.store.allocate_id("activity"),
                "memory_set_id": memory_set_id,
                "actor_ref": source_ref,
                "label": "resting",
                "status": "active",
                "confidence": 0.9,
                "salience": 0.8,
                "started_at": t2,
                "updated_at": t2,
                "expires_at": "2026-11-29T12:00:00+09:00",
            },
        )

        # vector_index_entries
        self.store.upsert_vector_index_entries(
            entries=[
                {
                    "memory_set_id": memory_set_id,
                    "source_kind": "memory_unit",
                    "source_id": unit_id,
                    "source_text": "辛い料理が好き。",
                    "scope_type": "relationship",
                    "scope_key": f"self|{source_ref}",
                    "source_type": "preference",
                    "status": "confirmed",
                    "salience": 0.8,
                    "has_open_loops": False,
                    "updated_at": t2,
                    "text_hash": "hash-1",
                    "embedding": [0.1, 0.2, 0.3],
                }
            ],
            embedding_dimension=3,
        )

        # マージ実行
        merged = self.service.merge_persons(
            self.token,
            {
                "source_person_ref": source_ref,
                "target_person_ref": target_ref,
            },
        )
        self.assertEqual(merged["merged_from_person_ref"], source_ref)
        self.assertEqual(merged["person"]["person_ref"], target_ref)
        self.assertEqual(merged["person"]["voice_registration"]["status"], "registered")
        self.assertEqual(len(merged["person"]["external_identities"]), 1)
        self.assertEqual(merged["person"]["external_identities"][0]["external_id"], "hiro")
        self.assertIsNone(self.store.get_person(source_ref))

        # 直接会話履歴が 1 本に繋がる
        history = self.store.load_conversation_history(
            memory_set_id=memory_set_id,
            interaction_ref=f"interaction:direct:{target_ref}",
            limit=10,
        )
        self.assertEqual([item["message"] for item in history], ["マスターからの発言", "別登録からの発言"])

        # memory_units・relation_index・entity_registry・affect_state・activity_states・vector_index
        units = self.store.list_memory_units_by_id(
            memory_set_id=memory_set_id,
            memory_unit_ids=[unit_id],
        )
        self.assertEqual(units[0]["scope_key"], f"self|{target_ref}")
        self.assertEqual(units[0]["subject_ref"], target_ref)
        self.assertEqual(units[0]["qualifiers"]["source_participant_refs"], [target_ref])
        self.assertEqual(units[0]["qualifiers"]["source_interaction_refs"], [f"interaction:direct:{target_ref}"])
        self.assertEqual(units[0]["summary_text"], "辛い料理が好き。")

        edges = self.store.list_relation_index_records(memory_set_id=memory_set_id)
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["target_ref"], target_ref)

        affects = self.store.list_affect_states_for_context(memory_set_id=memory_set_id, limit=10)
        self.assertEqual(len(affects), 1)
        self.assertEqual(affects[0]["target_scope_key"], target_ref)
        self.assertEqual(affects[0]["support_count"], 3)

        with closing(sqlite3.connect(self.root / "memory.db")) as conn, conn:
            active_activities = conn.execute(
                "SELECT actor_ref, activity_label FROM activity_states WHERE status = 'active'"
            ).fetchall()
            self.assertEqual(active_activities, [(target_ref, "resting")])
            vec_scopes = conn.execute("SELECT scope_key FROM vector_index_entries").fetchall()
            self.assertEqual(vec_scopes, [(f"self|{target_ref}",)])

        # MCP 再観測で統合先 person:1 に解決される
        re_resolved = self.store.resolve_or_create_external_person(
            source_kind="mcp",
            source_namespace="elyth",
            external_id="hiro",
            display_name="ひろ（新表示名）",
        )
        self.assertEqual(re_resolved["person_ref"], target_ref)
        self.assertEqual(re_resolved["display_name"], "マスター")

    def test_merge_voice_conflict_and_busy_postprocess_job_guard(self) -> None:
        other = self.service.create_person(self.token, {"display_name": "別名"})
        self.store.replace_person_voice_registration(
            person_ref="person:1",
            embedding=[1.0] + [0.0] * 191,
            model_id="m1",
        )
        self.store.replace_person_voice_registration(
            person_ref=other["person_ref"],
            embedding=[0.0, 1.0] + [0.0] * 190,
            model_id="m2",
        )

        with self.assertRaises(ServiceError) as conflict_exc:
            self.service.merge_persons(
                self.token,
                {"source_person_ref": other["person_ref"], "target_person_ref": "person:1"},
            )
        self.assertEqual(conflict_exc.exception.error_code, "voice_registration_conflict")

        # 実行中ジョブがある間は拒否
        memory_set_id = self.store.read_state()["selected_memory_set_id"]
        self.store.upsert_memory_postprocess_job(
            job={
                "cycle_id": self.store.allocate_id("cycle"),
                "memory_set_id": memory_set_id,
                "queued_at": "2026-11-29T10:00:00+09:00",
                "started_at": "2026-11-29T10:00:01+09:00",
                "finished_at": None,
                "result_status": "running",
            }
        )
        with self.assertRaises(ServiceError) as busy_exc:
            self.service.merge_persons(
                self.token,
                {
                    "source_person_ref": other["person_ref"],
                    "target_person_ref": "person:1",
                    "voice_resolution": "keep_source",
                },
            )
        self.assertEqual(busy_exc.exception.error_code, "person_merge_busy")

        # ジョブ完了後に keep_source で統合成功
        with closing(sqlite3.connect(self.root / "memory.db")) as conn, conn:
            conn.execute("UPDATE memory_postprocess_jobs SET result_status = 'succeeded'")
        merged = self.service.merge_persons(
            self.token,
            {
                "source_person_ref": other["person_ref"],
                "target_person_ref": "person:1",
                "voice_resolution": "keep_source",
            },
        )
        self.assertEqual(merged["person"]["voice_registration"]["model_id"], "m2")

    def test_persons_survive_memory_set_clone_and_delete(self) -> None:
        second = self.service.create_person(self.token, {"display_name": "田中さん"})
        self.service.clone_memory_set(
            self.token,
            {
                "source_memory_set_id": "memory_set:default",
                "memory_set_id": "memory_set:cloned",
                "display_name": "Cloned",
            },
        )
        self.service.delete_memory_set(self.token, "memory_set:cloned")
        refs = [item["person_ref"] for item in self.service.list_persons(self.token)["persons"]]
        self.assertIn("person:1", refs)
        self.assertIn(second["person_ref"], refs)


class PersonsHttpBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = OtomeKairoService(root_dir=Path(self.temp_dir.name))
        self.token = self.service.acquire_console_access_token()["console_access_token"]
        self.server = OtomeKairoHttpServer(("127.0.0.1", 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.service.close_audio_runtime()
        self.temp_dir.cleanup()

    def _call(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        use_auth: bool = True,
    ) -> tuple[int, dict]:
        headers: dict[str, str] = {}
        if use_auth:
            headers["Authorization"] = f"Bearer {self.token}"
        encoded_body = None
        if body is not None:
            encoded_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request(method, path, body=encoded_body, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_persons_http_crud_merge_and_legacy_routes_removed(self) -> None:
        # 旧ルートは廃止されている
        legacy_status, _ = self._call("GET", "/api/config/conversation-display-names")
        self.assertEqual(legacy_status, 404)
        legacy_speakers_status, _ = self._call("GET", "/api/audio/speakers")
        self.assertEqual(legacy_speakers_status, 404)

        # Web UI 内部 API 経由で作成・一覧・名前変更・統合
        status, created = self._call("POST", "/ui/api/persons", {"display_name": "佐藤さん"}, use_auth=False)
        self.assertEqual(status, 201)
        person_ref = created["data"]["person_ref"]

        status, listed = self._call("GET", "/api/persons")
        self.assertEqual(status, 200)
        self.assertEqual(len(listed["data"]["persons"]), 2)

        status, renamed = self._call(
            "PUT",
            f"/api/persons/{quote(person_ref, safe='')}",
            {"display_name": "佐藤さん（修正）"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(renamed["data"]["display_name"], "佐藤さん（修正）")

        status, merged = self._call(
            "POST",
            "/ui/api/persons/merge",
            {"source_person_ref": person_ref, "target_person_ref": "person:1"},
            use_auth=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(merged["data"]["person"]["person_ref"], "person:1")

        status, after = self._call("GET", "/ui/api/persons", use_auth=False)
        self.assertEqual(status, 200)
        self.assertEqual([p["person_ref"] for p in after["data"]["persons"]], ["person:1"])

    def test_interaction_resolution_people_context_delete_and_voice_unregister_http(self) -> None:
        # 未知の person:<key> は自動登録され、既存人物は persons.display_name を正とする
        self.service.store.update_person_display_name(
            person_ref="person:1",
            display_name="ひろ",
        )
        context = InteractionContext(
            interaction_ref="interaction:direct:person:external_guest",
            speaker_ref="person:external_guest",
            participants=(
                ParticipantContext(person_ref="person:1", display_name="古い呼称"),
                ParticipantContext(person_ref="person:external_guest", display_name="ゲスト"),
            ),
        )
        resolved = self.service._resolve_interaction_persons(context)
        assert resolved is not None
        self.assertEqual(
            [(p.person_ref, p.display_name) for p in resolved.participants],
            [("person:1", "ひろ"), ("person:external_guest", "ゲスト")],
        )
        guest = self.service.store.get_person("person:external_guest")
        self.assertIsNotNone(guest)
        assert guest is not None
        self.assertEqual(guest["display_name"], "ゲスト")

        # people_context は persons の最新 display_name を返す
        self.service.store.update_person_display_name(
            person_ref="person:1",
            display_name="ひろさん",
        )
        people_context = self.service._build_people_context(
            state=self.service.store.read_state(),
            current_input=SimpleNamespace(interaction_context=resolved),
            structured_sources=[],
        )
        self.assertEqual(
            {item["person_ref"]: item["display_name"] for item in people_context},
            {"person:1": "ひろさん", "person:external_guest": "ゲスト"},
        )

        # 声紋登録 → 削除拒否 → 声紋解除 → 削除成功
        self.service.store.replace_person_voice_registration(
            person_ref="person:external_guest",
            embedding=[1.0] + [0.0] * 191,
            model_id="eres2netv2-zh-cn-16k-v1",
        )
        status, err = self._call(
            "DELETE",
            f"/api/persons/{quote('person:external_guest', safe='')}",
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "person_voice_registered")

        status, unregistered = self._call(
            "DELETE",
            f"/api/persons/{quote('person:external_guest', safe='')}/voice-registration",
        )
        self.assertEqual(status, 200)
        self.assertEqual(unregistered["data"]["voice_registration"]["status"], "unregistered")

        status, deleted = self._call(
            "DELETE",
            f"/api/persons/{quote('person:external_guest', safe='')}",
        )
        self.assertEqual(status, 200)
        self.assertEqual(deleted["data"]["person_ref"], "person:external_guest")

        # 最後の 1 件の削除拒否 & 同一人物の統合拒否
        status, last_err = self._call("DELETE", f"/api/persons/{quote('person:1', safe='')}")
        self.assertEqual(status, 409)
        self.assertEqual(last_err["error"]["code"], "person_last_remaining")

        status, merge_err = self._call(
            "POST",
            "/api/persons/merge",
            {"source_person_ref": "person:1", "target_person_ref": "person:1"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(merge_err["error"]["code"], "invalid_person_merge")
