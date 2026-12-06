from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import math
import re
from typing import TYPE_CHECKING, Any

from otomekairo.llm.embeddings import embed_text_batches
from otomekairo.memory.utils import (
    NON_SEMANTIC_QUALIFIER_KEYS,
    memory_object_reference,
    normalized_memory_object_hint,
    build_memory_unit_semantic_text,
    source_text_hash,
    clamp_score,
    local_datetime,
    merged_cycle_ids,
    merged_event_ids,
    optional_text,
    semantic_qualifiers,
    timestamp_sort_key,
)
from otomekairo.store.file_store import FileStore
from otomekairo.memory.grounding import CONFIRMED_SUPPORT_KINDS

if TYPE_CHECKING:
    from otomekairo.llm.client import LLMClient


# 定数
NO_WRITE_CONFIDENCE_FLOOR = 0.35
NO_WRITE_SALIENCE_FLOOR = 0.2
INTERPRETATION_CONFIDENCE_FLOOR = 0.58
RELATION_CONFIDENCE_FLOOR = 0.6

ACTIVE_MEMORY_STATUSES = {"inferred", "confirmed"}
REVIVABLE_MEMORY_STATUSES = {"inferred", "confirmed", "dormant"}
DIRECT_SOURCE_VALUES = {
    "explicit_statement",
    "explicit_confirmation",
    "explicit_correction",
}
SEMANTIC_EXCLUDED_QUALIFIER_KEYS = NON_SEMANTIC_QUALIFIER_KEYS
PARALLEL_MEMORY_TYPES = {
    "commitment",
    "interpretation",
    "preference",
    "tendency",
    "relation",
}
SEMANTIC_REFINE_THRESHOLD = 0.9
SEMANTIC_REFINE_MEMORY_TYPES = {"interpretation"}
COMMITMENT_STATE_VALUES = {"open", "waiting_confirmation", "on_hold", "done", "cancelled"}
TERMINAL_COMMITMENT_STATES = {"done", "cancelled"}
CONFIDENCE_HINT_SCORES = {
    "low": 0.34,
    "medium": 0.66,
    "high": 0.86,
}
SALIENCE_HINT_SCORES = {
    "low": 0.18,
    "medium": 0.58,
    "high": 0.78,
}
SESSION_SCOPED_COMMITMENT_HOURS = 6
SESSION_SCOPED_COMMITMENT_CONFIDENCE_CAP = 0.58
SESSION_SCOPED_COMMITMENT_SALIENCE_CAP = 0.36
SELF_PREFERENCE_INITIAL_CONFIDENCE_CAP = 0.72
SELF_PREFERENCE_INITIAL_SALIENCE_FLOOR = 0.6
NAMED_ENTITY_REF_PREFIXES = ("person:", "place:", "tool:")


