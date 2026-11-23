from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from otomekairo.llm.contracts import LLMError, validate_known_person_references, validate_scope_identity
from otomekairo.memory.drive_state import DRIVE_MAX_ACTIVE
from otomekairo.memory.utils import parse_iso


INTEREST_DURATION = timedelta(hours=48)
_OPERATIONS = ("create", "update", "end")
_KEYS = {
    "operation", "drive_id", "focus_scope_type", "focus_scope_key", "summary_text", "salience", "evidence_refs",
}


def prepare_interest_updates(
    *,
    updates: Any,
    active_drives: list[dict[str, Any]],
    evidence_sources: list[dict[str, Any]],
    episode: dict[str, Any],
    person_refs: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(updates, list):
        return [], [{"reason": "drive_updates は配列である必要があります。"}]

    by_id = {drive["drive_id"]: drive for drive in active_drives}
    target_counts = Counter(
        item["drive_id"] for item in updates if isinstance(item, dict) and isinstance(item.get("drive_id"), str)
    )
    evidence = {source["ref"]: source for source in evidence_sources}
    finished_at = parse_iso(episode["formed_at"])
    rejected = []
    prepared = []
    create_count = 0
    for index, item in enumerate(updates):
        try:
            if not isinstance(item, dict) or item.keys() != _KEYS or item.get("operation") not in _OPERATIONS:
                raise ValueError("志向の更新項目が契約を満たしていません。")
            operation = item["operation"]
            drive_id = item["drive_id"]
            scope_type = item["focus_scope_type"]
            scope_key = item["focus_scope_key"]
            text = item["summary_text"]
            salience = item["salience"]
            target = _validate_target(
                operation=operation, drive_id=drive_id, scope_type=scope_type, scope_key=scope_key,
                by_id=by_id, target_counts=target_counts, person_refs=person_refs,
            )
            if operation == "end":
                if text is not None or salience is not None:
                    raise ValueError("終了には本文と重要度を設定しません。")
            elif (
                not isinstance(text, str) or not text.strip() or len(text.strip().splitlines()) != 1
                or type(salience) not in (int, float) or not 0 <= salience <= 1
            ):
                raise ValueError("形成・更新には一行の本文と 0〜1 の重要度が必要です。")

            refs = item["evidence_refs"]
            if (
                not isinstance(refs, list) or not refs
                or any(not isinstance(ref, str) or ref not in evidence for ref in refs)
                or len(set(refs)) != len(refs)
            ):
                raise ValueError("根拠には資料表にある重複しない参照が必要です。")
            source_at = _latest_current_evidence(
                [evidence[ref] for ref in refs], episode=episode, finished_at=finished_at,
            )
            if target is not None and (
                source_at < parse_iso(target["source_updated_at"])
                or (operation == "update" and (
                    source_at == parse_iso(target["source_updated_at"])
                    or not set(refs).difference(target["supporting_evidence_refs"])
                ))
            ):
                raise ValueError("現在の志向より新しい根拠が必要です。")
            if operation != "end" and source_at + INTEREST_DURATION <= finished_at:
                raise ValueError("志向の根拠は既に有効期間を過ぎています。")
            if operation == "create":
                if create_count >= DRIVE_MAX_ACTIVE:
                    raise ValueError("一回に形成できる志向は最大3件です。")
                create_count += 1
        except (ValueError, LLMError) as exc:
            rejected.append({"item_index": index, "reason": str(exc)})
            continue

        prepared.append({
            "item_index": index,
            "operation": operation,
            "drive_id": drive_id,
            "expected_updated_at": target["updated_at"] if target is not None else None,
            "expected_cycle_id": target["source_cycle_id"] if target is not None else None,
            "focus_scope_type": scope_type if target is None else target["focus_scope_type"],
            "focus_scope_key": scope_key if target is None else target["focus_scope_key"],
            "summary_text": text.strip() if text is not None else None,
            "salience": salience,
            "supporting_evidence_refs": refs,
            "supporting_evidence_event_ids": list(dict.fromkeys(
                evidence[ref]["event_id"] for ref in refs if "event_id" in evidence[ref]
            )),
            "source_updated_at": source_at.astimezone().isoformat(),
            "expires_at": (source_at + INTEREST_DURATION).astimezone().isoformat(),
        })
    return prepared, rejected


def _validate_target(
    *, operation: str, drive_id: Any, scope_type: Any, scope_key: Any,
    by_id: dict[str, dict[str, Any]], target_counts: Counter[str], person_refs: set[str],
) -> dict[str, Any] | None:
    if operation == "create":
        if drive_id is not None or not isinstance(scope_type, str) or not isinstance(scope_key, str):
            raise ValueError("形成には対象の scope が必要です。")
        validate_scope_identity(scope_type=scope_type, scope_key=scope_key, label="drive_updates")
        if scope_key != scope_key.strip():
            raise ValueError("志向の scope_key は正規化済みの値が必要です。")
        validate_known_person_references({"scope_key": scope_key}, person_refs=person_refs)
        return None
    if (
        not isinstance(drive_id, str) or drive_id not in by_id or target_counts[drive_id] != 1
        or scope_type is not None or scope_key is not None
    ):
        raise ValueError("更新・終了は提示された一意の志向 ID を参照します。")
    return by_id[drive_id]


def _latest_current_evidence(
    sources: list[dict[str, Any]], *, episode: dict[str, Any], finished_at: datetime,
) -> datetime:
    times = []
    for source in sources:
        usage = source["usage_roles"]
        current_event = source.get("event_id") in episode["linked_event_ids"]
        observation = "observation" in usage
        primary = (
            source.get("role") in {"person", "observation", "capability"}
            or source.get("kind") in {"capability_result", "autonomous_run_terminal"}
            or "observation_result" in usage
        )
        if not primary:
            raise ValueError("志向の根拠には本人発話、観測、実行結果を選びます。")
        occurred_at = source.get("observed_at") if observation else source.get("created_at")
        if not isinstance(occurred_at, str):
            raise ValueError("根拠の発生時刻がありません。")
        occurred = parse_iso(occurred_at)
        if occurred > finished_at:
            raise ValueError("当回の終了より後の資料は使用できません。")
        if current_event or observation:
            times.append(occurred)
    if not times:
        raise ValueError("志向の形成・更新・終了には当回の一次資料が必要です。")
    return max(times)
