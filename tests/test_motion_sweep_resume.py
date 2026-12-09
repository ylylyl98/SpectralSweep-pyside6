import csv
import json
import time
from unittest.mock import Mock

import pytest

from tests.test_motion_sweep import _FakeLF6Controller, _FakeStageController, _worker_params
from PySide6.QtWidgets import QApplication, QMessageBox
from app.experiment_metadata import ExperimentMetadataService
from app.motion_sweep_resume import InterruptedMotionSweep
from ui.power_sweep_panel import PowerSweepPanel
from utils.config import cfg


def wait_for_sweep(panel):
    deadline = time.monotonic() + 10
    while panel._thread is not None and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert panel._thread is None


@pytest.mark.parametrize("reopen_panel", [False, True])
def test_continue_appends_original_csv_and_finishes_same_experiment(tmp_path, monkeypatch, reopen_panel):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("SPECTRALSWEEP_HISTORY_PATH", str(tmp_path / "history.sqlite"))
    monkeypatch.setattr(cfg.filename, "base_out", str(tmp_path))
    monkeypatch.setattr("ui.power_sweep_panel.ensure_sensor_readout", lambda *a, **kw: True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(str(a[-1])))
    folder = tmp_path / "sample" / "motion_sweep"
    stage, detector = _FakeStageController(), _FakeLF6Controller()
    detector.configure_for_acquisition = Mock()
    capture = detector.adapter.acquire()
    detector.adapter.acquire = Mock(side_effect=[capture, RuntimeError("camera interrupted"),
                                                RuntimeError("camera still unavailable"), capture])
    panel = PowerSweepPanel(lf6_ctrl=detector, stage_ctrl=stage)
    panel._devid_edit.setText("sample")
    params = _worker_params(str(folder), "stage")
    params.update(device_id="sample", motion_axes={"stage": {"mode": "sweep", "values": [1, 2]}})
    try:
        panel._start_sweep(params)
        wait_for_sweep(panel)
        metadata = panel._interrupted_path
        interrupted = InterruptedMotionSweep.load(metadata)
        assert interrupted.completed == 1
        prefix = interrupted.csv_path.read_bytes()
        stage.adapter.moves.clear()
        if reopen_panel:
            panel.close()
            panel = PowerSweepPanel(lf6_ctrl=detector, stage_ctrl=stage)
            panel._devid_edit.setText("sample")
        panel._continue_btn.click()
        wait_for_sweep(panel)
        assert interrupted.csv_path.read_bytes() == prefix
        assert InterruptedMotionSweep.load(metadata).completed == 1
        stage.adapter.moves.clear()
        panel._continue_btn.click()
        wait_for_sweep(panel)
        assert stage.adapter.moves == [2, 7]
        assert list(folder.glob("*.csv")) == [interrupted.csv_path]
        assert interrupted.csv_path.read_bytes().startswith(prefix)
        with interrupted.csv_path.open(encoding="utf-8", newline="") as stream:
            assert [row["sequence"] for row in csv.DictReader(stream)] == ["1", "2"]
        assert list(folder.glob("*.experiment.metadata.json")) == [metadata]
        saved = ExperimentMetadataService.load_metadata(metadata)
        assert saved["status"] == "completed"
        assert saved["interruptions"][0]["next_point"] == 2
        assert saved["interruptions"][0]["result"]["error"]["message"] == "camera interrupted"
        assert [item["next_point"] for item in saved["interruptions"]] == [2, 2]
        assert json.loads(interrupted.manifest_path.read_text())["status"] == "complete"
        with pytest.raises(ValueError, match="failed or stopped"):
            InterruptedMotionSweep.load(metadata)
    finally:
        panel.shutdown()
        panel.close()


def test_refuses_changed_csv_before_appending(tmp_path):
    path = tmp_path / "scan.csv"
    entries = [{"sequence": i, "condition_index": 0, "repeat": 1, "targets": {"rot2": i}}
               for i in (1, 2)]
    plan = {"axis_order": ["rot2"], "axes": {"rot2": {"mode": "sweep"}}, "entries": entries}
    manifest = {**plan, "entries": [dict(e, condition_index=1) for e in entries]}
    resume = InterruptedMotionSweep(tmp_path / "run.json", tmp_path / "plan.json", path, {}, manifest, 1, "")
    headers = ["sequence", "700.0000"]
    for contents, error in [
        ("sequence,701.0000\n1,54\n", "calibration"),
        ("sequence,700.0000\n", "row count"),
        ("sequence,700.0000\n2,54\n", "out of sequence"),
        ("sequence,700.0000\n1,54", "unfinished row"),
    ]:
        path.write_bytes(contents.encode())
        with pytest.raises(ValueError, match=error):
            resume.verify_output(plan, headers)
        assert path.read_bytes() == contents.encode()
