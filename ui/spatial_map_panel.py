# ui/spatial_map_panel.py
# ──────────────────────────────────────────────────────────────────────────────
# Spatial map: step the XY scanner over a grid and acquire one spectrum per point.
#
# The scanner outputs belong to the separate DAQ XY Control app.  This panel
# only asks that app to move (controllers/xy_scanner_controller.py) and waits
# for its verified reply, so both apps stay open and usable side by side.
#
# At each point:
#   1. Ask DAQ XY Control to move and wait until it reports the verified position
#   2. Wait the settle time
#   3. Acquire a spectrum (or a paired capture in dual-detector mode)
#   4. Append one CSV row and flush, then update the live map
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import csv
import sys
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import QEvent, QObject, QRectF, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QDoubleSpinBox, QFormLayout, QGraphicsRectItem, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QSplitter, QStackedWidget, QTextEdit, QVBoxLayout, QWidget, QComboBox,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import pyqtgraph as pg
from app.devices.daq_xy_client import XYScannerCancelled, XYScannerError
from app.devices.winusb_ingaas import LocalWinUSBScanCancelled
from app.experiment_metadata import ExperimentMetadataService, instrument_inventory
from app.lightfield_metadata import bind_lightfield_metadata, set_lightfield_context
from app.paired_spectrum_files import PairedSpectrumFiles
from ui.center_follow import follow_actual_center
from ui.local_exposure import ExposureEditor
from ui.plot_factory import create_image_view, create_plot
from ui.sensor_readout_preflight import ensure_sensor_readout
from ui.station_pair_controls import PAIR_LABELS, StationPairControls
from ui.style_roles import set_style_role
from ui.workflow_sections import DisclosureSection
from utils.config import cfg
from utils.filename_builder import sample_folder_name, sanitize_token
from utils.spatial_scan import (
    ScanPoint, axis_edges, axis_values, build_grid, gate_tokens, map_file_stem, pixel_index)
from utils.spectral_axis import spectrum_column_headers

NAN = float("nan")
_SCALAR_COLUMNS = ["point", "ix", "iy", "x_set_V", "y_set_V", "x_read_V", "y_read_V"]


class _StopRequested(Exception):
    pass


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _cell(value) -> str:
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return "nan" if not np.isfinite(number) else f"{number:.6g}"


def _cancelable_sleep(seconds: float, stop_event: threading.Event) -> None:
    if seconds > 0 and stop_event.wait(seconds):
        raise _StopRequested()
    if stop_event.is_set():
        raise _StopRequested()


def scanner_ready_error(state: dict, x_values, y_values) -> str:
    """Explain why a map cannot start for this scanner state, or return ''."""
    if not state.get("connected"):
        return "DAQ XY Control is not connected to the DAQ. Click Connect in that app."
    if not state.get("output_enabled"):
        return "Output is disabled in DAQ XY Control. Turn on Enable output in that app."
    lo, hi = float(state.get("v_min", 0.0)), float(state.get("v_max", 10.0))
    values = np.concatenate([np.asarray(x_values, dtype=float), np.asarray(y_values, dtype=float)])
    if values.min() < lo or values.max() > hi:
        return f"The scan area must stay within {lo:g} to {hi:g} V on both axes."
    return ""


_RDBU = ("#67001f", "#b2182b", "#d6604d", "#f4a582", "#fddbc7", "#f7f7f7",
         "#d1e5f0", "#92c5de", "#4393c3", "#2166ac", "#053061")
_JET = ((0.0, (0, 0, 128)), (0.125, (0, 0, 255)), (0.375, (0, 255, 255)),
        (0.625, (255, 255, 0)), (0.875, (255, 0, 0)), (1.0, (128, 0, 0)))
MAP_COLORMAPS = ("viridis", "RdBu_r", "RdBu", "jet", "turbo", "plasma", "inferno", "magma", "gray")


def map_colormap(name: str) -> pg.ColorMap:
    """Colour map by its usual name; RdBu / jet are defined here so matplotlib is not needed."""
    if name in ("RdBu", "RdBu_r"):
        colours = _RDBU if name == "RdBu" else _RDBU[::-1]
        return pg.ColorMap(np.linspace(0.0, 1.0, len(colours)), [pg.mkColor(c) for c in colours])
    if name == "jet":
        return pg.ColorMap([stop for stop, _ in _JET], [pg.mkColor(*rgb) for _, rgb in _JET])
    if name == "gray":
        return pg.ColorMap([0.0, 1.0], [pg.mkColor(0, 0, 0), pg.mkColor(255, 255, 255)])
    return pg.colormap.get(name)


_LATEST_HINT = "Spectrum of the latest point · click a map pixel to see that point"


