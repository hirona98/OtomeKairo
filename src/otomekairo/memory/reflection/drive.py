from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any

from otomekairo.llm.contexts import build_persona_context
from otomekairo.memory.drive_state import COMMITMENT_DRIVE_KINDS, DRIVE_MAX_ACTIVE
from otomekairo.memory.reflection.constants import (
    ACTIVE_MEMORY_STATUSES,
    DRIVE_CANDIDATE_FRESHNESS_WEIGHTS,
    DRIVE_COMMITMENT_STATE_WEIGHTS,
    DRIVE_FRESH_HOURS,
    DRIVE_FRESHNESS_SALIENCE_ADJUSTMENTS,
    DRIVE_KIND_EXPIRY_HOURS,
    DRIVE_MAX_SCOPE_SUPPORT_BONUS,
    DRIVE_MAX_SIGNAL_BONUS,
    DRIVE_MAX_SUPPORTING_EVENT_IDS,
    DRIVE_MOOD_SIGNAL_HIGH,
    DRIVE_MOOD_SIGNAL_LOW,
    DRIVE_STALE_SIGNAL_FLOOR,
    DRIVE_STALE_SUPPORT_FLOOR,
    DRIVE_WARM_HOURS,
    DRIVE_WEAK_STABILITY_PENALTY,
)
from otomekairo.memory.utils import clamp_score, hours_since, local_datetime, optional_text, stable_json, timestamp_sort_key


