import threading
from types import SimpleNamespace

import pytest

from app.optical_station import validate_atto1000_scan_backends
from controllers.lf6_controller import LightFieldLifecycleState, _LF6Worker
from tests.lightfield_sdk_stub import lightfield_test_module
from ui.megasweep_panel import _MegaSweepWorker
from ui.presets_panel import _setup_readiness_issues
from utils.config import ATTO1000_STATION_ID, cfg

BOTH = ('lightfield', 'winspec_ingaas')


@pytest.mark.parametrize('active', [None, 'lightfield', 'winspec_ingaas'])
@pytest.mark.parametrize('requested', [
    ['lightfield', 'winspec_ingaas'], ['winspec_ingaas', 'lightfield'],
    ['', 'lightfield', 'winspec_ingaas', ''], ['winspec_ingaas'], [''], []])
def test_atto1000_accepts_both_detectors_in_one_plan(active, requested):
    validate_atto1000_scan_backends(ATTO1000_STATION_ID, active, requested)


def test_atto1000_still_rejects_other_backends_and_keeps_other_stations():
    for bad in ('pixis_andor_si', 'andor_si'):
        with pytest.raises(ValueError, match='only PIXIS or WinSpec'):
            validate_atto1000_scan_backends(ATTO1000_STATION_ID, 'lightfield', ['lightfield', bad])
    with pytest.raises(ValueError, match='Select PIXIS or InGaAs in Instruments'):
        validate_atto1000_scan_backends(ATTO1000_STATION_ID, 'andor_si', ['lightfield'])
    for station in ('default', 'attodry2100'):
        validate_atto1000_scan_backends(station, 'lightfield', ['lightfield', 'winspec_ingaas', 'pixis_andor_si'])
        validate_atto1000_scan_backends(station, 'andor_si', ['winspec_ingaas'])


