from __future__ import annotations

from copy import deepcopy
from typing import Any

from otomekairo.llm.contexts import build_persona_context
from otomekairo.llm.self_profile_reflection import (
    validate_self_profile_reflection_contract,
    validate_self_profile_reflection_review_contract,
)
from otomekairo.memory.reflection.constants import (
    REFLECTION_SELF_PROFILE_AFFECT_LIMIT,
    REFLECTION_SELF_PROFILE_EPISODE_LIMIT,
    REFLECTION_SELF_PROFILE_MIN_TRIGGER_EPISODES,
    REFLECTION_SELF_PROFILE_PREFERENCE_CONFIRM_EPISODES,
    REFLECTION_SELF_PROFILE_TENDENCY_CONFIRM_EPISODES,
)
from otomekairo.memory.reflection.evidence import source_event_ids
from otomekairo.memory.self_profile import (
    SELF_PROFILE_REFLECTION_PREFERENCE_LIMIT,
    SELF_TENDENCY_MAX_ACTIVE,
    list_active_self_profile_units,
)
from otomekairo.memory.utils import (
    clamp_score,
    local_datetime,
    merged_cycle_ids,
    merged_event_ids,
    normalized_memory_object_hint,
    optional_text,
)


_OPERATION_APPLY_ORDER = {
    "dormant": 0,
    "supersede": 1,
    "reinforce": 2,
    "refine": 3,
    "create": 4,
}


def _format_source_event_for_self_profile(event: dict[str, Any]) -> dict[str, Any]:
    source = {
        key: deepcopy(event[key])
        for key in (
            "kind",
            "role",
            "speaker_ref",
            "participant_refs",
            "interaction_ref",
            "source_kind",
            "terminal_status",
            "text",
            "objective_summary",
            "history_summary",
            "observed_result_summaries",
        )
        if key in event
    }
    formed_at = event.get("created_at")
    source["formed_time_label"] = None
    if isinstance(formed_at, str) and formed_at.strip():
        dt = local_datetime(formed_at)
        source["formed_time_label"] = (
            f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour}時{dt.minute:02d}分{dt.second:02d}秒"
        )
    return source


def _unique_strings(values: list[Any]) -> list[str]:
    result: list[str] = []
    for value in values:
        if isinstance(value, str) and value and value not in result:
            result.append(value)
    return result


