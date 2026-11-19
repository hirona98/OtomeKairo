from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from otomekairo.defaults import DEFAULT_PICO_SENSOR_SOURCE_ID
from otomekairo.observations.models import MAX_SENSOR_OBSERVATIONS, ObservationError


def exact_fields(value: Any, fields: set[str], code: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ObservationError(code, "Object fields do not match the contract.")
    return value


def nonempty(value: Any, code: str, prefix: str = "") -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ObservationError(code, "A non-empty, trimmed string is required.")
    if prefix and (not value.startswith(prefix) or value == prefix):
        raise ObservationError(code, "Reference prefix is invalid.")
    return value


def positive_integer(value: Any, code: str) -> None:
    if type(value) is not int or value <= 0:
        raise ObservationError(code, "A positive integer is required.")


def validate_environment_config(value: Any, *, camera_sources: dict[str, Any]) -> dict[str, Any]:
    code = "invalid_environment_config"
    config = exact_fields(value, {"image_max_age_seconds", "places", "sensor_sources"}, code)
    positive_integer(config["image_max_age_seconds"], code)
    if not isinstance(config["places"], list) or not isinstance(config["sensor_sources"], list):
        raise ObservationError(code, "Places and sensor sources must be arrays.")
    places: set[str] = set()
    for raw in config["places"]:
        place = exact_fields(raw, {"place_ref", "display_name"}, code)
        ref = nonempty(place["place_ref"], code, "place:")
        nonempty(place["display_name"], code)
        if ref in places:
            raise ObservationError(code, "Place references must be unique.")
        places.add(ref)
    sources: set[str] = set()
    enabled_channels = 0
    for raw in config["sensor_sources"]:
        source_fields = {"sensor_source_id", "display_name", "producer_client_id", "enabled",
                         "place_ref", "source_owner", "max_age_seconds", "channels"}
        if isinstance(raw, dict) and "watcher" in raw:
            source_fields.add("watcher")
        source = exact_fields(raw, source_fields, code)
        ref = nonempty(source["sensor_source_id"], code, "sensor_source:")
        if ref == DEFAULT_PICO_SENSOR_SOURCE_ID and "watcher" not in source:
            raise ObservationError("invalid_sensor_watcher", "The sensor source requires its watcher settings.")
        if ref in sources:
            raise ObservationError(code, "Sensor source IDs must be unique.")
        sources.add(ref)
        nonempty(source["display_name"], code)
        nonempty(source["producer_client_id"], code)
        if type(source["enabled"]) is not bool or not isinstance(source["source_owner"], str) or source["source_owner"] not in {"self", "user_environment"}:
            raise ObservationError(code, "Enabled or source owner is invalid.")
        if source["place_ref"] is not None:
            if nonempty(source["place_ref"], code, "place:") not in places:
                raise ObservationError(code, "Sensor place does not exist.")
        positive_integer(source["max_age_seconds"], code)
        if not isinstance(source["channels"], list) or not source["channels"]:
            raise ObservationError(code, "Sensor channels must be a non-empty array.")
        channels: set[str] = set()
        for raw_channel in source["channels"]:
            channel_fields = {"channel_id", "display_name", "kind", "value_type", "unit"}
            if isinstance(raw_channel, dict) and "enabled" in raw_channel:
                channel_fields.add("enabled")
            channel = exact_fields(raw_channel, channel_fields, code)
            channel_id = nonempty(channel["channel_id"], code)
            nonempty(channel["display_name"], code)
            if channel_id in channels:
                raise ObservationError(code, "Channel IDs must be unique within a source.")
            channels.add(channel_id)
            enabled = channel.get("enabled", True)
            if type(enabled) is not bool:
                raise ObservationError(code, "Channel enabled must be a boolean.")
            if source["enabled"] and enabled:
                enabled_channels += 1
            if channel["kind"] == "measurement":
                if channel["value_type"] == "number":
                    nonempty(channel["unit"], code)
                elif channel["value_type"] != "boolean" or channel["unit"] is not None:
                    raise ObservationError(code, "Measurement type and unit do not match.")
            elif channel["kind"] != "event" or channel["value_type"] is not None or channel["unit"] is not None:
                raise ObservationError(code, "Event channel contract is invalid.")
        if "watcher" in source:
            validate_sensor_watcher(source["watcher"], source["channels"])
    if enabled_channels > MAX_SENSOR_OBSERVATIONS:
        raise ObservationError(code, "Enabled sensor channels exceed the snapshot limit.")
    for camera in camera_sources.values():
        if camera["place_ref"] is not None and camera["place_ref"] not in places:
            raise ObservationError("environment_place_in_use", "A camera references a removed place.", 409)
    return deepcopy(config)


def validate_sensor_watcher(value: Any, channels: list[dict[str, Any]]) -> None:
    code = "invalid_sensor_watcher"
    watcher = exact_fields(value, {"poll_interval_seconds", "channels"}, code)
    finite_number(watcher["poll_interval_seconds"], code, minimum=0, strict=True)
    numeric = {c["channel_id"] for c in channels if c["kind"] == "measurement" and c["value_type"] == "number"}
    if not numeric:
        raise ObservationError(code, "A sensor watcher requires numeric channels.")
    thresholds = exact_fields(watcher["channels"], numeric, code)
    for raw in thresholds.values():
        exact_fields(raw, {"enabled", "comparison_interval_seconds", "steady_delta", "rapid_delta"}, code)
        if type(raw["enabled"]) is not bool:
            raise ObservationError(code, "Channel wake enabled must be a boolean.")
        finite_number(raw["comparison_interval_seconds"], code, minimum=0, strict=True)
        if raw["comparison_interval_seconds"] < watcher["poll_interval_seconds"]:
            raise ObservationError(code, "Comparison interval must cover the polling interval.")
        finite_number(raw["steady_delta"], code, minimum=0)
        finite_number(raw["rapid_delta"], code, minimum=0, strict=True)
        if raw["steady_delta"] >= raw["rapid_delta"]:
            raise ObservationError(code, "Steady delta must be less than rapid delta.")


def finite_number(value: Any, code: str, *, minimum: float, strict: bool = False) -> None:
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and (value > minimum if strict else value >= minimum)
    except OverflowError:
        valid = False
    if not valid:
        raise ObservationError(code, "A finite number in the allowed range is required.")


def validate_illuminance_policy(value: Any) -> None:
    code = "invalid_wake_policy_illuminance"
    exact_fields(value, {"sensor_source_id", "channel_id", "dark_interval_seconds", "dark_lux", "bright_lux"}, code)
    nonempty(value["sensor_source_id"], code, "sensor_source:")
    nonempty(value["channel_id"], code)
    positive_integer(value["dark_interval_seconds"], code)
    finite_number(value["dark_lux"], code, minimum=0)
    finite_number(value["bright_lux"], code, minimum=0)
    if value["dark_lux"] >= value["bright_lux"]:
        raise ObservationError(code, "Dark illuminance must be less than bright illuminance.")


def validate_illuminance_source(policy: Any, environment: dict[str, Any]) -> None:
    if policy is None:
        return
    source = next((s for s in environment["sensor_sources"] if s["sensor_source_id"] == policy["sensor_source_id"]), None)
    channel = next((c for c in source["channels"] if c["channel_id"] == policy["channel_id"]), None) if source else None
    if channel is None or (channel["kind"], channel["value_type"], channel["unit"]) != ("measurement", "number", "lux"):
        raise ObservationError("invalid_wake_policy_illuminance", "An explicitly registered numeric lux channel is required.")
