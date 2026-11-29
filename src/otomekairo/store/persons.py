from __future__ import annotations

import json
import sqlite3
import struct
from typing import Any

from otomekairo.memory.utils import clamp_score, now_iso


PERSON_SINGLE_REF_KEYS = frozenset({
    "person_ref",
    "speaker_ref",
    "sender_ref",
    "actor_ref",
    "target_person_ref",
    "requested_by_person_ref",
    "subject_ref",
    "object_ref_or_value",
    "target_ref",
    "source_ref",
    "entity_ref",
})
PERSON_LIST_REF_KEYS = frozenset({
    "participant_refs",
    "recipient_person_refs",
    "response_target_refs",
    "source_participant_refs",
    "participant_person_refs",
    "observed_person_refs",
    "mentioned_entities",
})
INTERACTION_SINGLE_REF_KEYS = frozenset({
    "interaction_ref",
    "origin_interaction_ref",
})
INTERACTION_LIST_REF_KEYS = frozenset({
    "source_interaction_refs",
})
SCOPE_KEY_TYPE_PAIRS = (
    ("scope_key", "scope_type"),
    ("primary_scope_key", "primary_scope_type"),
    ("target_scope_key", "target_scope_type"),
)
PERSON_OBJECT_LIST_KEYS = frozenset({
    "participants",
    "observed_persons",
})


def direct_interaction_ref_for_person(person_ref: str) -> str:
    return f"interaction:direct:{person_ref}"


