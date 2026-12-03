from unittest.mock import Mock

import numpy as np
import pytest
from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication

from app.wavelength_calibration import calibrated_axis
from ui.wavelength_calibration_dialog import WavelengthCalibrationDialog


GRATING = '[750nm,300][1][0]'
IDENTITY = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local'}


@pytest.fixture
def wizard(monkeypatch):
    app = QApplication.instance() or QApplication([])
    from utils.config import cfg, LF6Config
    monkeypatch.setattr(cfg, 'lf6', LF6Config())
    dialog = WavelengthCalibrationDialog()
    dialog.gratings_provider = lambda: [GRATING]
    dialog.source_confirm.setChecked(True)
    yield dialog
    dialog.close()
    app.processEvents()


def test_fixed_local_wizard_uses_100_ms_and_reports_temperature_policy(wizard):
    wizard.set_detector_identity(dict(IDENTITY, fixed_exposure_ms=100))
    assert 'does not verify detector temperature' in wizard.temperature_note.text()
    switches, requests = [], []
    wizard.grating_requested.connect(switches.append)
    wizard.broad_settings_requested.connect(lambda center, ms: requests.append((center, ms)))
    wizard.start_calibration()
    assert switches == [GRATING]
    wizard.broad_dialog.grating_ready(GRATING)
    assert requests == [(900, 100)]
    wizard.broad_dialog.stop_collection()
    wizard.set_detector_identity({'backend': 'winspec_ingaas', 'acquisition_backend': 'pvcam'})
    assert '−100 °C' in wizard.temperature_note.text()


def test_local_sp500i_1200_collection_respects_grating_travel(wizard, monkeypatch):
    from ui.broad_calibration_dialog import BroadCalibrationDialog, QTimer

    dialog = BroadCalibrationDialog(wizard)
    dialog.confirm.setChecked(True)
    monkeypatch.setattr(QTimer, 'singleShot', lambda *_args: None)
    dialog.start_collection()
    context = {'center_nm': 900., 'grating': '[500 nm,1200][0][0]', 'profile': 'bench',
               'output_port': 'SideExit', 'geometry': [512, 1],
               'spectrometer': [{'model': 'SP-500i', 'serial': 'test'}],
               'detector': {'acquisition_backend': 'winusb_local',
                            'device_instance': r'USB\VID_0BD7&PID_A010\TEST'}}
    dialog.frame_collected({'context': context})
    assert dialog.sweep_centers == list(range(950, 1401, 50))
    dialog.close()


def _lamp_frames(requested_centers):
    rng = np.random.default_rng(2374)
    frames, references = [], []
    axis = np.arange(1, 513)
    offsets = [-.006, .004, .005, -.003, .006]
    for requested, offset in zip(requested_centers, offsets):
        center = requested + offset
        # Spaced and non-harmonic synthetic lamp patterns on a known surface.
        line_pixels = np.arange(37, 480, 40) + rng.integers(-5, 6, size=12)
        peaks = 2000 * np.exp(-.5 * ((axis[:, None] - line_pixels[None, :]) / 1.1) ** 2)
        counts = 300 + peaks.sum(axis=1)
        references.extend((center + .505 * (pixel - 256.5), 'Ne I', 100.) for pixel in line_pixels)
        context = {'profile': 'bench', 'grating': GRATING, 'center_nm': center,
                   'output_port': 'SideExit', 'geometry': [512, 1], 'spectrometer': 'sp',
                   'detector': {'acquisition_backend': 'winusb_local', 'device_instance': 'synthetic'}}
        frames.append({'counts': counts.tolist(), 'context': context, 'acquisition_backend': 'winusb_local',
                       'exposure_range_ms': [10, 1000], 'winspec_datatype': 3})
    return frames, references


def test_local_wizard_saves_validated_model_and_applies_at_non_anchor_center(wizard, monkeypatch):
    from ui.broad_calibration_dialog import QTimer

    centers = [900., 950., 1000., 1050., 1100.]
    frames, references = _lamp_frames(centers)
    monkeypatch.setattr('app.wavelength_calibration.reference_lines', lambda _: references)
    monkeypatch.setattr(QTimer, 'singleShot', lambda _delay, callback: callback())
    wizard.set_detector_identity(dict(IDENTITY, exposure_min_ms=10, exposure_max_ms=1000))
    wizard.save_callback = Mock(return_value=True)
    requests, finished = [], []
    loop = QEventLoop()
    wizard.broad_settings_requested.connect(lambda center, ms: requests.append((center, ms)))
    wizard.automatic_finished.connect(finished.append)
    wizard.automatic_finished.connect(loop.quit)
    wizard.start_calibration()
    broad = wizard.broad_dialog
    broad.tolerance.setValue(.05)
    broad.grating_ready(GRATING)
    broad.sweep_centers = centers[1:]
    for center, lamp_frame in zip(centers, frames):
        assert requests[-1] == (center, 1000)
        broad.frame_collected(lamp_frame)
    if not finished:
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(10000)
        loop.exec()
    assert finished == [True], broad.result.text()
    wizard.save_callback.assert_called_once()
    assert 'Calibration saved' in broad.result.text()
    record = wizard.save_callback.call_args.args[0]
    assert [check['requested_center_nm'] for check in record['checks']] == [950, 1050]
    assert [anchor['requested_center_nm'] for anchor in record['anchors']] == [900, 1000, 1100]
    assert record['checks'][1]['context']['center_nm'] == 1049.997
    context = dict(frames[3]['context'], center_nm=1075.)
    wavelengths, mask = calibrated_axis(record, context)
    assert np.allclose(wavelengths, 1075 + .505 * (np.arange(1, 513)[mask] - 256.5), atol=.01)
