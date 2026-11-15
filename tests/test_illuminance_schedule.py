from copy import deepcopy
from datetime import datetime, timedelta
import uuid
from unittest.mock import patch

import pytest

from otomekairo.observations import ObservationError, validate_environment_config
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.common import ServiceError

START = '2026-11-15T10:00:00+09:00'


def at(seconds):
    return (datetime.fromisoformat(START) + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def setup(tmp_path):
    with patch.object(OtomeKairoService, '_now_iso', return_value=START):
        service = OtomeKairoService(root_dir=tmp_path)
    token = service.acquire_console_access_token()['console_access_token']
    environment = {'image_max_age_seconds': 300, 'places': [], 'sensor_sources': [{
        'sensor_source_id': 'sensor_source:room', 'display_name': '室内', 'producer_client_id': 'pico',
        'enabled': True, 'place_ref': None, 'source_owner': 'self', 'max_age_seconds': 120,
        'channels': [{'channel_id': 'illuminance', 'display_name': '照度', 'kind': 'measurement',
                      'value_type': 'number', 'unit': 'lux'}],
        'watcher': {'poll_interval_seconds': 10,
                    'channels': {'illuminance': {'enabled': True, 'comparison_interval_seconds': 10,
                      'steady_delta': 10, 'rapid_delta': 100,
                      'min_wake_interval_seconds': 120, 'request_timeout_seconds': 120}}}}]}
    service.replace_environment_editor_state(token, environment)
    policy = {'mode': 'interval', 'interval_seconds': 300, 'illuminance': {
        'sensor_source_id': 'sensor_source:room', 'channel_id': 'illuminance',
        'dark_interval_seconds': 1800, 'dark_lux': 10, 'bright_lux': 30}}
    with patch.object(service, '_now_iso', return_value=START):
        service.patch_current(token, {'wake_policy': policy})
    return service, token, environment, policy


def measure(setup, lux, seconds=0, *, failed=False):
    service, token, _, _ = setup
    sample = {'sample_id': str(uuid.uuid4()), 'channel_id': 'illuminance', 'occurred_at': at(seconds),
              'status': 'failed' if failed else 'succeeded', 'error_code': 'acquisition_failed' if failed else None,
              'payload': None if failed else {'kind': 'measurement', 'value': lux, 'unit': 'lux'}}
    with patch.object(service, '_now_iso', return_value=at(seconds)):
        service.submit_sensor_observations(token, {'client_id': 'pico', 'sensor_source_id': 'sensor_source:room',
                                                  'samples': [sample]})


def interval(setup, seconds=0):
    service = setup[0]
    return service._periodic_thinking_interval(state=service.store.read_state(), current_time=at(seconds))


def test_initial_bright_hysteresis_and_both_boundaries(setup):
    assert interval(setup)['light_state'] == 'bright'
    assert interval(setup)['interval_seconds'] is None
    measure(setup, 20)
    assert interval(setup)['interval_seconds'] == 300
    measure(setup, 10, 10)
    assert interval(setup, 10)['interval_seconds'] == 1800
    measure(setup, 20, 20)
    assert interval(setup, 20)['light_state'] == 'dark'
    measure(setup, 30, 30)
    assert interval(setup, 30)['interval_seconds'] == 300
    measure(setup, 20, 40)
    assert interval(setup, 40)['light_state'] == 'bright'


def test_transition_between_scheduler_checks_is_retained(setup):
    measure(setup, 5, 0)
    measure(setup, 20, 1)
    assert interval(setup, 2)['light_state'] == 'dark'
    measure(setup, 50, 3)
    measure(setup, 20, 4)
    assert interval(setup, 5)['light_state'] == 'bright'


def test_unavailable_illuminance_holds_schedule_and_preserves_state(setup):
    service = setup[0]
    measure(setup, 5)
    assert interval(setup, 120)['interval_seconds'] is None
    measure(setup, None, 130, failed=True)
    assert 'failed' in interval(setup, 130)['reason_summary']
    state = service.store.read_state()
    assert service._wake_is_due(state=state, current_time=at(1801))['should_skip']
    assert service._background_thinking_delay_seconds(state=state, current_time=at(1801)) > 0
    measure(setup, 20, 1802)
    assert interval(setup, 1802)['light_state'] == 'dark'
    assert service._wake_is_due(state=service.store.read_state(), current_time=at(1802))['should_skip'] is False


def test_change_recalculates_due_from_original_start(setup):
    service = setup[0]
    measure(setup, 5, 400)
    assert service._wake_is_due(state=service.store.read_state(), current_time=at(400))['should_skip']
    measure(setup, 30, 401)
    assert not service._wake_is_due(state=service.store.read_state(), current_time=at(401))['should_skip']
    assert service._background_thinking_delay_seconds(state=service.store.read_state(), current_time=at(401)) == 0


def test_runtime_reset_starts_bright_and_settings_survive_restart(setup):
    service, token, _, policy = setup
    measure(setup, 5)
    service._clear_pending_intent_candidates()
    measure(setup, 20, 1)
    assert interval(setup, 1)['light_state'] == 'bright'
    with patch.object(OtomeKairoService, '_now_iso', return_value=at(5)):
        restarted = OtomeKairoService(root_dir=service.store.root_dir)
    assert restarted.store.read_state()['wake_policy'] == policy
    result = restarted._periodic_thinking_interval(state=restarted.store.read_state(), current_time=at(5))
    assert result['light_state'] == 'bright' and result['interval_seconds'] is None


@pytest.mark.parametrize('key,value', [('dark_interval_seconds', True), ('dark_interval_seconds', 0),
                                     ('dark_lux', float('nan')), ('bright_lux', 10), ('dark_lux', -1)])
def test_invalid_policy_is_rejected(setup, key, value):
    service, token, _, policy = setup
    policy['illuminance'][key] = value
    with pytest.raises(ServiceError) as caught:
        service.patch_current(token, {'wake_policy': policy})
    assert caught.value.error_code == 'invalid_wake_policy_illuminance'


def test_lux_source_must_be_explicit_and_cannot_be_removed_while_referenced(setup):
    service, token, environment, policy = setup
    policy['illuminance']['channel_id'] = 'temperature'
    with pytest.raises(ServiceError):
        service.patch_current(token, {'wake_policy': policy})
    environment['sensor_sources'] = []
    with pytest.raises(ServiceError):
        service.replace_environment_editor_state(token, environment)
    service.patch_current(token, {'wake_policy': {'mode': 'interval', 'interval_seconds': 300}})
    service.replace_environment_editor_state(token, environment)
    assert interval(setup)['interval_seconds'] == 300


@pytest.mark.parametrize('key,value', [('enabled', 'true'), ('comparison_interval_seconds', 1), ('request_timeout_seconds', 0)])
def test_sensor_watcher_validation(setup, key, value):
    environment = deepcopy(setup[2])
    environment['sensor_sources'][0]['watcher']['channels']['illuminance'][key] = value
    with pytest.raises(ObservationError) as caught:
        validate_environment_config(environment, camera_sources={})
    assert caught.value.code == 'invalid_sensor_watcher'


def test_watcher_settings_persist_without_invalidating_current_reading(setup):
    service, token, environment, _ = setup
    measure(setup, 5)
    environment['sensor_sources'][0]['watcher']['channels']['illuminance']['min_wake_interval_seconds'] = 300
    service.replace_environment_editor_state(token, environment)
    assert interval(setup)['interval_seconds'] == 1800
    response = service.get_sensor_runtime_config(token, 'sensor_source:room')
    assert response['sensor_source']['watcher']['channels']['illuminance']['min_wake_interval_seconds'] == 300
    with pytest.raises(ServiceError):
        service.get_sensor_runtime_config('wrong', 'sensor_source:room')
    with pytest.raises(ServiceError) as caught:
        service.get_sensor_runtime_config(token, 'sensor_source:missing')
    assert caught.value.status_code == 404


def test_sensor_runtime_http_route():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from otomekairo.http_server import OtomeKairoHandler
    handler = object.__new__(OtomeKairoHandler)
    handler.path = '/api/config/sensor-sources/sensor_source%3Aroom/runtime-config'
    handler.headers = {'Authorization': 'Bearer fixture-token'}
    call = Mock(return_value={'sensor_source': {}})
    handler.server = SimpleNamespace(service=SimpleNamespace(get_sensor_runtime_config=call))
    handler._write_success = Mock()
    handler._dispatch('GET')
    call.assert_called_once_with('fixture-token', 'sensor_source:room')
    handler._write_success.assert_called_once_with(200, {'sensor_source': {}})


def test_independent_channel_times_survive_config_save_and_runtime_read(setup):
    service, token, environment, _ = setup
    source = environment['sensor_sources'][0]
    source['channels'].append({'channel_id': 'co2', 'display_name': 'CO₂濃度', 'kind': 'measurement',
                               'value_type': 'number', 'unit': 'ppm'})
    source['watcher']['channels']['co2'] = {
        'enabled': False, 'comparison_interval_seconds': 300,
        'steady_delta': 30, 'rapid_delta': 300,
        'min_wake_interval_seconds': 600, 'request_timeout_seconds': 90}
    response = service.replace_environment_editor_state(token, environment)
    assert response == environment
    runtime = service.get_sensor_runtime_config(token, source['sensor_source_id'])['sensor_source']['watcher']
    assert runtime['poll_interval_seconds'] == 10
    assert runtime['channels']['illuminance']['comparison_interval_seconds'] == 10
    assert runtime['channels']['co2']['comparison_interval_seconds'] == 300
    assert runtime['channels']['illuminance']['min_wake_interval_seconds'] == 120
    assert runtime['channels']['co2']['min_wake_interval_seconds'] == 600
    assert runtime['channels']['co2']['enabled'] is False


@pytest.mark.parametrize('key,value', [('comparison_interval_seconds', True), ('comparison_interval_seconds', float('inf')),
                                     ('min_wake_interval_seconds', 0), ('request_timeout_seconds', 0)])
def test_per_channel_time_values_must_be_finite_positive_numbers(setup, key, value):
    service, token, environment, _ = setup
    environment['sensor_sources'][0]['watcher']['channels']['illuminance'][key] = value
    with pytest.raises(ServiceError) as caught:
        service.replace_environment_editor_state(token, environment)
    assert caught.value.error_code == 'invalid_sensor_watcher'


def test_old_shared_timing_fields_are_rejected(setup):
    service, token, environment, _ = setup
    environment['sensor_sources'][0]['watcher']['max_gap_seconds'] = 30
    with pytest.raises(ServiceError) as caught:
        service.replace_environment_editor_state(token, environment)
    assert caught.value.error_code == 'invalid_sensor_watcher'
