"""Variable recipes must preserve every subframe or publish nothing."""
import hashlib
import threading
import uuid

import numpy as np
import pytest

from app.devices import winusb_ingaas as target
from tests.test_winusb_ingaas import Optics


class RecipeBridge:
    is_busy = False
    is_ready = True
    recipe_capabilities = {'exposure_min_ms': 10, 'exposure_max_ms': 1000,
                           'max_accumulations': 100, 'integer_exposure': True}

    def __init__(self):
        self.sequence = 0
        self.session = str(uuid.uuid4())
        self.damage = None

    def preflight(self): return {'runtime_verified': True}
    def close(self): self.is_ready = False

    def capture(self, cancelled, *, request_id, context, exposure_ms):
        self.sequence += 1
        # Large values catch uint16 sum overflow. Distinct values catch repeats.
        value = 60000 if self.sequence % 2 else 40000
        payload = np.full(512, value, dtype='<u2').tobytes()
        native = {'acquisition_backend':'winusb_local', 'connection_mode':'persistent',
            'bridge_session_id':self.session, 'request_sequence':self.sequence,
            'request_id':request_id, 'request_context':context, 'exposure_ms':exposure_ms,
            'payload_sha256':hashlib.sha256(payload).hexdigest(), 'frame_cleanup_verified':True}
        if self.damage == 'exposure': native['exposure_ms'] = 100
        if self.damage == 'sequence': native['request_sequence'] = 1
        if self.damage == 'session' and self.sequence == 2: native['bridge_session_id'] = str(uuid.uuid4())
        if self.damage == 'context': native['request_context'] = {}
        if self.damage == 'cancel' and self.sequence == 2: cancelled.set()
        return native, payload


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(target,'ensure_output_route',lambda *a,**k:{'output_port':'SideExit'})
    monkeypatch.setattr(target,'read_optics',lambda *a:{'output_port':'SideExit'})
    return target.LocalWinUSBSetup(Optics(),bridge=RecipeBridge())


def test_accumulation_preserves_raw_members_and_averages_without_uint16_overflow(setup):
    setup.configure_for_acquisition(center_nm=1300,exposure_ms=300,frames=2)
    x,y=setup.acquire()
    np.testing.assert_array_equal(y,np.full(512,50000))
    snap=setup.read_metadata_snapshot()['observed']['last_frame']
    assert snap['raw_accumulated_counts']==[100000]*512
    assert snap['intensity_processing']['divisor']==2
    assert snap['intensity_processing']['exposure_ms']==300
    batch=snap['native_capture']
    assert batch['accumulations']==2 and batch['exposure_ms']==300
    assert [f['request_sequence'] for f in batch['frames']]==[1,2]
    assert batch['raw_frames']==[[60000]*512,[40000]*512]
    assert len({f['request_id'] for f in batch['frames']})==2
    with pytest.raises(RuntimeError,match='Apply'): setup.acquire()


@pytest.mark.parametrize('damage',['exposure','sequence','session','context','cancel'])
def test_invalid_or_cancelled_accumulation_never_publishes_a_partial_mean(setup,damage):
    setup.bridge.damage=damage
    setup.configure_for_acquisition(center_nm=1300,exposure_ms=300,frames=5)
    with pytest.raises(RuntimeError): setup.acquire()
    assert setup.read_metadata_snapshot()['observed']['last_frame']=={}
    assert setup.bridge.sequence<=2
    assert not setup.is_busy


@pytest.mark.parametrize('exposure,frames',[(9,1),(1001,1),(10.5,1),(float('nan'),1),
    (True,1),(100,True),(100,0),(100,101),(100,1.5)])
def test_bad_recipe_is_rejected_before_optics_or_capture(setup,exposure,frames):
    with pytest.raises(ValueError):
        setup.configure_for_acquisition(center_nm=1300,exposure_ms=exposure,frames=frames)
    assert setup.lightfield.centers==[] and setup.bridge.sequence==0


@pytest.mark.parametrize('exposure', [2000, 5000])
def test_long_exposure_from_advertised_release_is_one_saved_frame(monkeypatch, exposure):
    caps = {**RecipeBridge.recipe_capabilities, 'exposure_max_ms': 5000}
    monkeypatch.setattr(RecipeBridge, 'recipe_capabilities', caps)
    monkeypatch.setattr(target, 'ensure_output_route', lambda *a, **kw: {'output_port':'SideExit'})
    monkeypatch.setattr(target, 'read_optics', lambda *a: {'output_port':'SideExit'})
    with_setup = target.LocalWinUSBSetup(Optics(), bridge=RecipeBridge())
    with_setup.configure_for_acquisition(center_nm=1300, exposure_ms=exposure, frames=1)
    with_setup.acquire()
    snap = with_setup.read_metadata_snapshot()['observed']['last_frame']
    members = target.saved_members(snap)
    assert len(members) == 1 and members[0]['exposure_ms'] == exposure
    assert with_setup.bridge.sequence == 1
    with_setup.close()


def test_new_recipe_capability_preserves_native_pixel_scans(setup):
    assert setup.identity['exposure_min_ms']==10
    assert setup.identity['exposure_max_ms']==1000
    assert setup.identity['max_accumulations']==100
    assert setup.identity['supports_scans'] is True
    assert setup.identity['axis_unit'] == 'pixel'


