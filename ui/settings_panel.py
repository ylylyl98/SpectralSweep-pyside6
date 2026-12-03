# ui/settings_panel.py
# ──────────────────────────────────────────────────────────────────────────────
# LF6 settings + output path + filename defaults panel.
#
# Responsibilities:
#   - Exposure, centre wavelength, accumulations  →  lf6_ctrl.apply_settings()
#   - BASE_OUT folder picker                       →  cfg.filename.base_out
#   - Filename defaults                            →  cfg.filename.temperature /
#                                                    cfg.filename.measurement_mode /
#                                                    cfg.filename.power_coefficient
#   - "Save config" button                         →  cfg.save()
#
# Rules:
#   - No instrument state stored here.
#   - importlib.reload() safe: lf6_ctrl injected, cfg is a module singleton.
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

from ui.style_roles import set_style_role

import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QPushButton,
    QDoubleSpinBox, QSpinBox, QLineEdit, QFileDialog, QFormLayout, QComboBox,
    QSizePolicy, QCheckBox, QScrollArea, QTabWidget,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.config import cfg
from ui.notification_settings import NotificationSettings
from ui.workflow_sections import compact_form_rows, inline_divider
from ui.signal_connections import SignalConnections
from ui.center_follow import _CenterFollower
from ui.local_exposure import ExposureEditor, local_detector_identity