# 解決器
class MemoryActionResolver:
    def __init__(self, *, store: FileStore, llm: "LLMClient | None" = None) -> None:
        # 依存関係
        self.store = store
        self.llm = llm

    def resolve_visual_daily_memory_actions(
        self, *, memory_set_id: str, finished_at: str, reviewed_candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Build only the action and target explicitly selected by semantic review."""
        actions = []
        updated_targets: set[str] = set()
        for reviewed in reviewed_candidates:
            relation, existing = reviewed["relation"], reviewed["existing_memory"]
            if relation not in {"same", "refine", "parallel", "conflict", "new"}:
                raise ValueError("保存できない視覚記憶の関係判定です。")
            if (relation == "new") != (existing is None):
                raise ValueError("視覚記憶の関係判定と対象正本が一致しません。")
            candidate = self._normalized_candidate(reviewed["candidate"], finished_at=finished_at)
            if (candidate["memory_type"] != "interpretation" or candidate["scope_type"] != "topic"
                    or candidate["predicate"] != "visual_daily_pattern" or candidate["status"] != "inferred"
                    or candidate["object_ref_or_value"] is not None):
                raise ValueError("視覚記憶の候補契約が不正です。")
            if existing is not None:
                if (existing["memory_set_id"] != memory_set_id or existing["memory_type"] != "interpretation"
                        or existing["scope_type"] != "topic" or existing["predicate"] != "visual_daily_pattern"
                        or existing["status"] not in REVIVABLE_MEMORY_STATUSES):
                    raise ValueError("視覚記憶の対象正本が不正です。")
            if relation in {"same", "refine"}:
                target = existing["memory_unit_id"]
                if target in updated_targets or candidate["scope_key"] != existing["scope_key"]:
                    raise ValueError("視覚記憶の対象正本が重複または不一致です。")
                updated_targets.add(target)
                # 観測根拠は本文の更新とは独立に蓄積する。
                qualifiers = candidate["qualifiers"]
                qualifiers["support_group_refs"] = list(dict.fromkeys([
                    *existing["qualifiers"].get("support_group_refs", []),
                    existing["qualifiers"]["duplicate_group_id"], *qualifiers["support_group_refs"],
                ]))
                evidence = {}
                for group in [*existing["qualifiers"].get("visual_evidence", []), *qualifiers["visual_evidence"]]:
                    ref = group["duplicate_group_id"]
                    if ref in evidence and evidence[ref] != group:
                        raise ValueError("視覚記憶の同じ根拠IDに異なる観測情報があります。")
                    evidence[ref] = group
                qualifiers["visual_evidence"] = list(evidence.values())
                builder = self.build_reinforced_memory_unit if relation == "same" else self.build_refined_memory_unit
                unit = builder(existing=existing, candidate=candidate, finished_at=finished_at, event_ids=[], cycle_ids=[])
                operation = "reinforce" if relation == "same" else "refine"
            else:
                unit = self.build_new_memory_unit(
                    memory_set_id=memory_set_id, finished_at=finished_at, event_ids=[], cycle_ids=[], candidate=candidate)
                operation = "create"
            # 弱い視覚推定の反復で重みを増幅せず、既存の確認済みの重みも落とさない。
            for key, cap in (("confidence", 0.55), ("salience", 0.45)):
                previous = float(existing[key]) if relation in {"same", "refine"} else 0.0
                unit[key] = max(previous, min(float(unit[key]), cap))
            action = self.build_memory_action(
                operation=operation, memory_set_id=memory_set_id, finished_at=finished_at,
                memory_unit=unit,
                related_memory_unit_ids=[existing["memory_unit_id"]] if relation in {"parallel", "conflict"} else [],
                before_snapshot=existing if relation in {"same", "refine"} else None,
                after_snapshot=unit, reason=candidate["reason"], event_ids=[])
            action["visual_daily_review"] = {
                "relation": relation, "target_memory_unit_id": existing["memory_unit_id"] if existing else None,
                "candidate_indexes": reviewed["candidate_indexes"],
            }
            actions.append(action)
        return actions

    def resolve_memory_actions(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        embedding_definition: dict[str, Any] | None = None,
        allow_summary: bool = False,
    ) -> list[dict[str, Any]]:
        return self.resolve_memory_actions_batch(
            memory_set_id=memory_set_id, finished_at=finished_at,
            event_ids=event_ids, cycle_ids=cycle_ids, candidates=[candidate],
            embedding_definition=embedding_definition, allow_summary=allow_summary,
        )

    def resolve_memory_actions_batch(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidates: list[dict[str, Any]],
        embedding_definition: dict[str, Any] | None = None,
        allow_summary: bool = False,
        pending_memory_units: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        action_groups = self.resolve_memory_actions_entries(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            entries=[
                (candidate, event_ids, cycle_ids)
                for candidate in candidates
            ],
            embedding_definition=embedding_definition,
            allow_summary=allow_summary,
            pending_memory_units=pending_memory_units,
        )
        return [action for group in action_groups for action in group]

    def resolve_memory_actions_entries(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        entries: list[tuple[dict[str, Any], list[str], list[str]]],
        embedding_definition: dict[str, Any] | None = None,
        allow_summary: bool = False,
        pending_memory_units: list[dict[str, Any]] | None = None,
    ) -> list[list[dict[str, Any]]]:
        # 全候補を保存前の正本へ照合し、必要な意味比較だけをまとめる。
        prepared: list[tuple[dict[str, Any], list[dict[str, Any]], list[str], list[str]]] = []
        comparisons: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for candidate, event_ids, cycle_ids in entries:
            normalized = self._canonicalized_candidate_refs(
                memory_set_id=memory_set_id,
                candidate=self._normalized_candidate(candidate, finished_at=finished_at),
            )
            matches = []
            if not self._should_noop_candidate(normalized, allow_summary=allow_summary):
                matches = self._ordered_matches(self.store.find_memory_units_for_compare(
                    memory_set_id=memory_set_id,
                    memory_type=normalized["memory_type"],
                    scope_type=normalized["scope_type"], scope_key=normalized["scope_key"],
                    subject_ref=normalized["subject_ref"], predicate=normalized["predicate"],
                    pending_memory_units=pending_memory_units,
                ))
            prepared.append((normalized, matches, event_ids, cycle_ids))
            comparisons.append((normalized, self._semantic_comparison_matches(
                candidate=normalized, matches=matches, embedding_definition=embedding_definition,
            )))

        annotated = self._annotate_semantic_match_batches(
            comparisons=comparisons, embedding_definition=embedding_definition,
            memory_set_id=memory_set_id,
        )
        action_groups: list[list[dict[str, Any]]] = []
        for (candidate, matches, event_ids, cycle_ids), semantic_matches in zip(prepared, annotated, strict=True):
            action_groups.append(self._resolve_prepared_memory_actions(
                memory_set_id=memory_set_id, finished_at=finished_at,
                event_ids=event_ids, cycle_ids=cycle_ids, candidate=candidate,
                matches=matches,
                semantic_refine_match=self._semantic_refine_match(semantic_matches, candidate),
                allow_summary=allow_summary,
                pending_memory_units=pending_memory_units,
            ))
        return action_groups

    def _resolve_prepared_memory_actions(
        self, *, memory_set_id: str, finished_at: str,
        event_ids: list[str], cycle_ids: list[str], candidate: dict[str, Any],
        matches: list[dict[str, Any]], semantic_refine_match: dict[str, Any] | None,
        allow_summary: bool,
        pending_memory_units: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        normalized_candidate = candidate
        actions = self._resolve_candidate_memory_actions(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            event_ids=event_ids,
            cycle_ids=cycle_ids,
            candidate=normalized_candidate,
            matches=matches,
            semantic_refine_match=semantic_refine_match,
            allow_summary=allow_summary,
        )
        if normalized_candidate["qualifiers"].get("replace_prior") is not True:
            return actions

        # LLM が同軸の置換を指定した場合、再確認経路でも旧理解を有効なまま残さない。
        resolved_ids = {action["memory_unit_id"] for action in actions}
        prior_actions: list[dict[str, Any]] = []
        for action in actions:
            target = action.get("memory_unit")
            if not isinstance(target, dict) or target.get("status") not in ACTIVE_MEMORY_STATUSES:
                continue
            matches = self.store.find_memory_units_for_compare(
                memory_set_id=memory_set_id,
                memory_type=target["memory_type"], scope_type=target["scope_type"],
                scope_key=target["scope_key"], subject_ref=target["subject_ref"],
                predicate=target["predicate"],
                pending_memory_units=pending_memory_units,
            )
            for existing in matches:
                if (
                    existing["status"] not in ACTIVE_MEMORY_STATUSES
                    or existing["memory_unit_id"] in resolved_ids
                    or (
                        target["memory_type"] == "commitment"
                        and existing.get("commitment_state") in TERMINAL_COMMITMENT_STATES
                    )
                ):
                    continue
                superseded = self.build_superseded_memory_unit(
                    existing=existing, finished_at=finished_at, event_ids=event_ids, cycle_ids=cycle_ids,
                )
                prior_actions.append(self.build_memory_action(
                    operation="supersede", memory_set_id=memory_set_id, finished_at=finished_at,
                    memory_unit=superseded, related_memory_unit_ids=[target["memory_unit_id"]],
                    before_snapshot=existing, after_snapshot=superseded,
                    reason=normalized_candidate["reason"], event_ids=event_ids,
                ))
                resolved_ids.add(existing["memory_unit_id"])
        return prior_actions + actions

    def _resolve_candidate_memory_actions(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        matches: list[dict[str, Any]],
        semantic_refine_match: dict[str, Any] | None,
        allow_summary: bool,
    ) -> list[dict[str, Any]]:
        normalized_candidate = candidate
        if self._should_noop_candidate(normalized_candidate, allow_summary=allow_summary):
            return []

        # 特別なstatus
        if normalized_candidate["status"] == "revoked":
            return self._resolve_revoke_request(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
                candidate=normalized_candidate,
                matches=matches,
            )
        if normalized_candidate["status"] == "dormant":
            return self._resolve_dormant_request(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
                candidate=normalized_candidate,
                matches=matches,
            )

        # 完了・取消済みの約束は履歴として保持し、新しい約束の候補で上書き再開・置換しない。
        effective_matches = (
            [
                match
                for match in matches
                if match.get("commitment_state") not in TERMINAL_COMMITMENT_STATES
            ]
            if normalized_candidate["memory_type"] == "commitment"
            else matches
        )

        # 一致選択
        same_memory_match = self._same_memory_match(effective_matches, normalized_candidate)
        primary_match = self._primary_match(effective_matches, normalized_candidate)
        # create経路
        if same_memory_match is None and primary_match is None and semantic_refine_match is None:
            return [
                self._build_create_action(
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    event_ids=event_ids,
                    cycle_ids=cycle_ids,
                    candidate=normalized_candidate,
                    related_memory_unit_ids=[],
                )
            ]

        # 再生成した要約は、同じ scope の正本を最新の本文へ更新する。
        if same_memory_match is not None:
            is_summary = normalized_candidate["memory_type"] == "summary"
            build_updated_unit = self.build_refined_memory_unit if is_summary else self.build_reinforced_memory_unit
            updated_unit = build_updated_unit(
                existing=same_memory_match,
                candidate=normalized_candidate,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
            )
            return [
                self.build_memory_action(
                    operation="refine" if is_summary else "reinforce",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=updated_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=same_memory_match,
                    after_snapshot=updated_unit,
                    reason=normalized_candidate["reason"],
                    event_ids=event_ids,
                )
            ]

        # refine経路
        if primary_match is not None and self.can_refine(primary_match, normalized_candidate):
            updated_unit = self.build_refined_memory_unit(
                existing=primary_match,
                candidate=normalized_candidate,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
            )
            return [
                self.build_memory_action(
                    operation="refine",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=updated_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=primary_match,
                    after_snapshot=updated_unit,
                    reason=normalized_candidate["reason"],
                    event_ids=event_ids,
                )
            ]

        # 置換付きrevoke
        if primary_match is not None and self._should_revoke_with_replacement(primary_match, normalized_candidate):
            return self._build_revoke_and_create_actions(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
                candidate=normalized_candidate,
                matches=effective_matches,
            )

        # 条件を満たす意味補助の更新は、object 差による通常の並存より先に採用する。
        if semantic_refine_match is not None:
            refined_candidate = deepcopy(normalized_candidate)
            if optional_text(refined_candidate.get("object_ref_or_value")) is None:
                refined_candidate["object_ref_or_value"] = semantic_refine_match["object_ref_or_value"]
                if "object_kind" in semantic_refine_match.get("qualifiers", {}):
                    refined_candidate["qualifiers"]["object_kind"] = semantic_refine_match["qualifiers"]["object_kind"]
            updated_unit = self.build_refined_memory_unit(
                existing=semantic_refine_match, candidate=refined_candidate,
                finished_at=finished_at, event_ids=event_ids, cycle_ids=cycle_ids,
            )
            return [self.build_memory_action(
                operation="refine", memory_set_id=memory_set_id, finished_at=finished_at,
                memory_unit=updated_unit, related_memory_unit_ids=[],
                before_snapshot=semantic_refine_match, after_snapshot=updated_unit,
                reason=normalized_candidate["reason"], event_ids=event_ids,
            )]

        # parallel経路
        if primary_match is not None and self._should_create_parallel(primary_match, normalized_candidate):
            return [
                self._build_create_action(
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    event_ids=event_ids,
                    cycle_ids=cycle_ids,
                    candidate=normalized_candidate,
                    related_memory_unit_ids=[],
                )
            ]

        # supersede経路
        if primary_match is not None and self._should_supersede(primary_match, normalized_candidate):
            new_unit = self.build_new_memory_unit(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
                candidate=normalized_candidate,
            )
            superseded_unit = self.build_superseded_memory_unit(
                existing=primary_match,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
            )
            return [
                self.build_memory_action(
                    operation="supersede",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=superseded_unit,
                    related_memory_unit_ids=[new_unit["memory_unit_id"]],
                    before_snapshot=primary_match,
                    after_snapshot=superseded_unit,
                    reason=normalized_candidate["reason"],
                    event_ids=event_ids,
                ),
                self.build_memory_action(
                    operation="create",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=new_unit,
                    related_memory_unit_ids=[primary_match["memory_unit_id"]],
                    before_snapshot=None,
                    after_snapshot=new_unit,
                    reason=normalized_candidate["reason"],
                    event_ids=event_ids,
                ),
            ]

        # 代替
        return []

    def build_new_memory_unit(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        # 記録
        return {
            "memory_unit_id": self.store.allocate_id("memory_unit"),
            "memory_set_id": memory_set_id,
            "memory_type": candidate["memory_type"],
            "scope_type": candidate["scope_type"],
            "scope_key": candidate["scope_key"],
            "subject_ref": candidate["subject_ref"],
            "predicate": candidate["predicate"],
            "object_ref_or_value": candidate.get("object_ref_or_value"),
            "summary_text": candidate["summary_text"].strip(),
            "status": candidate["status"],
            "commitment_state": candidate.get("commitment_state"),
            "confidence": clamp_score(candidate["confidence"]),
            "salience": clamp_score(candidate["salience"]),
            "formed_at": finished_at,
            "last_confirmed_at": finished_at if self._candidate_confirms_memory(candidate) else None,
            "valid_from": candidate.get("valid_from"),
            "valid_to": candidate.get("valid_to"),
            "evidence_event_ids": event_ids,
            "evidence_cycle_ids": cycle_ids,
            "qualifiers": candidate.get("qualifiers", {}),
        }

    def build_reinforced_memory_unit(
        self,
        *,
        existing: dict[str, Any],
        candidate: dict[str, Any],
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
    ) -> dict[str, Any]:
        # status決定
        next_status = existing["status"]
        if existing["status"] == "dormant":
            next_status = "confirmed" if self._candidate_confirms_memory(candidate) else candidate["status"]
        elif existing["status"] == "inferred" and self._candidate_confirms_memory(candidate):
            next_status = "confirmed"

        # 確認済みAt
        last_confirmed_at = existing.get("last_confirmed_at")
        if self._candidate_confirms_memory(candidate):
            last_confirmed_at = finished_at

        # 記録
        return {
            **existing,
            "summary_text": existing["summary_text"],
            "status": next_status,
            "commitment_state": candidate.get("commitment_state") or existing.get("commitment_state"),
            "confidence": max(clamp_score(existing["confidence"]), clamp_score(candidate["confidence"])),
            "salience": max(clamp_score(existing["salience"]), clamp_score(candidate["salience"])),
            "last_confirmed_at": last_confirmed_at,
            "valid_from": candidate.get("valid_from") or existing.get("valid_from"),
            "valid_to": candidate.get("valid_to") or existing.get("valid_to"),
            "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_ids),
            "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
            "qualifiers": self._merged_qualifiers(existing, candidate),
        }

    def build_refined_memory_unit(
        self,
        *,
        existing: dict[str, Any],
        candidate: dict[str, Any],
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
    ) -> dict[str, Any]:
        # status決定
        next_status = existing["status"]
        if self._candidate_confirms_memory(candidate):
            next_status = "confirmed"
        elif existing["status"] == "dormant":
            next_status = "inferred"

        # 確認済みAt
        last_confirmed_at = existing.get("last_confirmed_at")
        if self._candidate_confirms_memory(candidate):
            last_confirmed_at = finished_at

        # 記録
        return {
            **existing,
            "object_ref_or_value": candidate.get("object_ref_or_value"),
            "summary_text": candidate["summary_text"].strip(),
            "status": next_status,
            "commitment_state": candidate.get("commitment_state") or existing.get("commitment_state"),
            "confidence": max(clamp_score(existing["confidence"]), clamp_score(candidate["confidence"])),
            "salience": max(clamp_score(existing["salience"]), clamp_score(candidate["salience"])),
            "last_confirmed_at": last_confirmed_at,
            "valid_from": candidate.get("valid_from") or existing.get("valid_from"),
            "valid_to": candidate.get("valid_to") or existing.get("valid_to"),
            "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_ids),
            "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
            "qualifiers": self._merged_qualifiers(existing, candidate),
        }

    def build_superseded_memory_unit(
        self,
        *,
        existing: dict[str, Any],
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
    ) -> dict[str, Any]:
        # 記録
        return {
            **existing,
            "status": "superseded",
            "salience": min(clamp_score(existing["salience"]), 0.2),
            "valid_to": finished_at,
            "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_ids),
            "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
        }

    def build_revoked_memory_unit(
        self,
        *,
        existing: dict[str, Any],
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
    ) -> dict[str, Any]:
        # 記録
        return {
            **existing,
            "status": "revoked",
            "confidence": min(clamp_score(existing["confidence"]), 0.2),
            "salience": min(clamp_score(existing["salience"]), 0.1),
            "valid_to": finished_at,
            "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_ids),
            "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
        }

    def build_dormant_memory_unit(
        self,
        *,
        existing: dict[str, Any],
        event_ids: list[str],
        cycle_ids: list[str],
    ) -> dict[str, Any]:
        # 記録
        return {
            **existing,
            "status": "dormant",
            "salience": min(clamp_score(existing["salience"]), 0.15),
            "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_ids),
            "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
        }

    def build_corrected_memory_unit(self, *, corrected_snapshot: dict[str, Any]) -> dict[str, Any]:
        # correct は履歴を消さず、現在の正本だけを補正済み snapshot に置き換える。
        return deepcopy(corrected_snapshot)

    def build_memory_action(
        self,
        *,
        operation: str,
        memory_set_id: str,
        finished_at: str,
        memory_unit: dict[str, Any],
        related_memory_unit_ids: list[str],
        before_snapshot: dict[str, Any] | None,
        after_snapshot: dict[str, Any] | None,
        reason: str,
        event_ids: list[str],
        correction: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # アクション
        action = {
            "operation": operation,
            "revision_id": self.store.allocate_id("revision"),
            "memory_set_id": memory_set_id,
            "memory_unit_id": memory_unit["memory_unit_id"],
            "occurred_at": finished_at,
            "related_memory_unit_ids": related_memory_unit_ids,
            "before_snapshot": before_snapshot,
            "after_snapshot": after_snapshot,
            "reason": reason,
            "evidence_event_ids": event_ids,
            "memory_unit": memory_unit,
        }
        if isinstance(correction, dict):
            action["correction"] = correction
        return action

    def _same_self_preference_axis(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        if existing.get("scope_type") != "self" or candidate.get("scope_type") != "self":
            return False
        if existing.get("memory_type") != "preference" or candidate.get("memory_type") != "preference":
            return False
        if self._has_structural_update_signal(candidate) or self._polarity_conflicts(existing, candidate):
            return False
        existing_qualifiers = existing.get("qualifiers") if isinstance(existing.get("qualifiers"), dict) else {}
        candidate_qualifiers = candidate.get("qualifiers") if isinstance(candidate.get("qualifiers"), dict) else {}
        if existing_qualifiers.get("object_kind") == "reference" or candidate_qualifiers.get("object_kind") == "reference":
            return False
        return self._semantic_qualifiers(existing_qualifiers) == self._semantic_qualifiers(candidate_qualifiers)

    def is_same_memory(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # commitment比較
        if existing.get("commitment_state") != candidate.get("commitment_state"):
            return False

        # qualifier比較
        if self._semantic_qualifiers(existing.get("qualifiers", {})) != self._semantic_qualifiers(
            candidate.get("qualifiers", {})
        ):
            return False

        # object比較
        if existing.get("object_ref_or_value") == candidate.get("object_ref_or_value"):
            return True

        # 同一 predicate・同一極性の自己 preference で本文が一致する場合は表現揺れとして同一扱いとする。
        return (
            self._same_self_preference_axis(existing, candidate)
            and optional_text(existing.get("summary_text")) == optional_text(candidate.get("summary_text"))
        )

    def can_refine(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 極性確認
        if self._polarity_conflicts(existing, candidate):
            return False

        # exact object が一致しない更新は semantic refine 側でのみ扱う。
        if not self._same_object(existing, candidate):
            return False

        # 内容確認
        return (
            existing.get("summary_text") != candidate["summary_text"].strip()
            or self._semantic_qualifiers(existing.get("qualifiers", {}))
            != self._semantic_qualifiers(candidate.get("qualifiers", {}))
            or existing.get("commitment_state") != candidate.get("commitment_state")
            or existing.get("valid_from") != candidate.get("valid_from")
            or existing.get("valid_to") != candidate.get("valid_to")
        )

    def _normalized_candidate(self, candidate: dict[str, Any], *, finished_at: str) -> dict[str, Any]:
        if "scope" in candidate:
            return self._normalized_candidate_memo(candidate, finished_at=finished_at)

        # 記録
        return {
            **candidate,
            "summary_text": candidate["summary_text"].strip(),
            "reason": candidate["reason"].strip(),
            "confidence": clamp_score(candidate["confidence"]),
            "salience": clamp_score(candidate["salience"]),
            "qualifiers": dict(candidate.get("qualifiers", {})),
        }

    def _canonicalized_candidate_refs(
        self,
        *,
        memory_set_id: str,
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        # 既存 registry にある entity ref だけを canonical へ寄せる。
        refs = self._candidate_entity_refs(candidate)
        if not refs:
            return candidate
        mapping = self.store.resolve_entity_refs(memory_set_id=memory_set_id, entity_refs=refs)
        if not mapping:
            return candidate

        canonicalized = {
            **candidate,
            "subject_ref": self._canonicalized_ref_value(candidate.get("subject_ref"), mapping),
            "object_ref_or_value": (
                self._canonicalized_ref_value(memory_object_reference(candidate), mapping)
                if memory_object_reference(candidate) is not None else candidate.get("object_ref_or_value")
            ),
            "qualifiers": self._canonicalized_ref_value(candidate.get("qualifiers", {}), mapping),
        }
        canonicalized["scope_key"] = self._canonicalized_scope_key(
            scope_type=canonicalized["scope_type"],
            scope_key=candidate["scope_key"],
            subject_ref=canonicalized["subject_ref"],
            object_ref_or_value=canonicalized.get("object_ref_or_value"),
            mapping=mapping,
        )
        return canonicalized

    def _canonicalized_scope_key(
        self,
        *,
        scope_type: str,
        scope_key: str,
        subject_ref: Any,
        object_ref_or_value: Any,
        mapping: dict[str, str],
    ) -> str:
        # scope_key の canonical 化
        if scope_type == "entity":
            for value in (subject_ref, object_ref_or_value, scope_key):
                if isinstance(value, str) and self._has_named_entity_ref_prefix(value):
                    return mapping.get(value, value)
            return scope_key
        if scope_type == "relationship":
            canonicalized = self._canonicalized_ref_value(scope_key, mapping)
            return canonicalized if isinstance(canonicalized, str) else scope_key
        return scope_key

    def _canonicalized_ref_value(self, value: Any, mapping: dict[str, str]) -> Any:
        # 参照値の再帰 canonical 化
        if isinstance(value, str):
            text = value.strip()
            if self._has_named_entity_ref_prefix(text):
                return mapping.get(text, text)
            if "|" in text and self._is_relationship_ref_string(text):
                refs = [
                    mapping.get(part.strip(), part.strip())
                    for part in text.split("|")
                    if part.strip()
                ]
                return self._normalize_relationship_key("|".join(refs))
            return value
        if isinstance(value, dict):
            return {
                key: self._canonicalized_ref_value(child, mapping)
                for key, child in value.items()
            }
        if isinstance(value, list):
            return [
                self._canonicalized_ref_value(child, mapping)
                for child in value
            ]
        return value

    def _candidate_entity_refs(self, candidate: dict[str, Any]) -> list[str]:
        # 候補中の typed entity ref
        refs: list[str] = []
        values = [
            candidate.get("scope_key"),
            candidate.get("subject_ref"),
            memory_object_reference(candidate),
            candidate.get("qualifiers", {}),
        ]
        for value in values:
            refs.extend(self._entity_refs_from_value(value))
        return list(dict.fromkeys(refs))

    def _entity_refs_from_value(self, value: Any) -> list[str]:
        # 再帰抽出
        refs: list[str] = []
        if isinstance(value, str):
            text = value.strip()
            if self._has_named_entity_ref_prefix(text):
                refs.append(text)
            if "|" in text:
                for part in text.split("|"):
                    part = part.strip()
                    if self._has_named_entity_ref_prefix(part):
                        refs.append(part)
        elif isinstance(value, dict):
            for child in value.values():
                refs.extend(self._entity_refs_from_value(child))
        elif isinstance(value, list):
            for child in value:
                refs.extend(self._entity_refs_from_value(child))
        return refs

    def _is_relationship_ref_string(self, value: str) -> bool:
        # relationship key 形状
        refs = [part.strip() for part in value.split("|") if part.strip()]
        return bool(refs) and all(
            ref == "self" or self._has_named_entity_ref_prefix(ref)
            for ref in refs
        )

    def _normalized_candidate_memo(self, candidate: dict[str, Any], *, finished_at: str) -> dict[str, Any]:
        # LLM の候補メモを memory_units の正本候補へ変換する。
        memory_type = str(candidate["memory_type"]).strip()
        scope_type = str(candidate["scope"]).strip()
        subject_ref = self._normalize_ref_hint(candidate["subject_hint"], scope_type=scope_type)
        object_ref_or_value = self._normalize_object_hint(candidate["object_hint"])
        qualifiers = dict(candidate.get("qualifiers_hint", {}))
        qualifiers["object_kind"] = candidate["object_hint"]["kind"] if candidate["object_hint"] is not None else "none"
        confidence_hint = str(candidate.get("confidence_hint", "low")).strip()
        confidence = CONFIDENCE_HINT_SCORES.get(confidence_hint, CONFIDENCE_HINT_SCORES["low"])
        salience = self._candidate_memo_salience(memory_type=memory_type, confidence_hint=confidence_hint)

        commitment_state = None
        if memory_type == "commitment":
            raw_commitment_state = qualifiers.get("commitment_state")
            commitment_state = raw_commitment_state if raw_commitment_state in COMMITMENT_STATE_VALUES else "open"

        valid_from = self._optional_string_qualifier(qualifiers.get("valid_from"))
        valid_to = self._optional_string_qualifier(qualifiers.get("valid_to"))
        if memory_type == "commitment" and qualifiers.get("scope_duration") in {"turn", "session"} and valid_to is None:
            valid_to = self._session_scoped_valid_to(finished_at)

        status = self._candidate_memo_status(
            qualifiers=qualifiers,
            object_ref_or_value=object_ref_or_value,
        )
        if memory_type == "commitment" and self._weak_commitment_candidate(qualifiers=qualifiers):
            status = "inferred"
            confidence = min(confidence, SESSION_SCOPED_COMMITMENT_CONFIDENCE_CAP)
            salience = min(salience, SESSION_SCOPED_COMMITMENT_SALIENCE_CAP)
        if (
            memory_type == "preference"
            and scope_type == "self"
            and qualifiers.get("source") == "self_preference"
            and status == "inferred"
        ):
            confidence = min(confidence, SELF_PREFERENCE_INITIAL_CONFIDENCE_CAP)
            if confidence >= NO_WRITE_CONFIDENCE_FLOOR:
                salience = max(salience, SELF_PREFERENCE_INITIAL_SALIENCE_FLOOR)

        return {
            "memory_type": memory_type,
            "scope_type": scope_type,
            "scope_key": self._scope_key_from_hints(
                scope_type=scope_type,
                subject_ref=subject_ref,
                object_ref_or_value=object_ref_or_value,
            ),
            "subject_ref": subject_ref,
            "predicate": self._normalize_predicate_hint(candidate["predicate_hint"]),
            "object_ref_or_value": object_ref_or_value,
            "summary_text": candidate["summary_text"].strip(),
            "status": status,
            "commitment_state": commitment_state,
            "confidence": clamp_score(confidence),
            "salience": clamp_score(salience),
            "valid_from": valid_from,
            "valid_to": valid_to,
            "qualifiers": qualifiers,
            "reason": candidate["evidence_text"].strip(),
        }

    def _weak_commitment_candidate(self, *, qualifiers: dict[str, Any]) -> bool:
        return qualifiers.get("scope_duration") in {"turn", "session"}

    def _session_scoped_valid_to(self, finished_at: str) -> str:
        return (local_datetime(finished_at) + timedelta(hours=SESSION_SCOPED_COMMITMENT_HOURS)).isoformat()

    def _candidate_memo_status(
        self,
        *,
        qualifiers: dict[str, Any],
        object_ref_or_value: str | None,
    ) -> str:
        # 明示的な否定だけで置換後の値が無い場合は revoke 候補にする。
        if qualifiers.get("negates_previous") is True and object_ref_or_value is None:
            return "revoked"
        if qualifiers.get("dormant") is True:
            return "dormant"
        if qualifiers.get("grounding", {}).get("support_kind") in CONFIRMED_SUPPORT_KINDS:
            return "confirmed"
        return "inferred"

    def _candidate_memo_salience(self, *, memory_type: str, confidence_hint: str) -> float:
        salience = SALIENCE_HINT_SCORES.get(confidence_hint, SALIENCE_HINT_SCORES["low"])
        if memory_type == "commitment":
            return max(salience, 0.76)
        if memory_type == "interpretation":
            return max(salience, 0.62)
        if memory_type == "tendency":
            return max(salience, 0.64)
        return salience

    def _normalize_ref_hint(self, value: Any, *, scope_type: str) -> str:
        text = str(value).strip()
        if text.startswith("entity:"):
            raise ValueError("entity:<key> は memory ref として使えません。person:/place:/tool: を使ってください。")
        if scope_type == "entity":
            if self._has_named_entity_ref_prefix(text):
                return text
            raise ValueError("scope=entity の subject_hint は person:/place:/tool: 形式である必要があります。")
        if text in {"self", "world"}:
            return text
        if "|" in text:
            return self._normalize_relationship_key(text)
        if self._looks_like_ref(text):
            return text
        if scope_type in {"self", "world"}:
            return scope_type
        if scope_type == "topic":
            return f"topic:{self._slug_hint(text)}"
        if scope_type == "relationship":
            return self._normalize_relationship_key(text)
        return self._slug_hint(text)

    def _normalize_object_hint(self, value: Any) -> str | None:
        return normalized_memory_object_hint(value)

    def _normalize_predicate_hint(self, value: Any) -> str:
        return self._slug_hint(str(value).strip())

    def _scope_key_from_hints(
        self,
        *,
        scope_type: str,
        subject_ref: str,
        object_ref_or_value: str | None,
    ) -> str:
        if scope_type in {"self", "world"}:
            return scope_type
        if scope_type == "relationship":
            return self._normalize_relationship_key(subject_ref)
        if scope_type == "topic":
            for value in (subject_ref, object_ref_or_value):
                if isinstance(value, str) and value.startswith("topic:"):
                    return value
            return f"topic:{self._slug_hint(subject_ref)}"
        if scope_type == "entity":
            for value in (subject_ref, object_ref_or_value):
                if isinstance(value, str) and self._has_named_entity_ref_prefix(value):
                    return value
            raise ValueError("scope=entity の scope_key は person:/place:/tool: 形式である必要があります。")
        return subject_ref

    def _normalize_relationship_key(self, value: str) -> str:
        refs = [
            self._normalize_relationship_ref(part)
            for part in value.split("|")
            if part.strip()
        ]
        if not refs:
            raise ValueError("relationship scope には2件以上の正規refが必要です。")
        refs = sorted(set(refs))
        if "self" in refs:
            refs = ["self"] + [ref for ref in refs if ref != "self"]
        return "|".join(refs)

    def _normalize_relationship_ref(self, value: str) -> str:
        text = value.strip()
        if text == "self" or self._has_named_entity_ref_prefix(text):
            return text
        if text.startswith("entity:"):
            raise ValueError("entity:<key> は relationship ref として使えません。person:/place:/tool: を使ってください。")
        raise ValueError("relationship ref は self/person:/place:/tool: のいずれかである必要があります。")

    def _has_named_entity_ref_prefix(self, value: str) -> bool:
        # entity の正本参照は person/place/tool の型付き参照だけにする。
        return any(value.startswith(prefix) and value != prefix for prefix in NAMED_ENTITY_REF_PREFIXES)

    def _looks_like_ref(self, value: str) -> bool:
        return bool(
            re.match(r"^(person|place|tool|topic|food|state|work|rhythm|preference|commitment_state):", value)
        )

    def _slug_hint(self, value: str) -> str:
        text = value.strip().lower()
        text = re.sub(r"\s+", "_", text)
        text = re.sub(r"[^\w:|.-]+", "_", text)
        text = text.strip("_")
        return text[:80] or "unknown"

    def _optional_string_qualifier(self, value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip()

    def _ordered_matches(self, matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 結果
        return sorted(
            matches,
            key=lambda match: (
                self._match_status_rank(match.get("status")),
                clamp_score(match.get("confidence")),
                clamp_score(match.get("salience")),
                timestamp_sort_key(match.get("last_confirmed_at") or match.get("formed_at")),
            ),
            reverse=True,
        )

    def _match_status_rank(self, status: Any) -> int:
        # マッピング
        if status == "confirmed":
            return 3
        if status == "inferred":
            return 2
        if status == "dormant":
            return 1
        return 0

    def _same_memory_match(self, matches: list[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any] | None:
        # 走査
        for match in matches:
            if match.get("status") not in REVIVABLE_MEMORY_STATUSES:
                continue
            if self.is_same_memory(match, candidate):
                return match

        # 結果
        return None

    def _primary_match(self, matches: list[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any] | None:
        # 同一object
        same_object_matches = [
            match
            for match in matches
            if match.get("status") in REVIVABLE_MEMORY_STATUSES
            and self._same_object(match, candidate)
        ]
        if same_object_matches:
            return same_object_matches[0]

        # 有効
        active_matches = [
            match
            for match in matches
            if match.get("status") in ACTIVE_MEMORY_STATUSES
        ]
        if active_matches:
            return active_matches[0]

        # 休眠
        dormant_matches = [
            match
            for match in matches
            if match.get("status") == "dormant"
        ]
        if dormant_matches:
            return dormant_matches[0]

        # 結果
        return None

    def _semantic_refine_match(self, matches: list[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any] | None:
        semantic_matches = [
            match
            for match in matches
            if match.get("status") in REVIVABLE_MEMORY_STATUSES
            and not self._same_object(match, candidate)
        ]
        semantic_matches.sort(
            key=lambda match: (
                self._semantic_similarity(match),
                self._match_status_rank(match.get("status")),
                clamp_score(match.get("confidence")),
                clamp_score(match.get("salience")),
                timestamp_sort_key(match.get("last_confirmed_at") or match.get("formed_at")),
            ),
            reverse=True,
        )
        for match in semantic_matches:
            if self._can_refine_semantically(match, candidate):
                # 比較用の類似度は正本・revisionへ持ち込まない。
                return {key: value for key, value in match.items() if key != "_semantic_similarity"}
        return None

    def _resolve_revoke_request(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        matches: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        # 対象群
        targets = self._revocation_targets(matches, candidate)
        if not targets:
            return []

        # アクション群
        actions: list[dict[str, Any]] = []
        for target in targets:
            revoked_unit = self.build_revoked_memory_unit(
                existing=target,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
            )
            actions.append(
                self.build_memory_action(
                    operation="revoke",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=revoked_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=target,
                    after_snapshot=revoked_unit,
                    reason=candidate["reason"],
                    event_ids=event_ids,
                )
            )

        # 結果
        return actions

    def _resolve_dormant_request(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        matches: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        # 対象
        target = self._primary_match(matches, candidate)
        if target is None or target.get("status") == "dormant":
            return []

        # アクション
        dormant_unit = self.build_dormant_memory_unit(
            existing=target,
            event_ids=event_ids,
            cycle_ids=cycle_ids,
        )
        return [
            self.build_memory_action(
                operation="dormant",
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                memory_unit=dormant_unit,
                related_memory_unit_ids=[],
                before_snapshot=target,
                after_snapshot=dormant_unit,
                reason=candidate["reason"],
                event_ids=event_ids,
            )
        ]

    def _build_revoke_and_create_actions(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        matches: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        # 対象群
        targets = self._revocation_targets(matches, candidate)
        if not targets:
            return []

        # New単位
        new_unit = self.build_new_memory_unit(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            event_ids=event_ids,
            cycle_ids=cycle_ids,
            candidate=candidate,
        )
        target_ids = [target["memory_unit_id"] for target in targets]

        # アクション群
        actions: list[dict[str, Any]] = []
        for target in targets:
            revoked_unit = self.build_revoked_memory_unit(
                existing=target,
                finished_at=finished_at,
                event_ids=event_ids,
                cycle_ids=cycle_ids,
            )
            actions.append(
                self.build_memory_action(
                    operation="revoke",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=revoked_unit,
                    related_memory_unit_ids=[new_unit["memory_unit_id"]],
                    before_snapshot=target,
                    after_snapshot=revoked_unit,
                    reason=candidate["reason"],
                    event_ids=event_ids,
                )
            )
        actions.append(
            self.build_memory_action(
                operation="create",
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                memory_unit=new_unit,
                related_memory_unit_ids=target_ids,
                before_snapshot=None,
                after_snapshot=new_unit,
                reason=candidate["reason"],
                event_ids=event_ids,
            )
        )

        # 結果
        return actions

    def _build_create_action(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        event_ids: list[str],
        cycle_ids: list[str],
        candidate: dict[str, Any],
        related_memory_unit_ids: list[str],
    ) -> dict[str, Any]:
        # 単位
        new_unit = self.build_new_memory_unit(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            event_ids=event_ids,
            cycle_ids=cycle_ids,
            candidate=candidate,
        )

        # 結果
        return self.build_memory_action(
            operation="create",
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            memory_unit=new_unit,
            related_memory_unit_ids=related_memory_unit_ids,
            before_snapshot=None,
            after_snapshot=new_unit,
            reason=candidate["reason"],
            event_ids=event_ids,
        )

    def _should_noop_candidate(self, candidate: dict[str, Any], *, allow_summary: bool) -> bool:
        # 非対応status群
        if candidate["status"] == "superseded":
            return True

        # 要約確認
        if candidate["memory_type"] == "summary":
            if allow_summary:
                return False
            return True

        # statusバイパス
        if candidate["status"] in {"revoked", "dormant"}:
            return False

        # 弱い確認
        if candidate["confidence"] < NO_WRITE_CONFIDENCE_FLOOR:
            return True
        if candidate["salience"] < NO_WRITE_SALIENCE_FLOOR:
            return True

        # 型別確認
        if candidate["memory_type"] == "interpretation":
            return not self._candidate_is_explicit(candidate) and candidate["confidence"] < INTERPRETATION_CONFIDENCE_FLOOR
        if candidate["memory_type"] == "relation":
            return not self._candidate_is_explicit(candidate) and candidate["confidence"] < RELATION_CONFIDENCE_FLOOR

        # 結果
        return False

    def _should_revoke_with_replacement(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 同一object確認
        if not self._same_object(existing, candidate):
            return False

        # 明示確認
        if not self._candidate_is_explicit(candidate):
            return False

        # シグナル
        if candidate.get("qualifiers", {}).get("negates_previous") is True:
            return True
        return self._polarity_conflicts(existing, candidate)

    def _should_create_parallel(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 置換確認
        qualifiers = candidate.get("qualifiers", {})
        if qualifiers.get("replace_prior") is True or qualifiers.get("negates_previous") is True:
            return False

        # 明示parallel
        if qualifiers.get("allow_parallel") is True:
            return True

        # 型確認
        if candidate["memory_type"] not in PARALLEL_MEMORY_TYPES:
            return False

        # object確認
        return not self._same_object(existing, candidate)

    def _should_supersede(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 置換ヒント
        qualifiers = candidate.get("qualifiers", {})
        if qualifiers.get("replace_prior") is True:
            return True
        if qualifiers.get("negates_previous") is True and not self._same_object(existing, candidate):
            return True

        # 事実更新
        if candidate["memory_type"] == "fact":
            if self._same_object(existing, candidate):
                return False
            if candidate.get("valid_from") is not None or candidate.get("valid_to") is not None:
                return True
            return self._candidate_is_explicit(candidate)

        # 既定
        return candidate["memory_type"] not in PARALLEL_MEMORY_TYPES

    def _revocation_targets(self, matches: list[dict[str, Any]], candidate: dict[str, Any]) -> list[dict[str, Any]]:
        # 同一object対象群
        same_object_targets = [
            match
            for match in matches
            if match.get("status") in REVIVABLE_MEMORY_STATUSES
            and self._same_object(match, candidate)
        ]
        if same_object_targets:
            return same_object_targets

        # 広域対象
        if candidate["status"] == "revoked" and candidate.get("object_ref_or_value") is None:
            primary_match = self._primary_match(matches, candidate)
            if primary_match is not None:
                return [primary_match]

        # 結果
        return []

    def _candidate_confirms_memory(self, candidate: dict[str, Any]) -> bool:
        # status判定
        if candidate["status"] == "confirmed":
            return True

        # 明示
        return self._candidate_is_explicit(candidate) and candidate["memory_type"] != "interpretation"

    def _candidate_is_explicit(self, candidate: dict[str, Any]) -> bool:
        # source判定
        source = candidate.get("qualifiers", {}).get("source")
        if source in DIRECT_SOURCE_VALUES:
            return True

        return False

    def _same_object(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 比較
        return existing.get("object_ref_or_value") == candidate.get("object_ref_or_value")

    def _can_refine_semantically(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        return (
            self._semantic_refine_eligible(existing, candidate)
            and self._semantic_similarity(existing) >= SEMANTIC_REFINE_THRESHOLD
        )

    def _semantic_refine_eligible(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 適用範囲
        if candidate["memory_type"] not in SEMANTIC_REFINE_MEMORY_TYPES:
            return False
        if self._candidate_is_explicit(candidate) or self._memory_unit_is_explicit(existing):
            return False
        if self._has_structural_update_signal(candidate):
            return False

        existing_object = optional_text(existing.get("object_ref_or_value"))
        candidate_object = optional_text(candidate.get("object_ref_or_value"))
        if existing_object is None and candidate_object is None:
            return False
        if existing_object is not None and candidate_object is not None:
            return False

        # 意味補助は qualifiers と進行状態が同じ場合だけ使う。
        if existing.get("commitment_state") != candidate.get("commitment_state"):
            return False
        if self._semantic_qualifiers(existing.get("qualifiers", {})) != self._semantic_qualifiers(
            candidate.get("qualifiers", {})
        ):
            return False

        return existing.get("status") in REVIVABLE_MEMORY_STATUSES

    def _polarity_conflicts(self, existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
        # 値群
        existing_polarity = existing.get("qualifiers", {}).get("polarity")
        candidate_polarity = candidate.get("qualifiers", {}).get("polarity")
        if existing_polarity is None or candidate_polarity is None:
            return False

        # 結果
        return existing_polarity != candidate_polarity

    def _semantic_qualifiers(self, qualifiers: dict[str, Any]) -> dict[str, Any]:
        # 絞り込み
        return semantic_qualifiers(
            qualifiers,
            exclude_keys=SEMANTIC_EXCLUDED_QUALIFIER_KEYS,
        )

    def _memory_unit_is_explicit(self, memory_unit: dict[str, Any]) -> bool:
        source = memory_unit.get("qualifiers", {}).get("source")
        return source in DIRECT_SOURCE_VALUES

    def _has_structural_update_signal(self, candidate: dict[str, Any]) -> bool:
        qualifiers = candidate.get("qualifiers", {})
        return any(
            qualifiers.get(key) is True
            for key in ("allow_parallel", "negates_previous", "replace_prior")
        )

    def _merged_qualifiers(self, existing: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        # 統合
        existing_qualifiers = existing.get("qualifiers", {})
        candidate_qualifiers = candidate.get("qualifiers", {})
        merged = {
            **existing_qualifiers,
            **candidate_qualifiers,
        }
        existing_episodes = existing_qualifiers.get("supporting_episode_ids")
        candidate_episodes = candidate_qualifiers.get("supporting_episode_ids")
        if isinstance(existing_episodes, list) or isinstance(candidate_episodes, list):
            combined: list[str] = []
            for value in [*(existing_episodes if isinstance(existing_episodes, list) else []), *(candidate_episodes if isinstance(candidate_episodes, list) else [])]:
                if isinstance(value, str) and value and value not in combined:
                    combined.append(value)
            merged["supporting_episode_ids"] = combined
        return merged

    def _semantic_comparison_matches(
        self,
        *,
        matches: list[dict[str, Any]],
        candidate: dict[str, Any],
        embedding_definition: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not matches or not self._should_compare_semantically(candidate, embedding_definition):
            return []
        if self._same_memory_match(matches, candidate) is not None:
            return []
        primary = self._primary_match(matches, candidate)
        if primary is not None and self._same_object(primary, candidate):
            return []
        return [match for match in matches if self._semantic_refine_eligible(match, candidate)]

    def _annotate_semantic_match_batches(
        self, *, comparisons: list[tuple[dict[str, Any], list[dict[str, Any]]]],
        embedding_definition: dict[str, Any] | None, memory_set_id: str,
    ) -> list[list[dict[str, Any]]]:
        memory_unit_ids = list(dict.fromkeys(
            match["memory_unit_id"] for _, matches in comparisons for match in matches
        ))
        if not memory_unit_ids:
            return [[] for _ in comparisons]
        if self.llm is None or embedding_definition is None:
            raise ValueError("意味比較には LLM と埋め込み設定が必要です。")
        stored_embeddings = self.store.get_memory_unit_embeddings(
            memory_set_id=memory_set_id,
            memory_unit_ids=memory_unit_ids,
            embedding_dimension=int(embedding_definition["embedding_dimension"]),
        )
        texts_to_embed: dict[str, None] = {}
        prepared: list[tuple[str, list[tuple[dict[str, Any], str]]]] = []
        reused_embeddings: dict[tuple[str, str], list[float]] = {}
        for candidate, matches in comparisons:
            if not matches:
                prepared.append(("", []))
                continue
            candidate_text = build_memory_unit_semantic_text(
                candidate,
                exclude_qualifier_keys=SEMANTIC_EXCLUDED_QUALIFIER_KEYS,
            )
            if not candidate_text:
                prepared.append(("", []))
                continue
            texts_to_embed[candidate_text] = None
            match_texts = []
            for match in matches:
                match_text = build_memory_unit_semantic_text(
                    match, exclude_qualifier_keys=SEMANTIC_EXCLUDED_QUALIFIER_KEYS,
                )
                stored = stored_embeddings.get(match["memory_unit_id"])
                if (
                    isinstance(stored, dict)
                    and stored.get("text_hash") == source_text_hash(match_text)
                    and isinstance(stored.get("embedding"), list)
                ):
                    reused_embeddings[(match["memory_unit_id"], match_text)] = stored["embedding"]
                else:
                    texts_to_embed[match_text] = None
                match_texts.append((match, match_text))
            prepared.append((candidate_text, match_texts))

        texts = list(texts_to_embed)
        generated: dict[str, list[float]] = {}
        for offset, vectors in embed_text_batches(self.llm, model_config=embedding_definition, texts=texts):
            generated.update(zip(texts[offset:offset + len(vectors)], vectors, strict=True))

        annotated: list[list[dict[str, Any]]] = []
        for candidate_text, matches in prepared:
            annotated.append([
                {**match, "_semantic_similarity": self._cosine_similarity(
                    generated[candidate_text],
                    reused_embeddings[(match["memory_unit_id"], match_text)]
                    if (match["memory_unit_id"], match_text) in reused_embeddings else generated[match_text],
                )}
                for match, match_text in matches
            ])
        return annotated

    def _should_compare_semantically(
        self,
        candidate: dict[str, Any],
        embedding_definition: dict[str, Any] | None,
    ) -> bool:
        # 依存関係
        if self.llm is None or not isinstance(embedding_definition, dict):
            return False

        # 特殊状態と型
        if candidate["status"] in {"revoked", "dormant"}:
            return False
        if self._candidate_is_explicit(candidate) or self._has_structural_update_signal(candidate):
            return False
        return candidate["memory_type"] in SEMANTIC_REFINE_MEMORY_TYPES

    def _semantic_similarity(self, record: dict[str, Any]) -> float:
        value = record.get("_semantic_similarity")
        if not isinstance(value, (int, float)):
            return 0.0
        return float(value)

    def _cosine_similarity(self, left: list[float], right: list[float]) -> float:
        # 正規化済みでなくても使えるよう cosine を明示計算する。
        if not left or not right or len(left) != len(right):
            return 0.0
        dot = sum(left_value * right_value for left_value, right_value in zip(left, right, strict=True))
        left_norm = math.sqrt(sum(value * value for value in left))
        right_norm = math.sqrt(sum(value * value for value in right))
        if left_norm <= 0.0 or right_norm <= 0.0:
            return 0.0
        return dot / (left_norm * right_norm)