class _SpatialMapWorker(QObject):
    """Runs the map in a background QThread."""

    log = Signal(str)
    progress = Signal(int, int)
    point = Signal(object)            # {"ix", "iy", "wl", "counts", "axis_unit", "x", "y"}
    paired_spectra = Signal(object)
    intervention = Signal(str)        # scanner moved by hand; wait for resolve()
    finished = Signal()
    error = Signal(str)

    def __init__(self, params: dict, scanner_ctrl, lf6_ctrl, experiment_run=None, smu_ctrl=None):
        super().__init__()
        self._p = dict(params)
        self._scanner_ctrl = scanner_ctrl
        self._lf6 = lf6_ctrl
        self._smu = smu_ctrl
        self._experiment_run = experiment_run
        self._stop = threading.Event()
        self._decision = threading.Event()
        self._continue_after_intervention = False
        self._local_winusb = (not params.get("station_pair_backend")
                             and bool(getattr(lf6_ctrl, "local_winusb_active", False)))
        self._axis_unit = "nm"
        self.output_path: Path | None = None

    def request_stop(self):
        self._stop.set()
        self._decision.set()
        self.log.emit(f"[{_ts()}] Stop requested — will halt at the current point.")

    def resolve_intervention(self, keep_going: bool):
        self._continue_after_intervention = bool(keep_going)
        if not keep_going:
            self._stop.set()
        self._decision.set()

    @Slot()
    def run(self):
        try:
            self._run_map(self._p)
        except _StopRequested:
            self.log.emit(f"[{_ts()}] Stopped by user.")
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()

    # ── helpers ───────────────────────────────────────────────────────────────
    def _move(self, scanner, target: ScanPoint) -> tuple[float, float]:
        """Move to a point; a manual move in DAQ XY Control asks the user first."""
        while True:
            try:
                return scanner.move_to(target.x, target.y, self._stop)
            except XYScannerCancelled as exc:
                raise _StopRequested() from exc
            except XYScannerError as exc:
                if exc.code == "failed":
                    # The DAQ app could not confirm the position.  Let it read the hardware
                    # again: when the outputs are at the point, only the readback was off.
                    try:
                        measured = scanner.recover(target.x, target.y)
                    except Exception as recover_exc:
                        self.log.emit(f"[{_ts()}] Point {target.index}: the scanner could not be "
                                      f"confirmed on a second readback ({recover_exc}).")
                        raise exc
                    self.log.emit(f"[{_ts()}] Point {target.index}: DAQ XY Control could not verify the "
                                  f"move, but a fresh readback is at the point "
                                  f"({measured[0]:.4f}, {measured[1]:.4f}) V. Continuing. ({exc})")
                    return measured
                if exc.code != "superseded":
                    raise
                self._decision.clear()
                self.intervention.emit(
                    f"The scanner was moved or stopped in DAQ XY Control at point {target.index} "
                    f"({target.x:.4f}, {target.y:.4f}) V.")
                self._decision.wait()
                if self._stop.is_set() or not self._continue_after_intervention:
                    raise _StopRequested() from exc
                self.log.emit(f"[{_ts()}] Resuming at point {target.index}.")

    def _spectral_axis(self, spec, setup):
        detector_axis_only = (self._local_winusb or self._axis_unit == "pixel"
                              or getattr(self._lf6, "backend", None) == "winspec_ingaas")
        try:
            axis = np.asarray(spec.calibration_wavelengths(force=False), dtype=float).ravel()
        except Exception:
            if detector_axis_only:
                raise
            axis = np.array([])
        if not detector_axis_only and axis.size <= 2 and setup is not None:
            try:
                axis = np.asarray(setup.get_wavelength_calibration(), dtype=float).ravel()
            except Exception:
                pass
        if axis.size <= 2 or np.any(~np.isfinite(axis)):
            raise RuntimeError(f"Could not obtain the {self._axis_unit} spectral axis. Aborting.")
        return axis

    def _capture_pair(self, p):
        try:
            return self._lf6.acquire_station_pair(
                p["station_pair_backend"], p["station_pair_recipes"], self._stop, owner="spatial_map")
        except RuntimeError as exc:
            if self._stop.is_set():
                raise _StopRequested() from exc
            raise

    # ── gates ─────────────────────────────────────────────────────────────────
    def _apply_gates(self, p):
        """Ramp Vbg / Vtg (and Vbias when configured) to the requested values."""
        if self._smu is None or not getattr(self._smu, "is_connected", False) or self._smu.device is None:
            raise RuntimeError("Gate voltages are requested but the SMU is not connected.")
        iv, gates = self._smu.device, p["gate_targets"]
        ramp = float(p.get("ramp_step_V", 0.1))
        delay = float(p.get("step_delay_s", ramp / 5.0))
        self.log.emit(f"[{_ts()}] Ramping gates to " + ", ".join(f"{k} {v:g} V" for k, v in gates.items()) + "...")
        iv.set_gates(Vtg=gates["Vtg"], Vbg=gates["Vbg"], ramp_step=ramp, delay_s=delay,
                     stop_cb=self._stop.is_set, stop_exc=_StopRequested)
        if "Vbias" in gates and callable(getattr(iv, "set_bias", None)):
            iv.set_bias(Vbias=gates["Vbias"], ramp_step=float(p.get("vbias_step_V", ramp)), delay_s=delay,
                        stop_cb=self._stop.is_set, stop_exc=_StopRequested)
        _cancelable_sleep(float(p.get("gate_settle_s", 0.05)), self._stop)
        try:
            vbg, vtg = iv.read_current_gates()
            self.log.emit(f"[{_ts()}] Gates applied: Vbg {float(vbg):.4g} V, Vtg {float(vtg):.4g} V (read back).")
        except Exception:
            self.log.emit(f"[{_ts()}] Gates applied.")

    def _return_gates_to_zero(self, p):
        try:
            result = self._smu.device.ramp_all_to_zero(ramp_step=float(p.get("ramp_step_V", 0.1)),
                                                       delay_s=float(p.get("step_delay_s", 0.02)))
            self.log.emit(f"[{_ts()}] Gate return-to-zero: {result}" if result
                          else f"[{_ts()}] Gates returned to 0 V.")
        except Exception as exc:
            self.log.emit(f"[{_ts()}] Gate return-to-zero failed: {exc}")

    # ── main loop ─────────────────────────────────────────────────────────────
    def _run_map(self, p):
        scanner = self._scanner_ctrl.adapter
        if scanner is None:
            raise RuntimeError("The XY scanner is not connected.")
        problem = scanner_ready_error(scanner.get_state(), p["x_values"], p["y_values"])
        if problem:
            raise RuntimeError(problem)
        start_position = scanner.get_position()
        points: list[ScanPoint] = list(p["points"])
        paired_backend = p.get("station_pair_backend")
        spec = self._lf6.adapter
        setup = getattr(self._lf6, "setup", None)

        wls = np.array([])
        if paired_backend:
            self._lf6.validate_station_pair(paired_backend, p["station_pair_recipes"])
        else:
            options = {"stop_event": self._stop} if self._local_winusb else {}
            try:
                self._lf6.configure_for_acquisition(
                    center_nm=float(p["center_nm"]), exposure_ms=float(p["exp_ms"]),
                    frames=int(p["frames"]), **options)
            except LocalWinUSBScanCancelled as exc:
                raise _StopRequested() from exc
            self._axis_unit = getattr(self._lf6, "scan_axis_unit", "nm")
            self.log.emit(f"[{_ts()}] Preparing the {self._axis_unit} spectral axis...")
            wls = self._spectral_axis(spec, setup)

        out_path = Path(p["out_path"])
        out_path.mkdir(parents=True, exist_ok=True)
        fp = out_path / f"{p['base_name']}.csv"
        k = 2
        while fp.exists():
            fp = out_path / f"{p['base_name']}_{k:03d}.csv"
            k += 1
        self.output_path = fp
        pair_writer = PairedSpectrumFiles(fp.parent, fp.stem, paired_backend) if paired_backend else None

        um_x, um_y = float(p.get("um_per_volt_x") or 0.0), float(p.get("um_per_volt_y") or 0.0)
        columns = list(_SCALAR_COLUMNS)
        if um_x > 0 and um_y > 0:
            columns += ["x_um", "y_um"]
        columns.append("elapsed_s")
        with open(fp, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(columns + spectrum_column_headers(wls, self._axis_unit))
        self.log.emit(f"[{_ts()}] Writing to {fp.name}")

        total = len(points)
        started = time.monotonic()
        gates_touched, outcome = False, "failed"
        try:
            if p.get("apply_gates"):
                gates_touched = True
                self._apply_gates(p)
            with open(fp, "a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                for target in points:
                    if self._stop.is_set():
                        raise _StopRequested()
                    x_read, y_read = self._move(scanner, target)
                    _cancelable_sleep(float(p.get("settle_s", 0.0)), self._stop)

                    scalars = [target.index, target.ix, target.iy, target.x, target.y, x_read, y_read]
                    if um_x > 0 and um_y > 0:
                        scalars += [x_read * um_x, y_read * um_y]
                    if pair_writer is not None:
                        records = self._capture_pair(p)
                        scalars.append(time.monotonic() - started)
                        row = [_cell(v) for v in scalars]
                        writer.writerow(row)
                        fh.flush()
                        paths = pair_writer.write_point(target.index, records, scalars=dict(zip(columns, row)))
                        self.paired_spectra.emit(records)
                        channels = {backend: {"wl": record["wavelengths"], "counts": record["counts"],
                                              "axis_unit": record.get("axis_unit", "nm")}
                                    for backend, record in records.items() if not record.get("error")}
                        if channels:
                            self.point.emit({"ix": target.ix, "iy": target.iy, "x": x_read, "y": y_read,
                                             "channels": channels, "paired": True})
                        if self._stop.is_set():
                            raise _StopRequested()
                        if len(paths) != len(pair_writer.backends):
                            errors = "; ".join(
                                f"{PAIR_LABELS[b]}: {records.get(b, {}).get('error', 'No spectrum')}"
                                for b in pair_writer.backends if b not in paths)
                            raise RuntimeError(f"Paired acquisition incomplete at point {target.index}. {errors}")
                    else:
                        set_lightfield_context(self._lf6, output_file=fp, point_index=target.index,
                                               position=float(target.x))
                        try:
                            wl, counts = spec.acquire()
                        except LocalWinUSBScanCancelled as exc:
                            raise _StopRequested() from exc
                        except Exception as exc:
                            raise RuntimeError(
                                f"Spectrometer acquisition failed at point {target.index}: {exc}") from exc
                        counts = np.asarray(counts, dtype=float).ravel()
                        if counts.size != wls.size:
                            raise RuntimeError(
                                f"Spectrum length changed at point {target.index} "
                                f"({counts.size} instead of {wls.size}).")
                        scalars.append(time.monotonic() - started)
                        writer.writerow([_cell(v) for v in scalars] + [_cell(v) for v in counts])
                        fh.flush()
                        self.point.emit({"ix": target.ix, "iy": target.iy, "x": x_read, "y": y_read,
                                         "wl": np.asarray(wl, dtype=float), "counts": counts,
                                         "axis_unit": self._axis_unit, "paired": False})
                    self.progress.emit(target.index, total)
            outcome = "done"
        except _StopRequested:
            outcome = "stopped"
            raise
        finally:
            if gates_touched and p.get("return_gates_to_zero"):
                if outcome == "failed":
                    # After an error the SMU state is unknown; do not drive it further.
                    self.log.emit(f"[{_ts()}] Gates were left as they are because the map failed.")
                else:
                    self._return_gates_to_zero(p)
            if p.get("return_to_start", True):
                try:
                    state = scanner.get_state()
                    if state.get("output_enabled") is False:
                        here = state.get("measured_real") or (NAN, NAN)
                        raise RuntimeError(
                            "output is disabled in DAQ XY Control (it switches output off after a move it "
                            f"cannot verify). The scanner stays at ({here[0]:.4f}, {here[1]:.4f}) V; "
                            "turn Enable output back on there to move it")
                    scanner.move_to(start_position[0], start_position[1])
                    self.log.emit(f"[{_ts()}] Scanner returned to its starting position "
                                  f"({start_position[0]:.4f}, {start_position[1]:.4f}) V.")
                except Exception as exc:
                    self.log.emit(f"[{_ts()}] Scanner was not returned to its start position: {exc}")
        self.log.emit(f"[{_ts()}] Done. Saved → {fp.name}")
        return fp


class SpatialMapPanel(QWidget):
    """Spatial map tab."""

    busy_changed = Signal(bool)

    def __init__(self, lf6_ctrl=None, scanner_ctrl=None, smu_ctrl=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._lf6 = lf6_ctrl
        self._scanner = scanner_ctrl
        self._smu = smu_ctrl
        self._gates: dict[str, float] = {}         # last measured Vbg / Vtg / Vbias from the SMU
        self._worker: Optional[_SpatialMapWorker] = None
        self._thread: Optional[QThread] = None
        self._experiment_run = None
        self._run_failed = False
        self._run_finalized = True
        # detector -> {"axis", "cube" (ny, nx, n_axis), "unit"}; the map shows one of them
        self._channels: dict[str, dict] = {}
        self._last_pair_records = None
        self._grid_x = np.array([5.0])
        self._grid_y = np.array([5.0])
        self._map_um = 0.0                         # µm per volt of the map on screen
        self._selected: tuple[int, int] | None = None   # (ix, iy) pinned by a click on the map
        self._selection_item = None
        self._map_press = None
        self._map_click_target = None
        self._plot_axis_unit = "nm"
        self._paired_plot_page = None
        self._map_timer = QTimer(self)
        self._map_timer.setSingleShot(True)
        self._map_timer.setInterval(150)
        self._map_timer.timeout.connect(self._refresh_map)
        self._build()
        self._wire()
        self._local_exposure = ExposureEditor(self._exp_spin, self._lf6)
        self._update_gate_ui()

    # ── build ─────────────────────────────────────────────────────────────────
    def _channel(self) -> dict | None:
        """Data of the detector chosen for the map (the first one until it has data)."""
        chosen = self._source_combo.currentData() if hasattr(self, "_source_combo") else None
        return self._channels.get(chosen) or next(iter(self._channels.values()), None)

    @property
    def _cube(self):
        channel = self._channel()
        return None if channel is None else channel["cube"]

    @property
    def _map_axis(self):
        channel = self._channel()
        return None if channel is None else channel["axis"]

    @staticmethod
    def _volt_spin(value: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(-10.0, 10.0)
        spin.setDecimals(4)
        spin.setSingleStep(0.05)
        spin.setSuffix(" V")
        spin.setValue(value)
        return spin

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        self._splitter = QSplitter(Qt.Horizontal)
        root.addWidget(self._splitter, stretch=1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(600)
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(4, 4, 4, 4)
        left_lay.setSpacing(4)
        scroll.setWidget(left)
        self._splitter.addWidget(scroll)

        def row(*items):
            """One line of captions and editors; kept together by the Quick form too."""
            line = QHBoxLayout()
            line.setSpacing(6)
            line.setProperty("quickRowBoundary", True)
            for item in items:
                line.addWidget(QLabel(item) if isinstance(item, str) else item)
            line.addStretch(1)
            return line

        def narrow(widget, width):
            widget.setProperty("quickPreferredWidth", width)
            return widget

        def folded(title, form):
            """Rarely changed settings, collapsed under a caption."""
            content = QWidget()
            inner = QFormLayout(content)
            inner.setContentsMargins(0, 0, 0, 0)
            inner.setSpacing(4)
            inner.setProperty("quickRowBoundary", True)
            form.addRow(DisclosureSection(title, content))
            return inner

        def box(title):
            """A framed group; the Quick form keeps the frame instead of flattening it."""
            group = QGroupBox(title)
            group._quick_parallel_group = True
            group.setProperty("spatialCard", True)
            form = QFormLayout(group)
            form.setContentsMargins(8, 6, 8, 8)
            form.setSpacing(4)
            form.setProperty("quickRowBoundary", True)
            return group, form

        # Scan area
        self._scan_grp, scan_form = box("Scan Area")
        self._x_start, self._x_stop = self._volt_spin(4.9), self._volt_spin(5.1)
        self._y_start, self._y_stop = self._volt_spin(4.9), self._volt_spin(5.1)
        self._x_points, self._y_points = QSpinBox(), QSpinBox()
        for spin in (self._x_points, self._y_points):
            spin.setRange(1, 2000)
            spin.setValue(11)
            narrow(spin, 84)
        for spin in (self._x_start, self._x_stop, self._y_start, self._y_stop):
            narrow(spin, 104)
        scan_form.addRow("X range:", row(self._x_start, "to", self._x_stop))
        scan_form.addRow("Y range:", row(self._y_start, "to", self._y_stop))
        scan_form.addRow("Points:", row("X", self._x_points, "Y", self._y_points))
        self._center_here_btn = QPushButton("Center on current position")
        self._center_here_btn.setToolTip("Keep the scan size and move its centre to where the scanner is now.")
        scan_form.addRow(row(self._center_here_btn))
        self._plan_lbl = QLabel("")
        self._plan_lbl.setWordWrap(True)
        set_style_role(self._plan_lbl, 'text', tone='secondary', size='caption')
        scan_form.addRow(self._plan_lbl)
        motion_form = folded("Scale and motion options", scan_form)
        self._um_spin = QDoubleSpinBox()
        self._um_spin.setRange(0.0, 1000.0)
        self._um_spin.setDecimals(3)
        self._um_spin.setSingleStep(0.1)
        self._um_spin.setSuffix(" µm/V")
        self._um_spin.setSpecialValueText("Volts only")
        self._um_spin.setValue(float(cfg.xy_scanner.um_per_volt_x) or 3.0)
        self._um_spin.setToolTip(
            "Micrometres per DAQ volt, used for the map axes and the x_um / y_um columns.\n"
            "ANSxy100lr/LT through the ANM200 (gain 15), nominal: 3.0 at 4 K, 12.5 at 300 K.\n"
            "At 300 K keep the DAQ voltage at or below 4 V. Set 0 to work in volts only.")
        motion_form.addRow("Scale:", row(narrow(self._um_spin, 104)))
        self._settle_spin = QDoubleSpinBox()
        self._settle_spin.setRange(0.0, 60.0)
        self._settle_spin.setDecimals(2)
        self._settle_spin.setSingleStep(0.05)
        self._settle_spin.setValue(0.10)
        self._settle_spin.setSuffix(" s")
        self._settle_spin.setToolTip("Wait after the scanner arrives, before each spectrum.")
        motion_form.addRow("Settle time:", row(narrow(self._settle_spin, 104)))
        self._snake_chk = QCheckBox("Snake rows")
        self._snake_chk.setToolTip("Reverse every other row so the scanner never flies back.")
        self._snake_chk.setChecked(True)
        self._return_chk = QCheckBox("Return to start when done")
        self._return_chk.setChecked(True)
        motion_form.addRow(row(self._snake_chk, self._return_chk))
        left_lay.addWidget(self._scan_grp)


        # Spectrometer
        self._spec_grp, spec_form = box("Spectrometer")
        self._center_spin = QDoubleSpinBox()
        self._center_spin.setRange(200, 2000)
        self._center_spin.setDecimals(2)
        self._center_spin.setValue(cfg.lf6.center_nm)
        self._center_spin.setSuffix(" nm")
        follow_actual_center(self._lf6, self._center_spin)
        self._exp_spin = QDoubleSpinBox()
        self._exp_spin.setRange(1, 600_000)
        self._exp_spin.setDecimals(1)
        self._exp_spin.setValue(cfg.lf6.exposure_ms)
        self._exp_spin.setSuffix(" ms")
        self._frames_spin = QSpinBox()
        self._frames_spin.setRange(1, 100000)
        self._frames_spin.setValue(cfg.lf6.accumulations)
        # Mode first, then one settings card per detector in use: the same card
        # style whether one detector or two are recorded.
        self._station_pair = StationPairControls(responsive_recipes=True)
        spec_form.addRow(self._station_pair)
        self._single_card = QGroupBox("Detector")
        self._single_card._quick_parallel_group = True
        self._single_card.setProperty("detectorRecipeCard", True)
        single_form = QFormLayout(self._single_card)
        single_form.setContentsMargins(5, 2, 5, 2)
        single_form.setVerticalSpacing(3)
        single_form.setProperty("quickRowBoundary", True)
        captions = []
        for caption, editor in (("Center:", self._center_spin), ("Exposure / frame:", self._exp_spin),
                                ("Frames:", self._frames_spin)):
            captions.append(QLabel(caption))
            single_form.addRow(captions[-1], narrow(editor, 122))
        # Same caption column as the PIXIS / Andor cards, so the editors line up.
        caption_width = max(label.sizeHint().width() for label in
                            [*captions, *self._station_pair._pixis.findChildren(QLabel)]) + 4
        for label in captions:
            label.setMinimumWidth(caption_width)
            label.setProperty("quickPreferredWidth", caption_width)
        spec_form.addRow(self._single_card)
        left_lay.addWidget(self._spec_grp)

        # Gates (SMU)
        self._gate_grp, gate_form = box("Gates")
        self._gate_spins = {}
        for name in ("Vbg", "Vtg", "Vbias"):
            spin = QDoubleSpinBox()
            spin.setRange(-200.0, 200.0)
            spin.setDecimals(3)
            spin.setSingleStep(0.1)
            spin.setSuffix(" V")
            self._gate_spins[name] = narrow(spin, 96)
        gate_form.addRow("Vbg:", row(self._gate_spins["Vbg"], "Vtg", self._gate_spins["Vtg"],
                                     "Vbias", self._gate_spins["Vbias"]))
        self._apply_gates_chk = QCheckBox("Apply gates")
        self._apply_gates_chk.setToolTip("Ramp the gates to these values before the map starts. "
                                         "Unticked: the gates are left alone and the file is named after "
                                         "what the SMU reads.")
        self._return_zero_chk = QCheckBox("Return gates to 0 V")
        self._return_zero_chk.setToolTip("Ramp the gates back to 0 V when the map finishes or is stopped.")
        self._return_zero_chk.setChecked(True)
        gate_form.addRow(row(self._apply_gates_chk, self._return_zero_chk))
        self._gate_status = QLabel("")
        self._gate_status.setWordWrap(True)
        set_style_role(self._gate_status, 'text', tone='secondary', size='caption')
        gate_form.addRow(self._gate_status)
        left_lay.addWidget(self._gate_grp)

        # Scanner connection
        self._scanner_grp, scan_form = box("XY Scanner (DAQ XY Control)")
        self._host_edit = narrow(QLineEdit(cfg.xy_scanner.host), 130)
        self._port_spin = QSpinBox()
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(int(cfg.xy_scanner.port))
        narrow(self._port_spin, 90)
        self._mock_chk = QCheckBox("Mock scanner (no hardware)")
        self._mock_chk.setChecked(bool(cfg.xy_scanner.use_mock))
        self._check_btn = QPushButton("Check scanner")
        self._scanner_status = QLabel("○ Not checked")
        self._scanner_status.setWordWrap(True)
        set_style_role(self._scanner_status, 'text', tone='muted', strong=True)
        scan_form.addRow(row(self._check_btn, self._scanner_status))
        link_form = folded("Connection settings", scan_form)
        link_form.addRow("Host:", row(self._host_edit, "Port", self._port_spin))
        link_form.addRow(row(self._mock_chk))
        left_lay.addWidget(self._scanner_grp)

        # Output
        self._out_grp, out_form = box("Output")
        out_form.setProperty("quickRowBoundary", False)
        self._devid_edit = QLineEdit()
        self._devid_edit.setPlaceholderText("Sample ID")
        out_form.addRow("Sample ID:", self._devid_edit)
        self._tag_edit = QLineEdit()
        self._tag_edit.setPlaceholderText("optional, e.g. 4K_633nm")
        self._tag_edit.setToolTip("Free text added to the file name after the sample ID, "
                                  "for anything the name should also say (temperature, laser, power, region). "
                                  "Vbg / Vtg / Vbias are added automatically from the SMU readings when it is connected.")
        out_form.addRow("Tag:", self._tag_edit)
        self._filename_lbl = QLabel("")
        self._filename_lbl.setWordWrap(True)
        set_style_role(self._filename_lbl, 'text', tone='secondary', size='caption')
        out_form.addRow(self._filename_lbl)
        # Maps always go to the sample's "spatial_map" folder; there is nothing to choose.
        self._subfolder_edit = QLineEdit("spatial_map", self)
        self._subfolder_edit.hide()
        left_lay.addWidget(self._out_grp)

        for field in left.findChildren(QWidget):
            if isinstance(field, (QLineEdit, QComboBox)):
                field.setMinimumWidth(0)
                field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        left_lay.addStretch(1)

        # ── right: map, spectrum, log, run controls ──────────────────────────
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(6, 4, 4, 4)
        right_lay.setSpacing(6)
        self._splitter.addWidget(right)
        self._splitter.setSizes([600, 820])

        # Map display: which detector and which part of the spectrum colour the map
        self._band_grp, band_form = box("Map Intensity")
        self._source_combo = QComboBox()
        self._source_combo.addItem(PAIR_LABELS["lightfield"], "lightfield")
        self._source_combo.setEnabled(False)
        self._source_combo.setToolTip("Which detector's spectra make the map. "
                                      "Available when a second detector is recorded with each point.")
        self._band_full_chk = QCheckBox("Whole spectrum")
        self._band_full_chk.setToolTip("Each pixel is the intensity summed over the whole spectrum. "
                                       "Untick to sum only the band on the right.")
        self._band_full_chk.setChecked(True)
        self._band_lo, self._band_hi = QDoubleSpinBox(), QDoubleSpinBox()
        for spin, value in ((self._band_lo, 700.0), (self._band_hi, 800.0)):
            spin.setRange(0.0, 100000.0)
            spin.setDecimals(2)
            spin.setValue(value)
            spin.setEnabled(False)
            spin.setToolTip("Sum only this part of the spectrum; can be changed while the map runs.")
            narrow(spin, 88)
        band_form.addRow("Detector:", row(narrow(self._source_combo, 150), self._band_full_chk))
        self._cmap_combo = QComboBox()
        self._cmap_combo.addItems(MAP_COLORMAPS)
        self._cmap_combo.setToolTip("Colours of the map. RdBu and RdBu_r run between the lowest and highest "
                                    "level, so set the levels symmetric when zero should be white.")
        band_form.addRow("Band:", row(self._band_lo, "to", self._band_hi, "Colormap", narrow(self._cmap_combo, 120)))
        self._band_grp.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        right_lay.addWidget(self._band_grp)

        self._plots_splitter = QSplitter(Qt.Vertical)
        self._map_view = create_image_view()
        # Spatial maps read like the sample: Y increases upward.
        model = getattr(self._map_view, "model", None)
        if model is not None and hasattr(model, "reverse_y"):
            model.reverse_y = False
        elif callable(getattr(getattr(self._map_view, "view", None), "invertY", None)):
            self._map_view.view.invertY(False)
        self._apply_colormap(self._cmap_combo.currentText())
        for name in ("roiBtn", "menuBtn"):
            button = getattr(getattr(self._map_view, "ui", None), name, None)
            if button is not None:
                button.hide()
        self._map_stack = QStackedWidget()
        map_empty = QLabel("No map yet\n\nSet the scan area and run a map. "
                           "Each pixel shows the integrated intensity at that position.")
        map_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        map_empty.setWordWrap(True)
        self._map_stack.addWidget(map_empty)
        self._map_stack.addWidget(self._map_view)
        self._plots_splitter.addWidget(self._map_stack)

        self._plot = create_plot()
        self._plot.setLabel("bottom", "Wavelength", units="nm")
        self._plot.setLabel("left", "Intensity", units="counts")
        self._plot.showGrid(x=True, y=True, alpha=0.3)
        self._curve = self._plot.plot(pen=pg.mkPen(color="#1565C0", width=1.5))
        self._spectrum_stack = QStackedWidget()
        spectrum_empty = QLabel("The spectrum of the latest point appears here.")
        spectrum_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._spectrum_stack.addWidget(spectrum_empty)
        self._spectrum_stack.addWidget(self._plot)
        self._point_lbl = QLabel(_LATEST_HINT)
        set_style_role(self._point_lbl, 'text', tone='secondary', size='caption')
        spectrum_box = QWidget()
        spectrum_lay = QVBoxLayout(spectrum_box)
        spectrum_lay.setContentsMargins(0, 0, 0, 0)
        spectrum_lay.setSpacing(2)
        spectrum_lay.addWidget(self._point_lbl)
        spectrum_lay.addWidget(self._spectrum_stack, stretch=1)
        self._plots_splitter.addWidget(spectrum_box)
        scene = getattr(self._map_view, "scene", None)
        if hasattr(scene, "sigMouseClicked"):      # pyqtgraph view; the Quick view is hooked when shown
            scene.sigMouseClicked.connect(self._on_map_scene_clicked)
        self._plots_splitter.setSizes([460, 260])
        right_lay.addWidget(self._plots_splitter, stretch=1)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setMaximumHeight(130)
        self._log.setMinimumHeight(80)
        set_style_role(self._log, 'log')
        self._log_section = DisclosureSection("Run log", self._log)
        right_lay.addWidget(self._log_section)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        self._run_btn = QPushButton("▶  Run Spatial Map")
        self._run_btn.setMinimumHeight(32)
        self._run_btn.setMinimumWidth(150)
        set_style_role(self._run_btn, 'runAction')
        self._stop_btn = QPushButton("■  Stop")
        self._stop_btn.setMinimumHeight(32)
        self._stop_btn.setMinimumWidth(90)
        self._stop_btn.setEnabled(False)
        set_style_role(self._stop_btn, 'stopAction')
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._status_lbl = QLabel("Ready")
        set_style_role(self._status_lbl, 'text', tone='muted', size='status')
        ctrl_row.addWidget(self._run_btn)
        ctrl_row.addWidget(self._stop_btn)
        ctrl_row.addWidget(self._progress, stretch=1)
        ctrl_row.addWidget(self._status_lbl)
        right_lay.addLayout(ctrl_row)

    def _wire(self):
        self._run_btn.clicked.connect(self._on_run)
        self._stop_btn.clicked.connect(self._on_stop)
        self._check_btn.clicked.connect(self._on_check_scanner)
        self._center_here_btn.clicked.connect(self._on_center_here)
        for spin in (self._x_start, self._x_stop, self._y_start, self._y_stop, self._settle_spin,
                     self._um_spin, self._center_spin, self._exp_spin):
            spin.valueChanged.connect(self._update_plan)
        for spin in (self._x_points, self._y_points, self._frames_spin):
            spin.valueChanged.connect(self._update_plan)
        for edit in (self._devid_edit, self._subfolder_edit, self._tag_edit):
            edit.textChanged.connect(self._update_plan)
        self._band_full_chk.toggled.connect(self._on_band_changed)
        self._apply_gates_chk.toggled.connect(self._update_gate_ui)
        for spin in self._gate_spins.values():
            spin.valueChanged.connect(self._update_plan)
        connected = getattr(self._smu, "connected", None)
        if connected is not None:
            connected.connect(self._update_gate_ui)
        for name, slot in (("readings_ready", self._on_smu_readings), ("disconnected", self._on_smu_disconnected)):
            signal = getattr(self._smu, name, None)
            if signal is not None:
                signal.connect(slot)
        self._source_combo.currentIndexChanged.connect(self._on_source_changed)
        self._cmap_combo.currentTextChanged.connect(self._apply_colormap)
        self._band_lo.valueChanged.connect(self._on_band_changed)
        self._band_hi.valueChanged.connect(self._on_band_changed)
        self._station_pair.backend_changed.connect(self._on_pair_mode_changed)
        if self._lf6 is not None:
            self._station_pair.bind_controller(self._lf6)
        for spin_type in (QDoubleSpinBox, QSpinBox):
            for editor in self._station_pair.findChildren(spin_type):
                editor.valueChanged.connect(self._update_plan)

    # ── session ───────────────────────────────────────────────────────────────
    def capture_session_state(self) -> dict:
        return {
            "x_start": self._x_start.value(), "x_stop": self._x_stop.value(),
            "x_points": self._x_points.value(),
            "y_start": self._y_start.value(), "y_stop": self._y_stop.value(),
            "y_points": self._y_points.value(),
            "snake": self._snake_chk.isChecked(), "settle_s": self._settle_spin.value(),
            "return_to_start": self._return_chk.isChecked(),
            "um_per_volt": self._um_spin.value(),
            "center_nm": self._center_spin.value(),
            **self._local_exposure.capture_session_fields(),
            "frames": self._frames_spin.value(),
            "station_pair": self._station_pair.request_state(),
            "band_full": self._band_full_chk.isChecked(),
            "band_lo": self._band_lo.value(), "band_hi": self._band_hi.value(),
            "scanner_host": self._host_edit.text(), "scanner_port": self._port_spin.value(),
            "scanner_mock": self._mock_chk.isChecked(),
            "sample_id": self._devid_edit.text(), "subfolder": self._subfolder_edit.text(),
            "filename_tag": self._tag_edit.text(), "colormap": self._cmap_combo.currentText(),
            "vbg": self._gate_spins["Vbg"].value(), "vtg": self._gate_spins["Vtg"].value(),
            "vbias": self._gate_spins["Vbias"].value(),
            "apply_gates": self._apply_gates_chk.isChecked(),
            "return_gates_to_zero": self._return_zero_chk.isChecked(),
            "splitter_sizes": [int(v) for v in self._splitter.sizes()],
        }

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        numbers = {"x_start": self._x_start, "x_stop": self._x_stop, "x_points": self._x_points,
                   "y_start": self._y_start, "y_stop": self._y_stop, "y_points": self._y_points,
                   "settle_s": self._settle_spin, "center_nm": self._center_spin,
                   "um_per_volt": self._um_spin, "frames": self._frames_spin, "band_lo": self._band_lo, "band_hi": self._band_hi,
                   "scanner_port": self._port_spin, "vbg": self._gate_spins["Vbg"],
                   "vtg": self._gate_spins["Vtg"], "vbias": self._gate_spins["Vbias"]}
        for key, widget in numbers.items():
            try:
                if key in state:
                    widget.setValue(type(widget.value())(state[key]))
            except (TypeError, ValueError):
                pass
        for key, widget in (("snake", self._snake_chk), ("return_to_start", self._return_chk),
                            ("band_full", self._band_full_chk), ("scanner_mock", self._mock_chk),
                            ("apply_gates", self._apply_gates_chk),
                            ("return_gates_to_zero", self._return_zero_chk)):
            if key in state:
                widget.setChecked(bool(state[key]))
        for key, widget in (("scanner_host", self._host_edit), ("sample_id", self._devid_edit)):
            if isinstance(state.get(key), str) and (state[key] or key == "sample_id"):
                widget.setText(state[key])
        if state.get("colormap") in MAP_COLORMAPS:
            self._cmap_combo.setCurrentText(state["colormap"])
        if isinstance(state.get("filename_tag"), str):
            self._tag_edit.setText(state["filename_tag"])
        self._local_exposure.restore_session_fields(state)
        if isinstance(state.get("station_pair"), dict):
            self._station_pair.restore_state(state["station_pair"])
        sizes = state.get("splitter_sizes")
        if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(v, int) and v > 0 for v in sizes):
            self._splitter.setSizes(sizes)
        self._update_plan()

    # ── plan / preview ────────────────────────────────────────────────────────
    def _grid(self):
        xs = axis_values(self._x_start.value(), self._x_stop.value(), self._x_points.value())
        ys = axis_values(self._y_start.value(), self._y_stop.value(), self._y_points.value())
        return xs, ys, build_grid(xs, ys, snake=self._snake_chk.isChecked())

    def _per_point_seconds(self, step_v: float = 0.0) -> float:
        if self._station_pair.andor_backend:
            exposure = sum(float(r["exposure_ms"]) * int(r["frames"])
                           for r in self._station_pair.recipes().values()) / 1000.0
        else:
            exposure = self._exp_spin.value() * self._frames_spin.value() / 1000.0
        # DAQ XY Control ramps 0.05 V per 100 ms tick, then verifies the readback.
        ramp = 0.1 * (int(np.ceil(step_v / 0.05)) + 1)
        return exposure + self._settle_spin.value() + ramp

    def _base_name(self, xs, ys) -> str:
        return map_file_stem(sanitize_token(self._devid_edit.text()), xs, ys,
                             center_nm=self._center_spin.value(), exposure_ms=self._exp_spin.value(),
                             frames=self._frames_spin.value(),
                             tag="_".join(filter(None, [*map(sanitize_token, self._tag_edit.text().split()),
                                                        gate_tokens(self._named_gates())])))

    def _smu_connected(self) -> bool:
        return bool(self._smu is not None and getattr(self._smu, "is_connected", False))

    def _gate_targets(self) -> dict[str, float]:
        """Requested gate values; Vbias only when the SMU has that channel."""
        names = ["Vbg", "Vtg"] + (["Vbias"] if getattr(self._smu, "has_vbias", False) else [])
        return {name: float(self._gate_spins[name].value()) for name in names}

    def _named_gates(self) -> dict[str, float]:
        return self._gate_targets() if self._apply_gates_chk.isChecked() else dict(self._gates)

    @Slot()
    def _update_gate_ui(self, *_):
        connected, apply = self._smu_connected(), self._apply_gates_chk.isChecked()
        for name, spin in self._gate_spins.items():
            spin.setEnabled(apply and (name != "Vbias" or bool(getattr(self._smu, "has_vbias", False))))
        self._return_zero_chk.setEnabled(apply)
        if apply and not connected:
            text, tone = "Connect the SMU in Instruments to apply gates.", 'danger'
        elif apply:
            text, tone = "The gates are ramped to these values before the map starts.", 'secondary'
        elif self._gates:
            text, tone = "Gates are left alone. SMU reads " + ", ".join(
                f"{name} {value:g} V" for name, value in self._gates.items()) + ".", 'secondary'
        else:
            text, tone = "Gates are left alone.", 'secondary'
        self._gate_status.setText(text)
        set_style_role(self._gate_status, 'text', tone=tone, size='caption')
        self._update_plan()

    # The map does not set the gates; it names the file after what the SMU reports.
    @Slot(object)
    def _on_smu_readings(self, readings):
        changed = False
        for name in ("Vbg", "Vtg", "Vbias"):
            value = (readings or {}).get(f"{name}_meas")
            if isinstance(value, (int, float)) and np.isfinite(value):
                value = round(float(value), 2) + 0.0
                changed |= self._gates.get(name) != value
                self._gates[name] = value
        if changed and self._worker is None:
            self._update_gate_ui()

    @Slot()
    def _on_smu_disconnected(self):
        self._gates = {}
        self._update_gate_ui()

    def _update_plan(self, *_):
        try:
            xs, ys, points = self._grid()
        except ValueError as exc:
            self._plan_lbl.setText(f"⚠ {exc}")
            set_style_role(self._plan_lbl, 'text', tone='danger', size='caption')
            self._filename_lbl.setText("")
            return
        step_x = abs(xs[1] - xs[0]) if xs.size > 1 else 0.0
        step_y = abs(ys[1] - ys[0]) if ys.size > 1 else 0.0
        seconds = len(points) * self._per_point_seconds(step_x if xs.size > 1 else step_y)
        duration = f"{seconds / 60:.1f} min" if seconds >= 90 else f"{seconds:.0f} s"
        um = self._um_spin.value()
        size = ""
        if um > 0:
            size = (f" ({step_x * um:.2f} × {step_y * um:.2f} µm) · area "
                    f"{abs(xs[-1] - xs[0]) * um:.1f} × {abs(ys[-1] - ys[0]) * um:.1f} µm")
        self._plan_lbl.setText(f"{xs.size} × {ys.size} = {len(points)} points · "
                               f"step {step_x * 1000:.1f} × {step_y * 1000:.1f} mV{size} · about {duration}")
        set_style_role(self._plan_lbl, 'text', tone='secondary', size='caption')
        try:
            devid = self._devid_edit.text().strip()
            sub = self._subfolder_edit.text().strip() or "spatial_map"
            folder = Path(cfg.filename.base_out) / sample_folder_name(devid, "SampleID") / sub
            self._filename_lbl.setText(f"{self._base_name(xs, ys)}.csv\n→ {folder}")
        except Exception as exc:
            self._filename_lbl.setText(f"⚠ {exc}")

    @Slot(str)
    def _on_pair_mode_changed(self, backend):
        # Dual detectors use the two per-detector cards; the shared row would only repeat them.
        for editor in (self._center_spin, self._exp_spin, self._frames_spin):
            editor.setEnabled(not backend)
        self._single_card.setVisible(not backend)
        # One set of PIXIS settings: carry the values across when the mode changes.
        pairs = list(zip((self._center_spin, self._exp_spin, self._frames_spin), self._station_pair._pixis_editors))
        for single, paired in pairs:
            source, target = (single, paired) if backend else (paired, single)
            if getattr(self, "_pair_mode_seen", None) is not None and self._pair_mode_seen != bool(backend):
                target.setValue(type(target.value())(source.value()))
        self._pair_mode_seen = bool(backend)
        self._update_plan()

    # ── scanner ───────────────────────────────────────────────────────────────
    def _open_scanner(self):
        """Connect (or reconnect) and return the scanner state; raises on failure."""
        if self._scanner is None:
            raise RuntimeError("The XY scanner controller is unavailable.")
        host, port, mock = self._host_edit.text().strip() or "127.0.0.1", self._port_spin.value(), self._mock_chk.isChecked()
        cfg.xy_scanner.host, cfg.xy_scanner.port, cfg.xy_scanner.use_mock = host, int(port), bool(mock)
        adapter = self._scanner.adapter if self._scanner.is_connected else None
        same = (adapter is not None and ((mock and adapter.host == "mock")
                                         or (not mock and (adapter.host, adapter.port) == (host, port))))
        if same:
            try:
                return adapter.get_state()
            except XYScannerError:
                pass   # stale socket: fall through and reconnect
        errors = []
        capture = errors.append
        self._scanner.error.connect(capture)
        try:
            adapter = self._scanner.connect_scanner(host, port, use_mock=mock)
        finally:
            self._scanner.error.disconnect(capture)
        if adapter is None:
            raise RuntimeError(errors[-1] if errors else "Could not connect to the XY scanner.")
        return adapter.get_state()

    def _set_scanner_status(self, text: str, tone: str):
        self._scanner_status.setText(text)
        set_style_role(self._scanner_status, 'text', tone=tone, strong=True)

    @Slot()
    def _on_check_scanner(self):
        try:
            state = self._open_scanner()
        except (RuntimeError, OSError) as exc:
            self._set_scanner_status(f"○ {exc}", 'danger')
            return None
        measured = state.get("measured_real")
        if not state.get("connected"):
            self._set_scanner_status("● App reachable — DAQ not connected in DAQ XY Control", 'warning')
        elif not state.get("output_enabled"):
            self._set_scanner_status("● App reachable — Enable output is off in DAQ XY Control", 'warning')
        else:
            where = f" at ({measured[0]:.4f}, {measured[1]:.4f}) V" if measured else ""
            self._set_scanner_status(f"● Ready{where}", 'success')
        return state

    @Slot()
    def _on_center_here(self):
        state = self._on_check_scanner()
        measured = (state or {}).get("measured_real")
        if not measured:
            return
        for start, stop, centre in ((self._x_start, self._x_stop, measured[0]),
                                    (self._y_start, self._y_stop, measured[1])):
            half = (stop.value() - start.value()) / 2.0
            start.setValue(centre - half)
            stop.setValue(centre + half)

    # ── run ───────────────────────────────────────────────────────────────────
    def _emit_busy(self, busy: bool):
        self.busy_changed.emit(bool(busy))

    def _set_running_ui(self, running: bool):
        for group in (self._scan_grp, self._spec_grp, self._gate_grp, self._scanner_grp, self._out_grp):
            group.setEnabled(not running)
        self._station_pair.set_editing_enabled(not running)
        self._run_btn.setEnabled(not running)
        self._stop_btn.setEnabled(running)

    def _on_run(self):
        if self._thread is not None or getattr(self, "_sensor_preflight_pending", False):
            return
        if bool(getattr(self._lf6, "switching_locked", False)):
            QMessageBox.warning(self, "Spectrometer busy", "Wait for the current spectrometer operation to finish.")
            return
        if self._lf6 is None or not bool(getattr(self._lf6, "is_connected", False)):
            QMessageBox.critical(self, "Spectrometer not connected", "Connect the spectrometer before running a map.")
            return
        devid = self._devid_edit.text().strip()
        if not devid:
            QMessageBox.warning(self, "Sample ID required", "Enter a Sample ID before starting the map.")
            return
        try:
            xs, ys, points = self._grid()
        except ValueError as exc:
            QMessageBox.critical(self, "Scan area", str(exc))
            return
        apply_gates = self._apply_gates_chk.isChecked()
        if apply_gates:
            if not self._smu_connected():
                QMessageBox.critical(self, "SMU not connected",
                                     "Gate voltages are requested but the SMU is not connected.\n"
                                     "Connect the SMU or untick \"Apply gates\".")
                return
            limit = abs(float(getattr(cfg.smu, "volt_compliance_V", 20.0)))
            over = [f"{name} {value:g} V" for name, value in self._gate_targets().items() if abs(value) > limit + 1e-9]
            if over:
                QMessageBox.critical(self, "Gate voltage too high",
                                     f"{', '.join(over)} is outside the ±{limit:g} V limit set for the SMU.")
                return
        try:
            problem = scanner_ready_error(self._open_scanner(), xs, ys)
        except (RuntimeError, OSError) as exc:
            problem = str(exc)
        if problem:
            self._set_scanner_status(f"○ {problem}", 'danger')
            QMessageBox.critical(self, "XY scanner not ready", problem)
            return
        self._set_scanner_status("● Ready", 'success')

        sub = self._subfolder_edit.text().strip() or "spatial_map"
        out_path = str(Path(cfg.filename.base_out) / sample_folder_name(devid) / sub)
        params = {
            "points": points, "x_values": [float(v) for v in xs], "y_values": [float(v) for v in ys],
            "snake": self._snake_chk.isChecked(), "settle_s": self._settle_spin.value(),
            "return_to_start": self._return_chk.isChecked(),
            "center_nm": self._center_spin.value(), "exp_ms": self._exp_spin.value(),
            "frames": self._frames_spin.value(),
            "out_path": out_path, "base_name": self._base_name(xs, ys),
            "um_per_volt_x": self._um_spin.value(), "um_per_volt_y": self._um_spin.value(),
            "scanner": dict(self._scanner.identity()),
            "gates_V": self._named_gates(),
            "apply_gates": apply_gates, "gate_targets": self._gate_targets(),
            "return_gates_to_zero": apply_gates and self._return_zero_chk.isChecked(),
            "ramp_step_V": float(cfg.ramp.step_V), "step_delay_s": float(cfg.ramp.delay_s),
            "gate_settle_s": float(cfg.ramp.settle_s), "vbias_step_V": float(cfg.ramp.vbias_step_V),
        }
        paired_backend = self._station_pair.andor_backend
        if paired_backend:
            try:
                params["station_pair_recipes"] = self._lf6.validate_station_pair(
                    paired_backend, self._station_pair.recipes())
            except (AttributeError, RuntimeError, ValueError) as exc:
                QMessageBox.critical(self, "Paired spectra unavailable", str(exc))
                return
            params["station_pair_backend"] = paired_backend
        sensor_scope = {"backends": {"lightfield"}} if paired_backend else {}
        if not ensure_sensor_readout(self, self._lf6, mode="1d", **sensor_scope):
            return
        params["sensor_readout_intents"] = deepcopy(getattr(self._lf6, "sensor_readout_intents", {}))

        self._run_failed = False
        self._error_text = ""
        self._run_finalized = False
        self._set_running_ui(True)
        self._emit_busy(True)   # main window grants measurement ownership before the worker starts
        settings = {k: v for k, v in params.items() if k != "points"}
        self._run_files_before = set(Path(out_path).glob("*")) if Path(out_path).exists() else set()
        try:
            self._experiment_run = ExperimentMetadataService(out_path).begin(
                "spatial_map", devid, output_dir=out_path, settings=settings,
                instruments=instrument_inventory(lightfield=self._lf6, xy_scanner=self._scanner))
            if not paired_backend:
                bind_lightfield_metadata(self._lf6, self._experiment_run)
        except Exception as exc:
            self._experiment_run = None
            self._on_error(f"Metadata error; run blocked: {exc}")
            self._set_running_ui(False)
            self._run_finalized = True
            self._emit_busy(False)
            return

        self._grid_x, self._grid_y = xs, ys
        self._map_um = self._um_spin.value()
        self._channels = {}
        self._last_pair_records = None
        self._select_point(None)
        self._source_combo.blockSignals(True)
        wanted = self._source_combo.currentData()
        self._source_combo.clear()
        for backend in ["lightfield"] + ([paired_backend] if paired_backend else []):
            self._source_combo.addItem(PAIR_LABELS.get(backend, backend), backend)
        self._source_combo.setCurrentIndex(max(0, self._source_combo.findData(wanted)))
        self._source_combo.setEnabled(self._source_combo.count() > 1)
        self._source_combo.blockSignals(False)
        self._progress.setValue(0)
        self._log.clear()
        self._status_lbl.setText("Running…")
        set_style_role(self._status_lbl, 'text', tone='warning', size='status')
        self._worker = _SpatialMapWorker(params, self._scanner, self._lf6, self._experiment_run, self._smu)
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.log.connect(self._on_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.point.connect(self._on_point)
        self._worker.paired_spectra.connect(self._on_paired_spectra)
        self._worker.intervention.connect(self._on_intervention)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._thread.quit, Qt.DirectConnection)
        self._worker.finished.connect(self._on_finished, Qt.QueuedConnection)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

    def _on_stop(self):
        if getattr(self, "_sensor_preflight_pending", False):
            self._sensor_preflight_cancelled = True
            abort = getattr(self._lf6, "abort_acquisition", None)
            if getattr(self._lf6, "sensor_preflight_pending", False) and callable(abort):
                abort()
            return
        if self._worker is not None:
            self._worker.request_stop()
        self._stop_btn.setEnabled(False)
        self._status_lbl.setText("Stopping…")
        set_style_role(self._status_lbl, 'text', tone='warning', size='status')

    @Slot(str)
    def _on_intervention(self, message: str):
        worker = self._worker
        if worker is None:
            return
        self._on_log(f"[{_ts()}] {message}")
        choice = QMessageBox.question(
            self, "Scanner moved outside the map",
            f"{message}\n\nContinue the map from this point, or stop here? "
            "Data already acquired is saved either way.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        worker.resolve_intervention(choice == QMessageBox.StandardButton.Yes)

    @Slot(str)
    def _on_log(self, msg: str):
        self._log.append(msg)
        bar = self._log.verticalScrollBar()
        bar.setValue(bar.maximum())

    @Slot(int, int)
    def _on_progress(self, done: int, total: int):
        if total > 0:
            self._progress.setValue(int(100.0 * done / total))
        self._status_lbl.setText(f"{done}/{total}")

    @Slot(str)
    def _on_error(self, msg: str):
        self._log_section.set_expanded(True)
        self._log.append(f"ERROR: {msg}")
        self._status_lbl.setText("Error")
        set_style_role(self._status_lbl, 'text', tone='danger', size='status')
        if not self._run_failed:
            self._error_text = str(msg)             # the first error is the cause
        self._run_failed = True

    # ── live display ──────────────────────────────────────────────────────────
    @Slot(object)
    def _on_point(self, data: dict):
        channels = data.get("channels") or {"lightfield": data}
        shown = self._channel()
        for backend, record in channels.items():
            wl = np.asarray(record["wl"], dtype=float).ravel()
            counts = np.asarray(record["counts"], dtype=float).ravel()
            channel = self._channels.get(backend)
            if channel is None or channel["cube"].shape[2] != counts.size:
                channel = self._channels[backend] = {
                    "axis": wl, "unit": str(record.get("axis_unit") or "nm"),
                    "cube": np.full((self._grid_y.size, self._grid_x.size, counts.size), NAN)}
            channel["cube"][int(data["iy"]), int(data["ix"]), :] = counts
        if self._channel() is not shown:
            self._set_axis_unit(self._channel()["unit"])
        if not data.get("paired") and self._selected is None:
            record = channels["lightfield"]
            self._curve.setData(np.asarray(record["wl"], dtype=float).ravel(),
                                np.asarray(record["counts"], dtype=float).ravel())
            self._spectrum_stack.setCurrentWidget(self._plot)
        if not self._map_timer.isActive():
            self._map_timer.start()

    @Slot(str)
    def _apply_colormap(self, name: str):
        try:
            self._map_view.setColorMap(map_colormap(name))
        except Exception:
            pass                                    # keep the colours already shown

    @Slot()
    def _on_source_changed(self, *_):
        channel = self._channel()
        if channel is not None:
            self._set_axis_unit(channel["unit"])
        self._refresh_map()

    def _set_axis_unit(self, unit: str):
        pixels = unit == "pixel"
        self._plot_axis_unit = unit
        self._plot.setLabel("bottom", "Pixel" if pixels else "Wavelength", units="" if pixels else "nm")
        suffix = " px" if pixels else " nm"
        for spin in (self._band_lo, self._band_hi):
            spin.setSuffix(suffix)

    def map_image(self) -> np.ndarray | None:
        """Integrated intensity per pixel, shape (ny, nx); NaN where not yet measured."""
        if self._cube is None or self._map_axis is None:
            return None
        if self._band_full_chk.isChecked():
            mask = np.ones(self._map_axis.size, dtype=bool)
        else:
            lo, hi = sorted((self._band_lo.value(), self._band_hi.value()))
            mask = (self._map_axis >= lo) & (self._map_axis <= hi)
        if not mask.any():
            return np.full(self._cube.shape[:2], NAN)
        band = self._cube[:, :, mask]
        measured = np.isfinite(band).any(axis=2)
        return np.where(measured, np.nansum(band, axis=2), NAN)

    @Slot()
    def _refresh_map(self):
        image = self.map_image()
        if image is None:
            return
        finite = image[np.isfinite(image)]
        if finite.size == 0:
            return
        lo, hi = float(finite.min()), float(finite.max())
        if hi <= lo:
            hi = lo + 1.0
        shown = np.where(np.isfinite(image), image, lo)
        # Axes in micrometres when a scale was set for this run, otherwise in volts.
        scale, unit = (self._map_um, "µm") if self._map_um > 0 else (1.0, "V")
        x0, width = axis_edges(self._grid_x * scale)
        y0, height = axis_edges(self._grid_y * scale)
        if callable(getattr(self._map_view, "setLabel", None)):
            self._map_view.setLabel("bottom", "X", units=unit)
            self._map_view.setLabel("left", "Y", units=unit)
        if self._grid_x.size > 1 and self._grid_x[0] > self._grid_x[-1]:
            shown = shown[:, ::-1]
        if self._grid_y.size > 1 and self._grid_y[0] > self._grid_y[-1]:
            shown = shown[::-1, :]
        first = self._map_stack.currentWidget() is not self._map_view
        self._map_view.setImage(shown.T, autoLevels=False, autoRange=first)
        self._map_view.getImageItem().setRect(QRectF(x0, y0, width, height))
        if first:
            # The image was ranged in pixel units before it was placed on the scan axes.
            fit = getattr(getattr(self._map_view, "view", None), "autoRange", None)
            if callable(fit):
                fit()
        self._map_view.setLevels(lo, hi)
        self._map_stack.setCurrentWidget(self._map_view)
        self._hook_quick_map_clicks()

    # ── click a pixel to see its spectrum ─────────────────────────────────────
    def _hook_quick_map_clicks(self):
        if self._map_click_target is not None or hasattr(getattr(self._map_view, "scene", None), "sigMouseClicked"):
            return
        target = getattr(self._map_view, "quick_widget", None)
        if target is not None:
            target.installEventFilter(self)
            self._map_click_target = target

    def eventFilter(self, watched, event):
        if watched is self._map_click_target:
            kind = event.type()
            if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._map_press = event.position()
            elif kind == QEvent.Type.MouseButtonRelease and self._map_press is not None:
                press, self._map_press = self._map_press, None
                # A drag pans the map; only a still click selects a pixel.
                if (event.position() - press).manhattanLength() < 4:
                    try:
                        self._on_quick_map_clicked(event.position())
                    except Exception:
                        pass
        return False

    def _on_quick_map_clicked(self, position):
        from ui.quick_scientific_plot import ScientificPlotItem
        item = self._map_click_target.rootObject().findChild(ScientificPlotItem)
        local = item.mapFromScene(position)
        rect, model = item.data_rect(), self._map_view.model
        fx = (local.x() - rect.left()) / rect.width()
        fy = (rect.bottom() - local.y()) / rect.height()
        fx, fy = (1 - fx if model.reverse_x else fx), (1 - fy if model.reverse_y else fy)
        (x_lo, x_hi), (y_lo, y_hi) = model.x_range, model.y_range
        self._map_clicked_at(x_lo + fx * (x_hi - x_lo), y_lo + fy * (y_hi - y_lo))

    def _on_map_scene_clicked(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = self._map_view.view.mapSceneToView(event.scenePos())
        self._map_clicked_at(point.x(), point.y())

    def _map_clicked_at(self, x: float, y: float):
        """``x``/``y`` are in the units shown on the map axes."""
        if self._cube is None:
            return
        scale = self._map_um if self._map_um > 0 else 1.0
        ix, iy = pixel_index(self._grid_x * scale, x), pixel_index(self._grid_y * scale, y)
        if ix is None or iy is None or not np.isfinite(self._cube[iy, ix]).any():
            return                                  # outside the map, or not measured yet
        self._select_point(None if self._selected == (ix, iy) else (ix, iy))

    def _select_point(self, selected):
        """Pin the spectrum plot to one pixel; None follows the latest point again."""
        self._selected = selected
        view = getattr(self._map_view, "view", None)
        if self._selection_item is not None:
            try:
                view.removeItem(self._selection_item)
            except Exception:
                pass
            self._selection_item = None
        if selected is None:
            self._point_lbl.setText(_LATEST_HINT)
            if self._last_pair_records is not None:
                self._show_paired(self._last_pair_records)
            return
        ix, iy = selected
        scale, unit = (self._map_um, "µm") if self._map_um > 0 else (1.0, "V")
        x_v, y_v = float(self._grid_x[ix]), float(self._grid_y[iy])
        where = f"X {x_v:.4f} V, Y {y_v:.4f} V"
        if unit == "µm":
            where = f"X {x_v * scale:.2f} µm, Y {y_v * scale:.2f} µm ({where})"
        self._point_lbl.setText(f"Selected point · column {ix + 1}, row {iy + 1} · {where} · "
                                "click it again to follow the latest point")
        if len(self._channels) > 1 or self._last_pair_records is not None:
            self._show_paired({
                backend: ({"wavelengths": channel["axis"], "counts": channel["cube"][iy, ix],
                           "axis_unit": channel["unit"]}
                          if np.isfinite(channel["cube"][iy, ix]).any() else {"error": "No spectrum at this point"})
                for backend, channel in self._channels.items()})
        else:
            self._curve.setData(self._map_axis, self._cube[iy, ix])
            self._spectrum_stack.setCurrentWidget(self._plot)
        try:
            dx = abs(self._grid_x[1] - self._grid_x[0]) * scale if self._grid_x.size > 1 else 1.0
            dy = abs(self._grid_y[1] - self._grid_y[0]) * scale if self._grid_y.size > 1 else 1.0
            outline = QGraphicsRectItem(QRectF(x_v * scale - dx / 2, y_v * scale - dy / 2, dx, dy))
            pen = pg.mkPen(color="#ffffff", width=2)
            pen.setCosmetic(True)
            outline.setPen(pen)
            outline.setZValue(10)
            view.addItem(outline)
            self._selection_item = outline
        except Exception:
            pass                                    # the outline is only a visual aid

    @Slot()
    def _on_band_changed(self, *_):
        manual = not self._band_full_chk.isChecked()
        self._band_lo.setEnabled(manual)
        self._band_hi.setEnabled(manual)
        self._refresh_map()

    @Slot(object)
    def _on_paired_spectra(self, records):
        self._last_pair_records = records
        if self._selected is None:
            self._show_paired(records)

    def _show_paired(self, records):
        if self._paired_plot_page is None:
            self._paired_plot_page = QWidget()
            self._paired_plots = {}
            layout = QHBoxLayout(self._paired_plot_page)
            layout.setContentsMargins(0, 0, 0, 0)
            for channel in ("lightfield", "andor"):
                column = QVBoxLayout()
                title = QLabel()
                title.setTextFormat(Qt.TextFormat.PlainText)
                plot = create_plot()
                plot.setLabel("left", "Intensity", units="counts")
                curve = plot.plot(pen=pg.mkPen(width=1.5))
                column.addWidget(title)
                column.addWidget(plot, 1)
                layout.addLayout(column, 1)
                self._paired_plots[channel] = (title, plot, curve)
            self._spectrum_stack.addWidget(self._paired_plot_page)
        for backend, record in records.items():
            title, plot, curve = self._paired_plots["lightfield" if backend == "lightfield" else "andor"]
            error = record.get("error")
            title.setText(f"{PAIR_LABELS[backend]} — {error}" if error else PAIR_LABELS[backend])
            if error:
                curve.clear()
            else:
                pixels = record.get("axis_unit") == "pixel"
                plot.setLabel("bottom", "Pixel" if pixels else "Wavelength", units="" if pixels else "nm")
                curve.setData(record["wavelengths"], record["counts"])
        self._spectrum_stack.setCurrentWidget(self._paired_plot_page)

    # ── finish / shutdown ─────────────────────────────────────────────────────
    @Slot()
    def _on_finished(self):
        if self._run_finalized and self._worker is None:
            return
        worker = self._worker
        if self._thread is not None:
            thread = self._thread
            thread.quit()
            if thread.isRunning() and not thread.wait(2000):
                self._log.append("ERROR: Map thread did not stop after completion.")
                return
            self._thread = None
        self._map_timer.stop()
        self._refresh_map()
        run, self._experiment_run = self._experiment_run, None
        output = getattr(worker, "output_path", None)
        if self._run_failed and output is not None:
            # Keep the on-screen log with the data so a failure can be traced later.
            try:
                Path(output).with_name(Path(output).stem + "_run_log.txt").write_text(
                    self._log.toPlainText(), encoding="utf-8")
            except OSError:
                pass
        if run is not None:
            try:
                before = getattr(self, "_run_files_before", set())
                files = [{"path": f, "role": "raw" if f.suffix.lower() == ".csv" else "intermediate"}
                         for f in Path(run.path.parent).glob("*")
                         if f != run.path and f not in before
                         and f.suffix.lower() in {".csv", ".json", ".jsonl", ".txt"}]
                if self._run_failed:
                    result = run.fail(getattr(self, "_error_text", "") or "spatial map failed", files=files)
                elif worker is not None and worker._stop.is_set():
                    result = run.cancel("user stop", files=files)
                else:
                    result = run.complete(files=files)
                if result.get("status") == "failed" and not self._run_failed:
                    detail = (result.get("metadata_error") or result.get("error") or {}).get(
                        "message", "One or more metadata records could not be saved")
                    self._on_error(f"Metadata recording failed: {detail}")
            except Exception as exc:
                self._on_error(f"Metadata finalization error: {exc}")
        self._set_running_ui(False)
        if self._run_failed:
            self._status_lbl.setText("Error")
            set_style_role(self._status_lbl, 'text', tone='danger', size='status')
        else:
            stopped = worker is not None and worker._stop.is_set()
            self._status_lbl.setText("Stopped — partial map saved" if stopped else "Ready")
            set_style_role(self._status_lbl, 'text', tone='muted', size='status')
        self._worker = None
        self._run_finalized = True
        self._emit_busy(False)

    def shutdown(self, timeout_ms=30000):
        """Stop the map worker before controller teardown."""
        if self._worker is not None:
            self._worker.request_stop()
        if self._thread is not None:
            thread = self._thread
            thread.quit()
            if not thread.wait(int(timeout_ms)):
                return False
            self._on_finished()
        self._station_pair.unbind_controller()
        return True
