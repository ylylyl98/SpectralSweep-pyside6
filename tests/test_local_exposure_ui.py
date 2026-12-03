import numpy as np
import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QDoubleSpinBox

from app.auto_wavelength_calibration import exposure_retry
from ui.local_exposure import ExposureEditor
from ui.megasweep_panel import OpticalCondition, _OpticalSequenceWidget, _format_exposure_seconds_token
from ui.presets_panel import _detector_exposure_ms
from ui.settings_panel import SettingsPanel
from utils.config import cfg
from utils.filename_builder import format_exposure_token


FRACTIONAL = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local',
              'device_instance': 'local-detector', 'exposure_min_ms': .025, 'exposure_max_ms': 5000.,
              'exposure_step_ms': .001, 'exposure_decimals': 3, 'max_accumulations': 100}


class Detector(QObject):
    connected = Signal(list)
    disconnected = Signal()
    settings_applied = Signal()
    error = Signal(str)

    def __init__(self):
        super().__init__()
        self.backend = 'lightfield'
        self.is_connected = True
        self.identities = {'lightfield': {'backend': 'lightfield'}}
        self.settings = []

    def measurement_backend_identity(self, backend):
        return self.identities.get(backend)

    def switch(self, backend):
        self.backend = backend
        self.connected.emit([])

    def apply_settings(self, **settings):
        self.settings.append(settings)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    return QApplication.instance() or QApplication([])


def test_exposure_editor_restores_nonlocal_recipe_and_old_integer_ui(app, monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'local_winusb_exposure_ms', None)
    detector = Detector()
    spin = QDoubleSpinBox()
    spin.setDecimals(1)
    spin.setRange(1., 600000.)
    spin.setValue(232.1)
    binding = ExposureEditor(spin, detector)
    detector.identities['winspec_ingaas'] = FRACTIONAL
    detector.switch('winspec_ingaas')
    assert (spin.decimals(), spin.minimum(), spin.maximum(), spin.singleStep()) == (3, .025, 5000., .001)
    spin.setValue(.127)
    detector.switch('lightfield')
    assert (spin.decimals(), spin.minimum(), spin.maximum(), spin.value()) == (1, 1., 600000., 232.1)
    detector.switch('winspec_ingaas')
    assert spin.value() == .127
    integer = {key: value for key, value in FRACTIONAL.items() if key not in ('exposure_decimals', 'exposure_step_ms')}
    detector.identities['winspec_ingaas'] = {**integer, 'exposure_min_ms': 10, 'exposure_max_ms': 1000}
    detector.switch('winspec_ingaas')
    assert (spin.decimals(), spin.minimum(), spin.maximum(), spin.singleStep()) == (0, 10., 1000., 1.)
    assert binding.capability[1].accepts(spin.value())


def test_settings_apply_keeps_a_separate_local_default(app, monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'local_winusb_exposure_ms', None)
    monkeypatch.setattr(cfg.lf6, 'exposure_ms', 210.)
    detector = Detector()
    page = SettingsPanel(detector)
    detector.identities['winspec_ingaas'] = FRACTIONAL
    detector.switch('winspec_ingaas')
    page._exposure.setValue(.127)
    page._on_apply_lf6()
    assert cfg.lf6.exposure_ms == 210. and cfg.lf6.local_winusb_exposure_ms == .127
    assert detector.settings[-1]['exposure_ms'] == .127
    detector.switch('lightfield')
    page._on_apply_lf6()
    assert detector.settings[-1]['exposure_ms'] == 210.


def test_2d_sequence_preserves_unconnected_local_recipe_and_uses_parked_detector(app, monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'winspec_acquisition_backend', 'winusb_local')
    detector = Detector()
    widget = _OpticalSequenceWidget(controller=detector)
    widget.set_conditions([OpticalCondition(True, 'PIXIS', 730., 120., 1, 'lightfield'),
                           OpticalCondition(True, 'InGaAs', 1100., .127, 1, 'winspec_ingaas')])
    assert widget.conditions()[1].exposure_ms == .127
    detector.identities['winspec_ingaas'] = FRACTIONAL
    detector.switch('lightfield')
    assert widget._table.cellWidget(0, 3).decimals() == 1
    assert widget._table.cellWidget(1, 3).decimals() == 3
    assert widget._table.cellWidget(1, 3).value() == .127
    assert [item.exposure_ms for item in widget.conditions()] == [120., .127]


