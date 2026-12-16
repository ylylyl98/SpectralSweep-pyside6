# ui/spectrum_panel.py
# ──────────────────────────────────────────────────────────────────────────────
# Live spectrum plot panel using pyqtgraph.
#
# Two display modes (switchable via tab):
#   1D  — line plot of wavelength vs intensity (one spectrum)
#   2D  — false-colour image of a CCD frame (acquire_2d output)
#
# Receives data via:
#   lf6_ctrl.spectrum_ready(wl, cts)  → updates 1D plot
#   lf6_ctrl.frame_ready(img)         → updates 2D plot
#
# Controls:
#   Acquire button   → calls lf6_ctrl.acquire_single()
#   Acquire 2D       → calls lf6_ctrl.acquire_2d()
#   Auto-scale       → toggle Y autoscale on 1D plot
#   Colormap picker  → 1D: unused; 2D: jet / viridis / hot
#
# Rules:
#   - No instrument state here.
#   - importlib.reload() safe.
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

from ui.style_roles import set_style_role

import sys
import time
import csv
import json
import re
import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import Qt, QTimer, Signal, Slot, QSignalBlocker, QEvent
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton, QLabel,
    QTabWidget, QComboBox, QCheckBox, QSizePolicy, QDoubleSpinBox,
    QSpinBox,
    QToolButton,
    QFileDialog,
    QListWidget,
    QListWidgetItem,
    QLineEdit,
    QColorDialog,
    QSplitter,
    QApplication, QPlainTextEdit, QGroupBox, QMenu, QStackedWidget, QScrollArea,
)
from PySide6.QtGui import QColor

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import pyqtgraph as pg
from utils.config import ATTO1000_STATION_ID, cfg
from ui.andor_controls_widget import AndorControlsWidget
from ui.signal_connections import SignalConnections
from ui.spectrum_pair import SpectrumPairCapture, SpectrumPairCenterApply, SpectrumPairDisplay
from ui.station_pair_controls import PAIR_LABELS, StationPairControls
from ui.workflow_sections import disclosure_toggle, inline_divider
from app.experiment_metadata import instrument_inventory
from app.power_reading import power_correction_factor
from app.spectrum_reference_state import (
    REFERENCE_FIELDS, capture_reference, discover_sample_references, sample_spectrum_folder,
    reference_name, save_reference_name,
)

# Use a dark-on-white look that reads well in lab conditions
pg.setConfigOption("background", "w")
pg.setConfigOption("foreground", "k")

from ui.spectrum_plot import (
    _SpectrumPlot, _EnergyAxis, _wavelength_energy_text, PHOTON_EV_NM,
    LIVE_SPECTRUM_COLOR, LIVE_SPECTRUM_WIDTH, REFERENCE_SPECTRUM_WIDTH,
    REFERENCE_COLORS,
)


# ── 2D image widget ───────────────────────────────────────────────────────────

def _try_cmap(name: str) -> Optional[pg.ColorMap]:
    try:
        return pg.colormap.get(name)
    except Exception:
        return None

_CMAP_CANDIDATES = ["viridis", "plasma", "inferno", "magma", "CET-L1", "grays"]
_COLORMAPS: dict[str, pg.ColorMap] = {}
for _name in _CMAP_CANDIDATES:
    _c = _try_cmap(_name)
    if _c is not None:
        _COLORMAPS[_name] = _c
if not _COLORMAPS:
    # last resort: build a simple greyscale manually
    _COLORMAPS["gray"] = pg.ColorMap([0.0, 1.0], [(0, 0, 0, 255), (255, 255, 255, 255)])


class _StatusLabel(QLabel):
    """Status line whose tone is cleared by every rewrite, so none goes stale."""

    def setText(self, text):
        super().setText(text)
        set_style_role(self, '')


class _FramePlot(QWidget):
    """2D CCD frame false-colour image."""

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        from ui.plot_factory import create_image_view
        self._view = create_image_view()
        self._view.ui.roiBtn.hide()
        self._view.ui.menuBtn.hide()
        self._display_stack = QStackedWidget()
        self._empty_label = QLabel("No 2D frame yet\n\nConnect a compatible detector and choose Acquire 2D.")
        self._empty_label.setWordWrap(True)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._display_stack.addWidget(self._empty_label)
        self._display_stack.addWidget(self._view)
        lay.addWidget(self._display_stack, 1)

        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("Colormap:"))
        self._cmap_combo = QComboBox()
        self._cmap_combo.addItems(list(_COLORMAPS.keys()))
        self._cmap_combo.currentTextChanged.connect(self._apply_cmap)
        ctrl.addWidget(self._cmap_combo)
        ctrl.addStretch()
        self._shape_lbl = QLabel("Shape: —")
        ctrl.addWidget(self._shape_lbl)
        lay.addLayout(ctrl)

        self._apply_cmap("viridis")
        self._cmap_combo.setEnabled(False)

    def clear_frame(self):
        self._view.clear()
        self._display_stack.setCurrentWidget(self._empty_label)
        self._shape_lbl.setText("Shape: —")
        self._cmap_combo.setEnabled(False)

    def _apply_cmap(self, name: str) -> None:
        cmap = _COLORMAPS.get(name)
        if cmap is not None:
            self._view.setColorMap(cmap)

    def update_frame(self, img: np.ndarray) -> None:
        arr = np.asarray(img, dtype=float)
        # ImageView expects (x, y) or (x, y, channels)
        # CCD frames come in as (rows, cols) → transpose to (cols, rows)
        if arr.ndim == 2:
            arr = arr.T
        self._view.setImage(arr, autoLevels=True, autoRange=True)
        self._display_stack.setCurrentWidget(self._view)
        self._cmap_combo.setEnabled(True)
        self._shape_lbl.setText(f"{img.shape[1]} × {img.shape[0]} (width × height)")


# ── Combined panel ────────────────────────────────────────────────────────────

