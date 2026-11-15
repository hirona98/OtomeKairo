from __future__ import annotations

from concurrent.futures import Future
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sys

import pytest

CONNECTOR = Path(__file__).resolve().parents[1] / "connectors" / "pico_environment"
sys.path.insert(0, str(CONNECTOR / "src"))

from otomekairo_pico_environment_connector import app, notifications
from otomekairo_pico_environment_connector.changes import ChangeTracker
from otomekairo_pico_environment_connector.config import ConfigError, load_config, parse_runtime_config
from otomekairo.observations import EnvironmentRuntime, MediaBundle, ObservationSnapshot
from otomekairo.observations.context import ObservationContext
from otomekairo.service.input.wake_reference import ServiceInputWakeReferenceMixin
from otomekairo.store.file_store import FileStore


@pytest.fixture
def config():
    return load_config(CONNECTOR / "config.example.json")


@pytest.fixture
def pico_runtime(config):
    source = {"sensor_source_id": config.sensor_source_id, "producer_client_id": config.client_id,
              "enabled": True, "watcher": json.loads((CONNECTOR / "watcher.example.json").read_text()),
              "channels": [{"channel_id": channel, "kind": "measurement", "value_type": "number", "unit": unit}
                           for channel, unit in {"temperature": "degC", "humidity": "%", "illuminance": "lux", "co2": "ppm"}.items()]}
    # Exercise classification boundaries with a uniform ten-second window.
    for settings in source["watcher"]["channels"].values():
        settings["comparison_interval_seconds"] = 10
    return parse_runtime_config(source, config)


def sample(value=24.0, *, channel="temperature"):
    unit = {"temperature": "degC", "humidity": "%", "illuminance": "lux", "co2": "ppm"}[channel]
    return {"channel_id": channel, "status": "succeeded", "error_code": None,
            "payload": {"kind": "measurement", "value": value, "unit": unit}}


def annotate(tracker, value, now):
    result = sample(value)
    tracker.annotate([result], now=now)
    return result["payload"]["change"]


