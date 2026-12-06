from __future__ import annotations

from typing import Any

from otomekairo.memory.utils import clamp_score, local_datetime, optional_text, timestamp_sort_key
from otomekairo.store.file_store import FileStore


ACTIVE_SELF_PROFILE_STATUSES = ("confirmed", "inferred")
SELF_TENDENCY_MAX_ACTIVE = 5
SELF_PROFILE_CONTEXT_TENDENCY_LIMIT = 5
SELF_PROFILE_CONTEXT_PREFERENCE_LIMIT = 6
SELF_PROFILE_INSPECTION_PREFERENCE_LIMIT = 12
SELF_PROFILE_REFLECTION_PREFERENCE_LIMIT = 16
SELF_PROFILE_MEMORY_INTERPRETATION_PREFERENCE_LIMIT = 16


def _status_priority(status: Any) -> int:
    if status == "confirmed":
        return 2
    if status == "inferred":
        return 1
    return 0


def _self_profile_sort_key(unit: dict[str, Any]) -> tuple[int, float, float, Any]:
    return (
        _status_priority(unit.get("status")),
        clamp_score(unit.get("salience")),
        clamp_score(unit.get("confidence")),
        timestamp_sort_key(unit.get("last_confirmed_at") or unit.get("formed_at")),
    )


def _format_life_time_label(timestamp: Any) -> str | None:
    text = optional_text(timestamp)
    if text is None:
        return None
    dt = local_datetime(text)
    return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour}時{dt.minute:02d}分"


