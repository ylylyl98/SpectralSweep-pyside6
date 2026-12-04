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
    assert requests == [(1000, 100)]  # first center of the sparse 300 g/mm plan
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


def _plan_frames():
    """Physically consistent lamp frames for the sparse 300 g/mm plan (real reference file)."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    import test_auto_physical_calibration as helper
    from app.auto_physical_calibration import sweep_plan
    strict, extended = helper.reference_lines(helper.REFERENCE), helper.extended_reference_lines(helper.REFERENCE)
    centers = sweep_plan(GRATING)['centers']
    frames = []
    for center in centers:
        if center in (1000, 1100):  # unambiguous first-order frames bootstrap the geometry
            lines = helper.lines_in_view([line + (1,) for line in strict], center,
                                         rng=np.random.default_rng(helper.STRICT_SEEDS[int(center)]))
            frame = helper.make_frame(center, lines)
        else:
            frame = helper.make_frame(center, helper.lines_in_view(extended, center))
        frame['context'] = dict(frame['context'], grating=GRATING)
        frame.update(acquisition_backend='winusb_local', exposure_range_ms=[10, 1000], winspec_datatype=3)
        frame.pop('requested_center_nm')
        frames.append(frame)
    return centers, frames


def test_local_wizard_saves_validated_physical_model_from_sparse_sweep_and_applies_at_any_center(wizard, monkeypatch):
    from ui.broad_calibration_dialog import QTimer

    centers, frames = _plan_frames()
    assert len(centers) == 8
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
    broad.grating_ready(GRATING)
    for center, lamp_frame in zip(centers, frames):
        assert requests[-1] == (center, 1000)
        broad.frame_collected(lamp_frame)
    if not finished:
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(20000)
        loop.exec()
    assert finished == [True], broad.result.text()
    wizard.save_callback.assert_called_once()  # physical model only: the dense broad record is not built
    record = wizard.save_callback.call_args.args[0]
    assert record['kind'] == 'sp500i_physical_grating_model' and record['validation_scheme'] == 'heldout_centers_v1'
    assert {row['center_nm'] for row in record['checks']} == {1100., 1250., 1400.}
    assert 'Physical grating model saved' in broad.result.text()
    assert 'extrapolat' not in broad.result.text().lower()
    for center in (800., 1075., 1750.):  # inside, between and outside the swept span: same calibrated axis
        axis, mask = calibrated_axis(record, dict(frames[3]['context'], center_nm=center))
        assert mask.all() and np.all(np.diff(axis) < 0)
    assert calibrated_axis(record, dict(frames[3]['context'], center_nm=0.)) is None
