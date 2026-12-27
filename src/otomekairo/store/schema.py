from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import sqlite_vec

from otomekairo.defaults import DEFAULT_INITIAL_PERSON_DISPLAY_NAME
from otomekairo.memory.utils import now_iso
from otomekairo.service.common import debug_log


# 定数
MEMORY_DB_FILE_NAME = "memory.db"
CURRENT_MEMORY_DB_VERSION = 20
SUPPORTED_MEMORY_DB_VERSIONS = {0, CURRENT_MEMORY_DB_VERSION}


# スキーマMixin
class StoreSchemaMixin:
    def _initialize_memory_db(self) -> None:
        # 現行 schema 以外は受け付けない。WAL mode は初期化時に一度だけ設定する。
        with self._memory_db_lock:
            conn = self._open_memory_db(load_vec=True, enable_wal=True)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version not in SUPPORTED_MEMORY_DB_VERSIONS:
                        debug_log("Store", f"memory_db unsupported_schema user_version={version}", level="ERROR")
                        raise RuntimeError(
                            f"Unsupported memory.db schema version: {version}. "
                            f"Expected {CURRENT_MEMORY_DB_VERSION}."
                        )

                    self._apply_current_schema(conn)
                    if version == 0:
                        conn.execute("INSERT INTO internal_id_sequence(id, last_value) VALUES (1, 0)")
                        self._seed_initial_person(conn)
                    elif conn.execute("SELECT 1 FROM internal_id_sequence WHERE id = 1").fetchone() is None:
                        raise RuntimeError("Internal ID sequence is missing.")
                    if version != CURRENT_MEMORY_DB_VERSION:
                        conn.execute(f"PRAGMA user_version = {CURRENT_MEMORY_DB_VERSION}")
                        debug_log("Store", f"memory_db initialized user_version={CURRENT_MEMORY_DB_VERSION}")
                    else:
                        debug_log("Store", f"memory_db schema ready user_version={version}")
            finally:
                conn.close()

    def _seed_initial_person(self, conn: sqlite3.Connection) -> None:
        # 新規 memory.db は既定表示名の初期人物を1件持つ。特別区分は持たず他人物と同等に扱う。
        person_ref = self._allocate_id(conn, "person")
        timestamp = now_iso()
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
            (person_ref, DEFAULT_INITIAL_PERSON_DISPLAY_NAME, timestamp, timestamp),
        )

    def _open_memory_db(
        self,
        *,
        load_vec: bool = True,
        enable_wal: bool = False,
        read_only: bool = False,
    ) -> sqlite3.Connection:
        # 接続
        conn = sqlite3.connect(self.memory_db_path)
        conn.row_factory = sqlite3.Row
        if load_vec:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)

        # pragma群
        conn.execute("PRAGMA foreign_keys = ON")
        if enable_wal:
            conn.execute("PRAGMA journal_mode = WAL")
        if read_only:
            conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _memory_db(self) -> sqlite3.Connection:
        # 書き込み・read-modify-write 用の直列化接続。
        with self._memory_db_lock:
            conn = self._open_memory_db()
            try:
                with conn:
                    # 読み取り後の更新も同じ取引にし、他の更新からの昇格競合を防ぐ。
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
            finally:
                conn.close()

    @contextmanager
    def _memory_db_read(self, *, load_vec: bool = False) -> sqlite3.Connection:
        # 純粋 SELECT 用。WAL 並行読み取りを活かすためロックと BEGIN IMMEDIATE を取らない。
        conn = self._open_memory_db(load_vec=load_vec, read_only=True)
        try:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.rollback()
        finally:
            conn.close()

    def _apply_current_schema(self, conn: sqlite3.Connection) -> None:
        # 現行 schema 全体
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS internal_id_sequence (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_value INTEGER NOT NULL CHECK (typeof(last_value) = 'integer' AND last_value >= 0)
            );

            CREATE TABLE IF NOT EXISTS internal_identities (
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                identity_key TEXT NOT NULL,
                identifier TEXT NOT NULL UNIQUE,
                fingerprint TEXT,
                PRIMARY KEY (kind, scope, identity_key)
            );

            CREATE INDEX IF NOT EXISTS idx_internal_identities_scope
            ON internal_identities(scope);

            CREATE TABLE IF NOT EXISTS persons (
                person_ref TEXT PRIMARY KEY,
                display_name TEXT NOT NULL CHECK (length(trim(display_name)) > 0),
                voice_registration_status TEXT NOT NULL
                    CHECK (voice_registration_status IN ('registered', 'unregistered')),
                voice_embedding BLOB,
                voice_model_id TEXT,
                voice_registered_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK (
                    (
                        voice_registration_status = 'registered'
                        AND voice_embedding IS NOT NULL
                        AND voice_model_id IS NOT NULL
                        AND voice_registered_at IS NOT NULL
                    )
                    OR
                    (
                        voice_registration_status = 'unregistered'
                        AND voice_embedding IS NULL
                        AND voice_model_id IS NULL
                        AND voice_registered_at IS NULL
                    )
                )
            );

            CREATE TABLE IF NOT EXISTS person_external_identities (
                source_kind TEXT NOT NULL,
                source_namespace TEXT NOT NULL,
                external_id TEXT NOT NULL,
                person_ref TEXT NOT NULL,
                external_display_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_kind, source_namespace, external_id),
                FOREIGN KEY (person_ref) REFERENCES persons(person_ref) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_person_external_identities_person_ref
            ON person_external_identities(person_ref);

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
            );

            CREATE INDEX IF NOT EXISTS idx_runtime_sessions_started_at
            ON runtime_sessions(started_at);

            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                cycle_id TEXT NOT NULL,
                memory_set_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                role TEXT,
                text TEXT,
                interaction_ref TEXT,
                speaker_ref TEXT,
                participant_refs_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_cycle_id
            ON events(cycle_id);

            CREATE INDEX IF NOT EXISTS idx_events_memory_set_created_at
            ON events(memory_set_id, created_at);

            CREATE INDEX IF NOT EXISTS idx_events_kind_created_at
            ON events(kind, created_at);

            CREATE INDEX IF NOT EXISTS idx_events_interaction_created_at
            ON events(memory_set_id, interaction_ref, created_at);

            CREATE INDEX IF NOT EXISTS idx_events_memory_set_kind_created_at
            ON events(memory_set_id, kind, created_at);

            CREATE TABLE IF NOT EXISTS retrieval_runs (
                cycle_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                result_status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_retrieval_runs_memory_set_finished_at
            ON retrieval_runs(memory_set_id, finished_at);

            CREATE TABLE IF NOT EXISTS cycle_summaries (
                cycle_id TEXT PRIMARY KEY,
                server_id TEXT NOT NULL,
                trigger_kind TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                selected_persona_id TEXT NOT NULL,
                selected_memory_set_id TEXT NOT NULL,
                selected_model_preset_id TEXT NOT NULL,
                result_kind TEXT NOT NULL,
                failed INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_cycle_summaries_started_at
            ON cycle_summaries(started_at);

            CREATE INDEX IF NOT EXISTS idx_cycle_summaries_memory_set_started_at
            ON cycle_summaries(selected_memory_set_id, started_at);

            CREATE TABLE IF NOT EXISTS cycle_traces (
                cycle_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                selected_memory_set_id TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_cycle_traces_memory_set
            ON cycle_traces(selected_memory_set_id);

            CREATE TABLE IF NOT EXISTS interest_states (
                drive_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                persona_key TEXT NOT NULL,
                salience REAL NOT NULL,
                source_updated_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_interest_states_memory_set_persona_expires
            ON interest_states(memory_set_id, persona_key, expires_at, salience, updated_at);

            CREATE TABLE IF NOT EXISTS ongoing_actions (
                action_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ongoing_actions_memory_set_expires_at
            ON ongoing_actions(memory_set_id, expires_at, updated_at);

            CREATE TABLE IF NOT EXISTS autonomous_runs (
                run_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                status TEXT NOT NULL,
                next_run_at TEXT,
                waiting_request_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_autonomous_runs_memory_status_updated
            ON autonomous_runs(memory_set_id, status, updated_at);

            CREATE INDEX IF NOT EXISTS idx_autonomous_runs_memory_next_run
            ON autonomous_runs(memory_set_id, status, next_run_at);

            CREATE TABLE IF NOT EXISTS world_states (
                world_state_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                state_type TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                salience REAL NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_world_states_memory_set_expires_at
            ON world_states(memory_set_id, expires_at, salience, updated_at);

            CREATE INDEX IF NOT EXISTS idx_world_states_identity
            ON world_states(memory_set_id, state_type, scope_type, scope_key, updated_at);

            CREATE TABLE IF NOT EXISTS visual_observation_records (
                visual_observation_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                source_label TEXT,
                vision_source_id TEXT,
                image_input_kind TEXT NOT NULL,
                confidence_hint TEXT,
                retention_status TEXT NOT NULL,
                detailed_summary_text TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_visual_observation_memory_observed
            ON visual_observation_records(memory_set_id, observed_at);

            CREATE INDEX IF NOT EXISTS idx_visual_observation_cycle
            ON visual_observation_records(cycle_id);

            CREATE INDEX IF NOT EXISTS idx_visual_observation_source
            ON visual_observation_records(memory_set_id, vision_source_id, observed_at);

            CREATE TABLE IF NOT EXISTS visual_observation_vector_entries (
                vector_entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                visual_observation_id TEXT NOT NULL UNIQUE,
                memory_set_id TEXT NOT NULL,
                text_hash TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_visual_observation_vectors_memory_set
            ON visual_observation_vector_entries(memory_set_id);

            CREATE VIRTUAL TABLE IF NOT EXISTS visual_observation_search_index
            USING fts5(
                visual_observation_id UNINDEXED,
                memory_set_id UNINDEXED,
                observed_at UNINDEXED,
                retention_status UNINDEXED,
                importance_score UNINDEXED,
                source_kind UNINDEXED,
                source_label UNINDEXED,
                search_text,
                tokenize = 'unicode61'
            );

            CREATE TABLE IF NOT EXISTS daily_visual_digests (
                digest_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                local_date TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                result_status TEXT NOT NULL,
                record_count INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_visual_digests_memory_date
            ON daily_visual_digests(memory_set_id, local_date);

            CREATE INDEX IF NOT EXISTS idx_daily_visual_digests_memory_finished
            ON daily_visual_digests(memory_set_id, finished_at);

            CREATE TABLE IF NOT EXISTS activity_states (
                activity_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                actor_ref TEXT NOT NULL,
                activity_label TEXT NOT NULL,
                status TEXT NOT NULL,
                confidence REAL NOT NULL,
                salience REAL NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_activity_states_memory_set_expires_at
            ON activity_states(memory_set_id, expires_at, salience, updated_at);

            CREATE INDEX IF NOT EXISTS idx_activity_states_current
            ON activity_states(memory_set_id, actor_ref, status, updated_at);

            CREATE TABLE IF NOT EXISTS episodes (
                episode_id TEXT PRIMARY KEY,
                cycle_id TEXT NOT NULL UNIQUE,
                memory_set_id TEXT NOT NULL,
                episode_type TEXT NOT NULL,
                episode_series_id TEXT,
                primary_scope_type TEXT NOT NULL,
                primary_scope_key TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                outcome_text TEXT,
                open_loops_json TEXT NOT NULL,
                has_open_loops INTEGER NOT NULL DEFAULT 0,
                salience REAL NOT NULL,
                formed_at TEXT NOT NULL,
                linked_event_ids_json TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_episodes_memory_set_formed_at
            ON episodes(memory_set_id, formed_at);

            CREATE INDEX IF NOT EXISTS idx_episodes_scope_recent
            ON episodes(memory_set_id, primary_scope_type, primary_scope_key, formed_at);

            CREATE INDEX IF NOT EXISTS idx_episodes_open_loops_recent
            ON episodes(memory_set_id, has_open_loops, formed_at);

            CREATE TABLE IF NOT EXISTS memory_units (
                memory_unit_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                memory_type TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                subject_ref TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object_ref_or_value TEXT,
                summary_text TEXT NOT NULL,
                status TEXT NOT NULL,
                commitment_state TEXT,
                confidence REAL NOT NULL,
                salience REAL NOT NULL,
                formed_at TEXT NOT NULL,
                last_confirmed_at TEXT,
                valid_from TEXT,
                valid_to TEXT,
                evidence_event_ids_json TEXT NOT NULL,
                qualifiers_json TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_memory_units_compare_key
            ON memory_units(memory_set_id, memory_type, scope_type, scope_key, subject_ref, predicate);

            CREATE INDEX IF NOT EXISTS idx_memory_units_scope_status
            ON memory_units(memory_set_id, scope_type, status, salience);

            CREATE TABLE IF NOT EXISTS entity_registry (
                entity_ref TEXT NOT NULL,
                memory_set_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                display_name TEXT NOT NULL,
                aliases_json TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                confidence REAL NOT NULL,
                salience REAL NOT NULL,
                evidence_event_ids_json TEXT NOT NULL,
                supporting_memory_unit_ids_json TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (memory_set_id, entity_ref)
            );

            CREATE INDEX IF NOT EXISTS idx_entity_registry_recent
            ON entity_registry(memory_set_id, entity_type, last_seen_at, salience);

            CREATE TABLE IF NOT EXISTS entity_aliases (
                memory_set_id TEXT NOT NULL,
                alias_key TEXT NOT NULL,
                entity_ref TEXT NOT NULL,
                alias_text TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                confidence REAL NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (memory_set_id, alias_key, entity_ref)
            );

            CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup
            ON entity_aliases(memory_set_id, alias_key, confidence, updated_at);

            CREATE INDEX IF NOT EXISTS idx_entity_aliases_entity
            ON entity_aliases(memory_set_id, entity_ref);

            CREATE TABLE IF NOT EXISTS revisions (
                revision_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                memory_unit_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                operation TEXT NOT NULL,
                related_memory_unit_ids_json TEXT NOT NULL,
                before_snapshot_json TEXT,
                after_snapshot_json TEXT,
                reason TEXT NOT NULL,
                evidence_event_ids_json TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_revisions_memory_unit_occurred_at
            ON revisions(memory_unit_id, occurred_at);

            CREATE INDEX IF NOT EXISTS idx_revisions_memory_set_occurred_at
            ON revisions(memory_set_id, occurred_at);

            CREATE TABLE IF NOT EXISTS memory_links (
                memory_link_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                source_memory_unit_id TEXT NOT NULL,
                target_memory_unit_id TEXT NOT NULL,
                label TEXT NOT NULL,
                confidence REAL NOT NULL,
                evidence_revision_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_links_identity
            ON memory_links(memory_set_id, source_memory_unit_id, target_memory_unit_id, label);

            CREATE INDEX IF NOT EXISTS idx_memory_links_source
            ON memory_links(memory_set_id, source_memory_unit_id, updated_at);

            CREATE INDEX IF NOT EXISTS idx_memory_links_target
            ON memory_links(memory_set_id, target_memory_unit_id, updated_at);

            CREATE TABLE IF NOT EXISTS relation_index (
                relation_index_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                target_ref TEXT NOT NULL,
                relation_predicate TEXT NOT NULL,
                supporting_memory_unit_ids_json TEXT NOT NULL,
                supporting_memory_link_ids_json TEXT NOT NULL,
                derived_status TEXT NOT NULL,
                confidence REAL NOT NULL,
                salience REAL NOT NULL,
                last_evidence_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_relation_index_identity
            ON relation_index(memory_set_id, source_ref, target_ref, relation_predicate);

            CREATE INDEX IF NOT EXISTS idx_relation_index_source_recall
            ON relation_index(memory_set_id, source_ref, derived_status, salience, last_evidence_at);

            CREATE INDEX IF NOT EXISTS idx_relation_index_target_recall
            ON relation_index(memory_set_id, target_ref, derived_status, salience, last_evidence_at);

            CREATE TABLE IF NOT EXISTS episode_affects (
                episode_affect_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                episode_id TEXT NOT NULL,
                target_scope_type TEXT NOT NULL,
                target_scope_key TEXT NOT NULL,
                affect_label TEXT NOT NULL,
                intensity REAL NOT NULL,
                confidence REAL NOT NULL,
                observed_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_episode_affects_memory_set_observed_at
            ON episode_affects(memory_set_id, observed_at);

            CREATE INDEX IF NOT EXISTS idx_episode_affects_episode_id
            ON episode_affects(episode_id);

            CREATE INDEX IF NOT EXISTS idx_episode_affects_scope_recent
            ON episode_affects(memory_set_id, target_scope_type, target_scope_key, observed_at);

            CREATE TABLE IF NOT EXISTS mood_state (
                mood_state_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL UNIQUE,
                confidence REAL NOT NULL,
                observed_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS affect_state (
                affect_state_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                target_scope_type TEXT NOT NULL,
                target_scope_key TEXT NOT NULL,
                affect_label TEXT NOT NULL,
                intensity REAL NOT NULL,
                confidence REAL NOT NULL,
                observed_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_affect_state_identity
            ON affect_state(memory_set_id, target_scope_type, target_scope_key, affect_label);

            CREATE INDEX IF NOT EXISTS idx_affect_state_scope_recent
            ON affect_state(memory_set_id, target_scope_type, target_scope_key, updated_at);

            CREATE TABLE IF NOT EXISTS vector_index_entries (
                vector_entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_set_id TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                source_id TEXT NOT NULL,
                source_text TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                source_type TEXT NOT NULL,
                status TEXT NOT NULL,
                salience REAL NOT NULL,
                has_open_loops INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                text_hash TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_vector_index_entries_source
            ON vector_index_entries(memory_set_id, source_kind, source_id);

            CREATE INDEX IF NOT EXISTS idx_vector_index_entries_scope
            ON vector_index_entries(memory_set_id, source_kind, scope_type, scope_key, status, salience);

            CREATE TABLE IF NOT EXISTS reflection_runs (
                reflection_run_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                result_status TEXT NOT NULL,
                trigger_reasons_json TEXT NOT NULL,
                source_episode_ids_json TEXT NOT NULL,
                affected_memory_unit_ids_json TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_reflection_runs_memory_set_finished_at
            ON reflection_runs(memory_set_id, finished_at);

            CREATE TABLE IF NOT EXISTS memory_postprocess_jobs (
                cycle_id TEXT PRIMARY KEY,
                memory_set_id TEXT NOT NULL,
                queued_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                result_status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_memory_postprocess_jobs_status_queued_at
            ON memory_postprocess_jobs(result_status, queued_at);

            CREATE INDEX IF NOT EXISTS idx_memory_postprocess_jobs_memory_set_status
            ON memory_postprocess_jobs(memory_set_id, result_status, queued_at);
            """
        )
