from __future__ import annotations

import queue
import threading
from typing import Any

from otomekairo.llm.contexts import fresh_visual_observations_from_capability_view
from otomekairo.service.common import ServiceError, debug_log, format_debug_log_text
from otomekairo.service.config.locking import guard_memory_set_work


class ServiceMemoryMixin:
    def start_background_memory_postprocess_worker(self) -> None:
        # 既存
        with self._runtime_state_lock:
            if (
                self._background_memory_postprocess_thread is not None
                and self._background_memory_postprocess_thread.is_alive()
            ):
                return

            # 再起動時も incomplete job を拾い直せるよう、永続状態からキューを復元する。
            self._memory_postprocess_queue = queue.Queue()
            restored_jobs = self.store.list_memory_postprocess_jobs(
                result_statuses=["queued", "running"],
            )
            for job in restored_jobs:
                requeued_job = self._requeue_memory_postprocess_job(job)
                self._memory_postprocess_queue.put(requeued_job)

            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._background_memory_postprocess_loop,
                args=(stop_event,),
                name="otomekairo-background-memory-postprocess",
                daemon=True,
            )
            self._background_memory_postprocess_stop_event = stop_event
            self._background_memory_postprocess_thread = thread
            self._memory_postprocess_runtime_state["current_cycle_id"] = None

        # 開始
        thread.start()

    def stop_background_memory_postprocess_worker(self) -> None:
        # スナップショット
        with self._runtime_state_lock:
            stop_event = self._background_memory_postprocess_stop_event
            thread = self._background_memory_postprocess_thread
            self._background_memory_postprocess_stop_event = None
            self._background_memory_postprocess_thread = None
            self._memory_postprocess_runtime_state["current_cycle_id"] = None

        # 停止
        if stop_event is not None:
            stop_event.set()
        self._memory_postprocess_queue.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        debug_log("MemoryWorker", "stopped")

    def _requeue_memory_postprocess_job(self, job: dict[str, Any]) -> dict[str, Any]:
        # 再投入
        requeued_job = {
            **job,
            "started_at": None,
            "finished_at": None,
            "result_status": "queued",
        }
        self.store.upsert_memory_postprocess_job(job=requeued_job)
        self._update_memory_trace_postprocess(
            cycle_id=requeued_job["cycle_id"],
            vector_index_sync={
                "result_status": "queued",
                "failure_reason": None,
            },
            relation_index_sync=self._relation_index_sync_trace("queued"),
            reflective_consolidation={
                "started": False,
                "result_status": "queued",
                "trigger_reasons": [],
                "affected_memory_unit_ids": [],
                "summary_generation": {
                    "requested_scope_count": 0,
                    "succeeded_scope_count": 0,
                    "failed_scopes": [],
                    "response_errors": [],
                    "dirty_scope_count": 0,
                    "dirty_reasons": [],
                    "llm_call_count": 0,
                },
                "self_profile_reflection": self._self_profile_reflection_trace("queued"),
                "affect_state_update": self._affect_state_update_trace("queued"),
                "memory_link_update": self._memory_link_update_trace("queued"),
                "failure_reason": None,
            },
            emit_logs=False,
        )
        return requeued_job

    def _background_memory_postprocess_loop(self, stop_event: threading.Event) -> None:
        # ループ
        while True:
            if stop_event.is_set() and self._memory_postprocess_queue.empty():
                break

            try:
                job = self._memory_postprocess_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if job is None:
                if stop_event.is_set():
                    break
                continue

            self._run_memory_postprocess_job(job)

    def _run_memory_postprocess_job(self, job: dict[str, Any]) -> None:
        memory_set_id = str(job.get("memory_set_id") or "").strip()
        try:
            self._run_memory_postprocess_job_guarded(
                memory_set_id=memory_set_id,
                job=job,
            )
        except ServiceError as exc:
            if exc.error_code == "memory_set_not_found":
                return
            raise

    @guard_memory_set_work
    def _run_memory_postprocess_job_guarded(
        self,
        *,
        memory_set_id: str,
        job: dict[str, Any],
    ) -> None:
        # 削除済み・実行中・完了済みのjobは開始しない。
        started_job = self.store.claim_memory_postprocess_job(
            cycle_id=job["cycle_id"],
            started_at=self._now_iso(),
        )
        if started_job is None:
            return

        # job開始
        with self._runtime_state_lock:
            self._memory_postprocess_runtime_state["current_cycle_id"] = started_job["cycle_id"]

        try:
            # 実行
            postprocess_result = self.memory.run_postprocess_job(job=started_job)
            self._update_memory_trace_postprocess(
                cycle_id=started_job["cycle_id"],
                vector_index_sync=postprocess_result["vector_index_sync"],
                relation_index_sync=postprocess_result["relation_index_sync"],
                correction_reconciliation=postprocess_result["correction_reconciliation"],
                reflective_consolidation=postprocess_result["reflective_consolidation"],
            )
            self._append_vector_index_failure_events(
                cycle_id=started_job["cycle_id"],
                memory_set_id=started_job["memory_set_id"],
                vector_index_sync=postprocess_result["vector_index_sync"],
            )
            self._append_relation_index_failure_events(
                cycle_id=started_job["cycle_id"],
                memory_set_id=started_job["memory_set_id"],
                relation_index_sync=postprocess_result["relation_index_sync"],
            )

            # 完了
            completed_job = {
                **started_job,
                "finished_at": self._now_iso(),
                "result_status": (
                    "failed"
                    if (
                        postprocess_result["vector_index_sync"]["result_status"] == "failed"
                        or postprocess_result["relation_index_sync"]["result_status"] == "failed"
                        or postprocess_result["correction_reconciliation"]["result_status"] == "failed"
                        or postprocess_result["reflective_consolidation"]["result_status"] == "failed"
                    )
                    else "succeeded"
                ),
            }
            self.store.upsert_memory_postprocess_job(job=completed_job)
        except Exception as exc:  # noqa: BLE001
            # 想定外失敗
            failure_reason = str(exc)
            debug_log(
                "MemoryWorker",
                f"job failed cycle={self._short_cycle_id(started_job['cycle_id'])} error={type(exc).__name__}: {format_debug_log_text(failure_reason, level='ERROR')}",
                level="ERROR",
            )
            self._update_memory_trace_postprocess(
                cycle_id=started_job["cycle_id"],
                vector_index_sync={
                    "result_status": "failed",
                    "failure_reason": failure_reason,
                },
                relation_index_sync=self._relation_index_sync_trace("not_started"),
                reflective_consolidation={
                    "started": False,
                    "result_status": "not_started",
                    "trigger_reasons": [],
                    "affected_memory_unit_ids": [],
                    "summary_generation": {
                        "requested_scope_count": 0,
                        "succeeded_scope_count": 0,
                        "failed_scopes": [],
                        "response_errors": [],
                        "dirty_scope_count": 0,
                        "dirty_reasons": [],
                        "llm_call_count": 0,
                    },
                    "self_profile_reflection": self._self_profile_reflection_trace("not_started"),
                    "affect_state_update": self._affect_state_update_trace("not_started"),
                    "memory_link_update": self._memory_link_update_trace("not_started"),
                    "failure_reason": None,
                },
            )
            self._append_vector_index_failure_events(
                cycle_id=started_job["cycle_id"],
                memory_set_id=started_job["memory_set_id"],
                vector_index_sync={
                    "result_status": "failed",
                    "failure_reason": failure_reason,
                },
            )
            self.store.upsert_memory_postprocess_job(
                job={
                    **started_job,
                    "finished_at": self._now_iso(),
                    "result_status": "failed",
                }
            )
        finally:
            with self._runtime_state_lock:
                self._memory_postprocess_runtime_state["current_cycle_id"] = None

    def _queue_memory_postprocess_job(self, job: dict[str, Any]) -> None:
        # 永続化してから in-memory queue に載せる。
        self.store.upsert_memory_postprocess_job(job=job)
        self._memory_postprocess_queue.put(job)

    def _update_memory_trace_postprocess(
        self,
        *,
        cycle_id: str,
        vector_index_sync: dict[str, Any],
        relation_index_sync: dict[str, Any],
        reflective_consolidation: dict[str, Any],
        correction_reconciliation: dict[str, Any] | None = None,
        emit_logs: bool = True,
    ) -> dict[str, Any]:
        # 検索
        cycle_trace = self.store.get_cycle_trace(cycle_id)
        if cycle_trace is None:
            return

        # 更新
        memory_trace = cycle_trace.get("memory_trace")
        if not isinstance(memory_trace, dict):
            memory_trace = self._pending_memory_trace()
        memory_trace["vector_index_sync"] = vector_index_sync
        memory_trace["relation_index_sync"] = relation_index_sync
        if correction_reconciliation is not None:
            memory_trace["correction_reconciliation"] = correction_reconciliation
        memory_trace["reflective_consolidation"] = reflective_consolidation
        self.store.replace_cycle_trace(
            cycle_trace={
                **cycle_trace,
                "memory_trace": memory_trace,
            }
        )

        # 監査 / ログ
        self._append_reflective_failure_events(
            cycle_id=cycle_id,
            memory_set_id=cycle_trace["cycle_summary"]["selected_memory_set_id"],
            memory_trace=memory_trace,
        )
        self._append_reflective_summary_generation_failure_events(
            cycle_id=cycle_id,
            memory_set_id=cycle_trace["cycle_summary"]["selected_memory_set_id"],
            memory_trace=memory_trace,
        )
        self._append_reflective_self_profile_failure_events(
            cycle_id=cycle_id,
            memory_set_id=cycle_trace["cycle_summary"]["selected_memory_set_id"],
            memory_trace=memory_trace,
        )
        if emit_logs:
            self._emit_memory_trace_logs(cycle_id=cycle_id, memory_trace=memory_trace)

    def _finalize_memory_trace(
        self,
        *,
        cycle_id: str,
        finished_at: str,
        state: dict[str, Any],
        input_text: str,
        events: list[dict[str, Any]],
        pipeline: dict[str, Any],
        trigger_kind: str,
        input_event_kind: str,
        input_event_role: str,
        pending_intent_summary: dict[str, Any] | None = None,
        pending_intent_selection: dict[str, Any] | None = None,
        observation_summary: dict[str, Any] | None = None,
        capability_request_summary: dict[str, Any] | None = None,
        followup_capability_request_summary: dict[str, Any] | None = None,
        ongoing_action_transition_summary: dict[str, Any] | None = None,
    ) -> None:
        # ターン統合
        try:
            memory_trace, postprocess_job = self.memory.consolidate_turn(
                state=state,
                cycle_id=cycle_id,
                finished_at=finished_at,
                input_text=input_text,
                recall_hint=pipeline["recall_hint"],
                correction_candidate_memory_unit_ids=list(dict.fromkeys([
                    *pipeline["recall_pack"]["selected_memory_ids"],
                    *pipeline["recall_pack"]["retrieved_memory_ids"],
                ])),
                decision=pipeline["decision"],
                speech_payload=pipeline["speech_payload"],
                events=events,
                memory_context=self._build_turn_memory_context(
                    trigger_kind=trigger_kind,
                    input_event_kind=input_event_kind,
                    input_event_role=input_event_role,
                    current_input=pipeline.get("current_input"),
                    people_context=pipeline.get("people_context"),
                    foreground_world_state=pipeline.get("foreground_world_state"),
                    current_visual_observations=pipeline.get("current_visual_observations"),
                    capability_decision_view=pipeline.get("capability_decision_view"),
                    person_utterances=pipeline.get("person_utterances"),
                    configured_activity_topics=pipeline.get("configured_activity_topics"),
                    recall_pack=pipeline["recall_pack"],
                    activity_context=pipeline.get("activity_context"),
                    autonomous_run_summary=pipeline.get("autonomous_run_summary"),
                    pending_intent_summary=pending_intent_summary,
                    pending_intent_selection=pending_intent_selection,
                    observation_summary=observation_summary,
                    capability_request_summary=capability_request_summary,
                    followup_capability_request_summary=followup_capability_request_summary,
                    ongoing_action_transition_summary=ongoing_action_transition_summary,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            debug_log(
                "Memory",
                f"turn consolidation failed cycle={self._short_cycle_id(cycle_id)} error={type(exc).__name__}: {format_debug_log_text(str(exc), level='ERROR')}",
                level="ERROR",
            )
            memory_trace = self._failed_memory_trace(str(exc))
            self.store.append_events(
                events=[
                    self._build_memory_audit_event(
                        cycle_id=cycle_id,
                        memory_set_id=state["selected_memory_set_id"],
                        kind="memory_consolidation_failure",
                        created_at=self._now_iso(),
                        payload={"failure_reason": str(exc)},
                    )
                ]
            )
            postprocess_job = None

        # memory trace更新
        self._update_cycle_trace_memory_trace(cycle_id=cycle_id, memory_trace=memory_trace)

        # デバッグログ群
        self._emit_memory_trace_logs(cycle_id=cycle_id, memory_trace=memory_trace)

        # 後段job投入
        if postprocess_job is None:
            return memory_trace
        try:
            self._queue_memory_postprocess_job(postprocess_job)
        except Exception as exc:  # noqa: BLE001
            debug_log(
                "Memory",
                f"postprocess queue failed cycle={self._short_cycle_id(cycle_id)} error={type(exc).__name__}: {format_debug_log_text(str(exc), level='ERROR')}",
                level="ERROR",
            )
            failed_postprocess_trace = {
                **memory_trace,
                "vector_index_sync": {
                    "result_status": "failed",
                    "failure_reason": str(exc),
                },
                "relation_index_sync": self._relation_index_sync_trace("not_started"),
                "correction_reconciliation": self._correction_reconciliation_trace(
                    "failed",
                    failure_reason=str(exc),
                ),
                "reflective_consolidation": {
                    "started": False,
                    "result_status": "not_started",
                    "trigger_reasons": [],
                    "affected_memory_unit_ids": [],
                    "summary_generation": {
                        "requested_scope_count": 0,
                        "succeeded_scope_count": 0,
                        "failed_scopes": [],
                        "response_errors": [],
                        "dirty_scope_count": 0,
                        "dirty_reasons": [],
                        "llm_call_count": 0,
                    },
                    "self_profile_reflection": self._self_profile_reflection_trace("not_started"),
                    "affect_state_update": self._affect_state_update_trace("not_started"),
                    "memory_link_update": self._memory_link_update_trace("not_started"),
                    "failure_reason": None,
                },
            }
            self._update_cycle_trace_memory_trace(
                cycle_id=cycle_id,
                memory_trace=failed_postprocess_trace,
            )
            self._append_vector_index_failure_events(
                cycle_id=cycle_id,
                memory_set_id=state["selected_memory_set_id"],
                vector_index_sync=failed_postprocess_trace["vector_index_sync"],
            )
            self._emit_memory_trace_logs(
                cycle_id=cycle_id,
                memory_trace=failed_postprocess_trace,
            )
            return failed_postprocess_trace
        return memory_trace

    def _build_turn_memory_context(
        self,
        *,
        trigger_kind: str,
        input_event_kind: str,
        input_event_role: str,
        current_input: dict[str, Any] | None,
        people_context: list[dict[str, str]] | None,
        pending_intent_summary: dict[str, Any] | None,
        pending_intent_selection: dict[str, Any] | None,
        observation_summary: dict[str, Any] | None,
        capability_request_summary: dict[str, Any] | None,
        followup_capability_request_summary: dict[str, Any] | None,
        ongoing_action_transition_summary: dict[str, Any] | None,
        autonomous_run_summary: dict[str, Any] | None,
        foreground_world_state: list[dict[str, Any]] | None = None,
        current_visual_observations: list[dict[str, Any]] | None = None,
        capability_decision_view: list[dict[str, Any]] | None = None,
        person_utterances: list[dict[str, Any]] | None = None,
        recall_pack: dict[str, Any] | None = None,
        activity_context: dict[str, Any] | None = None,
        configured_activity_topics: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "trigger_kind": trigger_kind,
            "input_event_kind": input_event_kind,
            "input_event_role": input_event_role,
        }
        if isinstance(current_input, dict):
            payload["current_input"] = current_input
        if isinstance(people_context, list) and people_context:
            payload["people_context"] = people_context
        payload["foreground_world_state"] = foreground_world_state
        payload["current_visual_observations"] = current_visual_observations
        payload["capability_decision_view"] = capability_decision_view
        payload["fresh_visual_observations"] = fresh_visual_observations_from_capability_view(capability_decision_view)
        payload["person_utterances"] = person_utterances or []
        payload["recall_pack"] = recall_pack
        payload["activity_context"] = activity_context
        payload["configured_activity_topics"] = configured_activity_topics
        if isinstance(autonomous_run_summary, dict):
            payload["autonomous_run_summary"] = autonomous_run_summary
        if isinstance(pending_intent_summary, dict):
            payload["pending_intent_summary"] = pending_intent_summary
        compact_pending_selection = self._compact_pending_intent_selection_summary(pending_intent_selection)
        if isinstance(compact_pending_selection, dict):
            payload["pending_intent_selection_summary"] = compact_pending_selection
        compact_observation = self._compact_capability_followup_observation_summary(observation_summary)
        if isinstance(compact_observation, dict):
            payload["observation_summary"] = compact_observation
        compact_request = self._compact_capability_request_summary(capability_request_summary)
        if isinstance(compact_request, dict):
            payload["capability_request_summary"] = compact_request
        compact_followup_request = self._compact_capability_request_summary(followup_capability_request_summary)
        if isinstance(compact_followup_request, dict):
            payload["followup_capability_request_summary"] = compact_followup_request
        compact_transition = self._compact_capability_followup_transition_summary(ongoing_action_transition_summary)
        if isinstance(compact_transition, dict):
            payload["ongoing_action_transition_summary"] = compact_transition
        return payload

    def _failed_memory_trace(self, failure_reason: str) -> dict[str, Any]:
        # 結果
        return {
            "turn_consolidation_status": "failed",
            "episode_id": None,
            "episode_summary": None,
            "episode_series_id": None,
            "open_loops": [],
            "memory_action_count": 0,
            "episode_affect_count": 0,
            "updated_memory_unit_ids": [],
            "episode_affects": [],
            "mood_state_update": None,
            "affect_state_updates": [],
            "memory_link_update": self._memory_link_update_trace("not_started"),
            "entity_registry_update": self._entity_registry_update_trace("not_started"),
            "failure_reason": failure_reason,
            "vector_index_sync": {
                "result_status": "not_started",
                "failure_reason": None,
            },
            "relation_index_sync": self._relation_index_sync_trace("not_started"),
            "correction_reconciliation": self._correction_reconciliation_trace("not_started"),
            "reflective_consolidation": {
                "started": False,
                "result_status": "not_started",
                "trigger_reasons": [],
                "affected_memory_unit_ids": [],
                "summary_generation": {
                    "requested_scope_count": 0,
                    "succeeded_scope_count": 0,
                    "failed_scopes": [],
                    "response_errors": [],
                    "dirty_scope_count": 0,
                    "dirty_reasons": [],
                    "llm_call_count": 0,
                },
                "self_profile_reflection": {
                    "result_status": "not_started",
                    "llm_call_count": 0,
                    "proposed_count": 0,
                    "adopted_count": 0,
                    "rejected_items": [],
                    "applied_operations": [],
                    "failure_stage": None,
                    "failure_reason": None,
                },
                "affect_state_update": self._affect_state_update_trace("not_started"),
                "memory_link_update": self._memory_link_update_trace("not_started"),
                "failure_reason": None,
            },
        }

    def _skipped_memory_trace(self, reason: str) -> dict[str, Any]:
        # 結果
        return {
            "turn_consolidation_status": "skipped",
            "episode_id": None,
            "episode_summary": None,
            "episode_series_id": None,
            "open_loops": [],
            "memory_action_count": 0,
            "episode_affect_count": 0,
            "updated_memory_unit_ids": [],
            "episode_affects": [],
            "mood_state_update": None,
            "affect_state_updates": [],
            "memory_link_update": self._memory_link_update_trace("skipped"),
            "entity_registry_update": self._entity_registry_update_trace("skipped"),
            "failure_reason": None,
            "skip_reason": reason,
            "vector_index_sync": {
                "result_status": "skipped",
                "failure_reason": None,
            },
            "relation_index_sync": self._relation_index_sync_trace("skipped"),
            "correction_reconciliation": self._correction_reconciliation_trace("skipped"),
            "reflective_consolidation": {
                "started": False,
                "result_status": "skipped",
                "trigger_reasons": [],
                "affected_memory_unit_ids": [],
                "summary_generation": {
                    "requested_scope_count": 0,
                    "succeeded_scope_count": 0,
                    "failed_scopes": [],
                    "response_errors": [],
                    "dirty_scope_count": 0,
                    "dirty_reasons": [],
                    "llm_call_count": 0,
                },
                "self_profile_reflection": self._self_profile_reflection_trace("skipped"),
                "affect_state_update": self._affect_state_update_trace("skipped"),
                "memory_link_update": self._memory_link_update_trace("skipped"),
                "failure_reason": None,
            },
        }

    def _append_vector_index_failure_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        vector_index_sync: dict[str, Any],
    ) -> None:
        # 検索
        if vector_index_sync.get("result_status") != "failed":
            return

        # 監査
        self.store.append_events(
            events=[
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="vector_index_sync_failure",
                    created_at=self._now_iso(),
                    payload={
                        "failure_reason": vector_index_sync.get("failure_reason"),
                    },
                )
            ]
        )

    def _append_relation_index_failure_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        relation_index_sync: dict[str, Any],
    ) -> None:
        # relation_index failure は補助構造の監査eventとして残す。
        if relation_index_sync.get("result_status") != "failed":
            return
        self.store.append_events(
            events=[
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="relation_index_sync_failure",
                    created_at=self._now_iso(),
                    payload={
                        "failure_reason": relation_index_sync.get("failure_reason"),
                    },
                )
            ]
        )

    def _append_reflective_failure_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        memory_trace: dict[str, Any],
    ) -> None:
        # 検索
        reflective_trace = memory_trace.get("reflective_consolidation", {})
        if reflective_trace.get("result_status") != "failed":
            return

        # 監査
        self.store.append_events(
            events=[
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="reflective_consolidation_failure",
                    created_at=self._now_iso(),
                    payload={
                        "failure_reason": reflective_trace.get("failure_reason"),
                        "trigger_reasons": reflective_trace.get("trigger_reasons", []),
                    },
                )
            ]
        )

    def _append_reflective_summary_generation_failure_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        memory_trace: dict[str, Any],
    ) -> None:
        # 検索
        reflective_trace = memory_trace.get("reflective_consolidation", {})
        summary_generation = reflective_trace.get("summary_generation", {})
        failed_scopes = summary_generation.get("failed_scopes", [])
        response_errors = summary_generation.get("response_errors", [])
        if not failed_scopes and not response_errors:
            return

        # 監査
        created_at = self._now_iso()
        self.store.append_events(
            events=[
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="reflective_summary_generation_failure",
                    created_at=created_at,
                    payload={
                        "scope_type": failure.get("scope_type"),
                        "scope_key": failure.get("scope_key"),
                        "failure_stage": failure.get("failure_stage"),
                        "failure_reason": failure.get("failure_reason"),
                    },
                )
                for failure in failed_scopes
                if isinstance(failure, dict)
            ]
            + [
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="reflective_summary_response_contract_failure",
                    created_at=created_at,
                    payload={
                        "batch_scope_refs": failure["batch_scope_refs"],
                        "item_index": failure["item_index"],
                        "failure_stage": failure["failure_stage"],
                        "failure_reason": failure["failure_reason"],
                    },
                )
                for failure in response_errors
            ]
        )

    def _append_reflective_self_profile_failure_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        memory_trace: dict[str, Any],
    ) -> None:
        reflective_trace = memory_trace.get("reflective_consolidation", {})
        self_profile = reflective_trace.get("self_profile_reflection", {})
        if not isinstance(self_profile, dict) or self_profile.get("result_status") != "failed":
            return
        self.store.append_events(
            events=[
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="reflective_self_profile_failure",
                    created_at=self._now_iso(),
                    payload={
                        "failure_stage": self_profile.get("failure_stage"),
                        "failure_reason": self_profile.get("failure_reason"),
                    },
                )
            ]
        )

    def _pending_memory_trace(self) -> dict[str, Any]:
        return {
            "turn_consolidation_status": "pending",
            "episode_id": None,
            "episode_summary": None,
            "episode_series_id": None,
            "open_loops": [],
            "memory_action_count": 0,
            "episode_affect_count": 0,
            "updated_memory_unit_ids": [],
            "episode_affects": [],
            "mood_state_update": None,
            "affect_state_updates": [],
            "memory_link_update": self._memory_link_update_trace("not_started"),
            "entity_registry_update": self._entity_registry_update_trace("not_started"),
            "failure_reason": None,
            "vector_index_sync": {
                "result_status": "not_started",
                "failure_reason": None,
            },
            "relation_index_sync": self._relation_index_sync_trace("not_started"),
            "correction_reconciliation": self._correction_reconciliation_trace("not_started"),
            "reflective_consolidation": {
                "started": False,
                "result_status": "not_started",
                "trigger_reasons": [],
                "affected_memory_unit_ids": [],
                "summary_generation": {
                    "requested_scope_count": 0,
                    "succeeded_scope_count": 0,
                    "failed_scopes": [],
                    "response_errors": [],
                    "dirty_scope_count": 0,
                    "dirty_reasons": [],
                    "llm_call_count": 0,
                },
                "self_profile_reflection": {
                    "result_status": "not_started",
                    "llm_call_count": 0,
                    "proposed_count": 0,
                    "adopted_count": 0,
                    "rejected_items": [],
                    "applied_operations": [],
                    "failure_stage": None,
                    "failure_reason": None,
                },
                "affect_state_update": self._affect_state_update_trace("not_started"),
                "memory_link_update": self._memory_link_update_trace("not_started"),
                "failure_reason": None,
            },
        }

    def _self_profile_reflection_trace(self, result_status: str) -> dict[str, Any]:
        return {
            "result_status": result_status,
            "llm_call_count": 0,
            "proposed_count": 0,
            "adopted_count": 0,
            "rejected_items": [],
            "applied_operations": [],
            "failure_stage": None,
            "failure_reason": None,
        }

    def _affect_state_update_trace(self, result_status: str) -> dict[str, Any]:
        return {
            "result_status": result_status,
            "created_affect_state_ids": [],
            "updated_affect_state_ids": [],
            "weakened_affect_state_ids": [],
            "pruned_affect_state_ids": [],
            "affect_state_summaries": [],
        }

    def _memory_link_update_trace(self, result_status: str) -> dict[str, Any]:
        return {
            "result_status": result_status,
            "link_count": 0,
            "labels": {},
            "memory_link_ids": [],
        }

    def _entity_registry_update_trace(self, result_status: str) -> dict[str, Any]:
        return {
            "result_status": result_status,
            "entity_count": 0,
            "entity_refs": [],
            "failure_reason": None,
        }

    def _relation_index_sync_trace(
        self,
        result_status: str,
        *,
        failure_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "result_status": result_status,
            "edge_count": 0,
            "status_counts": {"active": 0, "weak": 0, "inactive": 0},
            "skipped_multi_party_count": 0,
            "skipped_invalid_count": 0,
            "failure_reason": failure_reason,
        }

    def _correction_reconciliation_trace(
        self,
        result_status: str,
        *,
        failure_reason: str | None = None,
    ) -> dict[str, Any]:
        selection_status = {
            "queued": "queued",
            "failed": "failed",
        }.get(result_status, "not_requested")
        return {
            "result_status": result_status,
            "selection_status": selection_status,
            "target_candidate_count": 0,
            "selected_target_count": 0,
            "selected_revision_ids": [],
            "correction_group_ids": [],
            "action_count": 0,
            "operation_counts": {},
            "actions": [],
            "failure_reason": failure_reason,
        }

    def _update_cycle_trace_memory_trace(self, *, cycle_id: str, memory_trace: dict[str, Any]) -> None:
        # 検索
        cycle_trace = self.store.get_cycle_trace(cycle_id)
        if cycle_trace is None:
            return

        # 置換
        cycle_trace["memory_trace"] = memory_trace
        self.store.replace_cycle_trace(cycle_trace=cycle_trace)

    def _build_memory_audit_event(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        kind: str,
        created_at: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        # イベント
        return {
            "event_id": self.store.allocate_id("event"),
            "cycle_id": cycle_id,
            "memory_set_id": memory_set_id,
            "kind": kind,
            "role": "system",
            "created_at": created_at,
            **payload,
        }

    def _build_event_evidence_audit_events(
        self,
        *,
        cycle_id: str,
        memory_set_id: str,
        created_at: str,
        recall_pack: dict[str, Any],
    ) -> list[dict[str, Any]]:
        loading = recall_pack.get("event_evidence_loading", {})
        failed_items = loading.get("failed_items", []) if isinstance(loading, dict) else []
        precise_selected_event_ids = (
            loading.get("precise_selected_event_ids", [])
            if isinstance(loading, dict)
            else []
        )
        events: list[dict[str, Any]] = [
            self._build_memory_audit_event(
                cycle_id=cycle_id,
                memory_set_id=memory_set_id,
                kind="event_evidence_precise_check",
                created_at=created_at,
                payload={
                    "precise_evidence_used": bool(loading.get("precise_evidence_used", False)),
                    "precise_reason_codes": loading.get("precise_reason_codes", []),
                    "precise_reason_summary": loading.get("precise_reason_summary"),
                    "selected_event_ids": recall_pack.get("selected_event_ids", []),
                    "precise_selected_event_ids": precise_selected_event_ids,
                    "precise_requested_event_count": int(loading.get("precise_requested_event_count", 0)),
                    "precise_loaded_event_count": int(loading.get("precise_loaded_event_count", 0)),
                },
            )
        ]
        for failed_item in failed_items:
            if not isinstance(failed_item, dict):
                continue
            events.append(
                self._build_memory_audit_event(
                    cycle_id=cycle_id,
                    memory_set_id=memory_set_id,
                    kind="event_evidence_load_failure",
                    created_at=created_at,
                    payload={
                        "source_event_id": failed_item.get("event_id"),
                        "source_event_kind": failed_item.get("kind"),
                        "failure_stage": failed_item.get("failure_stage"),
                        "failure_reason": failed_item.get("failure_reason"),
                    },
                )
            )
        return events
