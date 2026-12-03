"""The local backend must never turn incomplete native output into a spectrum."""
import importlib
import hashlib
import json
import threading
from pathlib import Path

import numpy as np
import pytest


def backend():
    # Keep the first red run an assertion about the missing feature.
    import importlib.util
    assert importlib.util.find_spec('app.devices.winusb_ingaas') is not None, 'Local WinUSB backend missing'
    return importlib.import_module('app.devices.winusb_ingaas')


class Optics:
    is_ready = True
    is_busy = False
    def __init__(self): self.centers = []
    def set_center_wavelength_when_ready(self, value, **kwargs): self.centers.append(value)


class Bridge:
    is_busy = False
    def __init__(self): self.calls = 0
    def preflight(self): return {'runtime_verified': True}
    def close(self): self.closed = True
    def capture(self, cancelled, *, request_id=None, context=None):
        self.calls += 1
        payload = np.arange(512, dtype='<u2').tobytes()
        return {'acquisition_backend': 'winusb_local', 'exposure_ms': 100.0,
                'request_id': request_id, 'request_context': context,
                'payload_sha256': hashlib.sha256(payload).hexdigest(),
                'evidence_directory': 'fixture', 'temperature_verified': False}, payload


@pytest.fixture
def setup(monkeypatch):
    module = backend()
    optics = Optics()
    def readback(*_args, **_kwargs):
        return {'wavelength_nm': (optics.centers or [1300])[-1],
                'output_port': 'SideExit', 'grating': '300'}
    monkeypatch.setattr(module, 'ensure_output_route', readback)
    monkeypatch.setattr(module, 'read_optics', readback)
    return module.LocalWinUSBSetup(optics, bridge=Bridge())


def test_atto1000_local_scan_only_reads_the_selected_exit(setup, monkeypatch):
    from utils.config import ATTO1000_STATION_ID, cfg

    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)
    route_calls = []
    optics = {'wavelength_nm': 1300, 'output_port': 'SideExit', 'grating': '300'}

    def verify_route(*_args, apply=True, **_kwargs):
        route_calls.append(apply)
        if optics['output_port'] != 'SideExit':
            raise RuntimeError('Side output changed')
        return optics.copy()

    monkeypatch.setattr(backend(), 'ensure_output_route', verify_route)
    setup.configure_for_scan(center_nm=1300, exposure_ms=100, frames=1)
    assert route_calls == [False, False]
    optics['output_port'] = 'FrontExit'
    with pytest.raises(RuntimeError, match='Side output changed'):
        setup.configure_for_scan(center_nm=1300, exposure_ms=100, frames=1)
    assert route_calls == [False, False, False]
    assert setup.lightfield.centers == [1300]


def test_manual_apply_arms_exactly_one_raw_pixel_frame(setup):
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire()
    setup.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)
    x, y = setup.acquire()
    np.testing.assert_array_equal(x, np.arange(1, 513))
    np.testing.assert_array_equal(y, np.arange(512))
    assert setup.identity['acquisition_backend'] == 'winusb_local'
    assert setup.last_calibration_context is None
    frame = setup.read_metadata_snapshot()['observed']['last_frame']
    assert frame['temperature_verification']['verified'] is False
    assert 'temperature_guard' not in frame
    assert frame['native_capture']['evidence_directory'] == 'fixture'
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire()
    assert setup.bridge.calls == 1


def test_disconnect_closes_owned_native_session(setup):
    setup.close()
    assert getattr(setup.bridge, 'closed', False), 'Persistent helper was not closed'
    assert setup.lightfield.is_ready


