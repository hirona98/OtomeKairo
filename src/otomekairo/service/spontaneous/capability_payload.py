from __future__ import annotations

from typing import Any

from otomekairo.service.common import ServiceError


# vision.capture result.error の閉集合。失敗ではなく正常スキップ。
VISION_CAPTURE_SKIPPED_EXCLUDED_WINDOW_TITLE = "capture skipped (excluded window title)"
VISION_CAPTURE_SKIPPED_IDLE = "capture skipped (idle)"
VISION_CAPTURE_SKIP_REASONS = {
    VISION_CAPTURE_SKIPPED_EXCLUDED_WINDOW_TITLE: "excluded_window_title",
    VISION_CAPTURE_SKIPPED_IDLE: "idle",
}
VISION_CAPTURE_SKIP_REASON_SUMMARIES = {
    "excluded_window_title": "除外ウィンドウのため視覚観測を見送った。",
    "idle": "アイドルのため視覚観測を見送った。",
}


def vision_capture_skip_reason(error: Any) -> str | None:
    if not isinstance(error, str):
        return None
    return VISION_CAPTURE_SKIP_REASONS.get(error.strip())


def vision_capture_skip_reason_summary(skip_reason: str) -> str:
    summary = VISION_CAPTURE_SKIP_REASON_SUMMARIES.get(skip_reason)
    if summary is None:
        raise ValueError(f"Unknown vision.capture skip_reason: {skip_reason}")
    return summary


def capability_result_has_error(*, capability_id: str, result_payload: dict[str, Any]) -> bool:
    error = result_payload.get("error")
    if not isinstance(error, str) or not error.strip():
        return False
    if capability_id == "vision.capture" and vision_capture_skip_reason(error) is not None:
        return False
    return True


