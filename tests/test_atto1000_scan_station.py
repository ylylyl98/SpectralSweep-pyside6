import threading
from types import SimpleNamespace

import pytest

from app.optical_station import validate_atto1000_scan_backends
from controllers.lf6_controller import _LF6Worker
from tests.lightfield_sdk_stub import lightfield_test_module
from ui.megasweep_panel import _MegaSweepWorker
from ui.presets_panel import _setup_readiness_issues
from utils.config import ATTO1000_STATION_ID, cfg


def test_atto1000_accepts_only_the_selected_detector_but_keeps_other_stations():
    for selection in ('lightfield', 'winspec_ingaas'):
        validate_atto1000_scan_backends(ATTO1000_STATION_ID, selection, ['', selection, selection])
    with pytest.raises(ValueError, match='Select the detector'):
        validate_atto1000_scan_backends(ATTO1000_STATION_ID, 'lightfield', ['winspec_ingaas'])
    with pytest.raises(ValueError, match='only PIXIS or WinSpec'):
        validate_atto1000_scan_backends(ATTO1000_STATION_ID, 'lightfield', ['pixis_andor_si'])
    for station in ('default', 'attodry2100'):
        validate_atto1000_scan_backends(station, 'lightfield', ['lightfield', 'winspec_ingaas'])


def test_atto1000_mixed_recipes_block_2d_and_dual_gate_before_hardware(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
    requested = ['lightfield', 'winspec_ingaas']
    controller = SimpleNamespace(backend='lightfield')
    worker = SimpleNamespace(_lf6=controller)
    with pytest.raises(ValueError, match='one detector'):
        _MegaSweepWorker._run_sweep(worker, {'optical_conditions': [{'backend': setup} for setup in requested]})
    issue, = _setup_readiness_issues(controller, [], requested)
    assert 'one detector' in issue


def test_atto1000_worker_denies_backend_change_before_routing(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
    worker = _LF6Worker()
    worker._backend = 'lightfield'
    monkeypatch.setattr(worker, 'ensure_light_path', lambda *a, **kw: pytest.fail('unexpected mirror request'))
    request = {'backend': 'winspec_ingaas', 'stop': threading.Event(), 'done': threading.Event()}
    worker.prepare_scan_condition(request)
    assert request['done'].is_set()
    assert 'Select the detector' in str(request['error'])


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