@pytest.mark.parametrize('state,label,estimate', [
    ('unlocked', 'Unlocked', -95.5), ('locked', 'Locked', None),
    ('range_endpoint', 'Range endpoint', None),
])
def test_local_temperature_snapshot_keeps_actual_unverified(setup, state, label, estimate):
    bridge = Bridge()
    bridge.supports_temperature_readout = True
    reads = []

    def read_temperature(**kwargs):
        reads.append(kwargs)
        return {'temperature_protocol': 1, 'state': state, 'temperature_c': estimate}

    bridge.read_temperature = read_temperature
    detector = backend().LocalWinUSBSetup(setup.lightfield, bridge=bridge)
    assert detector.identity['supports_temperature_readout']
    with detector._operation:
        assert detector.get_temperature_snapshot() is None
        assert not reads
    snapshot = detector.get_temperature_snapshot()
    assert snapshot['temperature_status'] == label
    assert snapshot['temperature_c'] is None and snapshot['temperature_verified'] is False
    assert snapshot['cooling_controlled'] is False
    assert snapshot.get('temperature_estimate_c') == estimate
    assert detector.get_temperature_snapshot(start_session=True) == snapshot
    assert reads == [{}, {'start_session': True}]
    assert setup.get_temperature_snapshot()['temperature_status'] == 'Unverified'
    assert 'supports_temperature_readout' not in setup.identity


def test_v9_explicit_temperature_uses_prepared_gain_or_saved_preference(setup, monkeypatch):
    from utils.config import cfg

    calls = []
    bridge = Bridge()
    bridge.recipe_capabilities = {'long_exposure_protocol': 2, 'exposure_min_us': 20, 'exposure_max_us': 2**32-1}
    bridge.supports_temperature_readout = True

    def read_temperature(**options):
        calls.append(options)
        return {'temperature_protocol': 1, 'state': 'locked', 'temperature_c': None}

    bridge.read_temperature = read_temperature
    monkeypatch.setattr(cfg.lf6, 'local_winusb_controller_gain', 1)
    detector = backend().LocalWinUSBSetup(setup.lightfield, bridge=bridge)
    detector.get_temperature_snapshot()
    detector.get_temperature_snapshot(start_session=True)
    detector.configure_for_acquisition(center_nm=1300, exposure_ms=101.010, frames=1, controller_gain=3)
    detector.get_temperature_snapshot(start_session=True)
    assert calls == [{}, {'start_session': True, 'controller_gain': 1},
                     {'start_session': True, 'controller_gain': 3}]


@pytest.mark.parametrize('state,value,reported', [
    ('locked', -100., -100.),
    ('locked', None, None),
    ('locked', True, None),
    ('locked', float('nan'), None),
    ('unlocked', -100., None),
    ('range_endpoint', -100., None),
])
def test_local_temperature_snapshot_keeps_factory_default_separate_from_reading(setup, state, value, reported):
    bridge = Bridge()
    bridge.supports_temperature_readout = True
    bridge.read_temperature = lambda: {
        'temperature_protocol': 1, 'state': state,
        'temperature_c': -105.5 if state == 'unlocked' else None,
        'factory_default_c': value,
    }
    detector = backend().LocalWinUSBSetup(setup.lightfield, bridge=bridge)
    snapshot = detector.get_temperature_snapshot()
    assert snapshot['temperature_c'] is None and snapshot['temperature_verified'] is False
    assert not snapshot['cooling_controlled']
    if reported is None:
        assert 'factory_default_c' not in snapshot
    else:
        assert snapshot['factory_default_c'] == reported
        assert 'temperature_estimate_c' not in snapshot


