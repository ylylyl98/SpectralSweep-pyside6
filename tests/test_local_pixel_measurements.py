import csv
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from app.devices.aps100_attodry1000_adapter import MockAPS100Adapter
from app.devices.winusb_ingaas import LocalWinUSBScanCancelled
from app.engine.mcd2100_worker import MCD2100Worker
from tests.test_mcd_workflow import _LF6Controller, _MagnetController, _Rotation, _RotationController, _workflow_params
from tests.test_mcd2100_workflow import _ContinuousClock, _ContinuousFakeController, _safe_snapshot
from tests.test_motion_sweep import _FakeStageController, _worker_params
from ui.mcd2100_panel import _LightFieldRotationService
from ui.mcd_panel import _ContinuousMCDWorker
from ui.power_sweep_panel import _PowerSweepWorker


class _PixelSpectrum:
    def __init__(self, *, mismatched=False):
        self.axis = np.arange(1, 513, dtype=float)
        self.counts = self.axis * 2
        self.mismatched = mismatched

    def calibration_wavelengths(self, force=False):
        return self.axis.copy()

    def acquire(self):
        return self.axis + int(self.mismatched), self.counts.copy()


def _local_winusb_controller(*, calibrated=False, mismatched=False):
    controller = _LF6Controller(_PixelSpectrum(mismatched=mismatched))
    controller.local_winusb_active = True
    controller.scan_axis_unit = "pixel"

    def configure(**_):
        if calibrated:
            controller.adapter.axis = 800 + controller.adapter.axis / 4
            controller.scan_axis_unit = "nm"
        return {"axis_unit": controller.scan_axis_unit}

    controller.configure_for_acquisition = Mock(side_effect=configure)
    return controller


def _check_local_rows(path, axis_unit):
    with Path(path).open(newline="", encoding="utf-8") as stream:
        header, *rows = list(csv.reader(stream))
    expected = ([f"pixel_{i}" for i in range(1, 513)] if axis_unit == "pixel"
                else [f"{800 + i / 4:.4f}" for i in range(1, 513)])
    assert header[-512:] == expected
    assert len(rows) >= 2
    for row in rows:
        assert len(row) == len(header)
        assert list(map(float, row[-512:])) == list(range(2, 1025, 2))


@pytest.mark.parametrize("point_pairing", [False, True])
@pytest.mark.parametrize("axis_unit", ["pixel", "nm"])
def test_mcd1000_records_local_axis_in_each_mode(tmp_path, point_pairing, axis_unit):
    magnet = MockAPS100Adapter(time_scale=6.0)
    magnet.connect()
    detector = _local_winusb_controller(calibrated=axis_unit == "nm")
    params = _workflow_params(str(tmp_path))
    if point_pairing:
        params.update(acquisition_mode="point_pairing", point_hold_s=0, point_step_t=.02)
    worker = _ContinuousMCDWorker(params, _MagnetController(magnet), detector,
                                  _RotationController(_Rotation()), None)
    plotted_units = []
    worker.spectral_axis.connect(plotted_units.append)
    result = worker._run()
    path = Path(result["csv_path"])
    _check_local_rows(path, axis_unit)
    assert json.loads(path.with_suffix(".meta.json").read_text())["axis_unit"] == axis_unit
    assert plotted_units == [axis_unit]
    assert detector.configure_for_acquisition.call_args.kwargs["stop_event"] is worker._stop


@pytest.mark.parametrize("point_pairing", [False, True])
@pytest.mark.parametrize("axis_unit", ["pixel", "nm"])
def test_mcd2100_exports_local_axis_and_emits_structured_plot_data(tmp_path, point_pairing, axis_unit):
    if point_pairing:
        controller = _ContinuousFakeController([])

        def read_snapshot():
            snapshot = _safe_snapshot(controller.target)
            snapshot.status.backend_details["h_state"] = "IDLE"
            return controller._handle("read", snapshot)

        controller.read_snapshot_async = read_snapshot
    else:
        fields = ([_safe_snapshot(0.)] * 5 + [_safe_snapshot(field) for field in
                  (0., .004, .006, .006, .01, .01, .01)])
        controller = _ContinuousFakeController(fields)
    detector = _local_winusb_controller(calibrated=axis_unit == "nm")
    optical = _LightFieldRotationService(detector, _RotationController(_Rotation()))
    clock = _ContinuousClock()
    worker = MCD2100Worker(controller, optical, 0, .01, [0, 90], tmp_path,
                           point_pairing=point_pairing, point_stable_s=0,
                           lf_center_nm=800, lf_exposure_ms=100, lf_frames=1,
                           poll_interval_s=.01, clock=clock, sleep=clock.sleep)
    events = []
    worker.set_callbacks(spectrum_event=events.append)
    result = worker.run()
    assert result["status"] == "COMPLETED", result
    _check_local_rows(result["csv_path"], axis_unit)
    assert json.loads(Path(result["metadata_path"]).read_text())["axis_unit"] == axis_unit
    assert len(events) == result["spectra_written"]
    assert all(event["axis_unit"] == axis_unit for event in events)
    assert detector.configure_for_acquisition.call_args.kwargs["stop_event"] is worker.stop_event