@pytest.mark.parametrize('configured_backend', ['lightfield', 'winspec_ingaas'])
def test_2d_current_setup_restores_legacy_fractional_recipe_only_on_local_connection(app, monkeypatch, configured_backend):
    monkeypatch.setattr(cfg.lf6, 'winspec_acquisition_backend', 'winusb_local')
    monkeypatch.setattr(cfg.lf6, 'backend', configured_backend)
    monkeypatch.setattr(cfg.lf6, 'exposure_ms', 245.)
    detector = Detector()
    detector.is_connected = False  # Real controller still reports its initial LightField backend.
    widget = _OpticalSequenceWidget(controller=detector)
    widget.set_conditions([OpticalCondition(True, 'Current', 1100., .127, 1).as_dict()])
    assert widget.raw_conditions()[0]['local_winusb_exposure_ms'] == .127
    detector.is_connected = True
    detector.switch('lightfield')
    assert widget.conditions()[0].exposure_ms == 245.
    detector.identities['winspec_ingaas'] = FRACTIONAL
    detector.switch('winspec_ingaas')
    assert widget.first_editors()[0].value() == .127
    assert widget.conditions()[0].exposure_ms == .127


def test_2d_current_setup_session_keeps_independent_pixis_and_local_exposures(app, monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'winspec_acquisition_backend', 'winusb_local')
    monkeypatch.setattr(cfg.lf6, 'backend', 'lightfield')
    first = Detector()
    widget = _OpticalSequenceWidget(controller=first)
    widget.set_conditions([OpticalCondition(True, 'Current', 1100., 120., 1)])
    first.identities['winspec_ingaas'] = FRACTIONAL
    first.switch('winspec_ingaas')
    widget.first_editors()[0].setValue(.127)
    session = widget.raw_conditions()
    assert session[0]['exposure_ms'] == .127
    assert (session[0]['normal_exposure_ms'], session[0]['local_winusb_exposure_ms']) == (120., .127)

    restored_detector = Detector()
    restored_detector.is_connected = False
    restored = _OpticalSequenceWidget(controller=restored_detector)
    restored.set_conditions(session)
    restored._duplicate_selected()
    assert [row['local_winusb_exposure_ms'] for row in restored.raw_conditions()] == [.127, .127]
    restored_detector.is_connected = True
    restored_detector.switch('lightfield')
    assert [row.exposure_ms for row in restored.conditions()] == [120., 120.]
    restored_detector.identities['winspec_ingaas'] = FRACTIONAL
    restored_detector.switch('winspec_ingaas')
    assert [row.exposure_ms for row in restored.conditions()] == [.127, .127]
    restored_detector.switch('lightfield')
    assert [row.exposure_ms for row in restored.conditions()] == [120., 120.]


def test_dual_gate_recipe_distinguishes_detector_default_and_explicit_exposure():
    meta = {'spectrometer_defaults': {'Exposure Time (ms)': 200.}, 'active_detector_setup': 'winspec_ingaas',
            'local_winusb_exposure_ms': .127}
    assert _detector_exposure_ms(meta, {}) == .127
    assert _detector_exposure_ms(meta, {'Measurement setup': 'PIXIS'}) == 200.
    assert _detector_exposure_ms(meta, {'Measurement setup': 'WinSpec', 'Exposure Time (ms)': .036}) == .036


def test_calibration_retry_uses_advertised_fractional_quantum():
    clipped = {**FRACTIONAL, 'counts': np.full(512, 63000), 'winspec_datatype': 3}
    assert exposure_retry(clipped, .127, 0) == .031
    assert exposure_retry(clipped, .032, 1) == .025
    assert exposure_retry(clipped, .025, 2) is None
    dark = {**clipped, 'counts': np.zeros(512)}
    assert exposure_retry(dark, .127, 0) == .508
    with pytest.raises(ValueError, match='outside the Local WinUSB recipe'):
        exposure_retry(dark, .1275, 0)


def test_exposure_filename_preserves_microsecond_resolution():
    assert _format_exposure_seconds_token(.127) == '0.000127'
    assert _format_exposure_seconds_token(4999.999) == '4.999999'
    assert format_exposure_token(.127, 3) == '0.000127sx3'
    assert format_exposure_token(4999.999, 1) == '4.999999sx1'