def test_local_temperature_display_is_capability_aware_and_does_not_enable_guard(monkeypatch):
    from datetime import timedelta
    from unittest.mock import Mock
    from PySide6.QtWidgets import QApplication
    from controllers.lf6_controller import LF6Controller, LightFieldLifecycleState
    from ui.instrument_panel import _LF6Section
    from utils.config import AppConfig, cfg

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg, 'lf6', AppConfig().lf6)
    controller = LF6Controller()
    panel = _LF6Section(controller)
    try:
        controller._worker._backend = 'winspec_ingaas'
        identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local'}
        controller._worker._identity = identity
        controller._worker._adapter = Mock()
        controller._worker._state = LightFieldLifecycleState.READY
        panel._backend.setCurrentIndex(panel._backend.findData('winspec_ingaas'))
        panel._update_winspec_temperature()
        assert not panel._temperature_refresh.isEnabled()
        identity['supports_temperature_readout'] = True
        panel._update_winspec_temperature()
        assert panel._temperature_refresh.isEnabled()
        assert '100 ms' in panel._temperature_refresh.toolTip()
        controller.poll_temperature = Mock()
        panel._request_temperature()
        controller.poll_temperature.assert_called_once_with(start_local_session=True)
        snapshot = {'acquisition_backend': 'winusb_local', 'temperature_protocol': 1,
                    'temperature_c': None, 'temperature_verified': False}
        panel._on_temperature_snapshot(dict(snapshot, temperature_status='Unlocked', temperature_estimate_c=-105.5))
        assert 'estimate -105.5 °C' in panel._temperature.text()
        assert 'unverified' in panel._acquisition_condition.text()
        panel._winspec_readback_time -= timedelta(seconds=16)
        panel._update_winspec_temperature()
        assert '-105.5' not in panel._temperature.text()
        panel._on_temperature_snapshot(dict(snapshot, temperature_status='Locked'))
        assert 'reports locked' in panel._temperature.text() and '°C' not in panel._temperature.text()
        locked = dict(snapshot, temperature_status='Locked', factory_default_c=-100.)
        panel._on_temperature_snapshot(locked)
        assert 'Locked · factory default -100.0 °C' in panel._temperature.text()
        assert 'Current target and measured temperature unavailable' in panel._temperature_detail.text()
        assert 'unverified' in panel._acquisition_condition.text()
        panel._on_temperature_snapshot({'error': 'Reply lost'})
        assert '-100.0' not in panel._temperature.text()
        assert 'Current target and measured temperature unavailable' not in panel._temperature_detail.text()
        assert 'Reply lost' == panel._temperature_monitor.toolTip()
        panel._on_temperature_snapshot(locked)
        panel._winspec_readback_time -= timedelta(seconds=16)
        panel._update_winspec_temperature()
        assert '-100.0' not in panel._temperature.text()
        panel._on_temperature_snapshot(dict(locked, factory_default_c=None))
        assert 'reports locked' in panel._temperature.text() and '°C' not in panel._temperature.text()
        panel._on_temperature_snapshot(dict(snapshot, temperature_status='Range endpoint'))
        assert 'range endpoint' in panel._temperature.text() and '°C' not in panel._temperature.text()
        assert not panel._cooler.isEnabled()
    finally:
        panel.close()
        controller.shutdown()


@pytest.mark.parametrize('dependent,all_backends', [(False, False), (True, False), (False, True)])
def test_failed_disconnect_retains_session_for_cleanup_retry(dependent, all_backends):
    from controllers.lf6_controller import _LF6Worker
    from types import SimpleNamespace
    worker = _LF6Worker()
    attempts, events = [], []
    def close():
        attempts.append(True)
        if len(attempts) == 1: raise RuntimeError('Native ownership retained')
    owner = SimpleNamespace(close=close)
    optics = SimpleNamespace(close=lambda: events.append('optics closed'))
    worker.disconnected.connect(lambda: events.append('disconnected'))
    worker._backend = 'lightfield' if dependent else 'winspec_ingaas'
    worker._setup = optics if dependent else owner
    if dependent: worker._parked['winspec_ingaas'] = (owner, None, {}, [])
    if all_backends: worker._parked['lightfield'] = (optics, None, {}, [])
    disconnect = worker.disconnect_all if all_backends else worker.disconnect_instrument
    disconnect()
    assert events == [], 'Failed close reported disconnected or closed dependent optics'
    retained = worker._parked['winspec_ingaas'][0] if dependent else worker._setup
    assert retained is owner, 'Cleanup owner was lost'
    disconnect()
    assert len(attempts) == 2 and 'disconnected' in events
    assert worker._setup is None and 'winspec_ingaas' not in worker._parked