@pytest.mark.parametrize("motion_axes", [False, True])
@pytest.mark.parametrize("axis_unit", ["pixel", "nm"])
def test_motion_exports_local_axis_and_emits_each_spectrum(tmp_path, motion_axes, axis_unit):
    detector = _local_winusb_controller(calibrated=axis_unit == "nm")
    params = _worker_params(str(tmp_path), "stage")
    if motion_axes:
        params["motion_axes"] = {"stage": {"mode": "sweep", "values": [1, 2]}}
    worker = _PowerSweepWorker(params, _FakeStageController(), None, None, detector, None)
    spectra = []
    plotted_units = []
    worker.spectrum.connect(lambda axis, _counts: spectra.append(axis.tolist()))
    worker.spectral_axis.connect(plotted_units.append)
    worker._run_sweep(worker._p)
    _check_local_rows(tmp_path / "motion_stage.csv", axis_unit)
    assert spectra == [detector.adapter.axis.tolist()] * 2
    assert plotted_units == [axis_unit]
    assert detector.configure_for_acquisition.call_args.kwargs["stop_event"] is worker._stop
    if motion_axes:
        assert json.loads((tmp_path / "motion_stage_manifest.json").read_text())["axis_unit"] == axis_unit


def test_motion_rejects_mismatched_pixel_axis_before_writing_row(tmp_path):
    detector = _local_winusb_controller(mismatched=True)
    params = _worker_params(str(tmp_path), "stage")
    worker = _PowerSweepWorker(params, _FakeStageController(), None, None, detector, None)
    with pytest.raises(RuntimeError, match="expected detector pixel axis"):
        worker._run_sweep(worker._p)
    assert len((tmp_path / "motion_stage.csv").read_text().splitlines()) == 1


def test_motion_does_not_fall_back_to_raw_pixels_after_local_calibration(tmp_path):
    detector = _local_winusb_controller(calibrated=True)
    detector.setup = SimpleNamespace(get_wavelength_calibration=Mock(return_value=np.arange(1, 513)))
    detector.adapter.calibration_wavelengths = Mock(side_effect=RuntimeError("Prepared spectral axis failed"))
    params = _worker_params(str(tmp_path), "stage")
    worker = _PowerSweepWorker(params, _FakeStageController(), None, None, detector, None)
    with pytest.raises(RuntimeError, match="Prepared spectral axis failed"):
        worker._run_sweep(worker._p)
    detector.setup.get_wavelength_calibration.assert_not_called()
    assert not (tmp_path / "motion_stage.csv").exists()


@pytest.mark.parametrize("ordinary_stop", [False, True])
def test_motion_distinguishes_local_stop_from_transport_failure(tmp_path, ordinary_stop):
    detector = _local_winusb_controller(calibrated=True)
    params = _worker_params(str(tmp_path), "stage")
    worker = _PowerSweepWorker(params, _FakeStageController(), None, None, detector, None)
    errors = []
    worker.error.connect(errors.append)

    def capture():
        worker.request_stop()
        if ordinary_stop:
            raise LocalWinUSBScanCancelled("Scan stopped")
        raise RuntimeError("Native cleanup/ownership unresolved")

    detector.adapter.acquire = capture
    worker.run()
    assert errors == ([] if ordinary_stop else ["Spectrometer acquisition failed: Native cleanup/ownership unresolved"])
    assert len((tmp_path / "motion_stage.csv").read_text().splitlines()) == 1