def test_stable_then_rapid_change_uses_configured_comparison_window(config, pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    assert annotate(tracker, 24.0, 0)["pattern"] == "initial"
    for now in range(10, 601, 10):
        assert annotate(tracker, 24.0, now)["pattern"] == "steady"
    change = annotate(tracker, 24.6, 610)
    assert change["pattern"] == "rapid_change"
    assert change["previous_value"] == 24.0
    assert change["delta"] == pytest.approx(0.6)
    assert change["elapsed_seconds"] == 10
    assert len(tracker.history["temperature"]) == 2


@pytest.mark.parametrize("value,expected", [(24.0, "steady"), (24.05, "steady"), (24.1, "steady"), (24.3, "changing"),
                                           (24.5, "rapid_change"), (23.5, "rapid_change")])
def test_numeric_pattern_thresholds_and_direction(config, value, expected, pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    annotate(tracker, 24.0, 0)
    assert annotate(tracker, value, 10)["pattern"] == expected


def test_measurement_failure_and_long_gap_restart_comparison(config, pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    annotate(tracker, 24.0, 0)
    assert annotate(tracker, 30.0, 41)["pattern"] == "initial"
    tracker.annotate([{"channel_id": "temperature", "status": "failed", "payload": None,
                       "error_code": "acquisition_failed"}], now=40)
    assert annotate(tracker, 10.0, 50)["pattern"] == "initial"
    tracker.reset()
    assert annotate(tracker, 30.0, 60)["pattern"] == "initial"


def test_change_metadata_survives_sensor_runtime_and_reaches_llm(config, tmp_path, pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    annotate(tracker, 24.0, 0)
    reading = sample(24.6)
    tracker.annotate([reading], now=10)
    now = datetime.now().astimezone().isoformat()
    definition = {"image_max_age_seconds": 300, "places": [], "sensor_sources": [{
        "sensor_source_id": config.sensor_source_id, "display_name": "Pico", "producer_client_id": config.client_id,
        "enabled": True, "place_ref": None, "source_owner": "self", "max_age_seconds": 120,
        "channels": [{"channel_id": "temperature", "display_name": "室温", "kind": "measurement",
                      "value_type": "number", "unit": "degC"}]}]}
    runtime = EnvironmentRuntime(definition, resolve_ids=FileStore(tmp_path).resolve_observation_ids)
    runtime.submit({"client_id": config.client_id, "sensor_source_id": config.sensor_source_id,
                    "samples": [{**reading, "sample_id": "4c9db777-14a2-4376-b019-4b14f3055d14", "occurred_at": now}]},
                   received_at=now)
    observations, reports = runtime.snapshot(now)
    context = ObservationContext(ObservationSnapshot("snapshot:test", now, "memory_set:test",
                                                     observations, (), reports, MediaBundle()))
    assert context.to_prompt_payload()["surroundings"]["observations"][0]["payload"]["change"] == reading["payload"]["change"]


class ManualExecutor:
    def __init__(self, **kwargs):
        self.jobs = []

    def submit(self, send, event, wake):
        future = Future()
        self.jobs.append((lambda event: send(event, wake), event, future))
        return future

    def finish(self, index):
        send, event, future = self.jobs[index]
        send(event)
        future.set_result(None)

    def shutdown(self, **kwargs):
        for index, (_, _, future) in enumerate(self.jobs):
            if not future.done():
                self.finish(index)


def report(pattern="rapid_change", delta=0.6):
    reading = sample()
    reading.update(sample_id="4c9db777-14a2-4376-b019-4b14f3055d14", occurred_at="2026-11-14T10:00:00+09:00")
    reading["payload"]["change"] = {"pattern": pattern, "previous_value": 24.0 - delta,
                                     "delta": delta, "elapsed_seconds": 10}
    return {"client_id": "pico-environment-main", "sensor_source_id": "sensor_source:pico_environment", "samples": [reading]}


def test_wake_is_bounded_deduplicated_and_keeps_triggering_value(config, monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    sent = []
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: sent.append(event))
    original = report()
    notifier.observe(original)
    assert len(notifier.executor.jobs) == 1
    original["samples"][0]["payload"]["value"] = 999
    notifier.observe(report())  # Same rapid-rise episode.
    assert notifier.pending is None
    notifier.observe(report("steady", 0))
    notifier.observe(report(delta=-0.6))  # New episode while wake is executing.
    assert len(notifier.executor.jobs) == 1
    assert notifier.pending["samples"]["temperature"]["payload"]["change"]["delta"] == -0.6
    notifier.executor.finish(0)
    notifier.flush()
    assert len(notifier.executor.jobs) == 2
    notifier.close()
    assert len(sent) == 2
    assert sent[0]["samples"][0]["payload"]["value"] == 24.0


def test_disabled_source_discards_pending_wake(config, monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: None)
    notifier.observe(report())
    notifier.observe(report("steady", 0))
    notifier.observe(report(delta=-0.6))
    assert notifier.pending is not None
    notifier.observe(None)
    assert notifier.pending is None
    notifier.close()


def test_wake_can_be_disabled_without_disabling_measurements(config, monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    notifier = notifications.SensorNotifier({**pico_runtime.channel_wakes, "temperature": replace(pico_runtime.channel_wakes["temperature"], enabled=False)},
                                                lambda event, _: pytest.fail("wake was sent"))
    notifier.observe(report())
    assert notifier.pending is None and not notifier.executor.jobs
    notifier.close()


@pytest.mark.parametrize("pattern", ["initial", "steady", "changing"])
def test_other_patterns_do_not_start_wake(config, monkeypatch, pattern, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: pytest.fail("wake was sent"))
    notifier.observe(report(pattern, 0))
    assert notifier.pending is None and not notifier.executor.jobs
    notifier.close()


@pytest.mark.parametrize("channel", ["temperature", "humidity", "illuminance", "co2"])
def test_all_channels_start_wake(channel, monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    sent = []
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: sent.append(event))
    payload = report()
    payload["samples"][0]["channel_id"] = channel
    notifier.observe(payload)
    notifier.close()
    assert sent[0]["samples"][0]["channel_id"] == channel


def test_pending_batch_retains_each_channel_and_merges_simultaneous_changes(monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    sent = []
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: sent.append(event))
    simultaneous = report()
    humidity = deepcopy(simultaneous["samples"][0])
    humidity["channel_id"] = "humidity"
    simultaneous["samples"].append(humidity)
    notifier.observe(simultaneous)
    assert len(notifier.executor.jobs) == 1
    notifier.observe(report(delta=-0.6))
    co2 = report()
    co2["samples"][0]["channel_id"] = "co2"
    notifier.observe(co2)
    assert set(notifier.pending["samples"]) == {"temperature", "co2"}
    notifier.executor.finish(0)
    notifier.observe(report("steady", 0))
    notifier.close()
    assert {s["channel_id"] for s in sent[0]["samples"]} == {"temperature", "humidity"}
    assert {s["channel_id"] for s in sent[1]["samples"]} == {"temperature", "co2"}


def test_runtime_update_discards_old_pending_and_restarts_episode(monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, "ThreadPoolExecutor", ManualExecutor)
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, _: None)
    notifier.observe(report())
    notifier.observe(report(delta=-0.6))
    notifier.configure({**pico_runtime.channel_wakes, "temperature": replace(pico_runtime.channel_wakes["temperature"], enabled=False)}, reset_channels=set())
    assert notifier.pending is None and not notifier.rapid_directions
    notifier.close()


def test_sensor_wake_uses_existing_reference_route_and_accepts_noop(config, pico_runtime):
    event = {"client_id": config.client_id, "sensor_source_id": config.sensor_source_id, "samples": report()["samples"]}
    seen = []

    class Api:
        def request(self, method, path, payload, **kwargs):
            assert method == "POST" and path == "/api/wake"
            assert "message" not in payload and "interaction_context" not in payload
            reference = payload["reference"]
            seen.append(Path(reference["uri"]))
            resolution = ServiceInputWakeReferenceMixin()._resolve_wake_reference(
                reference_payload=reference, resolved_at="2026-11-14T10:00:01+09:00")
            assert resolution.content_kind == "text"
            assert json.loads(resolution.text) == event
            assert kwargs["timeout_seconds"] == pico_runtime.channel_wakes["temperature"].request_timeout_seconds
            return {"result_kind": "noop"}

    app.notify_sensor_changes(config, Api(), event, timeout_seconds=pico_runtime.channel_wakes["temperature"].request_timeout_seconds)
    assert len(seen) == 1 and not seen[0].exists()


def test_failed_wake_is_logged_once_and_reference_is_removed(config, caplog, pico_runtime):
    paths = []

    class Api:
        def request(self, method, path, payload, **kwargs):
            paths.append(Path(payload["reference"]["uri"]))
            raise app.ApiError("private error body", retryable=True)

    app.notify_sensor_changes(config, Api(), report(), timeout_seconds=pico_runtime.channel_wakes["temperature"].request_timeout_seconds)
    assert len(paths) == 1 and not paths[0].exists()
    assert "Sensor wake failed" in caplog.text and "private error body" not in caplog.text


@pytest.mark.parametrize("mutate", [
    lambda raw: raw["watcher"]["channels"]["temperature"].update(steady_delta=0.5),
    lambda raw: raw["watcher"]["channels"].pop("humidity"),
    lambda raw: raw["watcher"]["channels"]["temperature"].update(enabled="true"),
    lambda raw: raw["watcher"]["channels"]["temperature"].update(min_wake_interval_seconds=120),
    lambda raw: raw["watcher"]["channels"]["temperature"].update(comparison_interval_seconds=1),
])
def test_change_and_wake_config_is_explicit_and_validated(config, mutate):
    source = {"sensor_source_id": config.sensor_source_id, "producer_client_id": config.client_id,
              "enabled": True, "watcher": json.loads((CONNECTOR / "watcher.example.json").read_text()),
              "channels": [{"channel_id": channel, "kind": "measurement", "value_type": "number", "unit": unit}
                           for channel, unit in {"temperature": "degC", "humidity": "%", "illuminance": "lux", "co2": "ppm"}.items()]}
    mutate(source)
    with pytest.raises(ConfigError):
        parse_runtime_config(source, config)


def test_each_sensor_uses_its_own_comparison_time(pico_runtime):
    windows = {'temperature': 30, 'humidity': 20, 'illuminance': 10, 'co2': 10}
    changes = replace(pico_runtime.change_detection, channels={
        key: replace(value, comparison_interval_seconds=windows[key])
        for key, value in pico_runtime.change_detection.channels.items()})
    tracker = ChangeTracker(changes)
    for now in (0, 10, 20, 30):
        samples = [sample(now * factor, channel=key) for key, factor in
                   {'temperature': 0.02, 'humidity': 0.3, 'illuminance': 20, 'co2': 40}.items()]
        tracker.annotate(samples, now=now)
        for reading in samples:
            key = reading['channel_id']
            change = reading['payload']['change']
            if now < windows[key]:
                assert change['pattern'] == 'initial'
            else:
                assert change['pattern'] == 'rapid_change'
                assert change['elapsed_seconds'] == windows[key]


def test_five_minute_window_detects_accumulated_change_and_stays_bounded(pico_runtime):
    changes = replace(pico_runtime.change_detection, channels={
        **pico_runtime.change_detection.channels,
        'temperature': replace(pico_runtime.change_detection.channels['temperature'], comparison_interval_seconds=300)})
    tracker = ChangeTracker(changes)
    for now in range(0, 601, 10):
        change = annotate(tracker, 20 + now * 0.002, now)
        if now < 300:
            assert change['pattern'] == 'initial'
        else:
            assert change['pattern'] == 'rapid_change'
            assert change['previous_value'] == pytest.approx(20 + (now - 300) * 0.002)
            assert change['elapsed_seconds'] == 300
        assert len(tracker.history['temperature']) <= 31


def test_irregular_samples_report_actual_time_and_do_not_use_shorter_window(pico_runtime):
    changes = replace(pico_runtime.change_detection, channels={
        **pico_runtime.change_detection.channels,
        'temperature': replace(pico_runtime.change_detection.channels['temperature'], comparison_interval_seconds=20)})
    tracker = ChangeTracker(changes)
    assert annotate(tracker, 20, 0)['pattern'] == 'initial'
    assert annotate(tracker, 20.1, 9)['pattern'] == 'initial'
    change = annotate(tracker, 21, 21)
    assert change['previous_value'] == 20 and change['elapsed_seconds'] == 21
    change = annotate(tracker, 21.1, 31)
    assert change['previous_value'] == 20.1 and change['elapsed_seconds'] == 22
    assert annotate(tracker, 30, 100)['pattern'] == 'initial'
    assert annotate(tracker, 30, 100)['pattern'] == 'initial'
    assert annotate(tracker, 30, 99)['pattern'] == 'initial'


def test_editing_one_comparison_window_preserves_other_sensor_history(pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    tracker.annotate([sample(channel='temperature'), sample(100, channel='illuminance')], now=0)
    updated = replace(pico_runtime.change_detection, channels={
        **pico_runtime.change_detection.channels,
        'temperature': replace(pico_runtime.change_detection.channels['temperature'], comparison_interval_seconds=300)})
    assert tracker.configure(updated) == {'temperature'}
    readings = [sample(channel='temperature'), sample(200, channel='illuminance')]
    tracker.annotate(readings, now=10)
    assert readings[0]['payload']['change']['pattern'] == 'initial'
    assert readings[1]['payload']['change']['pattern'] == 'rapid_change'


def test_new_rapid_episode_wakes_immediately_after_previous_wake_finishes(monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, 'ThreadPoolExecutor', ManualExecutor)
    sent = []
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, timeout: sent.append((event, timeout)))
    notifier.observe(report())
    notifier.executor.finish(0)
    notifier.observe(report(delta=-0.6))
    assert len(notifier.executor.jobs) == 2
    notifier.executor.finish(1)
    assert len(sent) == 2
    assert all(timeout == 15 for _, timeout in sent)
    notifier.close()


def test_wake_timeout_is_one_and_half_times_longest_comparison_in_batch(monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, 'ThreadPoolExecutor', ManualExecutor)
    settings = {**pico_runtime.channel_wakes,
                'temperature': replace(pico_runtime.channel_wakes['temperature'], comparison_interval_seconds=20),
                'co2': replace(pico_runtime.channel_wakes['co2'], comparison_interval_seconds=300)}
    payload = report()
    co2 = deepcopy(payload['samples'][0])
    co2['channel_id'] = 'co2'
    payload['samples'].append(co2)
    sent = []
    notifier = notifications.SensorNotifier(settings, lambda event, timeout: sent.append((event, timeout)))
    notifier.observe(payload)
    notifier.close()
    assert len(sent) == 1 and sent[0][1] == 450


def test_disabling_one_sensor_keeps_other_pending_measurements(monkeypatch, pico_runtime):
    monkeypatch.setattr(notifications, 'ThreadPoolExecutor', ManualExecutor)
    notifier = notifications.SensorNotifier(pico_runtime.channel_wakes, lambda event, timeout: None)
    first = report()
    second = deepcopy(first['samples'][0])
    second['channel_id'] = 'co2'
    first['samples'].append(second)
    notifier.observe(first)
    next_report = deepcopy(first)
    for reading in next_report['samples']:
        reading['payload']['change']['delta'] = -0.6
    notifier.observe(next_report)
    updated = {**pico_runtime.channel_wakes,
               'temperature': replace(pico_runtime.channel_wakes['temperature'], enabled=False)}
    notifier.configure(updated, reset_channels=set())
    assert set(notifier.pending['samples']) == {'co2'}
    notifier.close()


def test_small_acquisition_jitter_uses_nearest_sample_instead_of_doubling_period(pico_runtime):
    tracker = ChangeTracker(pico_runtime.change_detection)
    assert annotate(tracker, 20, 0)['pattern'] == 'initial'
    assert annotate(tracker, 20.1, 10.02)['previous_value'] == 20
    change = annotate(tracker, 20.2, 20.01)
    assert change['previous_value'] == 20.1
    assert change['elapsed_seconds'] == pytest.approx(9.99)
