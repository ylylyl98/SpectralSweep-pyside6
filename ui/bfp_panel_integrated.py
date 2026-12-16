from __future__ import annotations

from ui.style_roles import set_style_role

import os
import re
import sys
import time
import hashlib
import uuid
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, TYPE_CHECKING

import numpy as np
import pyqtgraph as pg
from ui.plot_factory import create_plot, create_image_view
from PySide6.QtCore import Qt, QObject, QSignalBlocker, QThread, QTimer, Signal, Slot, QRectF
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from matplotlib.figure import Figure

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.bfp_analysis import (
    compute_rc_contrast,
    compute_rc_division,
    compute_rc_subtract,
    limits_from_pair,
    moving_average_1d,
    rc_suffix_brc,
    rc_suffix_frc,
    repeated_gradient,
    validate_odd_window,
)
from utils.bfp_io import (
    FullImageData,
    binned_axis_unit,
    detect_csv_mode,
    interpolate_1d_to_reference,
    interp_image_to_grid,
    load_binned_csv,
    load_full_image_csv,
    save_binned_csv,
    save_csv_atomic,
    save_full_image_csv,
    save_sensor_frame_csv,
)
from utils.config import cfg
from utils.spectral_axis import validate_pixel_spectrum
from utils.filename_builder import sample_folder_name
from app.lightfield_metadata import bind_lightfield_metadata, set_lightfield_context
from copy import deepcopy
from ui.sensor_readout_preflight import ensure_sensor_readout
from ui.spectrum_pair import SpectrumPairCapture, SpectrumPairDisplay
from ui.station_pair_controls import PAIR_LABELS, StationPairControls
from ui.center_follow import follow_actual_center
from ui.local_exposure import ExposureEditor
from app.experiment_metadata import ExperimentMetadataService, instrument_inventory


def _electrical_snapshot(widget):
    """Use timestamped sidebar readings; never issue I/O during metadata capture."""
    owner = widget
    while owner is not None:
        provider = getattr(owner, "_sidebar_snapshot_provider", None)
        if callable(provider):
            return provider()
        owner = owner.parentWidget()
    return {"available": False, "reason": "No instrument snapshot provider"}
from app.power_reading import power_correction_factor
from ui.workflow_sections import compact_form_rows, divide_grid_fields

pg.setConfigOption("background", "w")
pg.setConfigOption("foreground", "k")

MATERIAL_OPTIONS = ["tBN", "bBN", "biBN", "monoWS2", "monoWSe2", "WSe2/WS2", "Custom"]
EXPERIMENT_OPTIONS = ["PL", "Ref"]
PNG_EXPORT_DPI = 300
PNG_SIZE_OPTIONS = (
    ("4 × 4 in", (4.0, 4.0)),
    ("3 × 4 in", (3.0, 4.0)),
)


def _bfp_device_id(path: Optional[Path]) -> str:
    """Recover the existing shared device folder from a BFP output path."""
    if path is not None:
        try:
            return path.parent.parent.name.strip()
        except Exception:
            pass
    return ""


