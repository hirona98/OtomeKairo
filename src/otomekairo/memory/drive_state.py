from __future__ import annotations

from hashlib import sha256
from typing import Any

from otomekairo.memory.utils import clamp_score, hours_since, optional_text, stable_json, timestamp_sort_key


INTEREST_DRIVE_KIND = "interest"
COMMITMENT_DRIVE_KINDS = ("follow_through", "resume_when_ready")
DRIVE_MAX_ACTIVE = 3

DRIVE_FRESH_HOURS = 12
DRIVE_WARM_HOURS = 36
DRIVE_FRESHNESS_SALIENCE_ADJUSTMENTS = {
    "fresh": 0.04,
    "warm": 0.01,
    "stale": -0.06,
}
DRIVE_CANDIDATE_FRESHNESS_WEIGHTS = {
    "fresh": 1.0,
    "warm": 0.76,
    "stale": 0.48,
}
DRIVE_COMMITMENT_STATE_WEIGHTS = {
    "waiting_confirmation": 1.0,
    "open": 0.92,
    "on_hold": 0.68,
}
DRIVE_MAX_SIGNAL_BONUS = 0.12
DRIVE_MAX_SCOPE_SUPPORT_BONUS = 0.08
DRIVE_WEAK_STABILITY_PENALTY = 0.22
DRIVE_MAX_SUPPORTING_EVENT_IDS = 12
DRIVE_MOOD_SIGNAL_LOW = 0.25
DRIVE_MOOD_SIGNAL_HIGH = 0.45
DRIVE_STALE_SUPPORT_FLOOR = 0.42
DRIVE_STALE_SIGNAL_FLOOR = 0.18


def drive_persona_key(state: dict[str, Any]) -> str:
    persona_id = state["selected_persona_id"]
    persona_prompt = state["personas"][persona_id]["persona_prompt"]
    return sha256(stable_json([persona_id, persona_prompt]).encode()).hexdigest()


def is_eligible_commitment_for_drive(unit: dict[str, Any]) -> bool:
    if unit.get("memory_type") != "commitment":
        return False
    if unit.get("commitment_state") not in DRIVE_COMMITMENT_STATE_WEIGHTS:
        return False
    qualifiers = unit.get("qualifiers")
    if not isinstance(qualifiers, dict):
        qualifiers = {}
    if qualifiers.get("scope_duration") in {"turn", "session"}:
        return False
    return qualifiers.get("commitment_actor") in {"self", "mutual"}


def derive_commitment_drive_states(
    *,
    store: Any,
    memory_set_id: str,
    current_time: str,
    limit: int = DRIVE_MAX_ACTIVE,
) -> list[dict[str, Any]]:
    source_units = store.list_active_commitments(
        memory_set_id=memory_set_id,
        current_time=current_time,
        limit=96,
    )
    if not source_units:
        return []
    affect_states = store.list_affect_states_for_context(
        memory_set_id=memory_set_id,
        limit=12,
    )
    drives: list[dict[str, Any]] = []
    for unit in source_units:
        drive = _build_commitment_drive(
            memory_set_id=memory_set_id,
            current_time=current_time,
            unit=unit,
            affect_states=affect_states,
        )
        if drive is not None:
            drives.append(drive)
    drives.sort(
        key=lambda item: (item["salience"], timestamp_sort_key(item["updated_at"]), item["drive_id"]),
        reverse=True,
    )
    return drives[:limit]


def list_current_drive_states(
    *,
    store: Any,
    memory_set_id: str,
    current_time: str,
    persona_key: str | None = None,
    include_interests: bool = False,
    limit: int = DRIVE_MAX_ACTIVE,
) -> list[dict[str, Any]]:
    drives = derive_commitment_drive_states(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        limit=limit,
    )
    if include_interests and persona_key is not None:
        interests = store.list_interest_states(
            memory_set_id=memory_set_id,
            current_time=current_time,
            persona_key=persona_key,
            limit=limit,
        )
        drives = [
            *drives,
            *({key: value for key, value in item.items() if key != "persona_key"} for item in interests),
        ]
        drives.sort(
            key=lambda item: (item["salience"], timestamp_sort_key(item["updated_at"]), item["drive_id"]),
            reverse=True,
        )
    return drives[:limit]