class MemoryReflectionDriveMixin:
    def _empty_drive_state_update(self) -> dict[str, Any]:
        return {
            "result_status": "not_started",
            "active_drive_ids": [],
            "removed_drive_ids": [],
            "drive_summaries": [],
            "scope_supports": [],
        }

    def _refresh_drive_states(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        selected_persona: dict[str, Any],
        affect_states: list[dict[str, Any]],
        scope_support_index: dict[tuple[str, str], dict[str, Any]],
        summary_update_index: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        persona_context = build_persona_context(selected_persona, role="drive_state")
        existing_drive_states = self.store.list_drive_states(
            memory_set_id=memory_set_id,
            current_time=finished_at,
            kinds=COMMITMENT_DRIVE_KINDS,
            limit=DRIVE_MAX_ACTIVE,
        )
        source_units = self.store.list_memory_units_for_reflection(
            memory_set_id=memory_set_id,
            current_time=finished_at,
            statuses=list(ACTIVE_MEMORY_STATUSES),
            include_memory_types=["commitment"],
            limit=96,
        )
        drive_states = self._build_drive_states(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            source_units=source_units,
            affect_states=affect_states,
            scope_support_index=scope_support_index,
        )
        self.store.replace_commitment_drive_states(
            memory_set_id=memory_set_id,
            drive_states=drive_states,
        )

        existing_ids = {
            drive_state["drive_id"]
            for drive_state in existing_drive_states
            if isinstance(drive_state, dict) and isinstance(drive_state.get("drive_id"), str)
        }
        current_ids = {
            drive_state["drive_id"]
            for drive_state in drive_states
            if isinstance(drive_state, dict) and isinstance(drive_state.get("drive_id"), str)
        }
        result_status = "no_change"
        if self._drive_state_signature(existing_drive_states) != self._drive_state_signature(drive_states):
            result_status = "updated"

        return {
            "result_status": result_status,
            "active_drive_ids": [drive_state["drive_id"] for drive_state in drive_states],
            "removed_drive_ids": sorted(existing_ids - current_ids),
            "drive_summaries": self._drive_state_summaries(drive_states),
            "persona_context_summary": persona_context.to_summary_payload(),
            "scope_supports": self._build_drive_scope_support_summaries(
                drive_states=drive_states,
                scope_support_index=scope_support_index,
                summary_update_index=summary_update_index,
            ),
        }

    def _build_drive_states(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        source_units: list[dict[str, Any]],
        affect_states: list[dict[str, Any]],
        scope_support_index: dict[tuple[str, str], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        drive_states = []
        for unit in source_units:
            drive = self._build_commitment_drive(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                unit=unit,
                affect_states=affect_states,
                scope_support_index=scope_support_index,
            )
            if drive is not None:
                drive_states.append(drive)
        drive_states.sort(
            key=lambda item: (item["salience"], timestamp_sort_key(item["updated_at"]), item["drive_id"]),
            reverse=True,
        )
        return drive_states[:DRIVE_MAX_ACTIVE]

    def _build_commitment_drive(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        unit: dict[str, Any],
        affect_states: list[dict[str, Any]],
        scope_support_index: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any] | None:
        if unit["memory_type"] != "commitment" or self._drive_commitment_is_transient_support(unit):
            return None
        state = unit.get("commitment_state")
        if state not in DRIVE_COMMITMENT_STATE_WEIGHTS:
            return None
        drive_kind = "resume_when_ready" if state == "on_hold" else "follow_through"
        scope_type, scope_key = unit["scope_type"], unit["scope_key"]
        summary_text = optional_text(unit.get("summary_text"))
        if summary_text is None:
            return None

        source_updated_at = self._drive_source_updated_at(unit=unit, finished_at=finished_at)
        freshness_hint = self._drive_freshness_hint(source_updated_at=source_updated_at, finished_at=finished_at)
        scope_support = scope_support_index.get((scope_type, scope_key), {})
        scope_support_kinds = list(dict.fromkeys([*scope_support.get("support_kinds", []), "memory_units"]))
        extra_support = len(scope_support_kinds) - 1
        state_bonus = {"waiting_confirmation": 0.18, "on_hold": 0.08, "open": 0.14}
        base_salience = clamp_score(clamp_score(unit.get("salience")) + state_bonus[state])
        support_strength = round(clamp_score(
            base_salience * DRIVE_CANDIDATE_FRESHNESS_WEIGHTS[freshness_hint]
            * DRIVE_COMMITMENT_STATE_WEIGHTS[state] / 1.35 + 0.03 * extra_support
        ), 3)
        signal_strength = round(
            self._drive_signal_strength(scope_type=scope_type, scope_key=scope_key, affect_states=affect_states), 3,
        )
        weak = (
            freshness_hint == "stale"
            and support_strength < DRIVE_STALE_SUPPORT_FLOOR
            and signal_strength < DRIVE_STALE_SIGNAL_FLOOR
        )
        salience = clamp_score(
            base_salience + support_strength * 0.06
            + min(DRIVE_MAX_SCOPE_SUPPORT_BONUS, 0.04 + 0.02 * extra_support)
            + DRIVE_FRESHNESS_SALIENCE_ADJUSTMENTS[freshness_hint]
            + signal_strength * DRIVE_MAX_SIGNAL_BONUS
            - (DRIVE_WEAK_STABILITY_PENALTY if weak else 0.0)
        )
        signature = {
            "drive_kind": drive_kind,
            "focus_scope_type": scope_type,
            "focus_scope_key": scope_key,
            "supporting_memory_unit_ids": [unit["memory_unit_id"]],
        }
        expires_at = local_datetime(finished_at) + timedelta(hours=DRIVE_KIND_EXPIRY_HOURS[drive_kind])
        return {
            **signature,
            "drive_id": self.store.resolve_internal_id("drive", scope=memory_set_id, key=stable_json(signature)),
            "memory_set_id": memory_set_id,
            "summary_text": summary_text,
            "salience": salience,
            "related_scope_refs": [f"{scope_type}:{scope_key}"],
            "supporting_memory_types": ["commitment"],
            "supporting_evidence_event_ids": list(dict.fromkeys(
                event_id for event_id in unit["evidence_event_ids"] if isinstance(event_id, str) and event_id
            ))[:DRIVE_MAX_SUPPORTING_EVENT_IDS],
            "scope_support_kinds": scope_support_kinds,
            "support_count": 1,
            "support_strength": support_strength,
            "scope_alignment": 1.0,
            "freshness_hint": freshness_hint,
            "signal_strength": signal_strength,
            "stability_hint": "weak" if weak else "stable",
            "source_updated_at": source_updated_at,
            "updated_at": finished_at,
            "expires_at": expires_at.isoformat(),
        }

    def _drive_commitment_is_transient_support(self, unit: dict[str, Any]) -> bool:
        qualifiers = unit.get("qualifiers")
        if not isinstance(qualifiers, dict):
            qualifiers = {}
        predicate = unit.get("predicate")
        transient_predicate = predicate in {"provide_support", "support_posture", "waits_for", "watch_over", "stand_by"}
        if qualifiers.get("scope_duration") in {"turn", "session"}:
            return True
        if qualifiers.get("source") in {"assistant_response", "assistant_self_statement"}:
            return True
        if qualifiers.get("commitment_actor") in {"self", "assistant"}:
            return True
        if transient_predicate and qualifiers.get("source") == "inference":
            return True
        return False

    def _drive_source_updated_at(self, *, unit: dict[str, Any], finished_at: str) -> str:
        for key in ("last_confirmed_at", "formed_at"):
            value = unit.get(key)
            if isinstance(value, str) and value:
                return value
        return finished_at

    def _drive_freshness_hint(
        self,
        *,
        source_updated_at: str,
        finished_at: str,
    ) -> str:
        age_hours = hours_since(source_updated_at, finished_at)
        if age_hours <= DRIVE_FRESH_HOURS:
            return "fresh"
        if age_hours <= DRIVE_WARM_HOURS:
            return "warm"
        return "stale"

    def _drive_signal_strength(
        self, *, scope_type: str, scope_key: str, affect_states: list[dict[str, Any]],
    ) -> float:
        if scope_type not in {"relationship", "entity"}:
            return 0.0
        affect_signal = max((
            clamp_score(record.get("intensity")) * clamp_score(record.get("confidence"))
            for record in affect_states
            if record.get("target_scope_type") == scope_type and record.get("target_scope_key") == scope_key
        ), default=0.0)
        if affect_signal >= DRIVE_MOOD_SIGNAL_HIGH:
            return affect_signal
        return affect_signal * (0.85 if affect_signal >= DRIVE_MOOD_SIGNAL_LOW else 0.6)

    def _drive_state_signature(self, drive_states: list[dict[str, Any]]) -> str:
        return stable_json(self._drive_state_summaries(drive_states))

    def _drive_state_summaries(self, drive_states: list[dict[str, Any]]) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for drive_state in drive_states:
            if not isinstance(drive_state, dict):
                continue
            summaries.append(
                {
                    "drive_id": drive_state.get("drive_id"),
                    "drive_kind": drive_state.get("drive_kind"),
                    "summary_text": drive_state.get("summary_text"),
                    "salience": drive_state.get("salience"),
                    "related_scope_refs": drive_state.get("related_scope_refs", []),
                    "supporting_memory_unit_ids": drive_state.get("supporting_memory_unit_ids", []),
                    "supporting_memory_types": drive_state.get("supporting_memory_types", []),
                    "scope_support_kinds": drive_state.get("scope_support_kinds", []),
                    "focus_scope_type": drive_state.get("focus_scope_type"),
                    "focus_scope_key": drive_state.get("focus_scope_key"),
                    "support_count": drive_state.get("support_count"),
                    "support_strength": drive_state.get("support_strength"),
                    "scope_alignment": drive_state.get("scope_alignment"),
                    "freshness_hint": drive_state.get("freshness_hint"),
                    "signal_strength": drive_state.get("signal_strength"),
                    "stability_hint": drive_state.get("stability_hint"),
                    "source_updated_at": drive_state.get("source_updated_at"),
                    "updated_at": drive_state.get("updated_at"),
                    "expires_at": drive_state.get("expires_at"),
                }
            )
        return summaries

    def _build_drive_scope_support_summaries(
        self,
        *,
        drive_states: list[dict[str, Any]],
        scope_support_index: dict[tuple[str, str], dict[str, Any]],
        summary_update_index: dict[tuple[str, str], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        tracked_scope_keys: set[tuple[str, str]] = set()
        drive_ids_by_scope: dict[tuple[str, str], list[str]] = defaultdict(list)
        for drive_state in drive_states:
            if not isinstance(drive_state, dict):
                continue
            scope_type = drive_state.get("focus_scope_type")
            scope_key = drive_state.get("focus_scope_key")
            drive_id = drive_state.get("drive_id")
            if not isinstance(scope_type, str) or not scope_type:
                continue
            if not isinstance(scope_key, str) or not scope_key:
                continue
            tracked_scope_keys.add((scope_type, scope_key))
            if isinstance(drive_id, str) and drive_id:
                drive_ids_by_scope[(scope_type, scope_key)].append(drive_id)
        tracked_scope_keys.update(summary_update_index.keys())

        summaries: list[dict[str, Any]] = []
        for scope_type, scope_key in sorted(tracked_scope_keys):
            scope_support = scope_support_index.get((scope_type, scope_key), {})
            summary_update = summary_update_index.get((scope_type, scope_key), {})
            support_kinds: list[str] = []
            if isinstance(scope_support, dict):
                for value in scope_support.get("support_kinds", []):
                    if isinstance(value, str) and value and value not in support_kinds:
                        support_kinds.append(value)
            if not support_kinds and drive_ids_by_scope.get((scope_type, scope_key)):
                support_kinds.append("memory_units")

            item: dict[str, Any] = {
                "scope_type": scope_type,
                "scope_key": scope_key,
                "support_kinds": support_kinds,
                "summary_updated": bool(summary_update.get("summary_updated")),
            }
            scope_label = scope_support.get("scope_label") if isinstance(scope_support, dict) else None
            if isinstance(scope_label, str) and scope_label:
                item["scope_label"] = scope_label
            if drive_ids_by_scope.get((scope_type, scope_key)):
                item["active_drive_ids"] = drive_ids_by_scope[(scope_type, scope_key)]
            operations = summary_update.get("operations")
            if isinstance(operations, list) and operations:
                item["summary_update_operations"] = [
                    value
                    for value in operations
                    if isinstance(value, str) and value
                ]
            summaries.append(item)
        return summaries