class SettingsPanel(QWidget):
    """
    Injected dependency: lf6_ctrl (LF6Controller).
    Can be constructed with lf6_ctrl=None for layout preview.

    Usage:
        panel = SettingsPanel(lf6_ctrl=lf6)
    """

    notification_configured = Signal(str)
    mff101_paths_changed = Signal()

    def __init__(self, lf6_ctrl=None, parent: Optional[QWidget] = None, *, bind_controller=True):
        super().__init__(parent)
        self._ctrl = lf6_ctrl
        self._controller_connections = SignalConnections(self)
        self._controller_bound = False
        self._build()
        # Populate before connecting editing callbacks: staging a replacement
        # page must not clamp or otherwise change the shared configuration.
        self._load_from_cfg()
        self._wire()
        self._local_exposure = ExposureEditor(self._exposure, lf6_ctrl, follow=False)
        if bind_controller:
            self.bind_controller_signals()

    def bind_controller_signals(self):
        if self._controller_bound or self._ctrl is None:
            return
        connections = self._controller_connections
        try:
            connections.connect(self._ctrl.connected, lambda *_: self._update_exposure_device(True))
            connections.connect(self._ctrl.disconnected, lambda: self._update_exposure_device(False))
            connections.connect(self._ctrl.settings_applied, lambda: self._lf6_status.setText("Applied ✓"))
            connections.connect(self._ctrl.error, lambda msg: self._lf6_status.setText(f"Error: {msg[:50]}"))
            center_signal = getattr(self._ctrl, "center_wavelength_actual", None)
            if center_signal is not None:
                # Follower is parented to the box; connect via connections so unbind drops it.
                connections.connect(center_signal, _CenterFollower(self._center).apply)
        except Exception:
            connections.clear()
            raise
        self._update_exposure_device(bool(getattr(self._ctrl, "is_connected", False)))
        self._controller_bound = True

    def unbind_controller_signals(self):
        self._controller_connections.clear()
        self._controller_bound = False

    # ── build ─────────────────────────────────────────────────────────────────

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        self._categories = QTabWidget()
        outer.addWidget(self._categories, 1)
        self._notifications = NotificationSettings()
        self._notifications.configured.connect(self.notification_configured)
        for title, widgets in (
            ("Instruments", (self._build_lf6_group(), self._build_mff101_group())),
            ("Saving / filenames", (self._build_output_group(), self._build_filename_group())),
            ("Notifications", (self._notifications,)),
        ):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            body = QWidget()
            body_layout = QVBoxLayout(body)
            body_layout.setContentsMargins(8, 8, 8, 8)
            body_layout.setSpacing(10)
            for widget in widgets:
                body_layout.addWidget(widget)
            body_layout.addStretch(1)
            scroll.setWidget(body)
            self._categories.addTab(scroll, title)

        # Save config button
        self._save_btn = QPushButton("Save config to disk")
        self._save_btn.setToolTip("Persists all settings to config.json")
        self._save_btn.setMinimumHeight(28)
        self._save_btn.setMaximumWidth(200)
        footer = QHBoxLayout()
        footer.addWidget(self._save_btn)

        self._status_lbl = QLabel("")
        self._status_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._status_lbl.setWordWrap(True)
        footer.addWidget(self._status_lbl, 1)
        outer.addLayout(footer)

    def _build_mff101_group(self) -> QGroupBox:
        group = QGroupBox("MFF101 light paths")
        form = QFormLayout(group)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self._mff101_position1_path = QLineEdit()
        self._mff101_position2_path = QLineEdit()
        for position, edit in ((1, self._mff101_position1_path), (2, self._mff101_position2_path)):
            edit.setObjectName(f"MFF101Position{position}Path")
            edit.setAccessibleName(f"MFF101 position {position} light path")
            edit.setPlaceholderText("Light-path name")
            edit.setToolTip("Name the physical light path for this position; update it when the optics change.")
            form.addRow(f"Position {position} goes to:", edit)
        self._mff101_auto_route = QCheckBox("Use MFF101 automatic routing on this PC")
        form.addRow(self._mff101_auto_route)
        self._mff101_andor_position = QComboBox()
        self._mff101_lightfield_position = QComboBox()
        for name, combo in (("Andor", self._mff101_andor_position), ("LightField / WinSpec", self._mff101_lightfield_position)):
            combo.addItem("Position 1", 1)
            combo.addItem("Position 2", 2)
            combo.setAccessibleName(f"{name} flipper position")
            form.addRow(f"{name} setup:", combo)
        note = QLabel(
            "Optional; off by default on a new PC. Leave unchecked if this PC has no MFF101: "
            "setup selection, connection, and acquisition will skip flipper checks. "
            "When enabled, the flipper must reach the configured position before acquisition. "
            "Names are descriptive. Simulation never moves the flipper. Editing these settings "
            "does not move it; use Save config to disk to keep changes on this PC."
        )
        note.setWordWrap(True)
        form.addRow(note)
        compact_form_rows(form, (self._mff101_andor_position, self._mff101_lightfield_position))
        compact_form_rows(form, (self._mff101_position1_path, self._mff101_position2_path))
        return group

    def _build_lf6_group(self) -> QGroupBox:
        grp = QGroupBox("Spectrometer defaults & device setup")
        form = QFormLayout(grp)
        form.setContentsMargins(8, 10, 8, 8)
        form.setSpacing(6)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        note = QLabel("Apply sends these defaults to the connected spectrometer. Save config keeps them on disk. Local WinUSB has its own exposure default.")
        self._acquisition_defaults_note = note
        note.setWordWrap(True)
        form.addRow(note)

        self._exposure = QDoubleSpinBox()
        self._exposure.setRange(1.0, 600_000.0)
        self._exposure.setDecimals(1)
        self._exposure.setSingleStep(100.0)
        self._exposure.setSuffix(" ms")
        self._exposure.setFixedWidth(130)
        form.addRow("Exposure:", self._exposure)

        self._local_gain_label = QLabel("InGaAs gain:")
        self._local_gain = QComboBox()
        self._local_gain.setAccessibleName("Local InGaAs gain")
        self._local_gain.setToolTip("Applies to subsequent local InGaAs acquisitions on every measurement page.")
        self._local_gain_label.setBuddy(self._local_gain)
        form.addRow(self._local_gain_label, self._local_gain)
        self._local_gain_label.hide()
        self._local_gain.hide()

        self._center = QDoubleSpinBox()
        self._center.setRange(0.0, 2000.0)
        self._center.setToolTip("0 nm selects zero order for imaging / alignment.")
        self._center.setDecimals(1)
        self._center.setSingleStep(1.0)
        self._center.setSuffix(" nm")
        self._center.setFixedWidth(130)
        form.addRow("Centre λ:", self._center)

        self._accum = QSpinBox()
        self._accum.setRange(1, 1000)
        self._accum.setSuffix(" frame(s)")
        self._accum.setFixedWidth(130)
        form.addRow("Accumulations:", self._accum)

        self._apply_btn = QPushButton("Apply to spectrometer")
        self._apply_btn.setEnabled(False)
        form.addRow("", self._apply_btn)

        self._lf6_status = QLabel("")
        set_style_role(self._lf6_status, 'text', size='status')
        form.addRow("", self._lf6_status)

        self._andor_sdk_dir = QLineEdit()
        self._andor_sdk_dir.setMinimumWidth(320)
        form.addRow("Andor SDK2 DLL folder:", self._andor_sdk_dir)

        self._andor_shamrock_dir = QLineEdit()
        self._andor_shamrock_dir.setMinimumWidth(320)
        form.addRow("Shamrock DLL folder:", self._andor_shamrock_dir)

        self._andor_si_serial = QLineEdit()
        self._andor_si_serial.setMinimumWidth(260)
        self._andor_si_serial.setPlaceholderText("Auto by model; optional serial")
        self._andor_si_serial.setToolTip(
            "Leave blank to identify a Si iDus by model. Enter its serial number "
            "to bind a specific camera, including models not recognized automatically."
        )
        si_row = QHBoxLayout()
        si_row.addWidget(QLabel("serial"))
        si_row.addWidget(self._andor_si_serial)
        form.addRow("Andor Si camera:", si_row)

        self._andor_ingaas_serial = QLineEdit()
        self._andor_ingaas_serial.setMinimumWidth(260)
        self._andor_ingaas_serial.setPlaceholderText("Auto by model; optional serial")
        self._andor_ingaas_serial.setToolTip(
            "Leave blank to identify an InGaAs iDus by model. Enter its serial number "
            "to bind a specific camera, including models not recognized automatically."
        )
        ingaas_row = QHBoxLayout()
        ingaas_row.addWidget(QLabel("serial"))
        ingaas_row.addWidget(self._andor_ingaas_serial)
        form.addRow("Andor InGaAs camera:", ingaas_row)

        self._andor_spec_index = QSpinBox()
        self._andor_spec_index.setRange(0, 31)
        form.addRow("Shamrock index:", self._andor_spec_index)

        self._andor_si_temperature = QDoubleSpinBox()
        self._andor_si_temperature.setRange(-120.0, 30.0)
        self._andor_si_temperature.setDecimals(1)
        self._andor_si_temperature.setSuffix(" °C")
        self._andor_si_cooler = QCheckBox("cool on connect")
        self._andor_si_fan = QComboBox()
        self._andor_si_fan.addItems(["full", "low", "off"])
        self._andor_si_output_port = QComboBox()
        self._andor_si_output_port.addItems(["unchanged", "direct", "side"])
        si_operating = QHBoxLayout()
        si_operating.addWidget(self._andor_si_temperature)
        si_operating.addWidget(self._andor_si_cooler)
        si_operating.addWidget(QLabel("fan"))
        si_operating.addWidget(self._andor_si_fan)
        si_operating.addWidget(QLabel("output"))
        si_operating.addWidget(self._andor_si_output_port)
        form.addRow("Si operating profile:", si_operating)

        self._andor_ingaas_temperature = QDoubleSpinBox()
        self._andor_ingaas_temperature.setRange(-120.0, 30.0)
        self._andor_ingaas_temperature.setDecimals(1)
        self._andor_ingaas_temperature.setSuffix(" °C")
        self._andor_ingaas_cooler = QCheckBox("cool on connect")
        self._andor_ingaas_fan = QComboBox()
        self._andor_ingaas_fan.addItems(["full", "low", "off"])
        self._andor_ingaas_output_port = QComboBox()
        self._andor_ingaas_output_port.addItems(["unchanged", "direct", "side"])
        ingaas_operating = QHBoxLayout()
        ingaas_operating.addWidget(self._andor_ingaas_temperature)
        ingaas_operating.addWidget(self._andor_ingaas_cooler)
        ingaas_operating.addWidget(QLabel("fan"))
        ingaas_operating.addWidget(self._andor_ingaas_fan)
        ingaas_operating.addWidget(QLabel("output"))
        ingaas_operating.addWidget(self._andor_ingaas_output_port)
        form.addRow("InGaAs operating profile:", ingaas_operating)

        self._andor_shutter = QComboBox()
        self._andor_shutter.addItems(["auto", "open", "closed"])
        form.addRow("Camera shutter mode:", self._andor_shutter)

        self._andor_shamrock_shutter = QComboBox()
        self._andor_shamrock_shutter.addItems(
            ["unchanged", "closed", "opened", "bnc"]
        )
        form.addRow("Shamrock shutter default:", self._andor_shamrock_shutter)

        self._andor_grating = QSpinBox()
        self._andor_grating.setRange(1, 32)
        form.addRow("Shamrock grating:", self._andor_grating)

        self._andor_slit = QDoubleSpinBox()
        self._andor_slit.setRange(1.0, 5000.0)
        self._andor_slit.setDecimals(1)
        self._andor_slit.setSuffix(" µm")
        form.addRow("Input slit width:", self._andor_slit)

        self._andor_invert_wl = QCheckBox("Reverse calibration axis only")
        self._andor_invert_wl.setToolTip(
            "Matches the detector orientation used in the uploaded notebook. "
            "Verify with a known spectral line before production measurements."
        )
        form.addRow("Wavelength orientation:", self._andor_invert_wl)

        self._andor_discard_first = QCheckBox("Discard first frame")
        form.addRow("Acquisition:", self._andor_discard_first)

        compact_form_rows(form, (self._exposure, self._center, self._accum, self._apply_btn))
        compact_form_rows(form, (self._andor_shutter, self._andor_shamrock_shutter))
        compact_form_rows(form, (self._andor_spec_index, self._andor_grating, self._andor_slit))
        si_operating.insertWidget(2, inline_divider())
        si_operating.insertWidget(5, inline_divider())
        ingaas_operating.insertWidget(2, inline_divider())
        ingaas_operating.insertWidget(5, inline_divider())

        return grp

    def _build_output_group(self) -> QGroupBox:
        grp = QGroupBox("Output Path")
        lay = QVBoxLayout(grp)
        lay.setContentsMargins(8, 10, 8, 8)

        row = QHBoxLayout()
        row.setSpacing(6)
        self._base_out_edit = QLineEdit()
        self._base_out_edit.setPlaceholderText("Base output folder…")
        self._browse_btn = QPushButton("Browse…")
        self._browse_btn.setFixedWidth(80)
        row.addWidget(self._base_out_edit)
        row.addWidget(self._browse_btn)
        lay.addLayout(row)

        self._dual_gate_subfolder = QLineEdit()
        self._dual_gate_subfolder.setObjectName("DualGateOutputSubfolder")
        self._dual_gate_subfolder.setAccessibleName("Dual Gate subfolder")
        self._dual_gate_subfolder.setPlaceholderText("Initial Data")
        self._dual_gate_subfolder.setToolTip(
            "Dual Gate data is saved under Base output folder / Sample ID / this subfolder."
        )
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.addRow("Dual Gate subfolder:", self._dual_gate_subfolder)
        lay.addLayout(form)

        return grp

    def _build_filename_group(self) -> QGroupBox:
        grp = QGroupBox("Filename Defaults")
        form = QFormLayout(grp)
        form.setContentsMargins(8, 10, 8, 8)
        form.setSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)

        self._temp_edit = QLineEdit()
        self._temp_edit.setPlaceholderText("e.g. 6 or 1.8")
        self._temp_edit.setFixedWidth(130)
        form.addRow("Temperature:", self._temp_edit)

        self._measurement_mode = QComboBox()
        self._measurement_mode.addItems(["PL", "Ref"])
        self._measurement_mode.setFixedWidth(130)
        form.addRow("Mode:", self._measurement_mode)
        compact_form_rows(form, (self._temp_edit, self._measurement_mode))

        self._power_coeff = QDoubleSpinBox(self)  # Legacy session compatibility only
        self._power_coeff.setRange(0.000001, 1_000_000.0)
        self._power_coeff.setDecimals(6)
        self._power_coeff.setSingleStep(0.1)
        self._power_coeff.setFixedWidth(130)
        self._power_coeff.setToolTip(
            "Legacy filename coefficient; no longer applied. "
            "Use the shared Power Meter correction factor."
        )
        self._power_coeff.hide()
        form.addRow(QLabel("Meter correction is configured in the Power Meter section."))

        hint = QLabel(
            "These values are the defaults used by the structured filename builder in the Dual Gate tab."
        )
        hint.setWordWrap(True)
        set_style_role(hint, 'text', tone='muted', size='caption')
        form.addRow("", hint)

        self._reset_filename_btn = QPushButton("Reset filename defaults")
        self._reset_filename_btn.setMaximumWidth(180)
        form.addRow("", self._reset_filename_btn)
        return grp

    # ── wire ──────────────────────────────────────────────────────────────────

    def _wire(self):
        self._apply_btn.clicked.connect(self._on_apply_lf6)
        self._browse_btn.clicked.connect(self._on_browse)
        self._save_btn.clicked.connect(self._on_save)
        self._reset_filename_btn.clicked.connect(self._on_reset_filename_defaults)
        self._mff101_position1_path.textChanged.connect(
            lambda text: self._on_mff101_path_changed(1, text)
        )
        self._mff101_position2_path.textChanged.connect(
            lambda text: self._on_mff101_path_changed(2, text)
        )
        self._mff101_auto_route.toggled.connect(self._on_mff101_routing_changed)
        self._mff101_andor_position.currentIndexChanged.connect(self._on_mff101_routing_changed)
        self._mff101_lightfield_position.currentIndexChanged.connect(self._on_mff101_routing_changed)

        # Keep cfg in sync as user edits widgets (without saving)
        self._exposure.valueChanged.connect(self._on_exposure_edited)
        self._local_gain.currentIndexChanged.connect(self._on_local_gain_edited)
        self._center.valueChanged.connect(
            lambda v: setattr(cfg.lf6, "center_nm", v)
        )
        self._accum.valueChanged.connect(
            lambda v: setattr(cfg.lf6, "accumulations", v)
        )
        self._andor_sdk_dir.textChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_sdk2_dll_dir", value.strip())
        )
        self._andor_shamrock_dir.textChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_shamrock_dll_dir", value.strip())
        )
        self._andor_si_serial.textChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_si_serial", value.strip())
        )
        self._andor_ingaas_serial.textChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_ingaas_serial", value.strip())
        )
        self._andor_spec_index.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_spectrograph_index", int(value))
        )
        for role in ("si", "ingaas"):
            temperature = getattr(self, f"_andor_{role}_temperature")
            cooler = getattr(self, f"_andor_{role}_cooler")
            fan = getattr(self, f"_andor_{role}_fan")
            output_port = getattr(self, f"_andor_{role}_output_port")
            temperature.valueChanged.connect(
                lambda value, role=role: setattr(
                    cfg.lf6, f"andor_{role}_temperature_c", float(value)
                )
            )
            cooler.toggled.connect(
                lambda value, role=role: setattr(
                    cfg.lf6, f"andor_{role}_cooler_on_connect", bool(value)
                )
            )
            fan.currentTextChanged.connect(
                lambda value, role=role: setattr(
                    cfg.lf6, f"andor_{role}_fan_mode", value
                )
            )
            output_port.currentTextChanged.connect(
                lambda value, role=role: setattr(
                    cfg.lf6, f"andor_{role}_output_port", value
                )
            )
        self._andor_shutter.currentTextChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_shutter_mode", value)
        )
        self._andor_shamrock_shutter.currentTextChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_shamrock_shutter_mode", value)
        )
        self._andor_grating.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_grating", int(value))
        )
        self._andor_slit.valueChanged.connect(
            lambda value: setattr(cfg.lf6, "andor_slit_width_um", float(value))
        )
        self._andor_invert_wl.toggled.connect(
            lambda value: setattr(cfg.lf6, "andor_invert_wavelength_axis", bool(value))
        )
        self._andor_discard_first.toggled.connect(
            lambda value: setattr(cfg.lf6, "andor_discard_first", bool(value))
        )
        self._base_out_edit.textChanged.connect(
            lambda t: setattr(cfg.filename, "base_out", t)
        )
        self._dual_gate_subfolder.textChanged.connect(
            lambda t: setattr(cfg.filename, "dual_gate_subfolder", t)
        )
        self._temp_edit.textChanged.connect(
            lambda t: setattr(cfg.filename, "temperature", t)
        )
        self._measurement_mode.currentTextChanged.connect(
            lambda t: setattr(cfg.filename, "measurement_mode", t)
        )
        self._power_coeff.valueChanged.connect(
            lambda v: setattr(cfg.filename, "power_coefficient", float(v))
        )

    # ── helpers ───────────────────────────────────────────────────────────────

    def _load_from_cfg(self):
        """Populate widgets from the current cfg singleton."""
        for position, edit in ((1, self._mff101_position1_path), (2, self._mff101_position2_path)):
            value = getattr(cfg.mff101, f"position_{position}_path")
            edit.setText(value if isinstance(value, str) else "")
        for widget, value in ((self._mff101_auto_route, cfg.mff101.auto_route),
                              (self._mff101_andor_position, cfg.mff101.andor_position),
                              (self._mff101_lightfield_position, cfg.mff101.lightfield_position)):
            blocked = widget.blockSignals(True)
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            else:
                widget.setCurrentIndex(widget.findData(value))
            widget.blockSignals(blocked)
        self._exposure.setValue(cfg.lf6.exposure_ms)
        self._center.setValue(cfg.lf6.center_nm)
        self._accum.setValue(cfg.lf6.accumulations)
        self._andor_sdk_dir.setText(cfg.lf6.andor_sdk2_dll_dir)
        self._andor_shamrock_dir.setText(cfg.lf6.andor_shamrock_dll_dir)
        self._andor_si_serial.setText(cfg.lf6.andor_si_serial)
        self._andor_ingaas_serial.setText(cfg.lf6.andor_ingaas_serial)
        self._andor_spec_index.setValue(int(cfg.lf6.andor_spectrograph_index))
        for role in ("si", "ingaas"):
            getattr(self, f"_andor_{role}_temperature").setValue(
                float(getattr(cfg.lf6, f"andor_{role}_temperature_c"))
            )
            getattr(self, f"_andor_{role}_cooler").setChecked(
                bool(getattr(cfg.lf6, f"andor_{role}_cooler_on_connect"))
            )
            getattr(self, f"_andor_{role}_fan").setCurrentText(
                str(getattr(cfg.lf6, f"andor_{role}_fan_mode"))
            )
            getattr(self, f"_andor_{role}_output_port").setCurrentText(
                str(getattr(cfg.lf6, f"andor_{role}_output_port"))
            )
        self._andor_shutter.setCurrentText(str(cfg.lf6.andor_shutter_mode))
        self._andor_shamrock_shutter.setCurrentText(
            str(cfg.lf6.andor_shamrock_shutter_mode)
        )
        self._andor_grating.setValue(int(cfg.lf6.andor_grating))
        self._andor_slit.setValue(float(cfg.lf6.andor_slit_width_um))
        self._andor_invert_wl.setChecked(bool(cfg.lf6.andor_invert_wavelength_axis))
        self._andor_discard_first.setChecked(bool(cfg.lf6.andor_discard_first))
        self._base_out_edit.setText(cfg.filename.base_out)
        self._dual_gate_subfolder.setText(cfg.filename.dual_gate_subfolder)
        self._temp_edit.setText(cfg.filename.temperature)
        self._measurement_mode.setCurrentText(cfg.filename.measurement_mode)
        self._power_coeff.setValue(float(cfg.filename.power_coefficient))

    # ── slots ─────────────────────────────────────────────────────────────────

    def capture_session_state(self) -> dict:
        """Capture global defaults so edits participate in automatic saving."""
        return {
            "mff101": {
                "position_1_path": cfg.mff101.position_1_path,
                "position_2_path": cfg.mff101.position_2_path,
                "auto_route": cfg.mff101.auto_route,
                "andor_position": cfg.mff101.andor_position,
                "lightfield_position": cfg.mff101.lightfield_position,
            },
            "lf6": {
                "exposure_ms": float(cfg.lf6.exposure_ms),
                "local_winusb_exposure_ms": cfg.lf6.local_winusb_exposure_ms,
                "local_winusb_controller_gain": cfg.lf6.local_winusb_controller_gain,
                "center_nm": float(self._center.value()),
                "accumulations": int(self._accum.value()),
            },
            "output": {
                "base_out": self._base_out_edit.text(),
                "temperature": self._temp_edit.text(),
                "measurement_mode": self._measurement_mode.currentText(),
                "power_coefficient": float(self._power_coeff.value()),
            },
            "andor": {
                "sdk_dir": self._andor_sdk_dir.text(),
                "shamrock_dir": self._andor_shamrock_dir.text(),
                "si_serial": self._andor_si_serial.text(),
                "ingaas_serial": self._andor_ingaas_serial.text(),
                "spectrograph_index": int(self._andor_spec_index.value()),
                "si_temperature": float(self._andor_si_temperature.value()),
                "si_cooler": bool(self._andor_si_cooler.isChecked()),
                "si_fan": self._andor_si_fan.currentText(),
                "si_output_port": self._andor_si_output_port.currentText(),
                "ingaas_temperature": float(self._andor_ingaas_temperature.value()),
                "ingaas_cooler": bool(self._andor_ingaas_cooler.isChecked()),
                "ingaas_fan": self._andor_ingaas_fan.currentText(),
                "ingaas_output_port": self._andor_ingaas_output_port.currentText(),
                "shutter": self._andor_shutter.currentText(),
                "shamrock_shutter": self._andor_shamrock_shutter.currentText(),
                "grating": int(self._andor_grating.value()),
                "slit_width": float(self._andor_slit.value()),
                "invert_wavelength": bool(self._andor_invert_wl.isChecked()),
                "discard_first": bool(self._andor_discard_first.isChecked()),
            },
        }

    def restore_session_state(self, state: dict) -> None:
        # Physical MFF101 routing comes from the global config, not a saved
        # sample/history snapshot. Capture it above for change observation only.
        if not isinstance(state, dict):
            return
        lf6 = state.get("lf6")
        if isinstance(lf6, dict):
            gain = lf6.get('local_winusb_controller_gain')
            if type(gain) is int and gain in (1, 3):
                cfg.lf6.local_winusb_controller_gain = gain
                with QSignalBlocker(self._local_gain):
                    self._local_gain.setCurrentIndex(self._local_gain.findData(gain))
            if 'local_winusb_exposure_ms' in lf6:
                cfg.lf6.local_winusb_exposure_ms = lf6['local_winusb_exposure_ms']
                if self._local_exposure.capability is not None:
                    spec = self._local_exposure.capability[1]
                    with QSignalBlocker(self._exposure):
                        self._exposure.setValue(spec.default(cfg.lf6.local_winusb_exposure_ms))
            try:
                value = float(lf6['exposure_ms'])
                if self._local_exposure.capability is None:
                    self._exposure.setValue(value)
                else:
                    self._local_exposure.normal_value = value
                    cfg.lf6.exposure_ms = value
            except (KeyError, TypeError, ValueError):
                pass
            try:
                self._center.setValue(float(lf6['center_nm']))
            except (KeyError, TypeError, ValueError):
                pass
            try:
                self._accum.setValue(int(lf6["accumulations"]))
            except (KeyError, TypeError, ValueError):
                pass
        output = state.get("output")
        if isinstance(output, dict):
            for key, edit in (
                ("base_out", self._base_out_edit),
                ("temperature", self._temp_edit),
            ):
                value = output.get(key)
                if isinstance(value, str):
                    edit.setText(value)
            mode = output.get("measurement_mode")
            if isinstance(mode, str) and self._measurement_mode.findText(mode) >= 0:
                self._measurement_mode.setCurrentText(mode)
            try:
                self._power_coeff.setValue(float(output["power_coefficient"]))
            except (KeyError, TypeError, ValueError):
                pass
        andor = state.get("andor")
        if isinstance(andor, dict):
            for key, widget in (
                ("sdk_dir", self._andor_sdk_dir), ("shamrock_dir", self._andor_shamrock_dir),
                ("si_serial", self._andor_si_serial), ("ingaas_serial", self._andor_ingaas_serial),
            ):
                if isinstance(andor.get(key), str):
                    widget.setText(andor[key])
            for key, widget in (
                ("spectrograph_index", self._andor_spec_index), ("grating", self._andor_grating),
            ):
                try:
                    if key in andor:
                        widget.setValue(int(andor[key]))
                except (TypeError, ValueError):
                    pass
            for key, widget in (
                ("si_temperature", self._andor_si_temperature),
                ("ingaas_temperature", self._andor_ingaas_temperature),
                ("slit_width", self._andor_slit),
            ):
                try:
                    if key in andor:
                        widget.setValue(float(andor[key]))
                except (TypeError, ValueError):
                    pass
            for key, widget in (
                ("si_cooler", self._andor_si_cooler), ("ingaas_cooler", self._andor_ingaas_cooler),
                ("invert_wavelength", self._andor_invert_wl), ("discard_first", self._andor_discard_first),
            ):
                if isinstance(andor.get(key), bool):
                    widget.setChecked(andor[key])
            for key, combo in (
                ("si_fan", self._andor_si_fan), ("si_output_port", self._andor_si_output_port),
                ("ingaas_fan", self._andor_ingaas_fan), ("ingaas_output_port", self._andor_ingaas_output_port),
                ("shutter", self._andor_shutter), ("shamrock_shutter", self._andor_shamrock_shutter),
            ):
                value = andor.get(key)
                if isinstance(value, str) and combo.findText(value) >= 0:
                    combo.setCurrentText(value)

    def _on_mff101_routing_changed(self, *_args):
        cfg.mff101.auto_route = self._mff101_auto_route.isChecked()
        cfg.mff101.andor_position = self._mff101_andor_position.currentData()
        cfg.mff101.lightfield_position = self._mff101_lightfield_position.currentData()
        self.mff101_paths_changed.emit()

    @Slot(int, str)
    def _on_mff101_path_changed(self, position: int, text: str) -> None:
        setattr(cfg.mff101, f"position_{position}_path", text.strip())
        self.mff101_paths_changed.emit()

    @Slot()
    def _on_apply_lf6(self):
        if self._ctrl is None:
            return
        if self._local_exposure.capability is not None:
            try:
                self._local_exposure.capability[1].require(self._exposure.value())
            except ValueError as exc:
                self._lf6_status.setText(str(exc))
                return
        self._lf6_status.setText("Applying…")
        self._ctrl.apply_settings(
            exposure_ms=self._exposure.value(),
            center_nm=self._center.value(),
            accumulations=int(self._accum.value()),
        )

    def _update_exposure_device(self, connected):
        identity = local_detector_identity(self._ctrl) if connected else None
        self._local_exposure.select(identity)
        options = (identity or {}).get('controller_gain_options', {})
        with QSignalBlocker(self._local_gain):
            self._local_gain.clear()
            for value, label in options.items():
                self._local_gain.addItem(label, int(value))
            self._local_gain.setCurrentIndex(self._local_gain.findData(cfg.lf6.local_winusb_controller_gain))
        self._local_gain.setVisible(bool(options))
        self._local_gain_label.setVisible(bool(options))
        self._apply_btn.setEnabled(connected)

    def _on_local_gain_edited(self):
        gain = self._local_gain.currentData()
        if type(gain) is int and gain in (1, 3):
            cfg.lf6.local_winusb_controller_gain = gain

    def _on_exposure_edited(self, value):
        if self._local_exposure.capability is None:
            cfg.lf6.exposure_ms = value
        elif self._local_exposure.capability[1].accepts(value):
            cfg.lf6.local_winusb_exposure_ms = value

    @Slot()
    def _on_browse(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select output folder",
            self._base_out_edit.text() or str(cfg.base_out),
        )
        if folder:
            self._base_out_edit.setText(folder)

    @Slot()
    def _on_save(self):
        cfg.save()
        self._status_lbl.setText("Saved to config.json ✓")
        set_style_role(self._status_lbl, 'text', tone='success')

    @Slot()
    def _on_reset_filename_defaults(self):
        from utils.config import FilenameConfig
        default = FilenameConfig()
        self._temp_edit.setText(default.temperature)
        self._measurement_mode.setCurrentText(default.measurement_mode)
        self._power_coeff.setValue(float(default.power_coefficient))