class SpectrumPanel(QWidget):
    """
    Live spectrum panel.  Inject lf6_ctrl to wire signals.

    Usage:
        panel = SpectrumPanel(lf6_ctrl=lf6)
    """

    referencePresentationChanged = Signal(str)

    def __init__(self, lf6_ctrl=None, parent: Optional[QWidget] = None, *, bind_controller=True):
        super().__init__(parent)
        self._ctrl = lf6_ctrl
        self._controller_connections = SignalConnections(self)
        self._calibration_connections = SignalConnections(self)
        self._display_backend = None
        self._backend_profiles = {}
        self._connected = False
        self._action_controls_requested = False
        self._supports_2d = True
        self._pending_acquisition: Optional[str] = None
        self._pair_thread = None
        self._pair_display = None
        self._pair_result = None
        self._pair_result_point = None
        self._pair_previous_tab = 0
        self._continuous_mode: Optional[str] = None
        self._local_preview_stop = None
        self._local_preview_waiting = False
        self._local_preview_cancelled_apply = False
        self._continuous_frames = 0
        self._continuous_started_at = 0.0
        self._last_data_kind: Optional[str] = None
        self._last_data: Optional[np.ndarray] = None
        self._last_wavelength: Optional[np.ndarray] = None
        self._acquisition_settings_snapshot: Optional[dict] = None
        self._pending_acquisition_snapshot: Optional[dict] = None
        self._last_acquisition_snapshot: Optional[dict] = None
        self._references: list[dict] = []
        self._reference_sample_id = str(cfg.session.sample_id or "").strip()
        self._unavailable_references = []
        self._active_setup_key = None
        self._setup_views = {}
        self._spectrum_data = None
        self._frame_data = None
        self._metadata_context: dict = {}
        self._sidebar_snapshot_provider = None
        self._observed_readbacks: dict[str, dict] = {}
        self._add_pending = False
        self._reference_colors = list(REFERENCE_COLORS)
        self._build()
        self._wire()
        self._pair_controls.set_station(getattr(cfg.lf6, "station_id", "default"))
        if bind_controller:
            self.bind_controller_signals()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 6)
        root.setSpacing(3)
        self._device_status = QLabel("Acquisition device: disconnected")
        set_style_role(self._device_status, 'text', tone='muted')
        self._device_status.setWordWrap(True)
        self._device_status.setTextFormat(Qt.TextFormat.PlainText)
        self._device_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        command_row = QWidget(self)
        command_row.setObjectName("SpectrumStatusAndCommands")
        command_row.setProperty("quickSectionBoundary", True)
        command_layout = QHBoxLayout(command_row)
        command_layout.setContentsMargins(0, 0, 0, 0)
        command_layout.setSpacing(4)
        device_status = QWidget()
        device_status.setProperty("quickSectionBoundary", True)
        self._device_status_row = QHBoxLayout(device_status)
        self._device_status_row.setContentsMargins(0, 0, 0, 0)
        self._device_status_row.addWidget(self._device_status, 1)
        self._spectrum_command_pane = QWidget(command_row)
        self._spectrum_command_pane.setObjectName("SpectrumCommandPane")
        self._spectrum_command_pane.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
        command_layout.addWidget(self._spectrum_command_pane)
        command_layout.addStretch(1)
        self._spectrograph_group = QGroupBox()
        optics_layout = QVBoxLayout(self._spectrograph_group)
        optics_layout.setContentsMargins(8, 6, 8, 6)
        optics_row = QGridLayout()
        optics_layout.addLayout(optics_row)
        self._spectrograph_group.hide()

        # Acquisition settings.  These intentionally mirror the shared
        # Settings tab so a single spectrum can be configured where it is run.
        self._center = QDoubleSpinBox()
        self._center.setRange(0.0, 2000.0)
        self._center.setToolTip("0 nm selects zero order for imaging / alignment.")
        self._center.setDecimals(1)
        self._center.setSingleStep(1.0)
        self._center.setSuffix(" nm")
        self._center.setValue(float(cfg.lf6.center_nm))
        self._center.setAccessibleName("Spectrograph center wavelength")
        self._center.setMaximumWidth(125)
        self._energy = QDoubleSpinBox()
        self._energy.setDecimals(6)
        self._energy.setRange(0.0, PHOTON_EV_NM / (10 ** -self._center.decimals()))
        self._energy.setSpecialValueText("N/A (zero order)")
        self._energy.setSingleStep(0.01)
        self._energy.setKeyboardTracking(False)
        self._energy.setSuffix(" eV")
        self._energy.setMinimumWidth(125)
        self._energy.setMaximumWidth(180)
        self._energy.setAccessibleName("Requested photon energy")
        self._energy.setToolTip("Linked to wavelength: E (eV) = 1239.841984 / wavelength (nm). No photon energy at zero order.")
        self._energy.setValue(PHOTON_EV_NM / self._center.value() if self._center.value() > 0 else 0.0)
        energy_label = QLabel("Photon energy:")
        energy_label.setBuddy(self._energy)
        optics_row.addWidget(energy_label, 0, 0)
        optics_row.addWidget(self._energy, 0, 1)
        optics_row.setColumnStretch(2, 1)
        routing_row = QHBoxLayout()
        routing_row.setSpacing(6)
        routing_row.addWidget(QLabel("Grating:"))
        optics_row.addLayout(routing_row, 1, 0, 1, 4)
        self._grating = QComboBox()
        self._grating.addItem("Not available")
        self._grating.setEnabled(False)
        self._grating.setMinimumWidth(100)
        self._grating.setMaximumWidth(300)
        routing_row.addWidget(self._grating, 1)
        routing_row.addWidget(inline_divider())
        routing_row.addWidget(QLabel("Port:"))
        self._output_port = QComboBox()
        self._output_port.addItem("Not available")
        self._output_port.setEnabled(False)
        self._output_port.setMinimumWidth(125)
        self._output_port.setMaximumWidth(180)
        routing_row.addWidget(self._output_port)
        self._settings_after_optics = None
        self._optics_readback = QLabel("Actual: not read")
        self._optics_readback.setWordWrap(True)
        self._optics_readback.setTextFormat(Qt.TextFormat.PlainText)
        optics_layout.addWidget(self._optics_readback)
        self._optics_snapshot = {}

        self._exposure = QDoubleSpinBox()
        self._exposure.setRange(1.0, 600_000.0)
        self._exposure.setDecimals(1)
        self._exposure.setSingleStep(100.0)
        self._exposure.setSuffix(" ms")
        self._exposure.setValue(float(cfg.lf6.exposure_ms))

        self._frames_label = QLabel("Frames:")
        self._accumulations = QSpinBox()
        self._accumulations.setRange(1, 1000)
        self._accumulations.setValue(int(cfg.lf6.accumulations))
        self._accumulations.setAccessibleName("Acquisition frame count")

        self._apply_btn = QPushButton("Apply")
        self._apply_btn.setToolTip(
            "Apply grating, output port, center wavelength, exposure per frame, and frame count without acquiring."
        )
        self._frame_help = QLabel("Frame processing follows the connected device settings.")
        self._frame_help.setWordWrap(True)
        self._acquisition_details = QWidget()
        details_layout = QVBoxLayout(self._acquisition_details)
        details_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.addWidget(self._frame_help)
        self._acquisition_details.hide()
        self._details_toggle = disclosure_toggle("Acquisition details")
        self._error_panel = QWidget()
        # Floats over the plot (see _place_error_panel) so showing an error
        # never resizes the spectra.
        self._error_panel.setAutoFillBackground(True)
        self._error_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        error_layout = QVBoxLayout(self._error_panel)
        error_layout.setContentsMargins(8, 6, 8, 8)
        error_actions = QHBoxLayout()
        error_actions.addWidget(QLabel("Error details"))
        error_actions.addStretch()
        self._copy_error_btn = QPushButton("Copy error")
        self._dismiss_error_btn = QPushButton("Dismiss")
        error_actions.addWidget(self._copy_error_btn)
        error_actions.addWidget(self._dismiss_error_btn)
        error_layout.addLayout(error_actions)
        self._error_details = QPlainTextEdit()
        self._error_details.setReadOnly(True)
        self._error_details.setAccessibleName("Full acquisition error")
        self._error_details.setMaximumHeight(110)
        error_layout.addWidget(self._error_details)
        self._error_panel.hide()
        self._source_label = QLabel("Displayed data: no acquisition yet")
        self._source_label.setTextFormat(Qt.TextFormat.PlainText)
        self._source_label.setWordWrap(True)
        self._source_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        # Button row
        self._acquire_btn    = QPushButton("Acquire 1D")
        self._acquire_2d_btn = QPushButton("Acquire 2D")
        self._abort_btn = QPushButton("Abort")
        self._abort_btn.setEnabled(False)
        self._run_1d_btn = QPushButton("Run 1D")
        self._run_2d_btn = QPushButton("Run 2D")
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setEnabled(False)
        self._save_btn = QPushButton("Save current…")
        self._save_btn.setToolTip("Deliberately record the currently displayed acquisition with its saved setup.")
        self._add_spectrum_btn = QPushButton("Add spectrum")
        self._add_spectrum_btn.setToolTip(
            "Acquire a reference spectrum or save a Full Sensor frame. During Run, keep the latest spectrum."
        )
        self._load_spectra_btn = QPushButton("Load spectra…")
        self._status_lbl     = _StatusLabel("Disconnected")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setMaximumWidth(260)
        set_style_role(self._status_lbl, '')
        self._rate_lbl = QLabel("0 frames · 0.0 fps")
        self._device_status_row.addWidget(self._rate_lbl)
        self._device_status_row.addWidget(self._status_lbl)
        self._sensor_mode_hint = QLabel()
        self._sensor_mode_hint.setObjectName("SpectrumSensorModeHint")
        self._sensor_mode_hint.setTextFormat(Qt.TextFormat.PlainText)
        self._sensor_mode_hint.setWordWrap(True)
        self._sensor_mode_hint.hide()

        calibration_row = QHBoxLayout()
        self._wavelength_calibration_btn = QPushButton('WinSpec wavelength calibration…')
        self._wavelength_calibration_btn.setEnabled(False)
        self._wavelength_calibration_btn.clicked.connect(self._open_wavelength_calibration)
        self._use_winspec_nm = QCheckBox('Apply saved WinSpec nm calibration (same detector / mounting)')
        self._use_winspec_nm.setChecked(False)
        self._use_winspec_nm.setToolTip('Confirm the physical WinSpec detector and mounting for this session. Does not affect PIXIS.')
        # These controls belong to the dedicated Calibration page. Keep their
        # identities/signals for existing acquisition and session handling.
        self._wavelength_calibration_btn.setParent(self); self._wavelength_calibration_btn.hide()
        self._use_winspec_nm.setParent(self); self._use_winspec_nm.hide()
        self._reverse_winspec_pixels = QCheckBox('WinSpec: reverse pixel display (short wavelength on left)')
        self._reverse_winspec_pixels.setToolTip('Display only: keeps original pixel/count pairs and exports. Calibrated nm axes always increase to the right. Applies only to WinSpec data.')
        self._reverse_winspec_pixels.setChecked(cfg.lf6.winspec_reverse_pixel_display)
        self._reverse_winspec_pixels.toggled.connect(self._on_reverse_winspec_pixels)
        self._reverse_winspec_pixels.setParent(self); self._reverse_winspec_pixels.hide()
        self._calibration_status = QLabel('Displayed wavelength axis: no acquisition yet')
        self._calibration_status.setWordWrap(True)
        details_layout.addWidget(self._calibration_status)
        self._winspec_temperature_label = QLabel('InGaAs interlock: requires fresh temperature and (Locked or <= -100 C); checked at acquisition')
        self._winspec_temperature_label.setWordWrap(True)
        # Safety information stays outside the optional explanation section.
        root.addWidget(self._winspec_temperature_label)
        self._winspec_temperature_label.hide()
        self._winspec_frame_context = None
        self._winspec_temperature_guard = None
        self._latest_winspec_frame = None
        self._wavelength_dialog = None
        self._calibration_capture_pending = False
        self._calibration_previous_nm = None
        self._winspec_frame_datatype = None

        # Acquisition provenance and file controls live beside the plot.
        self._data_panel = QWidget()
        data_layout = QVBoxLayout(self._data_panel)
        data_layout.addWidget(QLabel("Current acquisition & saving"))
        data_layout.addWidget(self._source_label)
        data_layout.addWidget(self._save_btn)
        data_layout.addSpacing(12)
        data_layout.addWidget(QLabel("Spectrum save folder"))
        self._save_root_lbl = QLabel()
        self._save_root_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._save_root_lbl.setWordWrap(True)
        self._save_root_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._save_root_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        data_layout.addWidget(self._save_root_lbl)
        self._change_save_root_btn = QPushButton("Change…")
        self._open_save_root_btn = QPushButton("Open")
        save_row = QHBoxLayout()
        save_row.addWidget(self._change_save_root_btn)
        save_row.addWidget(self._open_save_root_btn)
        data_layout.addLayout(save_row)
        data_layout.addSpacing(12)
        data_layout.addWidget(self._details_toggle)
        data_layout.addWidget(self._acquisition_details)
        data_layout.addStretch()

        reference_panel = self._reference_panel = QWidget()
        reference_layout = QVBoxLayout(reference_panel)
        reference_layout.setContentsMargins(4, 4, 4, 4)
        target_row = QHBoxLayout()
        target_row.setProperty("quickRowBoundary", True)
        self._pair_reference_target = QComboBox()
        self._pair_reference_target.setObjectName("SpectrumPairReferenceDetector")
        self._pair_reference_target.addItem("PIXIS", "lightfield")
        self._pair_reference_target.addItem("Andor InGaAs", "andor_ingaas")
        self._pair_reference_target.setProperty("quickPreferredWidth", 112)
        self._pair_reference_target.setAccessibleName("Reference detector")
        self._pair_reference_label = QLabel("Target")
        self._pair_reference_label.setBuddy(self._pair_reference_target)
        target_row.addWidget(self._pair_reference_label)
        target_row.addWidget(self._pair_reference_target, 1)
        self._pair_fit_btn = QPushButton("Fit visible")
        self._pair_fit_btn.setProperty("quickPresentationAction", True)
        target_row.addWidget(self._pair_fit_btn)
        reference_layout.addLayout(target_row)
        for pair_control in (self._pair_reference_label, self._pair_reference_target, self._pair_fit_btn):
            pair_control.hide()
        reference_import = QHBoxLayout()
        reference_import.setProperty("quickRowBoundary", True)
        reference_import.addWidget(self._add_spectrum_btn)
        reference_import.addWidget(self._load_spectra_btn)
        reference_layout.addLayout(reference_import)
        reference_header = QHBoxLayout()
        reference_header.setProperty("quickRowBoundary", True)
        self._reference_title = QLabel("Reference spectra (0)")
        reference_header.addWidget(self._reference_title, 1)
        self._normalize_references_chk = QCheckBox("Normalize")
        self._normalize_references = False
        self._normalize_references_chk.toggled.connect(self._on_normalize_references)
        self._show_all_btn = QPushButton("Show all")
        self._hide_all_btn = QPushButton("Hide all")
        reference_layout.addLayout(reference_header)
        self._reference_list = QListWidget()
        self._reference_list.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self._reference_list.setMinimumHeight(48)
        self._reference_stack = QStackedWidget()
        self._reference_stack.addWidget(self._reference_list)
        self._reference_empty = QLabel("No reference spectra\n\nUse Add spectrum or Load spectra to build a comparison.")
        self._reference_empty.setWordWrap(True)
        self._reference_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._reference_stack.addWidget(self._reference_empty)
        reference_layout.addWidget(self._reference_stack, 1)
        self._rename_reference_btn = QPushButton("Rename")
        self._color_reference_btn = QPushButton("Color")
        self._details_reference_btn = QPushButton("Details")
        self._remove_reference_btn = QPushButton("Remove")
        self._retry_reference_btn = QPushButton("Retry save")
        self._reference_more = QToolButton()
        self._reference_more.setText("More")
        self._reference_more.setObjectName("SpectrumReferenceMenu")
        self._reference_more.setAccessibleName("Reference spectrum actions")
        self._reference_more.setToolTip("Details, rename, color and reference visibility")
        self._reference_more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._reference_menu = QMenu(self._reference_more)
        self._reference_more.setMenu(self._reference_menu)
        self._reference_menu_actions = []
        for button in (self._details_reference_btn, self._retry_reference_btn,
                       self._rename_reference_btn, self._color_reference_btn,
                       self._remove_reference_btn, self._show_all_btn, self._hide_all_btn):
            if button is self._show_all_btn:
                self._reference_menu.addSeparator()
            # Keep existing commands/signals; menu and programmatic invocation share them.
            button.setParent(reference_panel)
            button.hide()
            action = self._reference_menu.addAction(button.text())
            action.triggered.connect(button.click)
            self._reference_menu_actions.append((action, button))
        reference_header.addWidget(self._reference_more)

        # Tab widget: 1D | 2D
        self._single_display_options = QWidget()
        self._single_display_options.setObjectName("QuickSpectrumDisplayOptions")
        self._single_display_options.setProperty("quickSectionBoundary", True)
        self._single_display_options.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        view_row = QHBoxLayout(self._single_display_options)
        view_row.setContentsMargins(0, 0, 0, 0)
        view_row.setSpacing(6)
        view_label = QLabel("View")
        self._comparison_mode = QComboBox()
        self._comparison_mode.addItems(["Current setup", "Compare"])
        self._comparison_mode.setAccessibleName("Spectrum display scope")
        self._comparison_mode.setProperty("quickPreferredWidth", 134)
        view_label.setBuddy(self._comparison_mode)
        self._hide_gaps_chk = QCheckBox("Hide wavelength gaps")
        self._hide_gaps_chk.setChecked(True)
        self._hide_gaps_chk.setEnabled(False)
        self._hide_gaps_chk.setToolTip("In Compare, omit large unsampled wavelength intervals. Original wavelengths and saved data are unchanged.")
        view_row.addWidget(view_label)
        view_row.addWidget(self._comparison_mode)
        view_row.addWidget(self._hide_gaps_chk)
        view_row.addWidget(self._normalize_references_chk)
        self._optics_toggle = disclosure_toggle("Optics")
        self._optics_toggle.setToolTip("Show photon energy, grating, output port, and the actual spectrograph settings.")
        reference_layout.insertWidget(0, self._single_display_options)
        root.addWidget(self._spectrograph_group)
        self._tabs = QTabWidget()
        from ui.plot_factory import create_spectrum_plot
        self._spec_plot  = create_spectrum_plot()
        self._frame_plot = _FramePlot()
        self._tabs.addTab(self._spec_plot,  "1D Spectrum")
        self._tabs.addTab(self._frame_plot, "2D Frame")
        self._comparison_mode.currentIndexChanged.connect(self._refresh_comparison)
        self._hide_gaps_chk.toggled.connect(self._refresh_comparison)
        self._content_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._content_splitter.addWidget(self._tabs)
        self._side_panel = QSplitter(Qt.Orientation.Vertical)
        self._side_panel.setObjectName("SpectrumToolsPanel")
        self._side_panel.setAccessibleName("Reference spectra and current acquisition")
        self._side_panel.setChildrenCollapsible(False)
        self._side_panel.addWidget(reference_panel)
        self._data_scroll = self._scrollable_tool_panel(self._data_panel)
        self._side_panel.addWidget(self._data_scroll)
        self._side_panel.setStretchFactor(0, 1)
        self._side_panel.setStretchFactor(1, 0)
        self._side_panel.setSizes([400, 260])
        self._content_splitter.addWidget(self._side_panel)
        self._content_splitter.setStretchFactor(0, 4)
        self._content_splitter.setStretchFactor(1, 1)
        self._content_splitter.setSizes([900, 280])
        root.addWidget(self._content_splitter, 1)
        self._error_panel.setParent(self._tabs)
        self._tabs.installEventFilter(self)
        self._error_panel.installEventFilter(self)
        commands = QVBoxLayout(self._spectrum_command_pane)
        commands.setContentsMargins(0, 0, 0, 0)
        self._native_commands = QWidget(self._spectrum_command_pane)
        native_commands = QHBoxLayout(self._native_commands)
        native_commands.setContentsMargins(0, 0, 0, 0)
        native_commands.setSpacing(4)
        for button in (self._acquire_btn, self._acquire_2d_btn, self._run_1d_btn, self._run_2d_btn,
                       self._stop_btn, self._abort_btn, self._apply_btn):
            native_commands.addWidget(button)
        commands.addWidget(self._native_commands, 0, Qt.AlignmentFlag.AlignRight)

        self._andor_toggle = disclosure_toggle("Andor controls")
        self._andor_toggle.setVisible(False)
        root.insertWidget(2, self._andor_toggle)
        self._andor_controls = AndorControlsWidget(self._ctrl, bind_controller=False)
        self._andor_controls.optics_managed_externally = True
        optics_form = self._andor_controls.center.parentWidget().layout()
        for field in (self._andor_controls.center, self._andor_controls.grating,
                      self._andor_controls.grating_info, self._andor_controls.output_port):
            optics_form.setRowVisible(field, False)
        self._andor_controls.setVisible(False)
        root.insertWidget(3, self._andor_controls)
        self._pair_controls = StationPairControls(compact=True)
        self._acquisition_group = QWidget()
        self._acquisition_group.setProperty("quickSectionBoundary", True)
        self._recipe_grid = QGridLayout(self._acquisition_group)
        self._recipe_grid.setContentsMargins(0, 0, 0, 0)
        self._recipe_grid.setHorizontalSpacing(10)
        self._recipe_grid.setVerticalSpacing(2)
        self._recipe_grid.setColumnStretch(1, 1)
        self._single_detector_name = QLabel("Current detector")
        self._pair_detector_name = QLabel("Andor InGaAs")
        self._frames_label.setText("Frames")
        self._recipe_titles = self._recipe_row(QLabel("Detector"), (
            QLabel("Spectrograph center"), QLabel("Exposure / frame"), self._frames_label))
        self._single_recipe_row = self._recipe_row(self._single_detector_name, (
            self._center, self._exposure, self._accumulations))
        self._pair_recipe_rows = (
            self._recipe_row(QLabel("PIXIS"), self._pair_controls._pixis_editors),
            self._recipe_row(self._pair_detector_name, self._pair_controls._andor_editors),
        )
        for row in self._pair_recipe_rows:
            row.hide()
        self._references_toggle = disclosure_toggle("Spectra", expanded=True)
        self._references_toggle.setToolTip("Show or hide the reference spectra and acquisition details.")
        self._recipe_commands = command_row
        self._recipe_selectors = QWidget()
        self._recipe_selectors.setProperty("quickSectionBoundary", True)
        selectors = QHBoxLayout(self._recipe_selectors)
        selectors.setContentsMargins(0, 0, 0, 0)
        selectors.addWidget(self._pair_controls, 1)
        for toggle in (self._optics_toggle, self._references_toggle):
            cell = QWidget(self._recipe_selectors)
            cell.setProperty("quickSectionBoundary", True)
            cell.setFixedWidth(max(toggle.sizeHint().width(), toggle.fontMetrics().horizontalAdvance(toggle.text()) + 40))
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.addWidget(toggle)
            selectors.addWidget(cell)
            if toggle is self._optics_toggle:
                self._optics_cell = cell
        self._narrow_recipe = None
        self._fit_recipe_header()
        root.insertWidget(0, self._acquisition_group)

        self._readbacks = QWidget()
        self._readbacks.setProperty("quickSectionBoundary", True)
        readbacks = QVBoxLayout(self._readbacks)
        readbacks.setContentsMargins(0, 2, 0, 0)
        readbacks.setSpacing(2)
        readbacks.addWidget(device_status)
        readbacks.addWidget(self._sensor_mode_hint)
        self._sidebar_readbacks = QWidget(reference_panel)
        self._sidebar_readbacks.setProperty("quickSectionBoundary", True)
        QVBoxLayout(self._sidebar_readbacks).setContentsMargins(0, 0, 0, 0)
        reference_layout.addWidget(self._sidebar_readbacks)
        self._header_readbacks = QWidget(self)
        self._header_readbacks.setProperty("quickSectionBoundary", True)
        QVBoxLayout(self._header_readbacks).setContentsMargins(0, 0, 0, 0)
        root.insertWidget(1, self._header_readbacks)
        self._toggle_reference_sidebar(self._references_toggle.isChecked())
        self._sync_dimension_commands()

        # Disabled until controller connects
        self._acquire_btn.setEnabled(False)
        self._acquire_2d_btn.setEnabled(False)
        self._apply_btn.setEnabled(False)
        self._run_1d_btn.setEnabled(False)
        self._run_2d_btn.setEnabled(False)
        self._save_btn.setEnabled(False)
        self._add_spectrum_btn.setEnabled(False)
        self._load_spectra_btn.setEnabled(True)
        self._retry_reference_btn.setEnabled(False)
        self._save_root_lbl.setText(str(self._spectrum_output_root()))
        self._refresh_reference_actions()

    @staticmethod
    def _scrollable_tool_panel(content):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(content)
        return scroll

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_narrow_recipe"):
            self._fit_recipe_header()

    def _fit_recipe_header(self):
        # Preserve whole rows when the page shares a narrow window with the
        # instrument sidebar. A live combobox or number field never gets split.
        narrow = self.width() < self._recipe_titles.sizeHint().width() + 465
        if narrow == self._narrow_recipe:
            return
        self._narrow_recipe = narrow
        grid = self._recipe_grid
        top = 1 if narrow else 0
        span = 2 if narrow else 1
        first_detector, second_detector = self._pair_recipe_rows
        for offset, row in ((0, self._recipe_titles), (1, self._single_recipe_row),
                            (1, first_detector), (2, second_detector)):
            grid.addWidget(row, top + offset, 0, 1, span, Qt.AlignmentFlag.AlignLeft)
        actions_column = 0 if narrow else 1
        grid.addWidget(self._recipe_selectors, 0, actions_column, 1, span)
        grid.addWidget(self._recipe_commands, 4 if narrow else 1, actions_column, 1, span)

    @staticmethod
    def _recipe_row(detector, fields):
        # Keep the detector and the three numeric columns aligned across both
        # renderers. Quick migrates the three fields together as one form.
        row = QWidget()
        row.setProperty("quickSectionBoundary", True)
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(6)
        detector.setProperty("quickSectionBoundary", True)
        detector.setFixedWidth(max(92, detector.fontMetrics().horizontalAdvance("Current detector") + 8))
        line.addWidget(detector)
        values = QWidget(row)
        values.setProperty("quickSectionBoundary", True)
        values_layout = QHBoxLayout(values)
        values_layout.setContentsMargins(0, 0, 0, 0)
        values_layout.setSpacing(6)
        widths = (max(138, detector.fontMetrics().horizontalAdvance("Spectrograph center") + 8), 140, 114)
        for field, width in zip(fields, widths):
            field.setFixedWidth(width)
            field.setProperty("quickPreferredWidth", width)
            values_layout.addWidget(field)
        values.setFixedWidth(sum(widths) + 2 * values_layout.spacing())
        line.addWidget(values)
        return row

    def _wire(self):
        self._tabs.currentChanged.connect(self._sync_dimension_commands)
        self._pair_controls.backend_changed.connect(self._on_pair_mode_changed)
        self._details_toggle.toggled.connect(self._toggle_acquisition_details)
        self._references_toggle.toggled.connect(self._toggle_reference_sidebar)
        self._optics_toggle.toggled.connect(self._toggle_spectrograph_details)
        self._pair_reference_target.currentIndexChanged.connect(self._refresh_comparison)
        self._pair_fit_btn.clicked.connect(self._fit_pair_references)
        self._reference_list.itemSelectionChanged.connect(self._refresh_reference_actions)
        self._reference_menu.aboutToShow.connect(self._refresh_reference_actions)
        self._copy_error_btn.clicked.connect(lambda: QApplication.clipboard().setText(self._error_details.toPlainText()))
        self._dismiss_error_btn.clicked.connect(self._error_panel.hide)
        self._acquire_btn.clicked.connect(self._on_acquire)
        self._acquire_2d_btn.clicked.connect(self._on_acquire_2d)
        self._apply_btn.clicked.connect(self._on_apply)
        self._abort_btn.clicked.connect(self._on_abort)
        self._run_1d_btn.clicked.connect(lambda: self._start_continuous("1d"))
        self._run_2d_btn.clicked.connect(lambda: self._start_continuous("2d"))
        self._stop_btn.clicked.connect(self._stop_continuous)
        self._save_btn.clicked.connect(self._save_current_dialog)
        self._add_spectrum_btn.clicked.connect(self._on_add_spectrum)
        self._load_spectra_btn.clicked.connect(self._load_spectra_dialog)
        self._change_save_root_btn.clicked.connect(self._change_save_root)
        self._open_save_root_btn.clicked.connect(self._open_save_root)
        self._reference_list.itemChanged.connect(self._on_reference_item_changed)
        self._show_all_btn.clicked.connect(lambda: self._set_all_references_visible(True))
        self._hide_all_btn.clicked.connect(lambda: self._set_all_references_visible(False))
        self._rename_reference_btn.clicked.connect(self._rename_selected_reference)
        self._color_reference_btn.clicked.connect(self._color_selected_reference)
        self._details_reference_btn.clicked.connect(self._show_selected_reference_details)
        self._remove_reference_btn.clicked.connect(self._remove_selected_reference)
        self._retry_reference_btn.clicked.connect(self._retry_selected_reference)
        self._andor_toggle.toggled.connect(self._toggle_andor_controls)
        self._andor_controls.status_changed.connect(self._on_andor_status_text)
        self._center.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "center_nm", float(value))
        )
        self._center.valueChanged.connect(self._andor_controls.center.setValue)
        self._center.valueChanged.connect(self._sync_energy_from_wavelength)
        self._energy.valueChanged.connect(self._sync_wavelength_from_energy)
        self._exposure.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "exposure_ms", float(value))
        )
        self._accumulations.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "accumulations", int(value))
        )

    def _toggle_acquisition_details(self, expanded):
        self._acquisition_details.setVisible(expanded)
        self._details_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def showEvent(self, event):
        super().showEvent(event)
        # Reconcile presentation after restoring an older page's runtime snapshot.
        self._refresh_reference_actions()
        self._refresh_temperature_visibility()
        self._compact_frame_label()
        if self._last_acquisition_snapshot:
            self._update_source_label()
        if not self._connected and self._status_lbl.text() == "Ready":
            self._status_lbl.setText("Disconnected")

    def _refresh_temperature_visibility(self):
        identity = getattr(self._ctrl, "identity", {}) or {}
        self._winspec_temperature_label.setVisible(self._connected and identity.get("backend") == "winspec_ingaas")

    def _compact_frame_label(self):
        identity = getattr(self._ctrl, "identity", {}) or {}
        backend = str(identity.get("backend", ""))
        if self._pair_controls.andor_backend:
            self._frames_label.setText("Frames")
            self._frames_label.setToolTip("PIXIS combines frames using the LightField experiment. Andor averages frames.")
            return
        self._frames_label.setText("Accum.:" if backend == "winspec_ingaas" else
                                   "Frames (avg):" if "andor" in backend else "Frames:")
        self._frames_label.setToolTip(self._frame_help.text())

    def _refresh_reference_actions(self):
        ref = self._selected_reference()
        scoped = [r for r in self._references if self._reference_in_scope(r)]
        for button in (self._rename_reference_btn, self._color_reference_btn,
                       self._details_reference_btn, self._remove_reference_btn):
            button.setEnabled(ref is not None)
        self._show_all_btn.setEnabled(bool(scoped))
        self._hide_all_btn.setEnabled(bool(scoped))
        self._reference_more.setEnabled(bool(scoped))
        self._retry_reference_btn.setEnabled(ref is not None and not ref["saved"])
        self._retry_reference_btn.setToolTip("Select an unsaved reference to retry saving it.")
        for action, button in self._reference_menu_actions:
            action.setEnabled(button.isEnabled())
            if button is self._retry_reference_btn:
                action.setVisible(any(not r["saved"] for r in scoped))
        self._reference_title.setText(f"Reference spectra ({len(scoped)})")
        reference_view = getattr(self, "_quick_reference_list", self._reference_list)
        self._reference_stack.setCurrentWidget(reference_view if scoped else self._reference_empty)
        if self._pair_reference_backend():
            self._reference_empty.setText("No references for this detector pair\n\nChoose Keep spectrum or Load spectra.")
        else:
            self._reference_empty.setText(
                "No references for this setup\n\nChoose Compare to see spectra from other setups."
                if self._references else "No reference spectra\n\nUse Add spectrum or Load spectra to build a comparison.")

    def _place_error_panel(self) -> None:
        tabs, panel = self._tabs, self._error_panel
        top = tabs.tabBar().height() + 6
        height = min(panel.sizeHint().height(), max(0, tabs.height() - top - 6))
        panel.setGeometry(6, top, max(0, tabs.width() - 12), height)
        panel.raise_()

    def eventFilter(self, watched, event):
        if watched is getattr(self, "_side_panel", None) and event.type() == QEvent.Type.Resize:
            self._place_readbacks(self._references_toggle.isChecked())
        if ((watched is getattr(self, "_tabs", None) and event.type() == QEvent.Type.Resize)
                or (watched is getattr(self, "_error_panel", None) and event.type() == QEvent.Type.Show)):
            self._place_error_panel()
        # Interacting with an embedded row control also selects its reference.
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            reference_id = watched.property("spectrumReferenceId")
            if reference_id:
                for index in range(self._reference_list.count()):
                    item = self._reference_list.item(index)
                    if item.data(Qt.ItemDataRole.UserRole) == reference_id:
                        self._reference_list.setCurrentItem(item)
                        break
        return super().eventFilter(watched, event)

    def bind_controller_signals(self) -> None:
        self.unbind_controller_signals()
        self._pair_controls.bind_controller(self._ctrl)
        self._andor_controls.bind_controller_signals()
        if self._ctrl is not None:
            spectrograph_signal = getattr(self._ctrl, "spectrograph_status_ready", None)
            if spectrograph_signal is not None:
                self._controller_connections.connect(spectrograph_signal, self._on_optics_status)
            readback_signal = getattr(self._ctrl, "acquisition_settings_readback", None)
            if readback_signal is not None:
                self._controller_connections.connect(readback_signal, self._on_acquisition_readback)
            optics_signal = getattr(self._ctrl, "andor_status_ready", None)
            if optics_signal is not None:
                self._controller_connections.connect(optics_signal, self._on_optics_status)
            lock_signal = getattr(self._ctrl, "switching_lock_changed", None)
            if lock_signal is not None:
                self._controller_connections.connect(lock_signal, self._on_spectrum_lock_changed)
            shamrock_signal = getattr(self._ctrl, "shamrock_connection_changed", None)
            if shamrock_signal is not None:
                self._controller_connections.connect(shamrock_signal, self._update_device_status)
            center_signal = getattr(self._ctrl, "center_wavelength_actual", None)
            if center_signal is not None:
                self._controller_connections.connect(center_signal, self._on_actual_center)
            self._controller_connections.connect(self._ctrl.connected, self._on_lf6_connected)
            self._controller_connections.connect(self._ctrl.disconnected, self._on_lf6_disconnected)
            self._controller_connections.connect(self._ctrl.spectrum_ready, self._on_spectrum_ready)
            self._controller_connections.connect(self._ctrl.frame_ready, self._on_frame_ready)
            self._controller_connections.connect(self._ctrl.settings_applied, self._on_settings_applied)
            self._controller_connections.connect(self._ctrl.error, self._on_error)
            for signal_name, source in (("temperature_ready", "detector_temperature"),
                                        ("temperature_snapshot_ready", "detector_temperature_snapshot"),
                                        ("andor_status_ready", "andor_status"),
                                        ("state_changed", "lightfield_state")):
                signal = getattr(self._ctrl, signal_name, None)
                if signal is not None and hasattr(signal, "connect"):
                    self._controller_connections.connect(signal, lambda value, source=source: self._cache_readback(source, value))

    def _on_actual_center(self, actual) -> None:
        # A panel slot rather than a follower object, so unbind drops the connection.
        from ui.center_follow import apply_actual_center
        apply_actual_center(self._center, actual, lambda previous, shown: self._status_lbl.setText(
            f"Center box updated {previous:g} → {shown:g} nm to match the spectrograph readback."))

    def unbind_controller_signals(self) -> None:
        self._controller_connections.clear()
        self._andor_controls.unbind_controller_signals()
        self._pair_controls.unbind_controller()

    # ── slots ─────────────────────────────────────────────────────────────────

    def _sync_energy_from_wavelength(self, wavelength):
        with QSignalBlocker(self._energy):
            self._energy.setValue(PHOTON_EV_NM / wavelength if wavelength > 0 else 0.0)
        self._refresh_action_controls()

    def _sync_wavelength_from_energy(self, energy):
        if energy > 0:
            self._center.setValue(PHOTON_EV_NM / energy)
        # Show the energy of the rounded, canonical wavelength sent to hardware.
        self._sync_energy_from_wavelength(self._center.value())

    def capture_session_state(self) -> dict:
        """Capture preferences and the sample's reference list, excluding live data."""
        if self._display_backend:
            self._backend_profiles[self._display_backend] = self._capture_device_controls()
        entries = [capture_reference(ref) for ref in self._references]
        for position, entry in self._unavailable_references:
            entries.insert(min(position, len(entries)), copy.deepcopy(entry))
        return {
            "backend_profiles": copy.deepcopy(self._backend_profiles),
            "view_tab": self._pair_previous_tab if self._tabs.currentWidget() is self._pair_display
                        else int(self._tabs.currentIndex()),
            "auto_y": bool(self._spec_plot._autoscale_chk.isChecked()),
            "comparison_mode": self._comparison_mode.currentText(),
            "hide_wavelength_gaps": self._hide_gaps_chk.isChecked(),
            "normalize": self._normalize_references_chk.isChecked(),
            "acquisition_details": self._details_toggle.isChecked(),
            "references_panel": self._references_toggle.isChecked(),
            "optics_expanded": self._optics_toggle.isChecked(),
            "side_panel_sizes": self._side_panel.sizes(),
            "colormap": self._frame_plot._cmap_combo.currentText(),
            "center_nm": float(self._center.value()),
            "exposure_ms": float(self._exposure.value()),
            "accumulations": int(self._accumulations.value()),
            "andor": self._andor_controls.capture_session_state(),
            # Dual-detector mode keeps a separate recipe for each detector.
            "station_pair": self._pair_controls.request_state(),
            "reference_library": {
                "sample_id": self._reference_sample_id,
                "entries": entries,
            },
        }

    def commit_reference_edits(self) -> bool:
        quick = getattr(self, "_quick_reference_list", None)
        if quick is not None and not quick.model._closed and not quick.commitEdits():
            return False
        for ref in self._references:
            text = ref["_row_name"].text().strip()
            if text and text != ref["name"] and not self.rename_reference(ref["id"], text):
                return False
        return True

    def restore_sample_references(self, sample_id, state=None) -> None:
        """Restore data only after the owning window has chosen the sample.

        Ordinary preference restoration also runs for inherited/duplicated
        profiles and UI reloads, so it must not implicitly import another
        sample's references or replace in-memory acquisitions.
        """
        sample_id = str(sample_id or "").strip()
        for ref in list(self._references):
            self.remove_reference(ref["id"])
        self._unavailable_references = []
        if sample_id != self._reference_sample_id:
            self._setup_views.clear()
            self._spectrum_data = self._frame_data = None
            self._last_data_kind = self._last_data = self._last_wavelength = None
            self._last_acquisition_snapshot = None
            self._acquisition_settings_snapshot = self._pending_acquisition_snapshot = None
            self._spec_plot.update_spectrum([], [])
            self._frame_plot.clear_frame()
            self._save_btn.setEnabled(False)
            self._source_label.setText("No acquisition for this sample yet")
            self._source_label.setToolTip("")
            self._pair_result = self._pair_result_point = None
            backend = self._pair_controls.andor_backend
            if backend and self._pair_display is not None:
                self._pair_display.show_result(backend, {}, {}, None)
        self._reference_sample_id = sample_id
        library = (state or {}).get("reference_library")
        if isinstance(library, dict) and library.get("sample_id") == sample_id:
            entries, errors = library.get("entries", []), []
            if not isinstance(entries, list):
                entries, errors = [], ["Invalid saved reference list"]
        else:
            # Run legacy recovery only until an explicit list (even empty) has
            # been saved, so a removed reference stays removed next time.
            entries, errors = discover_sample_references(self._spectrum_output_root(), sample_id)
        from app.experiment_metadata import _from_jsonable
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                errors.append("Invalid saved reference entry")
                continue
            try:
                recovery = _from_jsonable(entry.get("recovery"))
                if isinstance(recovery, dict):
                    ref = self.add_reference(
                        recovery["wavelength"], recovery["counts"], auto_save=False,
                        settings_snapshot=recovery.get("settings_snapshot"),
                        metadata=recovery.get("metadata"),
                        axis_unit=entry.get("axis_unit"),
                    )
                    ref["observed_readback"] = recovery.get("observed_readback")
                else:
                    ref = self._load_reference(Path(entry["path"]), entry.get("metadata_path"))
                for key in REFERENCE_FIELDS:
                    if key in entry:
                        ref[key] = entry[key]
                if ref.get("saved") and ref.get("path"):
                    ref["name"] = reference_name(ref["path"], ref["name"])
                ref["_row_checkbox"].setChecked(bool(ref["visible"]))
                self._refresh_reference_item(ref)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                # Keep unavailable files in the profile for a later restart,
                # e.g. after reconnecting an external data drive.
                self._unavailable_references.append((position, copy.deepcopy(entry)))
                errors.append(f"{entry.get('path') or entry.get('name')}: {exc}")
        self._refresh_reference_curves()
        self._refresh_comparison()
        self._refresh_action_controls()
        if errors:
            self._status_lbl.setText(f"Some saved references could not be restored ({len(errors)})")
            self._status_lbl.setToolTip("\n".join(errors))
        else:
            self._status_lbl.setText(f"Restored {len(self._references)} reference spectra")
            self._status_lbl.setToolTip("")

    def _on_acquisition_readback(self, data):
        if 'winspec_frame_context' in data:
            self._winspec_frame_datatype = data.get('winspec_frame_datatype')
            self._winspec_frame_context = copy.deepcopy(data['winspec_frame_context'])
            self._winspec_temperature_guard = copy.deepcopy(data.get('winspec_temperature_guard'))
            self._winspec_native_capture = copy.deepcopy(data.get('winspec_native_capture'))
            self._winspec_temperature_verification = copy.deepcopy(data.get('winspec_temperature_verification'))
            self._winspec_intensity_processing = copy.deepcopy(data.get('winspec_intensity_processing'))
            self._winspec_raw_accumulated_counts = copy.deepcopy(data.get('winspec_raw_accumulated_counts'))
            self._winspec_start_acceleration = copy.deepcopy(data.get('winspec_start_acceleration'))
            self._winspec_capture_timing = copy.deepcopy(data.get('winspec_capture_timing'))
            return
        data = dict(data or {})
        if "lightfield_frame_axis" in data:
            # The controller delivers the calibration and image from one
            # capture together. Never reuse this axis for a later frame.
            if self._pending_acquisition_snapshot is None:
                self._pending_acquisition_snapshot = dict(self._acquisition_settings_snapshot or {})
            self._pending_acquisition_snapshot["lightfield_frame_axis"] = data.pop("lightfield_frame_axis")
        sensor = data.get("lightfield_sensor_mode")
        if isinstance(sensor, dict):
            if sensor.get('regions'):
                from ui.sensor_readout_preflight import format_sensor_summary
                self._sensor_mode_hint.setText('LightField verified: ' + format_sensor_summary(sensor))
            else:
                actual = sensor.get("actual", "Unknown")
                action = "switched to" if sensor.get("changed") else "verified"
                self._sensor_mode_hint.setText(f"LightField sensor: {action} {actual}.")
            for snapshot in (self._pending_acquisition_snapshot, self._acquisition_settings_snapshot):
                if snapshot is not None:
                    snapshot["lightfield_sensor_mode"] = copy.deepcopy(sensor)
            if len(data) == 1:
                return
        center = (data.get("center_wavelength") or {}).get("readback")
        self._optics_readback.setText(
            f"Actual center: {_wavelength_energy_text(center)} | Grating: {data.get('grating', 'Not available')} | Output port: {data.get('output_port') or 'Not read'}"
        )

    def _enable_optics(self):
        enabled = (self._connected and self._apply_btn.isEnabled()
                   and not self._pair_controls.andor_backend
                   and not getattr(self._ctrl, "switching_locked", False))
        identity = getattr(self._ctrl, "identity", {}) or {}
        enabled = enabled and identity.get("shamrock_connected", True)
        self._grating.setEnabled(enabled and self._grating.currentData() is not None)
        detector_selects_exit = cfg.lf6.station_id == ATTO1000_STATION_ID
        self._output_port.setEnabled(enabled and not detector_selects_exit and self._output_port.currentData() is not None)
        self._output_port.setToolTip("Select the detector in Instruments to change the spectrograph exit."
                                     if detector_selects_exit else "")

    def _pending_optics_request(self):
        """Grating/output-port changes to write before the settings apply.

        The center wavelength is deliberately omitted: the settings apply
        writes it, so sending it here too would move the spectrograph twice.
        """
        if not (self._connected and self._grating.isEnabled()):
            return {}
        identity = getattr(self._ctrl, "identity", {}) or {}
        method = getattr(self._ctrl, "apply_andor_controls" if identity.get("backend") == "andor_sdk2" else "lightfield_optics", None)
        if not callable(method):
            return {}
        snapshot = self._optics_snapshot or {}
        requested = {}
        for field, combo in (("grating", self._grating), ("output_port", self._output_port)):
            value = combo.currentData()
            if combo.isEnabled() and value is not None and str(value) != str(snapshot.get(field)):
                requested[field] = value
        return requested

    def _on_optics_status(self, data):
        self._optics_snapshot = dict(data or {})
        pending=getattr(self,'_calibration_grating_pending',None)
        if pending is not None:
            self._calibration_grating_pending=None
            dialog=self._wavelength_dialog.broad_dialog
            if str((data or {}).get('grating'))!=pending or (data or {}).get('readback_errors'):
                dialog.stop_collection('Grating switch readback failed')
            else:QTimer.singleShot(50,lambda:self._calibration_grating_ready(pending))
        data = self._optics_snapshot
        self._grating.clear()
        for item in data.get("grating_infos", []):
            index = item.get("index")
            if index is not None:
                self._grating.addItem(item.get("label", f"Grating {index}"), index)
        if not self._grating.count():
            if data.get("grating") is not None:
                self._grating.addItem(f"Grating {data['grating']}", data["grating"])
            else:
                self._grating.addItem("Not available")
        index = self._grating.findData(data.get("grating"))
        if index >= 0:
            self._grating.setCurrentIndex(index)
        self._output_port.clear()
        if data.get("output_flipper_present"):
            for port in data.get("output_ports", ("unchanged", "direct", "side")):
                label = "direct (InGaAs)" if port == "direct" else port
                self._output_port.addItem(label, port)
            self._output_port.setCurrentIndex(max(0, self._output_port.findData(data.get("output_port"))))
        else:
            self._output_port.addItem(str(data.get('output_port') or 'Fixed / not reported'))
        # A fixed or unreported port remains visible as a disabled readout.
        self._output_port.setVisible(True)
        self._optics_readback.setText(
            f"Actual center: {_wavelength_energy_text(data.get('wavelength_nm'))} | Grating: {data.get('grating', 'Not read')} | Output port: {data.get('output_port', 'Not read')}"
        )
        self._enable_optics()
        queued_settings = self._settings_after_optics
        if queued_settings is not None:
            self._settings_after_optics = None
            self._dispatch_settings(queued_settings[0])

    @staticmethod
    def _device_name(identity):
        backend = str(identity.get("backend", ""))
        if backend in {"andor_sdk2", "mock_andor_si", "mock_andor_ingaas"}:
            role = str(identity.get("camera_role", ""))
            name = "Andor Si" if role == "si" or backend == "mock_andor_si" else "Andor InGaAs"
        elif backend in {"lightfield", "mock_lightfield"}:
            name = "LightField"
        elif backend == "winspec_ingaas":
            axis = 'nm' if identity.get('axis_unit') == 'nm' else 'raw pixels'
            source = 'Local WinUSB' if identity.get('acquisition_backend') == 'winusb_local' else 'WinSpec'
            name = f"{source} InGaAs + LightField spectrograph ({axis})"
        else:
            name = backend or "Unknown device"
        return name + (" (mock)" if backend.startswith("mock_") else "")

    def _update_device_status(self, shamrock_connected=None):
        identity = getattr(self._ctrl, "identity", {}) or {}
        name = self._device_name(identity)
        serial = identity.get("camera_serial")
        text = f"Acquisition device: {name} | Camera: connected"
        if identity.get('output_route'):
            text += f" | Exit: {identity['output_route']} | Setup: {identity.get('optical_profile', '')}"
        if serial:
            text += f" | Serial: {serial}"
        andor = "andor" in str(identity.get("backend", ""))
        if andor:
            connected = identity.get("shamrock_connected", True) if shamrock_connected is None else shamrock_connected
            text += " | Shamrock: " + ("connected" if connected else "disconnected")
        detector_backend = str(identity.get("backend", ""))
        short_name = {"lightfield": "PIXIS", "mock_lightfield": "PIXIS",
                      "winspec_ingaas": "WinSpec InGaAs"}.get(detector_backend, name.removesuffix(" (mock)"))
        summary = f"{name} connected"
        if andor:
            summary += " · Shamrock " + ("connected" if connected else "disconnected")
        self._device_status.setText(summary)
        set_style_role(self._device_status, 'text', tone='warning' if andor and not connected else 'success')
        self._device_status.setToolTip(text)
        self._single_detector_name.setText(short_name)
        self._single_detector_name.setToolTip(text)
        self._refresh_temperature_visibility()
        self._enable_optics()
        self._frames_label.setText("Frames to average:" if andor else "Frames to combine:")
        explanation = ("Andor captures N frames and returns their arithmetic mean. Individual frames are not saved."
                       if andor else "LightField combines frames using the experiment settings. Exposure is per frame.")
        self._frame_help.setText("Andor: mean of N frames; individual frames are not saved." if andor else "LightField: frame combination follows the experiment settings.")
        self._accumulations.setToolTip(explanation)
        if identity.get('backend') == 'winspec_ingaas':
            self._frames_label.setText('WinSpec accumulations:')
            self._frame_help.setText('WinSpec accumulations; exposure is per accumulation. Saved wavelength calibration is applied to matching frames.')
            self._accumulations.setToolTip(self._frame_help.text())
        self._compact_frame_label()

    def _update_source_label(self):
        snapshot = self._last_acquisition_snapshot or {}
        identity = snapshot.get("instrument_identity", snapshot.get("identity", {})) or {}
        name = self._device_name(identity)
        sample = snapshot.get("sample_id") or "Unknown sample"
        exposure = snapshot.get("exposure_ms", "Unknown")
        frames = snapshot.get("accumulations", "Unknown")
        stamp = snapshot.get("completed_utc") or "Unknown time"
        self._source_label.setText(
            f"Displayed data: {name}\n\nSample ID: {sample}\n"
            f"Exposure: {exposure} ms/frame\nFrames: {frames}\nAcquired: {stamp}"
        )
        processing = snapshot.get('intensity_processing') or {}
        timer_ms = processing.get('exposure_programmed_ms')
        readback_us = processing.get('exposure_readback_us')
        if identity.get('acquisition_backend') == 'winusb_local' and timer_ms is not None:
            exposure_detail = f'Local WinUSB controller timer: {timer_ms:g} ms/frame.'
            if readback_us is not None:
                exposure_detail += f' Exposure register readback: {readback_us / 1000:g} ms.'
            self._source_label.setToolTip(exposure_detail)
        else:
            self._source_label.setToolTip('')

    def _capture_device_controls(self):
        return {
            "center_nm": float(self._center.value()),
            "exposure_ms": float(self._exposure.value()),
            "accumulations": int(self._accumulations.value()),
            "andor": self._andor_controls.capture_session_state(),
        }

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        if "acquisition_details" in state:
            self._details_toggle.setChecked(bool(state["acquisition_details"]))
        if "references_panel" in state:
            self._references_toggle.setChecked(bool(state["references_panel"]))
        if "optics_expanded" in state:
            self._optics_toggle.setChecked(bool(state["optics_expanded"]))
        sizes = state.get("side_panel_sizes")
        if isinstance(sizes, (list, tuple)) and len(sizes) == 2 and all(isinstance(value, int) and value > 0 for value in sizes):
            self._side_panel.setSizes(list(sizes))
        if isinstance(state.get("backend_profiles"), dict):
            self._backend_profiles = copy.deepcopy(state["backend_profiles"])
        if "comparison_mode" in state:
            self._comparison_mode.setCurrentText(state["comparison_mode"])
        if "hide_wavelength_gaps" in state:
            self._hide_gaps_chk.setChecked(bool(state["hide_wavelength_gaps"]))
        if "normalize" in state:
            self._normalize_references_chk.setChecked(bool(state["normalize"]))
        if "auto_y" in state:
            self._spec_plot._autoscale_chk.setChecked(bool(state["auto_y"]))
        try:
            self._center.setValue(float(state.get("center_nm", self._center.value())))
            self._exposure.setValue(
                float(state.get("exposure_ms", self._exposure.value()))
            )
            self._accumulations.setValue(
                int(state.get("accumulations", self._accumulations.value()))
            )
        except (TypeError, ValueError):
            pass
        andor = state.get("andor")
        if isinstance(andor, dict):
            self._andor_controls.restore_session_state(andor)
        pair = state.get("station_pair")
        if isinstance(pair, dict):
            self._pair_controls.restore_state(pair)
        elif isinstance(state.get("backend_profiles"), dict):
            # First use of dual mode: start the Andor recipe from the Andor's own
            # last single-detector settings instead of a copy of the PIXIS values.
            profile = next((state["backend_profiles"][backend] for backend in ("andor_ingaas", "andor_si")
                            if isinstance(state["backend_profiles"].get(backend), dict)), None)
            if profile is not None:
                seed = {field: profile[key] for field, key in (
                    ("center_nm", "center_nm"), ("exposure_ms", "exposure_ms"), ("frames", "accumulations"))
                    if isinstance(profile.get(key), (int, float))}
                for field, editor in zip(("center_nm", "exposure_ms", "frames"), self._pair_controls._andor_editors):
                    if field in seed and editor.minimum() <= seed[field] <= editor.maximum():
                        editor.setValue(seed[field])
        cmap = state.get("colormap")
        if isinstance(cmap, str) and self._frame_plot._cmap_combo.findText(cmap) >= 0:
            self._frame_plot._cmap_combo.setCurrentText(cmap)
        try:
            tab = int(state.get("view_tab", 0))
        except (TypeError, ValueError):
            tab = 0
        if "view_tab" in state:
            self._restore_single_view_tab(tab)

    def _restore_single_view_tab(self, tab):
        tab = min(max(tab, 0), 1)
        if self._pair_controls.andor_backend:
            self._pair_previous_tab = tab
        else:
            self._tabs.setCurrentIndex(tab)

    @Slot()
    def _on_acquire(self):
        backend = self._pair_controls.andor_backend
        if backend:
            self._acquire_pair(backend)
        else:
            self._apply_settings_then("1d")

    @property
    def paired_acquisition_pending(self):
        return self._pair_thread is not None

    @Slot(str)
    def _on_pair_mode_changed(self, backend):
        paired = bool(backend)
        self._single_recipe_row.setVisible(not paired)
        for row in self._pair_recipe_rows:
            row.setVisible(paired)
        self._pair_detector_name.setText(PAIR_LABELS.get(backend, "Andor"))
        self._compact_frame_label()
        self._acquire_btn.setText("Acquire pair" if paired else "Acquire 1D")
        self._run_1d_btn.setText("Run pair" if paired else "Run 1D")
        self._save_btn.setEnabled(not paired and self._last_data is not None)
        self._toggle_spectrograph_details(self._optics_toggle.isChecked())
        self._sync_dimension_commands()
        self._single_display_options.setVisible(not paired)
        self._optics_cell.setVisible(not paired)
        for pair_control in (self._pair_reference_label, self._pair_reference_target, self._pair_fit_btn):
            pair_control.setVisible(paired)
        with QSignalBlocker(self._pair_reference_target):
            if backend:
                self._pair_reference_target.setItemText(1, PAIR_LABELS[backend])
                self._pair_reference_target.setItemData(1, backend)
        self._add_spectrum_btn.setText("Keep spectrum" if paired else "Add spectrum")
        self._data_scroll.setVisible(not paired)
        self._toggle_reference_sidebar(self._references_toggle.isChecked())
        self._refresh_andor_disclosure()
        if paired:
            if self._pair_display is None:
                self._pair_display = SpectrumPairDisplay(self._tabs, orientation=Qt.Orientation.Horizontal,
                                                         selectable_layout=True)
                self._pair_display.layout_changed.connect(self._on_pair_layout_changed)
                self._tabs.addTab(self._pair_display, "Paired 1D")
            if self._tabs.currentWidget() is not self._pair_display:
                self._pair_previous_tab = self._tabs.currentIndex()
            self._tabs.setTabVisible(self._tabs.indexOf(self._pair_display), True)
            self._tabs.setCurrentWidget(self._pair_display)
            self._tabs.setTabVisible(0, False)
            self._tabs.setTabVisible(1, False)
            self._tabs.tabBar().hide()
            if self._pair_result is None or self._pair_result[0] != backend:
                self._rate_lbl.setText("0 pairs · 0.0 pairs/s")
                self._pair_display.show_result(backend, {}, {}, None)
            else:
                self._pair_display.show_result(*self._pair_result)
        elif self._pair_display is not None:
            self._rate_lbl.setText("0 frames · 0.0 fps")
            self._tabs.setTabVisible(0, True)
            self._tabs.setTabVisible(1, True)
            self._tabs.tabBar().show()
            if self._tabs.currentWidget() is self._pair_display:
                self._tabs.setCurrentIndex(self._pair_previous_tab)
            self._tabs.setTabVisible(self._tabs.indexOf(self._pair_display), False)
        self._refresh_reference_curves()
        self._refresh_comparison()
        self._refresh_action_controls()

    def _sync_dimension_commands(self):
        paired = bool(self._pair_controls.andor_backend)
        frame = not paired and self._tabs.currentWidget() is self._frame_plot
        for button, visible in ((self._acquire_btn, not frame), (self._run_1d_btn, not frame),
                                (self._acquire_2d_btn, frame), (self._run_2d_btn, frame),
                                (self._apply_btn, True)):
            button.setVisible(visible)
            button.setProperty("quickCommandHidden", not visible)

    def _toggle_reference_sidebar(self, expanded):
        self._side_panel.setVisible(expanded)
        self._place_readbacks(expanded)

    def _enable_compact_references(self):
        # Do not let live FPS/status text keep widening the Quick reference
        # list. The existing header can host the readbacks on narrow panes.
        self._sidebar_readbacks.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._side_panel.installEventFilter(self)
        self._place_readbacks(self._references_toggle.isChecked())

    def _place_readbacks(self, expanded):
        in_sidebar = expanded and (not hasattr(self, "_quick_reference_list") or self._side_panel.width() >= 260)
        target = self._sidebar_readbacks if in_sidebar else self._header_readbacks
        if self._readbacks.parentWidget() is not target:
            target.layout().addWidget(self._readbacks)
            self._readbacks.show()
        self._header_readbacks.setVisible(not in_sidebar)

    def _toggle_spectrograph_details(self, expanded):
        self._spectrograph_group.setVisible(expanded and not self._pair_controls.andor_backend)

    def _pair_reference_backend(self):
        if self._pair_controls.andor_backend:
            return self._pair_reference_target.currentData()
        return None

    def _pair_reference_plot(self):
        if self._pair_display is None:
            return None
        if self._pair_controls.andor_backend and self._pair_display.showing_overlay:
            return self._pair_display.overlay_plot
        return dict(self._pair_display.plots(self._pair_controls.andor_backend)).get(self._pair_reference_backend())

    def _on_pair_layout_changed(self):
        self._refresh_reference_curves()
        self._refresh_comparison()

    def _fit_pair_references(self):
        plot = self._pair_reference_plot()
        if plot is not None:
            plot.fit("visible")

    @Slot()
    def _apply_pair_centers(self):
        if self.paired_acquisition_pending or not self._apply_btn.isEnabled():
            return
        backend = self._pair_controls.andor_backend
        if not backend:
            return
        centers = {key: recipe["center_nm"] for key, recipe in self._pair_controls.recipes().items()}
        job = SpectrumPairCenterApply(self._ctrl, backend, centers, self)
        self._pair_thread = job
        self._pending_acquisition = "pair_apply"
        job.finished.connect(self._on_pair_centers_applied)
        self._error_panel.hide()
        self._status_lbl.setText("Setting both spectrograph centers…")
        self._status_lbl.setToolTip("")
        self._abort_btn.setEnabled(True)
        self._refresh_action_controls()
        job.start()

    @Slot()
    def _on_pair_centers_applied(self):
        job = self._pair_thread
        self._pair_thread = None
        self._pending_acquisition = None
        self._abort_btn.setEnabled(False)
        messages = []
        failed = bool(job.error)
        for key in job.centers:
            result = job.readbacks.get(key, {})
            if "center_nm" in result and not result.get("error"):
                messages.append(f"{PAIR_LABELS[key]} {result['center_nm']:g} nm")
            else:
                failed = True
                messages.append(f"{PAIR_LABELS[key]}: {result.get('error') or job.error or 'No readback'}")
        summary = " · ".join(messages)
        self._status_lbl.setText("Center settings incomplete" if failed else summary)
        self._status_lbl.setToolTip(summary)
        if failed:
            self._error_details.setPlainText("\n".join(messages))
            self._error_panel.show()
        self._refresh_action_controls()
        job.deleteLater()

    def _acquire_pair(self, backend, *, continuous=False):
        command = self._run_1d_btn if continuous else self._acquire_btn
        if self.paired_acquisition_pending or not command.isEnabled():
            return
        recipes = self._pair_controls.recipes()
        validate = getattr(self._ctrl, "validate_station_pair", None)
        try:
            if callable(validate):
                validate(backend, recipes)
        except (ValueError, RuntimeError) as exc:
            self._on_error(str(exc))
            return
        from ui.sensor_readout_preflight import ensure_sensor_readout
        if not ensure_sensor_readout(self, self._ctrl, mode="1d", backends=("lightfield",)):
            return
        directory = sample_spectrum_folder(self._spectrum_output_root(), self._reference_sample_id)
        self._pair_thread = capture = SpectrumPairCapture(
            self._ctrl, backend, recipes, directory, self,
            owner="spectrum" if continuous else None, continuous=continuous)
        capture.finished.connect(self._on_pair_finished)
        capture.point_ready.connect(self._on_pair_point)
        self._pending_acquisition = "pair_run" if continuous else "pair"
        self._pair_result = self._pair_result_point = None
        self._error_panel.hide()
        self._status_lbl.setText("Running paired 1D…" if continuous else "Acquiring PIXIS and Andor…")
        self._status_lbl.setToolTip("")
        self._tabs.setCurrentWidget(self._pair_display)
        self._pair_display.show_result(backend, {}, {}, None, waiting=True)
        self._abort_btn.setEnabled(True)
        self._stop_btn.setEnabled(continuous)
        if continuous:
            self._continuous_started_at = time.perf_counter()
            self._rate_lbl.setText("0 pairs · 0.0 pairs/s")
            pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
            if callable(pause):
                pause("spectrum", True)
        self._refresh_action_controls()
        capture.start()

    @Slot(object)
    def _on_pair_point(self, point):
        if self._pending_acquisition != "pair_run":
            return
        point_id, records, paths = point
        capture = self._pair_thread
        if capture.stop.is_set() and not paths and self._pair_result:
            return  # the point Stop interrupted has no spectra; keep the last pair shown
        self._show_pair_point(capture, point_id, records, paths)
        if len(paths) == 2:
            elapsed = max(1e-9, time.perf_counter() - self._continuous_started_at)
            unit = "pair" if point_id == 1 else "pairs"
            self._rate_lbl.setText(f"{point_id} {unit} · {point_id / elapsed:.1f} pairs/s")

    def _show_pair_point(self, capture, point_id, records, paths):
        self._pair_result_point = point_id
        self._pair_result = (capture.backend, records, paths, capture.manifest_path)
        self._pair_display.show_result(*self._pair_result)
        self._refresh_comparison()

    @Slot()
    def _on_pair_finished(self):
        capture = self._pair_thread
        self._pair_thread = None
        self._pending_acquisition = None
        self._abort_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        stopped = capture.stop.is_set()
        # A point interrupted by Stop has no spectra: keep the last pair on
        # screen instead of replacing it with an empty plot.
        interrupted = stopped and capture.continuous and bool(self._pair_result) and not capture.paths
        if not interrupted and (not capture.continuous or self._pair_result_point != capture.point_id
                                or not self._pair_result):
            self._show_pair_point(capture, capture.point_id, capture.records, capture.paths)
        if capture.continuous:
            pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
            if callable(pause):
                pause("spectrum", False)
        errors = [
            f"{PAIR_LABELS[key]}: {record['error']}" for key, record in capture.records.items()
            if record.get("error")
        ]
        if capture.capture_error:
            errors.append(capture.capture_error)
        if stopped:
            # Stopping on request is the expected outcome, not a failure.
            errors = [error for error in errors if "Paired spectrum acquisition stopped." not in error]
        if capture.save_error:
            errors.append(f"Save failed: {capture.save_error}")
        saved = len(capture.paths)
        if capture.save_error:
            status = "Pair save failed"
        elif capture.continuous:
            recovery = any(record.get("recovery_required") for record in capture.records.values())
            status = "Paired run stopped" if capture.stop.is_set() and not recovery else "Paired run failed"
            unit = "pair" if capture.complete_points == 1 else "pairs"
            status += f" · {capture.complete_points} complete {unit} saved"
            if saved == 1:
                status += " · final point partially saved"
        elif saved == 2:
            status = "Both spectra saved"
        elif saved == 1:
            status = "Partial result · one spectrum saved"
        else:
            status = "Pair stopped" if capture.stop.is_set() else "Pair did not return spectra"
        self._status_lbl.setText(status)
        if errors:
            details = "\n".join(errors)
            self._status_lbl.setToolTip(details)
            self._error_details.setPlainText(details)
            self._error_panel.show()
        self._refresh_action_controls()
        capture.deleteLater()

    @Slot()
    def _on_acquire_2d(self):
        self._apply_settings_then("2d")

    @Slot()
    def _on_apply(self):
        if self._pair_controls.andor_backend:
            self._apply_pair_centers()
            return
        self._apply_settings_then(None)

    @property
    def references(self) -> list[dict]:
        """Reference records in display order (arrays remain unmodified)."""
        return list(self._references)

    @staticmethod
    def _setup_key(snapshot):
        """Use frozen setup identity; shared Andor SDK backends need the camera role."""
        snapshot = snapshot or {}
        if snapshot.get("setup_key"):
            return str(snapshot["setup_key"])
        identity = snapshot.get("instrument_identity", snapshot.get("identity", {})) or {}
        backend = str(identity.get("backend", ""))
        if backend == "andor_sdk2":
            return "andor_" + str(identity.get("camera_role", "unknown"))
        return backend.removeprefix("mock_") or None

    def _current_setup_key(self):
        identity = getattr(self._ctrl, "identity", {}) or {}
        return self._setup_key({"instrument_identity": identity}) or str(getattr(self._ctrl, "backend", "lightfield"))

    def _reference_in_scope(self, ref):
        # Dual mode lists both detectors of the active pair; refs of any other
        # detector stay hidden. The Target combo only affects imports/fit.
        if self._pair_controls.andor_backend:
            return self._reference_backend(ref) in ("lightfield", self._pair_controls.andor_backend)
        return self._single_reference_in_scope(ref)

    def _reference_in_target(self, ref):
        """Target-detector-only scope (axis/fit semantics tied to the Target plot)."""
        backend = self._pair_reference_backend()
        if backend:
            return self._reference_backend(ref) == backend
        return self._single_reference_in_scope(ref)

    def _reference_source_text(self, ref):
        if self._pair_controls.andor_backend:
            source = self._reference_backend(ref)
            return PAIR_LABELS.get(source, source or "Imported / unassigned")
        source = ref.get("setup_key") or ref.get("reference_backend")
        labels = {**PAIR_LABELS, "lightfield": "LightField / PIXIS", "winspec_ingaas": "WinSpec InGaAs"}
        return labels.get(source, source or "Imported / unassigned")

    @staticmethod
    def _reference_backend(ref):
        return ref.get("reference_backend") or ref.get("setup_key")

    def _single_reference_in_scope(self, ref):
        return (self._comparison_mode.currentText() == "Compare"
                or self._active_setup_key is None
                or self._reference_backend(ref) in (None, self._active_setup_key))

    def _reference_display_visible(self, ref):
        return bool(ref["visible"] and self._single_reference_in_scope(ref))

    def _update_reference_visibility(self, ref):
        self._spec_plot.set_reference_visible(ref["id"], self._reference_display_visible(ref))
        if self._pair_display is not None:
            for backend, plot in self._pair_display.plots(self._pair_controls.andor_backend):
                plot.set_reference_visible(ref["id"], ref["visible"] and self._reference_backend(ref) == backend)
            if self._pair_display.showing_overlay:
                self._pair_display.overlay_plot.set_reference_visible(
                    ref["id"], ref["visible"] and self._reference_backend(ref) in
                    ("lightfield", self._pair_controls.andor_backend))

    def _refresh_comparison(self, *_args):
        compare = self._comparison_mode.currentText() == "Compare"
        calibrated = self._spec_plot.axis_unit == "nm"
        self._hide_gaps_chk.setEnabled(compare and calibrated)
        self._spec_plot.set_comparison(compare, self._hide_gaps_chk.isChecked() and calibrated)
        self._hide_gaps_chk.setVisible(compare)
        self._comparison_mode.setToolTip(
            "Select spectra below; only matching axis units are shown" if compare
            else "References follow the current setup")
        visibility_changed = False
        for index, ref in enumerate(self._references):
            self._update_reference_visibility(ref)
            item = self._reference_list.item(index)
            hidden = not self._reference_in_scope(ref)
            source_label = ref.get("_row_source")
            if source_label is not None:
                source_label.setText(self._reference_source_text(ref))
            visibility_changed |= item.isHidden() != hidden
            item.setHidden(hidden)
            if item.isHidden() and item is self._reference_list.currentItem():
                self._reference_list.setCurrentRow(-1)
        self._refresh_reference_actions()
        plot = self._pair_reference_plot()
        self._pair_fit_btn.setEnabled(plot is not None and plot._fit_visible_btn.isEnabled())
        self._refresh_pair_keep()
        if visibility_changed:
            self.referencePresentationChanged.emit("")

    def _remember_display_data(self):
        if self._last_data_kind == "spectrum_1d":
            self._spectrum_data = (self._last_wavelength, self._last_data, self._last_acquisition_snapshot)
        elif self._last_data_kind == "frame_2d":
            self._frame_data = (self._last_data, self._last_acquisition_snapshot)

    def _switch_display_setup(self, key):
        if key == self._active_setup_key:
            return
        # A first connection may follow an externally pushed preview. Retain it.
        if self._active_setup_key is None:
            self._active_setup_key = key
            self._refresh_comparison()
            return
        self._setup_views[self._active_setup_key] = {
            "spectrum": self._spectrum_data, "frame": self._frame_data,
            "last": (self._last_data_kind, self._last_wavelength, self._last_data, self._last_acquisition_snapshot),
            "plot": self._spec_plot.capture_view(),
            "tab": self._pair_previous_tab if self._pair_controls.andor_backend else self._tabs.currentIndex(),
            "frame_view": self._frame_plot._view.getView().getState(),
        }
        self._active_setup_key = key
        state = self._setup_views.get(key, {})
        self._spectrum_data, self._frame_data = state.get("spectrum"), state.get("frame")
        self._last_data_kind, self._last_wavelength, self._last_data, self._last_acquisition_snapshot = state.get("last", (None, None, None, None))
        # Applied settings from a previous setup must never label a new frame.
        self._pending_acquisition_snapshot = self._acquisition_settings_snapshot = None
        self._spec_plot.update_spectrum([], [])
        if self._spectrum_data:
            wl, counts, snapshot = self._spectrum_data
            self._set_spectrum_axis(snapshot)
            self._spec_plot.update_spectrum(wl, self._normalized_counts(counts))
        else:
            self._set_spectrum_axis({"instrument_identity": getattr(self._ctrl, "identity", {}) or {}})
        if self._frame_data:
            self._frame_plot.update_frame(self._frame_data[0])
            self._frame_plot._view.getView().setState(state["frame_view"])
        else:
            self._frame_plot.clear_frame()
        self._restore_single_view_tab(state.get("tab", 0))
        self._save_btn.setEnabled(not self._pair_controls.andor_backend and self._last_data is not None)
        self._source_label.setToolTip("")
        if self._last_data is None:
            self._source_label.setText("No acquisition for this setup yet")
        else:
            self._update_source_label()
        self._refresh_comparison()
        self._spec_plot.restore_view(state.get("plot"))

    def set_metadata_context(self, context: Optional[dict]) -> None:
        """Attach sidebar/sample context supplied by the owning window."""
        self._metadata_context = dict(context or {})

    def set_sidebar_snapshot_provider(self, provider) -> None:
        """Set the owning instrument sidebar's frame-time readback provider."""
        self._sidebar_snapshot_provider = provider if callable(provider) else None

    def _owner_window(self):
        try:
            return self.window()
        except RuntimeError:
            # A few integrations construct a lightweight instance with
            # ``__new__`` for direct save tests; it has no Qt base state.
            return None

    def _available_metadata_context(self) -> dict:
        context = dict(getattr(self, "_metadata_context", {}) or {})
        provider = getattr(self, "_sidebar_snapshot_provider", None)
        if callable(provider):
            try:
                context["sidebar_readbacks"] = provider()
            except Exception as exc:
                context["sidebar_readbacks"] = {
                    "available": False, "reason": f"Sidebar readback snapshot failed: {exc}"
                }
        host = self._owner_window()
        # A configured provider already captures the sidebar controls and
        # callback caches at frame time.  Avoid invoking MainWindow's broad
        # session capture here, which may mutate session persistence state.
        if callable(provider):
            context.setdefault("sample_id", str(getattr(cfg.session, "sample_id", "") or "") or None)
            return context
        capture = getattr(host, "_capture_session", None)
        if callable(capture):
            try:
                session = capture()
                if isinstance(session, dict):
                    context.setdefault("session", session)
                    context.setdefault("sidebar", session.get("panels", {}))
                    context.setdefault("sample_id", session.get("sample_id"))
            except Exception as exc:
                context.setdefault("sidebar", {"available": False, "reason": f"Sidebar snapshot failed: {exc}"})
        return context

    def _instrument_controllers(self) -> dict:
        controllers = {"lightfield": self._ctrl}
        host = self._owner_window()
        for role, attribute in (("smu", "_smu"), ("rotation", "_rot"),
                                ("stage", "_stg"), ("imaging_stage", "_imaging_stg"),
                                ("power_meter", "_pm"), ("magnet", "_magnet"),
                                ("magnet_2100", "_magnet2100")):
            candidate = getattr(host, attribute, None) if host is not None else None
            if candidate is not None:
                controllers[role] = candidate
        return controllers

    def _capture_frame_provenance(self) -> dict:
        identity = copy.deepcopy(getattr(self._ctrl, "identity", {}) or {})
        try:
            power_factor = power_correction_factor()
        except Exception as exc:
            power_factor = {"available": False, "reason": f"Power correction unavailable: {exc}"}
        try:
            inventory = instrument_inventory(**self._instrument_controllers())
        except Exception as exc:
            inventory = [{"available": False, "reason": f"Instrument inventory unavailable: {exc}"}]
        return {
            "instrument_identity": identity,
            "setup_key": self._current_setup_key(),
            "power_correction_factor": copy.deepcopy(power_factor),
            "instrument_inventory": copy.deepcopy(inventory),
        }

    def _on_add_spectrum(self) -> None:
        if self._pair_controls.andor_backend:
            for backend in self._pair_keep_backends():
                record = self._pair_record(backend)
                _, _, files, manifest = self._pair_result
                settings = {
                    **(record.get("settings") or {}),
                    "setup_key": backend, "sample_id": self._reference_sample_id,
                    "completed_utc": record.get("finished_at"),
                    "instrument_identity": {"backend": backend, "axis_unit": record.get("axis_unit", "nm")},
                    "paired_manifest": str(manifest) if manifest else None,
                    "paired_source": str(files[backend]) if backend in files else None,
                    "paired_point_id": self._pair_result_point,
                }
                settings["accumulations"] = settings.get("frames")
                self.add_reference(record["wavelengths"], record["counts"], settings_snapshot=settings)
            return
        # A running acquisition owns the controller.  Capture the most recent
        # completed frame immediately and leave the run's next request alone.
        if self._continuous_mode is not None:
            if (self._continuous_frames > 0 and self._last_data_kind == "spectrum_1d"
                    and self._last_data is not None):
                self.add_reference(
                    self._last_wavelength, self._last_data,
                    settings_snapshot=self._last_acquisition_snapshot,
                )
            else:
                self._status_lbl.setText("No completed live spectrum to add")
            return
        if self._connected and self._pending_acquisition is None:
            self._add_pending = True
            self._apply_settings_then("add_1d")

    def _pair_record(self, backend):
        if self._pair_result is None or self._pair_result[0] != self._pair_controls.andor_backend:
            return {}
        return self._pair_result[1].get(backend, {})

    def _pair_keep_backends(self):
        """Detectors of the latest pair result that have a keepable spectrum."""
        andor = self._pair_controls.andor_backend
        if not andor:
            return []
        return [backend for backend in ("lightfield", andor)
                if self._pair_record(backend).get("wavelengths") is not None
                and self._pair_record(backend).get("counts") is not None]

    def _refresh_pair_keep(self):
        if self._pair_controls.andor_backend:
            self._add_spectrum_btn.setEnabled((not self.paired_acquisition_pending
                                              or self._pending_acquisition == "pair_run")
                                             and bool(self._pair_keep_backends()))

    def _on_normalize_references(self, enabled: bool) -> None:
        self._normalize_references = bool(enabled)
        self._spec_plot.set_normalized(enabled)
        self._refresh_reference_curves()
        if self._spectrum_data is not None:
            self._spec_plot.update_spectrum(self._spectrum_data[0], self._normalized_counts(self._spectrum_data[1]))

    def _display_live_counts(self) -> np.ndarray:
        return self._normalized_counts(self._last_data)

    def _normalized_counts(self, counts) -> np.ndarray:
        counts = np.asarray(counts, dtype=float)
        if not getattr(self, "_normalize_references", False):
            return counts
        peak = float(np.nanmax(np.abs(counts))) if counts.size else 0.0
        return counts / peak if peak > 0 else counts

    def _set_spectrum_axis(self, snapshot):
        identity = (snapshot or {}).get('instrument_identity', {})
        self._calibration_status.setText('Displayed wavelength axis: ' +
            ('pixels — zero order' if identity.get('spectrograph_mode') == 'zero_order' else
             'pixels — not calibrated' if identity.get('axis_unit') == 'pixel' else 'nm'))
        self._spec_plot.set_axis_unit(identity.get('axis_unit', 'nm'),
            reverse_pixels=(identity.get('backend') == 'winspec_ingaas'
                            and self._reverse_winspec_pixels.isChecked()))
        self._refresh_comparison()

    def _on_reverse_winspec_pixels(self, checked):
        cfg.lf6.winspec_reverse_pixel_display = bool(checked)
        cfg.save()
        snapshot = self._last_acquisition_snapshot
        if self._last_data is None and self._references:
            snapshot = self._references[-1]['settings_snapshot']
        self._set_spectrum_axis(snapshot)

    def _spectrum_output_root(self) -> Path:
        return Path(getattr(cfg.filename, "base_out", "" ) or Path.cwd()).expanduser().resolve()

    def _change_save_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Choose spectrum save folder", str(self._spectrum_output_root())
        )
        if folder:
            cfg.filename.base_out = str(Path(folder).expanduser().resolve())
            self._save_root_lbl.setText(str(self._spectrum_output_root()))

    def _open_save_root(self) -> None:
        folder = self._spectrum_output_root()
        folder.mkdir(parents=True, exist_ok=True)
        try:
            import os
            os.startfile(str(folder))
        except (AttributeError, OSError):
            pass

    def _load_spectra_dialog(self) -> None:
        folder = sample_spectrum_folder(self._spectrum_output_root(), self._reference_sample_id)
        # New samples may not have spectra yet. Start in their existing sample
        # folder, then the output root, rather than Qt's unrelated last location.
        while not folder.is_dir() and folder != folder.parent:
            folder = folder.parent
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Load spectra", str(folder), "CSV files (*.csv);;All files (*)"
        )
        if paths:
            try:
                loaded = self.load_spectra(paths)
                message = f"Loaded {len(loaded)} reference spectra"
                plot = self._pair_reference_plot() or self._spec_plot
                hidden = sum(ref["axis_unit"] != plot.axis_unit for ref in loaded)
                if hidden:
                    message += f". Hidden due to a different axis unit: {hidden}."
                self._status_lbl.setText(message)
            except Exception as exc:
                self._status_lbl.setText(f"Load failed: {str(exc)[:80]}")

    def _on_reference_item_changed(self, item: QListWidgetItem) -> None:
        reference_id = item.data(Qt.ItemDataRole.UserRole)
        ref = self._reference_by_id(reference_id)
        if ref is None:
            return
        edited_name = item.text().strip()
        if edited_name and edited_name != ref["name"]:
            self.rename_reference(reference_id, edited_name)
        ref["visible"] = bool(item.data(Qt.ItemDataRole.UserRole + 1))
        self._update_reference_visibility(ref)
        row_checkbox = ref.get("_row_checkbox")
        if row_checkbox is not None and row_checkbox.isChecked() != ref["visible"]:
            row_checkbox.setChecked(ref["visible"])

    def _set_reference_visible(self, reference_id: str, visible: bool) -> None:
        ref = self._reference_by_id(reference_id)
        if ref is None:
            return
        ref["visible"] = bool(visible)
        self._update_reference_visibility(ref)
        plot = self._pair_reference_plot()
        if plot is not None:
            self._pair_fit_btn.setEnabled(plot._fit_visible_btn.isEnabled())
        item = next((self._reference_list.item(index) for index in range(self._reference_list.count())
                     if self._reference_list.item(index).data(Qt.ItemDataRole.UserRole) == str(reference_id)), None)
        if item is not None:
            item.setData(Qt.ItemDataRole.UserRole + 1, bool(visible))

    def _set_all_references_visible(self, visible: bool) -> None:
        visibility, paired_visibility = {}, {}
        with QSignalBlocker(self._reference_list):
            for index, ref in enumerate(self._references):
                if self._reference_in_scope(ref):
                    ref["visible"] = bool(visible)
                    visibility[ref["id"]] = self._reference_display_visible(ref)
                    paired_visibility[ref["id"]] = bool(visible)
                    with QSignalBlocker(ref["_row_checkbox"]):
                        ref["_row_checkbox"].setChecked(bool(visible))
                    self._reference_list.item(index).setData(Qt.ItemDataRole.UserRole + 1, bool(visible))
        self._spec_plot.set_references_visible(visibility)
        plot = self._pair_reference_plot()
        if plot is not None:
            # Both detectors are in scope: route each ref to its own plot/overlay.
            for ref in self._references:
                if ref["id"] in paired_visibility:
                    self._update_reference_visibility(ref)
            self._pair_fit_btn.setEnabled(plot._fit_visible_btn.isEnabled())
        quick = getattr(self, "_quick_reference_list", None)
        if quick is not None:
            quick.model.refresh()

    def _selected_reference(self) -> Optional[dict]:
        item = self._reference_list.currentItem()
        ref = self._reference_by_id(item.data(Qt.ItemDataRole.UserRole)) if item and not item.isHidden() else None
        return ref if ref is not None and self._reference_in_scope(ref) else None

    def _reference_by_id(self, reference_id: object) -> Optional[dict]:
        return next((ref for ref in self._references if ref["id"] == str(reference_id)), None)

    def _rename_selected_reference(self) -> None:
        ref = self._selected_reference()
        if ref is not None and ref.get("_row_name") is not None:
            ref["_row_name"].setFocus()
            ref["_row_name"].selectAll()

    def _color_selected_reference(self) -> None:
        ref = self._selected_reference()
        if ref is None:
            return
        color = QColorDialog.getColor(QColor(ref["color"]), self, "Reference color")
        if color.isValid():
            self.set_reference_color(ref["id"], color.name())

    def _remove_selected_reference(self) -> None:
        ref = self._selected_reference()
        if ref is not None:
            self.remove_reference(ref["id"])

    def _show_selected_reference_details(self) -> None:
        ref = self._selected_reference()
        if ref is not None:
            self._status_lbl.setToolTip(json.dumps(self.reference_details(ref["id"]), default=str, indent=2))
            self._status_lbl.setText(f"{ref['name']} details available in tooltip")

    def _retry_selected_reference(self) -> None:
        ref = self._selected_reference()
        if ref is not None:
            self.retry_reference_save(ref["id"])

    def _refresh_reference_item(self, ref: dict) -> None:
        for index in range(self._reference_list.count()):
            item = self._reference_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == ref["id"]:
                # The visible row is a custom widget; keeping DisplayRole
                # empty avoids a second text label behind the row controls.
                item.setText("")
                item.setData(Qt.ItemDataRole.UserRole + 2, ref["name"])
                item.setData(Qt.ItemDataRole.UserRole + 1, bool(ref["visible"]))
                state = "saved" if ref["saved"] else "unsaved"
                item.setToolTip(f'{state}: ' + str(ref.get("save_error") or ref.get("path") or ref.get("source") or ""))
                name_edit = ref.get("_row_name")
                if name_edit is not None and name_edit.text() != ref["name"]:
                    name_edit.setText(ref["name"])
                status_label = ref.get("_row_status")
                if status_label is not None:
                    status_label.setText("saved" if ref["saved"] else "unsaved")
                source_label = ref.get("_row_source")
                if source_label is not None:
                    source_label.setText(self._reference_source_text(ref))
                swatch = ref.get("_row_swatch")
                if swatch is not None:
                    swatch.setStyleSheet(f"background-color: {ref['color']}; border: 1px solid #777;")
                break
        self._refresh_reference_actions()
        self.referencePresentationChanged.emit(str(ref["id"]))

    def rename_reference(self, reference_id: str, name: str) -> bool:
        ref = self._reference_by_id(reference_id)
        value = str(name).strip()
        if ref is None or not value:
            return False
        if value == ref["name"]:
            return True
        if ref.get("saved") and ref.get("path"):
            try:
                save_reference_name(ref["path"], value)
            except (OSError, ValueError) as exc:
                self._refresh_reference_item(ref)
                self._status_lbl.setText(f"Reference rename could not be saved: {exc}")
                return False
        ref["name"] = value
        self._refresh_reference_item(ref)
        for other in self._references:
            if other is not ref and ref.get("path") and other.get("path") == ref["path"]:
                other["name"] = value
                self._refresh_reference_item(other)
        return True

    def set_reference_color(self, reference_id: str, color: str) -> bool:
        ref = self._reference_by_id(reference_id)
        if ref is None or not QColor(str(color)).isValid():
            return False
        ref["color"] = QColor(str(color)).name()
        self._render_reference(ref)
        self._refresh_reference_item(ref)
        return True

    def remove_reference(self, reference_id: str) -> bool:
        ref = self._reference_by_id(reference_id)
        if ref is None:
            return False
        self._references.remove(ref)
        self._spec_plot.remove_reference(reference_id)
        if self._pair_display is not None:
            for _, plot in self._pair_display.plots(self._pair_controls.andor_backend):
                plot.remove_reference(reference_id)
            if self._pair_display.overlay_plot is not None:
                self._pair_display.overlay_plot.remove_reference(reference_id)
        for index in range(self._reference_list.count() - 1, -1, -1):
            item = self._reference_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == str(reference_id):
                self._reference_list.takeItem(index)
                break
        self._refresh_reference_actions()
        plot = self._pair_reference_plot()
        self._pair_fit_btn.setEnabled(plot is not None and plot._fit_visible_btn.isEnabled())
        return True

    def reference_details(self, reference_id: str) -> dict:
        ref = self._reference_by_id(reference_id)
        if ref is None:
            return {}
        return {
            "id": ref["id"], "name": ref["name"], "source": ref["source"],
            "path": ref.get("path"), "metadata_path": ref.get("metadata_path"),
            "saved": bool(ref["saved"]), "save_error": ref.get("save_error"),
            "points": int(np.asarray(ref["counts"]).size),
            "axis_unit": ref.get("axis_unit", "nm"),
            ("pixel_range" if ref.get("axis_unit") == "pixel" else "wavelength_range_nm"): [float(ref["wavelength"][0]), float(ref["wavelength"][-1])],
            "settings_snapshot": dict(ref.get("settings_snapshot") or {}),
            "metadata": dict(ref.get("metadata") or {}),
        }

    @Slot(bool)
    def _toggle_andor_controls(self, expanded: bool) -> None:
        self._andor_toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        # Quick parks the source button under a hidden widget. isHidden()
        # still tracks whether the active backend exposes its disclosure.
        self._andor_controls.setVisible(expanded and not self._andor_toggle.isHidden())

    def _refresh_andor_disclosure(self):
        identity = getattr(self._ctrl, "identity", {}) or {}
        visible = (self._connected and not self._pair_controls.andor_backend
                   and identity.get("backend") == "andor_sdk2")
        self._andor_toggle.setVisible(visible)
        self._andor_controls.setVisible(visible and self._andor_toggle.isChecked())

    @Slot(str)
    def _on_andor_status_text(self, message: str) -> None:
        if self._continuous_mode is None and self._pending_acquisition is None:
            self._status_lbl.setText(message)

    def _apply_settings_then(self, acquisition: Optional[str]) -> None:
        if self._ctrl is None or not self._connected:
            return
        if acquisition:
            from ui.sensor_readout_preflight import ensure_sensor_readout
            mode = '2d' if acquisition in {'2d', 'run_2d'} else 'auto'
            if not ensure_sensor_readout(self, self._ctrl, mode=mode):
                self._continuous_mode = None
                self._add_pending = False
                self._stop_btn.setEnabled(False)
                self._andor_controls.set_controls_locked(False)
                return
            intent = getattr(self._ctrl, 'sensor_readout_intents', {}).get('lightfield', {})
            if intent.get('mode') == 'full_sensor' and mode == 'auto':
                acquisition = 'run_2d' if acquisition == 'run_1d' else '2d'
        if acquisition and not self._calibration_capture_pending:
            from ui.detector_wavelength_advice import confirm_detector_wavelength
            if not confirm_detector_wavelength(self, getattr(self._ctrl, 'identity', {}), [self._center.value()]):
                self._continuous_mode = None
                self._add_pending = False
                self._stop_btn.setEnabled(False)
                self._andor_controls.set_controls_locked(False)
                return
        self._pending_acquisition = acquisition
        if not self._sensor_mode_hint.isHidden():
            sensor = "Full sensor" if acquisition in {"2d", "run_2d"} else "Bin All / confirmed Custom Region"
            if acquisition is not None:
                self._sensor_mode_hint.setText(f"LightField: {sensor} will be set and verified before acquisition.")
        # Freeze the request at dispatch time.  The controls remain editable
        # while the asynchronous controller applies settings; reading them in
        # the completion callback can otherwise attribute a later UI edit to
        # the spectrum that was acquired with the old request.
        requested_at = datetime.now(timezone.utc).isoformat()
        self._pending_acquisition_snapshot = {
            "sample_id": str(getattr(cfg.session, "sample_id", "") or ""),
            "instrument_identity": copy.deepcopy(getattr(self._ctrl, "identity", {}) or {}),
            "sensor_readout_intents": copy.deepcopy(getattr(self._ctrl, "sensor_readout_intents", {})),
            "center_nm": float(self._center.value()),
            "exposure_ms": float(self._exposure.value()),
            "accumulations": int(self._accumulations.value()),
            "requested_epoch_s": time.time(),
            "requested_utc": requested_at,
            "requested": {
                "center_nm": float(self._center.value()),
                "exposure_ms": float(self._exposure.value()),
                "accumulations": int(self._accumulations.value()),
                "timestamp_utc": requested_at,
            },
        }
        optics = self._pending_optics_request()  # read before the controls lock
        if optics:
            # Optics finish first (status signal), then the settings apply
            # runs; both are queued on the same device worker. Request the
            # optics before locking the controls: that lock pauses the
            # temperature monitor, which the controller treats as a
            # measurement in progress and would refuse the optics change.
            identity = getattr(self._ctrl, "identity", {}) or {}
            method = getattr(self._ctrl, "apply_andor_controls" if identity.get("backend") == "andor_sdk2" else "lightfield_optics")
            self._settings_after_optics = (acquisition,)
            method(optics)
            self._set_action_controls_enabled(False)
            if self._settings_after_optics is not None:  # not refused synchronously
                self._status_lbl.setText("Applying spectrograph settings...")
            return
        self._set_action_controls_enabled(False)
        self._dispatch_settings(acquisition)

    def _dispatch_settings(self, acquisition: Optional[str]) -> None:
        self._status_lbl.setText("Applying settings…")
        settings = dict(
            exposure_ms=self._pending_acquisition_snapshot["exposure_ms"],
            center_nm=self._pending_acquisition_snapshot["center_nm"],
            accumulations=self._pending_acquisition_snapshot["accumulations"],
        )
        if acquisition == 'run_1d' and self._local_preview_stop is not None:
            self._ctrl.prepare_local_preview(stop_event=self._local_preview_stop, **settings)
        else:
            self._ctrl.apply_settings(**settings)

    @Slot()
    def _on_settings_applied(self) -> None:
        if self.paired_acquisition_pending:
            return
        if self._local_preview_cancelled_apply:
            self._local_preview_cancelled_apply = False
            self._on_spectrum_lock_changed(False)
            return
        stats = getattr(self._ctrl, "center_wavelength_write_stats", {}) or {}
        if stats.get("result") == "succeeded" and stats.get("readback") is not None:
            self._optics_readback.setText(f"Actual center: {_wavelength_energy_text(stats['readback'])} | Grating: Not available | Output port: Not available")
        pending = self._pending_acquisition
        self._pending_acquisition = None
        snapshot = dict(self._pending_acquisition_snapshot or {})
        applied_at = datetime.now(timezone.utc).isoformat()
        snapshot["applied_epoch_s"] = time.time()
        snapshot["applied_utc"] = applied_at
        snapshot["applied"] = {
            "center_nm": snapshot.get("center_nm"),
            "exposure_ms": snapshot.get("exposure_ms"),
            "accumulations": snapshot.get("accumulations"),
            "timestamp_utc": applied_at,
        }
        self._acquisition_settings_snapshot = snapshot
        self._pending_acquisition_snapshot = dict(snapshot)
        if pending in {"1d", "run_1d", "add_1d"}:
            if pending == "run_1d":
                self._continuous_mode = "1d"
            self._status_lbl.setText("Acquiring…")
            self._abort_btn.setEnabled(True)
            if pending == 'run_1d' and self._local_preview_stop is not None:
                self._acquire_next_continuous(self._local_preview_stop)
            else:
                self._ctrl.acquire_single()
        elif pending in {"2d", "run_2d"}:
            if pending == "run_2d":
                self._continuous_mode = "2d"
            self._status_lbl.setText("Acquiring 2D…")
            self._abort_btn.setEnabled(True)
            self._ctrl.acquire_2d()
        else:
            self._status_lbl.setText("Settings applied")
            self._set_action_controls_enabled(self._connected)

    @Slot(str)
    def _on_error(self, message: str) -> None:
        if self.paired_acquisition_pending:
            return
        self._calibration_capture_pending = False
        if self._wavelength_dialog is not None and self._wavelength_dialog.broad_dialog is not None:
            self._wavelength_dialog.broad_dialog.stop_collection(f'Collection stopped: {message}')
        self._pending_acquisition = None
        self._pending_acquisition_snapshot = None
        self._settings_after_optics = None
        local_preview_failed = self._local_preview_stop is not None
        self._end_local_preview()
        self._local_preview_cancelled_apply = self._local_preview_waiting = False
        self._continuous_mode = None
        self._add_pending = False
        full = str(message)
        if any(name in full for name in ("sensor mode", "FullSensor", "LineSensor")):
            self._sensor_mode_hint.setText("Sensor mode not verified — acquisition stopped. See error details.")
        if self._wavelength_dialog is not None and self._wavelength_dialog.isVisible():
            self._wavelength_dialog.result.setText(full)
            self._wavelength_dialog.steps.setCurrentIndex(2)
        if 'temperature interlock' in full:
            self._winspec_temperature_label.setText('InGaAs measurement BLOCKED — see error details')
        self._status_lbl.setText('Run 1D stopped — capture cache limit' if local_preview_failed
                                 and 'cache' in full.casefold() and 'limit reached' in full.casefold()
                                 else 'Error - see details above')
        set_style_role(self._status_lbl, 'text', tone='danger')
        self._status_lbl.setToolTip(full)
        self._error_details.setPlainText(full)
        self._error_panel.show()
        self._abort_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._andor_controls.set_controls_locked(False)
        self._set_action_controls_enabled(self._connected)

    @Slot()
    def _on_abort(self) -> None:
        if self._local_preview_stop is not None:
            self._stop_continuous()
            return
        if self._pending_acquisition == "pair_apply":
            self._pair_thread.stop.set()
            self._abort_btn.setEnabled(False)
            self._status_lbl.setText("Waiting for spectrograph settings to finish…")
            return
        if self.paired_acquisition_pending:
            self._request_pair_stop("Stopping paired acquisition…")
            return
        if getattr(self, '_sensor_preflight_pending', False):
            self._sensor_preflight_cancelled = True
        method = getattr(self._ctrl, "abort_acquisition", None)
        try:
            if callable(method) and method():
                self._finish_cancelled_acquisition()
                self._show_stop_result(getattr(self._ctrl, "acquisition_abort_error", None))
        except Exception as exc:
            self._status_lbl.setText(f"Stop not confirmed: {exc}")
        self._abort_btn.setEnabled(False)

    def _finish_cancelled_acquisition(self) -> None:
        self._settings_after_optics = None
        self._continuous_mode = None
        self._pending_acquisition = None
        self._pending_acquisition_snapshot = None
        self._add_pending = False
        self._calibration_capture_pending = False
        if self._wavelength_dialog is not None and self._wavelength_dialog.broad_dialog is not None:
            self._wavelength_dialog.broad_dialog.stop_collection('Collection stopped: acquisition cancelled')
        # Cancellation produces no frame/error callback. Finish calibration via
        # its existing signal, then release Spectrum ownership and controls.
        self._finish_one_shot()

    def _end_local_preview(self):
        stop_event = self._local_preview_stop
        self._local_preview_stop = None
        if stop_event is not None:
            self._ctrl.finish_local_preview(stop_event)

    def _on_spectrum_lock_changed(self, _locked):
        if (self._local_preview_waiting and not self._local_preview_cancelled_apply
                and not getattr(self._ctrl, 'local_preview_draining', False)):
            self._local_preview_waiting = False
            self._status_lbl.setText('Stopped')
            self._status_lbl.setToolTip('')
        self._refresh_action_controls()

    def _show_stop_result(self, diagnostic=None) -> None:
        if self._is_local_winusb() and not diagnostic:
            self._status_lbl.setText('Frame cancelled; waiting for native cleanup')
            self._status_lbl.setToolTip('Cancellation discards the frame. The helper completes its own STOP and USB cleanup; it is never forcibly terminated.')
            return
        self._status_lbl.setText(
            f"Acquisition cancelled; detector Stop not confirmed: {diagnostic}" if diagnostic else "Stopped")
        self._status_lbl.setToolTip(str(diagnostic or ""))

    def _start_continuous(self, mode: str) -> None:
        backend = self._pair_controls.andor_backend
        if backend:
            if mode == "1d":
                self._acquire_pair(backend, continuous=True)
            return
        if not self._connected or self._continuous_mode is not None:
            return
        if self._is_local_winusb():
            if mode != '1d' or not self._run_1d_btn.isEnabled() or not getattr(self._ctrl, 'local_preview_supported', False):
                return
            from threading import Event
            self._local_preview_stop = Event()
        if mode == "2d" and not self._supports_2d:
            return
        self._continuous_mode = mode
        self._continuous_frames = 0
        self._continuous_started_at = time.perf_counter()
        self._rate_lbl.setText("0 frames · 0.0 fps")
        self._stop_btn.setEnabled(True)
        self._andor_controls.set_controls_locked(True)
        self._apply_settings_then(f"run_{mode}")
        if self._continuous_mode is None:
            self._end_local_preview()

    @Slot()
    def _stop_continuous(self) -> None:
        if self._pending_acquisition == "pair_run":
            self._request_pair_stop("Stopping paired run…")
            return
        if getattr(self, '_sensor_preflight_pending', False):
            self._sensor_preflight_cancelled = True
        was_running = self._continuous_mode is not None
        local_preview = self._local_preview_stop is not None
        if local_preview:
            self._local_preview_cancelled_apply = self._pending_acquisition == 'run_1d'
            self._end_local_preview()
            self._local_preview_waiting = bool(self._local_preview_cancelled_apply
                                               or getattr(self._ctrl, 'local_preview_draining', False))
        self._continuous_mode = None
        self._pending_acquisition = None
        method = getattr(self._ctrl, "abort_acquisition", None)
        diagnostic = None
        try:
            if was_running and callable(method):
                method()
                diagnostic = getattr(self._ctrl, "acquisition_abort_error", None)
        except Exception as exc:
            diagnostic = str(exc)
        self._finish_cancelled_acquisition()
        if local_preview and not self._local_preview_waiting and not diagnostic:
            self._status_lbl.setText('Stopped')
            self._status_lbl.setToolTip('')
        elif was_running:
            self._show_stop_result(diagnostic)
        else:
            self._status_lbl.setText("Ready")

    def _request_pair_stop(self, message):
        self._pair_thread.stop.set()
        self._stop_btn.setEnabled(False)
        self._abort_btn.setEnabled(False)
        self._status_lbl.setText(message)

    def _queue_next_continuous(self, completed_mode: str) -> None:
        if self._continuous_mode != completed_mode or not self._connected:
            self._finish_one_shot()
            return
        self._continuous_frames += 1
        elapsed = max(1e-9, time.perf_counter() - self._continuous_started_at)
        self._rate_lbl.setText(
            f"{self._continuous_frames} frames · "
            f"{self._continuous_frames / elapsed:.1f} fps"
        )
        self._status_lbl.setText(
            f"Running {'2D' if completed_mode == '2d' else '1D'}…"
        )
        if self._local_preview_stop is not None:
            stop_event = self._local_preview_stop
            QTimer.singleShot(0, self, lambda: self._acquire_next_continuous(stop_event))
        else:
            QTimer.singleShot(0, self._acquire_next_continuous)

    @Slot()
    def _acquire_next_continuous(self, stop_event=None) -> None:
        if stop_event is not None:
            if self._continuous_mode == '1d' and self._local_preview_stop is stop_event and not stop_event.is_set():
                self._pending_acquisition_snapshot = {**(self._acquisition_settings_snapshot or {}),
                    'preview_frame': self._continuous_frames + 1,
                    'preview_frame_requested_utc': datetime.now(timezone.utc).isoformat()}
                self._ctrl.acquire_local_preview_frame(stop_event)
            return
        if self._continuous_mode == "1d":
            if self._local_preview_stop is not None:
                return
            self._ctrl.acquire_single()
        elif self._continuous_mode == "2d":
            self._ctrl.acquire_2d()

    def _finish_one_shot(self) -> None:
        self._abort_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._andor_controls.set_controls_locked(False)
        self._set_action_controls_enabled(self._connected)

    def _set_action_controls_enabled(self, enabled: bool) -> None:
        self._action_controls_requested = bool(enabled)
        pause = getattr(self._ctrl, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("spectrum", self._connected and not enabled)
        self._refresh_action_controls()

    def _is_local_winusb(self) -> bool:
        return (getattr(self._ctrl, 'identity', {}) or {}).get('acquisition_backend') == 'winusb_local'

    def _refresh_action_controls(self) -> None:
        # External locks affect presentation without claiming Spectrum ownership
        # or emitting the lock signal again. Keep our own acquisition state.
        blocked = bool(getattr(self._ctrl, 'spectrum_actions_blocked', False))
        busy = self.paired_acquisition_pending
        paired = self._pair_controls.andor_backend
        switching_locked = (not self._pair_controls.isHidden()
                            and bool(getattr(self._ctrl, "switching_locked", False)))
        self._pair_controls.set_editing_enabled(not busy and not blocked and not switching_locked
                                               and (not self._connected or self._action_controls_requested))
        pair_ready = False
        if paired:
            missing = {"lightfield", paired}.difference(getattr(self._ctrl, "connected_backends", ()))
            if not callable(getattr(self._ctrl, "acquire_station_pair", None)):
                detail = "Dual detector capture is unavailable."
            elif missing:
                devices = " and ".join(PAIR_LABELS[key] for key in ("lightfield", paired) if key in missing)
                detail = f"Connect {devices} in Instruments before acquiring."
            else:
                pair_ready = True
                detail = ""
            self._pair_controls.set_pair_status(detail)
        pair_apply = bool(
            paired and self._connected and self._action_controls_requested and not (busy or blocked or switching_locked)
            and {"lightfield", paired}.issubset(getattr(self._ctrl, "connected_backends", ()))
            and callable(getattr(self._ctrl, "apply_station_pair_centers", None)))
        enabled = self._connected and self._action_controls_requested and not (
            blocked or paired or busy or self._local_preview_waiting)
        local_winusb = self._is_local_winusb()
        variable_local = local_winusb and bool((getattr(self._ctrl, 'identity', {}) or {}).get('max_accumulations'))
        identity = getattr(self._ctrl, 'identity', {}) or {}
        winspec = identity.get('backend') == 'winspec_ingaas' and (
            not local_winusb or identity.get('supports_wavelength_calibration', False))
        self._wavelength_calibration_btn.setEnabled(bool(enabled and winspec))
        self._use_winspec_nm.setEnabled(bool(enabled and winspec))
        if self._wavelength_dialog is not None:
            self._wavelength_dialog.set_detector_identity(identity if self._connected else {})
            self._wavelength_dialog.setEnabled(not local_winusb or winspec)
            self._wavelength_dialog.capture_button.setEnabled(bool(enabled and winspec))
            for editor in getattr(self._wavelength_dialog, 'capture_editors', []):
                editor.setEnabled(bool(enabled and winspec))
        # In paired mode Apply writes both spectrograph centers; exposure and
        # frames are part of the pair recipes and are applied at capture.
        self._apply_btn.setEnabled(bool(enabled or pair_apply))
        pair_enabled = pair_ready and self._action_controls_requested and not (busy or blocked or switching_locked)
        self._acquire_btn.setEnabled(enabled or pair_enabled)
        self._acquire_2d_btn.setEnabled(enabled and self._supports_2d)
        local_run_available = bool(getattr(self._ctrl, 'local_preview_supported', False))
        self._run_1d_btn.setEnabled((enabled and (not local_winusb or local_run_available)) or pair_enabled)
        if local_winusb:
            self._run_1d_btn.setToolTip(
                'Preview one verified spectrum at a time. Stop to keep the last displayed frame. '
                'Unsaved native evidence is retained and acquisition pauses at the cache limit.' if local_run_available
                else 'This Local WinUSB runtime supports single captures only.')
        else:
            self._run_1d_btn.setToolTip('')
        self._run_2d_btn.setEnabled(enabled and self._supports_2d)
        self._center.setEnabled(enabled)
        self._energy.setEnabled(enabled and self._center.value() > 0)
        self._enable_optics()
        self._exposure.setEnabled(enabled and (not local_winusb or variable_local))
        self._accumulations.setEnabled(enabled and (not local_winusb or variable_local))
        # During Run, Add only copies the latest completed 1D frame. Keep it
        # available while the next capture owns the device; hardware actions
        # above still follow the controller lock.
        live_spectrum_available = (
            self._connected and self._continuous_mode == "1d"
            and self._continuous_frames > 0
            and self._last_data_kind == "spectrum_1d" and self._last_data is not None
        )
        self._add_spectrum_btn.setEnabled(enabled or live_spectrum_available)
        self._refresh_pair_keep()

    @Slot(list)
    def _on_lf6_connected(self, _experiments):
        from ui.local_exposure import ExposureEditor
        from utils.local_exposure import local_exposure

        local = self._is_local_winusb()
        identity = getattr(self._ctrl, 'identity', {}) or {}
        backend = str(getattr(self._ctrl, 'backend', 'lightfield'))
        profile = 'winspec_ingaas@winusb_local' if local else backend
        if self._display_backend and self._display_backend != profile:
            self._backend_profiles[self._display_backend] = self._capture_device_controls()
        changed = self._display_backend != profile
        self._display_backend = profile
        if not hasattr(self, '_local_exposure_editor'):
            self._local_exposure_editor = ExposureEditor(self._exposure, follow=False, local_default=100.)
        self._local_exposure_editor.select(identity if local else None)
        if local:
            if not hasattr(self, '_normal_accumulation_editor'):
                self._normal_accumulation_editor = (self._accumulations.minimum(), self._accumulations.maximum(),
                                                    self._accumulations.value())
            with QSignalBlocker(self._accumulations):
                self._accumulations.setRange(1, identity.get('max_accumulations') or 1)
                if changed:
                    self._accumulations.setValue(1)
        elif hasattr(self, '_normal_accumulation_editor'):
            minimum, maximum, value = self._normal_accumulation_editor
            with QSignalBlocker(self._accumulations):
                self._accumulations.setRange(minimum, maximum)
                self._accumulations.setValue(value)
            del self._normal_accumulation_editor
        self._switch_display_setup(self._current_setup_key())
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') == 'winspec_ingaas':
            self._use_winspec_nm.setChecked(any(
                r.get('kind') in ('physical_grating_model', 'sp500i_physical_grating_model') and
                r.get('context', {}).get('profile') == cfg.lf6.effective_optical_profile
                for r in cfg.lf6.winspec_wavelength_calibrations))
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') != 'winspec_ingaas' and self._wavelength_dialog is not None:
            if not self._wavelength_dialog.embedded:
                self._wavelength_dialog.hide()
        self._on_optics_status({})
        self._connected = True
        self._update_device_status()
        identity = getattr(self._ctrl, "identity", {}) or {}
        self._supports_2d = not (
            str(identity.get("backend", "")) in {"andor_sdk2", "winspec_ingaas"}
            and str(identity.get("camera_role", "")) == "ingaas"
        )
        is_lightfield = str(identity.get("backend", "")) in {"lightfield", "mock_lightfield"}
        self._sensor_mode_hint.setVisible(is_lightfield)
        self._sensor_mode_hint.setText(
            "LightField: 1D keeps Full Sensor or uses Bin All · 2D → Full sensor. Custom Regions require confirmation."
            if is_lightfield else "")
        self._acquire_2d_btn.setToolTip(
            "The connected InGaAs detector is a one-dimensional 512-pixel array."
            if not self._supports_2d
            else "Acquire a two-dimensional detector frame."
        )
        self._set_action_controls_enabled(True)
        self._andor_controls.set_backend_identity(identity)
        state = self._backend_profiles.get(profile)
        if changed and isinstance(state, dict):
            if local and not local_exposure(identity).accepts(state.get('exposure_ms')):
                state = {**state, 'exposure_ms': self._exposure.value()}
            self.restore_session_state(state)
        if local:
            device = identity.get('device_instance')
            local_records = False
            for record in cfg.lf6.winspec_wavelength_calibrations:
                context = record.get('context') if isinstance(record, dict) else None
                detector = context.get('detector') if isinstance(context, dict) else None
                if (device and isinstance(detector, dict) and detector.get('acquisition_backend') == 'winusb_local'
                        and detector.get('device_instance') == device):
                    local_records = True
                    break
            self._use_winspec_nm.setChecked(local_records)
            self._frames_label.setText('Local WinUSB accumulations:')
            spec = local_exposure(identity)
            self._frame_help.setText(
                f"{spec.minimum_ms:g}–{spec.maximum_ms:g} ms in {spec.step_ms:g} ms steps, "
                f"1–{identity['max_accumulations']} exposures averaged. A matching detector calibration supplies wavelengths. Uncalibrated spectra use pixels 1–512."
                if identity.get('max_accumulations') else
                'Experimental: 100 ms per frame. A matching detector calibration supplies wavelengths. Uncalibrated spectra use pixels 1–512.')
            from app.devices.winusb_ingaas import LOCAL_TEMPERATURE_NOTICE
            self._winspec_temperature_label.setText(LOCAL_TEMPERATURE_NOTICE)
        if identity.get('backend') == 'winspec_ingaas' and not self._is_local_winusb():
            self._winspec_temperature_label.setText('InGaAs interlock: requires fresh temperature and (Locked or <= -100 C); checked at acquisition')
        self._refresh_andor_disclosure()
        self._compact_frame_label()
        self._status_lbl.setText("Ready")
        set_style_role(self._status_lbl, '')
        if identity.get("backend") in {"lightfield", "winspec_ingaas"}:
            QTimer.singleShot(0, self, self._refresh_optics_when_unlocked)

    def _refresh_optics_when_unlocked(self, attempts=0):
        """Read-only optics refresh after connect: wait for the controller's connection lock instead of erroring."""
        refresh = getattr(self._ctrl, "lightfield_optics", None)
        if not callable(refresh) or not self._connected:
            return
        if getattr(self._ctrl, "switching_locked", False):
            if attempts < 100:  # about 10 s; the lock normally clears as soon as the connection completes
                QTimer.singleShot(100, self, lambda: self._refresh_optics_when_unlocked(attempts + 1))
            return
        refresh()

    @Slot()
    def _on_lf6_disconnected(self):
        self._end_local_preview()
        self._local_preview_cancelled_apply = self._local_preview_waiting = False
        self._calibration_previous_nm = None
        self._calibration_capture_pending = False
        self._use_winspec_nm.setChecked(False)
        self._latest_winspec_frame = None
        self._winspec_frame_context = None
        if self._wavelength_dialog is not None:
            if self._wavelength_dialog.broad_dialog is not None:
                self._wavelength_dialog.broad_dialog.stop_collection()
            if not self._wavelength_dialog.embedded:
                self._wavelength_dialog.hide()
            self._wavelength_dialog.frame = None
            self._wavelength_dialog.invalidate()
        self._connected = False
        self._sensor_mode_hint.hide()
        self._sensor_mode_hint.clear()
        self._refresh_temperature_visibility()
        self._device_status.setText("Acquisition device: disconnected")
        set_style_role(self._device_status, 'text', tone='muted')
        self._device_status.setToolTip("")
        self._single_detector_name.setText("Current detector")
        self._single_detector_name.setToolTip("")
        if not self.paired_acquisition_pending:
            self._pending_acquisition = None
        self._continuous_mode = None
        self._add_pending = False
        self._supports_2d = True
        if not self.paired_acquisition_pending:
            self._abort_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._andor_controls.set_backend_identity({})
        self._refresh_andor_disclosure()
        self._set_action_controls_enabled(False)
        self._status_lbl.setText("Disconnected")
        set_style_role(self._status_lbl, '')

    @Slot(object, object)
    def _on_spectrum_ready(self, wl: np.ndarray, cts: np.ndarray):
        if np.ndim(cts) == 2 and np.shape(cts)[0] > 1:
            self._on_frame_ready(cts, wl)
            return
        self._last_acquisition_snapshot = copy.deepcopy(
            dict(
            self._pending_acquisition_snapshot or self._acquisition_settings_snapshot or {}
            )
        )
        self._pending_acquisition_snapshot = None
        self._last_acquisition_snapshot["actual_readback"] = self._capture_readbacks()
        provenance = self._capture_frame_provenance()
        provenance["instrument_identity"] = self._last_acquisition_snapshot.get("instrument_identity", provenance["instrument_identity"])
        provenance["setup_key"] = self._setup_key(self._last_acquisition_snapshot) or provenance["setup_key"]
        self._last_acquisition_snapshot.update(provenance)
        frame_time = datetime.now(timezone.utc)
        self._last_acquisition_snapshot["completed_utc"] = frame_time.isoformat()
        self._last_acquisition_snapshot["metadata_context"] = copy.deepcopy(
            self._available_metadata_context()
        )
        self._last_acquisition_snapshot.setdefault("sample_id", str(getattr(cfg.session, "sample_id", "") or ""))
        self._last_acquisition_snapshot["save_root"] = str(self._spectrum_output_root())
        if self._last_acquisition_snapshot.get('instrument_identity', {}).get('backend') == 'winspec_ingaas':
            native = getattr(self, '_winspec_native_capture', None)
            temperature = getattr(self, '_winspec_temperature_verification', None)
            if native is not None:
                self._last_acquisition_snapshot['native_capture'] = copy.deepcopy(native)
                self._last_acquisition_snapshot['temperature_verification'] = copy.deepcopy(temperature)
            self._winspec_native_capture = self._winspec_temperature_verification = None
            self._last_acquisition_snapshot['intensity_processing'] = copy.deepcopy(getattr(self, '_winspec_intensity_processing', None))
            self._last_acquisition_snapshot['raw_accumulated_counts'] = copy.deepcopy(getattr(self, '_winspec_raw_accumulated_counts', None))
            self._last_acquisition_snapshot['start_acceleration'] = copy.deepcopy(getattr(self, '_winspec_start_acceleration', None))
            self._last_acquisition_snapshot['capture_timing'] = copy.deepcopy(getattr(self, '_winspec_capture_timing', None))
            self._winspec_start_acceleration = self._winspec_capture_timing = None
            if self._winspec_temperature_guard is not None:
                self._last_acquisition_snapshot['temperature_guard'] = self._winspec_temperature_guard
                self._winspec_temperature_label.setText(
                    f"InGaAs last exposure: temperature check passed · maximum {self._winspec_temperature_guard.get('maximum_c')} °C · Locked or <= -100 C required")
            self._winspec_temperature_guard = None
            frame = {'counts': np.asarray(cts, dtype=float).tolist(), 'context': self._winspec_frame_context,
                     'captured_utc': frame_time.isoformat(), 'winspec_datatype':self._winspec_frame_datatype,
                     'exposure_ms':self._last_acquisition_snapshot.get('exposure_ms'),
                     'temperature_guard':copy.deepcopy(self._last_acquisition_snapshot.get('temperature_guard'))}
            identity = self._last_acquisition_snapshot['instrument_identity']
            if identity.get('acquisition_backend') == 'winusb_local':
                if (native and native.get('acquisition_backend') == 'winusb_local'
                        and self._error_details.toPlainText().startswith('Spectrometer acquire failed: Capture cache limit reached')):
                    if self._status_lbl.toolTip() == self._error_details.toPlainText():
                        self._status_lbl.setToolTip('')
                    self._error_details.clear()
                    self._error_panel.hide()
                    set_style_role(self._status_lbl, '')
                from utils.local_exposure import local_exposure
                spec = local_exposure(identity)
                frame.update(acquisition_backend='winusb_local',
                             exposure_range_ms=[spec.minimum_ms, spec.maximum_ms],
                             exposure_step_ms=spec.step_ms, exposure_decimals=spec.decimals,
                             temperature_verification=copy.deepcopy(temperature))
            self._winspec_frame_context = None  # Never reuse another frame's optics readback.
            frame['intensity_processing'] = self._last_acquisition_snapshot['intensity_processing']
            frame['raw_accumulated_counts'] = self._last_acquisition_snapshot['raw_accumulated_counts']
            self._winspec_intensity_processing = self._winspec_raw_accumulated_counts = None
            self._latest_winspec_frame = copy.deepcopy(frame)
            requested_calibration = self._calibration_capture_pending
            self._calibration_capture_pending = False
            if self._wavelength_dialog is not None and (requested_calibration or
                    (self._local_preview_stop is None and self._wavelength_dialog.isVisible())):
                self._wavelength_dialog.set_frame(frame)
                try:
                    self._wavelength_dialog.save_raw_frame()
                    if requested_calibration and self._wavelength_dialog.broad_dialog is not None:
                        self._wavelength_dialog.broad_dialog.frame_collected(frame)
                except Exception as exc:
                    if self._wavelength_dialog.broad_dialog is not None:
                        self._wavelength_dialog.broad_dialog.stop_collection(f'Save failed: {exc}')
                    self._wavelength_dialog.result.setText(f'Raw capture could not be saved: {exc}')
            wl, cts = self._apply_winspec_calibration(frame, wl, cts)
        if self._sync_frame_axis(self._last_acquisition_snapshot):
            if self._last_acquisition_snapshot['instrument_identity'].get('backend') != 'winspec_ingaas':
                wl = np.arange(np.asarray(cts).size, dtype=float)
        self._last_data_kind = "spectrum_1d"
        self._last_wavelength = np.array(wl, dtype=float, copy=True)
        self._last_data = np.array(cts, dtype=float, copy=True)
        self._remember_display_data()
        self._set_spectrum_axis(self._last_acquisition_snapshot)
        self._update_source_label()
        self._save_btn.setEnabled(True)
        self._spec_plot.update_spectrum(self._last_wavelength, self._display_live_counts())
        self._tabs.setCurrentIndex(0)
        self._status_lbl.setText("Ready")
        if self._add_pending:
            self._add_pending = False
            self.add_reference(self._last_wavelength, self._last_data,
                               settings_snapshot=self._last_acquisition_snapshot)
        self._queue_next_continuous("1d")
        self._refresh_action_controls()

    @Slot(object)
    def _on_frame_ready(self, img: np.ndarray, wavelength=None):
        self._last_acquisition_snapshot = copy.deepcopy(dict(
            self._pending_acquisition_snapshot or self._acquisition_settings_snapshot or {}
        ))
        self._last_acquisition_snapshot.setdefault("instrument_identity", copy.deepcopy(getattr(self._ctrl, "identity", {}) or {}))
        self._last_acquisition_snapshot.setdefault("setup_key", self._setup_key(self._last_acquisition_snapshot) or self._current_setup_key())
        axis = self._last_acquisition_snapshot.pop("lightfield_frame_axis", wavelength)
        if self._sync_frame_axis(self._last_acquisition_snapshot) and axis is not None:
            axis = np.arange(np.shape(img)[1], dtype=float)
        self._last_acquisition_snapshot.setdefault("sample_id", str(getattr(cfg.session, "sample_id", "") or ""))
        self._last_acquisition_snapshot["completed_utc"] = datetime.now(timezone.utc).isoformat()
        self._update_source_label()
        self._pending_acquisition_snapshot = None
        self._last_data_kind = "frame_2d"
        self._last_wavelength = None if axis is None else np.array(axis, dtype=float, copy=True)
        self._last_data = np.array(img, dtype=float, copy=True)
        self._remember_display_data()
        self._save_btn.setEnabled(True)
        self._frame_plot.update_frame(self._last_data)
        self._tabs.setCurrentIndex(1)
        self._status_lbl.setText("Ready")
        if self._add_pending:
            self._add_pending = False
            try:
                output = self._auto_save_path({"settings_snapshot": self._last_acquisition_snapshot,
                                               "sample_id": self._last_acquisition_snapshot.get("sample_id")})
                self.save_current(output)
                self._status_lbl.setText(f"Saved full frame: {output.name}")
                self._status_lbl.setToolTip(str(output))
            except Exception as exc:
                self._status_lbl.setText(f"Frame save failed: {str(exc)[:80]}")
        if self._continuous_mode == "1d":
            self._continuous_mode = "2d"
        self._queue_next_continuous("2d")

    # ── direct update (called by sweep loop without going through controller) ─

    @staticmethod
    def _sync_frame_axis(snapshot):
        center = snapshot.get("center_nm")
        identity = dict(snapshot.get("instrument_identity") or {})
        if center == 0:
            identity.update(axis_unit="pixel", spectrograph_mode="zero_order", calibration_status="zero_order")
            snapshot["instrument_identity"] = identity
            return True
        if center is not None and center > 0 and identity.get("spectrograph_mode") == "zero_order":
            # The request may freeze identity before hardware leaves zero order.
            identity["spectrograph_mode"] = "wavelength"
            if identity.get("backend") != "winspec_ingaas":
                identity["axis_unit"] = "nm"
            if identity.get("calibration_status") == "zero_order":
                identity.pop("calibration_status")
            snapshot["instrument_identity"] = identity
        return False

    def create_calibration_page(self):
        from ui.wavelength_calibration_dialog import WavelengthCalibrationDialog
        if self._wavelength_dialog is None:
            page = WavelengthCalibrationDialog()
            page.setWindowFlags(Qt.WindowType.Widget)
            page.embedded = True
            self.attach_calibration_page(page)
        return self._wavelength_dialog

    def attach_calibration_page(self, page) -> None:
        """Rebind the existing calibration editor without discarding its work."""
        self._calibration_connections.clear()
        self._wavelength_dialog = page
        page.set_detector_identity((getattr(self._ctrl, 'identity', {}) or {}) if self._connected else {})
        for signal, slot in (
            (page.capture_requested, self._capture_calibration_lamp),
            (page.broad_capture_requested, self._capture_broad_center),
            (page.broad_settings_requested, self._capture_broad_settings),
            (page.automatic_started, self._automatic_calibration_started),
            (page.automatic_finished, self._automatic_calibration_finished),
            (page.grating_requested, self._calibration_switch_grating),
            (page.calibration_saved, self._save_winspec_calibration),
        ):
            self._calibration_connections.connect(signal, slot)
        page.gratings_provider = self._calibration_gratings
        page.exposure_provider = self._exposure.value
        page.save_callback = self._save_winspec_calibration
        if page.broad_dialog is not None:
            page.broad_dialog.save_callback = self._save_winspec_calibration
        if page.embedded:
            for control in (self._use_winspec_nm, self._reverse_winspec_pixels):
                page.display_settings_layout.addWidget(control); control.show()
            if not hasattr(page, 'capture_editors'):
                page.capture_editors = []
                for label, source in [('Center (nm)', self._center), ('Exposure (ms)', self._exposure), ('Frames to combine', self._accumulations)]:
                    row = QHBoxLayout(); row.addWidget(QLabel(label))
                    editor = type(source)()
                    page.capture_editors.append(editor)
                    row.addWidget(editor); page.capture_settings_layout.addLayout(row)
            for editor, source in zip(page.capture_editors, (self._center, self._exposure, self._accumulations)):
                with QSignalBlocker(editor):
                    editor.setRange(source.minimum(), source.maximum())
                    if isinstance(editor, QDoubleSpinBox): editor.setDecimals(source.decimals())
                    editor.setValue(source.value())
                self._calibration_connections.connect(editor.valueChanged, source.setValue)
                self._calibration_connections.connect(source.valueChanged, editor.setValue)
        page.setEnabled(not self._is_local_winusb() or bool(
            (getattr(self._ctrl, 'identity', {}) or {}).get('supports_wavelength_calibration')))
        page.capture_button.setEnabled(self._wavelength_calibration_btn.isEnabled())
        for editor in getattr(page, 'capture_editors', []):
            editor.setEnabled(self._wavelength_calibration_btn.isEnabled())

    def detach_calibration_page(self):
        page, self._wavelength_dialog = self._wavelength_dialog, None
        self._calibration_connections.clear()
        if page is not None:
            page.set_detector_identity({})
            if page.embedded:
                for control in (self._use_winspec_nm, self._reverse_winspec_pixels):
                    page.display_settings_layout.removeWidget(control)
                    control.setParent(self)
                    control.hide()
            page.gratings_provider = lambda: []
            page.exposure_provider = lambda: 0
            page.save_callback = lambda _record: False
            if page.broad_dialog is not None:
                page.broad_dialog.save_callback = page.save_callback
        return page

    def _automatic_calibration_started(self):
        if self._block_local_calibration():
            return
        self._calibration_previous_nm = self._use_winspec_nm.isChecked()
        self._calibration_previous_capture = (self._exposure.value(), self._accumulations.value())
        self._accumulations.setValue(1)

    def _automatic_calibration_finished(self, success):
        previous = getattr(self, "_calibration_previous_capture", None)
        if previous is not None and (not self._is_local_winusb() or
                (getattr(self._ctrl, 'identity', {}) or {}).get('supports_wavelength_calibration')):
            self._exposure.setValue(previous[0]); self._accumulations.setValue(previous[1])
        self._calibration_previous_capture = None
        if self._calibration_previous_nm is not None:
            self._use_winspec_nm.setChecked(bool(success or self._calibration_previous_nm))
        self._calibration_previous_nm = None

    def _calibration_gratings(self):
        return [item['index'] for item in getattr(self,'_optics_snapshot',{}).get('grating_infos',[]) if item.get('index') is not None]

    def _calibration_switch_grating(self, grating):
        if self._block_local_calibration():
            return
        dialog=self._wavelength_dialog.broad_dialog
        if (getattr(self._ctrl,'identity',{}) or {}).get('backend')!='winspec_ingaas':
            dialog.stop_collection('Select connected WinSpec first');return
        self._calibration_grating_pending=str(grating)
        self._ctrl.lightfield_optics({'grating':str(grating)})

    def _calibration_grating_ready(self, grating, attempts=0):
        dialog=self._wavelength_dialog.broad_dialog
        if not dialog.batch_active or dialog.batch_expected!=str(grating):return
        if getattr(self._ctrl,'switching_locked',False):
            if attempts>=100:
                dialog.stop_collection('Spectrograph did not become idle');return
            QTimer.singleShot(50,lambda:self._calibration_grating_ready(grating,attempts+1));return
        dialog.grating_ready(grating)

    def _capture_broad_settings(self, center, exposure):
        if self._block_local_calibration():
            return
        if self._is_local_winusb():
            from utils.local_exposure import local_exposure
            if not local_exposure(self._ctrl.identity).accepts(exposure):
                self._wavelength_dialog.broad_dialog.stop_collection(
                    'The requested calibration exposure is outside the local detector recipe.')
                return
        self._exposure.setValue(exposure)
        self._capture_broad_center(center)

    def _open_wavelength_calibration(self):
        if self._block_local_calibration():
            return
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') != 'winspec_ingaas':
            return
        from ui.wavelength_calibration_dialog import WavelengthCalibrationDialog
        if self._wavelength_dialog is None:
            self.attach_calibration_page(WavelengthCalibrationDialog(self))
        if self._latest_winspec_frame is not None:
            self._wavelength_dialog.set_frame(self._latest_winspec_frame)
        self._wavelength_dialog.show(); self._wavelength_dialog.raise_()

    def _capture_broad_center(self, center):
        if self._block_local_calibration():
            return
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') != 'winspec_ingaas' or not self._acquire_btn.isEnabled():
            self._wavelength_dialog.result.setText('Select idle WinSpec first; no center change was sent.')
            if self._wavelength_dialog.broad_dialog is not None:
                self._wavelength_dialog.broad_dialog.stop_collection('Collection stopped: select idle WinSpec first')
            return
        self._center.setValue(float(center))
        self._capture_calibration_lamp()

    def _capture_calibration_lamp(self):
        if self._block_local_calibration():
            return
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') != 'winspec_ingaas' or not self._acquire_btn.isEnabled():
            self._wavelength_dialog.result.setText('Select idle WinSpec first; PIXIS will not be acquired by this action.')
            return
        self._use_winspec_nm.setChecked(False)
        self._calibration_capture_pending = True
        self._on_acquire()

    def _block_local_calibration(self):
        if not self._is_local_winusb() or (getattr(self._ctrl, 'identity', {}) or {}).get(
                'supports_wavelength_calibration'):
            return False
        if self._wavelength_dialog is not None:
            message = 'Wavelength calibration is unavailable without a bound local InGaAs detector.'
            self._wavelength_dialog.result.setText(message)
            broad = self._wavelength_dialog.broad_dialog
            if broad is not None and (broad.batch_active or broad.sweep_active):
                broad.stop_collection(message)
        return True

    def _save_winspec_calibration(self, record):
        if self._block_local_calibration():
            return False
        previous = copy.deepcopy(cfg.lf6.winspec_wavelength_calibrations)
        try:
            cfg.lf6.winspec_wavelength_calibrations = previous + [copy.deepcopy(record)]
            cfg.save()
            self._use_winspec_nm.setChecked(True)
            from ui.wavelength_calibration_dialog import grating_model_details
            message = grating_model_details(record) or 'Saved wavelength calibration. The next matching spectrum uses nm within the fitted interval.'
            self._wavelength_dialog.result.setText(message)
            if self._wavelength_dialog.broad_dialog is not None:
                self._wavelength_dialog.broad_dialog.result.setText('Saved WinSpec calibration. Acquire a matching frame to use it; uncovered intervals stay pixels.')
            return True
        except Exception as exc:
            cfg.lf6.winspec_wavelength_calibrations = previous
            self._wavelength_dialog.result.setText(f'Save failed: {exc}')
            return False

    def _apply_winspec_calibration(self, frame, wl, cts):
        from app.wavelength_calibration import resolve_calibration
        self._last_acquisition_snapshot['raw_detector'] = copy.deepcopy(frame)
        identity = self._last_acquisition_snapshot['instrument_identity']
        identity.update(axis_unit='pixel', calibration_status='uncalibrated')
        if self._last_acquisition_snapshot.get('center_nm') == 0:
            return wl, cts
        if self._use_winspec_nm.isChecked():
            # One resolver for every consumer: a physical model gives nm at any reachable center.
            resolved = resolve_calibration(cfg.lf6.winspec_wavelength_calibrations, frame['context'])
            if resolved is not None:
                record, axis, mask = resolved
                identity.update(axis_unit='nm', calibration_status=record.get('kind', 'fixed_position_calibration'))
                self._last_acquisition_snapshot['wavelength_calibration'] = copy.deepcopy(record)
                return axis, np.asarray(cts)[mask]
        return wl, cts

    def push_spectrum(self, wl: np.ndarray, cts: np.ndarray,
                      settings_snapshot: Optional[dict] = None) -> None:
        """Update 1D plot directly (e.g. from a sweep step callback)."""
        self._last_data_kind = "spectrum_1d"
        self._last_wavelength = np.array(wl, dtype=float, copy=True)
        self._last_data = np.array(cts, dtype=float, copy=True)
        self._last_acquisition_snapshot = dict(settings_snapshot or {
            "available": False, "source": "external_push",
            "instrument_identity": {"axis_unit": "nm"},
        })
        self._remember_display_data()
        self._set_spectrum_axis(self._last_acquisition_snapshot)
        self._spec_plot.update_spectrum(self._last_wavelength, self._display_live_counts())
        self._update_source_label()
        self._save_btn.setEnabled(True)

    def push_frame(self, img: np.ndarray,
                   settings_snapshot: Optional[dict] = None) -> None:
        """Update 2D plot directly."""
        frame = np.array(img, dtype=float, copy=True)
        self._frame_plot.update_frame(frame)
        self._last_data_kind = "frame_2d"
        self._last_wavelength = None
        self._last_data = frame
        self._last_acquisition_snapshot = dict(settings_snapshot or {
            "available": False, "source": "external_push",
        })
        self._remember_display_data()
        self._update_source_label()
        self._save_btn.setEnabled(True)

    def _display_counts(self, ref: dict) -> np.ndarray:
        counts = np.asarray(ref["counts"], dtype=float)
        if getattr(self, "_normalize_references", False):
            peak = float(np.nanmax(np.abs(counts))) if counts.size else 0.0
            if peak > 0:
                return counts / peak
        return counts

    def _add_reference_item(self, ref: dict) -> None:
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, ref["id"])
        # Visibility is represented by the row checkbox widget; the item
        # check state is retained as an internal model value for compatibility.
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        item.setData(Qt.ItemDataRole.UserRole + 1, bool(ref["visible"]))
        self._reference_list.addItem(item)
        row = QWidget()
        row.setMinimumHeight(28)
        row_layout = QGridLayout(row)
        row_layout.setContentsMargins(2, 0, 2, 0)
        row_layout.setSpacing(5)
        checkbox = QCheckBox()
        checkbox.setChecked(bool(ref["visible"]))
        checkbox.setToolTip("Show or hide this reference")
        checkbox.setAccessibleName("Show reference spectrum")
        checkbox.toggled.connect(lambda checked, reference_id=ref["id"]:
                                  self._set_reference_visible(reference_id, checked))
        swatch = QToolButton()
        swatch.setFixedSize(24, 24)
        swatch.setToolTip("Change reference color")
        swatch.setAccessibleName("Change reference color")
        swatch.clicked.connect(lambda _checked=False, reference_id=ref["id"]:
                               self._choose_reference_color(reference_id))
        name_edit = QLineEdit(ref["name"])
        name_edit.setMinimumWidth(60)
        name_edit.setAccessibleName("Reference name")
        name_edit.setFrame(False)
        name_edit.setPlaceholderText("Reference name")
        name_edit.editingFinished.connect(lambda reference_id=ref["id"], edit=name_edit:
                                          self.rename_reference(reference_id, edit.text()))
        status = QLabel()
        status.setMinimumWidth(52)
        row_layout.addWidget(checkbox, 0, 0)
        row_layout.addWidget(swatch, 0, 1)
        row_layout.addWidget(name_edit, 0, 2, 1, 2)
        row_layout.setColumnStretch(2, 1)
        source_label = QLabel()
        source_label.setToolTip("Recorded acquisition setup, or the detector selected when importing")
        row_layout.addWidget(source_label, 1, 0, 1, 3)
        ref["_row_source"] = source_label
        row_layout.addWidget(status, 1, 3)
        self._reference_list.setItemWidget(item, row)
        item.setSizeHint(row.sizeHint())
        ref["_row_checkbox"], ref["_row_swatch"] = checkbox, swatch
        ref["_row_name"], ref["_row_status"] = name_edit, status
        for control in (row, checkbox, swatch, name_edit, source_label, status):
            control.setProperty("spectrumReferenceId", ref["id"])
            control.installEventFilter(self)
        self._refresh_reference_item(ref)

    def _choose_reference_color(self, reference_id: str) -> None:
        ref = self._reference_by_id(reference_id)
        if ref is None:
            return
        color = QColorDialog.getColor(QColor(ref["color"]), self, "Reference color")
        if color.isValid():
            self.set_reference_color(reference_id, color.name())

    def add_reference(self, wavelength: np.ndarray, counts: np.ndarray,
                      *, name: Optional[str] = None, color: Optional[str] = None,
                      source: str = "acquired", path: Optional[str | Path] = None,
                      settings_snapshot: Optional[dict] = None,
                      metadata: Optional[dict] = None, auto_save: bool = True,
                      axis_unit: Optional[str] = None, reference_backend: Optional[str] = None) -> dict:
        wl = np.asarray(wavelength, dtype=float).copy()
        raw = np.asarray(counts, dtype=float).copy()
        if wl.ndim != 1 or raw.ndim != 1 or wl.size != raw.size or not wl.size:
            raise ValueError("Reference wavelength and intensity axes must be matching non-empty vectors")
        reference_id = f"reference-{time.time_ns()}"
        ordinal = len(self._references) + 1
        default_name = (
            Path(path).stem if path is not None else
            f"Reference {ordinal:02d} · {datetime.now().strftime('%H:%M:%S')}"
        )
        frozen_settings = (settings_snapshot if settings_snapshot is not None
                           else ({} if source == "loaded" else (self._last_acquisition_snapshot or {})))
        ref = {
            "id": reference_id,
            "name": str(name or default_name),
            "wavelength": wl,
            "counts": raw,
            "original_counts": raw.copy(),
            "color": str(color or self._reference_colors[(ordinal - 1) % len(self._reference_colors)]),
            "visible": True,
            "source": str(source),
            "path": str(Path(path).resolve()) if path is not None else None,
            "metadata": dict(metadata or (settings_snapshot or {}).get("metadata_context", {})),
            "settings_snapshot": copy.deepcopy(frozen_settings),
            "setup_key": self._setup_key(frozen_settings),
            "reference_backend": reference_backend,
            "axis_unit": axis_unit or frozen_settings.get("instrument_identity", {}).get("axis_unit", "nm"),
            "sample_id": str((settings_snapshot or {}).get("sample_id") or getattr(cfg.session, "sample_id", "") or ""),
            "save_root": str((settings_snapshot or {}).get("save_root") or self._spectrum_output_root()),
            "observed_readback": (dict(frozen_settings.get("actual_readback", {}))
                                   if isinstance(frozen_settings.get("actual_readback"), dict) else None),
            "saved": bool(source == "loaded" and path is not None and Path(path).exists()),
            "metadata_path": None,
            "save_error": None,
        }
        if self._reference_in_target(ref):
            plot = self._pair_reference_plot()
            if plot is not None and not plot._wl.size and not self._pair_display.showing_overlay:
                plot.set_axis_unit(ref["axis_unit"])
            elif plot is None and self._last_data is None:
                self._set_spectrum_axis({"instrument_identity": {"axis_unit": ref["axis_unit"]}})
        self._references.append(ref)
        self._render_reference(ref)
        self._add_reference_item(ref)
        self._refresh_comparison()
        if auto_save and source == "acquired":
            self._auto_save_reference(ref)
        self._refresh_reference_actions()
        return ref

    def _auto_save_path(self, ref: Optional[dict] = None) -> Path:
        root = Path(str((ref or {}).get("save_root") or self._spectrum_output_root())).expanduser().resolve()
        sample = str((ref or {}).get("sample_id") or getattr(cfg.session, "sample_id", "") or "").strip()
        sample = re.sub(r'[<>:"/\\|?*]+', "_", sample).strip(" .")
        snapshot = (ref or {}).get("settings_snapshot") or {}
        frame_timestamp = str(snapshot.get("completed_utc") or snapshot.get("frame_timestamp_utc") or "")
        try:
            frame_dt = datetime.fromisoformat(frame_timestamp.replace("Z", "+00:00"))
        except ValueError:
            frame_dt = datetime.now(timezone.utc)
        frame_dt = frame_dt.astimezone()
        folder = root / sample if sample else root
        folder = folder / "Spectrum" / frame_dt.strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        stamp = frame_dt.strftime("%Y%m%d_%H%M%S_%f")[:-3]
        stem = f"spectrum_{stamp}"
        candidate = folder / f"{stem}.csv"
        sequence = 1
        while (candidate.exists()
               or candidate.with_name(f"{candidate.stem}.experiment.metadata.json").exists()
               or candidate.with_name(f"{candidate.name}.experiment.metadata.json").exists()):
            candidate = folder / f"{stem}_{sequence:02d}.csv"
            sequence += 1
        return candidate

    def _auto_save_reference(self, ref: dict) -> bool:
        try:
            if ref.get("saved"):
                return True
            output = Path(ref["path"]) if ref.get("path") else self._auto_save_path(ref)
            # A metadata failure can occur after the CSV was written. Keep its
            # destination for retry instead of allocating another raw file.
            ref["path"] = str(output)
            metadata_path = self._save_spectrum_data(
                ref["wavelength"], ref["counts"], output,
                settings_snapshot=ref.get("settings_snapshot"),
                source=ref.get("source", "acquired"),
                reference_name=ref.get("name"),
                sample_id=ref.get("sample_id"),
                metadata_context=ref.get("metadata") or None,
                observed_readback=ref.get("observed_readback"),
            )
            ref["path"] = str(output)
            ref["metadata_path"] = str(metadata_path)
            ref["saved"] = True
            ref["save_error"] = None
            self._refresh_reference_item(ref)
            return True
        except Exception as exc:
            ref["saved"] = False
            ref["save_error"] = f"{type(exc).__name__}: {exc}"
            self._refresh_reference_item(ref)
            self._status_lbl.setText("Reference unsaved; use Retry save")
            return False

    def retry_reference_save(self, reference_id: str) -> bool:
        ref = self._reference_by_id(reference_id)
        return bool(ref is not None and self._auto_save_reference(ref))

    def load_spectra(self, paths: list[str | Path], *, normalize: Optional[bool] = None) -> list[dict]:
        target = self._pair_reference_backend()
        loaded = [self._load_reference(Path(path), reference_backend=target) for path in paths]
        if normalize is not None:
            self._normalize_references_chk.setChecked(bool(normalize))
        return loaded

    def _load_reference(self, path: Path, metadata_path=None, *, reference_backend=None) -> dict:
        path = path.expanduser().resolve()
        wavelengths, counts, axis_unit = self._read_spectrum_csv(path)
        metadata = self._load_adjacent_metadata(path, metadata_path)
        settings = metadata.get("experiment", {}).get("settings", {}).get("requested", {})
        snapshot = settings.get("acquisition_time_snapshot", {})
        if not isinstance(snapshot, dict):
            snapshot = {}
        ref = self.add_reference(
            wavelengths, counts, source="loaded", path=path,
            name=reference_name(path, settings.get("reference_name")),
            settings_snapshot=snapshot, axis_unit=axis_unit, metadata=metadata, auto_save=False,
            reference_backend=reference_backend,
        )
        ref["metadata_path"] = metadata.get("metadata_path")
        return ref

    @staticmethod
    def _read_spectrum_csv(path: Path) -> tuple[np.ndarray, np.ndarray, str]:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.reader(stream)
            raw_header = next(reader, None)
            if raw_header is None:
                raise ValueError(f"Empty spectrum file: {path.name}")
            header = [value.strip().lower() for value in raw_header]
            if set(header).intersection({"point_index", "y_pixel"}):
                raise ValueError(f"Matrix/sweep CSV is not a 1D spectrum: {path.name}")
            if {"run_id", "point_id", "backend"}.issubset(header):
                return SpectrumPanel._read_paired_spectrum_row(path, header, reader)
            wl_idx = next((index for index, value in enumerate(header)
                           if "wavelength" in value or value in {"wl", "x", "pixel"}), None)
            count_idx = next((index for index, value in enumerate(header)
                              if "intensity" in value or "count" in value or value in {"cts", "y"}), None)
            if wl_idx is None or count_idx is None:
                raise ValueError(f"CSV must contain wavelength and intensity columns: {path.name}")
            wavelengths, counts = [], []
            for row in reader:
                try:
                    wavelength, count = float(row[wl_idx]), float(row[count_idx])
                except (ValueError, IndexError):
                    continue
                wavelengths.append(wavelength)
                counts.append(count)
        if not wavelengths:
            raise ValueError(f"No wavelength/intensity rows found in {path.name}")
        return np.asarray(wavelengths), np.asarray(counts), ("pixel" if "pixel" in header else "nm")

    @staticmethod
    def _is_number(text) -> bool:
        try:
            float(text)
        except ValueError:
            return False
        return True

    @staticmethod
    def _paired_axis_unit(path: Path, backend: str) -> str:
        """Axis unit the pair journal recorded for this CSV (nm when unrecorded)."""
        unit = "nm"
        try:
            for journal in sorted(path.parent.glob("*_pairs.jsonl")):
                for line in journal.read_text(encoding="utf-8").splitlines():
                    try:
                        detector = (json.loads(line).get("detectors") or {}).get(backend) or {}
                    except (ValueError, AttributeError):
                        continue
                    if detector.get("file") == path.name and detector.get("axis_unit") in ("nm", "pixel"):
                        unit = detector["axis_unit"]
        except OSError:
            pass
        return unit

    @staticmethod
    def _read_paired_spectrum_row(path, header, reader):
        rows = (row for row in reader if row)
        row = next(rows, None)
        if row is None:
            raise ValueError(f"No spectrum found in {path.name}")
        if next(rows, None) is not None:
            raise ValueError(f"Multi-point paired sweep CSV needs a single spectrum to import: {path.name}")
        columns = [(index, *name.split("_", 1)) for index, name in enumerate(header)
                   if name.startswith(("nm_", "pixel_"))]
        if not columns:
            # PairedSpectrumFiles writes plain numeric axis headers after the
            # fixed/scalar columns; the axis unit lives in the pair journal.
            start = len(header)
            while start > 0 and SpectrumPanel._is_number(header[start - 1]):
                start -= 1
            unit = SpectrumPanel._paired_axis_unit(path, row[header.index("backend")] if "backend" in header else "")
            columns = [(index, unit, header[index]) for index in range(start, len(header))]
        units = {unit for _, unit, _ in columns}
        try:
            axis = np.asarray([float(position) for _, _, position in columns])
            counts = np.asarray([float(row[index]) for index, _, _ in columns])
            if len(units) != 1 or not np.isfinite(axis).all() or not np.isfinite(counts).all():
                raise ValueError("Invalid detector axis or intensity.")
        except (IndexError, ValueError) as exc:
            raise ValueError(f"Paired CSV contains invalid axis/count data: {path.name}") from exc
        return axis, counts, units.pop()

    @staticmethod
    def _load_adjacent_metadata(path: Path, metadata_path=None) -> dict:
        """Load a matching experiment sidecar when one records this CSV."""
        try:
            from app.experiment_metadata import ExperimentMetadataService
            def candidates():
                if metadata_path:
                    yield Path(metadata_path)
                yield path.with_suffix(".experiment.metadata.json")
                yield path.with_name(path.name + ".experiment.metadata.json")
                # Older exports used UUID sidecar names. Enumerate them only
                # after the direct association has failed.
                yield from sorted(path.parent.glob("*.experiment.metadata.json"),
                                  key=lambda candidate: candidate.stat().st_mtime_ns, reverse=True)
            seen = set()
            for sidecar in candidates():
                if sidecar in seen:
                    continue
                seen.add(sidecar)
                try:
                    payload = ExperimentMetadataService.load_metadata(sidecar)
                except (OSError, ValueError, TypeError):
                    continue
                files = payload.get("files", []) if isinstance(payload, dict) else []
                if any(Path(str(item.get("path", ""))).name == path.name for item in files if isinstance(item, dict)):
                    return {"metadata_path": str(sidecar), "experiment": payload}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        return {}

    def _refresh_reference_curves(self) -> None:
        for ref in self._references:
            self._render_reference(ref)

    def _render_reference(self, ref):
        reference_id, axis_unit = ref["id"], ref.get("axis_unit", "nm")
        self._spec_plot.set_reference(reference_id, ref["wavelength"], self._display_counts(ref),
                                      ref["color"], self._reference_display_visible(ref), axis_unit)
        if self._pair_display is not None:
            for backend, plot in self._pair_display.plots(self._pair_controls.andor_backend):
                if backend == self._reference_backend(ref):
                    plot.set_reference(reference_id, ref["wavelength"], ref["counts"],
                                       ref["color"], ref["visible"], axis_unit)
                else:
                    plot.remove_reference(reference_id)
            if self._pair_display.showing_overlay:
                overlay = self._pair_display.overlay_plot
                if self._reference_backend(ref) in ("lightfield", self._pair_controls.andor_backend):
                    overlay.set_reference(reference_id, ref["wavelength"], ref["counts"], ref["color"],
                                          ref["visible"], axis_unit)
                else:
                    overlay.remove_reference(reference_id)

    def _save_spectrum_data(self, wavelength: np.ndarray, counts: np.ndarray,
                            output: Path, *, settings_snapshot: Optional[dict],
                            source: str, reference_name: Optional[str] = None,
                            sample_id: Optional[str] = None,
                            metadata_context: Optional[dict] = None,
                            observed_readback: Optional[dict] = None) -> Path:
        output = Path(output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output_existed = output.exists()
        axis_identity = (settings_snapshot or {}).get("instrument_identity", getattr(self._ctrl, "identity", {}) or {})
        axis_unit = axis_identity.get("axis_unit", "nm")
        kind = "frame_2d" if np.ndim(counts) == 2 else "spectrum_1d"
        if kind == "frame_2d":
            from utils.bfp_io import save_csv_atomic, save_sensor_frame_csv
            save_csv_atomic(output, save_sensor_frame_csv, wavelength, counts)
        else:
            with output.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("pixel" if axis_unit == "pixel" else "wavelength_nm", "intensity_counts"))
                writer.writerows(zip(np.asarray(wavelength, dtype=float).tolist(),
                                     np.asarray(counts, dtype=float).tolist()))
        from app.experiment_integration import persist_output_snapshot
        snapshot = dict(settings_snapshot or {"available": False, "source": "unknown"})
        frozen_provenance = bool(settings_snapshot is not None and (
            "instrument_identity" in snapshot or "instrument_inventory" in snapshot
            or "power_correction_factor" in snapshot
        ))
        identity = (copy.deepcopy(snapshot.get("instrument_identity", {}))
                    if frozen_provenance else (getattr(self._ctrl, "identity", {}) or {}))
        device_id = str(identity.get("serial_number") or identity.get("model") or "spectrum")
        readback = (copy.deepcopy(observed_readback) if isinstance(observed_readback, dict)
                    else copy.deepcopy(snapshot.get("actual_readback", {
                        "available": False,
                        "reason": "No frame-time readback snapshot supplied",
                    })))
        power_factor = (copy.deepcopy(snapshot.get("power_correction_factor"))
                        if frozen_provenance else power_correction_factor())
        settings = {
            "display_kind": kind,
            "source": str(source),
            "reference_name": reference_name,
            "acquisition_time_snapshot": snapshot,
            "requested": snapshot.get("requested", snapshot),
            "applied": snapshot.get("applied", {"available": False, "reason": "No applied readback supplied"}),
            "observed": readback,
            "actual_readback": readback,
            "power_correction_factor": power_factor,
            "raw_detector": copy.deepcopy(snapshot.get('raw_detector')),
            "wavelength_calibration": copy.deepcopy(snapshot.get('wavelength_calibration')),
            "calibration": {("pixel_axis" if axis_unit == "pixel" else "wavelength_axis_nm"): np.asarray(wavelength, dtype=float).tolist(),
                            "axis_unit": axis_unit,
                            "source": "uncalibrated_detector_pixels" if axis_unit == "pixel" else "acquired_data_axis"},
        }
        controllers = self._instrument_controllers()
        inventory = (copy.deepcopy(snapshot.get("instrument_inventory", []))
                     if frozen_provenance else instrument_inventory(**controllers))
        settings["instrument_identity"] = identity
        settings["instrument_inventory"] = inventory
        effective_sample_id = (sample_id if sample_id is not None else
                               (snapshot.get("sample_id") if frozen_provenance else
                                str(getattr(cfg.session, "sample_id", "") or "")))
        context = (copy.deepcopy(snapshot.get("metadata_context", {}))
                   if frozen_provenance and metadata_context is None
                   else (self._available_metadata_context() if metadata_context is None
                         else dict(metadata_context)))
        context.update(dict(metadata_context or {}))
        context.setdefault("sample_id", str(effective_sample_id or "") or None)
        context.setdefault("sidebar", {"available": False, "reason": "No sidebar snapshot supplied"})
        metadata_path = persist_output_snapshot(
            output, experiment_type="spectrum_preview", device_id=device_id,
            settings=settings, instruments=inventory, context=context,
            sample_id=str(effective_sample_id or "") or None, kind=kind,
            summary={"shape": list(np.shape(counts)), "source": source},
            reuse_legacy=output_existed,
        )
        from app.devices.winusb_retention import acknowledge_saved_spectrum
        acknowledge_saved_spectrum(snapshot, output, metadata_path)
        return metadata_path

    def _capture_readbacks(self) -> dict:
        controller = self._ctrl
        candidate = getattr(controller, "readback", None) if controller is not None else None
        if callable(candidate):
            try:
                candidate = candidate()
            except Exception as exc:
                return {"available": False, "reason": f"readback failed: {exc}"}
        if isinstance(candidate, dict):
            return {"available": True, "values": dict(candidate),
                    "timestamp_utc": datetime.now(timezone.utc).isoformat()}
        observed = getattr(self, "_observed_readbacks", {})
        if observed:
            return {"available": True, "values": {
                        source: dict(entry.get("value", {}))
                        for source, entry in observed.items()
                    }, "timestamps_utc": {
                        source: entry.get("timestamp_utc")
                        for source, entry in observed.items()
                    }, "source": "controller_signals"}
        return {"available": False, "reason": "Controller did not expose actual readback values"}

    def _cache_readback(self, source: str, value: object) -> None:
        """Keep the latest controller signal with its real arrival time."""
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict):
            value = value[1]
        if isinstance(value, dict):
            payload = dict(value)
        elif source == "detector_temperature":
            payload = {"temperature_c": value}
        else:
            payload = {"value": value}
        self._observed_readbacks[source] = {
            "value": payload,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
        if source == 'detector_temperature_snapshot' and (getattr(self._ctrl, 'identity', {}) or {}).get('backend') == 'winspec_ingaas':
            if self._is_local_winusb():
                from app.devices.winusb_ingaas import LOCAL_TEMPERATURE_NOTICE
                self._winspec_temperature_label.setText(LOCAL_TEMPERATURE_NOTICE)
                return
            self._winspec_temperature_label.setText(
                f"InGaAs idle readback: {payload.get('temperature_c', 'unavailable')} °C · "
                f"{payload.get('temperature_status', 'unknown')} · Locked or <= -100 C required (rechecked at acquisition)")

    def _save_current_dialog(self) -> None:
        if self._last_data is None:
            return
        frozen_snapshot = copy.deepcopy(self._last_acquisition_snapshot)
        frozen_data = np.asarray(self._last_data, dtype=float).copy()
        frozen_wavelength = (None if self._last_wavelength is None
                             else np.asarray(self._last_wavelength, dtype=float).copy())
        frozen_kind = self._last_data_kind
        path, _ = QFileDialog.getSaveFileName(self, "Save current acquisition", "", "CSV (*.csv)")
        if path:
            try:
                self.save_current(path, settings_snapshot=frozen_snapshot,
                                  data=frozen_data, wavelength=frozen_wavelength,
                                  data_kind=frozen_kind)
                self._status_lbl.setText("Saved current acquisition")
            except Exception as exc:
                self._status_lbl.setText(f"Save failed: {str(exc)[:80]}")

    def save_current(self, output_path: str | Path, *, settings_snapshot: Optional[dict] = None,
                     data: Optional[np.ndarray] = None,
                     wavelength: Optional[np.ndarray] = None,
                     data_kind: Optional[str] = None) -> Path:
        """Deliberately save the currently displayed data and sidecar."""
        last_data = self._last_data if data is None else np.asarray(data, dtype=float)
        last_wavelength = self._last_wavelength if wavelength is None and data is None else wavelength
        last_kind = self._last_data_kind if data_kind is None else data_kind
        if last_data is None or last_kind is None:
            raise RuntimeError("No acquired spectrum or frame is available")
        output = Path(output_path).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        if last_kind == "spectrum_1d" or last_wavelength is not None:
            if last_wavelength is None or last_wavelength.shape != (last_data.shape[-1],):
                raise ValueError("Spectrum wavelength and intensity axes do not match")
            self._save_spectrum_data(
                last_wavelength, last_data, output,
                settings_snapshot=(settings_snapshot if settings_snapshot is not None
                                   else self._last_acquisition_snapshot),
                source="current", reference_name=None,
            )
        else:
            output_existed = output.exists()
            np.savetxt(output, last_data, delimiter=",")
            # Uncalibrated images from other detectors retain their raw layout.
            from app.experiment_integration import persist_output_snapshot
            settings = {"display_kind": last_kind,
                        "acquisition_time_snapshot": (settings_snapshot if settings_snapshot is not None
                                                       else self._last_acquisition_snapshot),
                        "power_correction_factor": power_correction_factor(),
                        "calibration": {"wavelength_axis_nm": None,
                                        "source": "acquired_data_axis"}}
            identity = getattr(self._ctrl, "identity", {}) or {}
            device_id = str(identity.get("serial_number") or identity.get("model") or "spectrum")
            persist_output_snapshot(
                output, experiment_type="spectrum_preview", device_id=device_id,
                settings=settings,
                instruments=instrument_inventory(lightfield=self._ctrl),
                kind=last_kind, summary={"shape": list(last_data.shape)},
                reuse_legacy=output_existed,
            )
        return output