@pytest.mark.parametrize('exposure,frames', [(99, 1), (200, 1), (100, 2), (100, True), (float('nan'), 1)])
def test_unsupported_recipe_is_rejected_before_optics_or_capture(setup, exposure, frames):
    with pytest.raises(ValueError, match='100 ms'):
        setup.configure_for_acquisition(center_nm=1300, exposure_ms=exposure, frames=frames)
    assert setup.lightfield.centers == []
    assert setup.bridge.calls == 0


def test_cancelled_frame_is_never_published_and_requires_new_apply(setup):
    setup.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)
    original = setup.bridge.capture
    def cancelled(event, **kwargs):
        result = original(event, **kwargs)
        setup.abort_acquisition()
        return result
    setup.bridge.capture = cancelled
    with pytest.raises(RuntimeError, match='cancelled'):
        setup.acquire()
    assert not setup.read_metadata_snapshot()['observed']['last_frame']
    assert not setup.is_busy
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire()


def test_scan_can_repeat_independent_pixel_requests_without_enabling_manual_repeat(setup):
    from app.devices.winspec_scan_adapter import WinSpecScanAdapter
    adapter = WinSpecScanAdapter(setup)
    assert adapter.axis_unit == 'pixel'
    adapter.validate_scan_centers([1300, 1350])
    with pytest.raises(ValueError, match='finite'):
        adapter.validate_scan_centers([1300, float('nan')])
    assert not setup.lightfield.centers
    assert adapter.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)['axis_unit'] == 'pixel'
    assert setup.bridge.calls == 0
    ids = []
    for _ in range(2):
        axis, counts = adapter.acquire()
        np.testing.assert_array_equal(axis, np.arange(1, 513))
        np.testing.assert_array_equal(counts, np.arange(512))
        frame = adapter.read_metadata_snapshot()['observed']['last_frame']
        ids.append(frame['native_capture']['request_id'])
        assert frame['axis_unit'] == 'pixel'
        assert frame['hardware_frame_freshness_verified'] is False
    assert len(set(ids)) == 2
    assert setup.lightfield.centers == [1300]
    assert adapter.read_metadata_snapshot()['calibration'] == {'axis_unit': 'pixel', 'status': 'uncalibrated'}
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire()
    with pytest.raises(RuntimeError, match='one-dimensional'):
        setup.acquire_2d()


@pytest.mark.parametrize('during_frame', [False, True])
def test_scan_rejects_optics_drift_before_publishing(setup, monkeypatch, during_frame):
    from app.devices.winspec_scan_adapter import WinSpecScanAdapter
    module = backend()
    current = {'wavelength_nm': 1300, 'output_port': 'SideExit', 'grating': '300'}
    monkeypatch.setattr(module, 'ensure_output_route', lambda *a, **k: current.copy())
    adapter = WinSpecScanAdapter(setup)
    adapter.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)
    if during_frame:
        capture = setup.bridge.capture
        def move_during_capture(*args, **kwargs):
            result = capture(*args, **kwargs)
            current['grating'] = '600'
            return result
        monkeypatch.setattr(setup.bridge, 'capture', move_during_capture)
    else:
        current['grating'] = '600'
    with pytest.raises(RuntimeError, match='optics changed'):
        adapter.acquire()
    assert setup.bridge.calls == int(during_frame)
    assert not adapter.read_metadata_snapshot()['observed']['last_frame']


