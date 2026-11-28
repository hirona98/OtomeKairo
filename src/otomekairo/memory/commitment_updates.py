from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime
from typing import Any

from otomekairo.memory.actions import COMMITMENT_STATE_VALUES
from otomekairo.memory.utils import clamp_score, merged_cycle_ids, merged_event_ids, parse_iso


_ITEM_KEYS = {"memory_unit_id", "evidence_refs", "reason_summary", "commitment_state", "summary_text"}
TERMINAL_COMMITMENT_STATES = {"done", "cancelled"}
TERMINAL_COMMITMENT_SALIENCE_CAP = 0.35


def prepare_commitment_updates(
    *,
    updates: Any,
    active_commitments: list[dict[str, Any]],
    evidence_sources: list[dict[str, Any]],
    episode: dict[str, Any],
    corrected_memory_unit_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(updates, list):
        return [], [{"item_index": None, "reason": "commitment_updates は配列である必要があります。"}]

    by_id = {unit["memory_unit_id"]: unit for unit in active_commitments}
    target_counts = Counter(
        item["memory_unit_id"]
        for item in updates
        if isinstance(item, dict) and isinstance(item.get("memory_unit_id"), str)
    )
    evidence = {source["ref"]: source for source in evidence_sources}
    finished_at = parse_iso(episode["formed_at"])
    prepared: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for index, item in enumerate(updates):
        try:
            if not isinstance(item, dict) or set(item) != _ITEM_KEYS:
                raise ValueError("commitment_updates の項目が契約を満たしていません。")
            unit_id = item["memory_unit_id"]
            if not isinstance(unit_id, str) or unit_id not in by_id or target_counts[unit_id] != 1:
                raise ValueError("約束の状態遷移は提示された一意の memory_unit_id を参照します。")
            if unit_id in corrected_memory_unit_ids:
                raise ValueError("同ターンで訂正対象になった約束は状態遷移を行いません。")
            existing = by_id[unit_id]

            next_state = item["commitment_state"]
            if not isinstance(next_state, str) or next_state not in COMMITMENT_STATE_VALUES:
                raise ValueError("commitment_state が不正です。")
            if next_state == existing.get("commitment_state"):
                raise ValueError("現在と同じ commitment_state への変更は不要です。")

            reason_summary = item["reason_summary"]
            if not isinstance(reason_summary, str) or not reason_summary.strip():
                raise ValueError("約束の状態遷移には理由（reason_summary）が必要です。")
            summary_text = item["summary_text"]
            if not isinstance(summary_text, str) or not summary_text.strip() or len(summary_text.strip().splitlines()) != 1:
                raise ValueError("約束の状態遷移には一行の summary_text が必要です。")

            refs = item["evidence_refs"]
            if (
                not isinstance(refs, list)
                or not refs
                or any(not isinstance(ref, str) or ref not in evidence for ref in refs)
                or len(set(refs)) != len(refs)
            ):
                raise ValueError("根拠には資料表にある重複しない参照が必要です。")

            _validate_commitment_evidence(
                [evidence[ref] for ref in refs],
                episode=episode,
                finished_at=finished_at,
            )
        except ValueError as exc:
            rejected.append(_rejected_entry(index=index, item=item, reason=str(exc)))
            continue

        evidence_event_ids = list(
            dict.fromkeys(evidence[ref]["event_id"] for ref in refs if "event_id" in evidence[ref])
        )
        prepared.append({
            "item_index": index,
            "memory_unit_id": unit_id,
            "existing_unit": existing,
            "commitment_state": next_state,
            "summary_text": summary_text.strip(),
            "reason_summary": reason_summary.strip(),
            "evidence_refs": refs,
            "evidence_event_ids": evidence_event_ids,
        })
    return prepared, rejected


def build_commitment_update_actions(
    *,
    action_resolver: Any,
    memory_set_id: str,
    finished_at: str,
    cycle_id: str,
    event_ids: list[str],
    updates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for item in updates:
        existing = item["existing_unit"]
        after = deepcopy(existing)
        after["commitment_state"] = item["commitment_state"]
        after["summary_text"] = item["summary_text"]
        after["last_confirmed_at"] = finished_at
        if item["commitment_state"] in TERMINAL_COMMITMENT_STATES:
            after["salience"] = min(clamp_score(existing.get("salience")), TERMINAL_COMMITMENT_SALIENCE_CAP)
        action_event_ids = item["evidence_event_ids"] or event_ids
        after["evidence_event_ids"] = merged_event_ids(existing.get("evidence_event_ids", []), action_event_ids)
        after["evidence_cycle_ids"] = merged_cycle_ids(existing.get("evidence_cycle_ids", []), [cycle_id])
        actions.append(
            action_resolver.build_memory_action(
                operation="refine",
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                memory_unit=after,
                related_memory_unit_ids=[],
                before_snapshot=existing,
                after_snapshot=after,
                reason=item["reason_summary"],
                event_ids=action_event_ids,
            )
        )
    return actions


def _validate_commitment_evidence(
    sources: list[dict[str, Any]],
    *,
    episode: dict[str, Any],
    finished_at: datetime,
) -> None:
    for source in sources:
        allowed = source.get("state_update_kinds") or []
        if "commitment_update" not in allowed:
            raise ValueError("約束の状態遷移には当回の本人発話、観測、実行結果、または自己の応答を選びます。")
        usage = source.get("usage_roles", [])
        occurred_at = (
            source.get("observed_at")
            if "observation" in usage
            else source.get("created_at") or (episode["formed_at"] if "autonomous_run" in usage else None)
        )
        if not isinstance(occurred_at, str):
            raise ValueError("根拠の発生時刻がありません。")
        if parse_iso(occurred_at) > finished_at:
            raise ValueError("当回の終了より後の資料は使用できません。")


def _rejected_entry(*, index: int, item: Any, reason: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"item_index": index, "reason": reason}
    if isinstance(item, dict):
        if isinstance(item.get("memory_unit_id"), str):
            entry["memory_unit_id"] = item["memory_unit_id"]
        if isinstance(item.get("commitment_state"), str):
            entry["commitment_state"] = item["commitment_state"]
        if isinstance(item.get("evidence_refs"), list):
            entry["evidence_refs"] = [ref for ref in item["evidence_refs"] if isinstance(ref, str)]
    return entry
