from __future__ import annotations

import json
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

from otomekairo.memory.drive_state import DRIVE_MAX_ACTIVE, INTEREST_DRIVE_KIND
from otomekairo.memory.utils import now_iso, parse_iso, stable_json
from otomekairo.store.affect import StoreAffectMixin
from otomekairo.store.activity import StoreActivityMixin
from otomekairo.store.clone import StoreCloneMixin
from otomekairo.store.config import ConfigStore
from otomekairo.store.cycle import StoreCycleMixin
from otomekairo.store.entity_registry import StoreEntityRegistryMixin
from otomekairo.store.event_evidence import StoreEventEvidenceMixin
from otomekairo.store.identifiers import StoreIdentifierMixin
from otomekairo.store.memory_links import StoreMemoryLinksMixin
from otomekairo.store.persons import StorePersonsMixin
from otomekairo.store.relation_index import StoreRelationIndexMixin
from otomekairo.store.runtime_sessions import StoreRuntimeSessionMixin
from otomekairo.store.schema import MEMORY_DB_FILE_NAME, StoreSchemaMixin
from otomekairo.store.vector import StoreVectorMixin
from otomekairo.store.visual import StoreVisualMixin
from otomekairo.store.visual_vector import StoreVisualVectorMixin


# 保存
class SQLiteMemoryStore(
    StoreIdentifierMixin,
    StorePersonsMixin,
    StoreRuntimeSessionMixin,
    StoreCycleMixin,
    StoreEventEvidenceMixin,
    StoreMemoryLinksMixin,
    StoreRelationIndexMixin,
    StoreEntityRegistryMixin,
    StoreAffectMixin,
    StoreActivityMixin,
    StoreCloneMixin,
    StoreVectorMixin,
    StoreVisualMixin,
    StoreVisualVectorMixin,
    StoreSchemaMixin,
):
    def __init__(self, root_dir: Path) -> None:
        # パス群
        self.root_dir = root_dir
        self.memory_db_path = root_dir / MEMORY_DB_FILE_NAME
        self._memory_db_lock = threading.Lock()

        # 初期化
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._initialize_memory_db()
        self.ensure_visual_observation_search_index()

    @staticmethod
    def _escape_like_term(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def upsert_reflection_run(self, *, reflection_run: dict[str, Any]) -> None:
        # トランザクション
        with self._memory_db() as conn:
            self._insert_reflection_run(conn, reflection_run)

    def upsert_memory_postprocess_job(self, *, job: dict[str, Any]) -> None:
        # トランザクション
        with self._memory_db() as conn:
            self._insert_memory_postprocess_job(conn, job)

    def claim_memory_postprocess_job(self, *, cycle_id: str, started_at: str) -> dict[str, Any] | None:
        # 集合削除と同じトランザクション境界で、待機中のjobを実行中へ移す。
        with self._memory_db() as conn:
            row = conn.execute(
                "SELECT payload_json FROM memory_postprocess_jobs "
                "WHERE cycle_id = ? AND result_status = 'queued'",
                (cycle_id,),
            ).fetchone()
            if row is None:
                return None
            started_job = {
                **json.loads(row["payload_json"]),
                "started_at": started_at,
                "finished_at": None,
                "result_status": "running",
            }
            self._insert_memory_postprocess_job(conn, started_job)
            return started_job

    def list_memory_postprocess_jobs(
        self,
        *,
        result_statuses: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        # Query部品群
        clauses: list[str] = []
        params: list[Any] = []
        if result_statuses:
            placeholders = ", ".join("?" for _ in result_statuses)
            clauses.append(f"result_status IN ({placeholders})")
            params.extend(result_statuses)

        query = """
            SELECT payload_json
            FROM memory_postprocess_jobs
        """
        if clauses:
            query += f"\nWHERE {' AND '.join(clauses)}"
        query += "\nORDER BY queued_at ASC, rowid ASC"

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, params).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def count_memory_postprocess_jobs(
        self,
        *,
        result_statuses: list[str] | None = None,
    ) -> int:
        # Query部品群
        clauses: list[str] = []
        params: list[Any] = []
        if result_statuses:
            placeholders = ", ".join("?" for _ in result_statuses)
            clauses.append(f"result_status IN ({placeholders})")
            params.extend(result_statuses)

        query = """
            SELECT COUNT(*)
            FROM memory_postprocess_jobs
        """
        if clauses:
            query += f"\nWHERE {' AND '.join(clauses)}"

        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(query, params).fetchone()

        # 結果
        return int(row[0]) if row is not None else 0

    def get_memory_postprocess_job(self, cycle_id: str) -> dict[str, Any] | None:
        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM memory_postprocess_jobs
                WHERE cycle_id = ?
                """,
                (cycle_id,),
            ).fetchone()

        # 結果
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def list_recent_memory_revision_targets_for_correction(
        self,
        *,
        memory_set_id: str,
        before_finished_at: str,
        exclude_cycle_id: str,
        cycle_limit: int,
        limit: int,
        candidate_memory_unit_ids: list[str],
    ) -> list[dict[str, Any]]:
        # 入力検証
        if cycle_limit <= 0 or limit <= 0:
            return []
        recalled_ids = list(dict.fromkeys(
            value for value in candidate_memory_unit_ids if isinstance(value, str) and value
        ))

        # トランザクション
        with self._memory_db_read() as conn:
            cycle_rows = conn.execute(
                """
                SELECT cycle_id, trigger_kind, started_at, finished_at
                FROM cycle_summaries
                WHERE selected_memory_set_id = ?
                  AND cycle_id != ?
                  AND failed = 0
                  AND finished_at <= ?
                ORDER BY started_at DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, exclude_cycle_id, before_finished_at, cycle_limit),
            ).fetchall()
            if not cycle_rows and not recalled_ids:
                return []

            cycle_payloads = [
                {
                    "cycle_id": row["cycle_id"],
                    "trigger_kind": row["trigger_kind"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                }
                for row in cycle_rows
            ]
            cycle_by_id = {cycle["cycle_id"]: cycle for cycle in cycle_payloads}
            recent_cycle_ids = list(cycle_by_id)
            placeholders = ", ".join("?" for _ in recent_cycle_ids)

            event_rows = conn.execute(
                f"""
                SELECT event_id, cycle_id
                FROM events
                WHERE memory_set_id = ?
                  AND cycle_id IN ({placeholders})
                """,
                (memory_set_id, *recent_cycle_ids),
            ).fetchall() if recent_cycle_ids else []
            event_cycle_ids = {
                row["event_id"]: row["cycle_id"]
                for row in event_rows
            }

            recalled_rows = []
            if recalled_ids:
                recalled_placeholders = ", ".join("?" for _ in recalled_ids)
                recalled_rows_raw = conn.execute(
                    f"""
                    SELECT
                        revision_payload_json,
                        unit_payload_json,
                        operation,
                        occurred_at,
                        memory_unit_id
                    FROM (
                        SELECT
                            rev.payload_json AS revision_payload_json,
                            unit.payload_json AS unit_payload_json,
                            rev.operation AS operation,
                            rev.occurred_at AS occurred_at,
                            rev.memory_unit_id AS memory_unit_id,
                            ROW_NUMBER() OVER (
                                PARTITION BY rev.memory_unit_id
                                ORDER BY rev.occurred_at DESC, rev.rowid DESC
                            ) AS row_num
                        FROM revisions AS rev
                        JOIN memory_units AS unit
                          ON unit.memory_set_id = rev.memory_set_id
                         AND unit.memory_unit_id = rev.memory_unit_id
                        WHERE rev.memory_set_id = ?
                          AND rev.memory_unit_id IN ({recalled_placeholders})
                          AND rev.occurred_at < ?
                    )
                    WHERE row_num = 1
                    """,
                    (memory_set_id, *recalled_ids, before_finished_at),
                ).fetchall()
                recalled_by_id = {row["memory_unit_id"]: row for row in recalled_rows_raw}
                recalled_rows = [
                    recalled_by_id[unit_id]
                    for unit_id in recalled_ids
                    if unit_id in recalled_by_id
                ]

            revision_rows = conn.execute(
                """
                SELECT
                    rev.payload_json AS revision_payload_json,
                    unit.payload_json AS unit_payload_json,
                    rev.operation AS operation,
                    rev.occurred_at AS occurred_at
                FROM revisions AS rev
                JOIN memory_units AS unit
                  ON unit.memory_set_id = rev.memory_set_id
                 AND unit.memory_unit_id = rev.memory_unit_id
                WHERE rev.memory_set_id = ?
                  AND rev.occurred_at < ?
                ORDER BY rev.occurred_at DESC, rev.rowid DESC
                LIMIT ?
                """,
                (memory_set_id, before_finished_at, max(limit * 8, 32)),
            ).fetchall()

            # 最新revisionだけを候補にする。
            targets: list[dict[str, Any]] = []
            seen_memory_unit_ids: set[str] = set()
            for row in [*recalled_rows, *revision_rows]:
                revision = json.loads(row["revision_payload_json"])
                unit = json.loads(row["unit_payload_json"])
                memory_unit_id = revision.get("memory_unit_id")
                if not isinstance(memory_unit_id, str) or not memory_unit_id:
                    continue
                if memory_unit_id in seen_memory_unit_ids:
                    continue
                seen_memory_unit_ids.add(memory_unit_id)
                # 最新の訂正済み履歴を飛ばして古い誤更新を再提示しない。
                if row["operation"] not in {"create", "reinforce", "refine", "supersede", "revoke", "dormant"}:
                    continue

                source_cycle_ids = self._revision_source_cycle_ids(
                    revision=revision,
                    unit=unit,
                    event_cycle_ids=event_cycle_ids,
                    cycle_by_id=cycle_by_id,
                )
                if not source_cycle_ids and memory_unit_id in recalled_ids:
                    source_cycle_ids = [
                        cycle_id for cycle_id in unit.get("evidence_cycle_ids", [])
                        if isinstance(cycle_id, str) and cycle_id
                    ]
                if not source_cycle_ids:
                    continue

                targets.append(
                    {
                        "memory_unit": unit,
                        "revision": revision,
                        "operation": row["operation"],
                        "occurred_at": row["occurred_at"],
                        "source_cycle_ids": source_cycle_ids,
                        "source_cycles": [
                            cycle_by_id[cycle_id]
                            for cycle_id in source_cycle_ids
                            if cycle_id in cycle_by_id
                        ],
                        "related_memory_units": [],
                    }
                )
                if len(targets) >= limit:
                    break

            all_related_ids = [
                related_id
                for target in targets
                for related_id in target["revision"].get("related_memory_unit_ids", [])
                if isinstance(related_id, str) and related_id
            ]
            if all_related_ids:
                related_units = self._load_memory_units_by_id(
                    conn,
                    memory_set_id=memory_set_id,
                    memory_unit_ids=all_related_ids,
                )
                related_by_id = {
                    unit_payload["memory_unit_id"]: unit_payload
                    for unit_payload in related_units
                    if isinstance(unit_payload.get("memory_unit_id"), str)
                }
                for target in targets:
                    seen_related: set[str] = set()
                    ordered_related: list[dict[str, Any]] = []
                    for related_id in target["revision"].get("related_memory_unit_ids", []):
                        if (
                            isinstance(related_id, str)
                            and related_id in related_by_id
                            and related_id not in seen_related
                        ):
                            seen_related.add(related_id)
                            ordered_related.append(related_by_id[related_id])
                    target["related_memory_units"] = ordered_related

        # 結果
        return targets

    def _revision_source_cycle_ids(
        self,
        *,
        revision: dict[str, Any],
        unit: dict[str, Any],
        event_cycle_ids: dict[str, str],
        cycle_by_id: dict[str, dict[str, Any]],
    ) -> list[str]:
        # revision の根拠 event から cycle を復元する。
        source_cycle_ids: list[str] = []
        for event_id in revision.get("evidence_event_ids", []):
            if not isinstance(event_id, str):
                continue
            cycle_id = event_cycle_ids.get(event_id)
            if cycle_id in cycle_by_id and cycle_id not in source_cycle_ids:
                source_cycle_ids.append(cycle_id)

        # revision の event から cycle が取れないときは、unit に残した cycle ids を使う。
        if not source_cycle_ids:
            for cycle_id in unit.get("evidence_cycle_ids", []):
                if isinstance(cycle_id, str) and cycle_id in cycle_by_id and cycle_id not in source_cycle_ids:
                    source_cycle_ids.append(cycle_id)

        # 結果
        return source_cycle_ids

    def _load_memory_units_by_id(
        self,
        conn: sqlite3.Connection,
        *,
        memory_set_id: str,
        memory_unit_ids: list[Any],
    ) -> list[dict[str, Any]]:
        # 正規化
        normalized_ids: list[str] = []
        for value in memory_unit_ids:
            if isinstance(value, str) and value and value not in normalized_ids:
                normalized_ids.append(value)
        if not normalized_ids:
            return []

        # クエリ
        placeholders = ", ".join("?" for _ in normalized_ids)
        rows = conn.execute(
            f"""
            SELECT payload_json
            FROM memory_units
            WHERE memory_set_id = ?
              AND memory_unit_id IN ({placeholders})
            """,
            (memory_set_id, *normalized_ids),
        ).fetchall()
        units_by_id = {
            payload["memory_unit_id"]: payload
            for payload in (json.loads(row["payload_json"]) for row in rows)
            if isinstance(payload.get("memory_unit_id"), str)
        }
        return [
            units_by_id[memory_unit_id]
            for memory_unit_id in normalized_ids
            if memory_unit_id in units_by_id
        ]

    def list_memory_units_by_id(
        self,
        *,
        memory_set_id: str,
        memory_unit_ids: list[Any],
    ) -> list[dict[str, Any]]:
        # ID 指定で memory_units を読み込む。
        with self._memory_db_read() as conn:
            return self._load_memory_units_by_id(
                conn,
                memory_set_id=memory_set_id,
                memory_unit_ids=memory_unit_ids,
            )

    def list_cycle_summaries(self, limit: int) -> list[dict[str, Any]]:
        # 一覧俯瞰用に、入力・結果・判断理由を trace から投影して載せる。
        # 保存済み cycle_summary に無い過去行でも、trace があれば同じ shape で返す。
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT
                    s.payload_json AS summary_json,
                    json_extract(t.payload_json, '$.input_trace.input_summary') AS input_summary,
                    COALESCE(
                        json_extract(t.payload_json, '$.result_trace.speech_summary'),
                        json_extract(t.payload_json, '$.result_trace.internal_failure_summary'),
                        json_extract(t.payload_json, '$.result_trace.pending_intent_summary.intent_summary'),
                        json_extract(t.payload_json, '$.result_trace.pending_intent_summary.summary_text'),
                        json_extract(t.payload_json, '$.result_trace.capability_request_summary.goal_summary'),
                        json_extract(t.payload_json, '$.result_trace.capability_request_summary.summary_text'),
                        json_extract(t.payload_json, '$.result_trace.capability_request_summary.capability_id'),
                        json_extract(t.payload_json, '$.result_trace.noop_reason_summary')
                    ) AS outcome_summary,
                    COALESCE(
                        json_extract(t.payload_json, '$.decision_trace.reason_summary'),
                        json_extract(t.payload_json, '$.result_trace.trigger_compact_summary.decision_summary.reason_summary'),
                        json_extract(t.payload_json, '$.result_trace.noop_reason_summary'),
                        json_extract(t.payload_json, '$.result_trace.internal_failure_summary')
                    ) AS reason_summary
                FROM cycle_summaries AS s
                LEFT JOIN cycle_traces AS t ON t.cycle_id = s.cycle_id
                ORDER BY s.started_at DESC, s.rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        summaries: list[dict[str, Any]] = []
        for row in rows:
            summary = json.loads(row["summary_json"])
            if not isinstance(summary, dict):
                continue
            # 一覧 shape は保存済み要約を正とし、俯瞰用本文は trace 投影で揃える。
            if isinstance(row["input_summary"], str) and row["input_summary"].strip():
                summary["input_summary"] = row["input_summary"].strip()
            if isinstance(row["outcome_summary"], str) and row["outcome_summary"].strip():
                summary["outcome_summary"] = row["outcome_summary"].strip()
            if isinstance(row["reason_summary"], str) and row["reason_summary"].strip():
                summary["reason_summary"] = row["reason_summary"].strip()
            summaries.append(summary)
        return summaries

    def get_cycle_trace(self, cycle_id: str) -> dict[str, Any] | None:
        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM cycle_traces
                WHERE cycle_id = ?
                """,
                (cycle_id,),
            ).fetchone()

        # 結果
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def list_interest_states(
        self,
        *,
        memory_set_id: str,
        current_time: str,
        persona_key: str,
        limit: int = DRIVE_MAX_ACTIVE,
    ) -> list[dict[str, Any]]:
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM interest_states
                WHERE memory_set_id = ?
                  AND persona_key = ?
                  AND expires_at > ?
                ORDER BY salience DESC, updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, persona_key, current_time, limit),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def list_active_commitments(
        self,
        *,
        memory_set_id: str,
        current_time: str,
        limit: int = 96,
    ) -> list[dict[str, Any]]:
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM memory_units
                WHERE memory_set_id = ?
                  AND memory_type = 'commitment'
                  AND status IN ('inferred', 'confirmed')
                  AND commitment_state IN ('open', 'waiting_confirmation', 'on_hold')
                  AND (valid_to IS NULL OR valid_to > ?)
                ORDER BY salience DESC, COALESCE(last_confirmed_at, formed_at) DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, current_time, limit),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def _apply_interest_updates(
        self,
        conn: sqlite3.Connection,
        *,
        episode: dict[str, Any],
        persona_key: str,
        updates: list[dict[str, Any]],
        rejected: list[dict[str, Any]],
    ) -> dict[str, Any]:
        applied = []
        memory_set_id = episode["memory_set_id"]
        cycle_id = episode["cycle_id"]
        updated_at = episode["formed_at"]
        for item in updates:
            operation = item["operation"]
            drive_id = item["drive_id"]
            if operation == "create":
                identity_key = stable_json([INTEREST_DRIVE_KIND, persona_key, cycle_id, item["item_index"]])
                recorded = conn.execute(
                    "SELECT 1 FROM internal_identities WHERE kind = 'drive' AND scope = ? AND identity_key = ?",
                    (memory_set_id, identity_key),
                ).fetchone()
                if recorded is not None:
                    continue
                drive_id = self._resolve_internal_id(conn, "drive", scope=memory_set_id, key=identity_key)
            else:
                row = conn.execute(
                    """
                    SELECT payload_json FROM interest_states
                    WHERE drive_id = ? AND memory_set_id = ? AND persona_key = ? AND expires_at > ?
                    """,
                    (drive_id, memory_set_id, persona_key, updated_at),
                ).fetchone()
                current = json.loads(row["payload_json"]) if row is not None else None
                if current is not None and current["source_cycle_id"] == cycle_id:
                    continue
                if current is None or (
                    current["updated_at"], current["source_cycle_id"]
                ) != (item["expected_updated_at"], item["expected_cycle_id"]):
                    rejected.append({
                        "operation": operation,
                        "item_index": item["item_index"],
                        "drive_id": drive_id,
                        "evidence_refs": item["supporting_evidence_refs"],
                        "reason": "対象の関心は既に変更されています。",
                    })
                    continue

            if operation == "end":
                conn.execute("DELETE FROM interest_states WHERE drive_id = ?", (drive_id,))
            else:
                self._insert_interest_state(conn, {
                    "drive_id": drive_id,
                    "memory_set_id": memory_set_id,
                    "drive_kind": INTEREST_DRIVE_KIND,
                    "persona_key": persona_key,
                    "focus_scope_type": item["focus_scope_type"],
                    "focus_scope_key": item["focus_scope_key"],
                    "related_scope_refs": [f"{item['focus_scope_type']}:{item['focus_scope_key']}"],
                    "summary_text": item["summary_text"],
                    "salience": item["salience"],
                    "reason_summary": item["reason_summary"],
                    "supporting_episode_id": episode["episode_id"],
                    "supporting_evidence_refs": item["supporting_evidence_refs"],
                    "supporting_evidence_event_ids": item["supporting_evidence_event_ids"],
                    "source_cycle_id": cycle_id,
                    "source_updated_at": item["source_updated_at"],
                    "updated_at": updated_at,
                    "expires_at": item["expires_at"],
                })
            applied.append({
                "operation": operation,
                "drive_id": drive_id,
                "evidence_refs": item["supporting_evidence_refs"],
                "reason_summary": item["reason_summary"],
            })

        if applied:
            conn.execute(
                """
                DELETE FROM interest_states
                WHERE memory_set_id = ?
                  AND (expires_at <= ? OR drive_id IN (
                    SELECT drive_id FROM interest_states
                    WHERE memory_set_id = ? AND persona_key = ? AND expires_at > ?
                    ORDER BY salience DESC, updated_at DESC, rowid DESC LIMIT -1 OFFSET ?
                  ))
                """,
                (memory_set_id, updated_at, memory_set_id, persona_key, updated_at, DRIVE_MAX_ACTIVE),
            )
        return {
            "result_status": "updated" if applied else ("rejected" if rejected else "no_change"),
            "applied": applied,
            "rejected": rejected,
        }

    def clear_interest_states(self, *, memory_set_ids: list[str]) -> None:
        with self._memory_db() as conn:
            conn.executemany(
                "DELETE FROM interest_states WHERE memory_set_id = ?",
                [(memory_set_id,) for memory_set_id in memory_set_ids],
            )

    def get_ongoing_action(
        self,
        *,
        memory_set_id: str,
        current_time: str,
    ) -> dict[str, Any] | None:
        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM ongoing_actions
                WHERE memory_set_id = ?
                  AND expires_at > ?
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 1
                """,
                (memory_set_id, current_time),
            ).fetchone()

        # 結果
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def upsert_ongoing_action(self, *, ongoing_action: dict[str, Any]) -> None:
        # トランザクション
        with self._memory_db() as conn:
            self._insert_ongoing_action(conn, ongoing_action)

    def get_autonomous_run(self, *, run_id: str) -> dict[str, Any] | None:
        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM autonomous_runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()

        # 結果
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def list_autonomous_runs(
        self,
        *,
        memory_set_id: str,
        statuses: list[str] | None = None,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        # Query部品群
        clauses = ["memory_set_id = ?"]
        params: list[Any] = [memory_set_id]
        if statuses:
            normalized_statuses = [
                status
                for status in statuses
                if isinstance(status, str) and status.strip()
            ]
            if normalized_statuses:
                placeholders = ", ".join("?" for _ in normalized_statuses)
                clauses.append(f"status IN ({placeholders})")
                params.extend(normalized_statuses)
        query = f"""
            SELECT payload_json
            FROM autonomous_runs
            WHERE {" AND ".join(clauses)}
            ORDER BY updated_at DESC, rowid DESC
        """
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(int(limit), 1))

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, params).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def list_due_autonomous_runs(
        self,
        *,
        memory_set_id: str,
        current_time: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        # active は即時 due、waiting_timer は next_run_at 到来時に due として扱う。
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM autonomous_runs
                WHERE memory_set_id = ?
                  AND (
                    status = 'active'
                    OR (
                      status = 'waiting_timer'
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= ?
                    )
                  )
                ORDER BY
                  CASE WHEN next_run_at IS NULL THEN updated_at ELSE next_run_at END ASC,
                  rowid ASC
                LIMIT ?
                """,
                (memory_set_id, current_time, max(int(limit), 1)),
            ).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def upsert_autonomous_run(self, *, autonomous_run: dict[str, Any]) -> None:
        # トランザクション
        with self._memory_db() as conn:
            self._insert_autonomous_run(conn, autonomous_run)

    def list_world_states(
        self,
        *,
        memory_set_id: str,
        current_time: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM world_states
                WHERE memory_set_id = ?
                  AND expires_at > ?
                ORDER BY salience DESC, updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, current_time, limit),
            ).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def refresh_world_states(
        self,
        *,
        memory_set_id: str,
        current_time: str,
        world_states: list[dict[str, Any]],
        max_active: int,
    ) -> dict[str, int]:
        # トランザクション
        with self._memory_db() as conn:
            expired_cursor = conn.execute(
                """
                DELETE FROM world_states
                WHERE memory_set_id = ?
                  AND expires_at <= ?
                """,
                (memory_set_id, current_time),
            )
            expired_count = max(int(expired_cursor.rowcount or 0), 0)
            replaced_count = 0
            inserted_count = 0

            for record in world_states:
                replaced_count += self._delete_conflicting_world_states(
                    conn,
                    memory_set_id=memory_set_id,
                    record=record,
                )
                self._insert_world_state(conn, record)
                inserted_count += 1

            dropped_count = 0
            if max_active > 0:
                rows = conn.execute(
                    """
                    SELECT world_state_id
                    FROM world_states
                    WHERE memory_set_id = ?
                      AND expires_at > ?
                    ORDER BY salience DESC, updated_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (memory_set_id, current_time, max_active),
                ).fetchall()
                drop_ids = [row["world_state_id"] for row in rows]
                if drop_ids:
                    placeholders = ", ".join("?" for _ in drop_ids)
                    conn.execute(
                        f"DELETE FROM world_states WHERE world_state_id IN ({placeholders})",
                        drop_ids,
                    )
                    dropped_count = len(drop_ids)

        # 結果
        return {
            "expired_count": expired_count,
            "updated_count": inserted_count,
            "replaced_count": replaced_count,
            "dropped_count": dropped_count,
        }

    def _delete_conflicting_world_states(
        self,
        conn: sqlite3.Connection,
        *,
        memory_set_id: str,
        record: dict[str, Any],
    ) -> int:
        rows = conn.execute(
            """
            SELECT world_state_id, payload_json
            FROM world_states
            WHERE memory_set_id = ?
              AND state_type = ?
            """,
            (memory_set_id, record["state_type"]),
        ).fetchall()
        delete_ids: list[str] = []
        for row in rows:
            existing = json.loads(row["payload_json"])
            if self._world_state_records_conflict(existing=existing, incoming=record):
                delete_ids.append(row["world_state_id"])
        if not delete_ids:
            return 0
        placeholders = ", ".join("?" for _ in delete_ids)
        conn.execute(
            f"DELETE FROM world_states WHERE world_state_id IN ({placeholders})",
            delete_ids,
        )
        return len(delete_ids)

    def _world_state_records_conflict(
        self,
        *,
        existing: dict[str, Any],
        incoming: dict[str, Any],
    ) -> bool:
        existing_key = str(existing.get("integration_key") or "").strip()
        incoming_key = str(incoming.get("integration_key") or "").strip()
        if existing_key and incoming_key:
            return existing_key == incoming_key
        return (
            existing.get("scope_type") == incoming.get("scope_type")
            and existing.get("scope_key") == incoming.get("scope_key")
        )

    def clear_world_states(self, *, memory_set_id: str) -> None:
        # トランザクション
        with self._memory_db() as conn:
            conn.execute("DELETE FROM world_states WHERE memory_set_id = ?", (memory_set_id,))

    def invalidate_observation_states(self, *, memory_set_id: str, sources: list[tuple[str, str | None]]) -> None:
        with self._memory_db() as conn:
            rows = conn.execute("SELECT world_state_id, payload_json FROM world_states WHERE memory_set_id = ?", (memory_set_id,)).fetchall()
            for row in rows:
                record = json.loads(row["payload_json"])
                identity = (record.get("observation_source_ref"), record.get("channel_id"))
                if identity in sources or any(channel is None and record.get("integration_key") == f"visual_context:{source}"
                                              for source, channel in sources):
                    conn.execute("DELETE FROM world_states WHERE world_state_id = ?", (row["world_state_id"],))

    def clear_ongoing_action(self, *, memory_set_id: str) -> None:
        # トランザクション
        with self._memory_db() as conn:
            conn.execute("DELETE FROM ongoing_actions WHERE memory_set_id = ?", (memory_set_id,))

    def get_latest_reflection_run(
        self,
        memory_set_id: str,
        *,
        result_status: str | None = None,
        result_statuses: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        # Query部品群
        clauses = ["memory_set_id = ?"]
        params: list[Any] = [memory_set_id]
        statuses = [
            value
            for value in (result_statuses or ((result_status,) if isinstance(result_status, str) and result_status else ()))
            if isinstance(value, str) and value
        ]
        if len(statuses) == 1:
            clauses.append("result_status = ?")
            params.append(statuses[0])
        elif statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"result_status IN ({placeholders})")
            params.extend(statuses)

        query = f"""
            SELECT payload_json
            FROM reflection_runs
            WHERE {" AND ".join(clauses)}
            ORDER BY finished_at DESC, rowid DESC
            LIMIT 1
        """

        # クエリ
        with self._memory_db_read() as conn:
            row = conn.execute(
                query,
                params,
            ).fetchone()

        # 結果
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def get_latest_self_profile_reflection_run(
        self,
        memory_set_id: str,
    ) -> dict[str, Any] | None:
        with self._memory_db_read() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM reflection_runs
                WHERE memory_set_id = ?
                  AND json_extract(payload_json, '$.self_profile_reflection.result_status') IN ('updated', 'no_change')
                ORDER BY finished_at DESC, rowid DESC
                LIMIT 1
                """,
                (memory_set_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def list_reflection_scopes_without_summary(self, memory_set_id: str) -> set[tuple[str, str]]:
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT json_extract(scope.value, '$.scope_type'), json_extract(scope.value, '$.scope_key')
                FROM reflection_runs AS run, json_each(run.payload_json, '$.summary_generation.no_summary_scopes') AS scope
                WHERE run.memory_set_id = ?
                """,
                (memory_set_id,),
            ).fetchall()
        return {(row[0], row[1]) for row in rows}

    def load_recent_turns(
        self,
        *,
        memory_set_id: str,
        interaction_ref: str,
        since_iso: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT event_id, cycle_id, role, text, interaction_ref, speaker_ref, participant_refs_json, created_at
                FROM events
                WHERE memory_set_id = ?
                  AND interaction_ref = ?
                  AND kind IN ('conversation_input', 'speech')
                  AND text IS NOT NULL
                  AND created_at >= ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, interaction_ref, since_iso, limit),
            ).fetchall()

        # 結果
        turns = [
            {
                "event_id": row["event_id"],
                "cycle_id": row["cycle_id"],
                "role": row["role"],
                "text": row["text"],
                "interaction_ref": row["interaction_ref"],
                "speaker_ref": row["speaker_ref"],
                "participant_refs": json.loads(row["participant_refs_json"]),
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]
        return turns

    def load_recent_interactions(
        self,
        *,
        memory_set_id: str,
        since_iso: str,
        limit_per_interaction: int,
    ) -> list[dict[str, Any]]:
        # 各場の取得枠を分け、発話の多い場が他の会話を押し出さないようにする。
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                WITH ranked AS (
                    SELECT event_id, cycle_id, role, text, interaction_ref, speaker_ref,
                           participant_refs_json, created_at, rowid AS event_order,
                           ROW_NUMBER() OVER (
                               PARTITION BY interaction_ref
                               ORDER BY created_at DESC, rowid DESC
                           ) AS turn_rank
                    FROM events
                    WHERE memory_set_id = ?
                      AND kind IN ('conversation_input', 'speech')
                      AND text IS NOT NULL
                      AND created_at >= ?
                )
                SELECT * FROM ranked WHERE turn_rank <= ?
                ORDER BY created_at, event_order
                """,
                (memory_set_id, since_iso, limit_per_interaction),
            ).fetchall()
        groups: dict[str | None, dict[str, Any]] = {}
        for row in rows:
            group = groups.setdefault(row["interaction_ref"], {
                "interaction_ref": row["interaction_ref"],
                "turns": [],
            })
            group["turns"].append({
                "event_id": row["event_id"],
                "cycle_id": row["cycle_id"],
                "role": row["role"],
                "text": row["text"],
                "speaker_ref": row["speaker_ref"],
                "participant_refs": json.loads(row["participant_refs_json"]),
                "created_at": row["created_at"],
            })
        return list(groups.values())

    def load_conversation_timeline(
        self,
        *,
        memory_set_id: str,
        before_iso: str,
        gap_minutes: int,
        interaction_ref: str | None = None,
        person_ref: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        if limit <= 0 or gap_minutes <= 0:
            raise ValueError("limit and gap_minutes must be positive.")
        if not interaction_ref and not person_ref:
            raise ValueError("A conversation timeline requires an interaction or person.")
        before_dt = parse_iso(before_iso)
        gap_threshold = timedelta(minutes=gap_minutes)
        clauses = [
            "memory_set_id = ?",
            "kind IN ('conversation_input', 'speech')",
            "text IS NOT NULL",
        ]
        params: list[Any] = [memory_set_id]
        self._append_evidence_scope(clauses, params, person_ref, interaction_ref)
        query = f"""
            SELECT created_at, kind, interaction_ref
            FROM events
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC, rowid DESC
        """
        sessions: list[dict[str, Any]] = []
        latest: dict[str, str] = {}
        previous = None
        previous_dt = None
        truncated = False
        with self._memory_db_read() as conn:
            for row in conn.execute(query, params):
                timestamp = row["created_at"]
                dt = parse_iso(timestamp)
                if dt >= before_dt:
                    continue
                side = "person" if row["kind"] == "conversation_input" else "self"
                latest.setdefault(side, timestamp)
                if (previous is None or previous["interaction_ref"] != row["interaction_ref"]
                        or previous_dt - dt > gap_threshold):
                    if len(sessions) < limit:
                        sessions.append({
                            "started_at": timestamp, "last_turn_at": timestamp,
                            "turn_count": 1, "participation": f"{side}_only",
                        })
                    else:
                        truncated = True
                else:
                    # 新しい順なので、話者が交替したときの新しい側がやり取りの成立時刻。
                    exchanged = previous["kind"] != row["kind"]
                    if exchanged:
                        latest.setdefault("exchange", previous["created_at"])
                    if not truncated:
                        session = sessions[-1]
                        session["started_at"] = timestamp
                        session["turn_count"] += 1
                        if exchanged:
                            session["participation"] = "two_way"
                # 一方的な発話が一覧を埋めても、最後の相互発話を見失わない。
                if truncated and "exchange" in latest:
                    break
                previous = row
                previous_dt = dt
        return {"sessions": sessions, "latest": latest, "truncated": truncated}

    def list_recent_observation_dates(
        self,
        *,
        memory_set_id: str,
        before_iso: str,
        limit: int = 7,
    ) -> list[str]:
        if limit <= 0:
            return []
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT substr(observed_at, 1, 10) AS local_date
                FROM visual_observation_records
                WHERE memory_set_id = ?
                  AND observed_at < ?
                  AND retention_status != 'excluded'
                ORDER BY local_date DESC
                LIMIT ?
                """,
                (memory_set_id, before_iso, limit),
            ).fetchall()
        return [str(row["local_date"]) for row in rows if row["local_date"]]

    def load_conversation_history(
        self,
        *,
        memory_set_id: str,
        interaction_ref: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM events
                WHERE memory_set_id = ?
                  AND interaction_ref = ?
                  AND kind IN ('conversation_input', 'speech')
                  AND text IS NOT NULL
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (memory_set_id, interaction_ref, limit),
            ).fetchall()

        messages = []
        for row in reversed(rows):
            event = json.loads(row["payload_json"])
            messages.append({
                "role": event["role"],
                "message": event["text"],
                "created_at": event["created_at"],
                "display_name": event.get("display_name"),
            })
        return messages

    def list_boundary_events_for_evidence(
        self,
        *,
        memory_set_id: str,
        target_actor: str,
        boundary: str,
        before_iso: str,
        limit: int,
        target_person_ref: str | None,
        target_interaction_ref: str | None,
    ) -> list[dict[str, Any]]:
        # 空
        if limit <= 0:
            return []

        # Query部品群
        clauses = ["memory_set_id = ?", "text IS NOT NULL", "created_at < ?"]
        params: list[Any] = [memory_set_id, before_iso]
        self._append_in_clause(clauses, params, "kind", self._event_kinds_for_actor(target_actor))
        roles = self._event_roles_for_actor(target_actor)
        if roles:
            self._append_in_clause(clauses, params, "role", roles)
        self._append_evidence_scope(clauses, params, target_person_ref, target_interaction_ref)
        direction = "ASC" if boundary == "first" else "DESC"

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                f"""
                SELECT event_id, cycle_id, memory_set_id, kind, role, text, created_at, payload_json,
                       interaction_ref, speaker_ref
                FROM events
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at {direction}, rowid {direction}
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()

        # 結果
        return [dict(row) for row in rows]

    def search_text_events_for_evidence(
        self,
        *,
        memory_set_id: str,
        target_actor: str,
        query_terms: list[str],
        before_iso: str,
        limit: int,
        target_person_ref: str | None,
        target_interaction_ref: str | None,
    ) -> list[dict[str, Any]]:
        # 空
        if limit <= 0:
            return []

        # Query部品群
        clauses = ["memory_set_id = ?", "text IS NOT NULL", "created_at < ?"]
        params: list[Any] = [memory_set_id, before_iso]
        self._append_in_clause(clauses, params, "kind", self._event_kinds_for_actor(target_actor))
        roles = self._event_roles_for_actor(target_actor)
        if roles:
            self._append_in_clause(clauses, params, "role", roles)
        self._append_evidence_scope(clauses, params, target_person_ref, target_interaction_ref)
        for term in query_terms:
            if not isinstance(term, str) or not term.strip():
                continue
            clauses.append("text LIKE ? ESCAPE '\\'")
            params.append(f"%{self._escape_like_term(term.strip())}%")

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                f"""
                SELECT event_id, cycle_id, memory_set_id, kind, role, text, created_at, payload_json,
                       interaction_ref, speaker_ref
                FROM events
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()

        # 結果
        return [dict(row) for row in rows]

    def list_cycle_events_for_evidence(
        self,
        *,
        memory_set_id: str,
        cycle_id: str,
        target_actor: str,
        limit: int,
        target_person_ref: str | None,
        target_interaction_ref: str | None,
    ) -> list[dict[str, Any]]:
        # 空
        if limit <= 0:
            return []

        # Query部品群
        clauses = ["memory_set_id = ?", "cycle_id = ?", "text IS NOT NULL"]
        params: list[Any] = [memory_set_id, cycle_id]
        self._append_in_clause(clauses, params, "kind", self._event_kinds_for_actor(target_actor))
        roles = self._event_roles_for_actor(target_actor)
        if roles:
            self._append_in_clause(clauses, params, "role", roles)
        self._append_evidence_scope(clauses, params, target_person_ref, target_interaction_ref)

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                f"""
                SELECT event_id, cycle_id, memory_set_id, kind, role, text, created_at, payload_json,
                       interaction_ref, speaker_ref
                FROM events
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()

        # 結果
        return [dict(row) for row in rows]

    def _append_evidence_scope(
        self,
        clauses: list[str],
        params: list[Any],
        person_ref: str | None,
        interaction_ref: str | None,
    ) -> None:
        if interaction_ref is not None:
            clauses.append("interaction_ref = ?")
            params.append(interaction_ref)
        if person_ref is not None:
            clauses.append(
                "(speaker_ref = ? OR (role = 'assistant' AND EXISTS "
                "(SELECT 1 FROM json_each(events.participant_refs_json) WHERE value = ?)))"
            )
            params.extend((person_ref, person_ref))

    def _append_in_clause(
        self,
        clauses: list[str],
        params: list[Any],
        column_name: str,
        values: tuple[str, ...],
    ) -> None:
        placeholders = ", ".join("?" for _ in values)
        clauses.append(f"{column_name} IN ({placeholders})")
        params.extend(values)

    def _event_kinds_for_actor(self, target_actor: str) -> tuple[str, ...]:
        if target_actor == "assistant":
            return ("speech",)
        if target_actor == "person":
            return ("conversation_input", "observation")
        return ("conversation_input", "observation", "speech")

    def _event_roles_for_actor(self, target_actor: str) -> tuple[str, ...]:
        if target_actor == "assistant":
            return ("assistant",)
        if target_actor == "person":
            return ("person",)
        return ()

    def count_cycle_summaries_since(
        self,
        *,
        memory_set_id: str,
        since_iso: str | None,
    ) -> int:
        # Query部品群
        clauses = ["selected_memory_set_id = ?", "failed = 0"]
        params: list[Any] = [memory_set_id]
        if isinstance(since_iso, str) and since_iso:
            clauses.append("started_at > ?")
            params.append(since_iso)

        query = f"""
            SELECT COUNT(*)
            FROM cycle_summaries
            WHERE {" AND ".join(clauses)}
        """

        # クエリ
        with self._memory_db_read() as conn:
            count = conn.execute(query, params).fetchone()[0]

        # 結果
        return int(count)

    def count_high_salience_episodes_since(
        self,
        *,
        memory_set_id: str,
        since_iso: str | None,
        salience_threshold: float,
    ) -> int:
        # Query部品群
        clauses = ["memory_set_id = ?", "salience >= ?"]
        params: list[Any] = [memory_set_id, salience_threshold]
        if isinstance(since_iso, str) and since_iso:
            clauses.append("formed_at > ?")
            params.append(since_iso)

        query = f"""
            SELECT COUNT(*)
            FROM episodes
            WHERE {" AND ".join(clauses)}
        """

        # クエリ
        with self._memory_db_read() as conn:
            count = conn.execute(query, params).fetchone()[0]

        # 結果
        return int(count)

    def find_memory_units_for_compare(
        self,
        *,
        memory_set_id: str,
        memory_type: str,
        scope_type: str,
        scope_key: str,
        subject_ref: str,
        predicate: str,
        limit: int = 5,
        pending_memory_units: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        pending = {unit["memory_unit_id"]: unit for unit in pending_memory_units or []}
        excluded = ""
        if pending:
            excluded = f"AND memory_unit_id NOT IN ({', '.join('?' for _ in pending)})"
        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                f"""
                SELECT payload_json
                FROM memory_units
                WHERE memory_set_id = ?
                  AND memory_type = ?
                  AND scope_type = ?
                  AND scope_key = ?
                  AND subject_ref = ?
                  AND predicate = ?
                  AND status NOT IN ('superseded', 'revoked')
                  {excluded}
                ORDER BY salience DESC, confidence DESC, formed_at DESC, rowid DESC
                LIMIT ?
                """,
                (
                    memory_set_id,
                    memory_type,
                    scope_type,
                    scope_key,
                    subject_ref,
                    predicate,
                    *pending,
                    limit,
                ),
            ).fetchall()

        # 結果
        records = [json.loads(row["payload_json"]) for row in rows]
        if not pending:
            return records
        # 同じ保存バッチで先行する訂正の結果を、通常更新の比較対象にする。
        criteria = {
            "memory_set_id": memory_set_id, "memory_type": memory_type,
            "scope_type": scope_type, "scope_key": scope_key,
            "subject_ref": subject_ref, "predicate": predicate,
        }
        projected = [
            unit for unit in pending.values()
            if unit["status"] not in {"superseded", "revoked"}
            and all(unit[key] == value for key, value in criteria.items())
        ]
        return sorted(
            [*projected, *records],
            key=lambda unit: (unit["salience"], unit["confidence"], unit["formed_at"]),
            reverse=True,
        )[:limit]

    def list_memory_units_for_recall(
        self,
        *,
        memory_set_id: str,
        current_time: str | None = None,
        scope_filters: list[tuple[str, str]] | None = None,
        scope_types: list[str] | None = None,
        include_memory_types: list[str] | None = None,
        exclude_memory_types: list[str] | None = None,
        statuses: list[str] | None = None,
        commitment_states: list[str] | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        # Query部品群
        effective_time = current_time or now_iso()
        clauses = ["memory_set_id = ?", "(valid_to IS NULL OR valid_to > ?)"]
        params: list[Any] = [memory_set_id, effective_time]

        # スコープFilters
        if scope_filters:
            scope_clauses: list[str] = []
            for scope_type, scope_key in scope_filters:
                scope_clauses.append("(scope_type = ? AND scope_key = ?)")
                params.extend([scope_type, scope_key])
            clauses.append("(" + " OR ".join(scope_clauses) + ")")

        # スコープTypes
        if scope_types:
            placeholders = ", ".join("?" for _ in scope_types)
            clauses.append(f"scope_type IN ({placeholders})")
            params.extend(scope_types)

        # Include記憶Types
        if include_memory_types:
            placeholders = ", ".join("?" for _ in include_memory_types)
            clauses.append(f"memory_type IN ({placeholders})")
            params.extend(include_memory_types)

        # Exclude記憶Types
        if exclude_memory_types:
            placeholders = ", ".join("?" for _ in exclude_memory_types)
            clauses.append(f"memory_type NOT IN ({placeholders})")
            params.extend(exclude_memory_types)

        # status群
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)

        # commitment状態群
        if commitment_states:
            placeholders = ", ".join("?" for _ in commitment_states)
            clauses.append(f"commitment_state IN ({placeholders})")
            params.extend(commitment_states)

        query = f"""
            SELECT payload_json
            FROM memory_units
            WHERE {" AND ".join(clauses)}
            ORDER BY salience DESC, confidence DESC, COALESCE(last_confirmed_at, formed_at) DESC, rowid DESC
            LIMIT ?
        """

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, (*params, limit)).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def list_memory_units_for_reflection(
        self,
        *,
        memory_set_id: str,
        current_time: str | None = None,
        statuses: list[str] | None = None,
        scope_types: list[str] | None = None,
        include_memory_types: list[str] | None = None,
        exclude_memory_types: list[str] | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        # Query部品群
        effective_time = current_time or now_iso()
        clauses = ["memory_set_id = ?", "(valid_to IS NULL OR valid_to > ?)"]
        params: list[Any] = [memory_set_id, effective_time]

        # status群
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)

        # スコープTypes
        if scope_types:
            placeholders = ", ".join("?" for _ in scope_types)
            clauses.append(f"scope_type IN ({placeholders})")
            params.extend(scope_types)

        # Include記憶Types
        if include_memory_types:
            placeholders = ", ".join("?" for _ in include_memory_types)
            clauses.append(f"memory_type IN ({placeholders})")
            params.extend(include_memory_types)

        # Exclude記憶Types
        if exclude_memory_types:
            placeholders = ", ".join("?" for _ in exclude_memory_types)
            clauses.append(f"memory_type NOT IN ({placeholders})")
            params.extend(exclude_memory_types)

        query = f"""
            SELECT payload_json
            FROM memory_units
            WHERE {" AND ".join(clauses)}
            ORDER BY COALESCE(last_confirmed_at, formed_at) DESC, salience DESC, rowid DESC
            LIMIT ?
        """

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, (*params, limit)).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def list_episodes_for_recall(
        self,
        *,
        memory_set_id: str,
        scope_filters: list[tuple[str, str]] | None = None,
        require_open_loops: bool = False,
        limit: int,
    ) -> list[dict[str, Any]]:
        # Query部品群
        clauses = ["memory_set_id = ?"]
        params: list[Any] = [memory_set_id]

        # スコープFilters
        if scope_filters:
            scope_clauses: list[str] = []
            for scope_type, scope_key in scope_filters:
                scope_clauses.append("(primary_scope_type = ? AND primary_scope_key = ?)")
                params.extend([scope_type, scope_key])
            clauses.append("(" + " OR ".join(scope_clauses) + ")")

        # 未完了ループ絞り込み
        if require_open_loops:
            clauses.append("has_open_loops = 1")

        query = f"""
            SELECT payload_json
            FROM episodes
            WHERE {" AND ".join(clauses)}
            ORDER BY has_open_loops DESC, salience DESC, formed_at DESC, rowid DESC
            LIMIT ?
        """

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, (*params, limit)).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def list_episodes_for_reflection(
        self,
        *,
        memory_set_id: str,
        since_iso: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        # Query部品群
        clauses = ["memory_set_id = ?"]
        params: list[Any] = [memory_set_id]
        if isinstance(since_iso, str) and since_iso:
            clauses.append("formed_at > ?")
            params.append(since_iso)

        query = f"""
            SELECT payload_json
            FROM episodes
            WHERE {" AND ".join(clauses)}
            ORDER BY formed_at DESC, salience DESC, rowid DESC
            LIMIT ?
        """

        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(query, (*params, limit)).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def list_recent_episodes_for_series(
        self,
        *,
        memory_set_id: str,
        primary_scope_type: str,
        primary_scope_key: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        # クエリ
        with self._memory_db_read() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM episodes
                WHERE memory_set_id = ?
                  AND primary_scope_type = ?
                  AND primary_scope_key = ?
                ORDER BY formed_at DESC, rowid DESC
                LIMIT ?
                """,
                (
                    memory_set_id,
                    primary_scope_type,
                    primary_scope_key,
                    limit,
                ),
            ).fetchall()

        # 結果
        return [json.loads(row["payload_json"]) for row in rows]

    def _insert_interest_state(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO interest_states (
                drive_id,
                memory_set_id,
                persona_key,
                salience,
                source_updated_at,
                updated_at,
                expires_at,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["drive_id"],
                record["memory_set_id"],
                record["persona_key"],
                record["salience"],
                record["source_updated_at"],
                record["updated_at"],
                record["expires_at"],
                self._to_json(record),
            ),
        )

    def _insert_ongoing_action(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO ongoing_actions (
                action_id,
                memory_set_id,
                status,
                updated_at,
                expires_at,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                record["action_id"],
                record["memory_set_id"],
                record["status"],
                record["updated_at"],
                record["expires_at"],
                self._to_json(record),
            ),
        )

    def _insert_autonomous_run(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO autonomous_runs (
                run_id,
                memory_set_id,
                status,
                next_run_at,
                waiting_request_id,
                created_at,
                updated_at,
                completed_at,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["run_id"],
                record["memory_set_id"],
                record["status"],
                record.get("next_run_at"),
                record.get("waiting_request_id"),
                record["created_at"],
                record["updated_at"],
                record.get("completed_at"),
                self._to_json(record),
            ),
        )

    def _insert_world_state(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO world_states (
                world_state_id,
                memory_set_id,
                state_type,
                scope_type,
                scope_key,
                salience,
                updated_at,
                expires_at,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["world_state_id"],
                record["memory_set_id"],
                record["state_type"],
                record["scope_type"],
                record["scope_key"],
                record["salience"],
                record["updated_at"],
                record["expires_at"],
                self._to_json(record),
            ),
        )

    def _insert_episode(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        record = self._preserve_stored_event_reference_integrity(conn, source_kind="episode", record=record)
        # 派生項目
        open_loops = record.get("open_loops", [])

        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO episodes (
                episode_id,
                cycle_id,
                memory_set_id,
                episode_type,
                episode_series_id,
                primary_scope_type,
                primary_scope_key,
                summary_text,
                outcome_text,
                open_loops_json,
                has_open_loops,
                salience,
                formed_at,
                linked_event_ids_json,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["episode_id"],
                record["cycle_id"],
                record["memory_set_id"],
                record["episode_type"],
                record.get("episode_series_id"),
                record["primary_scope_type"],
                record["primary_scope_key"],
                record["summary_text"],
                record.get("outcome_text"),
                self._to_json(open_loops),
                int(bool(open_loops)),
                record["salience"],
                record["formed_at"],
                self._to_json(record.get("linked_event_ids", [])),
                self._to_json(record),
            ),
        )

    def _insert_reflection_run(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO reflection_runs (
                reflection_run_id,
                memory_set_id,
                started_at,
                finished_at,
                result_status,
                trigger_reasons_json,
                source_episode_ids_json,
                affected_memory_unit_ids_json,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["reflection_run_id"],
                record["memory_set_id"],
                record["started_at"],
                record["finished_at"],
                record["result_status"],
                self._to_json(record.get("trigger_reasons", [])),
                self._to_json(record.get("source_episode_ids", [])),
                self._to_json(record.get("affected_memory_unit_ids", [])),
                self._to_json(record),
            ),
        )

    def _insert_memory_postprocess_job(self, conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        # 追加
        conn.execute(
            """
            INSERT OR REPLACE INTO memory_postprocess_jobs (
                cycle_id,
                memory_set_id,
                queued_at,
                started_at,
                finished_at,
                result_status,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["cycle_id"],
                record["memory_set_id"],
                record["queued_at"],
                record.get("started_at"),
                record.get("finished_at"),
                record["result_status"],
                self._to_json(record),
            ),
        )

    def _to_json(self, payload: Any) -> str:
        # 直列化
        return json.dumps(payload, ensure_ascii=False)

# ファサード
class FileStore:
    def __init__(self, root_dir: Path) -> None:
        # 依存関係
        self.root_dir = root_dir
        self.config_store = ConfigStore(root_dir)
        self.memory_store = SQLiteMemoryStore(root_dir)
        self.config_db_path = self.config_store.config_db_path
        self.memory_db_path = self.memory_store.memory_db_path

    def read_state(self) -> dict:
        # 委譲
        return self.config_store.read_state()

    def write_state(self, state: dict) -> None:
        # 委譲
        self.config_store.write_state(state)

    def __getattr__(self, name: str) -> Any:
        # 委譲
        return getattr(self.memory_store, name)