def test_atto1000_presets_accept_both_setups_when_both_are_connected(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
    both = SimpleNamespace(backend='lightfield', connected_backends=BOTH, capture_status={})
    assert _setup_readiness_issues(both, [], list(BOTH)) == []
    one = SimpleNamespace(backend='lightfield', connected_backends=('lightfield',), capture_status={})
    issue, = _setup_readiness_issues(one, [], list(BOTH))
    assert 'Connect all requested setups' in issue and 'WinSpec' in issue


def test_atto1000_megasweep_mixed_conditions_pass_the_station_check(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
    controller = SimpleNamespace(backend='lightfield', connected_backends=('lightfield',), is_connected=False)
    worker = SimpleNamespace(_lf6=controller, _smu=None, _stop=threading.Event(), _metadata_run=None)
    params = {'optical_conditions': [{'backend': setup} for setup in BOTH], 'valid_points': [],
              'out_path': SimpleNamespace(mkdir=lambda **_: None)}
    # Passing the validator reaches the next check instead of the station error.
    with pytest.raises(RuntimeError, match='No sweep points within safety limits'):
        _MegaSweepWorker._run_sweep(worker, params)


class _Fakes:
    """Ordered event log over fake PIXIS/InGaAs sessions sharing one spectrograph."""

    def __init__(self, monkeypatch, route_error=None):
        self.log = log = []
        monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
        monkeypatch.setattr('controllers.lf6_controller.capture_status', lambda setup: {})

        class Adapter:
            def invalidate_wavelengths(self):
                pass

        class Pixis:
            def configure_for_acquisition(_, **kw):
                log.append(('configure', 'lightfield', kw.get('verify_output_only')))
                return {'center_nm': kw['center_nm']}

        class Local:
            identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local', 'output_route': 'side'}
            lightfield = None

        class ScanAdapter:
            def __init__(_, setup):
                _.identity = setup.identity

            def configure_for_acquisition(_, **kw):
                log.append(('configure', 'winspec_ingaas', None))
                return {'center_nm': kw['center_nm']}

            def invalidate_preparation(_):
                pass

            def invalidate_wavelengths(_):
                pass

        self.pixis, self.local = Pixis(), Local()
        self.local.lightfield = self.pixis
        monkeypatch.setattr('app.devices.winspec_scan_adapter.WinSpecScanAdapter', ScanAdapter)

        def route(optics, route_name, **kw):
            assert optics is self.pixis
            log.append(('route', route_name, kw.get('apply', True)))
            if route_error:
                raise route_error
            return {'output_port': route_name}

        monkeypatch.setattr('app.devices.lightfield_optics.ensure_output_route', route)
        worker = _LF6Worker()
        worker._backend, worker._setup, worker._adapter = 'lightfield', self.pixis, Adapter()
        worker._identity = {'backend': 'lightfield', 'output_route': 'front'}
        worker._state = LightFieldLifecycleState.READY
        worker._parked['winspec_ingaas'] = (self.local, Adapter(), dict(self.local.identity), [])
        worker.temperature_monitor_paused.set()
        monkeypatch.setattr(worker, 'prepare_sensor_for_acquisition', lambda *a, **k: None)

        def light_path(backend=None, use_mock=False, stop_event=None, *, verify_only=False):
            log.append(('light_path', backend, verify_only))

        monkeypatch.setattr(worker, 'ensure_light_path', light_path)
        self.worker = worker

    def prepare(self, backend, stop=None):
        request = {'backend': backend, 'center': 900.0, 'exposure': 100.0, 'frames': 1, 'reduction': 'device',
                   'stop': stop or threading.Event(), 'done': threading.Event()}
        self.worker.prepare_scan_condition(request)
        assert request['done'].is_set()
        return request


def test_atto1000_scan_routes_exit_before_each_detector_change(monkeypatch):
    fakes = _Fakes(monkeypatch)
    order = []
    for backend, route in (('lightfield', 'front'), ('winspec_ingaas', 'side'), ('lightfield', 'front')):
        fakes.log.clear()
        request = fakes.prepare(backend)
        assert 'error' not in request, request.get('error')
        assert fakes.worker._backend == backend
        order.append(backend)
        events = [event[:2] for event in fakes.log]
        if len(order) == 1:
            # The first block stays on the active PIXIS: verify only, no mirror move.
            assert ('route', route) not in events
            assert ('light_path', 'lightfield', True) in fakes.log
            continue
        assert ('route', route, True) in fakes.log
        assert events.index(('route', route)) < events.index(('configure', backend))
        if backend == 'lightfield':
            assert ('configure', 'lightfield', True) in fakes.log
    assert order == ['lightfield', 'winspec_ingaas', 'lightfield']


def test_atto1000_repeating_a_detector_only_verifies(monkeypatch):
    fakes = _Fakes(monkeypatch)
    assert 'error' not in fakes.prepare('winspec_ingaas')
    fakes.log.clear()
    for _ in range(2):
        assert 'error' not in fakes.prepare('winspec_ingaas')
    assert not [event for event in fakes.log if event[0] == 'route']
    assert [event for event in fakes.log if event[0] == 'light_path'] == [('light_path', 'winspec_ingaas', True)] * 2


def test_atto1000_failed_exit_readback_aborts_before_any_exposure(monkeypatch):
    fakes = _Fakes(monkeypatch, RuntimeError('LightField readback did not match requested value: SideExit'))
    request = fakes.prepare('winspec_ingaas')
    assert 'Setup preparation failed' in str(request['error']) and 'SideExit' in str(request['error'])
    assert fakes.worker._backend == 'lightfield' and fakes.worker._setup is fakes.pixis
    assert 'result' not in request
    assert not [event for event in fakes.log if event[0] == 'configure']


def test_atto1000_stop_before_request_never_routes(monkeypatch):
    fakes = _Fakes(monkeypatch)
    stop = threading.Event()
    stop.set()
    request = fakes.prepare('winspec_ingaas', stop)
    assert request['error'] is not None
    assert fakes.worker._backend == 'lightfield'
    assert not [event for event in fakes.log if event[0] in ('route', 'configure')]


def test_pixis_scan_cannot_repair_drift_but_explicit_apply_can_request_routing(monkeypatch):
    LF6Setup = lightfield_test_module().LF6Setup
    setup = LF6Setup.__new__(LF6Setup)
    calls = []

    def output(*, apply=True, **_kwargs):
        calls.append(apply)
        raise RuntimeError('selected output drifted')

    monkeypatch.setattr(setup, '_ensure_detector_output', output)
    for verify_output_only in (True, False):
        with pytest.raises(RuntimeError, match='selected output drifted'):
            setup.configure_for_acquisition(center_nm=900, exposure_ms=100, frames=1,
                                            verify_output_only=verify_output_only)
    assert calls == [False, True]