def test_scan_stop_discards_frame_and_requires_reconfiguration(setup, monkeypatch):
    from app.devices.winspec_scan_adapter import WinSpecScanAdapter
    adapter = WinSpecScanAdapter(setup)
    stop = threading.Event()
    adapter.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1, stop_event=stop)
    capture = setup.bridge.capture
    def cancel_during_capture(cancelled, **kwargs):
        result = capture(cancelled, **kwargs)
        stop.set()
        assert cancelled.is_set()
        return result
    monkeypatch.setattr(setup.bridge, 'capture', cancel_during_capture)
    with pytest.raises(RuntimeError, match='cancelled'):
        adapter.acquire()
    assert not adapter.read_metadata_snapshot()['observed']['last_frame']
    assert not setup.is_busy
    stop.clear()
    with pytest.raises(RuntimeError, match='Prepare'):
        adapter.acquire()


def test_scan_uses_explicit_fixed_exit_and_verifies_center_readback(setup, monkeypatch):
    module = backend()
    setup.output_route = 'fixed_side'
    current = {'wavelength_nm': 1300, 'grating': '300', 'route_verification': 'explicit_fixed_profile'}
    monkeypatch.setattr(module, 'ensure_output_route', lambda *a, **k: current.copy())
    readback = setup.configure_for_scan(center_nm=1300, exposure_ms=100, frames=1)
    assert readback['optics']['route_verification'] == 'explicit_fixed_profile'
    setup.acquire_scan_point()
    current['wavelength_nm'] = 1301
    with pytest.raises(RuntimeError, match='center wavelength readback'):
        setup.acquire_scan_point()
    assert setup.bridge.calls == 1


def test_scan_prepare_timeout_does_not_arm_detector(setup, monkeypatch):
    module = backend()
    clock = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    def slow_center(_center, **_kwargs):
        clock[0] = 2.0
    monkeypatch.setattr(setup, 'set_center_wavelength_when_ready', slow_center)
    with pytest.raises(TimeoutError, match='preparation timed out'):
        setup.configure_for_scan(center_nm=1300, exposure_ms=100, frames=1, timeout_s=1.0)
    with pytest.raises(RuntimeError, match='Prepare'):
        setup.acquire_scan_point()
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire()
    assert setup.bridge.calls == 0


def test_scan_retry_uses_its_stop_event_and_rejects_old_preparations(setup):
    from app.devices.winspec_scan_adapter import WinSpecScanAdapter
    from app.devices.winusb_ingaas import LocalWinUSBScanCancelled
    first, second = WinSpecScanAdapter(setup), WinSpecScanAdapter(setup)
    stop = threading.Event()
    recipe = dict(center_nm=1300, exposure_ms=100, frames=1)
    first.configure_for_acquisition(**recipe, stop_event=stop)
    first.configure_for_acquisition(**recipe)
    stop.set()
    with pytest.raises(LocalWinUSBScanCancelled):
        first.acquire()
    with pytest.raises(LocalWinUSBScanCancelled):
        first.configure_for_acquisition(**recipe)
    new_stop = threading.Event()
    first.configure_for_acquisition(**recipe, stop_event=new_stop)
    second.configure_for_acquisition(**{**recipe, 'center_nm': 1305})
    with pytest.raises(RuntimeError, match='Prepare'):
        first.acquire()
    assert not setup.bridge.calls
    second.acquire()
    assert setup.bridge.calls == 1


def test_bound_manual_frames_preserve_pixels_and_report_clean_calibration_context(setup, monkeypatch):
    from types import SimpleNamespace
    module = backend()
    setup.lightfield.experiment = SimpleNamespace(ExperimentDevices=[
        SimpleNamespace(Type='Spectrometer', Model='SP', SerialNumber='123')])
    monkeypatch.setattr(setup.bridge, 'preflight', lambda: {'device': {'instance': 'USB\\ST133\\TEST'}})
    bound = module.LocalWinUSBSetup(setup.lightfield, bridge=setup.bridge)
    assert bound.identity['supports_wavelength_calibration']
    bound.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)
    pixels, counts = bound.acquire()
    np.testing.assert_array_equal(pixels, np.arange(1, 513))
    np.testing.assert_array_equal(counts, np.arange(512))
    context = bound.last_calibration_context
    assert context['detector']['acquisition_backend'] == 'winusb_local'
    assert context['detector']['device_instance'] == bound.identity['device_instance']
    assert context['spectrometer'][0]['serial'] == '123'
    assert context['geometry'] == [512, 1]


