from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from unittest.mock import Mock, patch

import ui.bfp_panel_integrated as bfp_ui
from ui.bfp_panel_integrated import BFPPanel, _BRCWidget, _FRCWidget, _input_identity
from utils.bfp_io import load_full_image_csv, save_binned_csv, save_full_image_csv
from utils.mock_lf6 import MockAdapter, MockLF6Setup


class BFPMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "DeviceA" / "inputs"
        self.root.mkdir(parents=True)
        wl = np.linspace(700, 704, 5)
        save_binned_csv(self.root / "sample.csv", wl, np.arange(5, dtype=float) + 2)
        save_binned_csv(self.root / "background.csv", wl, np.arange(5, dtype=float) + 1)
        # The production full-image loader requires at least four monotonic
        # samples on each interpolation axis.
        y = np.arange(4, dtype=float)
        image = np.arange(20, dtype=float).reshape(4, 5) + 1
        save_full_image_csv(self.root / "sample_full.csv", wl, y, image)
        save_full_image_csv(self.root / "background_full.csv", wl, y, image / 2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_compute_input_identity_changes_when_source_content_changes(self):
        sample = self.root / "sample.csv"
        before = _input_identity(sample, "sample")
        sample.write_text("changed\n", encoding="utf-8")
        after = _input_identity(sample, "sample")
        self.assertNotEqual(before["sha256"], after["sha256"])
        self.assertEqual(before["role"], "sample")

    def test_lightfield_full_sensor_bfp_frame_roundtrips_with_numeric_axes(self):
        setup = MockLF6Setup(n_pixels=5, simulate_delay=False)
        setup._sensor_height = 4
        snapshot = setup.prepare_sensor_readout({"mode": "full_sensor"})
        prepare = Mock(return_value=snapshot)
        ctrl = SimpleNamespace(is_connected=True, backend="lightfield", adapter=MockAdapter(setup),
                               prepare_sensor_for_acquisition=prepare, local_winusb_active=False)
        worker = bfp_ui._AcquireWorker(ctrl, "Full sensor", 850, 100, 1, 2, False, False)
        records, errors = [], []
        worker.result.connect(records.append)
        worker.error.connect(errors.append)
        worker.run()
        self.assertEqual(errors, [])
        prepare.assert_called_once_with(mode="2d")
        record, = records
        self.assertEqual(record.mode, "full")
        self.assertEqual(record.data.shape, (4, 5))
        np.testing.assert_array_equal(record.y_axis, np.arange(1, 5))
        owner = SimpleNamespace(_next_base_path=lambda: self.root / "frame",
                                _experiment_run=Mock(metadata={"status": "running"}), _refresh_preview=Mock())
        path = BFPPanel._save_record_csv(owner, record)
        self.assertTrue(path.read_bytes().startswith(b"0.00000000,"))
        saved = load_full_image_csv(path)
        np.testing.assert_allclose(saved.wl, record.wls, rtol=0, atol=5e-9)
        np.testing.assert_array_equal(saved.y, record.y_axis)
        np.testing.assert_allclose(saved.image, record.data, rtol=0, atol=5e-9)

    def test_local_usb_bin_all_averages_spectra_by_pixel(self):
        pixels = np.arange(1, 513)
        adapter = SimpleNamespace(calibration_wavelengths=lambda: pixels,
                                  acquire=Mock(side_effect=[(pixels, pixels + offset) for offset in (0, 2, 4)]))
        ctrl = SimpleNamespace(is_connected=True, backend="winspec_ingaas", adapter=adapter,
                               local_winusb_active=True, scan_axis_unit="pixel", configure_for_acquisition=Mock())
        worker = bfp_ui._AcquireWorker(ctrl, "Bin all", 1200, 100, 1, 2, True, True)
        output, errors = [], []
        worker.result.connect(output.append)
        worker.error.connect(errors.append)
        worker.run()
        self.assertEqual(errors, [])
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0].mode, "binned")
        self.assertEqual(output[0].axis_unit, "pixel")
        self.assertEqual(len(output[0].acquisition_ids), 2)
        np.testing.assert_array_equal(output[0].wls, pixels)
        np.testing.assert_array_equal(output[0].data, pixels + 3)

    def test_binned_pixel_background_and_export_preserve_units(self):
        widget = _BRCWidget()
        self.addCleanup(widget.close)
        sample, background = self.root / "pixels.csv", self.root / "pixel_bg.csv"
        pixels = np.arange(1, 513)
        save_binned_csv(sample, pixels, pixels * 2, "pixel")
        widget._sample_edit.setText(str(sample))
        widget._bg_edit.setText(str(self.root / "background.csv"))
        widget.compute()
        self.assertIn("different spectral axis units", widget._info_lbl.text())
        save_binned_csv(background, pixels, pixels, "pixel")
        widget._bg_edit.setText(str(background))
        widget.compute()
        self.assertEqual(widget._rc_processing_context["result"]["pixel"], pixels.tolist())
        widget.save_csv()
        exported = next(self.root.glob("pixels_*.csv"))
        self.assertEqual(exported.read_text().splitlines()[0], "pixel,intensity")

    def test_local_usb_bin_all_uses_calibrated_axis_from_preparation(self):
        wavelength = np.linspace(1140, 1185, 450)
        counts = np.arange(wavelength.size) + 30
        adapter = SimpleNamespace(calibration_wavelengths=Mock(return_value=wavelength),
                                  acquire=Mock(return_value=(wavelength.copy(), counts)))
        ctrl = SimpleNamespace(is_connected=True, backend='winspec_ingaas', adapter=adapter,
                               local_winusb_active=True, scan_axis_unit='pixel')
        ctrl.configure_for_acquisition = lambda **recipe: setattr(ctrl, 'scan_axis_unit', 'nm')
        worker = bfp_ui._AcquireWorker(ctrl, 'Bin all', 1175, 100, 1, 1, False, False)
        records, errors = [], []
        worker.result.connect(records.append)
        worker.error.connect(errors.append)
        worker.run()
        self.assertEqual(errors, [])
        self.assertEqual(records[0].axis_unit, 'nm')
        np.testing.assert_array_equal(records[0].wls, wavelength)
        np.testing.assert_array_equal(records[0].data, counts)
        adapter.calibration_wavelengths.assert_called_once()

    def _sidecar(self, kind):
        paths = sorted(self.root.glob("*.experiment.metadata.json"))
        matching = []
        for path in paths:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["experiment_type"] == kind:
                matching.append((path, data))
        return matching

    def test_bfp_settings_are_scrollable_and_do_not_force_tall_main_window(self):
        panel = BFPPanel()
        self.addCleanup(panel.deleteLater)
        self.assertTrue(panel._settings_scroll.widgetResizable())
        self.assertEqual(
            panel._settings_scroll.horizontalScrollBarPolicy(),
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self.assertLess(panel.minimumSizeHint().height(), 950)

    def test_restoring_collapsed_display_recovers_acquired_data_tabs(self):
        panel = BFPPanel()
        self.addCleanup(panel.close)
        panel.resize(1000, 750)
        panel.restore_session_state({"splitter_sizes": [360, 0]})
        panel.show()
        self.app.processEvents()
        self.assertGreaterEqual(panel._splitter.sizes()[1], 320)
        self.assertTrue(panel._tabs.isVisible())
        # Dragging the separator all the way across must not hide the plot again.
        panel._splitter.setSizes([1000, 0])
        self.app.processEvents()
        self.assertGreaterEqual(panel._splitter.sizes()[1], 320)

    def test_binned_png_only_gets_sidecar_and_csv_png_share_one_id(self):
        widget = _BRCWidget()
        widget._sample_edit.setText(str(self.root / "sample.csv"))
        widget._bg_edit.setText(str(self.root / "background.csv"))
        widget.compute()
        self.assertEqual(self._sidecar("bfp_binned_rc"), [])
        widget.save_png()
        records = self._sidecar("bfp_binned_rc")
        self.assertEqual(len(records), 1)
        png_only = records[0][1]
        self.assertEqual([item["role"] for item in png_only["files"] if item["role"] != "metadata"], ["figure"])
        widget.save_csv()
        records = self._sidecar("bfp_binned_rc")
        self.assertEqual(len(records), 1)
        data = records[0][1]
        self.assertEqual({item["role"] for item in data["files"]}, {"metadata", "figure", "processed"})
        widget.close()

    def test_binned_rc_mode_restores_as_sample_setting(self):
        widget = _BRCWidget()
        widget._mode_combo.setCurrentText("subtract")
        state = widget.capture_session_state()
        widget._mode_combo.setCurrentText("division")
        widget.restore_session_state(state)
        self.assertEqual(widget._mode_combo.currentText(), "subtract")
        widget.close()

    def test_recompute_invalidates_processing_context(self):
        widget = _BRCWidget()
        widget._sample_edit.setText(str(self.root / "sample.csv"))
        widget._bg_edit.setText(str(self.root / "background.csv"))
        widget.compute(); widget.save_png()
        first = self._sidecar("bfp_binned_rc")[0][1]["experiment_id"]
        widget.compute(); widget.save_png()
        ids = {data["experiment_id"] for _, data in self._sidecar("bfp_binned_rc")}
        self.assertEqual(len(ids), 2)
        self.assertIn(first, ids)
        widget.close()

    def test_failed_first_export_retains_failed_sidecar(self):
        widget = _BRCWidget()
        widget._sample_edit.setText(str(self.root / "sample.csv"))
        widget._bg_edit.setText(str(self.root / "background.csv"))
        widget.compute()
        with patch.object(bfp_ui, "_save_figure_atomic", side_effect=OSError("disk full")):
            widget.save_png()
        records = self._sidecar("bfp_binned_rc")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][1]["status"], "failed")
        self.assertEqual(records[0][1]["result"]["error"]["message"], "disk full")
        widget.close()

    def test_full_sensor_csv_and_png_share_one_id(self):
        widget = _FRCWidget()
        widget._sample_edit.setText(str(self.root / "sample_full.csv"))
        widget._bg_edit.setText(str(self.root / "background_full.csv"))
        widget.compute(); widget.save_csv(); widget.save_png()
        records = self._sidecar("bfp_full_sensor_rc")
        self.assertEqual(len(records), 1)
        data = records[0][1]
        self.assertEqual({item["role"] for item in data["files"]}, {"metadata", "processed", "figure"})
        widget.close()

    def test_legacy_and_numeric_frames_align_the_same_detector_rows(self):
        old = self.root / "sample_full.csv"
        frame = load_full_image_csv(old)
        new = self.root / "numeric.csv"
        bfp_ui.save_sensor_frame_csv(new, frame.wl, frame.image)
        widget = _FRCWidget()
        self.addCleanup(widget.close)
        for sample, background, offset in ((new, old, 1), (old, new, -1)):
            widget._sample_edit.setText(str(sample))
            widget._bg_edit.setText(str(background))
            widget.compute()
            np.testing.assert_array_equal(widget._bg_data.image, frame.image)
            self.assertEqual(widget._rc_processing_context["processing"]["background_row_offset"], offset)


if __name__ == "__main__":
    unittest.main()