def _build_commitment_drive(
    *,
    memory_set_id: str,
    current_time: str,
    unit: dict[str, Any],
    affect_states: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not is_eligible_commitment_for_drive(unit):
        return None
    state = unit["commitment_state"]
    summary_text = optional_text(unit.get("summary_text"))
    if summary_text is None:
        return None

    drive_kind = "resume_when_ready" if state == "on_hold" else "follow_through"
    scope_type, scope_key = unit["scope_type"], unit["scope_key"]
    source_updated_at = _drive_source_updated_at(unit=unit, current_time=current_time)
    freshness_hint = _drive_freshness_hint(source_updated_at=source_updated_at, current_time=current_time)
    signal_strength = round(
        _drive_signal_strength(scope_type=scope_type, scope_key=scope_key, affect_states=affect_states),
        3,
    )
    scope_support_kinds = ["memory_units"]
    if signal_strength > 0.0:
        scope_support_kinds.append("affect_states")
    extra_support = len(scope_support_kinds) - 1

    state_bonus = {"waiting_confirmation": 0.18, "on_hold": 0.08, "open": 0.14}
    base_salience = clamp_score(clamp_score(unit.get("salience")) + state_bonus[state])
    support_strength = round(
        clamp_score(
            base_salience
            * DRIVE_CANDIDATE_FRESHNESS_WEIGHTS[freshness_hint]
            * DRIVE_COMMITMENT_STATE_WEIGHTS[state]
            / 1.35
            + 0.03 * extra_support
        ),
        3,
    )
    weak = (
        freshness_hint == "stale"
        and support_strength < DRIVE_STALE_SUPPORT_FLOOR
        and signal_strength < DRIVE_STALE_SIGNAL_FLOOR
    )
    salience = clamp_score(
        base_salience
        + support_strength * 0.06
        + min(DRIVE_MAX_SCOPE_SUPPORT_BONUS, 0.04 + 0.02 * extra_support)
        + DRIVE_FRESHNESS_SALIENCE_ADJUSTMENTS[freshness_hint]
        + signal_strength * DRIVE_MAX_SIGNAL_BONUS
        - (DRIVE_WEAK_STABILITY_PENALTY if weak else 0.0)
    )
    unit_id = str(unit["memory_unit_id"])
    drive_id = f"drive:commitment:{unit_id.removeprefix('memory_unit:')}"
    return {
        "drive_id": drive_id,
        "memory_set_id": memory_set_id,
        "drive_kind": drive_kind,
        "focus_scope_type": scope_type,
        "focus_scope_key": scope_key,
        "supporting_memory_unit_ids": [unit_id],
        "summary_text": summary_text,
        "salience": salience,
        "related_scope_refs": [f"{scope_type}:{scope_key}"],
        "supporting_memory_types": ["commitment"],
        "supporting_evidence_event_ids": list(
            dict.fromkeys(
                event_id for event_id in unit.get("evidence_event_ids", []) if isinstance(event_id, str) and event_id
            )
        )[:DRIVE_MAX_SUPPORTING_EVENT_IDS],
        "scope_support_kinds": scope_support_kinds,
        "support_count": 1,
        "support_strength": support_strength,
        "scope_alignment": 1.0,
        "freshness_hint": freshness_hint,
        "signal_strength": signal_strength,
        "stability_hint": "weak" if weak else "stable",
        "source_updated_at": source_updated_at,
        "updated_at": source_updated_at,
        "expires_at": unit.get("valid_to"),
    }


def _drive_source_updated_at(*, unit: dict[str, Any], current_time: str) -> str:
    for key in ("last_confirmed_at", "formed_at"):
        value = unit.get(key)
        if isinstance(value, str) and value:
            return value
    return current_time


def _drive_freshness_hint(*, source_updated_at: str, current_time: str) -> str:
    age_hours = hours_since(source_updated_at, current_time)
    if age_hours <= DRIVE_FRESH_HOURS:
        return "fresh"
    if age_hours <= DRIVE_WARM_HOURS:
        return "warm"
    return "stale"


def _drive_signal_strength(
    *,
    scope_type: str,
    scope_key: str,
    affect_states: list[dict[str, Any]],
) -> float:
    if scope_type not in {"relationship", "entity"}:
        return 0.0
    affect_signal = max(
        (
            clamp_score(record.get("intensity")) * clamp_score(record.get("confidence"))
            for record in affect_states
            if record.get("target_scope_type") == scope_type and record.get("target_scope_key") == scope_key
        ),
        default=0.0,
    )
    if affect_signal >= DRIVE_MOOD_SIGNAL_HIGH:
        return affect_signal
    return affect_signal * (0.85 if affect_signal >= DRIVE_MOOD_SIGNAL_LOW else 0.6)
