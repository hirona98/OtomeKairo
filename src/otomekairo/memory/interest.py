from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from otomekairo.llm.contracts import LLMError, validate_known_person_references, validate_scope_identity
from otomekairo.memory.drive_state import DRIVE_MAX_ACTIVE
from otomekairo.memory.utils import parse_iso


INTEREST_DURATION = timedelta(hours=48)
_SECTION_KEYS = {"create", "update", "end"}
_CREATE_KEYS = {"evidence_refs", "reason_summary", "focus_scope_type", "focus_scope_key", "summary_text", "salience"}
_UPDATE_KEYS = {"drive_id", "evidence_refs", "reason_summary", "summary_text", "salience"}
_END_KEYS = {"drive_id", "evidence_refs", "reason_summary"}
_STATE_KIND_BY_OPERATION = {
    "create": "interest_create",
    "update": "interest_update",
    "end": "interest_end",
}


def empty_interest_updates() -> dict[str, list[dict[str, Any]]]:
    return {"create": [], "update": [], "end": []}


def prepare_interest_updates(
    *,
    updates: Any,
    active_drives: list[dict[str, Any]],
    evidence_sources: list[dict[str, Any]],
    episode: dict[str, Any],
    person_refs: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(updates, dict) or set(updates) != _SECTION_KEYS:
        return [], [{"operation": None, "item_index": None, "reason": "interest_updates は create / update / end を持つ object です。"}]
    for key in ("create", "update", "end"):
        if not isinstance(updates[key], list):
            return [], [{"operation": key, "item_index": None, "reason": f"interest_updates.{key} は配列である必要があります。"}]

    by_id = {drive["drive_id"]: drive for drive in active_drives}
    target_counts = Counter(
        item["drive_id"]
        for key in ("update", "end")
        for item in updates[key]
        if isinstance(item, dict) and isinstance(item.get("drive_id"), str)
    )
    evidence = {source["ref"]: source for source in evidence_sources}
    finished_at = parse_iso(episode["formed_at"])
    rejected: list[dict[str, Any]] = []
    prepared: list[dict[str, Any]] = []
    create_count = 0

    for operation, expected_keys in (("create", _CREATE_KEYS), ("update", _UPDATE_KEYS), ("end", _END_KEYS)):
        for index, item in enumerate(updates[operation]):
            try:
                if not isinstance(item, dict) or set(item) != expected_keys:
                    raise ValueError(f"interest_updates.{operation} の項目が契約を満たしていません。")
                reason_summary = item["reason_summary"]
                if not isinstance(reason_summary, str) or not reason_summary.strip():
                    raise ValueError("関心の変更には理由（reason_summary）が必要です。")

                if operation == "create":
                    scope_type = item["focus_scope_type"]
                    scope_key = item["focus_scope_key"]
                    if not isinstance(scope_type, str) or not isinstance(scope_key, str):
                        raise ValueError("形成には対象の scope が必要です。")
                    validate_scope_identity(scope_type=scope_type, scope_key=scope_key, label="interest_updates.create")
                    if scope_key != scope_key.strip():
                        raise ValueError("関心の scope_key は正規化済みの値が必要です。")
                    validate_known_person_references({"scope_key": scope_key}, person_refs=person_refs)
                    drive_id = None
                    target = None
                else:
                    drive_id = item["drive_id"]
                    if not isinstance(drive_id, str) or drive_id not in by_id or target_counts[drive_id] != 1:
                        raise ValueError("更新・終了は提示された一意の関心 ID を参照します。")
                    target = by_id[drive_id]
                    scope_type = target["focus_scope_type"]
                    scope_key = target["focus_scope_key"]

                if operation == "end":
                    summary_text = None
                    salience = None
                else:
                    text = item["summary_text"]
                    salience = item["salience"]
                    if (
                        not isinstance(text, str)
                        or not text.strip()
                        or len(text.strip().splitlines()) != 1
                        or type(salience) not in (int, float)
                        or not 0 <= salience <= 1
                    ):
                        raise ValueError("形成・更新には一行の本文と 0〜1 の重要度が必要です。")
                    summary_text = text.strip()
                    if (
                        operation == "update"
                        and summary_text == target["summary_text"]
                        and round(float(salience), 4) == round(float(target["salience"]), 4)
                    ):
                        raise ValueError("本文と重要度に変化がない関心は更新せず維持します。")

                refs = item["evidence_refs"]
                if (
                    not isinstance(refs, list)
                    or not refs
                    or any(not isinstance(ref, str) or ref not in evidence for ref in refs)
                    or len(set(refs)) != len(refs)
                ):
                    raise ValueError("根拠には資料表にある重複しない参照が必要です。")

                source_at = _latest_valid_evidence(
                    [evidence[ref] for ref in refs],
                    required_kind=_STATE_KIND_BY_OPERATION[operation],
                    episode=episode,
                    finished_at=finished_at,
                )
                if target is not None and (
                    source_at < parse_iso(target["source_updated_at"])
                    or (
                        operation == "update"
                        and (
                            source_at == parse_iso(target["source_updated_at"])
                            or not set(refs).difference(target["supporting_evidence_refs"])
                        )
                    )
                ):
                    raise ValueError("現在の関心より新しい根拠が必要です。")
                if operation != "end" and source_at + INTEREST_DURATION <= finished_at:
                    raise ValueError("関心の根拠は既に有効期間を過ぎています。")
                if operation == "create":
                    if create_count >= DRIVE_MAX_ACTIVE:
                        raise ValueError("一回に形成できる関心は最大3件です。")
                    create_count += 1
            except (ValueError, LLMError) as exc:
                rejected.append(_rejected_entry(operation=operation, index=index, item=item, reason=str(exc)))
                continue

            prepared.append({
                "item_index": index,
                "operation": operation,
                "drive_id": drive_id,
                "expected_updated_at": target["updated_at"] if target is not None else None,
                "expected_cycle_id": target["source_cycle_id"] if target is not None else None,
                "focus_scope_type": scope_type,
                "focus_scope_key": scope_key,
                "summary_text": summary_text,
                "salience": float(salience) if salience is not None else None,
                "reason_summary": reason_summary.strip(),
                "supporting_evidence_refs": refs,
                "supporting_evidence_event_ids": list(dict.fromkeys(
                    evidence[ref]["event_id"] for ref in refs if "event_id" in evidence[ref]
                )),
                "source_updated_at": source_at.astimezone().isoformat(),
                "expires_at": (source_at + INTEREST_DURATION).astimezone().isoformat(),
            })
    return prepared, rejected


def _latest_valid_evidence(
    sources: list[dict[str, Any]],
    *,
    required_kind: str,
    episode: dict[str, Any],
    finished_at: datetime,
) -> datetime:
    times: list[datetime] = []
    for source in sources:
        allowed = source.get("state_update_kinds") or []
        if required_kind not in allowed:
            if required_kind == "interest_end":
                raise ValueError("関心の終了には当回の本人発話、観測、実行結果、または自己の応答を選びます。")
            raise ValueError("関心の形成・更新には当回の本人発話、観測、実行結果を選びます。")
        usage = source.get("usage_roles", [])
        occurred_at = (
            source.get("observed_at")
            if "observation" in usage
            else source.get("created_at") or (episode["formed_at"] if "autonomous_run" in usage else None)
        )
        if not isinstance(occurred_at, str):
            raise ValueError("根拠の発生時刻がありません。")
        occurred = parse_iso(occurred_at)
        if occurred > finished_at:
            raise ValueError("当回の終了より後の資料は使用できません。")
        times.append(occurred)
    if not times:
        raise ValueError("関心の更新には当回の一次資料が必要です。")
    return max(times)


def _rejected_entry(*, operation: str, index: int, item: Any, reason: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"operation": operation, "item_index": index, "reason": reason}
    if isinstance(item, dict):
        if isinstance(item.get("drive_id"), str):
            entry["drive_id"] = item["drive_id"]
        if isinstance(item.get("evidence_refs"), list):
            entry["evidence_refs"] = [ref for ref in item["evidence_refs"] if isinstance(ref, str)]
    return entry