class MemoryReflectionSelfProfileMixin:
    def _empty_self_profile_reflection(self, result_status: str = "not_started") -> dict[str, Any]:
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

    def _should_run_self_profile_reflection(
        self,
        *,
        new_episodes: list[dict[str, Any]],
        affect_state_updates: list[dict[str, Any]],
    ) -> bool:
        if len(new_episodes) >= REFLECTION_SELF_PROFILE_MIN_TRIGGER_EPISODES:
            return True
        if any(
            isinstance(record, dict) and record.get("update_kind") == "created"
            for record in affect_state_updates
        ):
            return True
        return False

    def _build_reflective_self_profile_actions(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        affect_state_updates: list[dict[str, Any]],
        mood_state: dict[str, Any],
        affect_states: list[dict[str, Any]],
        reflection_model_config: dict[str, Any],
        selected_persona: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        latest_self_profile_run = self.store.get_latest_self_profile_reflection_run(memory_set_id)
        sp_since_iso = (
            latest_self_profile_run["finished_at"]
            if isinstance(latest_self_profile_run, dict)
            else None
        )
        new_episodes = self.store.list_episodes_for_reflection(
            memory_set_id=memory_set_id,
            since_iso=sp_since_iso,
            limit=REFLECTION_SELF_PROFILE_EPISODE_LIMIT,
        )
        if not self._should_run_self_profile_reflection(
            new_episodes=new_episodes,
            affect_state_updates=affect_state_updates,
        ):
            return [], self._empty_self_profile_reflection("skipped")

        trace = self._empty_self_profile_reflection("no_change")
        recent_episodes = self.store.list_episodes_for_reflection(
            memory_set_id=memory_set_id,
            since_iso=None,
            limit=REFLECTION_SELF_PROFILE_EPISODE_LIMIT,
        )
        if not recent_episodes:
            return [], self._empty_self_profile_reflection("skipped")

        existing_units = list_active_self_profile_units(
            store=self.store,
            memory_set_id=memory_set_id,
            current_time=finished_at,
            preference_limit=SELF_PROFILE_REFLECTION_PREFERENCE_LIMIT,
            tendency_limit=SELF_TENDENCY_MAX_ACTIVE * 2,
        )
        existing_preferences = existing_units["preferences"][:SELF_PROFILE_REFLECTION_PREFERENCE_LIMIT]
        existing_tendencies = existing_units["tendencies"]

        episode_by_id = {
            ep["episode_id"]: ep
            for ep in recent_episodes
            if isinstance(ep, dict) and isinstance(ep.get("episode_id"), str)
        }
        try:
            event_ids: list[str] = []
            for episode in recent_episodes:
                for event_id in source_event_ids(episode, "linked_event_ids"):
                    if event_id not in event_ids:
                        event_ids.append(event_id)
            loaded_events = (
                self.store.load_events_for_evidence(
                    memory_set_id=memory_set_id,
                    event_ids=event_ids,
                    limit=len(event_ids),
                )
                if event_ids
                else []
            )
            events_by_id = {event["event_id"]: event for event in loaded_events}
            missing_ids = [event_id for event_id in event_ids if event_id not in events_by_id]
            if missing_ids:
                raise ValueError(
                    f"自己内省の根拠イベントを取得できません。missing_event_ids={missing_ids!r}"
                )
        except Exception as exc:  # noqa: BLE001
            trace["result_status"] = "failed"
            trace["failure_stage"] = "load_source_events"
            trace["failure_reason"] = str(exc)
            return [], trace

        recent_affects = self.store.list_episode_affects_for_reflection(
            memory_set_id=memory_set_id,
            since_iso=None,
            limit=REFLECTION_SELF_PROFILE_AFFECT_LIMIT,
        )
        filtered_affects = [
            affect
            for affect in recent_affects
            if affect.get("episode_id") in episode_by_id
        ][:REFLECTION_SELF_PROFILE_AFFECT_LIMIT]

        new_episode_ids = [
            ep["episode_id"]
            for ep in new_episodes
            if isinstance(ep, dict) and isinstance(ep.get("episode_id"), str) and ep["episode_id"] in episode_by_id
        ]
        source_pack = self._build_self_profile_source_pack(
            existing_preferences=existing_preferences,
            existing_tendencies=existing_tendencies,
            episodes=recent_episodes,
            new_episode_ids=new_episode_ids,
            episode_affects=filtered_affects,
            affect_states=affect_states,
            mood_state=mood_state,
            events_by_id=events_by_id,
        )

        persona_context_gen = build_persona_context(
            selected_persona,
            role="memory_reflection_self_profile",
        )
        try:
            trace["llm_call_count"] += 1
            draft_payload = self.llm.generate_memory_reflection_self_profile(
                model_config=reflection_model_config,
                persona_context=persona_context_gen,
                source_pack=source_pack,
            )
            validate_self_profile_reflection_contract(draft_payload, source_pack=source_pack)
        except Exception as exc:  # noqa: BLE001
            trace["result_status"] = "failed"
            trace["failure_stage"] = "generate_self_profile_updates"
            trace["failure_reason"] = str(exc)
            return [], trace

        raw_updates = draft_payload["updates"]
        trace["proposed_count"] = len(raw_updates)
        if not raw_updates:
            return [], trace

        candidates: list[dict[str, Any]] = []
        for index, update in enumerate(raw_updates):
            candidate_ref = f"self_profile:{index}"
            candidates.append(
                {
                    "candidate_ref": candidate_ref,
                    "update": update,
                }
            )

        review_pack = {
            **source_pack,
            "candidates": [
                {
                    "candidate_ref": entry["candidate_ref"],
                    "memory_type": entry["update"]["memory_type"],
                    "operation": entry["update"]["operation"],
                    "target_memory_ref": entry["update"]["target_memory_ref"],
                    "predicate_hint": entry["update"]["predicate_hint"],
                    "object_hint": deepcopy(entry["update"]["object_hint"]),
                    "polarity": entry["update"]["polarity"],
                    "summary_text": entry["update"]["summary_text"],
                    "evidence_episode_refs": list(entry["update"]["evidence_episode_refs"]),
                    "evidence_event_refs": list(entry["update"]["evidence_event_refs"]),
                }
                for entry in candidates
            ],
        }
        candidate_refs = [entry["candidate_ref"] for entry in candidates]
        persona_context_review = build_persona_context(
            selected_persona,
            role="memory_reflection_self_profile_review",
        )
        try:
            trace["llm_call_count"] += 1
            review_payload = self.llm.review_memory_reflection_self_profile(
                model_config=reflection_model_config,
                persona_context=persona_context_review,
                source_pack=review_pack,
            )
            validate_self_profile_reflection_review_contract(
                review_payload,
                candidate_refs=candidate_refs,
            )
        except Exception as exc:  # noqa: BLE001
            trace["result_status"] = "failed"
            trace["failure_stage"] = "review_self_profile_updates"
            trace["failure_reason"] = str(exc)
            return [], trace

        review_by_ref = {item["candidate_ref"]: item for item in review_payload["reviews"]}
        adopted_entries: list[dict[str, Any]] = []
        for entry in candidates:
            ref = entry["candidate_ref"]
            review_item = review_by_ref[ref]
            failed_checks = [
                check
                for check in (
                    "evidence_supported",
                    "within_persona_bounds",
                    "beyond_persona_restatement",
                    "durable_and_distinct",
                )
                if review_item[check] is not True
            ]
            if failed_checks:
                trace["rejected_items"].append(
                    {
                        "candidate_ref": ref,
                        "memory_type": entry["update"]["memory_type"],
                        "operation": entry["update"]["operation"],
                        "target_memory_ref": entry["update"]["target_memory_ref"],
                        "failed_checks": failed_checks,
                        "reason": review_item["reason_summary"],
                    }
                )
                continue
            adopted_entries.append({**entry, "review": review_item})

        if not adopted_entries:
            return [], trace

        existing_by_id = {
            unit["memory_unit_id"]: unit
            for unit in [*existing_preferences, *existing_tendencies]
        }
        active_tendency_ids = {unit["memory_unit_id"] for unit in existing_tendencies}
        adopted_entries.sort(key=lambda item: _OPERATION_APPLY_ORDER[item["update"]["operation"]])

        actions: list[dict[str, Any]] = []
        for entry in adopted_entries:
            update = entry["update"]
            memory_type = update["memory_type"]
            operation = update["operation"]

            if memory_type == "tendency" and operation == "create" and len(active_tendency_ids) >= SELF_TENDENCY_MAX_ACTIVE:
                trace["rejected_items"].append(
                    {
                        "candidate_ref": entry["candidate_ref"],
                        "memory_type": memory_type,
                        "operation": operation,
                        "target_memory_ref": None,
                        "failed_checks": ["capacity_exceeded"],
                        "reason": f"active な tendency が上限（{SELF_TENDENCY_MAX_ACTIVE} 件）に達しているため作成を見送った。",
                    }
                )
                continue

            built_actions = self._build_single_self_profile_actions(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                update=update,
                existing_by_id=existing_by_id,
                episode_by_id=episode_by_id,
            )
            if not built_actions:
                continue

            if memory_type == "tendency":
                if operation == "dormant":
                    active_tendency_ids.discard(update["target_memory_ref"])
                elif operation == "supersede":
                    active_tendency_ids.discard(update["target_memory_ref"])
                    created = next(a for a in built_actions if a["operation"] == "create")
                    active_tendency_ids.add(created["memory_unit_id"])
                elif operation == "create":
                    active_tendency_ids.add(built_actions[0]["memory_unit_id"])

            actions.extend(built_actions)
            trace["adopted_count"] += 1
            trace["applied_operations"].append(
                {
                    "candidate_ref": entry["candidate_ref"],
                    "memory_type": memory_type,
                    "operation": operation,
                    "memory_unit_ids": [action["memory_unit_id"] for action in built_actions],
                    "summary_text": update.get("summary_text")
                    or (existing_by_id.get(update["target_memory_ref"], {}).get("summary_text")),
                }
            )

        if actions:
            trace["result_status"] = "updated"
        return actions, trace

    def _build_self_profile_source_pack(
        self,
        *,
        existing_preferences: list[dict[str, Any]],
        existing_tendencies: list[dict[str, Any]],
        episodes: list[dict[str, Any]],
        new_episode_ids: list[str],
        episode_affects: list[dict[str, Any]],
        affect_states: list[dict[str, Any]],
        mood_state: dict[str, Any],
        events_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        episode_ids_by_cycle = self._episode_ids_by_cycle(episodes)
        new_episode_id_set = set(new_episode_ids)
        source_events = {
            event_id: _format_source_event_for_self_profile(event)
            for event_id, event in events_by_id.items()
        }
        return {
            "existing_self_preferences": [
                self._compact_existing_self_profile_unit(unit, episode_ids_by_cycle=episode_ids_by_cycle)
                for unit in existing_preferences
            ],
            "existing_self_tendencies": [
                self._compact_existing_self_profile_unit(unit, episode_ids_by_cycle=episode_ids_by_cycle)
                for unit in existing_tendencies
            ],
            "tendency_capacity": {
                "max_active": SELF_TENDENCY_MAX_ACTIVE,
                "current_active_count": len(existing_tendencies),
            },
            "new_episode_ids": list(new_episode_ids),
            "episodes": [
                {
                    "episode_id": episode["episode_id"],
                    "is_new_since_last_reflection": episode["episode_id"] in new_episode_id_set,
                    "episode_type": episode.get("episode_type"),
                    "primary_scope_type": episode.get("primary_scope_type"),
                    "primary_scope_key": episode.get("primary_scope_key"),
                    "source_participant_refs": deepcopy(episode.get("source_participant_refs", [])),
                    "formed_time_label": self._reflective_time_label(episode.get("formed_at")),
                    "summary_text": episode.get("summary_text"),
                    "outcome_text": episode.get("outcome_text"),
                    "open_loops": deepcopy(episode.get("open_loops", [])),
                    "salience": clamp_score(episode.get("salience")),
                    "source_event_refs": source_event_ids(episode, "linked_event_ids"),
                }
                for episode in episodes
            ],
            "episode_affects": [
                {
                    "episode_id": affect.get("episode_id"),
                    "target_scope_type": affect.get("target_scope_type"),
                    "target_scope_key": affect.get("target_scope_key"),
                    "affect_label": affect.get("affect_label"),
                    "intensity": clamp_score(affect.get("intensity")),
                    "confidence": clamp_score(affect.get("confidence")),
                    "summary_text": affect.get("summary_text"),
                }
                for affect in episode_affects
            ],
            "affect_states": [
                {
                    "target_scope_type": state.get("target_scope_type"),
                    "target_scope_key": state.get("target_scope_key"),
                    "affect_label": state.get("affect_label"),
                    "intensity": clamp_score(state.get("intensity")),
                    "confidence": clamp_score(state.get("confidence")),
                    "summary_text": state.get("summary_text"),
                }
                for state in affect_states[:12]
            ],
            "mood_state": self._reflective_mood_context(mood_state),
            "source_events": source_events,
        }

    def _episode_ids_by_cycle(self, episodes: list[dict[str, Any]]) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            ep_id = episode.get("episode_id")
            cycle_id = episode.get("cycle_id")
            if isinstance(ep_id, str) and ep_id and isinstance(cycle_id, str) and cycle_id:
                bucket = mapping.setdefault(cycle_id, [])
                if ep_id not in bucket:
                    bucket.append(ep_id)
        return mapping

    def _known_supporting_episode_ids(
        self,
        unit: dict[str, Any],
        *,
        episode_ids_by_cycle: dict[str, list[str]],
    ) -> list[str]:
        qualifiers = unit.get("qualifiers") if isinstance(unit.get("qualifiers"), dict) else {}
        known = _unique_strings(qualifiers.get("supporting_episode_ids", []))
        for cycle_id in unit.get("evidence_cycle_ids") or []:
            if isinstance(cycle_id, str) and cycle_id in episode_ids_by_cycle:
                for ep_id in episode_ids_by_cycle[cycle_id]:
                    if ep_id not in known:
                        known.append(ep_id)
        return known

    def _compact_existing_self_profile_unit(
        self,
        unit: dict[str, Any],
        *,
        episode_ids_by_cycle: dict[str, list[str]],
    ) -> dict[str, Any]:
        qualifiers = unit.get("qualifiers") if isinstance(unit.get("qualifiers"), dict) else {}
        item: dict[str, Any] = {
            "memory_unit_id": unit["memory_unit_id"],
            "memory_type": unit["memory_type"],
            "status": unit["status"],
            "predicate": unit["predicate"],
            "summary_text": unit["summary_text"],
            "confidence": round(clamp_score(unit.get("confidence")), 2),
            "salience": round(clamp_score(unit.get("salience")), 2),
            "formed_time_label": self._reflective_time_label(unit.get("formed_at")),
            "last_confirmed_time_label": self._reflective_time_label(unit.get("last_confirmed_at")),
            "supporting_episode_ids": self._known_supporting_episode_ids(
                unit,
                episode_ids_by_cycle=episode_ids_by_cycle,
            ),
        }
        if unit["memory_type"] == "preference":
            item["object_ref_or_value"] = unit.get("object_ref_or_value")
            item["polarity"] = optional_text(qualifiers.get("polarity"))
        return item

    def _build_single_self_profile_actions(
        self,
        *,
        memory_set_id: str,
        finished_at: str,
        update: dict[str, Any],
        existing_by_id: dict[str, dict[str, Any]],
        episode_by_id: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        memory_type = update["memory_type"]
        operation = update["operation"]
        episode_refs = list(update["evidence_episode_refs"])
        event_refs = list(update["evidence_event_refs"])
        cycle_ids = _unique_strings([
            episode_by_id[ep_id].get("cycle_id")
            for ep_id in episode_refs
            if ep_id in episode_by_id
        ])
        reason = update["reason_summary"].strip()

        if operation == "create":
            candidate = self._self_profile_memory_candidate(
                update=update,
                episode_refs=episode_refs,
                status="inferred",
            )
            new_unit = self.action_resolver.build_new_memory_unit(
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                event_ids=event_refs,
                cycle_ids=cycle_ids,
                candidate=candidate,
            )
            return [
                self.action_resolver.build_memory_action(
                    operation="create",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=new_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=None,
                    after_snapshot=new_unit,
                    reason=reason,
                    event_ids=event_refs,
                )
            ]

        existing = existing_by_id[update["target_memory_ref"]]
        existing_qualifiers = deepcopy(existing.get("qualifiers") if isinstance(existing.get("qualifiers"), dict) else {})

        if operation == "dormant":
            dormant_unit = self.action_resolver.build_dormant_memory_unit(
                existing=existing,
                event_ids=event_refs,
                cycle_ids=cycle_ids,
            )
            return [
                self.action_resolver.build_memory_action(
                    operation="dormant",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=dormant_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=existing,
                    after_snapshot=dormant_unit,
                    reason=reason,
                    event_ids=merged_event_ids(existing.get("evidence_event_ids", []), event_refs),
                )
            ]

        if operation == "reinforce":
            episode_ids_by_cycle = self._episode_ids_by_cycle(list(episode_by_id.values()))
            existing_supporting_episodes = self._known_supporting_episode_ids(
                existing,
                episode_ids_by_cycle=episode_ids_by_cycle,
            )
            existing_supporting_set = set(existing_supporting_episodes)
            existing_cycle_set = {
                cid for cid in (existing.get("evidence_cycle_ids") or []) if isinstance(cid, str) and cid
            }
            new_supporting_episodes = [
                ep_id
                for ep_id in episode_refs
                if ep_id not in existing_supporting_set
                and (
                    episode_by_id.get(ep_id, {}).get("cycle_id") not in existing_cycle_set
                    or not episode_by_id.get(ep_id, {}).get("cycle_id")
                )
            ]
            if not new_supporting_episodes:
                return []
            supporting_episodes = _unique_strings([
                *existing_supporting_episodes,
                *episode_refs,
            ])
            merged_cycles = merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids)
            support_count = max(len(supporting_episodes), len(merged_cycles))
            confirm_threshold = (
                REFLECTION_SELF_PROFILE_TENDENCY_CONFIRM_EPISODES
                if memory_type == "tendency"
                else REFLECTION_SELF_PROFILE_PREFERENCE_CONFIRM_EPISODES
            )
            next_status = existing["status"]
            next_confidence = min(1.0, max(clamp_score(existing.get("confidence")) + 0.1, 0.72))
            next_salience = min(1.0, max(clamp_score(existing.get("salience")) + 0.08, 0.66))
            if existing["status"] == "inferred" and support_count >= confirm_threshold:
                next_status = "confirmed"
                next_confidence = max(next_confidence, 0.8)
                next_salience = max(next_salience, 0.7)
            next_qualifiers = {
                **existing_qualifiers,
                "supporting_episode_ids": supporting_episodes,
            }
            updated_unit = {
                **existing,
                "status": next_status,
                "confidence": clamp_score(next_confidence),
                "salience": clamp_score(next_salience),
                "last_confirmed_at": finished_at,
                "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_refs),
                "evidence_cycle_ids": merged_cycles,
                "qualifiers": next_qualifiers,
            }
            return [
                self.action_resolver.build_memory_action(
                    operation="reinforce",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=updated_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=existing,
                    after_snapshot=updated_unit,
                    reason=reason,
                    event_ids=event_refs,
                )
            ]

        if operation == "refine":
            candidate = self._self_profile_memory_candidate(
                update=update,
                episode_refs=_unique_strings([
                    *existing_qualifiers.get("supporting_episode_ids", []),
                    *episode_refs,
                ]),
                status=existing["status"],
            )
            updated_unit = {
                **existing,
                "predicate": candidate["predicate"],
                "object_ref_or_value": candidate["object_ref_or_value"],
                "summary_text": candidate["summary_text"],
                "confidence": max(clamp_score(existing.get("confidence")), candidate["confidence"]),
                "salience": max(clamp_score(existing.get("salience")), candidate["salience"]),
                "last_confirmed_at": finished_at,
                "evidence_event_ids": merged_event_ids(existing.get("evidence_event_ids", []), event_refs),
                "evidence_cycle_ids": merged_cycle_ids(existing.get("evidence_cycle_ids", []), cycle_ids),
                "qualifiers": {
                    **existing_qualifiers,
                    **candidate["qualifiers"],
                },
            }
            return [
                self.action_resolver.build_memory_action(
                    operation="refine",
                    memory_set_id=memory_set_id,
                    finished_at=finished_at,
                    memory_unit=updated_unit,
                    related_memory_unit_ids=[],
                    before_snapshot=existing,
                    after_snapshot=updated_unit,
                    reason=reason,
                    event_ids=event_refs,
                )
            ]

        # supersede
        candidate = self._self_profile_memory_candidate(
            update=update,
            episode_refs=episode_refs,
            status="inferred",
        )
        new_unit = self.action_resolver.build_new_memory_unit(
            memory_set_id=memory_set_id,
            finished_at=finished_at,
            event_ids=event_refs,
            cycle_ids=cycle_ids,
            candidate=candidate,
        )
        superseded_unit = self.action_resolver.build_superseded_memory_unit(
            existing=existing,
            finished_at=finished_at,
            event_ids=event_refs,
            cycle_ids=cycle_ids,
        )
        return [
            self.action_resolver.build_memory_action(
                operation="supersede",
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                memory_unit=superseded_unit,
                related_memory_unit_ids=[new_unit["memory_unit_id"]],
                before_snapshot=existing,
                after_snapshot=superseded_unit,
                reason=reason,
                event_ids=event_refs,
            ),
            self.action_resolver.build_memory_action(
                operation="create",
                memory_set_id=memory_set_id,
                finished_at=finished_at,
                memory_unit=new_unit,
                related_memory_unit_ids=[existing["memory_unit_id"]],
                before_snapshot=None,
                after_snapshot=new_unit,
                reason=reason,
                event_ids=event_refs,
            ),
        ]

    def _self_profile_memory_candidate(
        self,
        *,
        update: dict[str, Any],
        episode_refs: list[str],
        status: str,
    ) -> dict[str, Any]:
        memory_type = update["memory_type"]
        object_hint = update.get("object_hint")
        object_ref_or_value = normalized_memory_object_hint(object_hint) if memory_type == "preference" else None
        object_kind = (
            object_hint["kind"]
            if memory_type == "preference" and isinstance(object_hint, dict)
            else "none"
        )
        qualifiers: dict[str, Any] = {
            "source": "reflective_self_profile",
            "object_kind": object_kind,
            "supporting_episode_ids": list(episode_refs),
            "persona_alignment_note": str(update["persona_alignment_note"]).strip(),
        }
        if memory_type == "preference" and update.get("polarity") is not None:
            qualifiers["polarity"] = update["polarity"]

        return {
            "memory_type": memory_type,
            "scope_type": "self",
            "scope_key": "self",
            "subject_ref": "self",
            "predicate": self.action_resolver._normalize_predicate_hint(update["predicate_hint"]),
            "object_ref_or_value": object_ref_or_value,
            "summary_text": str(update["summary_text"]).strip(),
            "status": status,
            "commitment_state": None,
            "confidence": 0.68,
            "salience": 0.64,
            "valid_from": None,
            "valid_to": None,
            "qualifiers": qualifiers,
            "reason": str(update["reason_summary"]).strip(),
        }