def _input_identity(path: str | Path, role: str) -> dict:
    """Capture the exact input used by an RC computation."""
    candidate = Path(path).expanduser().resolve()
    digest = hashlib.sha256()
    size = 0
    try:
        with candidate.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        sha256 = digest.hexdigest()
    except OSError:
        sha256 = None
    parent_experiment_id = None
    # If the source is an output of a recorded acquisition, retain the parent
    # experiment link with the compute-time identity.  This is intentionally a
    # small directory-local lookup and never places the absolute source path
    # in the portable sidecar settings.
    try:
        direct = (candidate.with_name(candidate.name + ".experiment.metadata.json"),
                  candidate.with_suffix(".experiment.metadata.json"))
        legacy = sorted(candidate.parent.glob("*.experiment.metadata.json"),
                        key=lambda item: item.stat().st_mtime_ns, reverse=True)
        for sidecar in dict.fromkeys((*direct, *legacy)):
            try:
                data = ExperimentMetadataService.load_metadata(sidecar)
            except (OSError, ValueError, TypeError):
                continue
            listed = data.get("files", []) if isinstance(data, dict) else []
            if not isinstance(listed, list):
                continue
            if any(Path(str(item.get("path", ""))).name == candidate.name
                   and str(item.get("role", "")) in {"raw", "processed"}
                   and (not item.get("sha256") or item.get("sha256") == sha256)
                   for item in listed if isinstance(item, dict)):
                parent_experiment_id = data.get("experiment_id")
                break
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        parent_experiment_id = None
    return {"role": str(role), "path": str(candidate), "name": candidate.name,
            "size_bytes": size, "sha256": sha256,
            "captured_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "parent_experiment_id": parent_experiment_id}


def _frozen_input(run, path: str | Path, identity: dict, kind: str, *, persist: bool = True) -> None:
    """Register an input while retaining the compute-time content identity."""
    # Keep the historical ``metadata`` file role for compatibility while the
    # explicit input_role records whether this was sample or background.
    register = run.register_file if persist else run._register_file
    register(
        path, role="metadata", kind=kind, external=True,
        frozen_identity=identity,
        details={"input_role": identity.get("role"),
                 "parent_experiment_id": identity.get("parent_experiment_id")},
    )


def _record_rc_inputs(run, inputs, kind: str, context: str) -> None:
    """Persist both frozen input links together; the full context is in settings."""
    with run._lock:
        for role, path, identity in inputs:
            _frozen_input(run, path, identity if isinstance(identity, dict) else {"role": role},
                          kind, persist=False)
        if run._files_dirty:
            run._write()
        event = run.record_processing({"processing_context_ref": {
            "metadata_file": run.path.name,
            "json_pointer": "/settings/requested/processing_context",
        }}, context=context)
        if event is None:
            raise RuntimeError("RC processing metadata could not be durably recorded")


def _finish_rc_output(run, path: Path, role: str, context: str):
    """Register an output and finalize once; identical repeated saves are a no-op."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    portable = path.resolve().relative_to(run.service.output_root).as_posix()
    with run._lock:
        previous = next((item for item in run.metadata.get("files", [])
                         if item.get("path") == portable and item.get("role") == role), None)
        if (previous is not None and previous.get("sha256") == sha256
                and run.metadata.get("status") == "completed" and not run._files_dirty):
            return run
        run._register_file(path, role, details={"sha256": sha256})
        event = run.record_export({"path": path.name, "role": role, "context": context,
                                   "sha256": sha256}, output={"file": path.name})
        if event is None:
            raise RuntimeError("RC export metadata could not be durably recorded")
        if run.metadata.get("status") == "running":
            result = run.complete({"context": context})
            if result.get("status") != "completed":
                raise RuntimeError("RC export metadata finalization failed")
        elif run._files_dirty:
            run._write()
    return run


def _make_png_size_combo() -> QComboBox:
    combo = QComboBox()
    for label, size_inches in PNG_SIZE_OPTIONS:
        combo.addItem(label, size_inches)
    combo.setToolTip(
        "PNG dimensions are width × height at 300 DPI.\n"
        "4 × 4 in = 1200 × 1200 px\n"
        "3 × 4 in = 900 × 1200 px"
    )
    combo.setMinimumContentsLength(8)
    return combo


def _selected_png_size(combo: QComboBox) -> tuple[float, float]:
    value = combo.currentData()
    if isinstance(value, (tuple, list)) and len(value) == 2:
        try:
            width, height = float(value[0]), float(value[1])
            if width > 0 and height > 0:
                return width, height
        except (TypeError, ValueError):
            pass
    return PNG_SIZE_OPTIONS[0][1]


def _sanitize(text: str) -> str:
    text = str(text or "").strip()
    if not text:
        return ""
    text = re.sub(r'[\\/:*?"<>|]', "-", text)
    text = re.sub(r"\s+", "", text)
    return text


def _optional_float(text: str, field_name: str) -> Optional[float]:
    text = str(text).strip()
    if text == "":
        return None
    try:
        return float(text)
    except Exception as exc:
        raise ValueError(f"{field_name} must be a number or blank.") from exc


def _now_time() -> str:
    return datetime.now().strftime("%H%M%S")


def _get_wls(spec) -> np.ndarray:
    if spec is None:
        return np.array([])
    try:
        if hasattr(spec, "calibration_wavelengths"):
            return np.asarray(list(spec.calibration_wavelengths()), dtype=float).ravel()
    except Exception:
        pass
    setup = getattr(spec, "setup", None)
    if setup is not None:
        try:
            return np.asarray(setup.get_wavelength_calibration(), dtype=float).ravel()
        except Exception:
            pass
    return np.array([])


def _do_raw_acquire(setup, roi_mode: str) -> np.ndarray:
    roi = (roi_mode or "").strip().lower()
    if roi.startswith("full") and hasattr(setup, "acquire_2d"):
        return np.asarray(setup.acquire_2d())
    return np.asarray(setup.acquire())


def _normalize_acquired_data(raw: np.ndarray, wl: np.ndarray, requested_mode: str) -> tuple[str, tuple]:
    arr = np.asarray(raw, dtype=float)
    wl = np.asarray(wl, dtype=float).ravel()
    if arr.ndim == 1 and wl.size == arr.size:
        return "binned", (wl, arr)
    if arr.ndim == 2:
        if wl.size == arr.shape[1]:
            return "full", (wl, np.arange(arr.shape[0], dtype=float), arr)
        if wl.size == arr.shape[0]:
            return "full", (wl, np.arange(arr.shape[1], dtype=float), arr.T)
    if requested_mode.startswith("bin"):
        x = wl if wl.size == arr.size else np.arange(arr.size, dtype=float)
        return "binned", (x, arr.ravel())
    if arr.ndim == 2:
        x = wl if wl.size == arr.shape[1] else np.arange(arr.shape[1], dtype=float)
        return "full", (x, np.arange(arr.shape[0], dtype=float), arr)
    x = wl if wl.size == arr.size else np.arange(arr.size, dtype=float)
    return "binned", (x, arr.ravel())


def _next_run_index(save_dir: Path, prefix_without_time_and_run: str) -> int:
    if not save_dir.is_dir():
        return 1
    patt = re.compile(re.escape(prefix_without_time_and_run) + r"_\d{6}_(\d{3})$")
    max_run = 0
    with os.scandir(save_dir) as entries:
        for entry in entries:
            match = patt.fullmatch(os.path.splitext(entry.name)[0])
            if match and entry.is_file():
                max_run = max(max_run, int(match.group(1)))
    return max_run + 1


def _save_figure_atomic(path: Path, fig: Figure, dpi: int = 300) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp{path.suffix}")
    fig.savefig(tmp, format=path.suffix.lstrip(".") or "png", dpi=dpi, bbox_inches="tight")
    if not tmp.exists() or tmp.stat().st_size == 0:
        raise IOError(f"Failed to create image file: {path}")
    tmp.replace(path)


def _save_png(path: Path, data: np.ndarray, wls: np.ndarray, y_axis: Optional[np.ndarray] = None, scale: str = "Linear", cmap: str = "gray", axis_unit: str = "nm") -> None:
    from matplotlib.figure import Figure

    arr = np.asarray(data, dtype=float)
    fig = Figure(figsize=(7.5, 4.2), dpi=140)
    ax = fig.add_subplot(111)
    if arr.ndim == 2:
        img_show = np.log1p(np.clip(arr, 0, None)) if scale.lower().startswith("log") else arr
        x = np.asarray(wls, dtype=float).ravel()
        y = np.asarray(y_axis, dtype=float).ravel() if y_axis is not None else np.arange(arr.shape[0], dtype=float)
        extent = [float(x.min()), float(x.max()), float(y.min()), float(y.max())] if x.size == arr.shape[1] else None
        im = ax.imshow(img_show, origin="lower", aspect="auto", extent=extent, cmap=cmap, interpolation="nearest")
        ax.set_xlabel("Wavelength (nm)" if extent else "X (px)")
        ax.set_ylabel("Pixel")
        fig.colorbar(im, ax=ax, fraction=0.04, pad=0.03)
    else:
        y = arr.ravel()
        x = np.asarray(wls, dtype=float).ravel()
        if x.size != y.size:
            x = np.arange(y.size, dtype=float)
        ax.plot(x, y, linewidth=1.1)
        ax.set_xlabel("Wavelength (nm)" if axis_unit == "nm" and np.asarray(wls).size == y.size else "Pixel")
        ax.set_ylabel("Intensity")
        ax.grid(True, alpha=0.2)
    fig.tight_layout()
    _save_figure_atomic(path, fig, dpi=300)


def _axis_rect(x_axis: np.ndarray, y_axis: np.ndarray) -> QRectF:
    def _bounds(values: np.ndarray) -> tuple[float, float]:
        arr = np.asarray(values, dtype=float).ravel()
        if arr.size == 0:
            return 0.0, 1.0
        if arr.size == 1:
            return float(arr[0]) - 0.5, 1.0
        step = float(np.median(np.diff(arr)))
        if not np.isfinite(step) or abs(step) < 1e-12:
            step = 1.0
        start = float(arr[0] - step / 2.0)
        end = float(arr[-1] + step / 2.0)
        origin = min(start, end)
        span = abs(end - start)
        return origin, span if span > 0 else 1.0

    x0, width = _bounds(x_axis)
    y0, height = _bounds(y_axis)
    return QRectF(x0, y0, width, height)


def _set_image_axes(image_view: pg.ImageView, image: np.ndarray, x_axis: np.ndarray, y_axis: np.ndarray, *, auto_levels: bool = True, auto_range: bool = True) -> None:
    image_view.setImage(np.asarray(image, dtype=float).T, autoLevels=auto_levels, autoRange=auto_range)
    rect = _axis_rect(x_axis, y_axis)
    image_view.getImageItem().setRect(rect)
    if auto_range:
        x0 = float(rect.left())
        x1 = float(rect.left() + rect.width())
        y0 = float(rect.top())
        y1 = float(rect.top() + rect.height())
        if hasattr(image_view, "view") and image_view.view is not None:
            image_view.view.setXRange(x0, x1, padding=0.0)
            image_view.view.setYRange(y0, y1, padding=0.0)


def _auto_image_levels(image: np.ndarray) -> tuple[float, float]:
    arr = np.asarray(image, dtype=float)
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return 0.0, 1.0
    lo, hi = np.nanpercentile(finite, [1, 99])
    if not np.isfinite(lo):
        lo = float(np.nanmin(finite))
    if not np.isfinite(hi):
        hi = float(np.nanmax(finite))
    if hi <= lo:
        hi = lo + 1.0
    return float(lo), float(hi)


@dataclass
class _AcquiredRecord:
    data: np.ndarray
    wls: np.ndarray
    mode: str
    y_axis: Optional[np.ndarray] = None
    csv_path: Optional[Path] = None
    acquisition_ids: tuple[str, ...] = ()
    axis_unit: str = "nm"
    lightfield_frame: bool = False


class _AcquireWorker(QObject):
    result = Signal(object)
    error = Signal(str)
    status = Signal(str)
    finished = Signal()

    def __init__(self, lf6_ctrl, roi_mode: str, center_nm: float, exposure_ms: float, epf: int, repeat: int, auto_apply: bool, warmup: bool):
        super().__init__()
        self._ctrl = lf6_ctrl
        self._roi_mode = roi_mode
        self._center_nm = center_nm
        self._exposure_ms = exposure_ms
        self._epf = int(epf)
        self._repeat = max(1, int(repeat))
        self._auto_apply = auto_apply
        self._warmup = warmup

    @Slot()
    def run(self):
        try:
            spec = self._ctrl.adapter if self._ctrl and self._ctrl.is_connected else None
            if spec is None:
                raise RuntimeError("LF6 not connected.")
            setup = getattr(spec, "setup", spec)
            local_usb = getattr(self._ctrl, "local_winusb_active", False)
            if local_usb and self._roi_mode.lower().startswith("full"):
                raise ValueError("Local InGaAs provides a 512 × 1 spectrum. Select Bin all.")
            ensure_path = getattr(self._ctrl, "ensure_light_path", None)
            if callable(ensure_path):
                ensure_path()
            if self._auto_apply or local_usb:
                self.status.emit("Applying settings...")
                prepare = getattr(self._ctrl, "configure_for_acquisition", None)
                if callable(prepare):
                    prepare(center_nm=float(self._center_nm), exposure_ms=float(self._exposure_ms), frames=int(self._epf))
                else:
                    prepare = getattr(spec, "configure_for_acquisition", None)
                    if not callable(prepare):
                        raise RuntimeError("LF6 acquisition preparation surface is unavailable")
                    prepare(center_nm=float(self._center_nm), exposure_ms=float(self._exposure_ms), frames=int(self._epf))
                if getattr(self._ctrl, "backend", "lightfield") != "lightfield":
                    roi = (self._roi_mode or "").strip().lower()
                    if roi.startswith("full") and hasattr(setup, "change_roi_FullSensor"):
                        setup.change_roi_FullSensor()
                    elif ("bin" in roi or "line" in roi) and hasattr(setup, "change_roi_LineSensor"):
                        setup.change_roi_LineSensor()
            sensor_prepare = getattr(self._ctrl, "prepare_sensor_for_acquisition", None)
            sensor = None
            if callable(sensor_prepare):
                mode = "2d" if (self._roi_mode or "").strip().lower().startswith("full") else "1d"
                sensor = sensor_prepare(mode=mode)
            lightfield_frame = isinstance(sensor, dict) and sensor.get("mode") == "full_sensor"
            axis_unit = getattr(self._ctrl, "scan_axis_unit", "nm")
            wls = None
            if local_usb:
                wls = np.array(spec.calibration_wavelengths(), dtype=float, copy=True)

            def capture():
                nonlocal wls
                if lightfield_frame:
                    axis, image = spec.acquire()
                    if wls is None:
                        wls = np.array(axis, dtype=float, copy=True)
                    if not np.array_equal(axis, wls) or np.shape(image) != (sensor["sensor_height"], wls.size):
                        raise RuntimeError("LightField Full Sensor geometry or calibration changed between frames.")
                    return image
                if local_usb:
                    axis, counts = spec.acquire()
                    if axis_unit == "pixel":
                        validate_pixel_spectrum(wls, axis, counts)
                    elif not np.array_equal(wls, axis) or np.shape(counts) != wls.shape:
                        raise RuntimeError("BFP capture differs from the prepared wavelength axis")
                    return counts
                return _do_raw_acquire(setup, self._roi_mode)

            if self._warmup:
                self.status.emit("Warm-up acquisition...")
                set_lightfield_context(self._ctrl, purpose="warmup")
                if local_usb:
                    capture()
                else:
                    try:
                        capture()
                    except Exception:
                        pass
            stack = []
            acquisition_ids = []
            for idx in range(self._repeat):
                self.status.emit(f"Acquiring frame {idx + 1}/{self._repeat}...")
                acquisition_id = str(uuid.uuid4())
                acquisition_ids.append(acquisition_id)
                set_lightfield_context(self._ctrl, purpose="measurement", repeat_index=idx + 1,
                                       acquisition_id=acquisition_id)
                stack.append(np.asarray(capture(), dtype=float))
            raw = np.mean(np.stack(stack, axis=0), axis=0)
            if not local_usb and not lightfield_frame:
                wls = _get_wls(spec)
            mode, payload = _normalize_acquired_data(raw, wls, self._roi_mode.lower())
            if mode == "binned":
                wl_plot, spectrum = payload
                record = _AcquiredRecord(np.asarray(spectrum, dtype=float), np.asarray(wl_plot, dtype=float), mode="binned",
                                         acquisition_ids=tuple(acquisition_ids), axis_unit=axis_unit)
            else:
                wl_plot, y_axis, image = payload
                if lightfield_frame:
                    y_axis = y_axis + 1
                record = _AcquiredRecord(np.asarray(image, dtype=float), np.asarray(wl_plot, dtype=float), mode="full",
                                         y_axis=np.asarray(y_axis, dtype=float), acquisition_ids=tuple(acquisition_ids),
                                         lightfield_frame=lightfield_frame)
            self.result.emit(record)
            self.status.emit("Done.")
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class _DisplayWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._tabs = QTabWidget()
        lay.addWidget(self._tabs, stretch=1)
        self._imgview = create_image_view(view=pg.PlotItem())
        self._imgview.ui.roiBtn.hide()
        self._imgview.ui.menuBtn.hide()
        self._imgview.setMinimumHeight(240)
        self._imgview.getView().setAspectLocked(False)
        self._imgview.view.setLabel("bottom", "Wavelength", units="nm")
        self._imgview.view.setLabel("left", "Y Pixel")
        self._imgview.view.showGrid(x=True, y=True, alpha=0.2)
        self._tabs.addTab(self._imgview, "2D Frame")
        self._pw = create_plot()
        self._pw.setLabel("bottom", "Wavelength", units="nm")
        self._pw.setLabel("left", "Intensity")
        self._pw.showGrid(x=True, y=True, alpha=0.3)
        self._curve = self._pw.plot(pen=pg.mkPen("#1565C0", width=1.5))
        self._tabs.addTab(self._pw, "1D Spectrum")
        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("Scale:"))
        self._scale_combo = QComboBox()
        self._scale_combo.addItems(["Linear", "Log"])
        ctrl.addWidget(self._scale_combo)
        ctrl.addWidget(QLabel("Cmap:"))
        self._cmap_combo = QComboBox()
        self._cmap_combo.addItems(["gray", "viridis", "plasma", "magma", "inferno"])
        ctrl.addWidget(self._cmap_combo)
        self._auto_color_chk = QCheckBox("Auto Color")
        self._auto_color_chk.setChecked(True)
        ctrl.addWidget(self._auto_color_chk)
        ctrl.addStretch()
        self._shape_lbl = QLabel("No data")
        ctrl.addWidget(self._shape_lbl)
        lay.addLayout(ctrl)
        self._data: Optional[np.ndarray] = None
        self._wls = np.array([])
        self._y_axis: Optional[np.ndarray] = None
        self._cmap_combo.currentTextChanged.connect(self._apply_cmap)
        self._auto_color_chk.toggled.connect(self._refresh_image_levels)
        self._apply_cmap("gray")

    def _apply_cmap(self, name: str):
        try:
            self._imgview.setColorMap(pg.colormap.get(name))
        except Exception:
            pass

    def update_data(self, data: np.ndarray, wls: np.ndarray, y_axis: Optional[np.ndarray] = None, axis_unit: str = "nm"):
        self._data = np.asarray(data, dtype=float)
        self._wls = np.asarray(wls, dtype=float).ravel()
        self._y_axis = None if y_axis is None else np.asarray(y_axis, dtype=float).ravel()
        if self._data.ndim == 2:
            y_map = self._y_axis if self._y_axis is not None and self._y_axis.size == self._data.shape[0] else np.arange(self._data.shape[0], dtype=float)
            x_map = self._wls if self._wls.size == self._data.shape[1] else np.arange(self._data.shape[1], dtype=float)
            _set_image_axes(self._imgview, self._data, x_map, y_map, auto_levels=self._auto_color_chk.isChecked(), auto_range=True)
            self._refresh_image_levels()
            self._shape_lbl.setText(f"Shape: {self._data.shape[0]}x{self._data.shape[1]}")
            self._tabs.setCurrentIndex(0)
        else:
            y = self._data.ravel()
            self._pw.setLabel("bottom", "Pixel" if axis_unit == "pixel" else "Wavelength",
                              units=None if axis_unit == "pixel" else "nm")
            x = self._wls if self._wls.size == y.size else np.arange(y.size, dtype=float)
            self._curve.setData(x, y)
            self._shape_lbl.setText(f"Points: {y.size}")
            self._tabs.setCurrentIndex(1)

    def clear(self):
        self._data = None
        self._wls = np.array([])
        self._y_axis = None
        self._curve.setData([], [])
        self._imgview.setImage(np.zeros((1, 1)))
        self._shape_lbl.setText("No data")

    def _refresh_image_levels(self):
        if self._data is None or self._data.ndim != 2:
            return
        if self._auto_color_chk.isChecked():
            self._imgview.setLevels(*_auto_image_levels(self._data))


class _BgPanel(QGroupBox):
    def __init__(self, parent=None):
        super().__init__("Background Subtraction (R-R0)/R0", parent)
        lay = QFormLayout(self)
        self._enable_chk = QCheckBox("Enable")
        lay.addRow("", self._enable_chk)
        row = QHBoxLayout()
        self._path_edit = QLineEdit()
        self._path_edit.setReadOnly(True)
        self._browse_btn = QPushButton("Browse...")
        row.addWidget(self._path_edit)
        row.addWidget(self._browse_btn)
        lay.addRow("BG file:", row)
        self._tol_spin = QDoubleSpinBox()
        self._tol_spin.setRange(0, 100)
        self._tol_spin.setDecimals(6)
        self._tol_spin.setValue(0.001)
        self._tol_spin.setSuffix(" nm")
        lay.addRow("Lambda tol:", self._tol_spin)
        self._status_lbl = QLabel("")
        set_style_role(self._status_lbl, 'text', tone='muted', size='caption')
        lay.addRow("", self._status_lbl)
        self._bg_data: Optional[np.ndarray] = None
        self._bg_wls = np.array([])
        self._axis_unit = "nm"
        self._browse_btn.clicked.connect(self._on_browse)

    @Slot()
    def _on_browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select background CSV", str(cfg.base_out), "CSV files (*.csv)")
        if path:
            self.load_path(path)

    def load_path(self, path: str) -> None:
        self._path_edit.setText(path)
        try:
            mode = detect_csv_mode(path)
            if mode == "binned":
                wl, y = load_binned_csv(path)
                self._bg_data = y
                self._bg_wls = wl
                self._axis_unit = binned_axis_unit(path)
            else:
                full = load_full_image_csv(path)
                self._bg_data = full.image
                self._bg_wls = full.wl
                self._axis_unit = "nm"
            self._status_lbl.setText(f"Loaded: {Path(path).name}")
            set_style_role(self._status_lbl, 'text', tone='success', size='caption')
        except Exception as exc:
            self._bg_data = None
            self._bg_wls = np.array([])
            self._status_lbl.setText(f"Error: {exc}")
            set_style_role(self._status_lbl, 'text', tone='danger', size='caption')

    def apply_to(self, data: np.ndarray, wls: np.ndarray, axis_unit="nm") -> tuple[bool, np.ndarray, str]:
        if not self._enable_chk.isChecked() or self._bg_data is None:
            return False, np.asarray(data, dtype=float), "Background not applied."
        meas = np.asarray(data, dtype=float)
        if axis_unit != self._axis_unit:
            return False, meas, "Sample and background use different spectral axis units."
        bg = np.asarray(self._bg_data, dtype=float)
        if meas.shape != bg.shape or meas.ndim != bg.ndim:
            return False, meas, f"shape mismatch {meas.shape} vs {bg.shape}"
        mw = np.asarray(wls, dtype=float).ravel()
        bw = np.asarray(self._bg_wls, dtype=float).ravel()
        if axis_unit == "pixel":
            if not np.array_equal(mw, bw):
                return False, meas, "Background detector pixels differ from the sample."
        elif mw.size and bw.size and mw.size == bw.size:
            delta = float(np.nanmax(np.abs(mw - bw)))
            if delta > self._tol_spin.value():
                return False, meas, f"lambda mismatch: max |dLambda|={delta:.4g} nm"
        out = np.where(np.abs(bg) > 1e-12, (meas - bg) / bg, np.nan)
        return True, out, "(R-R0)/R0 applied"


class _BRCWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._wl: Optional[np.ndarray] = None
        self._sample: Optional[np.ndarray] = None
        self._bg_scaled: Optional[np.ndarray] = None
        self._result: Optional[np.ndarray] = None
        self._rc_run = None
        self._rc_context_key = None
        self._rc_processing_context = None
        self._rc_processing_context = None
        self._build()
        self._wire()
        self.load_config()

    def _build(self):
        root = QVBoxLayout(self)
        controls = QGridLayout()
        self._sample_edit = QLineEdit()
        self._bg_edit = QLineEdit()
        self._browse_sample_btn = QPushButton("Browse...")
        self._browse_bg_btn = QPushButton("Browse...")
        controls.addWidget(QLabel("Sample CSV:"), 0, 0)
        controls.addWidget(self._sample_edit, 0, 1)
        controls.addWidget(self._browse_sample_btn, 0, 2)
        controls.addWidget(QLabel("Background CSV:"), 1, 0)
        controls.addWidget(self._bg_edit, 1, 1)
        controls.addWidget(self._browse_bg_btn, 1, 2)
        self._scale_spin = QDoubleSpinBox()
        self._scale_spin.setRange(0.0, 3.0)
        self._scale_spin.setDecimals(2)
        self._scale_spin.setSingleStep(0.01)
        self._mode_combo = QComboBox()
        self._mode_combo.addItems(["contrast", "subtract", "division", "derivative"])
        self._smooth_spin = QSpinBox()
        self._smooth_spin.setRange(1, 9999)
        self._order_combo = QComboBox()
        self._order_combo.addItems(["1", "2", "3"])
        controls.addWidget(QLabel("Scale c:"), 2, 0)
        controls.addWidget(self._scale_spin, 2, 1)
        controls.addWidget(QLabel("Mode:"), 2, 2)
        controls.addWidget(self._mode_combo, 2, 3)
        controls.addWidget(QLabel("Smooth:"), 3, 0)
        controls.addWidget(self._smooth_spin, 3, 1)
        controls.addWidget(QLabel("Order:"), 3, 2)
        controls.addWidget(self._order_combo, 3, 3)
        self._xmin_edit = QLineEdit()
        self._xmax_edit = QLineEdit()
        self._ymin_edit = QLineEdit()
        self._ymax_edit = QLineEdit()
        controls.addWidget(QLabel("X min:"), 4, 0)
        controls.addWidget(self._xmin_edit, 4, 1)
        controls.addWidget(QLabel("X max:"), 4, 2)
        controls.addWidget(self._xmax_edit, 4, 3)
        controls.addWidget(QLabel("Y min:"), 5, 0)
        controls.addWidget(self._ymin_edit, 5, 1)
        controls.addWidget(QLabel("Y max:"), 5, 2)
        controls.addWidget(self._ymax_edit, 5, 3)
        self._compute_btn = QPushButton("Compute")
        self._save_csv_btn = QPushButton("Save CSV")
        self._save_png_btn = QPushButton("Save PNG")
        self._auto_color_chk = QCheckBox("Auto Color")
        self._auto_color_chk.setChecked(True)
        self._save_csv_btn.setEnabled(False)
        self._save_png_btn.setEnabled(False)
        controls.addWidget(self._compute_btn, 6, 2)
        controls.addWidget(self._save_csv_btn, 6, 3)
        controls.addWidget(self._save_png_btn, 6, 4)
        controls.addWidget(self._auto_color_chk, 6, 1)
        divide_grid_fields(controls, 2, range(2, 6))
        root.addLayout(controls)
        plots = QHBoxLayout()
        self._left_plot = create_plot()
        self._left_plot.showGrid(x=True, y=True, alpha=0.25)
        self._left_plot.addLegend()
        self._sample_curve = self._left_plot.plot(pen=pg.mkPen("#1565C0", width=1.5), name="Sample")
        self._bg_curve = self._left_plot.plot(pen=pg.mkPen("#C62828", width=1.5), name="Scaled BG")
        self._right_plot = create_plot()
        self._right_plot.showGrid(x=True, y=True, alpha=0.25)
        self._result_curve = self._right_plot.plot(pen=pg.mkPen("#2E7D32", width=1.5))
        plots.addWidget(self._left_plot, 1)
        plots.addWidget(self._right_plot, 1)
        root.addLayout(plots, stretch=1)
        self._info_lbl = QLabel("")
        root.addWidget(self._info_lbl)

    def _wire(self):
        self._browse_sample_btn.clicked.connect(lambda: self._browse_target(self._sample_edit))
        self._browse_bg_btn.clicked.connect(lambda: self._browse_target(self._bg_edit))
        self._compute_btn.clicked.connect(self.compute)
        self._save_csv_btn.clicked.connect(self.save_csv)
        self._save_png_btn.clicked.connect(self.save_png)
        for widget in (self._sample_edit, self._bg_edit, self._xmin_edit, self._xmax_edit, self._ymin_edit, self._ymax_edit):
            widget.editingFinished.connect(self.compute)
        self._mode_combo.currentTextChanged.connect(self.compute)
        self._scale_spin.valueChanged.connect(self.compute)
        self._smooth_spin.valueChanged.connect(self.compute)
        self._order_combo.currentTextChanged.connect(self.compute)

    def _browse_target(self, target: QLineEdit):
        path, _ = QFileDialog.getOpenFileName(self, "Select binned CSV", str(cfg.base_out), "CSV files (*.csv)")
        if path:
            target.setText(path)
            self.compute()

    def load_config(self):
        rc = cfg.bfp_rc
        self._sample_edit.setText(rc.brc_sample)
        self._bg_edit.setText(rc.brc_bg)
        self._scale_spin.setValue(float(rc.brc_scale))
        self._mode_combo.setCurrentText(rc.brc_calc)
        self._smooth_spin.setValue(int(rc.brc_smooth_window))
        self._order_combo.setCurrentText(str(rc.brc_diff_order))
        self._xmin_edit.setText(rc.brc_xmin)
        self._xmax_edit.setText(rc.brc_xmax)
        self._ymin_edit.setText(rc.brc_ymin)
        self._ymax_edit.setText(rc.brc_ymax)

    def save_config(self):
        rc = cfg.bfp_rc
        rc.brc_sample = self._sample_edit.text().strip()
        rc.brc_bg = self._bg_edit.text().strip()
        rc.brc_scale = float(self._scale_spin.value())
        rc.brc_calc = self._mode_combo.currentText()
        rc.brc_smooth_window = int(self._smooth_spin.value())
        rc.brc_diff_order = int(self._order_combo.currentText())
        rc.brc_xmin = self._xmin_edit.text().strip()
        rc.brc_xmax = self._xmax_edit.text().strip()
        rc.brc_ymin = self._ymin_edit.text().strip()
        rc.brc_ymax = self._ymax_edit.text().strip()

    def set_sample_path(self, path: Path):
        self._sample_edit.setText(str(path))
        self.compute()

    def set_background_path(self, path: Path):
        self._bg_edit.setText(str(path))
        self.compute()

    @Slot()
    def compute(self):
        # A new successful computation starts a new export context.  Metadata
        # is intentionally deferred until the first CSV/PNG export.
        self._rc_run = None
        self._rc_context_key = None
        self._rc_processing_context = None
        self._save_csv_btn.setEnabled(False)
        self._save_png_btn.setEnabled(False)
        self.save_config()
        sample_path = self._sample_edit.text().strip()
        bg_path = self._bg_edit.text().strip()
        if not sample_path or not bg_path:
            return
        try:
            if detect_csv_mode(sample_path) != "binned" or detect_csv_mode(bg_path) != "binned":
                raise ValueError("Binned RC tab only accepts binned CSV files.")
            wl_s, s = load_binned_csv(sample_path)
            wl_b, b = load_binned_csv(bg_path)
            axis_unit = binned_axis_unit(sample_path)
            if axis_unit != binned_axis_unit(bg_path):
                raise ValueError("Sample and background use different spectral axis units.")
            if axis_unit == "pixel":
                validate_pixel_spectrum(wl_s, wl_b, b)
                wl_common, b_i, s_i = wl_s, b, s
            else:
                wl_common, b_i = interpolate_1d_to_reference(wl_s, wl_b, b)
                s_i = np.interp(wl_common, wl_s, s)
            scale = self._scale_spin.value()
            b_scaled = scale * b_i
            mode = self._mode_combo.currentText()
            smooth_window = None
            if mode == "contrast":
                result = compute_rc_contrast(s_i, b_i, scale=scale)
            elif mode == "subtract":
                result = compute_rc_subtract(s_i, b_i, scale=scale)
            elif mode == "division":
                result = compute_rc_division(s_i, b_i, scale=scale)
            else:
                smooth_window = validate_odd_window(self._smooth_spin.value(), wl_common.size)
                rc_curve = compute_rc_contrast(s_i, b_i, scale=scale)
                result = repeated_gradient(wl_common, moving_average_1d(rc_curve, smooth_window), int(self._order_combo.currentText()))
            x0 = _optional_float(self._xmin_edit.text(), "x min")
            x1 = _optional_float(self._xmax_edit.text(), "x max")
            y0 = _optional_float(self._ymin_edit.text(), "y min")
            y1 = _optional_float(self._ymax_edit.text(), "y max")
            x_lo, x_hi = limits_from_pair(wl_common, x0, x1)
            mask = (wl_common >= x_lo) & (wl_common <= x_hi)
            if mask.sum() < 2:
                raise ValueError("Selected x range does not overlap the data.")
            wl_show = wl_common[mask]
            result_show = result[mask]
            sample_show = s_i[mask]
            bg_show = b_scaled[mask]
            self._sample_curve.setData(wl_show, sample_show)
            self._bg_curve.setData(wl_show, bg_show)
            self._result_curve.setData(wl_show, result_show)
            for plot in (self._left_plot, self._right_plot):
                plot.setLabel("bottom", "Pixel" if axis_unit == "pixel" else "Wavelength",
                              units=None if axis_unit == "pixel" else "nm")
            if y0 is not None or y1 is not None:
                y_lo = float(np.nanmin(result_show)) if y0 is None else y0
                y_hi = float(np.nanmax(result_show)) if y1 is None else y1
                self._right_plot.setYRange(y_lo, y_hi, padding=0.0)
            self._wl = wl_show
            self._axis_unit = axis_unit
            self._sample = sample_show
            self._bg_scaled = bg_show
            self._result = result_show
            self._rc_context_key = (
                sample_path, bg_path, self._mode_combo.currentText(),
                float(self._scale_spin.value()), int(self._order_combo.currentText()),
                tuple(np.asarray(wl_show).tolist()),
            )
            self._rc_processing_context = {
                "inputs": {"sample": _input_identity(sample_path, "sample"),
                           "background": _input_identity(bg_path, "background")},
                "processing": {"mode": mode, "scale": float(scale),
                               "smoothing_window": smooth_window,
                               "gradient_order": int(self._order_combo.currentText()),
                               "interpolation": "none" if axis_unit == "pixel" else "linear_to_sample_axis",
                               "crop": {"x_min": x0, "x_max": x1, "y_min": y0, "y_max": y1}},
                "result": {"rows": int(wl_show.size), "axis_unit": axis_unit,
                           ("pixel" if axis_unit == "pixel" else "wavelength_nm"): wl_show.tolist()},
            }
            self._save_csv_btn.setEnabled(True)
            self._save_png_btn.setEnabled(True)
            self._info_lbl.setText(f"Binned result ready | x = {wl_show.min():.3f} to {wl_show.max():.3f} {axis_unit}")
        except Exception as exc:
            self._rc_run = None
            self._rc_context_key = None
            self._rc_processing_context = None
            self._info_lbl.setText(f"Binned RC failed: {exc}")

    def _ensure_rc_run(self):
        if self._rc_run is not None:
            return self._rc_run
        if self._rc_context_key is None:
            raise RuntimeError("No successful binned RC computation is ready for export")
        sample_path = Path(self._sample_edit.text().strip())
        context = dict(self._rc_processing_context or {})
        sample_input = context.get("inputs", {}).get("sample", {})
        background_input = context.get("inputs", {}).get("background", {})
        sample_path = Path(str(sample_input.get("path") if isinstance(sample_input, dict) else sample_input or sample_path))
        background_path = Path(str(background_input.get("path") if isinstance(background_input, dict) else background_input or self._bg_edit.text().strip()))
        device_id = _bfp_device_id(sample_path)
        if not device_id:
            raise ValueError("Sample ID is required for RC output")
        self._rc_run = ExperimentMetadataService(sample_path.parent).begin(
            "bfp_binned_rc", device_id, output_dir=sample_path.parent,
            allow_post_completion=True,
            settings={"processing_context": context, "instrument_snapshot": _electrical_snapshot(self),
                      "mode": context.get("processing", {}).get("mode"),
                      "scale": context.get("processing", {}).get("scale"),
                      "order": context.get("processing", {}).get("gradient_order")},
        )
        _record_rc_inputs(self._rc_run,
                          (("sample", sample_path, sample_input), ("background", background_path, background_input)),
                          "binned_spectrum_input", "binned_rc")
        return self._rc_run

    def _finish_rc_export(self, path: Path, role: str):
        return _finish_rc_output(self._ensure_rc_run(), path, role, "binned_rc")

    def save_csv(self):
        if self._wl is None or self._result is None:
            return
        try:
            sample_path = Path(self._sample_edit.text().strip())
            suffix = rc_suffix_brc(self._mode_combo.currentText(), int(self._order_combo.currentText()))
            out = sample_path.with_name(f"{sample_path.stem}_{suffix}_c-{self._scale_spin.value():.2f}.csv")
            run = self._ensure_rc_run()
            save_csv_atomic(out, save_binned_csv, self._wl, self._result, self._axis_unit)
            self._finish_rc_export(out, "processed")
            self._info_lbl.setText(f"Saved {out.name}")
        except Exception as exc:
            if self._rc_run is not None and self._rc_run.metadata.get("status") == "running":
                try:
                    self._rc_run.fail(exc)
                except Exception:
                    pass
            self._info_lbl.setText(f"Save failed: {exc}")

    def apply_saved_experiment_settings(self, settings: dict, *, keys_only: bool = False) -> dict:
        allowed = {"scale": lambda v: self._scale_spin.setValue(float(v)), "mode": lambda v: self._mode_combo.setCurrentText(str(v))}
        if keys_only:
            return {"supported_keys": list(allowed)}
        skipped = []
        for key, value in dict(settings or {}).items():
            if key not in allowed:
                skipped.append(key)
                continue
            try:
                allowed[key](value)
            except Exception:
                skipped.append(key)
        return {"applied": [k for k in settings if k not in skipped], "skipped": skipped}

    def capture_session_state(self) -> dict:
        return {
            "sample": self._sample_edit.text(), "background": self._bg_edit.text(),
            "scale": self._scale_spin.value(), "mode": self._mode_combo.currentText(),
            "smooth": self._smooth_spin.value(), "order": self._order_combo.currentText(),
            "xmin": self._xmin_edit.text(), "xmax": self._xmax_edit.text(),
            "ymin": self._ymin_edit.text(), "ymax": self._ymax_edit.text(),
        }

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        for key, widget in (("sample", self._sample_edit), ("background", self._bg_edit),
                            ("xmin", self._xmin_edit), ("xmax", self._xmax_edit),
                            ("ymin", self._ymin_edit), ("ymax", self._ymax_edit)):
            if isinstance(state.get(key), str):
                widget.setText(state[key])
        for key, widget in (("scale", self._scale_spin), ("smooth", self._smooth_spin), ("order", self._order_combo)):
            try:
                if key == "order": widget.setCurrentText(str(state[key]))
                elif key == "smooth": widget.setValue(int(state[key]))
                else: widget.setValue(float(state[key]))
            except (KeyError, TypeError, ValueError):
                pass
        mode = state.get("mode")
        if isinstance(mode, str) and self._mode_combo.findText(mode) >= 0:
            self._mode_combo.setCurrentText(mode)

    def save_png(self):
        if self._wl is None or self._result is None or self._sample is None or self._bg_scaled is None:
            return
        try:
            from matplotlib.figure import Figure

            sample_path = Path(self._sample_edit.text().strip())
            suffix = rc_suffix_brc(self._mode_combo.currentText(), int(self._order_combo.currentText()))
            out = sample_path.with_name(f"{sample_path.stem}_{suffix}_c-{self._scale_spin.value():.2f}.png")
            run = self._ensure_rc_run()
            fig = Figure(figsize=(12, 5), dpi=120)
            ax_left = fig.add_subplot(121)
            ax_right = fig.add_subplot(122)
            ax_left.plot(self._wl, self._bg_scaled, linewidth=1.5, label=f"Background x {self._scale_spin.value():.2f}")
            ax_left.plot(self._wl, self._sample, linewidth=1.5, label="Sample")
            axis_label = "Pixel" if self._axis_unit == "pixel" else "Wavelength (nm)"
            ax_left.set_xlabel(axis_label)
            ax_left.set_ylabel("Intensity")
            ax_left.grid(True, alpha=0.25)
            ax_left.legend(loc="best")
            ax_right.plot(self._wl, self._result, linewidth=1.5)
            ax_right.set_xlabel(axis_label)
            ax_right.grid(True, alpha=0.25)
            fig.tight_layout()
            _save_figure_atomic(out, fig, dpi=300)
            self._finish_rc_export(out, "figure")
            self._info_lbl.setText(f"Saved {out.name}")
        except Exception as exc:
            if self._rc_run is not None and self._rc_run.metadata.get("status") == "running":
                try:
                    self._rc_run.fail(exc)
                except Exception:
                    pass
            self._info_lbl.setText(f"Save failed: {exc}")


class _FRCWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._sample_data: Optional[FullImageData] = None
        self._bg_data: Optional[FullImageData] = None
        self._display_img: Optional[np.ndarray] = None
        self._display_wl: Optional[np.ndarray] = None
        self._display_y: Optional[np.ndarray] = None
        self._display_key: str = "contrast"
        self._rc_run = None
        self._rc_context_key = None
        self._build()
        self._wire()
        self.load_config()

    def _build(self):
        root = QVBoxLayout(self)
        controls = QGridLayout()
        self._sample_edit = QLineEdit()
        self._bg_edit = QLineEdit()
        self._browse_sample_btn = QPushButton("Browse...")
        self._browse_bg_btn = QPushButton("Browse...")
        controls.addWidget(QLabel("Sample CSV:"), 0, 0)
        controls.addWidget(self._sample_edit, 0, 1)
        controls.addWidget(self._browse_sample_btn, 0, 2)
        controls.addWidget(QLabel("Background CSV:"), 1, 0)
        controls.addWidget(self._bg_edit, 1, 1)
        controls.addWidget(self._browse_bg_btn, 1, 2)
        self._display_combo = QComboBox()
        self._display_combo.addItems(["result", "sample", "background"])
        self._calc_combo = QComboBox()
        self._calc_combo.addItems(["contrast", "subtract", "division"])
        controls.addWidget(QLabel("Show:"), 2, 0)
        controls.addWidget(self._display_combo, 2, 1)
        controls.addWidget(QLabel("Calc:"), 2, 2)
        controls.addWidget(self._calc_combo, 2, 3)
        self._xmin_edit = QLineEdit()
        self._xmax_edit = QLineEdit()
        self._ymin_edit = QLineEdit()
        self._ymax_edit = QLineEdit()
        self._zmin_edit = QLineEdit()
        self._zmax_edit = QLineEdit()
        controls.addWidget(QLabel("X min:"), 3, 0)
        controls.addWidget(self._xmin_edit, 3, 1)
        controls.addWidget(QLabel("X max:"), 3, 2)
        controls.addWidget(self._xmax_edit, 3, 3)
        controls.addWidget(QLabel("Y min:"), 4, 0)
        controls.addWidget(self._ymin_edit, 4, 1)
        controls.addWidget(QLabel("Y max:"), 4, 2)
        controls.addWidget(self._ymax_edit, 4, 3)
        controls.addWidget(QLabel("Z min:"), 5, 0)
        controls.addWidget(self._zmin_edit, 5, 1)
        controls.addWidget(QLabel("Z max:"), 5, 2)
        controls.addWidget(self._zmax_edit, 5, 3)
        self._compute_btn = QPushButton("Compute")
        self._save_csv_btn = QPushButton("Save CSV")
        self._save_png_btn = QPushButton("Save PNG")
        self._auto_color_chk = QCheckBox("Auto Color")
        self._auto_color_chk.setChecked(True)
        self._save_csv_btn.setEnabled(False)
        self._save_png_btn.setEnabled(False)
        controls.addWidget(self._auto_color_chk, 6, 1)
        controls.addWidget(self._compute_btn, 6, 2)
        controls.addWidget(self._save_csv_btn, 6, 3)
        controls.addWidget(self._save_png_btn, 6, 4)
        divide_grid_fields(controls, 2, range(2, 6))
        root.addLayout(controls)
        self._image = create_image_view(view=pg.PlotItem())
        self._image.ui.roiBtn.hide()
        self._image.ui.menuBtn.hide()
        self._image.setMinimumHeight(520)
        self._image.getView().setAspectLocked(False)
        self._image.view.setLabel("bottom", "Wavelength", units="nm")
        self._image.view.setLabel("left", "Y Pixel")
        self._image.view.showGrid(x=True, y=True, alpha=0.2)
        try:
            self._image.setColorMap(pg.colormap.get("gray"))
        except Exception:
            pass
        root.addWidget(self._image, stretch=1)
        self._info_lbl = QLabel("")
        root.addWidget(self._info_lbl)

    def _wire(self):
        self._browse_sample_btn.clicked.connect(lambda: self._browse_target(self._sample_edit))
        self._browse_bg_btn.clicked.connect(lambda: self._browse_target(self._bg_edit))
        self._compute_btn.clicked.connect(self.compute)
        self._save_csv_btn.clicked.connect(self.save_csv)
        self._save_png_btn.clicked.connect(self.save_png)
        self._auto_color_chk.toggled.connect(self.compute)
        for widget in (self._sample_edit, self._bg_edit, self._xmin_edit, self._xmax_edit, self._ymin_edit, self._ymax_edit, self._zmin_edit, self._zmax_edit):
            widget.editingFinished.connect(self.compute)
        self._display_combo.currentTextChanged.connect(self.compute)
        self._calc_combo.currentTextChanged.connect(self.compute)

    def _browse_target(self, target: QLineEdit):
        path, _ = QFileDialog.getOpenFileName(self, "Select full-sensor CSV", str(cfg.base_out), "CSV files (*.csv)")
        if path:
            target.setText(path)
            self.compute()

    def load_config(self):
        rc = cfg.bfp_rc
        self._sample_edit.setText(rc.frc_sample)
        self._bg_edit.setText(rc.frc_bg)
        self._display_combo.setCurrentText(rc.frc_display)
        self._calc_combo.setCurrentText(rc.frc_calc)
        self._auto_color_chk.setChecked(bool(rc.frc_auto_color_scale))
        self._xmin_edit.setText(rc.frc_xmin)
        self._xmax_edit.setText(rc.frc_xmax)
        self._ymin_edit.setText(rc.frc_ymin)
        self._ymax_edit.setText(rc.frc_ymax)
        self._zmin_edit.setText(rc.frc_zmin)
        self._zmax_edit.setText(rc.frc_zmax)

    def save_config(self):
        rc = cfg.bfp_rc
        rc.frc_sample = self._sample_edit.text().strip()
        rc.frc_bg = self._bg_edit.text().strip()
        rc.frc_display = self._display_combo.currentText()
        rc.frc_calc = self._calc_combo.currentText()
        rc.frc_auto_color_scale = self._auto_color_chk.isChecked()
        rc.frc_xmin = self._xmin_edit.text().strip()
        rc.frc_xmax = self._xmax_edit.text().strip()
        rc.frc_ymin = self._ymin_edit.text().strip()
        rc.frc_ymax = self._ymax_edit.text().strip()
        rc.frc_zmin = self._zmin_edit.text().strip()
        rc.frc_zmax = self._zmax_edit.text().strip()

    def set_sample_path(self, path: Path):
        self._sample_edit.setText(str(path))
        self.compute()

    def set_background_path(self, path: Path):
        self._bg_edit.setText(str(path))
        self.compute()

    def _current_image(self) -> tuple[np.ndarray, str]:
        if self._sample_data is None or self._bg_data is None:
            raise ValueError("No full-sensor result is ready.")
        display = self._display_combo.currentText()
        calc = self._calc_combo.currentText()
        if display == "sample":
            return self._sample_data.image, "sample"
        if display == "background":
            return self._bg_data.image, "background"
        if calc == "subtract":
            return compute_rc_subtract(self._sample_data.image, self._bg_data.image), "subtract"
        if calc == "division":
            return compute_rc_division(self._sample_data.image, self._bg_data.image), "division"
        return compute_rc_contrast(self._sample_data.image, self._bg_data.image), "contrast"

    @Slot()
    def compute(self):
        self._rc_run = None
        self._rc_context_key = None
        self._rc_processing_context = None
        self._save_csv_btn.setEnabled(False)
        self._save_png_btn.setEnabled(False)
        self.save_config()
        sample_path = self._sample_edit.text().strip()
        bg_path = self._bg_edit.text().strip()
        if not sample_path or not bg_path:
            return
        try:
            if detect_csv_mode(sample_path) != "full" or detect_csv_mode(bg_path) != "full":
                raise ValueError("Full-sensor RC tab only accepts full-sensor CSV files.")
            sample = load_full_image_csv(sample_path)
            bg = load_full_image_csv(bg_path)
            wl_min = max(sample.wl.min(), bg.wl.min())
            wl_max = min(sample.wl.max(), bg.wl.max())
            mask = (sample.wl >= wl_min) & (sample.wl <= wl_max)
            if mask.sum() < 2:
                raise ValueError("Sample and background do not overlap in wavelength.")
            wl_tgt = sample.wl[mask]
            y_tgt = sample.y
            s_img = sample.image[:, mask]
            # Older BFP exports label their first detector row 0, while
            # numeric LightField frames label that same row 1.
            bg_y_offset = 0
            if {sample.orientation, bg.orientation} == {"header_wl_col_y", "row_wl_col_y"}:
                legacy, numeric = (sample, bg) if sample.orientation == "header_wl_col_y" else (bg, sample)
                rows = np.arange(legacy.y.size)
                if np.array_equal(legacy.y, rows) and np.array_equal(numeric.y, rows + 1):
                    bg_y_offset = 1 if legacy is bg else -1
            b_img = interp_image_to_grid(bg.wl, bg.y + bg_y_offset, bg.image, wl_tgt, y_tgt)
            self._sample_data = FullImageData(wl=wl_tgt, y=y_tgt, image=s_img, orientation="row_wl_col_y")
            self._bg_data = FullImageData(wl=wl_tgt, y=y_tgt, image=b_img, orientation="row_wl_col_y")
            img_show, key = self._current_image()
            x0 = _optional_float(self._xmin_edit.text(), "x min")
            x1 = _optional_float(self._xmax_edit.text(), "x max")
            y0 = _optional_float(self._ymin_edit.text(), "y min")
            y1 = _optional_float(self._ymax_edit.text(), "y max")
            z0 = _optional_float(self._zmin_edit.text(), "z min")
            z1 = _optional_float(self._zmax_edit.text(), "z max")
            x_lo, x_hi = limits_from_pair(wl_tgt, x0, x1)
            y_lo, y_hi = limits_from_pair(y_tgt, y0, y1)
            mask_x = (wl_tgt >= x_lo) & (wl_tgt <= x_hi)
            mask_y = (y_tgt >= y_lo) & (y_tgt <= y_hi)
            if mask_x.sum() < 1 or mask_y.sum() < 1:
                raise ValueError("Selected x/y range does not overlap the data.")
            wl_crop = wl_tgt[mask_x]
            y_crop = y_tgt[mask_y]
            img_crop = img_show[np.ix_(mask_y, mask_x)]
            _set_image_axes(
                self._image,
                img_crop,
                wl_crop,
                y_crop,
                auto_levels=self._auto_color_chk.isChecked(),
                auto_range=True,
            )
            if self._auto_color_chk.isChecked():
                self._image.setLevels(*_auto_image_levels(img_crop))
            elif z0 is not None or z1 is not None:
                z_lo = float(np.nanmin(img_crop)) if z0 is None else z0
                z_hi = float(np.nanmax(img_crop)) if z1 is None else z1
                self._image.setLevels(z_lo, z_hi)
            self._display_img = img_crop
            self._display_wl = wl_crop
            self._display_y = y_crop
            self._display_key = key
            self._rc_context_key = (
                sample_path, bg_path, self._calc_combo.currentText(), key,
                tuple(np.asarray(wl_crop).tolist()), tuple(np.asarray(y_crop).tolist()),
            )
            self._rc_processing_context = {
                "inputs": {"sample": _input_identity(sample_path, "sample"),
                           "background": _input_identity(bg_path, "background")},
                "processing": {"calculation": self._calc_combo.currentText(),
                               "display_key": key,
                               "interpolation": "linear_to_sample_wavelength_and_y_grid",
                               "background_row_offset": bg_y_offset,
                               "crop": {"x_min": x0, "x_max": x1, "y_min": y0, "y_max": y1,
                                        "z_min": z0, "z_max": z1},
                               "auto_color_scale": bool(self._auto_color_chk.isChecked())},
                "result": {"shape": list(img_crop.shape), "wavelength_nm": wl_crop.tolist(),
                           "y": y_crop.tolist()},
            }
            self._save_csv_btn.setEnabled(True)
            self._save_png_btn.setEnabled(True)
            self._info_lbl.setText(f"Full-sensor view ready | x = {wl_crop.min():.3f} to {wl_crop.max():.3f} nm")
        except Exception as exc:
            self._rc_run = None
            self._rc_context_key = None
            self._rc_processing_context = None
            self._info_lbl.setText(f"Full-sensor RC failed: {exc}")

    def _ensure_rc_run(self):
        if self._rc_run is not None:
            return self._rc_run
        if self._rc_context_key is None:
            raise RuntimeError("No successful full-sensor RC computation is ready for export")
        context = dict(self._rc_processing_context or {})
        sample_input = context.get("inputs", {}).get("sample", {})
        background_input = context.get("inputs", {}).get("background", {})
        sample_path = Path(str(sample_input.get("path") if isinstance(sample_input, dict) else sample_input or self._sample_edit.text().strip()))
        background_path = Path(str(background_input.get("path") if isinstance(background_input, dict) else background_input or self._bg_edit.text().strip()))
        device_id = _bfp_device_id(sample_path)
        if not device_id:
            raise ValueError("Sample ID is required for RC output")
        self._rc_run = ExperimentMetadataService(sample_path.parent).begin(
            "bfp_full_sensor_rc", device_id, output_dir=sample_path.parent,
            allow_post_completion=True,
            settings={"processing_context": context, "instrument_snapshot": _electrical_snapshot(self),
                      "calculation": context.get("processing", {}).get("calculation"),
                      "display_key": context.get("processing", {}).get("display_key")},
        )
        _record_rc_inputs(self._rc_run,
                          (("sample", sample_path, sample_input), ("background", background_path, background_input)),
                          "full_sensor_spectrum_input", "full_sensor_rc")
        return self._rc_run

    def _finish_rc_export(self, path: Path, role: str):
        return _finish_rc_output(self._ensure_rc_run(), path, role, "full_sensor_rc")

    def save_csv(self):
        if self._display_img is None or self._display_wl is None or self._display_y is None:
            return
        try:
            sample_path = Path(self._sample_edit.text().strip())
            suffix = rc_suffix_frc(self._calc_combo.currentText(), self._display_key)
            out = sample_path.with_name(f"{sample_path.stem}_{suffix}.csv")
            self._ensure_rc_run()
            save_csv_atomic(out, save_full_image_csv, self._display_wl, self._display_y, self._display_img)
            self._finish_rc_export(out, "processed")
            self._info_lbl.setText(f"Saved {out.name}")
        except Exception as exc:
            if self._rc_run is not None and self._rc_run.metadata.get("status") == "running":
                try:
                    self._rc_run.fail(exc)
                except Exception:
                    pass
            self._info_lbl.setText(f"Save failed: {exc}")

    def apply_saved_experiment_settings(self, settings: dict, *, keys_only: bool = False) -> dict:
        allowed = {"calculation": lambda v: self._calc_combo.setCurrentText(str(v))}
        if keys_only:
            return {"supported_keys": list(allowed)}
        skipped = []
        for key, value in dict(settings or {}).items():
            if key not in allowed:
                skipped.append(key)
                continue
            try:
                allowed[key](value)
            except Exception:
                skipped.append(key)
        return {"applied": [k for k in settings if k not in skipped], "skipped": skipped}

    def capture_session_state(self) -> dict:
        return {
            "sample": self._sample_edit.text(), "background": self._bg_edit.text(),
            "display": self._display_combo.currentText(), "calculation": self._calc_combo.currentText(),
            "auto_color": self._auto_color_chk.isChecked(),
            "xmin": self._xmin_edit.text(), "xmax": self._xmax_edit.text(),
            "ymin": self._ymin_edit.text(), "ymax": self._ymax_edit.text(),
            "zmin": self._zmin_edit.text(), "zmax": self._zmax_edit.text(),
        }

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        for key, widget in (("sample", self._sample_edit), ("background", self._bg_edit),
                            ("xmin", self._xmin_edit), ("xmax", self._xmax_edit),
                            ("ymin", self._ymin_edit), ("ymax", self._ymax_edit),
                            ("zmin", self._zmin_edit), ("zmax", self._zmax_edit)):
            if isinstance(state.get(key), str):
                widget.setText(state[key])
        for key, combo in (("display", self._display_combo), ("calculation", self._calc_combo)):
            value = state.get(key)
            if isinstance(value, str) and combo.findText(value) >= 0:
                combo.setCurrentText(value)
        if isinstance(state.get("auto_color"), bool):
            self._auto_color_chk.setChecked(state["auto_color"])

    def save_png(self):
        if self._display_img is None or self._display_wl is None or self._display_y is None:
            return
        try:
            sample_path = Path(self._sample_edit.text().strip())
            suffix = rc_suffix_frc(self._calc_combo.currentText(), self._display_key)
            out = sample_path.with_name(f"{sample_path.stem}_{suffix}.png")
            self._ensure_rc_run()
            _save_png(out, self._display_img, self._display_wl, y_axis=self._display_y)
            self._finish_rc_export(out, "figure")
            self._info_lbl.setText(f"Saved {out.name}")
        except Exception as exc:
            if self._rc_run is not None and self._rc_run.metadata.get("status") == "running":
                try:
                    self._rc_run.fail(exc)
                except Exception:
                    pass
            self._info_lbl.setText(f"Save failed: {exc}")


class BFPPanel(QWidget):
    def __init__(self, lf6_ctrl=None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._ctrl = lf6_ctrl
        self._thread: Optional[QThread] = None
        self._worker: Optional[_AcquireWorker] = None
        self._record: Optional[_AcquiredRecord] = None
        self._pair_display = None
        self._pair_result = None
        self._pre_local_readout = None
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._build()
        self._wire()
        self._sync_from_config()
        self._local_exposure = ExposureEditor(self._exp_spin, self._ctrl)
        self._local_exposure.adjusted.connect(self._update_est)
        self._update_est()
        self._pair_controls.bind_controller(self._ctrl)
        self._refresh_pair_controls()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        self._splitter = QSplitter(Qt.Horizontal)
        splitter = self._splitter
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, stretch=1)
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left.setMinimumSize(0, 0)
        settings_scroll = QScrollArea()
        settings_scroll.setObjectName("BFPSettingsScroll")
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        settings_scroll.setMinimumSize(0, 0)
        settings_scroll.setMinimumWidth(390)
        settings_scroll.setMaximumWidth(440)
        settings_scroll.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored
        )
        settings_scroll.setWidget(left)
        self._settings_scroll = settings_scroll
        splitter.addWidget(settings_scroll)

        name_grp = QGroupBox("Save Name")
        name_form = QFormLayout(name_grp)
        self._dev_edit = QLineEdit()
        self._dev_edit.setPlaceholderText("Sample ID")
        self._material_combo = QComboBox()
        self._material_combo.addItems(MATERIAL_OPTIONS)
        self._material_custom_edit = QLineEdit()
        material_row = QHBoxLayout()
        material_row.addWidget(self._material_combo)
        material_row.addWidget(self._material_custom_edit)
        self._point_edit = QLineEdit()
        self._exp_type_combo = QComboBox()
        self._exp_type_combo.addItems(EXPERIMENT_OPTIONS)
        self._power_edit = QLineEdit()
        self._note_edit = QLineEdit()
        self._suffix_edit = QLineEdit()
        self._run_idx_spin = QSpinBox()
        self._run_idx_spin.setRange(1, 999)
        self._auto_inc_chk = QCheckBox("Auto +1")
        self._auto_inc_chk.setChecked(True)
        name_form.addRow("Sample ID:", self._dev_edit)
        name_form.addRow("Material:", material_row)
        name_form.addRow("Point:", self._point_edit)
        name_form.addRow("Experiment:", self._exp_type_combo)
        name_form.addRow("Power (mW):", self._power_edit)
        name_form.addRow("Note:", self._note_edit)
        name_form.addRow("Suffix:", self._suffix_edit)
        name_form.addRow("Run #:", self._run_idx_spin)
        name_form.addRow("", self._auto_inc_chk)
        self._stem_lbl = QLabel("")
        set_style_role(self._stem_lbl, 'text', tone='muted', size='caption')
        name_form.addRow("Preview:", self._stem_lbl)
        compact_form_rows(name_form, (self._point_edit, self._exp_type_combo), labels_above=True)
        compact_form_rows(name_form, (self._run_idx_spin, self._auto_inc_chk))
        left_lay.addWidget(name_grp)

        self._pair_controls = StationPairControls(side_by_side=False)
        left_lay.addWidget(self._pair_controls)
        acq_grp = QGroupBox("Acquisition Settings")
        acq_form = QFormLayout(acq_grp)
        self._roi_combo = QComboBox()
        self._roi_combo.addItems(["Full sensor", "Bin all"])
        self._center_spin = QDoubleSpinBox()
        self._center_spin.setRange(200, 2000)
        self._center_spin.setSuffix(" nm")
        self._exp_spin = QDoubleSpinBox()
        self._exp_spin.setRange(1, 600000)
        self._exp_spin.setSuffix(" ms")
        self._epf_spin = QSpinBox()
        self._epf_spin.setRange(1, 100000)
        self._repeat_spin = QSpinBox()
        self._repeat_spin.setRange(1, 100)
        self._auto_save_csv_chk = QCheckBox("Auto-save CSV after acquire")
        self._auto_save_csv_chk.setChecked(True)
        self._auto_apply_chk = QCheckBox("Auto-apply before acquire")
        self._auto_apply_chk.setChecked(True)
        self._warmup_chk = QCheckBox("Warm-up shot before acquire")
        self._warmup_chk.setChecked(True)
        self._est_lbl = QLabel("")
        set_style_role(self._est_lbl, 'text', tone='muted', size='caption')
        acq_form.addRow("ROI mode:", self._roi_combo)
        acq_form.addRow("Center Lambda:", self._center_spin)
        acq_form.addRow("Exposure:", self._exp_spin)
        acq_form.addRow("Frames/EPF:", self._epf_spin)
        acq_form.addRow("Repeat avg:", self._repeat_spin)
        acq_form.addRow("", self._auto_save_csv_chk)
        acq_form.addRow("", self._auto_apply_chk)
        acq_form.addRow("", self._warmup_chk)
        acq_form.addRow("Est. time:", self._est_lbl)
        self._single_optics = compact_form_rows(acq_form, (self._center_spin, self._exp_spin), labels_above=True)
        self._acquisition_form = acq_form
        left_lay.addWidget(acq_grp)

        btn_row = QHBoxLayout()
        self._acquire_btn = QPushButton("Acquire")
        self._acquire_btn.setEnabled(False)
        self._abort_pair_btn = QPushButton("Stop pair")
        self._abort_pair_btn.hide()
        self._clear_btn = QPushButton("Clear")
        btn_row.addWidget(self._acquire_btn)
        btn_row.addWidget(self._abort_pair_btn)
        btn_row.addWidget(self._clear_btn)

        save_row = QHBoxLayout()
        self._save_csv_btn = QPushButton("Save CSV")
        self._save_png_btn = QPushButton("Save PNG")
        self._save_csv_btn.setEnabled(False)
        self._save_png_btn.setEnabled(False)
        save_row.addWidget(self._save_csv_btn)
        save_row.addWidget(self._save_png_btn)

        load_row = QHBoxLayout()
        self._use_sample_btn = QPushButton("Use as RC Sample")
        self._use_bg_btn = QPushButton("Use as RC BG")
        self._use_sample_btn.setEnabled(False)
        self._use_bg_btn.setEnabled(False)
        load_row.addWidget(self._use_sample_btn)
        load_row.addWidget(self._use_bg_btn)
        left_lay.addLayout(load_row)

        self._status_lbl = QLabel("Disconnected")
        set_style_role(self._status_lbl, 'text', tone='muted')

        self._bg_panel = _BgPanel()
        left_lay.addWidget(self._bg_panel)
        self._apply_bg_btn = QPushButton("Apply / Revert Background")
        self._apply_bg_btn.setEnabled(False)
        left_lay.addWidget(self._apply_bg_btn)
        left_lay.addStretch()

        self._tabs = QTabWidget()
        self._tabs.setMinimumWidth(320)
        self._display = _DisplayWidget()
        self._brc = _BRCWidget()
        self._frc = _FRCWidget()
        self._tabs.addTab(self._display, "Acquired Data")
        for widget, title in ((self._brc, "Binned RC"), (self._frc, "Full-Sensor RC")):
            analysis_scroll = QScrollArea()
            analysis_scroll.setWidgetResizable(True)
            analysis_scroll.setWidget(widget)
            self._tabs.addTab(analysis_scroll, title)
        splitter.addWidget(self._tabs)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([390, 700])
        # Acquisition and saving stay reachable while browsing long settings.
        footer = QHBoxLayout()
        footer.addLayout(btn_row)
        footer.addLayout(save_row)
        footer.addStretch(1)
        footer.addWidget(self._status_lbl)
        root.addLayout(footer)

    def _wire(self):
        self._acquire_btn.clicked.connect(self._on_acquire)
        self._abort_pair_btn.clicked.connect(self._stop_pair)
        self._pair_controls.backend_changed.connect(self._on_pair_mode_changed)
        self._clear_btn.clicked.connect(self._on_clear)
        self._save_csv_btn.clicked.connect(self._on_save_csv)
        self._save_png_btn.clicked.connect(self._on_save_png)
        self._apply_bg_btn.clicked.connect(self._on_apply_bg)
        self._use_sample_btn.clicked.connect(self._use_as_sample)
        self._use_bg_btn.clicked.connect(self._use_as_bg)
        self._display._auto_color_chk.toggled.connect(self._persist_ui_config)
        for widget in (self._dev_edit, self._material_custom_edit, self._point_edit, self._power_edit, self._note_edit, self._suffix_edit):
            widget.textChanged.connect(self._queue_preview)
        self._material_combo.currentTextChanged.connect(self._queue_preview)
        self._exp_type_combo.currentTextChanged.connect(self._queue_preview)
        self._run_idx_spin.valueChanged.connect(self._refresh_preview)
        for widget in (self._exp_spin, self._epf_spin, self._repeat_spin):
            widget.valueChanged.connect(self._update_est)
        self._auto_save_csv_chk.toggled.connect(self._persist_ui_config)
        if self._ctrl is not None:
            follow_actual_center(self._ctrl, self._center_spin)
            self._ctrl.connected.connect(self._on_lf6_connected)
            self._ctrl.disconnected.connect(self._on_lf6_disconnected)
            lock = getattr(self._ctrl, "switching_lock_changed", None)
            if lock is not None:
                lock.connect(self._refresh_pair_controls)

    def _sync_from_config(self):
        self._center_spin.setValue(cfg.lf6.center_nm)
        self._exp_spin.setValue(cfg.lf6.exposure_ms)
        self._epf_spin.setValue(cfg.lf6.accumulations)
        naming = cfg.bfp_naming
        self._dev_edit.setText(naming.dev)
        idx = self._material_combo.findText(naming.material)
        self._material_combo.setCurrentIndex(idx if idx >= 0 else self._material_combo.findText("Custom"))
        self._material_custom_edit.setText(naming.material_custom)
        self._point_edit.setText(naming.point)
        self._exp_type_combo.setCurrentText(naming.exp_type)
        self._power_edit.setText(naming.power)
        self._note_edit.setText(naming.note)
        self._suffix_edit.setText(naming.suffix)
        self._repeat_spin.setValue(max(1, int(naming.repeat)))
        self._display._auto_color_chk.setChecked(bool(naming.auto_color_scale))
        self._auto_save_csv_chk.setChecked(bool(naming.auto_save_csv))
        self._refresh_preview()
        self._update_est()

    def _current_material_text(self) -> str:
        if self._material_combo.currentText() == "Custom":
            return self._material_custom_edit.text().strip()
        return self._material_combo.currentText().strip()

    def _build_prefix_without_time_and_run(self) -> str:
        parts = []
        dev = _sanitize(self._dev_edit.text())
        if dev:
            parts.append(dev)
        material = _sanitize(self._current_material_text())
        if material:
            parts.append(material)
        point = _sanitize(self._point_edit.text())
        if point:
            parts.append(f"P{point}")
        exp_type = _sanitize(self._exp_type_combo.currentText())
        if exp_type:
            parts.append(exp_type)
        power = _sanitize(self._power_edit.text())
        if power:
            parts.append(f"{power}mW")
        note = _sanitize(self._note_edit.text())
        if note:
            parts.append(note)
        if self._pair_controls.andor_backend:
            parts.append("paired")
        else:
            parts.append(f"{self._center_spin.value():g}nm")
            parts.append(f"{self._exp_spin.value():g}ms")
        parts.append(f"{self._repeat_spin.value()}x")
        suffix = _sanitize(self._suffix_edit.text())
        if suffix:
            parts.append(suffix)
        return "_".join(part for part in parts if part) or "measurement"

    def _out_dir(self) -> Path:
        sample_hint = sample_folder_name(self._dev_edit.text(), "SampleID")
        return Path(cfg.base_out) / sample_hint / "bfp"

    def _queue_preview(self):
        self._persist_ui_config()
        self._preview_timer.start()

    def _refresh_preview(self):
        self._preview_timer.stop()
        self._persist_ui_config()
        prefix = self._build_prefix_without_time_and_run()
        self._set_preview(prefix, _next_run_index(self._out_dir(), prefix))

    def _set_preview(self, prefix: str, run_idx: int):
        with QSignalBlocker(self._run_idx_spin):
            self._run_idx_spin.setValue(run_idx)
        self._stem_lbl.setText(f"{prefix}_{_now_time()}_{run_idx:03d}.csv")

    def _update_est(self):
        est = (self._exp_spin.value() / 1000.0) * self._epf_spin.value() * self._repeat_spin.value()
        mult = 2 if self._warmup_chk.isChecked() else 1
        self._est_lbl.setText(f"~ {est * mult:.1f}s total")
        self._persist_ui_config()

    def _persist_ui_config(self):
        naming = cfg.bfp_naming
        naming.dev = self._dev_edit.text().strip()
        naming.material = self._material_combo.currentText()
        naming.material_custom = self._material_custom_edit.text().strip()
        naming.point = self._point_edit.text().strip()
        naming.exp_type = self._exp_type_combo.currentText()
        naming.power = self._power_edit.text().strip()
        naming.note = self._note_edit.text().strip()
        naming.suffix = self._suffix_edit.text().strip()
        naming.repeat = int(self._repeat_spin.value())
        naming.auto_color_scale = self._display._auto_color_chk.isChecked()
        naming.auto_save_csv = self._auto_save_csv_chk.isChecked()
        self._brc.save_config()
        self._frc.save_config()

    def capture_session_state(self) -> dict:
        """Capture BFP workflow preferences without acquired arrays or run status."""
        self._persist_ui_config()
        return {
            "naming": {
                "device": self._dev_edit.text(),
                "material": self._material_combo.currentText(),
                "material_custom": self._material_custom_edit.text(),
                "point": self._point_edit.text(),
                "experiment": self._exp_type_combo.currentText(),
                "power_mw": self._power_edit.text(),
                "note": self._note_edit.text(),
                "suffix": self._suffix_edit.text(),
                "auto_increment": bool(self._auto_inc_chk.isChecked()),
            },
            "acquisition": {
                "roi_mode": self._roi_combo.currentText(),
                "center_nm": float(self._center_spin.value()),
                **self._local_exposure.capture_session_fields(),
                "frames": int(self._epf_spin.value()),
                "repeat": int(self._repeat_spin.value()),
                "auto_save_csv": bool(self._auto_save_csv_chk.isChecked()),
                "auto_apply": bool(self._auto_apply_chk.isChecked()),
                "warmup": bool(self._warmup_chk.isChecked()),
            },
            "background": {
                "enabled": bool(self._bg_panel._enable_chk.isChecked()),
                "path": self._bg_panel._path_edit.text(),
                "wavelength_tolerance_nm": float(self._bg_panel._tol_spin.value()),
            },
            "display": {
                "panel_tab": 0 if self._tabs.currentWidget() is self._pair_display else int(self._tabs.currentIndex()),
                "data_tab": int(self._display._tabs.currentIndex()),
                "scale": self._display._scale_combo.currentText(),
                "colormap": self._display._cmap_combo.currentText(),
                "auto_color": bool(self._display._auto_color_chk.isChecked()),
            },
            "binned_rc": self._brc.capture_session_state(),
            "full_sensor_rc": self._frc.capture_session_state(),
            "splitter_sizes": [int(v) for v in self._splitter.sizes()],
        }

    def apply_saved_experiment_settings(self, settings: dict, *, keys_only: bool = False) -> dict:
        if self._tabs.currentIndex() == 1:
            return self._brc.apply_saved_experiment_settings(settings, keys_only=keys_only)
        if self._tabs.currentIndex() == 2:
            return self._frc.apply_saved_experiment_settings(settings, keys_only=keys_only)
        allowed = {
            "center_nm": lambda v: self._center_spin.setValue(float(v)),
            "exposure_ms": lambda v: self._local_exposure.restore_session_fields({"exposure_ms": float(v)}),
            "frames": lambda v: self._epf_spin.setValue(int(v)),
            "repeat": lambda v: self._repeat_spin.setValue(int(v)),
            "roi_mode": lambda v: self._roi_combo.setCurrentText(str(v)),
        }
        if keys_only:
            return {"supported_keys": list(allowed)}
        skipped = []
        for key, value in dict(settings or {}).items():
            setter = allowed.get(key)
            if setter is None:
                skipped.append(key)
                continue
            try:
                setter(value)
            except Exception:
                skipped.append(key)
        self._refresh_pair_controls()
        return {"applied": [k for k in settings if k not in skipped], "skipped": skipped}

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        naming = state.get("naming")
        if isinstance(naming, dict):
            for key, edit in (
                ("device", self._dev_edit),
                ("material_custom", self._material_custom_edit),
                ("point", self._point_edit),
                ("power_mw", self._power_edit),
                ("note", self._note_edit),
                ("suffix", self._suffix_edit),
            ):
                value = naming.get(key)
                if isinstance(value, str):
                    edit.setText(value)
            for key, combo in (
                ("material", self._material_combo),
                ("experiment", self._exp_type_combo),
            ):
                value = naming.get(key)
                if isinstance(value, str) and combo.findText(value) >= 0:
                    combo.setCurrentText(value)
            if "auto_increment" in naming:
                self._auto_inc_chk.setChecked(bool(naming["auto_increment"]))

        acquisition = state.get("acquisition")
        if isinstance(acquisition, dict):
            roi = acquisition.get("roi_mode")
            if isinstance(roi, str) and self._roi_combo.findText(roi) >= 0:
                self._roi_combo.setCurrentText(roi)
            try:
                self._center_spin.setValue(float(acquisition["center_nm"]))
            except (KeyError, TypeError, ValueError):
                pass
            for key, spin in (
                ("frames", self._epf_spin),
                ("repeat", self._repeat_spin),
            ):
                try:
                    spin.setValue(int(acquisition[key]))
                except (KeyError, TypeError, ValueError):
                    pass
            for key, check in (
                ("auto_save_csv", self._auto_save_csv_chk),
                ("auto_apply", self._auto_apply_chk),
                ("warmup", self._warmup_chk),
            ):
                if key in acquisition:
                    check.setChecked(bool(acquisition[key]))

        background = state.get("background")
        if isinstance(background, dict):
            try:
                self._bg_panel._tol_spin.setValue(
                    float(background["wavelength_tolerance_nm"])
                )
            except (KeyError, TypeError, ValueError):
                pass
            path = background.get("path")
            if isinstance(path, str):
                if path:
                    self._bg_panel.load_path(path)
                else:
                    # Clear both the visible path and cached arrays so an
                    # empty sample profile cannot reuse another sample's BG.
                    self._bg_panel._path_edit.clear()
                    self._bg_panel._bg_data = None
                    self._bg_panel._bg_wls = np.array([])
                    self._bg_panel._status_lbl.clear()
            if "enabled" in background:
                self._bg_panel._enable_chk.setChecked(bool(background["enabled"]))

        display = state.get("display")
        if isinstance(display, dict):
            for key, combo in (
                ("scale", self._display._scale_combo),
                ("colormap", self._display._cmap_combo),
            ):
                value = display.get(key)
                if isinstance(value, str) and combo.findText(value) >= 0:
                    combo.setCurrentText(value)
            if "auto_color" in display:
                self._display._auto_color_chk.setChecked(bool(display["auto_color"]))
            for key, tabs in (
                ("panel_tab", self._tabs),
                ("data_tab", self._display._tabs),
            ):
                try:
                    index = min(max(int(display[key]), 0), tabs.count() - 1)
                    tabs.setCurrentIndex(index)
                except (KeyError, TypeError, ValueError):
                    pass
        binned = state.get("binned_rc")
        if isinstance(binned, dict):
            self._brc.restore_session_state(binned)
        full_sensor = state.get("full_sensor_rc")
        if isinstance(full_sensor, dict):
            self._frc.restore_session_state(full_sensor)
        sizes = state.get("splitter_sizes")
        if isinstance(sizes, list) and len(sizes) == 2:
            try:
                widths = [int(v) for v in sizes]
                # Older sessions can contain a collapsed display pane.
                self._splitter.setSizes(widths if all(v > 0 for v in widths) else [390, 700])
            except (TypeError, ValueError):
                pass
        if isinstance(acquisition, dict):
            self._local_exposure.restore_session_fields(acquisition)
        self._refresh_preview()
        self._update_est()
        self._refresh_pair_controls()

    @Slot(list)
    def _on_lf6_connected(self, _experiments):
        self._acquire_btn.setEnabled(True)
        self._refresh_pair_controls()
        self._status_lbl.setText("Connected")
        set_style_role(self._status_lbl, 'text', tone='success')

    @Slot()
    def _on_lf6_disconnected(self):
        self._acquire_btn.setEnabled(False)
        self._refresh_pair_controls()
        self._status_lbl.setText("Disconnected")
        set_style_role(self._status_lbl, 'text', tone='muted')

    @Slot()
    def _on_acquire(self):
        if getattr(self, "_sensor_preflight_pending", False):
            return
        if bool(getattr(self._ctrl, "switching_locked", False)):
            self._status_lbl.setText("Wait for the current device operation to finish")
            return
        self._persist_ui_config()
        self._acquire_error = None
        self._acquire_result_received = False
        self._acquire_terminalized = False
        device_id = self._dev_edit.text().strip()
        if not device_id:
            self._status_lbl.setText("Sample ID is required before acquisition")
            set_style_role(self._status_lbl, 'text', tone='danger')
            return
        backend = self._pair_controls.andor_backend
        if backend:
            self._start_pair(backend)
            return
        sensor_mode = "2d" if self._roi_combo.currentText().strip().lower().startswith("full") else "1d"
        if not ensure_sensor_readout(self, self._ctrl, mode=sensor_mode):
            return
        try:
            self._experiment_run = ExperimentMetadataService(self._out_dir()).begin(
                "bfp_acquisition", device_id, output_dir=self._out_dir(),
                allow_post_completion=True,
                instruments=instrument_inventory(lightfield=self._ctrl),
                settings={"roi_mode": self._roi_combo.currentText(), "center_nm": self._center_spin.value(),
                          "instrument_snapshot": _electrical_snapshot(self),
                          "sensor_readout_intents": deepcopy(getattr(self._ctrl, "sensor_readout_intents", {})),
                          "exposure_ms": self._exp_spin.value(), "frames": self._epf_spin.value(),
                          "repeat": self._repeat_spin.value(), "auto_save_csv": self._auto_save_csv_chk.isChecked(),
                          "power_correction_factor": power_correction_factor(),
                          "calibration": {"source": "local_detector_capture_axis"}
                          if getattr(self._ctrl, "local_winusb_active", False)
                          else {"source": "lightfield_capture_axis"}},
            )
            bind_lightfield_metadata(self._ctrl, self._experiment_run)
        except Exception as exc:
            self._status_lbl.setText(f"Metadata error; acquisition blocked: {exc}")
            set_style_role(self._status_lbl, 'text', tone='danger')
            return
        self._acquire_btn.setEnabled(False)
        self._pair_controls.set_editing_enabled(False)
        self._status_lbl.setText("Acquiring...")
        set_style_role(self._status_lbl, 'text', tone='warning')
        self._worker = _AcquireWorker(
            lf6_ctrl=self._ctrl,
            roi_mode=self._roi_combo.currentText(),
            center_nm=self._center_spin.value(),
            exposure_ms=self._exp_spin.value(),
            epf=self._epf_spin.value(),
            repeat=self._repeat_spin.value(),
            auto_apply=self._auto_apply_chk.isChecked(),
            warmup=self._warmup_chk.isChecked(),
        )
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.result.connect(self._on_result)
        self._worker.status.connect(self._status_lbl.setText)
        self._worker.error.connect(self._on_acquire_error)
        self._worker.finished.connect(self._on_acquire_done)
        pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("bfp", True)
        self._thread.start()

    @Slot(object)
    def _on_result(self, record: _AcquiredRecord):
        self._acquire_result_received = True
        self._record = record
        self._display.update_data(record.data, record.wls, y_axis=record.y_axis, axis_unit=record.axis_unit)
        for btn in (self._save_csv_btn, self._save_png_btn, self._apply_bg_btn, self._use_sample_btn, self._use_bg_btn):
            btn.setEnabled(True)
        csv_path = None
        if self._auto_save_csv_chk.isChecked():
            try:
                # Keep the run open until the aggregation membership is
                # recorded below; saving the CSV must not close its journal.
                csv_path = self._save_record_csv(record, finalize=False)
                self._status_lbl.setText(f"Acquired and auto-saved -> {csv_path.name}")
                set_style_role(self._status_lbl, 'text', tone='success')
            except Exception as exc:
                self._status_lbl.setText(f"Auto-save error: {exc}")
                set_style_role(self._status_lbl, 'text', tone='danger')
                self._on_acquire_error(f"auto-save: {exc}")
        else:
            self._status_lbl.setText("Acquisition complete")
            set_style_role(self._status_lbl, 'text', tone='success')
        run = getattr(self, "_experiment_run", None)
        if run is not None and not self._acquire_error:
            # The worker freezes the successful measurement UUIDs at capture
            # time.  Warm-up and failed captures therefore cannot accidentally
            # become contributors, and the relationship does not depend on a
            # bounded scan of the event journal.
            capture_ids = list(record.acquisition_ids)
            run.record_processing({"mode": record.mode, "axis_unit": record.axis_unit, "aggregation": {
                "method": "mean_over_repeats", "repeat_count": len(capture_ids),
                "acquisition_ids": capture_ids}},
                output={"kind": "bfp_acquisition_result",
                        **({"file": csv_path.name} if csv_path is not None else {})})
        if run is not None and not self._acquire_error and run.metadata.get("status") == "running":
            try:
                run.complete({"mode": record.mode})
            except Exception as exc:
                self._status_lbl.setText(f"Metadata finalization error: {exc}")
                set_style_role(self._status_lbl, 'text', tone='danger')
                self._on_acquire_error(f"metadata finalization: {exc}")
        self._tabs.setCurrentIndex(0)

    @Slot()
    def _on_acquire_done(self):
        if self._acquire_error and not self._acquire_terminalized:
            run = getattr(self, "_experiment_run", None)
            if run is not None and run.metadata.get("status") == "running":
                try:
                    run.fail(self._acquire_error)
                except Exception as exc:
                    self._status_lbl.setText(f"Metadata failure: {exc}")
                    set_style_role(self._status_lbl, 'text', tone='danger')
            self._acquire_terminalized = True
        elif not self._acquire_result_received and not self._acquire_terminalized:
            run = getattr(self, "_experiment_run", None)
            if run is not None and run.metadata.get("status") == "running":
                try:
                    run.fail("acquisition ended without a result")
                except Exception as exc:
                    self._status_lbl.setText(f"Metadata failure: {exc}")
                    set_style_role(self._status_lbl, 'text', tone='danger')
            self._acquire_terminalized = True
        self._acquire_btn.setEnabled(self._ctrl is not None and self._ctrl.is_connected)
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait()
            self._thread = None
            self._worker = None
        pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("bfp", False)
        self._refresh_pair_controls()

    @property
    def paired_acquisition_pending(self):
        return isinstance(self._thread, SpectrumPairCapture)

    @Slot(str)
    def _on_pair_mode_changed(self, backend):
        paired = bool(backend)
        self._acquire_btn.setText("Acquire pair" if paired else "Acquire")
        for editor in (self._roi_combo, self._single_optics, self._epf_spin, self._est_lbl):
            self._acquisition_form.setRowVisible(editor, not paired)
        for editor in (self._auto_save_csv_chk, self._auto_apply_chk, self._warmup_chk):
            editor.setEnabled(not paired)
        for button in (self._save_csv_btn, self._save_png_btn, self._apply_bg_btn,
                       self._use_sample_btn, self._use_bg_btn):
            button.setEnabled(not paired and self._record is not None)
        if paired:
            if self._pair_display is None:
                self._pair_display = SpectrumPairDisplay(self._tabs)
                self._tabs.addTab(self._pair_display, "Paired Binned 1D")
            self._tabs.setTabVisible(self._tabs.indexOf(self._pair_display), True)
            self._tabs.setCurrentWidget(self._pair_display)
            if self._pair_result is None or self._pair_result[0] != backend:
                self._pair_display.show_result(backend, {}, {}, None)
            else:
                self._pair_display.show_result(*self._pair_result)
        elif self._pair_display is not None:
            if self._tabs.currentWidget() is self._pair_display:
                self._tabs.setCurrentIndex(0)
            self._tabs.setTabVisible(self._tabs.indexOf(self._pair_display), False)
        self._acquire_btn.setEnabled(bool(getattr(self._ctrl, "is_connected", False)) and self._thread is None)
        self._refresh_pair_controls()
        self._refresh_preview()

    @Slot()
    def _refresh_pair_controls(self):
        locked = (not self._pair_controls.isHidden()
                  and bool(getattr(self._ctrl, "switching_locked", False)))
        idle = self._thread is None and not locked
        self._pair_controls.set_editing_enabled(idle)
        backend = self._pair_controls.andor_backend
        local_usb = not backend and getattr(self._ctrl, "local_winusb_active", False)
        if local_usb:
            if self._pre_local_readout is None:
                self._pre_local_readout = self._roi_combo.currentIndex(), self._auto_apply_chk.isChecked()
            self._roi_combo.setCurrentText("Bin all")
            self._auto_apply_chk.setChecked(True)
        elif self._pre_local_readout is not None:
            roi_index, auto_apply = self._pre_local_readout
            self._pre_local_readout = None
            self._roi_combo.setCurrentIndex(roi_index)
            self._auto_apply_chk.setChecked(auto_apply)
        self._roi_combo.setEnabled(not backend and not local_usb)
        self._auto_apply_chk.setEnabled(not backend and not local_usb)
        if not backend:
            return
        missing = {"lightfield", backend}.difference(getattr(self._ctrl, "connected_backends", ()))
        available = callable(getattr(self._ctrl, "acquire_station_pair", None))
        if not available:
            status = "Dual detector capture is unavailable."
        elif missing:
            devices = " and ".join(PAIR_LABELS[key] for key in ("lightfield", backend) if key in missing)
            status = f"Connect {devices} in Instruments before acquiring."
        else:
            status = "Binned 1D. Repeat avg applies to both detectors. Pair results save automatically."
        self._pair_controls.set_pair_status(status)
        self._acquire_btn.setEnabled(idle and available and not missing)

    def _start_pair(self, backend):
        if not self._acquire_btn.isEnabled() or self._thread is not None:
            return
        recipes = self._pair_controls.recipes()
        validate = getattr(self._ctrl, "validate_station_pair", None)
        try:
            if callable(validate):
                validate(backend, recipes)
        except (ValueError, RuntimeError) as exc:
            self._on_acquire_error(str(exc))
            return
        if not ensure_sensor_readout(self, self._ctrl, mode="1d", backends=("lightfield",)):
            return
        capture = SpectrumPairCapture(self._ctrl, backend, recipes, self._out_dir(),
                                      self, stem=self._build_prefix_without_time_and_run(),
                                      owner="bfp", repeats=self._repeat_spin.value())
        capture.finished.connect(self._finish_pair)
        self._thread = capture
        self._tabs.setCurrentWidget(self._pair_display)
        self._pair_display.show_result(backend, {}, {}, None, waiting=True)
        self._abort_pair_btn.show()
        self._abort_pair_btn.setEnabled(True)
        self._repeat_spin.setEnabled(False)
        self._clear_btn.setEnabled(False)
        self._status_lbl.setText("Acquiring PIXIS and Andor…")
        self._status_lbl.setToolTip("")
        set_style_role(self._status_lbl, 'text', tone='warning')
        self._refresh_pair_controls()
        pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("bfp", True)
        capture.start()

    @Slot()
    def _stop_pair(self):
        if self.paired_acquisition_pending:
            self._thread.stop.set()
            self._abort_pair_btn.setEnabled(False)
            self._status_lbl.setText("Stopping paired acquisition…")

    @Slot()
    def _finish_pair(self):
        capture = self._thread
        self._thread = None
        self._abort_pair_btn.hide()
        self._repeat_spin.setEnabled(True)
        self._clear_btn.setEnabled(True)
        self._pair_result = (capture.backend, capture.records, capture.paths, capture.manifest_path)
        self._pair_display.show_result(*self._pair_result)
        error = capture.save_error or capture.capture_error or capture.repeat_error
        if capture.save_error:
            status = "Pair save failed"
        elif len(capture.paths) == 2:
            status = "Both spectra saved from partial repeats" if error else "Both binned spectra saved"
        elif capture.paths:
            status = "Partial result · one binned spectrum saved"
        else:
            status = "Pair stopped" if capture.stop.is_set() else "Pair did not return spectra"
        self._status_lbl.setText(status)
        self._status_lbl.setToolTip(error)
        set_style_role(self._status_lbl, 'text', tone='success' if len(capture.paths) == 2 and not error else 'warning')
        pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("bfp", False)
        self._refresh_pair_controls()
        capture.deleteLater()

    @Slot(str)
    def _on_acquire_error(self, message: str):
        self._acquire_error = str(message)
        self._status_lbl.setText(f"Error: {self._acquire_error[:80]}")
        set_style_role(self._status_lbl, 'text', tone='danger')

    @Slot()
    def _on_clear(self):
        backend = self._pair_controls.andor_backend
        if backend:
            self._pair_result = None
            self._pair_display.show_result(backend, {}, {}, None)
            self._status_lbl.setText("Cleared")
            set_style_role(self._status_lbl, 'text', tone='muted')
            return
        self._record = None
        self._display.clear()
        for btn in (self._save_csv_btn, self._save_png_btn, self._apply_bg_btn, self._use_sample_btn, self._use_bg_btn):
            btn.setEnabled(False)
        self._status_lbl.setText("Cleared")
        set_style_role(self._status_lbl, 'text', tone='muted')

    @Slot()
    def _on_apply_bg(self):
        if self._record is None:
            return
        ok, out, msg = self._bg_panel.apply_to(self._record.data, self._record.wls, self._record.axis_unit)
        if ok:
            self._display.update_data(out, self._record.wls, y_axis=self._record.y_axis, axis_unit=self._record.axis_unit)
            set_style_role(self._status_lbl, 'text', tone='success')
        else:
            self._display.update_data(self._record.data, self._record.wls, y_axis=self._record.y_axis, axis_unit=self._record.axis_unit)
            set_style_role(self._status_lbl, 'text', tone='warning')
        self._status_lbl.setText(msg)

    def _next_base_path(self) -> Path:
        out_dir = self._out_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        prefix = self._build_prefix_without_time_and_run()
        run_idx = _next_run_index(out_dir, prefix)
        self._preview_timer.stop()
        self._set_preview(prefix, run_idx)
        return out_dir / f"{prefix}_{_now_time()}_{run_idx:03d}"

    def _save_record_csv(self, record: _AcquiredRecord, *, finalize: bool = True) -> Path:
        base = self._next_base_path()
        csv_path = base.with_suffix(".csv")
        if record.mode == "binned":
            save_csv_atomic(csv_path, save_binned_csv, record.wls, record.data, record.axis_unit)
        elif record.lightfield_frame:
            save_csv_atomic(csv_path, save_sensor_frame_csv, record.wls, record.data)
        else:
            save_csv_atomic(csv_path, save_full_image_csv, record.wls, record.y_axis, record.data)
        run = getattr(self, "_experiment_run", None)
        if run is None:
            raise RuntimeError("Acquisition metadata record is missing")
        run.register_file(csv_path, "raw")
        if finalize and run.metadata.get("status") == "running":
            run.complete({"mode": record.mode})
        record.csv_path = csv_path
        self._refresh_preview()
        return csv_path

    @Slot()
    def _on_save_csv(self):
        if self._record is None:
            return
        try:
            csv_path = self._save_record_csv(self._record)
            self._status_lbl.setText(f"Saved -> {csv_path.name}")
            set_style_role(self._status_lbl, 'text', tone='success')
        except Exception as exc:
            self._status_lbl.setText(f"Save error: {exc}")
            set_style_role(self._status_lbl, 'text', tone='danger')

    @Slot()
    def _on_save_png(self):
        if self._record is None:
            return
        try:
            base = self._record.csv_path.with_suffix("") if self._record.csv_path else self._next_base_path()
            png_path = base.with_suffix(".png")
            _save_png(png_path, self._record.data, self._record.wls, y_axis=self._record.y_axis,
                      scale=self._display._scale_combo.currentText(), cmap=self._display._cmap_combo.currentText(),
                      axis_unit=self._record.axis_unit)
            run = getattr(self, "_experiment_run", None)
            if run is None:
                raise RuntimeError("Acquisition metadata record is missing")
            run.register_file(png_path, "figure")
            self._status_lbl.setText(f"Saved -> {png_path.name}")
            set_style_role(self._status_lbl, 'text', tone='success')
        except Exception as exc:
            self._status_lbl.setText(f"PNG error: {exc}")
            set_style_role(self._status_lbl, 'text', tone='danger')

    def _use_as_sample(self):
        if self._record is None:
            return
        if self._record.csv_path is None:
            self._on_save_csv()
        if self._record and self._record.csv_path:
            if self._record.mode == "binned":
                self._brc.set_sample_path(self._record.csv_path)
                self._tabs.setCurrentWidget(self._brc)
            else:
                self._frc.set_sample_path(self._record.csv_path)
                self._tabs.setCurrentWidget(self._frc)

    def _use_as_bg(self):
        if self._record is None:
            return
        if self._record.csv_path is None:
            self._on_save_csv()
        if self._record and self._record.csv_path:
            if self._record.mode == "binned":
                self._brc.set_background_path(self._record.csv_path)
                self._tabs.setCurrentWidget(self._brc)
            else:
                self._frc.set_background_path(self._record.csv_path)
                self._tabs.setCurrentWidget(self._frc)