def test_v9_gain_is_frozen_for_scan_and_every_member_of_saved_accumulation(monkeypatch):
    from utils.config import cfg

    class MicrosecondBridge(RecipeBridge):
        recipe_capabilities = {**RecipeBridge.recipe_capabilities, 'long_exposure_protocol': 2,
                               'exposure_min_us': 20, 'exposure_max_us': 2**32-1,
                               'exposure_min_ms': .020, 'exposure_max_ms': 4294967.295}

        def capture(self, cancelled, *, request_id, context, exposure_ms, controller_gain):
            native, payload = super().capture(
                cancelled, request_id=request_id, context=context, exposure_ms=exposure_ms)
            proof = {'long_exposure_protocol': 2, 'exposure_us': 1234, 'exposure_readback_us': 1234,
                     'exposure_timer_mode': '100ns', 'exposure_timer_mantissa': 192,
                     'exposure_timer_exponent': 6, 'exposure_timer_ticks_100ns': 12288,
                     'gain_protocol': 1, 'controller_gain': controller_gain, 'controller_gain_readback': controller_gain,
                     'analog_gain_readback': controller_gain,
                     'smart_head_gain_word': {1: 8, 3: 136}[controller_gain], 'controller_gain_verified': True}
            native.update(**proof, native_receipt=proof.copy(), exposure_programmed_ms=1.2288)
            return native, payload

    monkeypatch.setattr(cfg.lf6, 'local_winusb_controller_gain', 1, raising=False)
    optics = Optics()
    def read_optics(*args, **kw):
        return {'wavelength_nm': optics.centers[-1] if optics.centers else 1300,
                'grating': '300', 'output_port': 'SideExit', 'route_verification': 'sdk'}
    monkeypatch.setattr(target, 'ensure_output_route', read_optics)
    setup = target.LocalWinUSBSetup(optics, bridge=MicrosecondBridge())
    stop, owner = threading.Event(), object()
    prepare = dict(center_nm=1300, exposure_ms=1.234, frames=2, stop_event=stop, scan_owner=owner)
    assert setup.configure_for_scan(**prepare)['controller_gain'] == 1
    monkeypatch.setattr(cfg.lf6, 'local_winusb_controller_gain', 3)
    assert setup.configure_for_scan(**prepare)['controller_gain'] == 1
    _, counts = setup.acquire_scan_point(stop, scan_owner=owner)
    np.testing.assert_array_equal(counts, np.full(512, 50000))
    snapshot = setup.read_metadata_snapshot()['observed']['last_frame']
    members = target.saved_members(snapshot)
    assert [(f['exposure_us'], f['controller_gain']) for f in members] == [(1234, 1), (1234, 1)]
    members[1]['native_receipt']['exposure_timer_ticks_100ns'] -= 1
    with pytest.raises(ValueError, match='timer'):
        target.saved_members(snapshot)
    assert setup.configure_for_scan(**{**prepare, 'stop_event': threading.Event()})['controller_gain'] == 3


def test_local_preview_uses_one_applied_optical_recipe_and_disarms_after_change(monkeypatch):
    optics = Optics()
    route_calls = []
    observed = {'wavelength_nm': 1300., 'grating': '300', 'output_port': 'SideExit', 'route_verification': 'sdk'}

    def read_route(*args, **kw):
        route_calls.append(kw.get('apply', True))
        return observed.copy()

    monkeypatch.setattr(target, 'ensure_output_route', read_route)
    setup = target.LocalWinUSBSetup(optics, bridge=RecipeBridge())
    stop = threading.Event()
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire_preview_frame(stop)
    setup.configure_for_acquisition(center_nm=1300, exposure_ms=300, frames=1)
    setup.acquire_preview_frame(stop)
    setup.acquire_preview_frame(stop)
    assert setup.bridge.sequence == 2 and optics.centers == [1300]
    assert route_calls.count(True) == 1
    observed['grating'] = 'different'
    with pytest.raises(RuntimeError, match='optics changed'):
        setup.acquire_preview_frame(stop)
    assert setup.bridge.sequence == 2
    observed['grating'] = '300'
    with pytest.raises(RuntimeError, match='Apply'):
        setup.acquire_preview_frame(stop)


def test_manual_ui_allows_bounded_recipes_and_preserves_batch_in_real_export(setup,tmp_path,monkeypatch):
    import json
    from PySide6.QtWidgets import QApplication
    from controllers.lf6_controller import _LF6Worker
    from tests.test_spectrum_panel_controls import _FakeSpectrumController
    from ui.spectrum_panel import SpectrumPanel
    monkeypatch.setenv('SPECTRALSWEEP_HISTORY_PATH',str(tmp_path/'history.sqlite'))
    app=QApplication.instance() or QApplication([])
    controller=_FakeSpectrumController();controller.identity=setup.identity
    panel=SpectrumPanel(controller)
    worker=_LF6Worker();worker.connect_instrument(True,'lightfield')
    worker._setup=setup;worker._adapter=setup;worker._backend='winspec_ingaas';worker._identity=setup.identity
    worker.acquisition_settings_readback.connect(panel._on_acquisition_readback)
    worker.spectrum_ready.connect(panel._on_spectrum_ready)
    errors=[];worker.error.connect(errors.append)
    try:
        controller.connected.emit([])
        assert panel._exposure.isEnabled() and panel._accumulations.isEnabled()
        assert panel._exposure.minimum()==10 and panel._exposure.maximum()==1000
        assert panel._accumulations.maximum()==100
        assert not panel._run_1d_btn.isEnabled()
        worker.apply_settings(300,1300,2);worker.acquire_single()
        assert not errors
        snap=panel._last_acquisition_snapshot
        assert snap['native_capture']['raw_frames']==[[60000]*512,[40000]*512]
        assert snap['raw_accumulated_counts']==[100000]*512
        panel.save_current(tmp_path/'batch.csv')
        sidecar=json.loads((tmp_path/'batch.csv.experiment.metadata.json').read_text())
        saved=sidecar['settings']['requested']['acquisition_time_snapshot']
        assert saved['native_capture']['raw_frames']==[[60000]*512,[40000]*512]
        assert saved['raw_accumulated_counts']==[100000]*512
    finally:panel.close()
