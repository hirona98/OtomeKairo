from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .protocol import CHANNELS


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ChangeThreshold:
    steady_delta: float
    rapid_delta: float
    comparison_interval_seconds: float


@dataclass(frozen=True)
class ChangeDetection:
    poll_interval_seconds: float
    channels: dict[str, ChangeThreshold]


@dataclass(frozen=True)
class SensorWake:
    enabled: bool
    comparison_interval_seconds: float

    @property
    def request_timeout_seconds(self) -> float:
        return self.comparison_interval_seconds * 1.5


@dataclass(frozen=True)
class Config:
    base_url: str
    config_db_path: Path
    tls_verify: bool
    request_timeout_seconds: float
    client_id: str
    sensor_source_id: str
    serial_port: str
    serial_timeout_seconds: float

    def read_access_token(self) -> str:
        try:
            with sqlite3.connect(self.config_db_path.as_uri() + "?mode=ro", uri=True) as connection:
                row = connection.execute("SELECT console_access_token FROM server_identity WHERE id=1").fetchone()
        except sqlite3.Error as exc:
            raise ConfigError("could not read server token from config_db_path") from exc
        if row is None or not isinstance(row[0], str) or not row[0].strip():
            raise ConfigError("server token is missing from config_db_path")
        return row[0]


def _keys(value, expected: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) != expected:
        raise ConfigError(f"{label} must contain exactly: {', '.join(sorted(expected))}")
    return value


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string")
    return value.strip()


def _positive(value, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{label} must be a finite positive number")
    return float(value)


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("could not read connector JSON config") from exc
    _keys(raw, {"server", "connector"}, "config")
    server = _keys(raw["server"], {"base_url", "config_db_path", "tls_verify", "request_timeout_seconds"}, "server")
    connector = _keys(raw["connector"], {"client_id", "sensor_source_id", "serial_port",
                                       "serial_timeout_seconds"}, "connector")
    base_url = _text(server["base_url"], "base_url")
    parsed = urlparse(base_url)
    if (parsed.scheme != "https" or not parsed.netloc or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ConfigError("base_url must be an HTTPS origin without credentials")
    if type(server["tls_verify"]) is not bool:
        raise ConfigError("tls_verify must be a boolean")
    source_id = _text(connector["sensor_source_id"], "sensor_source_id")
    if not source_id.startswith("sensor_source:") or source_id == "sensor_source:":
        raise ConfigError("sensor_source_id must start with sensor_source:")
    serial_port = _text(connector["serial_port"], "serial_port")
    if not Path(serial_port).is_absolute():
        raise ConfigError("serial_port must be an explicit absolute device path")
    db_path = Path(_text(server["config_db_path"], "config_db_path")).expanduser()
    if not db_path.is_absolute():
        db_path = path.resolve().parent / db_path
    return Config(base_url.rstrip("/"), db_path.resolve(), server["tls_verify"],
                  _positive(server["request_timeout_seconds"], "request_timeout_seconds"),
                  _text(connector["client_id"], "client_id"), source_id, serial_port,
                  _positive(connector["serial_timeout_seconds"], "serial_timeout_seconds"))


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool
    poll_interval_seconds: float
    change_detection: ChangeDetection
    channel_wakes: dict[str, SensorWake]


def parse_runtime_config(source: dict, config: Config) -> RuntimeConfig:
    expected = {channel: ("measurement", "number", unit) for channel, (_, unit) in CHANNELS.items()}
    actual = {item["channel_id"]: (item["kind"], item["value_type"], item["unit"]) for item in source["channels"]}
    if (source["sensor_source_id"] != config.sensor_source_id or source["producer_client_id"] != config.client_id
            or actual != expected or len(source["channels"]) != len(expected) or type(source["enabled"]) is not bool):
        raise ConfigError("registered source, producer or sensor channels do not match the Pico protocol")
    enabled_channels = {item["channel_id"]: item.get("enabled", True) for item in source["channels"]}
    if any(type(enabled) is not bool for enabled in enabled_channels.values()):
        raise ConfigError("channel measurement enabled must be a boolean")
    watcher = _keys(source["watcher"], {"poll_interval_seconds", "channels"}, "watcher")
    poll = _positive(watcher["poll_interval_seconds"], "poll_interval_seconds")
    thresholds = _keys(watcher["channels"], set(CHANNELS), "watcher.channels")
    channel_thresholds = {}
    channel_wakes = {}
    for channel, values in thresholds.items():
        _keys(values, {"enabled", "comparison_interval_seconds", "steady_delta", "rapid_delta"}, f"watcher.channels.{channel}")
        if type(values["enabled"]) is not bool:
            raise ConfigError("channel enabled must be a boolean")
        comparison = _positive(values["comparison_interval_seconds"], "comparison_interval_seconds")
        if comparison < poll:
            raise ConfigError("comparison_interval_seconds must cover poll_interval_seconds")
        steady = values["steady_delta"]
        if type(steady) not in (int, float) or not math.isfinite(steady) or steady < 0:
            raise ConfigError("steady_delta must be a finite nonnegative number")
        rapid = _positive(values["rapid_delta"], "rapid_delta")
        if steady >= rapid:
            raise ConfigError("steady_delta must be less than rapid_delta")
        if enabled_channels[channel]:
            channel_thresholds[channel] = ChangeThreshold(steady, rapid, comparison)
            channel_wakes[channel] = SensorWake(values["enabled"], comparison)
    return RuntimeConfig(source["enabled"], poll, ChangeDetection(poll, channel_thresholds), channel_wakes)
