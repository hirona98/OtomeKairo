from __future__ import annotations

from typing import Any

from otomekairo.llm.client import LLMError
from otomekairo.memory.utils import llm_local_time_text
from otomekairo.service.common import debug_log, format_debug_log_text
from otomekairo.service.input.constants import (
    SCHEDULE_SLOT_LIMIT,
    WORLD_STATE_CONTEXT_KEYS_BY_TYPE,
    WORLD_STATE_FOREGROUND_LIMIT,
    WORLD_STATE_MAX_ACTIVE,
    WORLD_STATE_SCOPE_BY_TYPE,
)
from otomekairo.service.input.source_owner import visual_source_owner
from otomekairo.world_state.models import (
    WorldStateCapabilityResultSummary,
    WorldStateClientContext,
    WorldStateContext,
    WorldStateExternalServiceContext,
    WorldStateNamedSummaryContext,
    WorldStatePendingIntent,
    WorldStateScheduleContext,
    WorldStateScheduleSlot,
    WorldStateSourceCandidate,
    WorldStateSourcePack,
    WorldStateTrace,
    WorldStateVisualContext,
)


class ServiceInputWorldStateSourcePackMixin:
    def _refresh_world_state_context(
        self,
        *,
        state: dict[str, Any],
        started_at: str,
        input_text: str,
        trigger_kind: str,
        client_context: dict[str, Any],
        cycle_id: str | None,
        selected_candidate: dict[str, Any] | None,
        observation_summary: dict[str, Any] | None,
        capability_request_summary: dict[str, Any] | None,
        persona_context: Any,
        current_person_ref: str | None,
        prefetched_reported_states_future: Any | None = None,
    ) -> tuple[WorldStateTrace, list[dict[str, Any]]]:
        previous_foreground_world_state = (
            self._summarize_foreground_world_states(
                self._list_current_world_states(
                    state=state,
                    current_time=started_at,
                    limit=WORLD_STATE_FOREGROUND_LIMIT,
                ),
                current_time=started_at,
            )
            or []
        )
        source_kind = self._world_state_source_kind(trigger_kind)
        source_ref = self._world_state_source_ref(
            cycle_id=cycle_id,
            trigger_kind=trigger_kind,
            started_at=started_at,
            capability_request_summary=capability_request_summary,
        )
        source_pack_contexts: dict[str, Any] = {}
        source_pack_state_type_hooks: dict[str, Any] = {}
        try:
            source_pack = self._build_world_state_source_pack(
                started_at=started_at,
                input_text=input_text,
                trigger_kind=trigger_kind,
                client_context=client_context,
                source_kind=source_kind,
                source_ref=source_ref,
                selected_candidate=selected_candidate,
                observation_summary=observation_summary,
                persona_context=persona_context,
                current_person_ref=current_person_ref,
            )
            if trigger_kind == "user_message" and input_text.strip():
                if prefetched_reported_states_future is not None:
                    reports = prefetched_reported_states_future.result()["reported_states"]
                else:
                    reports = self.llm.generate_world_state_source_selection(
                        model_config=state["model_presets"][state["selected_model_preset_id"]],
                        persona_context=persona_context,
                        input_text=input_text,
                    )["reported_states"]
                source_pack.state_sources = tuple(self._build_world_state_source_candidates(
                    source_pack=source_pack, reported_states=reports,
                ))
            source_pack_contexts = self._summarize_world_state_source_pack_contexts(source_pack)
            source_pack_state_type_hooks = self._summarize_world_state_state_type_hooks(source_pack)
            if not self._should_generate_world_state(
                trigger_kind=trigger_kind,
                observation_summary=observation_summary,
                source_pack=source_pack,
            ):
                visible_foreground_world_state, foreground_visibility_filter = (
                    self._filter_foreground_world_state_for_capability_result(
                        foreground_world_state=previous_foreground_world_state,
                        trigger_kind=trigger_kind,
                        observation_summary=observation_summary,
                        capability_request_summary=capability_request_summary,
                    )
                )
                world_state_trace = WorldStateTrace(
                    result_status="skipped",
                    candidate_state_count=0,
                    input_world_state_count=len(visible_foreground_world_state),
                    previous_foreground_world_state=previous_foreground_world_state,
                    foreground_world_state=visible_foreground_world_state,
                    updated_state_count=0,
                    replaced_state_count=0,
                    expired_state_count=0,
                    dropped_state_count=0,
                    source_kind=source_kind,
                    source_ref=source_ref,
                    source_pack_contexts=source_pack_contexts,
                    source_pack_state_type_hooks=source_pack_state_type_hooks,
                    normalized_candidate_policies=[],
                    failure_reason=None,
                    foreground_world_state_filter=foreground_visibility_filter,
                    stored_foreground_world_state=(
                        previous_foreground_world_state if foreground_visibility_filter is not None else None
                    ),
                )
                return (
                    world_state_trace,
                    visible_foreground_world_state,
                )

            model_config = state["model_presets"][state["selected_model_preset_id"]]
            payload = self.llm.generate_world_state(
                model_config=model_config,
                persona_context=persona_context,
                source_pack=source_pack,
            )
            world_states = self._normalize_world_state_candidates(
                memory_set_id=state["selected_memory_set_id"],
                observed_at=started_at,
                source_kind=source_kind,
                source_ref=source_ref,
                payload=payload,
                source_pack=source_pack,
            )
            world_states.extend(
                self._normalize_world_state_schedule_slot_records(
                    memory_set_id=state["selected_memory_set_id"],
                    observed_at=started_at,
                    source_kind=source_kind,
                    source_ref=source_ref,
                    source_pack=source_pack,
                )
            )
            normalized_candidate_policies = self._summarize_world_state_candidate_policies(world_states)
            # request-local ref は trace にだけ残し、永続 world_state には保存しない。
            for world_state in world_states:
                world_state.pop("candidate_ref", None)
            refresh_summary = self.store.refresh_world_states(
                memory_set_id=state["selected_memory_set_id"],
                current_time=started_at,
                world_states=world_states,
                max_active=WORLD_STATE_MAX_ACTIVE,
            )
            current_world_states = self._list_current_world_states(
                state=state,
                current_time=started_at,
                limit=WORLD_STATE_MAX_ACTIVE,
            )
            foreground_records = self._foreground_world_state_records_for_current_source(
                world_states=current_world_states,
                source_ref=source_ref,
            )
            foreground_world_state = (
                self._summarize_foreground_world_states(
                    foreground_records,
                    current_time=started_at,
                )
                or []
            )
            visible_foreground_world_state, foreground_visibility_filter = (
                self._filter_foreground_world_state_for_capability_result(
                    foreground_world_state=foreground_world_state,
                    trigger_kind=trigger_kind,
                    observation_summary=observation_summary,
                    capability_request_summary=capability_request_summary,
                )
            )
            world_state_trace = WorldStateTrace(
                result_status="succeeded",
                candidate_state_count=len(payload.get("state_candidates", [])),
                input_world_state_count=len(visible_foreground_world_state),
                previous_foreground_world_state=previous_foreground_world_state,
                foreground_world_state=visible_foreground_world_state,
                updated_state_count=int(refresh_summary.get("updated_count", 0)),
                replaced_state_count=int(refresh_summary.get("replaced_count", 0)),
                expired_state_count=int(refresh_summary.get("expired_count", 0)),
                dropped_state_count=int(refresh_summary.get("dropped_count", 0)),
                source_kind=source_kind,
                source_ref=source_ref,
                source_pack_contexts=source_pack_contexts,
                source_pack_state_type_hooks=source_pack_state_type_hooks,
                normalized_candidate_policies=normalized_candidate_policies,
                failure_reason=None,
                foreground_world_state_filter=foreground_visibility_filter,
                stored_foreground_world_state=foreground_world_state if foreground_visibility_filter is not None else None,
            )
            return (
                world_state_trace,
                visible_foreground_world_state,
            )
        except (LLMError, ValueError) as exc:
            debug_log(
                "WorldState",
                f"world_state failed reason={format_debug_log_text(str(exc), level='WARNING', limit=200)}",
                level="WARNING",
            )
            visible_foreground_world_state, foreground_visibility_filter = (
                self._filter_foreground_world_state_for_capability_result(
                    foreground_world_state=previous_foreground_world_state,
                    trigger_kind=trigger_kind,
                    observation_summary=observation_summary,
                    capability_request_summary=capability_request_summary,
                )
            )
            world_state_trace = WorldStateTrace(
                result_status="failed",
                candidate_state_count=0,
                input_world_state_count=len(visible_foreground_world_state),
                previous_foreground_world_state=previous_foreground_world_state,
                foreground_world_state=visible_foreground_world_state,
                updated_state_count=0,
                replaced_state_count=0,
                expired_state_count=0,
                dropped_state_count=0,
                source_kind=source_kind,
                source_ref=source_ref,
                source_pack_contexts=source_pack_contexts,
                source_pack_state_type_hooks=source_pack_state_type_hooks,
                normalized_candidate_policies=[],
                failure_reason=str(exc),
                foreground_world_state_filter=foreground_visibility_filter,
                stored_foreground_world_state=(
                    previous_foreground_world_state if foreground_visibility_filter is not None else None
                ),
            )
            return (
                world_state_trace,
                visible_foreground_world_state,
            )

    def _foreground_world_state_records_for_current_source(
        self,
        *,
        world_states: list[dict[str, Any]],
        source_ref: str,
    ) -> list[dict[str, Any]]:
        # 現 cycle で得た状態は、既存の高 salience 状態に押し出されず判断前景へ入れる。
        selected: list[dict[str, Any]] = []
        selected_ids: set[str] = set()

        for prefer_current_source in (True, False):
            for world_state in world_states:
                if not isinstance(world_state, dict):
                    continue
                if prefer_current_source and world_state.get("source_ref") != source_ref:
                    continue
                world_state_id = world_state.get("world_state_id")
                if not isinstance(world_state_id, str) or not world_state_id.strip():
                    continue
                if world_state_id in selected_ids:
                    continue
                selected.append(world_state)
                selected_ids.add(world_state_id)
                if len(selected) >= WORLD_STATE_FOREGROUND_LIMIT:
                    return selected
        return selected

    def _should_generate_world_state(
        self,
        *,
        trigger_kind: str,
        observation_summary: dict[str, Any] | None,
        source_pack: WorldStateSourcePack,
    ) -> bool:
        # capability result は外部状態の反映点なので、source pack が薄くても LLM 更新対象にする。
        if trigger_kind == "capability_result":
            return True
        if isinstance(observation_summary, dict) and bool(observation_summary):
            return True
        if isinstance(source_pack.capability_result_summary, WorldStateCapabilityResultSummary):
            return True
        return bool(source_pack.state_sources)

    def _build_world_state_source_pack(
        self,
        *,
        started_at: str,
        input_text: str,
        trigger_kind: str,
        client_context: dict[str, Any],
        source_kind: str,
        source_ref: str,
        selected_candidate: dict[str, Any] | None,
        observation_summary: dict[str, Any] | None,
        persona_context: Any,
        current_person_ref: str | None,
    ) -> WorldStateSourcePack:
        payload = WorldStateSourcePack(
            trigger_kind=trigger_kind,
            current_input_summary=input_text.strip(),
            source_kind=source_kind,
            source_ref=source_ref,
            time_context=llm_local_time_text(started_at).replace("\n", " / "),
            client_context=self._build_world_state_client_context(client_context),
            current_person_ref=current_person_ref,
            persona_context=persona_context.to_prompt_payload(),
        )
        visual_context = self._build_world_state_visual_context(
            observation_summary=observation_summary,
        )
        if visual_context is not None:
            payload.visual_context = visual_context
        for attribute_name, value in (
            (
                "external_service_context",
                self._build_world_state_external_service_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
            (
                "body_context",
                self._build_world_state_body_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
            (
                "device_context",
                self._build_world_state_device_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
            (
                "schedule_context",
                self._build_world_state_schedule_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                    selected_candidate=selected_candidate,
                ),
            ),
            (
                "social_context_context",
                self._build_world_state_social_context_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
            (
                "environment_context",
                self._build_world_state_environment_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
            (
                "location_context",
                self._build_world_state_location_context(
                    client_context=client_context,
                    observation_summary=observation_summary,
                    source_kind=source_kind,
                ),
            ),
        ):
            if value is not None:
                setattr(payload, attribute_name, value)
        if source_kind == "capability_result":
            capability_result_summary = self._build_world_state_capability_result_summary(observation_summary)
            if capability_result_summary is not None:
                payload.capability_result_summary = capability_result_summary
        snapshot = client_context.get("observation_snapshot")
        if isinstance(snapshot, dict):
            views = snapshot["observation_interpretations"]["surroundings"]["observations"]
            contexts = []
            for observation, view in zip(snapshot["environment_observations"], views, strict=True):
                interpretation = view["interpretation"]
                if interpretation is None:
                    raise ValueError("An interpreted snapshot is required for world state.")
                if observation["kind"] == "image":
                    context = WorldStateVisualContext(
                        summary_text=interpretation["summary_text"], visual_summary_text=interpretation["summary_text"],
                        image_interpreted=True, visual_confidence_hint=interpretation["confidence_hint"], image_count=1,
                        capability_id="vision.capture", vision_source_id=observation["source_ref"],
                        source_kind=observation["source_kind"], source_label=observation["source_label"],
                        source_owner=observation["source_owner"],
                    )
                    state_type = "visual_context"
                else:
                    context = WorldStateNamedSummaryContext(summary_text=interpretation["summary_text"], summary_field_name="environment_summary")
                    state_type = "environment"
                contexts.append(WorldStateSourceCandidate(
                    candidate_ref=f"state_source:observation:{len(contexts) + 1}", state_type=state_type,
                    scope_type="topic" if state_type == "visual_context" else "world",
                    scope_key="topic:current_work" if state_type == "visual_context" else "world",
                    evidence_summary=interpretation["summary_text"],
                    observation_source_ref=observation["source_ref"], channel_id=observation["channel_id"],
                    place_ref=observation["place_ref"], source_observation_refs=(view["ref"],),
                    source_observation_ids=(observation["observation_id"],),
                    observation_payload=view["payload"] if observation["kind"] != "image" else None,
                    observed_at=observation["observed_at"], expires_at=observation["expires_at"],
                    observation_context=context, source_owner=observation["source_owner"],
                ))
            payload.observation_sources = tuple(contexts)
        payload.state_sources = tuple(self._build_world_state_source_candidates(source_pack=payload))
        return payload

    def _build_world_state_visual_context(
        self,
        *,
        observation_summary: dict[str, Any] | None,
    ) -> WorldStateVisualContext | None:
        visual_summary_text = None
        if not self._observation_summary_updates_visual_world_state(observation_summary):
            return None
        image_interpreted = None
        visual_confidence_hint = None
        image_count = None
        capability_id_text = None
        vision_source_id = None
        source_kind = None
        source_label = None
        if isinstance(observation_summary, dict):
            visual_summary_text = self._client_context_text(observation_summary.get("visual_summary_text"), limit=160)
            image_interpreted_value = observation_summary.get("image_interpreted")
            if isinstance(image_interpreted_value, bool):
                image_interpreted = image_interpreted_value
            visual_confidence_hint_value = observation_summary.get("visual_confidence_hint")
            if isinstance(visual_confidence_hint_value, str) and visual_confidence_hint_value.strip():
                visual_confidence_hint = visual_confidence_hint_value.strip()
            image_count_value = observation_summary.get("image_count")
            if isinstance(image_count_value, int) and image_count_value >= 0:
                image_count = image_count_value
            capability_id = observation_summary.get("capability_id")
            if isinstance(capability_id, str) and capability_id.strip():
                capability_id_text = capability_id.strip()
            for source_key in ("vision_source_id", "source_kind", "source_label"):
                value = observation_summary.get(source_key)
                if isinstance(value, str) and value.strip():
                    normalized_value = value.strip()
                    if source_key == "vision_source_id":
                        vision_source_id = normalized_value
                    elif source_key == "source_kind":
                        source_kind = normalized_value
                    elif source_key == "source_label":
                        source_label = normalized_value
        if visual_summary_text is None:
            return None
        return WorldStateVisualContext(
            summary_text=visual_summary_text,
            visual_summary_text=visual_summary_text,
            image_interpreted=image_interpreted,
            visual_confidence_hint=visual_confidence_hint,
            image_count=image_count,
            capability_id=capability_id_text,
            vision_source_id=vision_source_id,
            source_kind=source_kind,
            source_label=source_label,
            source_owner=visual_source_owner(source_kind),
        )

    def _observation_summary_updates_visual_world_state(
        self,
        observation_summary: dict[str, Any] | None,
    ) -> bool:
        if not isinstance(observation_summary, dict):
            return False
        if observation_summary.get("source") == "wake_reference":
            return True
        if observation_summary.get("skip_reason") is not None:
            return False
        return (
            observation_summary.get("source") == "capability_result"
            and observation_summary.get("capability_id") == "vision.capture"
        )

    def _build_world_state_external_service_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateExternalServiceContext | None:
        capability_id = (
            observation_summary.get("capability_id")
            if isinstance(observation_summary, dict)
            else None
        )
        if capability_id == "mcp.call_tool":
            return self._build_world_state_mcp_external_service_context(observation_summary)

        client_summary_text = self._client_context_text(client_context.get("external_service_summary"), limit=160)
        if client_summary_text is None:
            return None
        capability_id_text = None
        if isinstance(observation_summary, dict):
            capability_id = observation_summary.get("capability_id")
            if isinstance(capability_id, str) and capability_id.strip():
                capability_id_text = capability_id.strip()
        return WorldStateExternalServiceContext(
            summary_text=client_summary_text,
            external_service_summary=client_summary_text,
            client_summary_text=client_summary_text,
            summary_source_hint=self._world_state_client_context_summary_source(
                source_kind=source_kind,
                field_name="external_service_summary",
            ),
            capability_id=capability_id_text,
        )

    def _build_world_state_mcp_external_service_context(
        self,
        observation_summary: dict[str, Any],
    ) -> WorldStateExternalServiceContext | None:
        # MCP の結果は成功した要約だけを意味判断へ渡し、失敗や raw payload は状態候補にしない。
        if (
            observation_summary.get("status") != "completed"
            or observation_summary.get("is_error") is not False
            or self._client_context_text(observation_summary.get("error"), limit=240) is not None
        ):
            return None
        result_summary_text = self._client_context_text(
            observation_summary.get("mcp_result_summary"),
            limit=300,
        )
        mcp_server_id = self._client_context_text(
            observation_summary.get("mcp_server_id"),
            limit=120,
        )
        tool_name = self._client_context_text(
            observation_summary.get("tool_name"),
            limit=120,
        )
        if result_summary_text is None or mcp_server_id is None or tool_name is None:
            return None
        return WorldStateExternalServiceContext(
            summary_text=result_summary_text,
            result_summary_text=result_summary_text,
            service=f"{mcp_server_id}/{tool_name}",
            mcp_server_id=mcp_server_id,
            tool_name=tool_name,
            summary_source_hint="capability_result.client_context.mcp_result_summary",
            capability_id="mcp.call_tool",
        )

    def _build_world_state_body_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateNamedSummaryContext | None:
        return self._build_world_state_capability_state_context(
            client_context=client_context,
            observation_summary=observation_summary,
            source_kind=source_kind,
            client_summary_key="body_state_summary",
            observation_summary_key="body_state_summary",
            explicit_field_name="body_state_summary",
        )

    def _build_world_state_device_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateNamedSummaryContext | None:
        return self._build_world_state_capability_state_context(
            client_context=client_context,
            observation_summary=observation_summary,
            source_kind=source_kind,
            client_summary_key="device_state_summary",
            observation_summary_key="device_state_summary",
            explicit_field_name="device_state_summary",
        )

    def _build_world_state_capability_state_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
        client_summary_key: str,
        observation_summary_key: str | None,
        explicit_field_name: str,
    ) -> WorldStateNamedSummaryContext | None:
        client_summary_text = self._client_context_text(client_context.get(client_summary_key), limit=160)
        summary_text = client_summary_text
        capability_id_text = None
        observation_text = None
        if isinstance(observation_summary, dict):
            if observation_summary_key is not None:
                observation_text = self._client_context_text(observation_summary.get(observation_summary_key), limit=160)
            if observation_text is not None:
                summary_text = observation_text
            capability_id = observation_summary.get("capability_id")
            if isinstance(capability_id, str) and capability_id.strip():
                capability_id_text = capability_id.strip()
        if summary_text is None:
            return None
        summary_source_hint = None
        if observation_text is not None:
            summary_source_hint = f"capability_result.{observation_summary_key}"
        elif client_summary_text is not None:
            summary_source_hint = self._world_state_client_context_summary_source(
                source_kind=source_kind,
                field_name=client_summary_key,
            )
        return WorldStateNamedSummaryContext(
            summary_text=summary_text,
            summary_field_name=explicit_field_name,
            client_summary_text=client_summary_text,
            result_summary_text=observation_text,
            summary_source_hint=summary_source_hint,
            capability_id=capability_id_text,
        )

    def _build_world_state_client_context(self, client_context: dict[str, Any]) -> WorldStateClientContext:
        source = None
        value = client_context.get("source")
        if isinstance(value, str) and value.strip():
            source = value.strip()
        return WorldStateClientContext(source=source)

    def _build_world_state_social_context_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateNamedSummaryContext | None:
        return self._build_world_state_capability_state_context(
            client_context=client_context,
            observation_summary=observation_summary,
            source_kind=source_kind,
            client_summary_key="social_context_summary",
            observation_summary_key=None,
            explicit_field_name="social_context_summary",
        )

    def _build_world_state_environment_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateNamedSummaryContext | None:
        return self._build_world_state_capability_state_context(
            client_context=client_context,
            observation_summary=observation_summary,
            source_kind=source_kind,
            client_summary_key="environment_summary",
            observation_summary_key=None,
            explicit_field_name="environment_summary",
        )

    def _build_world_state_location_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
    ) -> WorldStateNamedSummaryContext | None:
        return self._build_world_state_capability_state_context(
            client_context=client_context,
            observation_summary=observation_summary,
            source_kind=source_kind,
            client_summary_key="location_summary",
            observation_summary_key=None,
            explicit_field_name="location_summary",
        )

    def _build_world_state_schedule_context(
        self,
        *,
        client_context: dict[str, Any],
        observation_summary: dict[str, Any] | None,
        source_kind: str,
        selected_candidate: dict[str, Any] | None,
    ) -> WorldStateScheduleContext | None:
        client_summary_text = self._client_context_text(client_context.get("schedule_summary"), limit=160)
        summary_text = client_summary_text
        capability_id_text = None
        observation_text = None
        schedule_slots = self._build_world_state_schedule_slots(
            client_context=client_context,
            source_kind=source_kind,
        )
        if isinstance(observation_summary, dict):
            observation_text = self._client_context_text(observation_summary.get("schedule_summary"), limit=160)
            if observation_text is not None:
                summary_text = observation_text
            capability_id = observation_summary.get("capability_id")
            if isinstance(capability_id, str) and capability_id.strip():
                capability_id_text = capability_id.strip()
        summary_source_hint = None
        schedule_summary = None
        if summary_text is not None:
            schedule_summary = summary_text
            if observation_text is not None:
                summary_source_hint = "capability_result.schedule_summary"
            elif client_summary_text is not None:
                summary_source_hint = self._world_state_client_context_summary_source(
                    source_kind=source_kind,
                    field_name="schedule_summary",
                )
        elif schedule_slots:
            summary_text = (
                schedule_slots[0].summary_text
                if len(schedule_slots) == 1
                else f"近い予定が {len(schedule_slots)} 件ある。"
            )
            summary_source_hint = self._world_state_client_context_summary_source(
                source_kind=source_kind,
                field_name="schedule_slots",
            )
        pending_intent = self._build_world_state_pending_intent_context(selected_candidate)
        if summary_text is None and pending_intent is None and not schedule_slots:
            return None
        return WorldStateScheduleContext(
            summary_text=summary_text,
            schedule_summary=schedule_summary,
            client_summary_text=client_summary_text,
            result_summary_text=observation_text,
            summary_source_hint=summary_source_hint,
            capability_id=capability_id_text,
            schedule_slots=schedule_slots,
            pending_intent=pending_intent,
        )

    def _build_world_state_schedule_slots(
        self,
        *,
        client_context: dict[str, Any],
        source_kind: str,
    ) -> tuple[WorldStateScheduleSlot, ...]:
        raw_slots = client_context.get("schedule_slots")
        if not isinstance(raw_slots, list):
            return ()
        normalized_slots: list[WorldStateScheduleSlot] = []
        seen_slot_keys: set[str] = set()
        summary_source = self._world_state_client_context_summary_source(
            source_kind=source_kind,
            field_name="schedule_slots",
        )
        for item in raw_slots:
            if not isinstance(item, dict):
                continue
            slot_key = self._client_context_text(item.get("slot_key"), limit=160)
            summary_text = self._client_context_text(item.get("summary_text"), limit=160)
            if slot_key is None or summary_text is None or slot_key in seen_slot_keys:
                continue
            seen_slot_keys.add(slot_key)
            not_before = item.get("not_before")
            expires_at = item.get("expires_at")
            normalized_slots.append(
                WorldStateScheduleSlot(
                    slot_key=slot_key,
                    summary_text=summary_text,
                    summary_source=summary_source,
                    not_before=not_before.strip() if isinstance(not_before, str) and not_before.strip() else None,
                    expires_at=expires_at.strip() if isinstance(expires_at, str) and expires_at.strip() else None,
                )
            )
        return tuple(normalized_slots[:SCHEDULE_SLOT_LIMIT])

    def _build_world_state_pending_intent_context(
        self,
        selected_candidate: dict[str, Any] | None,
    ) -> WorldStatePendingIntent | None:
        if not isinstance(selected_candidate, dict):
            return None
        payload: dict[str, str] = {}
        for key, limit in (
            ("intent_kind", 48),
            ("intent_summary", 120),
            ("reason_summary", 160),
        ):
            value = self._client_context_text(selected_candidate.get(key), limit=limit)
            if value is not None:
                payload[key] = value
        not_before = None
        expires_at = None
        for key in ("not_before", "expires_at"):
            value = selected_candidate.get(key)
            if isinstance(value, str) and value.strip():
                if key == "not_before":
                    not_before = value.strip()
                else:
                    expires_at = value.strip()
        slot_key = self._world_state_schedule_slot_key(selected_candidate)
        if not payload and not_before is None and expires_at is None and slot_key is None:
            return None
        return WorldStatePendingIntent(
            intent_kind=payload.get("intent_kind"),
            intent_summary=payload.get("intent_summary"),
            reason_summary=payload.get("reason_summary"),
            not_before=not_before,
            expires_at=expires_at,
            slot_key=slot_key,
        )

    def _world_state_client_context_summary_source(
        self,
        *,
        source_kind: str,
        field_name: str,
    ) -> str:
        if source_kind == "capability_result":
            return f"capability_result.client_context.{field_name}"
        return f"client_context.{field_name}"

    def _build_world_state_capability_result_summary(
        self,
        observation_summary: dict[str, Any] | None,
    ) -> WorldStateCapabilityResultSummary | None:
        if not isinstance(observation_summary, dict):
            return None
        payload = WorldStateCapabilityResultSummary(
            capability_id=self._client_context_text(observation_summary.get("capability_id"), limit=80),
            image_count=(
                observation_summary.get("image_count")
                if isinstance(observation_summary.get("image_count"), int) and observation_summary.get("image_count") >= 0
                else None
            ),
            image_interpreted=(
                observation_summary.get("image_interpreted")
                if isinstance(observation_summary.get("image_interpreted"), bool)
                else None
            ),
            visual_summary_text=self._client_context_text(observation_summary.get("visual_summary_text"), limit=160),
            visual_confidence_hint=self._client_context_text(observation_summary.get("visual_confidence_hint"), limit=24),
            body_state_summary=self._client_context_text(observation_summary.get("body_state_summary"), limit=160),
            device_state_summary=self._client_context_text(observation_summary.get("device_state_summary"), limit=160),
            schedule_summary=self._client_context_text(observation_summary.get("schedule_summary"), limit=160),
            error=self._client_context_text(observation_summary.get("error"), limit=240),
        )
        if not payload.to_prompt_payload():
            return None
        return payload

    def _summarize_world_state_source_pack_contexts(self, source_pack: WorldStateSourcePack) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        if source_pack.state_sources:
            summary["state_sources"] = [candidate.to_prompt_payload() for candidate in source_pack.state_sources]
        if isinstance(source_pack.persona_context, dict):
            persona_summary = self._persona_context_trace_summary(source_pack.persona_context)
            if persona_summary:
                summary["persona_context_summary"] = persona_summary
        for key in (
            "client_context",
            "visual_context",
            "external_service_context",
            "body_context",
            "device_context",
            "schedule_context",
            "social_context_context",
            "environment_context",
            "location_context",
            "capability_result_summary",
        ):
            if key == "client_context":
                client_context_payload = source_pack.client_context.to_prompt_payload()
                if client_context_payload:
                    summary[key] = client_context_payload
                continue
            if key == "capability_result_summary":
                value = source_pack.capability_result_summary
                if isinstance(value, WorldStateCapabilityResultSummary):
                    capability_result_payload = value.to_prompt_payload()
                    if capability_result_payload:
                        summary[key] = capability_result_payload
                continue
            value = source_pack.context(key)
            if value is not None:
                summary[key] = value.to_prompt_payload()
        return summary

    def _summarize_world_state_state_type_hooks(self, source_pack: WorldStateSourcePack) -> dict[str, Any]:
        hooks: dict[str, Any] = {}
        for state_type, context_key in WORLD_STATE_CONTEXT_KEYS_BY_TYPE:
            context = source_pack.context(context_key)
            if context is None:
                continue
            hook = self._build_world_state_state_type_hook(state_type=state_type, context=context)
            if hook is not None:
                hooks[state_type] = hook
        return hooks

    def _build_world_state_state_type_hook(
        self,
        *,
        state_type: str,
        context: WorldStateContext,
    ) -> dict[str, Any] | None:
        if not isinstance(context.summary_text, str) or not context.summary_text.strip():
            return None
        payload: dict[str, Any] = {
            "summary_text": context.summary_text,
            "summary_source": self._world_state_hook_summary_source(state_type=state_type, context=context),
            "signal_fields": self._world_state_hook_signal_fields(state_type=state_type, context=context),
        }
        capability_id = getattr(context, "capability_id", None)
        if isinstance(capability_id, str) and capability_id.strip():
            payload["capability_id"] = capability_id
        if isinstance(context, WorldStateVisualContext):
            for key, value in (
                ("vision_source_id", context.vision_source_id),
                ("source_kind", context.source_kind),
                ("source_label", context.source_label),
                ("source_owner", context.source_owner),
            ):
                if isinstance(value, str) and value.strip():
                    payload[key] = value
        if isinstance(context, WorldStateExternalServiceContext):
            for key, value in (
                ("service", context.service),
                ("mcp_server_id", context.mcp_server_id),
                ("tool_name", context.tool_name),
            ):
                if isinstance(value, str) and value.strip():
                    payload[key] = value
        elif isinstance(context, WorldStateScheduleContext):
            if isinstance(context.pending_intent, WorldStatePendingIntent):
                if (
                    isinstance(context.pending_intent.intent_summary, str)
                    and context.pending_intent.intent_summary.strip()
                ):
                    payload["pending_intent_summary"] = context.pending_intent.intent_summary
                if isinstance(context.pending_intent.slot_key, str) and context.pending_intent.slot_key.strip():
                    payload["pending_intent_slot_key"] = context.pending_intent.slot_key
            if context.schedule_slots:
                payload["real_schedule_slot_count"] = len(context.schedule_slots)
                payload["schedule_slot_keys"] = [slot.slot_key for slot in context.schedule_slots][:SCHEDULE_SLOT_LIMIT]
        return payload

    def _world_state_hook_summary_source(self, *, state_type: str, context: WorldStateContext) -> str:
        _ = state_type
        return context.hook_summary_source()

    def _world_state_hook_signal_fields(self, *, state_type: str, context: WorldStateContext) -> list[str]:
        _ = state_type
        return context.signal_fields()

    def _build_world_state_source_candidates(
        self,
        *,
        source_pack: WorldStateSourcePack,
        reported_states: list[dict[str, str]] | None = None,
    ) -> list[WorldStateSourceCandidate]:
        candidates: list[WorldStateSourceCandidate] = list(source_pack.observation_sources)
        report_evidence = {report["state_type"]: report["evidence_text"] for report in (reported_states or [])}
        for state_type, context_key in WORLD_STATE_CONTEXT_KEYS_BY_TYPE:
            if state_type not in report_evidence and any(c.state_type == state_type for c in source_pack.observation_sources):
                continue
            context = source_pack.context(context_key)
            evidence_summary = self._world_state_source_evidence_summary(context) if context is not None else None
            if state_type in report_evidence:
                evidence_summary = report_evidence[state_type]
            if evidence_summary is None:
                continue
            # 対人状態は current_person_ref が示す人物との関係へ結び付ける。
            if state_type == "social_context":
                if source_pack.current_person_ref is None:
                    if state_type in report_evidence:
                        raise ValueError("人物報告の世界状態には発話者のperson_refが必要です。")
                    continue
                scope_type = "relationship"
                scope_key = f"self|{source_pack.current_person_ref}"
            elif state_type in report_evidence:
                if not source_pack.current_person_ref:
                    raise ValueError("人物報告の世界状態には発話者のperson_refが必要です。")
                scope_type = "entity"
                scope_key = source_pack.current_person_ref
            else:
                scope_type, scope_key = WORLD_STATE_SCOPE_BY_TYPE[state_type]
            candidates.append(
                WorldStateSourceCandidate(
                    candidate_ref=f"state_source:{state_type}",
                    state_type=state_type,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    evidence_summary=evidence_summary,
                )
            )
        return candidates

    def _world_state_source_evidence_summary(self, context: WorldStateContext) -> str | None:
        summary_text = getattr(context, "summary_text", None)
        if isinstance(summary_text, str) and summary_text.strip():
            return summary_text.strip()
        if not isinstance(context, WorldStateScheduleContext):
            return None
        pending_intent = context.pending_intent
        if not isinstance(pending_intent, WorldStatePendingIntent):
            return None
        for value in (pending_intent.intent_summary, pending_intent.reason_summary):
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _world_state_source_kind(self, trigger_kind: str) -> str:
        if trigger_kind == "user_message":
            return "user_input"
        if trigger_kind == "capability_result":
            return "capability_result"
        return "client_context"

    def _world_state_source_ref(
        self,
        *,
        cycle_id: str | None,
        trigger_kind: str,
        started_at: str,
        capability_request_summary: dict[str, Any] | None,
    ) -> str:
        if isinstance(capability_request_summary, dict):
            request_id = capability_request_summary.get("request_id")
            if isinstance(request_id, str) and request_id.strip():
                return request_id.strip()
        if isinstance(cycle_id, str) and cycle_id:
            return cycle_id
        return f"{trigger_kind}:{started_at}"