class ServiceSpontaneousCapabilityPayloadMixin:
    def _normalize_capability_result_payload(
        self,
        *,
        capability_id: str,
        result_payload: dict[str, Any],
    ) -> dict[str, Any]:
        if capability_id == "vision.capture":
            if "captured_at" not in result_payload:
                raise ServiceError(400, "invalid_capture_time", "vision.capture result.captured_at is required.")
            images = result_payload.get("images", [])
            client_context = result_payload.get("client_context")
            error = result_payload.get("error")
            if client_context is not None and not isinstance(client_context, dict):
                raise ServiceError(400, "invalid_capability_result", "vision.capture result.client_context must be an object.")
            if error is not None and not isinstance(error, str):
                raise ServiceError(400, "invalid_capability_result", "vision.capture result.error must be a string or null.")
            normalized_images = self._normalize_vision_capture_result_images(images)
            normalized_error = error.strip() if isinstance(error, str) and error.strip() else None
            if vision_capture_skip_reason(normalized_error) is not None and normalized_images:
                raise ServiceError(400, "invalid_capability_result", "vision.capture result.error skip code cannot be combined with images.")
            captured_at = result_payload["captured_at"]
            if normalized_images:
                try:
                    from otomekairo.memory.utils import local_datetime
                    captured_at = local_datetime(captured_at).isoformat()
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ServiceError(400, "invalid_capture_time", "A captured image requires its timestamp.") from exc
            elif captured_at is not None:
                raise ServiceError(400, "invalid_capture_time", "A result without an image must have captured_at=null.")
            return {
                "images": normalized_images,
                "captured_at": captured_at,
                "client_context": client_context or {},
                "error": normalized_error,
            }
        if capability_id == "mcp.call_tool":
            return self._normalize_mcp_call_tool_result_payload(result_payload=result_payload)
        payload = dict(result_payload)
        client_context = payload.get("client_context")
        if client_context is not None and not isinstance(client_context, dict):
            raise ServiceError(400, "invalid_capability_result", "result.client_context must be an object.")
        error = payload.get("error")
        if error is not None and not isinstance(error, str):
            raise ServiceError(400, "invalid_capability_result", "result.error must be a string or null.")
        if isinstance(client_context, dict):
            payload["client_context"] = client_context
        if "error" in payload:
            payload["error"] = error.strip() if isinstance(error, str) and error.strip() else None
        return payload

    def _normalize_mcp_call_tool_result_payload(self, *, result_payload: dict[str, Any]) -> dict[str, Any]:
        status = result_payload.get("status")
        mcp_server_id = result_payload.get("mcp_server_id")
        tool_name = result_payload.get("tool_name")
        is_error = result_payload.get("is_error")
        content = result_payload.get("content")
        structured_content = result_payload.get("structured_content")
        client_context = result_payload.get("client_context")
        error = result_payload.get("error")
        if status not in {"completed", "failed"}:
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.status is invalid.")
        if not isinstance(mcp_server_id, str) or not mcp_server_id.strip():
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.mcp_server_id must be a non-empty string.")
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.tool_name must be a non-empty string.")
        if not isinstance(is_error, bool):
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.is_error must be a boolean.")
        if not isinstance(content, list):
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.content must be an array.")
        if structured_content is not None and not isinstance(structured_content, dict):
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.structured_content must be an object or null.")
        if client_context is not None and not isinstance(client_context, dict):
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.client_context must be an object.")
        if error is not None and not isinstance(error, str):
            raise ServiceError(400, "invalid_capability_result", "mcp.call_tool result.error must be a string or null.")
        normalized_client_context = dict(client_context or {})
        normalized_client_context["mcp_content_item_count"] = len(content)
        normalized_client_context["mcp_structured_content_present"] = structured_content is not None
        observed_persons = self._normalize_mcp_observed_persons(
            normalized_client_context.get("observed_persons"),
            mcp_server_id=mcp_server_id.strip(),
        )
        if observed_persons:
            normalized_client_context["observed_persons"] = observed_persons
        elif "observed_persons" in normalized_client_context:
            del normalized_client_context["observed_persons"]
        return {
            "status": status,
            "mcp_server_id": mcp_server_id.strip(),
            "tool_name": tool_name.strip(),
            "is_error": is_error,
            "content": [],
            "structured_content": None,
            "client_context": normalized_client_context,
            "error": error.strip() if isinstance(error, str) and error.strip() else None,
        }

    def _normalize_vision_capture_result_images(self, images: Any) -> list[str]:
        try:
            return self._normalize_visual_observation_images(images, allow_missing=False)
        except ServiceError as exc:
            if exc.error_code != "invalid_images":
                raise
            raise ServiceError(
                400,
                "invalid_capability_result",
                f"vision.capture result.{exc.message}",
            ) from exc

    def _capability_result_log_channel(self, capability_id: str) -> str:
        return "CapabilityResult"

    def _capability_result_accepted_detail(self, *, capability_id: str, result_payload: dict[str, Any]) -> str:
        if capability_id == "vision.capture":
            images = result_payload.get("images")
            image_count = len(images) if isinstance(images, list) else 0
            skip_reason = vision_capture_skip_reason(result_payload.get("error"))
            if skip_reason is not None:
                return f"images={image_count} skipped={skip_reason}"
            return f"images={image_count} error={bool(result_payload.get('error'))}"
        if capability_id == "camera.ptz":
            status = result_payload.get("status")
            operation = result_payload.get("operation")
            amount = result_payload.get("amount")
            return f"status={status} operation={operation} amount={amount} error={bool(result_payload.get('error'))}"
        if capability_id == "mcp.call_tool":
            content = result_payload.get("content")
            content_count = len(content) if isinstance(content, list) else 0
            return (
                f"server={result_payload.get('mcp_server_id')} tool={result_payload.get('tool_name')} "
                f"status={result_payload.get('status')} content_items={content_count} "
                f"error={bool(result_payload.get('error') or result_payload.get('is_error'))}"
            )
        return f"result_keys={len(result_payload)} error={bool(result_payload.get('error'))}"

    def _normalize_mcp_observed_persons(
        self,
        value: Any,
        *,
        mcp_server_id: str,
    ) -> list[dict[str, str]]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ServiceError(
                400,
                "invalid_capability_result",
                "mcp.call_tool result.client_context.observed_persons must be an array.",
            )
        prefix = f"person:mcp:{mcp_server_id}:"
        seen: set[str] = set()
        persons: list[dict[str, str]] = []
        for item in value:
            if not isinstance(item, dict):
                raise ServiceError(
                    400,
                    "invalid_capability_result",
                    "mcp.call_tool result.client_context.observed_persons[] must be an object.",
                )
            extra_keys = set(item) - {"person_ref", "display_name"}
            if extra_keys:
                raise ServiceError(
                    400,
                    "invalid_capability_result",
                    "mcp.call_tool result.client_context.observed_persons[] may only have person_ref and display_name.",
                )
            person_ref = item.get("person_ref")
            display_name = item.get("display_name")
            if (
                not isinstance(person_ref, str)
                or not person_ref.startswith(prefix)
                or person_ref == prefix
            ):
                raise ServiceError(
                    400,
                    "invalid_capability_result",
                    "mcp.call_tool result.client_context.observed_persons[].person_ref is invalid.",
                )
            if not isinstance(display_name, str) or not display_name.strip():
                raise ServiceError(
                    400,
                    "invalid_capability_result",
                    "mcp.call_tool result.client_context.observed_persons[].display_name must be a non-empty string.",
                )
            external_id = person_ref.removeprefix(prefix)
            resolved = self.store.resolve_or_create_external_person(
                source_kind="mcp",
                source_namespace=mcp_server_id,
                external_id=external_id,
                display_name=display_name.strip(),
            )
            resolved_ref = resolved["person_ref"]
            if resolved_ref in seen:
                continue
            seen.add(resolved_ref)
            persons.append(
                {
                    "person_ref": resolved_ref,
                    "display_name": resolved["display_name"],
                }
            )
        return persons

    def _capability_result_context_hook_name(self, capability_id: str) -> str | None:
        hook_name = self._capability_state_policy(capability_id).get("result_context_hook")
        if isinstance(hook_name, str) and hook_name.strip():
            return hook_name.strip()
        return None

    def _capability_followup_hint_hook_name(self, capability_id: str) -> str | None:
        hook_name = self._capability_state_policy(capability_id).get("followup_hint_hook")
        if isinstance(hook_name, str) and hook_name.strip():
            return hook_name.strip()
        return None

    def _capability_result_capability_id(self, capability_response: dict[str, Any]) -> str:
        capability_id = capability_response.get("capability_id")
        if isinstance(capability_id, str) and capability_id.strip():
            return capability_id.strip()
        request_record = capability_response.get("request_record")
        if isinstance(request_record, dict):
            capability_id = request_record.get("capability_id")
            if isinstance(capability_id, str) and capability_id.strip():
                return capability_id.strip()
        return "unknown_capability"

    def _capability_result_payload_image_count(self, capability_response: dict[str, Any]) -> int | None:
        images = capability_response.get("images")
        if not isinstance(images, list):
            return None
        return len(images)