def test_ui_offers_local_backend_and_disables_xp_address(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from controllers.lf6_controller import LF6Controller
    from ui.instrument_panel import _LF6Section
    from utils.config import AppConfig, cfg
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg, 'lf6', AppConfig().lf6)
    controller = LF6Controller(); panel = _LF6Section(controller)
    try:
        index = panel._winspec_acquisition_backend.findData('winusb_local')
        assert index >= 0, 'Local backend missing from InGaAs selection'
        panel._winspec_acquisition_backend.setCurrentIndex(index)
        assert not panel._winspec_host.isEnabled()
        assert not panel._winspec_port.isEnabled()
        assert not panel._winspec_start_acceleration.isEnabled()
    finally:
        panel.close(); controller.shutdown()


def test_local_ui_locks_recipe_continuous_and_calibration_but_keeps_single_capture(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from ui.spectrum_panel import SpectrumPanel
    from tests.test_spectrum_panel_controls import _FakeSpectrumController
    app = QApplication.instance() or QApplication([])
    controller = _FakeSpectrumController()
    controller.identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local', 'camera_role': 'ingaas'}
    panel = SpectrumPanel(controller)
    try:
        controller.connected.emit([])
        assert panel._exposure.value() == 100
        assert panel._accumulations.value() == 1
        assert not panel._exposure.isEnabled()
        assert not panel._accumulations.isEnabled()
        assert not panel._run_1d_btn.isEnabled()
        assert not panel._wavelength_calibration_btn.isEnabled()
        assert not panel._use_winspec_nm.isChecked()
        assert panel._acquire_btn.isEnabled()
        panel._start_continuous('1d')
        assert controller.apply_calls == []
        assert 'unverified' in panel._winspec_temperature_label.text().lower()
    finally:
        panel.close()


def test_local_capture_factory_and_csv_keep_native_provenance(setup, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from controllers.lf6_controller import _LF6Worker
    from ui.spectrum_panel import SpectrumPanel
    from tests.test_spectrum_panel_controls import _FakeSpectrumController
    from utils.config import AppConfig, cfg
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg, 'lf6', AppConfig().lf6)
    cfg.lf6.winspec_acquisition_backend = 'winusb_local'
    worker = _LF6Worker()
    worker.connect_instrument(True, 'lightfield')
    worker._identity = {'backend': 'lightfield'}
    borrowed = worker.setup
    def factory(lightfield, **kwargs):
        assert lightfield is borrowed
        return setup
    monkeypatch.setattr(backend(), 'LocalWinUSBSetup', factory)
    monkeypatch.setattr('app.devices.lightfield_optics.ensure_output_route', lambda *a, **k: {'output_port': 'SideExit'})
    worker.connect_instrument(False, 'winspec_ingaas')
    assert worker.identity['acquisition_backend'] == 'winusb_local'
    controller = _FakeSpectrumController(); controller.identity = worker.identity
    panel = SpectrumPanel(controller)
    worker.acquisition_settings_readback.connect(panel._on_acquisition_readback)
    worker.spectrum_ready.connect(panel._on_spectrum_ready)
    errors = []; worker.error.connect(errors.append)
    try:
        controller.connected.emit([])
        applied = []
        worker.settings_applied.connect(lambda: applied.append(True))
        worker.apply_settings(100.0, 1300.0, 1)
        assert not errors
        assert applied == [True]
        worker.acquire_single()
        assert not errors
        panel.save_current(tmp_path/'local.csv')
        saved = list(tmp_path.glob('*.json'))
        assert saved, list(tmp_path.iterdir())
        content = saved[0].read_text(encoding='utf-8')
        assert 'winusb_local' in content
        assert 'experimental_unverified' in content
        assert 'evidence_directory' in content
        assert 'request_id' in content
        assert 'requested_center_nm' in content
        assert 'cold_or_locked' not in content
        assert panel._spec_plot.axis_unit == 'pixel'
        assert len(panel._last_data) == 512
    finally:
        panel.close(); worker.disconnect_all()


@pytest.mark.parametrize('damage', ['previous_request', 'wrong_payload'])
def test_frame_from_wrong_request_or_changed_payload_is_not_published(setup, damage):
    original = setup.bridge.capture
    def corrupt(event, **kwargs):
        metadata, payload = original(event, **kwargs)
        if damage == 'previous_request': metadata['request_id'] = 'previous-request'
        else: payload = b'\0'*1024
        return metadata, payload
    setup.bridge.capture = corrupt
    setup.configure_for_acquisition(center_nm=1300, exposure_ms=100, frames=1)
    with pytest.raises(RuntimeError, match='request|payload'):
        setup.acquire()
    assert not setup.read_metadata_snapshot()['observed']['last_frame']
    assert not setup.is_busy
    with pytest.raises(RuntimeError, match='Apply'): setup.acquire()


def test_leaving_local_preserves_each_other_detectors_exposure(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from ui.spectrum_panel import SpectrumPanel
    from tests.test_spectrum_panel_controls import _FakeSpectrumController
    from utils.config import AppConfig, cfg
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg, 'lf6', AppConfig().lf6)
    controller = _FakeSpectrumController()
    controller.backend = 'lightfield'; controller.identity = {'backend': 'lightfield'}
    panel = SpectrumPanel(controller)
    try:
        controller.connected.emit([])
        panel._exposure.setValue(200); panel._accumulations.setValue(2)
        panel._backend_profiles['winspec_ingaas'] = {'exposure_ms': 5000, 'accumulations': 4}
        controller.backend = 'winspec_ingaas'
        controller.identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local', 'camera_role': 'ingaas'}
        controller.connected.emit([])
        assert (panel._exposure.value(), panel._accumulations.value()) == (100, 1)
        controller.backend = 'lightfield'; controller.identity = {'backend': 'lightfield'}
        controller.connected.emit([])
        assert (panel._exposure.value(), panel._accumulations.value()) == (200, 2)
        controller.backend = 'winspec_ingaas'
        controller.identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winspec', 'camera_role': 'ingaas'}
        controller.connected.emit([])
        assert (panel._exposure.value(), panel._accumulations.value()) == (5000, 4)
        assert panel._exposure.isEnabled()
        assert panel._run_1d_btn.isEnabled()
    finally:
        panel.close()


def test_existing_calibration_page_cannot_start_local_capture_or_change_recipe(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from ui.spectrum_panel import SpectrumPanel
    from tests.test_spectrum_panel_controls import _FakeSpectrumController
    app = QApplication.instance() or QApplication([])
    controller = _FakeSpectrumController(); controller.backend = 'winspec_ingaas'
    controller.identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winspec', 'camera_role': 'ingaas'}
    panel = SpectrumPanel(controller)
    try:
        page = panel.create_calibration_page()
        controller.connected.emit([])
        controller.identity['acquisition_backend'] = 'winusb_local'
        controller.connected.emit([])
        assert not page.isEnabled()
        before = (panel._center.value(), panel._exposure.value(), panel._accumulations.value())
        panel._capture_calibration_lamp()
        panel._capture_broad_settings(1500, 4000)
        panel._capture_broad_center(1600)
        assert controller.apply_calls == []
        assert (panel._center.value(), panel._exposure.value(), panel._accumulations.value()) == before
        assert 'unavailable' in page.result.text().lower()
    finally:
        panel.close()