class StorePersonsMixin:
    def list_persons(
        self,
        *,
        registered_only: bool = False,
        include_embedding: bool = False,
    ) -> list[dict[str, Any]]:
        # 声紋登録済み -> 直接登録（外部識別子なし） -> 外部観測のみ、の各グループ内で作成順に並べる。
        query = """
            SELECT
                p.person_ref,
                p.display_name,
                p.voice_registration_status,
                p.voice_embedding,
                p.voice_model_id,
                p.voice_registered_at,
                p.created_at,
                p.updated_at
            FROM persons AS p
        """
        params: tuple[Any, ...] = ()
        if registered_only:
            query += "\nWHERE p.voice_registration_status = ?"
            params = ("registered",)
        query += """
            ORDER BY
                CASE
                    WHEN p.voice_registration_status = 'registered' THEN 0
                    WHEN NOT EXISTS (
                        SELECT 1
                        FROM person_external_identities AS pei
                        WHERE pei.person_ref = p.person_ref
                    ) THEN 1
                    ELSE 2
                END ASC,
                p.created_at ASC,
                p.person_ref ASC
        """
        with self._memory_db_read() as conn:
            rows = conn.execute(query, params).fetchall()
            identities_by_person = self._load_external_identities_map(
                conn,
                [row["person_ref"] for row in rows],
            )
        return [
            self._person_from_row(
                row,
                external_identities=identities_by_person.get(row["person_ref"], []),
                include_embedding=include_embedding,
            )
            for row in rows
        ]

    def get_person(
        self,
        person_ref: str,
        *,
        include_embedding: bool = False,
    ) -> dict[str, Any] | None:
        with self._memory_db_read() as conn:
            return self._get_person_in_conn(
                conn,
                person_ref,
                include_embedding=include_embedding,
            )

    def get_persons(
        self,
        person_refs: list[str],
        *,
        include_embedding: bool = False,
    ) -> dict[str, dict[str, Any]]:
        unique_refs = list(dict.fromkeys(
            ref.strip()
            for ref in person_refs
            if isinstance(ref, str) and ref.strip()
        ))
        if not unique_refs:
            return {}
        placeholders = ", ".join("?" for _ in unique_refs)
        with self._memory_db_read() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    person_ref,
                    display_name,
                    voice_registration_status,
                    voice_embedding,
                    voice_model_id,
                    voice_registered_at,
                    created_at,
                    updated_at
                FROM persons
                WHERE person_ref IN ({placeholders})
                """,
                tuple(unique_refs),
            ).fetchall()
            identities_by_person = self._load_external_identities_map(
                conn,
                [row["person_ref"] for row in rows],
            )
        return {
            row["person_ref"]: self._person_from_row(
                row,
                external_identities=identities_by_person.get(row["person_ref"], []),
                include_embedding=include_embedding,
            )
            for row in rows
        }

    def create_person(
        self,
        *,
        display_name: str,
        person_ref: str | None = None,
    ) -> dict[str, Any]:
        normalized_name = self._normalize_person_display_name(display_name)
        timestamp = now_iso()
        with self._memory_db() as conn:
            resolved_ref = (
                self._normalize_person_ref(person_ref)
                if person_ref is not None
                else self._allocate_id(conn, "person")
            )
            try:
                conn.execute(
                    """
                    INSERT INTO persons (
                        person_ref,
                        display_name,
                        voice_registration_status,
                        voice_embedding,
                        voice_model_id,
                        voice_registered_at,
                        created_at,
                        updated_at
                    )
                    VALUES (?, ?, 'unregistered', NULL, NULL, NULL, ?, ?)
                    """,
                    (resolved_ref, normalized_name, timestamp, timestamp),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("duplicate_person_ref") from exc
            created = self._get_person_in_conn(conn, resolved_ref, include_embedding=False)
        if created is None:
            raise RuntimeError("person was not persisted.")
        return created

    def ensure_person(
        self,
        *,
        person_ref: str,
        display_name: str,
    ) -> dict[str, Any]:
        # 既登録人物は persons.display_name を正本として維持し、未登録参照だけ自動登録する。
        normalized_ref = self._normalize_person_ref(person_ref)
        normalized_name = self._normalize_person_display_name(display_name)
        timestamp = now_iso()
        with self._memory_db() as conn:
            existing = self._get_person_in_conn(conn, normalized_ref, include_embedding=False)
            if existing is not None:
                return existing
            conn.execute(
                """
                INSERT INTO persons (
                    person_ref,
                    display_name,
                    voice_registration_status,
                    voice_embedding,
                    voice_model_id,
                    voice_registered_at,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, 'unregistered', NULL, NULL, NULL, ?, ?)
                """,
                (normalized_ref, normalized_name, timestamp, timestamp),
            )
            created = self._get_person_in_conn(conn, normalized_ref, include_embedding=False)
        if created is None:
            raise RuntimeError("person was not persisted.")
        return created

    def resolve_or_create_external_person(
        self,
        *,
        source_kind: str,
        source_namespace: str,
        external_id: str,
        display_name: str,
    ) -> dict[str, Any]:
        normalized_source_kind = source_kind.strip()
        normalized_namespace = source_namespace.strip()
        normalized_external_id = external_id.strip()
        normalized_name = self._normalize_person_display_name(display_name)
        if not normalized_source_kind or not normalized_namespace or not normalized_external_id:
            raise ValueError("invalid_external_identity")
        timestamp = now_iso()
        with self._memory_db() as conn:
            mapping = conn.execute(
                """
                SELECT person_ref
                FROM person_external_identities
                WHERE source_kind = ?
                  AND source_namespace = ?
                  AND external_id = ?
                """,
                (normalized_source_kind, normalized_namespace, normalized_external_id),
            ).fetchone()
            if mapping is not None:
                person_ref = str(mapping["person_ref"])
                conn.execute(
                    """
                    UPDATE person_external_identities
                    SET external_display_name = ?, updated_at = ?
                    WHERE source_kind = ?
                      AND source_namespace = ?
                      AND external_id = ?
                    """,
                    (
                        normalized_name,
                        timestamp,
                        normalized_source_kind,
                        normalized_namespace,
                        normalized_external_id,
                    ),
                )
                resolved = self._get_person_in_conn(conn, person_ref, include_embedding=False)
                if resolved is None:
                    raise RuntimeError("mapped external person is missing.")
                return resolved

            person_ref = self._allocate_id(conn, "person")
            conn.execute(
                """
                INSERT INTO persons (
                    person_ref,
                    display_name,
                    voice_registration_status,
                    voice_embedding,
                    voice_model_id,
                    voice_registered_at,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, 'unregistered', NULL, NULL, NULL, ?, ?)
                """,
                (person_ref, normalized_name, timestamp, timestamp),
            )
            conn.execute(
                """
                INSERT INTO person_external_identities (
                    source_kind,
                    source_namespace,
                    external_id,
                    person_ref,
                    external_display_name,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_source_kind,
                    normalized_namespace,
                    normalized_external_id,
                    person_ref,
                    normalized_name,
                    timestamp,
                    timestamp,
                ),
            )
            created = self._get_person_in_conn(conn, person_ref, include_embedding=False)
        if created is None:
            raise RuntimeError("external person was not persisted.")
        return created

    def update_person_display_name(
        self,
        *,
        person_ref: str,
        display_name: str,
    ) -> dict[str, Any] | None:
        normalized_name = self._normalize_person_display_name(display_name)
        timestamp = now_iso()
        with self._memory_db() as conn:
            cursor = conn.execute(
                """
                UPDATE persons
                SET display_name = ?, updated_at = ?
                WHERE person_ref = ?
                """,
                (normalized_name, timestamp, person_ref),
            )
            if cursor.rowcount == 0:
                return None
            # entity_registry の表示名も同期し、過去イベントや記憶本文は改変しない。
            rows = conn.execute(
                """
                SELECT memory_set_id, payload_json
                FROM entity_registry
                WHERE entity_ref = ?
                """,
                (person_ref,),
            ).fetchall()
            for row in rows:
                record = json.loads(row["payload_json"])
                record["display_name"] = normalized_name
                conn.execute(
                    """
                    UPDATE entity_registry
                    SET display_name = ?, payload_json = ?
                    WHERE memory_set_id = ? AND entity_ref = ?
                    """,
                    (
                        normalized_name,
                        self._to_json(record),
                        row["memory_set_id"],
                        person_ref,
                    ),
                )
            return self._get_person_in_conn(conn, person_ref, include_embedding=False)

    def replace_person_voice_registration(
        self,
        *,
        person_ref: str,
        embedding: list[float],
        model_id: str,
    ) -> dict[str, Any] | None:
        timestamp = now_iso()
        embedding_blob = struct.pack(f"<{len(embedding)}f", *embedding)
        with self._memory_db() as conn:
            cursor = conn.execute(
                """
                UPDATE persons
                SET
                    voice_registration_status = 'registered',
                    voice_embedding = ?,
                    voice_model_id = ?,
                    voice_registered_at = ?,
                    updated_at = ?
                WHERE person_ref = ?
                """,
                (embedding_blob, model_id, timestamp, timestamp, person_ref),
            )
            if cursor.rowcount == 0:
                return None
            return self._get_person_in_conn(conn, person_ref, include_embedding=False)

    def unregister_person_voice(self, person_ref: str) -> dict[str, Any] | None:
        with self._memory_db() as conn:
            cursor = conn.execute(
                """
                UPDATE persons
                SET
                    voice_registration_status = 'unregistered',
                    voice_embedding = NULL,
                    voice_model_id = NULL,
                    voice_registered_at = NULL,
                    updated_at = ?
                WHERE person_ref = ?
                """,
                (now_iso(), person_ref),
            )
            if cursor.rowcount == 0:
                return None
            return self._get_person_in_conn(conn, person_ref, include_embedding=False)

    def delete_person(self, person_ref: str) -> dict[str, Any] | None:
        with self._memory_db() as conn:
            existing = self._get_person_in_conn(conn, person_ref, include_embedding=False)
            if existing is None:
                return None
            total_count = int(conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0])
            if total_count <= 1:
                raise ValueError("person_last_remaining")
            if existing["voice_registration"]["status"] == "registered":
                raise ValueError("person_voice_registered")
            if self._person_is_referenced(conn, person_ref):
                raise ValueError("person_in_use")
            conn.execute("DELETE FROM persons WHERE person_ref = ?", (person_ref,))
            return existing

    def merge_persons(
        self,
        *,
        source_person_ref: str,
        target_person_ref: str,
        voice_resolution: str = "auto",
    ) -> dict[str, Any]:
        if source_person_ref == target_person_ref:
            raise ValueError("invalid_person_merge")
        if voice_resolution not in {"auto", "keep_target", "keep_source"}:
            raise ValueError("invalid_voice_resolution")

        timestamp = now_iso()
        source_interaction_ref = direct_interaction_ref_for_person(source_person_ref)
        target_interaction_ref = direct_interaction_ref_for_person(target_person_ref)

        with self._memory_db() as conn:
            source_row = self._load_person_row(conn, source_person_ref)
            target_row = self._load_person_row(conn, target_person_ref)
            if source_row is None or target_row is None:
                raise ValueError("person_not_found")

            busy_job = conn.execute(
                """
                SELECT 1
                FROM memory_postprocess_jobs
                WHERE result_status IN ('running', 'queued')
                LIMIT 1
                """
            ).fetchone()
            if busy_job is not None:
                raise ValueError("person_merge_busy")

            # 声紋の解決。両方登録済みのときは明示指定がない限り衝突として拒否する。
            source_registered = source_row["voice_registration_status"] == "registered"
            target_registered = target_row["voice_registration_status"] == "registered"
            if source_registered and target_registered:
                if voice_resolution == "auto":
                    raise ValueError("voice_registration_conflict")
                use_source_voice = voice_resolution == "keep_source"
            else:
                use_source_voice = source_registered and not target_registered

            if use_source_voice:
                merged_voice_status = source_row["voice_registration_status"]
                merged_voice_embedding = source_row["voice_embedding"]
                merged_voice_model_id = source_row["voice_model_id"]
                merged_voice_registered_at = source_row["voice_registered_at"]
            else:
                merged_voice_status = target_row["voice_registration_status"]
                merged_voice_embedding = target_row["voice_embedding"]
                merged_voice_model_id = target_row["voice_model_id"]
                merged_voice_registered_at = target_row["voice_registered_at"]

            target_display_name = str(target_row["display_name"])

            # 1. 外部識別子の付け替え
            conn.execute(
                """
                UPDATE person_external_identities
                SET person_ref = ?, updated_at = ?
                WHERE person_ref = ?
                """,
                (target_person_ref, timestamp, source_person_ref),
            )

            affected_memory_set_ids: set[str] = set()
            relation_rebuild_memory_set_ids: set[str] = set()
            like_person = f"%{self._escape_like_term(source_person_ref)}%"

            # 2. events
            event_rows = conn.execute(
                """
                SELECT event_id, memory_set_id, speaker_ref, participant_refs_json, interaction_ref, payload_json
                FROM events
                WHERE speaker_ref = ?
                   OR interaction_ref = ?
                   OR participant_refs_json LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (source_person_ref, source_interaction_ref, like_person, like_person),
            ).fetchall()
            for row in event_rows:
                new_speaker_ref = (
                    target_person_ref if row["speaker_ref"] == source_person_ref else row["speaker_ref"]
                )
                old_participants = json.loads(row["participant_refs_json"])
                new_participants = self._rewrite_ref_list(
                    old_participants,
                    source_ref=source_person_ref,
                    target_ref=target_person_ref,
                )
                new_interaction_ref = (
                    target_interaction_ref
                    if row["interaction_ref"] == source_interaction_ref
                    else row["interaction_ref"]
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if (
                    new_speaker_ref != row["speaker_ref"]
                    or new_participants != old_participants
                    or new_interaction_ref != row["interaction_ref"]
                    or new_payload != old_payload
                ):
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE events
                        SET speaker_ref = ?,
                            participant_refs_json = ?,
                            interaction_ref = ?,
                            payload_json = ?
                        WHERE event_id = ?
                        """,
                        (
                            new_speaker_ref,
                            self._to_json(new_participants),
                            new_interaction_ref,
                            self._to_json(new_payload),
                            row["event_id"],
                        ),
                    )

            # 3. episodes
            episode_rows = conn.execute(
                """
                SELECT episode_id, memory_set_id, primary_scope_type, primary_scope_key, payload_json
                FROM episodes
                WHERE primary_scope_key LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person),
            ).fetchall()
            for row in episode_rows:
                new_scope_key = self._rewrite_scope_key(
                    row["primary_scope_type"],
                    row["primary_scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if new_scope_key != row["primary_scope_key"] or new_payload != old_payload:
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE episodes
                        SET primary_scope_key = ?, payload_json = ?
                        WHERE episode_id = ?
                        """,
                        (new_scope_key, self._to_json(new_payload), row["episode_id"]),
                    )

            # 4. memory_units
            unit_rows = conn.execute(
                """
                SELECT
                    memory_unit_id,
                    memory_set_id,
                    scope_type,
                    scope_key,
                    subject_ref,
                    object_ref_or_value,
                    qualifiers_json,
                    payload_json
                FROM memory_units
                WHERE scope_key LIKE ? ESCAPE '\\'
                   OR subject_ref LIKE ? ESCAPE '\\'
                   OR object_ref_or_value LIKE ? ESCAPE '\\'
                   OR qualifiers_json LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person, like_person, like_person, like_person),
            ).fetchall()
            for row in unit_rows:
                new_scope_key = self._rewrite_scope_key(
                    row["scope_type"],
                    row["scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                new_subject_ref = self._rewrite_scope_key(
                    "relationship" if "|" in str(row["subject_ref"]) else "entity",
                    row["subject_ref"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                new_object_ref = (
                    target_person_ref
                    if row["object_ref_or_value"] == source_person_ref
                    else row["object_ref_or_value"]
                )
                old_qualifiers = json.loads(row["qualifiers_json"])
                new_qualifiers = self._rewrite_structured_person_refs(
                    old_qualifiers,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if (
                    new_scope_key != row["scope_key"]
                    or new_subject_ref != row["subject_ref"]
                    or new_object_ref != row["object_ref_or_value"]
                    or new_qualifiers != old_qualifiers
                    or new_payload != old_payload
                ):
                    memory_set_id = str(row["memory_set_id"])
                    affected_memory_set_ids.add(memory_set_id)
                    relation_rebuild_memory_set_ids.add(memory_set_id)
                    conn.execute(
                        """
                        UPDATE memory_units
                        SET scope_key = ?,
                            subject_ref = ?,
                            object_ref_or_value = ?,
                            qualifiers_json = ?,
                            payload_json = ?
                        WHERE memory_unit_id = ?
                        """,
                        (
                            new_scope_key,
                            new_subject_ref,
                            new_object_ref,
                            self._to_json(new_qualifiers),
                            self._to_json(new_payload),
                            row["memory_unit_id"],
                        ),
                    )

            # 5. revisions
            revision_rows = conn.execute(
                """
                SELECT revision_id, memory_set_id, before_snapshot_json, after_snapshot_json, payload_json
                FROM revisions
                WHERE before_snapshot_json LIKE ? ESCAPE '\\'
                   OR after_snapshot_json LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person, like_person),
            ).fetchall()
            for row in revision_rows:
                old_before = (
                    json.loads(row["before_snapshot_json"])
                    if row["before_snapshot_json"] is not None
                    else None
                )
                old_after = (
                    json.loads(row["after_snapshot_json"])
                    if row["after_snapshot_json"] is not None
                    else None
                )
                old_payload = json.loads(row["payload_json"])
                new_before = self._rewrite_structured_person_refs(
                    old_before,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                new_after = self._rewrite_structured_person_refs(
                    old_after,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if new_before != old_before or new_after != old_after or new_payload != old_payload:
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE revisions
                        SET before_snapshot_json = ?,
                            after_snapshot_json = ?,
                            payload_json = ?
                        WHERE revision_id = ?
                        """,
                        (
                            self._to_json(new_before) if new_before is not None else None,
                            self._to_json(new_after) if new_after is not None else None,
                            self._to_json(new_payload),
                            row["revision_id"],
                        ),
                    )

            # 6. entity_registry & entity_aliases
            entity_set_rows = conn.execute(
                """
                SELECT DISTINCT memory_set_id
                FROM entity_registry
                WHERE entity_ref = ?
                """,
                (source_person_ref,),
            ).fetchall()
            for row in entity_set_rows:
                memory_set_id = str(row["memory_set_id"])
                affected_memory_set_ids.add(memory_set_id)
                self._merge_entity_registry_for_memory_set(
                    conn,
                    memory_set_id=memory_set_id,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    target_display_name=target_display_name,
                )

            # 7. relation_index
            rel_set_rows = conn.execute(
                """
                SELECT DISTINCT memory_set_id
                FROM relation_index
                WHERE source_ref = ? OR target_ref = ?
                """,
                (source_person_ref, source_person_ref),
            ).fetchall()
            for row in rel_set_rows:
                memory_set_id = str(row["memory_set_id"])
                affected_memory_set_ids.add(memory_set_id)
                relation_rebuild_memory_set_ids.add(memory_set_id)
            for memory_set_id in sorted(relation_rebuild_memory_set_ids):
                self._rebuild_relation_index(
                    conn,
                    memory_set_id=memory_set_id,
                    updated_at=timestamp,
                )
                conn.execute(
                    """
                    DELETE FROM internal_identities
                    WHERE kind = 'relation_index'
                      AND scope = ?
                      AND identifier NOT IN (
                          SELECT relation_index_id
                          FROM relation_index
                          WHERE memory_set_id = ?
                      )
                    """,
                    (memory_set_id, memory_set_id),
                )

            # 8. episode_affects
            ep_affect_rows = conn.execute(
                """
                SELECT episode_affect_id, memory_set_id, target_scope_type, target_scope_key, payload_json
                FROM episode_affects
                WHERE target_scope_key LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person),
            ).fetchall()
            for row in ep_affect_rows:
                new_scope_key = self._rewrite_scope_key(
                    row["target_scope_type"],
                    row["target_scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if new_scope_key != row["target_scope_key"] or new_payload != old_payload:
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE episode_affects
                        SET target_scope_key = ?, payload_json = ?
                        WHERE episode_affect_id = ?
                        """,
                        (new_scope_key, self._to_json(new_payload), row["episode_affect_id"]),
                    )

            # 9. affect_state（衝突統合 + 対象上限の剪定）
            affect_rows = conn.execute(
                """
                SELECT
                    affect_state_id,
                    memory_set_id,
                    target_scope_type,
                    target_scope_key,
                    affect_label,
                    payload_json
                FROM affect_state
                WHERE target_scope_key LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person),
            ).fetchall()
            touched_affect_targets: dict[str, set[tuple[str, str]]] = {}
            for row in affect_rows:
                memory_set_id = str(row["memory_set_id"])
                scope_type = str(row["target_scope_type"])
                new_scope_key = self._rewrite_scope_key(
                    scope_type,
                    row["target_scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                new_payload["target_scope_key"] = new_scope_key
                if new_scope_key == row["target_scope_key"] and new_payload == old_payload:
                    continue
                affected_memory_set_ids.add(memory_set_id)
                touched_affect_targets.setdefault(memory_set_id, set()).add((scope_type, new_scope_key))

                collision = conn.execute(
                    """
                    SELECT affect_state_id, payload_json
                    FROM affect_state
                    WHERE memory_set_id = ?
                      AND target_scope_type = ?
                      AND target_scope_key = ?
                      AND affect_label = ?
                      AND affect_state_id != ?
                    """,
                    (
                        memory_set_id,
                        scope_type,
                        new_scope_key,
                        row["affect_label"],
                        row["affect_state_id"],
                    ),
                ).fetchone()
                if collision is not None:
                    merged_affect = self._merge_affect_state_payloads(
                        json.loads(collision["payload_json"]),
                        new_payload,
                        target_scope_key=new_scope_key,
                    )
                    conn.execute(
                        "DELETE FROM affect_state WHERE affect_state_id = ?",
                        (row["affect_state_id"],),
                    )
                    self._upsert_affect_state(conn, merged_affect)
                else:
                    conn.execute(
                        """
                        UPDATE affect_state
                        SET target_scope_key = ?, payload_json = ?
                        WHERE affect_state_id = ?
                        """,
                        (new_scope_key, self._to_json(new_payload), row["affect_state_id"]),
                    )
            for memory_set_id, target_refs in touched_affect_targets.items():
                self._prune_affect_states_for_targets(
                    conn,
                    memory_set_id=memory_set_id,
                    target_refs=target_refs,
                )

            # 10. activity_states（人物ごとに active 1件の不変条件を保つ）
            activity_rows = conn.execute(
                """
                SELECT activity_id, memory_set_id, actor_ref, payload_json
                FROM activity_states
                WHERE actor_ref = ?
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (source_person_ref, like_person),
            ).fetchall()
            activity_memory_sets: set[str] = set()
            for row in activity_rows:
                new_actor_ref = (
                    target_person_ref if row["actor_ref"] == source_person_ref else row["actor_ref"]
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if new_actor_ref != row["actor_ref"] or new_payload != old_payload:
                    memory_set_id = str(row["memory_set_id"])
                    affected_memory_set_ids.add(memory_set_id)
                    activity_memory_sets.add(memory_set_id)
                    conn.execute(
                        """
                        UPDATE activity_states
                        SET actor_ref = ?, payload_json = ?
                        WHERE activity_id = ?
                        """,
                        (new_actor_ref, self._to_json(new_payload), row["activity_id"]),
                    )
            for memory_set_id in sorted(activity_memory_sets):
                active_rows = conn.execute(
                    """
                    SELECT activity_id, payload_json
                    FROM activity_states
                    WHERE memory_set_id = ?
                      AND actor_ref = ?
                      AND status = 'active'
                    ORDER BY updated_at DESC, rowid DESC
                    """,
                    (memory_set_id, target_person_ref),
                ).fetchall()
                for stale_row in active_rows[1:]:
                    stale_payload = json.loads(stale_row["payload_json"])
                    stale_payload["status"] = "ended"
                    stale_payload["updated_at"] = timestamp
                    conn.execute(
                        """
                        UPDATE activity_states
                        SET status = 'ended', updated_at = ?, payload_json = ?
                        WHERE activity_id = ?
                        """,
                        (timestamp, self._to_json(stale_payload), stale_row["activity_id"]),
                    )

            # 11. world_states
            world_rows = conn.execute(
                """
                SELECT world_state_id, memory_set_id, scope_type, scope_key, payload_json
                FROM world_states
                WHERE scope_key LIKE ? ESCAPE '\\'
                   OR payload_json LIKE ? ESCAPE '\\'
                """,
                (like_person, like_person),
            ).fetchall()
            for row in world_rows:
                new_scope_key = self._rewrite_scope_key(
                    row["scope_type"],
                    row["scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                old_payload = json.loads(row["payload_json"])
                new_payload = self._rewrite_structured_person_refs(
                    old_payload,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                if new_scope_key != row["scope_key"] or new_payload != old_payload:
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE world_states
                        SET scope_key = ?, payload_json = ?
                        WHERE world_state_id = ?
                        """,
                        (new_scope_key, self._to_json(new_payload), row["world_state_id"]),
                    )

            # 12. payload_json のみを持つ状態・作業テーブル群
            for table_name, id_col in (
                ("interest_states", "drive_id"),
                ("ongoing_actions", "action_id"),
                ("autonomous_runs", "run_id"),
                ("reflection_runs", "reflection_run_id"),
            ):
                rows = conn.execute(
                    f"""
                    SELECT {id_col}, memory_set_id, payload_json
                    FROM {table_name}
                    WHERE payload_json LIKE ? ESCAPE '\\'
                    """,
                    (like_person,),
                ).fetchall()
                for row in rows:
                    old_payload = json.loads(row["payload_json"])
                    new_payload = self._rewrite_structured_person_refs(
                        old_payload,
                        source_person_ref=source_person_ref,
                        target_person_ref=target_person_ref,
                        source_interaction_ref=source_interaction_ref,
                        target_interaction_ref=target_interaction_ref,
                        target_display_name=target_display_name,
                    )
                    if new_payload != old_payload:
                        affected_memory_set_ids.add(str(row["memory_set_id"]))
                        conn.execute(
                            f"UPDATE {table_name} SET payload_json = ? WHERE {id_col} = ?",
                            (self._to_json(new_payload), row[id_col]),
                        )

            # 13. vector_index_entries（scope_key のみ更新、embedding は維持）
            vector_rows = conn.execute(
                """
                SELECT vector_entry_id, memory_set_id, scope_type, scope_key
                FROM vector_index_entries
                WHERE scope_key LIKE ? ESCAPE '\\'
                """,
                (like_person,),
            ).fetchall()
            for row in vector_rows:
                new_scope_key = self._rewrite_scope_key(
                    row["scope_type"],
                    row["scope_key"],
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                if new_scope_key != row["scope_key"]:
                    affected_memory_set_ids.add(str(row["memory_set_id"]))
                    conn.execute(
                        """
                        UPDATE vector_index_entries
                        SET scope_key = ?, updated_at = ?
                        WHERE vector_entry_id = ?
                        """,
                        (new_scope_key, timestamp, row["vector_entry_id"]),
                    )

            # 14. persons の更新と source 削除
            conn.execute(
                """
                UPDATE persons
                SET
                    voice_registration_status = ?,
                    voice_embedding = ?,
                    voice_model_id = ?,
                    voice_registered_at = ?,
                    updated_at = ?
                WHERE person_ref = ?
                """,
                (
                    merged_voice_status,
                    merged_voice_embedding,
                    merged_voice_model_id,
                    merged_voice_registered_at,
                    timestamp,
                    target_person_ref,
                ),
            )
            conn.execute("DELETE FROM persons WHERE person_ref = ?", (source_person_ref,))
            merged_person = self._get_person_in_conn(conn, target_person_ref, include_embedding=False)

        if merged_person is None:
            raise RuntimeError("merged target person was not found.")
        return {
            "merged_from_person_ref": source_person_ref,
            "person": merged_person,
            "affected_memory_set_ids": sorted(affected_memory_set_ids),
        }

    def _merge_entity_registry_for_memory_set(
        self,
        conn: sqlite3.Connection,
        *,
        memory_set_id: str,
        source_person_ref: str,
        target_person_ref: str,
        target_display_name: str,
    ) -> None:
        source_record = self._load_entity_registry_record(
            conn,
            memory_set_id=memory_set_id,
            entity_ref=source_person_ref,
        )
        if source_record is None:
            return
        target_record = self._load_entity_registry_record(
            conn,
            memory_set_id=memory_set_id,
            entity_ref=target_person_ref,
        )
        if target_record is None:
            merged_aliases = self._unique_texts(
                [
                    target_person_ref,
                    *(
                        alias
                        for alias in source_record.get("aliases", [])
                        if isinstance(alias, str) and alias != source_person_ref
                    ),
                ],
                limit=24,
            )
            merged_record = {
                **source_record,
                "entity_ref": target_person_ref,
                "entity_type": "person",
                "display_name": target_display_name,
                "aliases": merged_aliases,
                "payload": {
                    **self._entity_payload_dict(source_record.get("payload")),
                    "alias_keys": [
                        key
                        for alias in merged_aliases
                        if (key := self._alias_key_for_entity_ref(alias))
                    ],
                },
            }
        else:
            merged_aliases = self._unique_texts(
                [
                    target_person_ref,
                    *(
                        alias
                        for alias in target_record.get("aliases", [])
                        if isinstance(alias, str) and alias != source_person_ref
                    ),
                    *(
                        alias
                        for alias in source_record.get("aliases", [])
                        if isinstance(alias, str) and alias != source_person_ref
                    ),
                ],
                limit=24,
            )
            merged_source_kinds = self._unique_texts(
                [
                    *self._payload_source_kinds(target_record.get("payload")),
                    *self._payload_source_kinds(source_record.get("payload")),
                ],
                limit=8,
            )
            merged_record = {
                **target_record,
                "entity_ref": target_person_ref,
                "entity_type": "person",
                "display_name": target_display_name,
                "aliases": merged_aliases,
                "first_seen_at": min(
                    str(target_record.get("first_seen_at") or source_record.get("first_seen_at") or ""),
                    str(source_record.get("first_seen_at") or target_record.get("first_seen_at") or ""),
                ),
                "last_seen_at": max(
                    str(target_record.get("last_seen_at") or source_record.get("last_seen_at") or ""),
                    str(source_record.get("last_seen_at") or target_record.get("last_seen_at") or ""),
                ),
                "confidence": max(
                    clamp_score(target_record.get("confidence")),
                    clamp_score(source_record.get("confidence")),
                ),
                "salience": max(
                    clamp_score(target_record.get("salience")),
                    clamp_score(source_record.get("salience")),
                ),
                "evidence_event_ids": self._unique_texts(
                    [
                        *target_record.get("evidence_event_ids", []),
                        *source_record.get("evidence_event_ids", []),
                    ],
                    limit=24,
                ),
                "supporting_memory_unit_ids": self._unique_texts(
                    [
                        *target_record.get("supporting_memory_unit_ids", []),
                        *source_record.get("supporting_memory_unit_ids", []),
                    ],
                    limit=24,
                ),
                "payload": {
                    **self._entity_payload_dict(target_record.get("payload")),
                    "source_kinds": merged_source_kinds,
                    "alias_keys": [
                        key
                        for alias in merged_aliases
                        if (key := self._alias_key_for_entity_ref(alias))
                    ],
                },
            }

        conn.execute(
            "DELETE FROM entity_aliases WHERE memory_set_id = ? AND entity_ref IN (?, ?)",
            (memory_set_id, source_person_ref, target_person_ref),
        )
        conn.execute(
            "DELETE FROM entity_registry WHERE memory_set_id = ? AND entity_ref = ?",
            (memory_set_id, source_person_ref),
        )
        persisted = self._upsert_entity_registry_record(conn, merged_record)
        for alias in persisted.get("aliases", []):
            self._upsert_entity_alias(
                conn,
                memory_set_id=memory_set_id,
                entity_ref=target_person_ref,
                alias_text=alias,
                entity_type="person",
                confidence=persisted["confidence"],
                updated_at=persisted["last_seen_at"],
            )

    def _merge_affect_state_payloads(
        self,
        existing_target: dict[str, Any],
        incoming_source: dict[str, Any],
        *,
        target_scope_key: str,
    ) -> dict[str, Any]:
        # 新しい updated_at 側を基準に、支持根拠と出現回数を合算する。
        target_updated = str(existing_target.get("updated_at") or "")
        source_updated = str(incoming_source.get("updated_at") or "")
        newer = incoming_source if source_updated > target_updated else existing_target
        older = existing_target if newer is incoming_source else incoming_source

        evidence_ids: list[str] = []
        for candidate in (
            *(newer.get("evidence_episode_ids") or []),
            *(older.get("evidence_episode_ids") or []),
        ):
            if isinstance(candidate, str) and candidate and candidate not in evidence_ids:
                evidence_ids.append(candidate)

        created_candidates = [
            str(value)
            for value in (existing_target.get("created_at"), incoming_source.get("created_at"))
            if isinstance(value, str) and value
        ]
        observed_candidates = [
            str(value)
            for value in (existing_target.get("observed_at"), incoming_source.get("observed_at"))
            if isinstance(value, str) and value
        ]
        merged = {
            **newer,
            "affect_state_id": existing_target["affect_state_id"],
            "target_scope_key": target_scope_key,
            "created_at": min(created_candidates) if created_candidates else newer.get("created_at"),
            "observed_at": max(observed_candidates) if observed_candidates else newer.get("observed_at"),
            "updated_at": max(target_updated, source_updated),
            "intensity": max(
                float(existing_target.get("intensity", 0.0) or 0.0),
                float(incoming_source.get("intensity", 0.0) or 0.0),
            ),
            "confidence": max(
                float(existing_target.get("confidence", 0.0) or 0.0),
                float(incoming_source.get("confidence", 0.0) or 0.0),
            ),
        }
        if evidence_ids or "evidence_episode_ids" in existing_target or "evidence_episode_ids" in incoming_source:
            merged["evidence_episode_ids"] = evidence_ids[:24]
        if "support_count" in existing_target or "support_count" in incoming_source:
            merged["support_count"] = max(
                int(existing_target.get("support_count", 0) or 0)
                + int(incoming_source.get("support_count", 0) or 0),
                len(evidence_ids),
            )
        return merged

    def _person_is_referenced(self, conn: sqlite3.Connection, person_ref: str) -> bool:
        interaction_ref = direct_interaction_ref_for_person(person_ref)
        like_person = f"%{self._escape_like_term(person_ref)}%"
        checks = (
            (
                """
                SELECT 1 FROM events
                WHERE speaker_ref = ?
                   OR interaction_ref = ?
                   OR EXISTS (SELECT 1 FROM json_each(participant_refs_json) WHERE value = ?)
                LIMIT 1
                """,
                (person_ref, interaction_ref, person_ref),
            ),
            (
                "SELECT 1 FROM entity_registry WHERE entity_ref = ? LIMIT 1",
                (person_ref,),
            ),
            (
                "SELECT 1 FROM relation_index WHERE source_ref = ? OR target_ref = ? LIMIT 1",
                (person_ref, person_ref),
            ),
            (
                "SELECT 1 FROM activity_states WHERE actor_ref = ? LIMIT 1",
                (person_ref,),
            ),
        )
        for query, params in checks:
            if conn.execute(query, params).fetchone() is not None:
                return True

        # scope_key や JSON フィールド内の構造化参照を厳密照合する。
        for query, params in (
            ("SELECT primary_scope_key AS val, payload_json FROM episodes WHERE primary_scope_key LIKE ? ESCAPE '\\' OR payload_json LIKE ? ESCAPE '\\'", (like_person, like_person)),
            ("SELECT scope_key AS val, payload_json FROM memory_units WHERE scope_key LIKE ? ESCAPE '\\' OR subject_ref LIKE ? ESCAPE '\\' OR object_ref_or_value LIKE ? ESCAPE '\\' OR qualifiers_json LIKE ? ESCAPE '\\'", (like_person, like_person, like_person, like_person)),
            ("SELECT target_scope_key AS val, payload_json FROM episode_affects WHERE target_scope_key LIKE ? ESCAPE '\\'", (like_person,)),
            ("SELECT target_scope_key AS val, payload_json FROM affect_state WHERE target_scope_key LIKE ? ESCAPE '\\'", (like_person,)),
            ("SELECT scope_key AS val, payload_json FROM world_states WHERE scope_key LIKE ? ESCAPE '\\'", (like_person,)),
            ("SELECT NULL AS val, payload_json FROM interest_states WHERE payload_json LIKE ? ESCAPE '\\'", (like_person,)),
            ("SELECT NULL AS val, payload_json FROM ongoing_actions WHERE payload_json LIKE ? ESCAPE '\\'", (like_person,)),
            ("SELECT NULL AS val, payload_json FROM autonomous_runs WHERE payload_json LIKE ? ESCAPE '\\'", (like_person,)),
        ):
            for row in conn.execute(query, params).fetchall():
                if self._scope_contains_person_ref(row["val"], person_ref):
                    return True
                payload = json.loads(row["payload_json"])
                if self._payload_contains_person_ref(payload, person_ref, interaction_ref):
                    return True
        return False

    def _scope_contains_person_ref(self, scope_key: Any, person_ref: str) -> bool:
        if not isinstance(scope_key, str) or not scope_key:
            return False
        if scope_key == person_ref:
            return True
        return person_ref in scope_key.split("|")

    def _payload_contains_person_ref(
        self,
        value: Any,
        person_ref: str,
        interaction_ref: str,
    ) -> bool:
        if isinstance(value, list):
            return any(
                self._payload_contains_person_ref(item, person_ref, interaction_ref)
                for item in value
            )
        if not isinstance(value, dict):
            return False
        for key, item in value.items():
            if key in PERSON_SINGLE_REF_KEYS:
                if item == person_ref or self._scope_contains_person_ref(item, person_ref):
                    return True
                continue
            if key in PERSON_LIST_REF_KEYS:
                if isinstance(item, list) and any(child == person_ref for child in item):
                    return True
                continue
            if key in INTERACTION_SINGLE_REF_KEYS:
                if item == interaction_ref:
                    return True
                continue
            if key in INTERACTION_LIST_REF_KEYS:
                if isinstance(item, list) and any(child == interaction_ref for child in item):
                    return True
                continue
            if key in {"scope_key", "primary_scope_key", "target_scope_key"}:
                if self._scope_contains_person_ref(item, person_ref):
                    return True
                continue
            if self._payload_contains_person_ref(item, person_ref, interaction_ref):
                return True
        return False

    def _rewrite_structured_person_refs(
        self,
        value: Any,
        *,
        source_person_ref: str,
        target_person_ref: str,
        source_interaction_ref: str,
        target_interaction_ref: str,
        target_display_name: str,
    ) -> Any:
        if isinstance(value, list):
            return [
                self._rewrite_structured_person_refs(
                    item,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    source_interaction_ref=source_interaction_ref,
                    target_interaction_ref=target_interaction_ref,
                    target_display_name=target_display_name,
                )
                for item in value
            ]
        if not isinstance(value, dict):
            return value

        scope_types = {
            key_name: value.get(type_name)
            for key_name, type_name in SCOPE_KEY_TYPE_PAIRS
            if key_name in value
        }
        rewritten: dict[str, Any] = {}
        for key, item in value.items():
            if key in scope_types and isinstance(item, str):
                rewritten[key] = self._rewrite_scope_key(
                    scope_types[key],
                    item,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                continue
            if key in PERSON_SINGLE_REF_KEYS and isinstance(item, str):
                if "|" in item:
                    rewritten[key] = self._rewrite_scope_key(
                        "relationship",
                        item,
                        source_person_ref=source_person_ref,
                        target_person_ref=target_person_ref,
                    )
                else:
                    rewritten[key] = (
                        target_person_ref if item == source_person_ref else item
                    )
                continue
            if key in PERSON_LIST_REF_KEYS and isinstance(item, list):
                rewritten[key] = self._rewrite_ref_list(
                    item,
                    source_ref=source_person_ref,
                    target_ref=target_person_ref,
                )
                continue
            if key in INTERACTION_SINGLE_REF_KEYS and isinstance(item, str):
                rewritten[key] = (
                    target_interaction_ref if item == source_interaction_ref else item
                )
                continue
            if key in INTERACTION_LIST_REF_KEYS and isinstance(item, list):
                rewritten[key] = self._rewrite_ref_list(
                    item,
                    source_ref=source_interaction_ref,
                    target_ref=target_interaction_ref,
                )
                continue
            if key in PERSON_OBJECT_LIST_KEYS and isinstance(item, list):
                rewritten[key] = self._rewrite_person_object_list(
                    item,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                    target_display_name=target_display_name,
                )
                continue
            if key == "factor_ref" and isinstance(item, str):
                rewritten[key] = self._rewrite_factor_ref(
                    item,
                    source_person_ref=source_person_ref,
                    target_person_ref=target_person_ref,
                )
                continue
            rewritten[key] = self._rewrite_structured_person_refs(
                item,
                source_person_ref=source_person_ref,
                target_person_ref=target_person_ref,
                source_interaction_ref=source_interaction_ref,
                target_interaction_ref=target_interaction_ref,
                target_display_name=target_display_name,
            )
        return rewritten

    def _rewrite_person_object_list(
        self,
        items: list[Any],
        *,
        source_person_ref: str,
        target_person_ref: str,
        target_display_name: str,
    ) -> list[Any]:
        result: list[Any] = []
        seen_refs: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                result.append(item)
                continue
            person_ref = item.get("person_ref")
            if not isinstance(person_ref, str):
                result.append(item)
                continue
            if person_ref == source_person_ref:
                new_item = {
                    **item,
                    "person_ref": target_person_ref,
                }
                if "display_name" in new_item:
                    new_item["display_name"] = target_display_name
                new_ref = target_person_ref
            else:
                new_item = dict(item)
                new_ref = person_ref
            if new_ref in seen_refs:
                continue
            seen_refs.add(new_ref)
            result.append(new_item)
        return result

    def _rewrite_ref_list(
        self,
        items: list[Any],
        *,
        source_ref: str,
        target_ref: str,
    ) -> list[Any]:
        result: list[Any] = []
        seen: set[str] = set()
        for item in items:
            if isinstance(item, str):
                mapped = target_ref if item == source_ref else item
                if mapped in seen:
                    continue
                seen.add(mapped)
                result.append(mapped)
            else:
                result.append(item)
        return result

    def _rewrite_scope_key(
        self,
        scope_type: Any,
        scope_key: Any,
        *,
        source_person_ref: str,
        target_person_ref: str,
    ) -> Any:
        if not isinstance(scope_key, str) or not scope_key:
            return scope_key
        if scope_type == "relationship" or "|" in scope_key:
            parts = [
                target_person_ref if part == source_person_ref else part
                for part in scope_key.split("|")
                if part
            ]
            unique_parts = list(dict.fromkeys(parts))
            if "self" in unique_parts:
                rest = sorted(part for part in unique_parts if part != "self")
                return "|".join(["self", *rest])
            return "|".join(sorted(unique_parts))
        return target_person_ref if scope_key == source_person_ref else scope_key

    def _rewrite_factor_ref(
        self,
        factor_ref: str,
        *,
        source_person_ref: str,
        target_person_ref: str,
    ) -> str:
        if factor_ref == source_person_ref:
            return target_person_ref
        if ":" not in factor_ref:
            return factor_ref
        prefix, body = factor_ref.split(":", 1)
        if body == source_person_ref:
            return f"{prefix}:{target_person_ref}"
        if "|" in body and source_person_ref in body.split("|"):
            rewritten = self._rewrite_scope_key(
                "relationship",
                body,
                source_person_ref=source_person_ref,
                target_person_ref=target_person_ref,
            )
            return f"{prefix}:{rewritten}"
        return factor_ref

    def _load_person_row(
        self,
        conn: sqlite3.Connection,
        person_ref: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT
                person_ref,
                display_name,
                voice_registration_status,
                voice_embedding,
                voice_model_id,
                voice_registered_at,
                created_at,
                updated_at
            FROM persons
            WHERE person_ref = ?
            """,
            (person_ref,),
        ).fetchone()

    def _get_person_in_conn(
        self,
        conn: sqlite3.Connection,
        person_ref: str,
        *,
        include_embedding: bool,
    ) -> dict[str, Any] | None:
        row = self._load_person_row(conn, person_ref)
        if row is None:
            return None
        identities = self._load_external_identities_map(conn, [person_ref]).get(person_ref, [])
        return self._person_from_row(
            row,
            external_identities=identities,
            include_embedding=include_embedding,
        )

    def _load_external_identities_map(
        self,
        conn: sqlite3.Connection,
        person_refs: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        if not person_refs:
            return {}
        placeholders = ", ".join("?" for _ in person_refs)
        rows = conn.execute(
            f"""
            SELECT
                source_kind,
                source_namespace,
                external_id,
                person_ref,
                external_display_name,
                created_at,
                updated_at
            FROM person_external_identities
            WHERE person_ref IN ({placeholders})
            ORDER BY source_kind ASC, source_namespace ASC, external_id ASC
            """,
            tuple(person_refs),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(str(row["person_ref"]), []).append(
                {
                    "source_kind": row["source_kind"],
                    "source_namespace": row["source_namespace"],
                    "external_id": row["external_id"],
                    "external_display_name": row["external_display_name"],
                }
            )
        return grouped

    def _person_from_row(
        self,
        row: sqlite3.Row,
        *,
        external_identities: list[dict[str, Any]],
        include_embedding: bool,
    ) -> dict[str, Any]:
        person_ref = str(row["person_ref"])
        person: dict[str, Any] = {
            "person_ref": person_ref,
            "display_name": str(row["display_name"]),
            "voice_registration": {
                "status": str(row["voice_registration_status"]),
                "model_id": row["voice_model_id"],
                "registered_at": row["voice_registered_at"],
            },
            "external_identities": external_identities,
            "direct_interaction_ref": direct_interaction_ref_for_person(person_ref),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }
        if include_embedding:
            blob = row["voice_embedding"]
            person["embedding"] = (
                list(struct.unpack(f"<{len(blob) // 4}f", blob))
                if blob is not None
                else None
            )
        return person

    def _normalize_person_display_name(self, display_name: Any) -> str:
        if not isinstance(display_name, str) or not display_name.strip():
            raise ValueError("invalid_person_display_name")
        return display_name.strip()

    def _normalize_person_ref(self, person_ref: Any) -> str:
        if not isinstance(person_ref, str):
            raise ValueError("invalid_person_ref")
        normalized = person_ref.strip()
        if not normalized.startswith("person:") or not normalized.removeprefix("person:"):
            raise ValueError("invalid_person_ref")
        return normalized

    def _entity_payload_dict(self, payload: Any) -> dict[str, Any]:
        return dict(payload) if isinstance(payload, dict) else {}
