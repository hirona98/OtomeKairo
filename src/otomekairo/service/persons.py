from __future__ import annotations

from typing import Any

from otomekairo.interaction import InteractionContext, ParticipantContext
from otomekairo.service.common import ServiceError
from otomekairo.service.config.locking import serialize_config_update


class ServicePersonsMixin:
    def _resolve_interaction_persons(
        self,
        interaction_context: InteractionContext | None,
    ) -> InteractionContext | None:
        # 対話入力の参加者を memory.db の persons 正本へ自動登録・解決する。
        if interaction_context is None:
            return None
        resolved_participants = tuple(
            ParticipantContext(
                person_ref=person["person_ref"],
                display_name=person["display_name"],
            )
            for participant in interaction_context.participants
            for person in (
                self.store.ensure_person(
                    person_ref=participant.person_ref,
                    display_name=participant.display_name,
                ),
            )
        )
        return InteractionContext(
            interaction_ref=interaction_context.interaction_ref,
            speaker_ref=interaction_context.speaker_ref,
            participants=resolved_participants,
        )

    def list_persons(self, token: str | None) -> dict[str, Any]:
        self._require_token(token)
        return {
            "persons": self.store.list_persons(),
        }

    @serialize_config_update
    def create_person(
        self,
        token: str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_token(token)
        display_name = self._person_display_name_from_payload(payload)
        return self.store.create_person(display_name=display_name)

    @serialize_config_update
    def update_person(
        self,
        token: str | None,
        person_ref: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_token(token)
        display_name = self._person_display_name_from_payload(payload)
        updated = self.store.update_person_display_name(
            person_ref=person_ref,
            display_name=display_name,
        )
        if updated is None:
            raise ServiceError(
                404,
                "person_not_found",
                "The requested person does not exist.",
            )
        return updated

    @serialize_config_update
    def delete_person(
        self,
        token: str | None,
        person_ref: str,
    ) -> dict[str, Any]:
        self._require_token(token)
        if self._audio_runtime.has_active_enrollment_for_person(person_ref):
            raise ServiceError(
                409,
                "person_enrollment_active",
                "Cannot delete a person while speaker enrollment is active.",
            )
        try:
            deleted = self.store.delete_person(person_ref)
        except ValueError as exc:
            code = str(exc)
            if code == "person_last_remaining":
                raise ServiceError(
                    409,
                    "person_last_remaining",
                    "The last remaining person cannot be deleted.",
                ) from exc
            if code == "person_voice_registered":
                raise ServiceError(
                    409,
                    "person_voice_registered",
                    "Unregister the person's voice before deleting.",
                ) from exc
            if code == "person_in_use":
                raise ServiceError(
                    409,
                    "person_in_use",
                    "The person is referenced by stored memories or events. Merge instead of deleting.",
                ) from exc
            raise
        if deleted is None:
            raise ServiceError(
                404,
                "person_not_found",
                "The requested person does not exist.",
            )
        return deleted

    def unregister_person_voice(
        self,
        token: str | None,
        person_ref: str,
    ) -> dict[str, Any]:
        self._require_token(token)
        return self._audio_runtime.unregister_speaker(person_ref)

    @serialize_config_update
    def merge_persons(
        self,
        token: str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_token(token)
        if not isinstance(payload, dict):
            raise ServiceError(
                400,
                "invalid_person_merge",
                "Merge request body must be an object.",
            )
        allowed_fields = {"source_person_ref", "target_person_ref", "voice_resolution"}
        unsupported = sorted(set(payload) - allowed_fields)
        if unsupported:
            raise ServiceError(
                400,
                "invalid_person_merge",
                f"Unsupported person merge fields: {', '.join(unsupported)}.",
            )
        source_person_ref = payload.get("source_person_ref")
        target_person_ref = payload.get("target_person_ref")
        voice_resolution = payload.get("voice_resolution", "auto")
        if (
            not isinstance(source_person_ref, str)
            or not source_person_ref.strip().startswith("person:")
            or not source_person_ref.strip().removeprefix("person:")
        ):
            raise ServiceError(
                400,
                "invalid_person_merge",
                "source_person_ref must use person:<key> form.",
            )
        if (
            not isinstance(target_person_ref, str)
            or not target_person_ref.strip().startswith("person:")
            or not target_person_ref.strip().removeprefix("person:")
        ):
            raise ServiceError(
                400,
                "invalid_person_merge",
                "target_person_ref must use person:<key> form.",
            )
        if voice_resolution not in {"auto", "keep_target", "keep_source"}:
            raise ServiceError(
                400,
                "invalid_person_merge",
                "voice_resolution must be auto, keep_target, or keep_source.",
            )
        normalized_source = source_person_ref.strip()
        normalized_target = target_person_ref.strip()
        if normalized_source == normalized_target:
            raise ServiceError(
                400,
                "invalid_person_merge",
                "source_person_ref and target_person_ref must differ.",
            )

        self._cycle_coordinator.enter_foreground()
        try:
            if self._audio_runtime.has_active_enrollment():
                raise ServiceError(
                    409,
                    "speaker_enrollment_busy",
                    "Cannot merge persons while speaker enrollment is active.",
                )
            try:
                result = self.store.merge_persons(
                    source_person_ref=normalized_source,
                    target_person_ref=normalized_target,
                    voice_resolution=voice_resolution,
                )
            except ValueError as exc:
                code = str(exc)
                if code == "person_not_found":
                    raise ServiceError(
                        404,
                        "person_not_found",
                        "The source or target person does not exist.",
                    ) from exc
                if code == "person_merge_busy":
                    raise ServiceError(
                        409,
                        "person_merge_busy",
                        "Cannot merge persons while memory postprocess jobs are running or queued.",
                    ) from exc
                if code == "voice_registration_conflict":
                    raise ServiceError(
                        409,
                        "voice_registration_conflict",
                        "Both persons have registered voice embeddings. Specify voice_resolution.",
                    ) from exc
                if code in {"invalid_person_merge", "invalid_voice_resolution"}:
                    raise ServiceError(
                        400,
                        "invalid_person_merge",
                        "The person merge request is invalid.",
                    ) from exc
                raise
        finally:
            self._cycle_coordinator.leave_foreground()

        self._audio_runtime.reload_speakers()
        return result

    def _person_display_name_from_payload(self, payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict) or set(payload) != {"display_name"}:
            raise ServiceError(
                400,
                "invalid_person_display_name",
                "display_name is required.",
            )
        display_name = payload.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            raise ServiceError(
                400,
                "invalid_person_display_name",
                "display_name must be a non-empty string.",
            )
        return display_name.strip()