def _list_status_prioritized_self_units(
    *,
    store: FileStore,
    memory_set_id: str,
    current_time: str,
    memory_type: str,
    limit: int,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    confirmed = store.list_memory_units_for_recall(
        memory_set_id=memory_set_id,
        current_time=current_time,
        scope_filters=[("self", "self")],
        include_memory_types=[memory_type],
        statuses=["confirmed"],
        limit=limit,
    )
    confirmed.sort(key=_self_profile_sort_key, reverse=True)
    remaining = limit - len(confirmed)
    if remaining <= 0:
        return confirmed[:limit]
    inferred = store.list_memory_units_for_recall(
        memory_set_id=memory_set_id,
        current_time=current_time,
        scope_filters=[("self", "self")],
        include_memory_types=[memory_type],
        statuses=["inferred"],
        limit=remaining,
    )
    inferred.sort(key=_self_profile_sort_key, reverse=True)
    return [*confirmed, *inferred]


def list_active_self_profile_units(
    *,
    store: FileStore,
    memory_set_id: str,
    current_time: str,
    preference_limit: int = 32,
    tendency_limit: int = 16,
) -> dict[str, list[dict[str, Any]]]:
    """選択中 memory_set の active な自己傾向（tendency）と自己の好み（preference）を confirmed 優先で取得する。"""
    tendencies = _list_status_prioritized_self_units(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        memory_type="tendency",
        limit=tendency_limit,
    )
    preferences = _list_status_prioritized_self_units(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        memory_type="preference",
        limit=preference_limit,
    )
    return {
        "tendencies": tendencies,
        "preferences": preferences,
    }


def _project_context_item(unit: dict[str, Any]) -> dict[str, Any]:
    qualifiers = unit.get("qualifiers") if isinstance(unit.get("qualifiers"), dict) else {}
    item: dict[str, Any] = {
        "memory_type": unit.get("memory_type"),
        "status": unit.get("status"),
        "summary_text": unit.get("summary_text"),
        "confidence": round(clamp_score(unit.get("confidence")), 2),
        "salience": round(clamp_score(unit.get("salience")), 2),
        "formed_time_label": _format_life_time_label(unit.get("formed_at")),
        "last_confirmed_time_label": _format_life_time_label(unit.get("last_confirmed_at")),
    }
    if unit.get("memory_type") == "preference":
        polarity = optional_text(qualifiers.get("polarity"))
        if polarity is not None:
            item["polarity"] = polarity
    return item


def build_self_profile_context(
    *,
    store: FileStore,
    memory_set_id: str,
    current_time: str,
) -> dict[str, Any] | None:
    """判断・自律作業へ常時渡す自己の好みと性格傾向の派生 view を構築する。内部IDは含めない。"""
    units = list_active_self_profile_units(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        preference_limit=SELF_PROFILE_CONTEXT_PREFERENCE_LIMIT,
        tendency_limit=SELF_PROFILE_CONTEXT_TENDENCY_LIMIT,
    )
    tendencies = [
        _project_context_item(unit)
        for unit in units["tendencies"][:SELF_PROFILE_CONTEXT_TENDENCY_LIMIT]
    ]
    core_preferences = [
        _project_context_item(unit)
        for unit in units["preferences"][:SELF_PROFILE_CONTEXT_PREFERENCE_LIMIT]
    ]
    if not tendencies and not core_preferences:
        return None
    return {
        "tendencies": tendencies,
        "core_preferences": core_preferences,
    }


def _project_inspection_item(unit: dict[str, Any]) -> dict[str, Any]:
    qualifiers = unit.get("qualifiers") if isinstance(unit.get("qualifiers"), dict) else {}
    polarity = optional_text(qualifiers.get("polarity")) if unit.get("memory_type") == "preference" else None
    return {
        "memory_unit_id": unit.get("memory_unit_id"),
        "memory_type": unit.get("memory_type"),
        "summary_text": unit.get("summary_text"),
        "status": unit.get("status"),
        "confidence": unit.get("confidence"),
        "salience": unit.get("salience"),
        "polarity": polarity,
        "formed_at": unit.get("formed_at"),
        "last_confirmed_at": unit.get("last_confirmed_at"),
        "updated_at": unit.get("updated_at") or unit.get("last_confirmed_at") or unit.get("formed_at"),
    }


def build_self_profile_inspection(
    *,
    store: FileStore,
    memory_set_id: str,
    current_time: str,
) -> dict[str, list[dict[str, Any]]]:
    """inspection API / Web UI 向けの読み取り専用 snapshot を構築する。"""
    units = list_active_self_profile_units(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        preference_limit=SELF_PROFILE_INSPECTION_PREFERENCE_LIMIT,
        tendency_limit=SELF_TENDENCY_MAX_ACTIVE,
    )
    return {
        "tendencies": [
            _project_inspection_item(unit)
            for unit in units["tendencies"][:SELF_TENDENCY_MAX_ACTIVE]
        ],
        "preferences": [
            _project_inspection_item(unit)
            for unit in units["preferences"][:SELF_PROFILE_INSPECTION_PREFERENCE_LIMIT]
        ],
    }


def build_memory_context_self_preferences(
    *,
    store: FileStore,
    memory_set_id: str,
    current_time: str,
) -> list[dict[str, Any]]:
    """memory_interpretation へ渡す現在 active な自己の好み一覧（同軸更新の predicate 引き継ぎ用）。"""
    units = list_active_self_profile_units(
        store=store,
        memory_set_id=memory_set_id,
        current_time=current_time,
        preference_limit=SELF_PROFILE_MEMORY_INTERPRETATION_PREFERENCE_LIMIT,
        tendency_limit=0,
    )
    items: list[dict[str, Any]] = []
    for unit in units["preferences"][:SELF_PROFILE_MEMORY_INTERPRETATION_PREFERENCE_LIMIT]:
        qualifiers = unit.get("qualifiers") if isinstance(unit.get("qualifiers"), dict) else {}
        items.append(
            {
                "predicate": unit.get("predicate"),
                "object_ref_or_value": unit.get("object_ref_or_value"),
                "polarity": optional_text(qualifiers.get("polarity")),
                "status": unit.get("status"),
                "summary_text": unit.get("summary_text"),
                "formed_time_label": _format_life_time_label(unit.get("formed_at")),
                "last_confirmed_time_label": _format_life_time_label(unit.get("last_confirmed_at")),
            }
        )
    return items
