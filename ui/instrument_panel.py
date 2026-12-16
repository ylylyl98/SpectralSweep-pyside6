# ui/instrument_panel.py
# ──────────────────────────────────────────────────────────────────────────────
# Instrument connect / disconnect panel.
#
# Each section is wrapped in a collapsible _Expander widget.
# Sections:
#   1. LF6 Spectrometer
#   2. SMU (Keithley)  — VISA resource selection + role mapping
#   3. Manual Sweep (Keithley) — step one gate and record I
#   4. Rotation Mount 1 + 2 — Elliptec (COM) or Newport ESP300/301 (VISA)
#   5. Linear Stage    — Elliptec (COM)
#   6. PM100D Power Meter
#
# Rules:
#   - Zero instrument state here.  All state lives in controllers/.
#   - This module is safe to importlib.reload() — controllers are injected.
#   - Status badges update via controller signals only.
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

from ui.style_roles import set_style_role

import sys
import threading
import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from ui.andor_controls_widget import temperature_summary
from ui.mff101_section import MFF101Section
from ui.workflow_sections import CompactRow, inline_divider

from PySide6.QtCore import Qt, QObject, QThread, QTimer, QSignalBlocker, Signal, Slot
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QPushButton,
    QComboBox, QCheckBox, QScrollArea, QSizePolicy, QFormLayout,
    QDoubleSpinBox, QSpinBox, QFrame, QToolButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QApplication, QMessageBox, QDialog,
    QDialogButtonBox, QLineEdit,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.config import ATTO1000_BACKENDS, ATTO1000_STATION_ID, cfg
from ui.bias_controls import Bias2Control
from ui.center_follow import follow_actual_center
from app.devices.stage_profiles import get_linear_stage_profile
from app.devices.motion_verification import move_and_verify


def _record_spectrum_readback(owner: object, source: str, value: object) -> None:
    """Cache displayed hardware readbacks with their arrival timestamp."""
    cache = getattr(owner, "_spectrum_readbacks", None)
    if not isinstance(cache, dict):
        cache = {}
        setattr(owner, "_spectrum_readbacks", cache)
    now = datetime.now(timezone.utc).isoformat()
    if source == "smu" and isinstance(value, dict):
        previous = cache.get(source, {})
        readings = dict(previous.get("value", {}))
        timestamps = dict(previous.get("field_timestamps_utc", {}))
        readings.update(copy.deepcopy(value))
        timestamps.update({key: now for key in value})
        cache[source] = {"available": True, "value": readings,
                         "timestamp_utc": now, "field_timestamps_utc": timestamps}
        return
    cache[str(source)] = {
        "available": True,
        "value": copy.deepcopy(value),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


class _ESP32ImagingStageSection(QWidget):
    """Safe daily controls and explicitly applied stage-v2 settings."""
    def __init__(self, ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = ctrl
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.setMaximumWidth(350)
        self._connected = False
        self._state = {}
        self._reference_dialog = None
        self._scale_dirty = False; self._direction_dirty = False; self._maximum_dirty = False
        lay = QVBoxLayout(self); lay.setContentsMargins(4, 4, 4, 4); lay.setSpacing(4)
        port_row = QHBoxLayout(); self._port = QComboBox(); self._port.setEditable(True)
        for p in _list_com_ports(): self._port.addItem(p)
        if cfg.imaging_stage.com_port: self._port.setCurrentText(cfg.imaging_stage.com_port)
        port_row.addWidget(self._port, 1)
        self._refresh = QPushButton("Refresh"); self._refresh.clicked.connect(self._refresh_ports); port_row.addWidget(self._refresh)
        self._connect = QPushButton("Connect"); self._connect.clicked.connect(self._toggle); port_row.addWidget(self._connect)
        lay.addLayout(port_row)
        self._status = QLabel("○ Disconnected"); self._status.setWordWrap(True); lay.addWidget(self._status)
        form = QFormLayout(); form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self._preset = QComboBox(); self._preset.addItem(f"Fine ({cfg.imaging_stage.fine_mm:g} mm)", cfg.imaging_stage.fine_mm); self._preset.addItem(f"Medium ({cfg.imaging_stage.medium_mm:g} mm)", cfg.imaging_stage.medium_mm); self._preset.addItem(f"Coarse ({cfg.imaging_stage.coarse_mm:g} mm)", cfg.imaging_stage.coarse_mm); self._preset.setCurrentIndex(min(range(3), key=lambda i: abs(float(self._preset.itemData(i)) - float(cfg.imaging_stage.jog_mm)))); self._jog = QDoubleSpinBox(); self._jog.setRange(.005, 10); self._jog.setDecimals(3); self._jog.setValue(float(self._preset.currentData())); self._jog.setSuffix(" mm"); self._jog.setVisible(False); self._preset.currentIndexChanged.connect(lambda _: self._jog.setValue(float(self._preset.currentData())))
        form.addRow("Move distance", self._preset)
        self._speed = QComboBox(); self._speed.addItem(f"Slow ({cfg.imaging_stage.slow_hz} Hz)", cfg.imaging_stage.slow_hz); self._speed.addItem(f"Normal ({cfg.imaging_stage.normal_hz} Hz)", cfg.imaging_stage.normal_hz); self._speed.setCurrentIndex(0 if cfg.imaging_stage.frequency_hz <= cfg.imaging_stage.slow_hz else 1)
        self._apply_freq = QPushButton("Apply speed"); self._apply_freq.clicked.connect(lambda: self._ctrl.set_frequency(int(self._speed.currentData())))
        freq_row = QHBoxLayout(); freq_row.addWidget(self._speed); freq_row.addWidget(self._apply_freq); form.addRow("Speed", freq_row); lay.addLayout(form)
        jogrow = QHBoxLayout(); self._jog_minus = QPushButton("← Away from imaging end"); self._jog_plus = QPushButton("Toward imaging end →")
        for button in (self._jog_minus, self._jog_plus): button.setMinimumHeight(38); button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._jog_minus.clicked.connect(lambda: self._ctrl.jog(float(self._preset.currentData()))); self._jog_plus.clicked.connect(lambda: self._ctrl.jog(-float(self._preset.currentData())))
        jogrow.addWidget(self._jog_minus); jogrow.addWidget(self._jog_plus); lay.addLayout(jogrow)
        # Absolute destinations are deliberately separate from the open-loop
        # jog controls.  Both destinations are interpreted from the manually
        # recorded imaging reference and are gated until a saved limit exists.
        self._goto_zero = QPushButton("Go to imaging reference (0) →")
        self._goto_maximum = QPushButton("← Go to saved maximum")
        open_loop_tip = ("Open-loop pulse estimate; motion does not guarantee physical seating at the endpoint. "
                         "Requires a referenced stage and saved maximum.")
        self._goto_zero.setToolTip(open_loop_tip)
        self._goto_maximum.setToolTip(open_loop_tip)
        for button in (self._goto_zero, self._goto_maximum):
            button.setMinimumHeight(34)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._goto_zero.clicked.connect(lambda: self._goto_absolute(0.0))
        self._goto_maximum.clicked.connect(self._goto_saved_maximum)
        lay.addWidget(self._goto_zero); lay.addWidget(self._goto_maximum)
        self._stop = QPushButton("STOP — position becomes unknown"); set_style_role(self._stop, 'dangerAction'); self._stop.clicked.connect(self._ctrl.stop); lay.addWidget(self._stop)
        self._position = QLabel("Estimated distance from imaging end: unknown"); self._position.setToolTip("Open-loop estimate from firmware pulses; manually re-seat and set zero after a stall, power loss, or STOP."); lay.addWidget(self._position)
        self._reference = QLabel("Reference: unknown"); self._limit = QLabel("Maximum: unknown"); self._frequency_readout = QLabel("Speed: unknown"); lay.addWidget(self._reference); lay.addWidget(self._limit); lay.addWidget(self._frequency_readout)
        self._advanced_btn = QToolButton(); self._advanced_btn.setText("Advanced setup"); self._advanced_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon); self._advanced_btn.setCheckable(True); self._advanced_btn.setProperty("quickDisclosure", True); self._advanced_btn.setChecked(False); self._advanced_btn.setArrowType(Qt.RightArrow); self._advanced_btn.toggled.connect(self._toggle_advanced); lay.addWidget(self._advanced_btn)
        self._advanced = QWidget(); adv = QFormLayout(self._advanced); adv.setRowWrapPolicy(QFormLayout.WrapAllRows)
        self._fine_mm = QDoubleSpinBox(); self._fine_mm.setRange(.005, 10); self._fine_mm.setDecimals(3); self._fine_mm.setValue(float(cfg.imaging_stage.fine_mm))
        self._medium_mm = QDoubleSpinBox(); self._medium_mm.setRange(.005, 10); self._medium_mm.setDecimals(3); self._medium_mm.setValue(float(cfg.imaging_stage.medium_mm))
        self._coarse_mm = QDoubleSpinBox(); self._coarse_mm.setRange(.005, 10); self._coarse_mm.setDecimals(3); self._coarse_mm.setValue(float(cfg.imaging_stage.coarse_mm))
        adv.addRow(CompactRow([
            ("Fine (mm)", self._fine_mm), ("Medium (mm)", self._medium_mm),
            ("Coarse (mm)", self._coarse_mm),
        ], labels_above=True))
        self._slow_hz = QSpinBox(); self._slow_hz.setRange(100, 2000); self._slow_hz.setValue(int(cfg.imaging_stage.slow_hz))
        self._normal_hz = QSpinBox(); self._normal_hz.setRange(100, 2000); self._normal_hz.setValue(int(cfg.imaging_stage.normal_hz))
        adv.addRow(CompactRow([("Slow (Hz)", self._slow_hz), ("Normal (Hz)", self._normal_hz)]))
        self._maximum = QDoubleSpinBox(); self._maximum.setRange(.001, 100); self._maximum.setDecimals(3); self._maximum.setSuffix(" mm"); self._maximum.valueChanged.connect(lambda _: setattr(self, "_maximum_dirty", True))
        self._apply_max = QPushButton("Apply maximum"); self._apply_max.clicked.connect(lambda: self._ctrl.set_maximum(self._maximum.value())); maxrow = QHBoxLayout(); maxrow.addWidget(self._maximum); maxrow.addWidget(self._apply_max); adv.addRow("Maximum left from imaging end", maxrow)
        self._save_max = QPushButton("Save current as maximum"); self._save_max.clicked.connect(getattr(self._ctrl, "save_current_as_maximum", lambda: None)); adv.addRow(self._save_max)
        self._direction = QComboBox(); self._direction.addItem("GPIO HIGH moves away (left)", True); self._direction.addItem("GPIO LOW moves away (left)", False); self._direction.activated.connect(lambda _: setattr(self, "_direction_dirty", True)); self._apply_direction = QPushButton("Apply direction"); self._apply_direction.clicked.connect(lambda: self._ctrl.set_direction(self._direction.currentData())); drow = QHBoxLayout(); drow.addWidget(self._direction); drow.addWidget(self._apply_direction); adv.addRow("Electrical direction mapping", drow)
        self._scale = QComboBox(); [self._scale.addItem(f"{p} pulses/rev ({p} steps/mm)", p) for p in (200, 800, 1600, 3200)]; self._scale.activated.connect(lambda _: setattr(self, "_scale_dirty", True)); self._apply_scale = QPushButton("Apply scale"); self._apply_scale.clicked.connect(lambda: self._ctrl.set_scale(self._scale.currentData())); srow = QHBoxLayout(); srow.addWidget(self._scale); srow.addWidget(self._apply_scale); adv.addRow("Driver pulses/revolution", srow)
        self._clear_ref = QPushButton("Clear reference (preserve maximum)"); self._clear_ref.clicked.connect(lambda: self._ctrl.send("invalidate")); adv.addRow(self._clear_ref)
        self._zero = QPushButton("Set imaging reference…"); self._zero.clicked.connect(self._open_reference_dialog); adv.addRow(self._zero)
        self._target = QDoubleSpinBox(); self._target.setRange(0.0, 100.0); self._target.setDecimals(3); self._target.setSuffix(" mm")
        self._target.setToolTip("Absolute distance left from the imaging reference. The value must be within the saved maximum.")
        self._target_range = QLabel("Allowed range: unavailable until a referenced stage has a saved maximum")
        self._target_range.setWordWrap(True)
        self._move_target = QPushButton("Move to target")
        self._move_target.clicked.connect(lambda: self._goto_absolute(self._target.value()))
        self._target.valueChanged.connect(lambda _value: self._update_gates())
        target_row = QHBoxLayout(); target_row.addWidget(self._target, 1); target_row.addWidget(self._move_target)
        adv.addRow("Move to target", target_row); adv.addRow(self._target_range)
        self._advanced.setVisible(False); lay.addWidget(self._advanced)
        for spin in (self._fine_mm, self._medium_mm, self._coarse_mm): spin.valueChanged.connect(self._sync_presets)
        for spin in (self._slow_hz, self._normal_hz): spin.valueChanged.connect(self._sync_speeds)
        self._rel = self._goto = self._move_minus = self._move_plus = self._goto_btn = self._setmax = self._home = self._calibrate = None
        ctrl.connected.connect(lambda _: self._on_connected()); ctrl.disconnected.connect(self._on_disconnected); ctrl.state_changed.connect(self._on_state); ctrl.error.connect(self._on_error)
        self._update_gates()
    def _refresh_ports(self):
        current = self._port.currentText(); self._port.clear(); self._port.addItems(_list_com_ports()); self._port.setCurrentText(current)
    def _sync_presets(self):
        values = (self._fine_mm.value(), self._medium_mm.value(), self._coarse_mm.value())
        labels = ("Fine", "Medium", "Coarse")
        selected = self._preset.currentIndex()
        self._preset.blockSignals(True)
        for i, (label, value) in enumerate(zip(labels, values)):
            self._preset.setItemText(i, f"{label} ({value:g} mm)"); self._preset.setItemData(i, value)
        self._preset.blockSignals(False)
        if selected >= 0: self._jog.setValue(values[selected])
    def _sync_speeds(self):
        values = (self._slow_hz.value(), self._normal_hz.value()); labels = ("Slow", "Normal"); selected = self._speed.currentIndex()
        self._speed.blockSignals(True)
        for i, (label, value) in enumerate(zip(labels, values)):
            self._speed.setItemText(i, f"{label} ({value} Hz)"); self._speed.setItemData(i, value)
        self._speed.blockSignals(False)
        if selected >= 0: self._speed.setCurrentIndex(selected)
    def _toggle_advanced(self, checked):
        self._advanced.setVisible(bool(checked)); self._advanced_btn.setArrowType(Qt.DownArrow if checked else Qt.RightArrow)
    def _toggle(self):
        if self._connect.text() == "Connect":
            port = self._port.currentText().strip(); cfg.imaging_stage.com_port = port; self._ctrl.connect_instrument(port)
        else: self._ctrl.disconnect_instrument()
    def _update_gates(self):
        ready = self._is_ready(); homed = bool(self._state.get("homed")); has_limit = int(self._state.get("limit", 0) or 0) > 0
        for w in (self._jog, self._preset, self._speed): w.setEnabled(ready)
        self._apply_freq.setEnabled(ready); self._jog_minus.setEnabled(ready and (not homed or has_limit)); self._jog_plus.setEnabled(ready and (not homed or has_limit)); self._zero.setEnabled(ready)
        absolute_ready = ready and homed and has_limit
        self._goto_zero.setEnabled(absolute_ready); self._goto_maximum.setEnabled(absolute_ready)
        if absolute_ready:
            scale = int(self._state.get("stepsPerMm", 200) or 200)
            maximum_mm = int(self._state.get("limit", 0)) / scale
            target_valid = 0.0 <= self._target.value() <= maximum_mm
            self._target_range.setText(f"Allowed range: 0–{maximum_mm:g} mm (saved maximum)")
            self._move_target.setEnabled(target_valid)
        else:
            self._target_range.setText("Allowed range: unavailable until a referenced stage has a saved maximum")
            self._move_target.setEnabled(False)
        if self._reference_dialog is not None and not ready:
            self._reference_dialog.reject()
        self._apply_max.setEnabled(ready and homed); self._save_max.setEnabled(ready and homed and int(self._state.get("steps", 0) or 0) > 0)
        for w in (self._direction, self._scale, self._apply_direction, self._apply_scale, self._clear_ref): w.setEnabled(ready)
        self._stop.setEnabled(self._connected); self._port.setEnabled(not self._connected); self._refresh.setEnabled(not self._connected)
    def _absolute_ready(self):
        return self._is_ready() and bool(self._state.get("homed")) and int(self._state.get("limit", 0) or 0) > 0
    def _saved_maximum_mm(self):
        scale = int(self._state.get("stepsPerMm", 200) or 200)
        return int(self._state.get("limit", 0) or 0) / scale
    def _goto_absolute(self, target_mm):
        if not self._absolute_ready():
            self._update_gates(); return
        target_mm = float(target_mm)
        maximum_mm = self._saved_maximum_mm()
        if not 0.0 <= target_mm <= maximum_mm:
            self._update_gates(); return
        self._ctrl.goto(target_mm)
    def _goto_saved_maximum(self):
        if self._absolute_ready():
            self._goto_absolute(self._saved_maximum_mm())
        else:
            self._update_gates()
    def _is_ready(self):
        s = self._state; return self._connected and bool(s.get("valid")) and s.get("protocol") == "stage-v2" and not s.get("moving") and not s.get("pending") and not s.get("cooldown")
    def _on_connected(self):
        self._connected = True; self._state = {}; self._connect.setText("Disconnect"); self._status.setText("● Connected — waiting for fresh status; zero required"); self._update_gates()
    def _on_disconnected(self):
        if self._reference_dialog is not None:
            self._reference_dialog.reject()
        self._connected = False; self._state = {}; self._connect.setText("Connect"); self._status.setText("○ Disconnected"); self._position.setText("Estimated distance from imaging end: unknown"); self._reference.setText("Reference: unknown"); self._limit.setText("Maximum: unknown"); self._frequency_readout.setText("Speed: unknown"); self._update_gates()
    def _on_error(self, message):
        self._status.setText("⚠ " + str(message)[:120]); self._update_gates()
    def _on_state(self, state):
        self._state = dict(state or {})
        s = self._state
        valid = bool(s.get("valid"))
        legacy = bool(s.get("legacy"))
        if legacy:
            status = "⚠ Firmware update required (stage-v2)"
        else:
            if s.get("moving"):
                status = "● Moving"
            elif s.get("pending"):
                status = "⏳ Command pending"
            else:
                status = "● Ready" if valid else "○ Position unknown"
            if valid and not s.get("homed"):
                status += " — confirm imaging end"
            if s.get("message"):
                status += f"  {s['message']}"

        scale = int(s.get("stepsPerMm", 200) or 200) if isinstance(s.get("stepsPerMm", 200), int) else 200
        current_protocol = valid and s.get("protocol") == "stage-v2" and not legacy
        if current_protocol:
            status += f"  [{scale} pulses/mm]"
        self._status.setText(status)

        if not current_protocol:
            legacy = bool(s.get("legacy")) or (valid and isinstance(s.get("protocol"), str) and s.get("protocol") != "stage-v2")
            suffix = "unavailable until firmware update" if legacy else "unknown"
            self._position.setText(f"Estimated distance from imaging end: {suffix}")
            self._reference.setText(f"Reference: {suffix}")
            self._limit.setText(f"Maximum: {suffix}")
            self._frequency_readout.setText(f"Firmware frequency: {s['frequencyHz']} Hz" if isinstance(s.get("frequencyHz"), int) else "Speed: unknown")
            self._update_gates()
            return
        if valid and s.get("homed") and isinstance(s.get("steps"), int): self._position.setText(f"Estimated distance from imaging end: {s['steps'] / scale:g} mm")
        else: self._position.setText("Estimated distance from imaging end: unknown")
        self._reference.setText("Reference: " + ("set" if valid and s.get("homed") else "not set / position unknown"))
        if valid and isinstance(s.get("limit"), int) and s["limit"] > 0: self._limit.setText(f"Maximum: {s['limit'] / scale:g} mm left of imaging end")
        else: self._limit.setText("Maximum: not set")
        if valid and isinstance(s.get("frequencyHz"), int): self._frequency_readout.setText(f"Speed: {s['frequencyHz']} Hz, reported {s['frequencyHz'] / scale:g} mm/s max")
        else: self._frequency_readout.setText("Speed: unknown")
        if valid and isinstance(s.get("pulsesPerRev"), int) and not self._scale_dirty:
            idx = self._scale.findData(s["pulsesPerRev"]); self._scale.blockSignals(True); self._scale.setCurrentIndex(idx); self._scale.blockSignals(False)
        if valid and isinstance(s.get("directionAwayLevel"), bool) and not self._direction_dirty:
            idx = self._direction.findData(s["directionAwayLevel"]); self._direction.blockSignals(True); self._direction.setCurrentIndex(idx); self._direction.blockSignals(False)
        if valid and isinstance(s.get("limit"), int) and s["limit"] > 0 and not self._maximum_dirty: self._maximum.blockSignals(True); self._maximum.setValue(s["limit"] / scale); self._maximum.blockSignals(False)
        if s.get("message") == "Scale updated" and isinstance(s.get("pulsesPerRev"), int) and s["pulsesPerRev"] == self._scale.currentData(): self._scale_dirty = False
        if s.get("message") == "Direction updated" and isinstance(s.get("directionAwayLevel"), bool) and s["directionAwayLevel"] == self._direction.currentData(): self._direction_dirty = False
        if s.get("message") in {"Maximum saved", "Upper limit saved"}: self._maximum_dirty = False
        if valid and isinstance(s.get("pulsesPerRev"), int): cfg.imaging_stage.pulses_per_rev = s["pulsesPerRev"]
        if valid and isinstance(s.get("directionAwayLevel"), bool): cfg.imaging_stage.direction_away_level = s["directionAwayLevel"]
        if valid and isinstance(s.get("limit"), int): cfg.imaging_stage.maximum_mm = (s["limit"] / scale) if s["limit"] > 0 else 0.0
        self._update_gates()
    def _open_reference_dialog(self):
        if self._reference_dialog is not None:
            self._reference_dialog.raise_(); self._reference_dialog.activateWindow(); return
        if not self._is_ready():
            self._update_gates(); return
        dialog = QDialog(self)
        dialog.setWindowTitle("Set imaging reference")
        dialog.setModal(False)
        dialog.setWindowModality(Qt.NonModal)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        layout = QVBoxLayout(dialog)
        message = QLabel(
            "Manually position the stage at the right imaging end before continuing. "
            "The app cannot detect the endpoint. This records the current position "
            "as 0 and does not move the stage."
        )
        message.setWordWrap(True); layout.addWidget(message)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        set_button = buttons.addButton("Set current position to 0", QDialogButtonBox.AcceptRole)
        cancel = buttons.button(QDialogButtonBox.Cancel)
        cancel.setDefault(True); cancel.setAutoDefault(True); set_button.setAutoDefault(False)
        buttons.rejected.connect(dialog.reject)
        set_button.clicked.connect(lambda _checked=False: self._confirm_reference(dialog))
        layout.addWidget(buttons)
        self._reference_dialog = dialog
        dialog.finished.connect(lambda _result: self._clear_reference_dialog(dialog))
        dialog.show()

    def _confirm_reference(self, dialog):
        if dialog is not self._reference_dialog or not self._is_ready():
            dialog.reject(); return
        self._ctrl.send("zero")
        dialog.accept()

    def _clear_reference_dialog(self, dialog):
        if self._reference_dialog is dialog:
            self._reference_dialog = None
    def save_state(self):
        cfg.imaging_stage.com_port = self._port.currentText().strip(); cfg.imaging_stage.jog_mm = float(self._jog.value()); cfg.imaging_stage.frequency_hz = int(self._speed.currentData()); cfg.imaging_stage.fine_mm = float(self._fine_mm.value()); cfg.imaging_stage.medium_mm = float(self._medium_mm.value()); cfg.imaging_stage.coarse_mm = float(self._coarse_mm.value()); cfg.imaging_stage.slow_hz = int(self._slow_hz.value()); cfg.imaging_stage.normal_hz = int(self._normal_hz.value())


# ── Helpers ───────────────────────────────────────────────────────────────────

def _list_com_ports() -> list[str]:
    try:
        import serial.tools.list_ports as lp
        return [p.device for p in lp.comports()]
    except Exception:
        return []


def _com_ports_as_asrl() -> list[str]:
    """
    Convert available COM ports to VISA ASRL resource strings instantly.
    e.g. COM3 → ASRL3::INSTR
    No VISA timeout — derived purely from the OS port list.
    """
    import re
    result = []
    for port in _list_com_ports():
        m = re.search(r"(\d+)$", port)   # extract trailing number
        if m:
            result.append(f"ASRL{m.group(1)}::INSTR")
        else:
            result.append(port)   # fallback: keep as-is
    return result


def _list_visa_resources(prefixes=("GPIB", "USB")) -> list[str]:
    """
    Enumerate VISA resources.  Only GPIB and USB by default — ASRL (serial)
    scanning opens every COM port and waits for a timeout, which can take
    several minutes on machines with many ports.  Pass prefixes=("ASRL","GPIB","USB")
    to include serial ports when needed.
    """
    try:
        import pyvisa
        rm = pyvisa.ResourceManager()
        return [r for r in rm.list_resources() if any(r.startswith(p) for p in prefixes)]
    except Exception:
        return []


def _select_or_insert_combo_text(combo: QComboBox, text: str) -> None:
    text = str(text or "").strip()
    if not text:
        return
    idx = combo.findText(text)
    if idx < 0:
        combo.insertItem(0, text)
        idx = 0
    combo.setCurrentIndex(idx)


class _VisaScanWorker(QObject):
    """Runs pyvisa list_resources() in a background thread."""
    finished = Signal(list)   # emits list[str] of found resources

    def __init__(self, prefixes: tuple):
        super().__init__()
        self._prefixes = prefixes

    @Slot()
    def run(self):
        resources = _list_visa_resources(self._prefixes)
        self.finished.emit(resources)


def _status_label(text: str, tone: str) -> QLabel:
    lbl = QLabel(text)
    set_style_role(lbl, tone=tone, strong=True)
    return lbl


def _separator() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line


_SIDEBAR_ACTION_BUTTON_MIN_WIDTH = 64
_SIDEBAR_COMPACT_BUTTON_WIDTH = 32


def _set_sidebar_action_button_width(button: QPushButton, *, compact: bool = False) -> None:
    width = _SIDEBAR_COMPACT_BUTTON_WIDTH if compact else _SIDEBAR_ACTION_BUTTON_MIN_WIDTH
    button.setMinimumWidth(width)
    button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)


# ── Collapsible expander ──────────────────────────────────────────────────────

class _OptionalStatusLabel(QLabel):
    """Do not reserve space for empty readbacks; show every new message."""

    def __init__(self):
        super().__init__("")
        self.setWordWrap(True)
        self.hide()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self) -> None:
        self.setText("")


class _Expander(QWidget):
    """
    Collapsible section wrapper.

    Usage:
        content = SomeWidget()
        panel.addWidget(_Expander("Section Title", content))
    """

    def __init__(self, title: str, content: QWidget,
                 collapsed: bool = False, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(0)

        self._btn = QToolButton()
        self._btn.setText(title)
        self._btn.setAccessibleName(title)
        self._btn.setProperty("fluentRole", "sectionHeader")
        self._btn.setCheckable(True)
        self._btn.setChecked(not collapsed)
        self._btn.setArrowType(
            Qt.ArrowType.DownArrow if not collapsed else Qt.ArrowType.RightArrow
        )
        self._btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._content = content
        # Left indent so content feels nested under the header
        self._content.setContentsMargins(2, 2, 0, 4)

        lay.addWidget(self._btn)
        lay.addWidget(self._content)
        # Parent the content before showing it, or Qt briefly opens a separate
        # native window while the main instrument panel is being constructed.
        self._content.setVisible(not collapsed)

        self._btn.toggled.connect(self._on_toggle)

    @Slot(bool)
    def _on_toggle(self, checked: bool):
        self._content.setVisible(checked)
        self._btn.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )


# ── LF6 Section ───────────────────────────────────────────────────────────────

class _LF6Section(QWidget):
    _GENERAL_SETUPS = (
        ('LightField + PIXIS / CCD', 'lightfield'),
        ('Andor Shamrock + InGaAs CCD', 'andor_ingaas'),
        ('Andor Shamrock + Si CCD', 'andor_si'),
        ('WinSpec InGaAs + LightField spectrograph', 'winspec_ingaas'),
    )
    _ATTO1000_LABELS = {'lightfield': 'PIXIS — front exit',
                        'winspec_ingaas': 'InGaAs — side exit (Local WinUSB)'}

    def __init__(self, lf6_ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = lf6_ctrl
        self._real_andor = False
        self._last_andor_snapshot: dict = {}
        self._temperature_read_error = ""
        self._background_temperatures = {}
        self._pending_configuration = None
        self._capture_cache_error_device = None
        self._winspec_readback = None
        self._winspec_readback_time = None
        self._displayed_station = None
        self._build()
        self._wire()
        self._status_refresh_timer = QTimer(self)
        self._status_refresh_timer.setInterval(2000)
        self._status_refresh_timer.timeout.connect(self._update_winspec_temperature)
        self._status_refresh_timer.start()
        self._show_station(cfg.lf6.station_id)

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setObjectName("SpectrumConnectionSection")
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        self._station = QComboBox()
        self._station.addItem("Default / other station", "default")
        self._station.addItem("attoDRY1000 (shared spectrograph)", ATTO1000_STATION_ID)
        self._station.addItem("attoDRY2100 (split optical path)", "attodry2100")
        self._station.setCurrentIndex(max(0, self._station.findData(cfg.lf6.station_id)))
        self._station.setToolTip("Select the physical station on this PC. The 1000 uses one of the two cameras "
                                 "on a shared spectrograph. The 2100 also supports paired PIXIS and Andor acquisition.")
        self._station_label = QLabel("Physical station:")
        self._station_label.setBuddy(self._station)
        lay.addWidget(self._station_label)
        lay.addWidget(self._station)
        self._station.currentIndexChanged.connect(self._change_station)
        station_changed = getattr(self._ctrl, "station_changed", None)
        if station_changed is not None:
            station_changed.connect(self._show_station)

        backend_row = QHBoxLayout()
        lay.addWidget(QLabel("Measurement setup:"))
        self._backend = QComboBox()
        self._backend.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._backend.setMinimumContentsLength(22)
        backend_row.addWidget(self._backend, stretch=1)
        lay.addLayout(backend_row)
        self._setup_help = QLabel()
        self._setup_help.setWordWrap(True)
        self._setup_summary = QLabel()
        self._setup_summary.setWordWrap(True)
        lay.addWidget(self._setup_summary)
        self._advanced_content = QWidget()
        advanced_layout = QVBoxLayout(self._advanced_content)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.addWidget(self._setup_help)

        self._route_controls = QWidget()
        route_layout = QFormLayout(self._route_controls)
        self._optical_profile = QComboBox()
        self._optical_profile.setEditable(True)
        self._optical_profile.addItems(list(cfg.lf6.optical_profiles))
        self._optical_profile.setCurrentText(cfg.lf6.optical_profile)
        self._lf_route, self._winspec_route = QComboBox(), QComboBox()
        for combo in (self._lf_route, self._winspec_route):
            for label, value in [('Front (switchable)', 'front'), ('Side (switchable)', 'side'),
                                 ('Fixed front (no switching)', 'fixed_front'), ('Fixed side (no switching)', 'fixed_side')]:
                combo.addItem(label, value)
        self._winspec_route.addItem('Not installed', 'disabled')
        route_layout.addRow('Optical setup profile:', self._optical_profile)
        route_layout.addRow('LightField camera exit:', self._lf_route)
        route_layout.addRow('WinSpec detector exit:', self._winspec_route)
        self._route_controls.setToolTip('Saved for this setup. Disconnect LightField and WinSpec before editing. Fixed means a physically fixed exit, not an unreadable device.')
        advanced_layout.addWidget(self._route_controls)
        self._optical_profile.currentTextChanged.connect(self._load_optical_profile)
        self._load_optical_profile(cfg.lf6.optical_profile)

        self._legacy_winspec_settings = QWidget()
        legacy_layout = QVBoxLayout(self._legacy_winspec_settings)
        legacy_layout.setContentsMargins(0, 0, 0, 0)
        legacy_layout.setSpacing(4)
        winspec_row = QHBoxLayout()
        winspec_row.addWidget(QLabel("WinSpec XP host:"))
        self._winspec_host = QLineEdit(cfg.lf6.winspec_host)
        self._winspec_host.setToolTip("XP camera server address. Connect LightField first. WinSpec uses pixels until side-port calibration is available.")
        winspec_row.addWidget(self._winspec_host)
        self._winspec_port = QSpinBox()
        self._winspec_port.setRange(1, 65535)
        self._winspec_port.setValue(cfg.lf6.winspec_port)
        winspec_row.addWidget(self._winspec_port)
        legacy_layout.addLayout(winspec_row)
        acquisition_row = QHBoxLayout()
        acquisition_row.addWidget(QLabel('InGaAs acquisition:'))
        self._winspec_acquisition_backend = QComboBox()
        self._winspec_acquisition_backend.addItem('WinSpec', 'winspec')
        self._winspec_acquisition_backend.addItem('PVCAM (experimental)', 'pvcam')
        self._winspec_acquisition_backend.addItem('Local WinUSB — 1D acquisition (experimental)', 'winusb_local')
        self._winspec_acquisition_backend.setCurrentIndex(max(0, self._winspec_acquisition_backend.findData(cfg.lf6.winspec_acquisition_backend)))
        self._winspec_acquisition_backend.setToolTip(
            'Disconnect InGaAs before changing. WinSpec and PVCAM use the XP service. '
            'Local WinUSB acquires 1D spectra on this PC while LightField controls the spectrograph. '
            'Spectra use nm within the range of a matching saved calibration, or detector pixels 1–512 '
            'when no calibration applies. Temperature is unverified.'
        )
        acquisition_row.addWidget(self._winspec_acquisition_backend)
        legacy_layout.addLayout(acquisition_row)
        self._winspec_start_acceleration = QCheckBox('Enable WinSpec Start acceleration (experimental)')
        self._winspec_start_acceleration.setChecked(cfg.lf6.winspec_start_acceleration)
        self._winspec_start_acceleration.setToolTip(
            'Applies when connecting WinSpec. The first capture and captures after settings changes '
            'use a full Start; matching continuous captures can start faster. Disabled by default.')
        legacy_layout.addWidget(self._winspec_start_acceleration)
        advanced_layout.addWidget(self._legacy_winspec_settings)

        row = QHBoxLayout()
        self._mock_chk = QCheckBox("Use mock (no hardware)")
        self._mock_chk.setChecked(True)
        self._mock_chk.setToolTip(
            "When checked, a software mock is used instead of the real LF6.\n"
            "Useful for UI testing without the spectrometer connected."
        )
        row.addWidget(self._mock_chk)
        advanced_layout.addLayout(row)
        self._advanced_expander = _Expander('Advanced connection settings', self._advanced_content, collapsed=True)

        btn_row = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._disconnect_btn)
        lay.addLayout(btn_row)

        self._status = _status_label("Disconnected", 'muted')
        self._status.setWordWrap(True)
        lay.addWidget(self._status)
        self._connections_status = QLabel("Online: none")
        self._connections_status.setWordWrap(True)
        self._connections_status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        advanced_layout.addWidget(self._connections_status)
        self._connection_summary = QLabel()
        self._connection_summary.setWordWrap(True)
        lay.addWidget(self._connection_summary)
        lay.addWidget(self._advanced_expander)

        detector_row = QHBoxLayout()
        self._temperature = QLabel("Detector: N/A")
        self._temperature.setWordWrap(True)
        self._temperature.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self._temperature_refresh = QPushButton("Read temperature")
        self._temperature_refresh.setEnabled(False)
        self._warm_acquisition = QPushButton("Allow warm acquisition")
        self._warm_acquisition.setCheckable(True)
        self._warm_acquisition.setEnabled(False)
        self._warm_acquisition.setVisible(False)
        self._cooler = QCheckBox("Cooler")
        self._cooler.setChecked(bool(cfg.lf6.andor_cooler_on_connect))
        self._cooler.setEnabled(False)
        detector_row.addWidget(self._temperature)
        detector_row.addWidget(self._temperature_refresh)
        detector_row.addWidget(self._warm_acquisition)
        detector_row.addWidget(self._cooler)
        lay.addLayout(detector_row)
        self._temperature_detail = _OptionalStatusLabel()
        self._temperature_monitor = _OptionalStatusLabel()
        lay.addWidget(self._temperature_detail)
        lay.addWidget(self._temperature_monitor)
        self._acquisition_condition = QLabel()
        self._acquisition_condition.setWordWrap(True)
        lay.addWidget(self._acquisition_condition)

        self._andor_group = self._build_andor_controls()
        self._andor_group.setVisible(False)
        # Detailed controls live in Spectrum. The hidden widgets receive
        # existing status updates for this connection panel.

        self._exp_combo = QComboBox()
        self._exp_combo.setPlaceholderText("Saved experiments")
        self._exp_combo.setToolTip("LightField experiments available on the connected spectrometer.")
        self._exp_combo.setEnabled(False)
        advanced_layout.addWidget(self._exp_combo)

    def _build_andor_controls(self) -> QGroupBox:
        group = QGroupBox("Andor controls")
        form = QFormLayout(group)
        form.setContentsMargins(6, 8, 6, 6)
        form.setSpacing(4)

        self._andor_identity = QLabel("Camera: —\nShamrock: —")
        self._andor_identity.setWordWrap(True)
        form.addRow("Hardware:", self._andor_identity)

        self._andor_wavelength = QDoubleSpinBox()
        self._andor_wavelength.setRange(0.0, 5000.0)
        self._andor_wavelength.setDecimals(2)
        self._andor_wavelength.setSuffix(" nm")
        form.addRow("Center wavelength:", self._andor_wavelength)

        self._andor_grating = QSpinBox()
        self._andor_grating.setRange(1, 32)
        form.addRow("Grating:", self._andor_grating)

        self._andor_slit = QDoubleSpinBox()
        self._andor_slit.setRange(1.0, 5000.0)
        self._andor_slit.setDecimals(1)
        self._andor_slit.setSuffix(" µm")
        form.addRow("Input slit:", self._andor_slit)

        self._andor_spec_shutter = QComboBox()
        self._andor_spec_shutter.addItems(
            ["unchanged", "closed", "opened", "bnc"]
        )
        self._andor_spec_shutter.setCurrentText(
            str(getattr(cfg.lf6, "andor_shamrock_shutter_mode", "unchanged"))
        )
        form.addRow("Shamrock shutter:", self._andor_spec_shutter)

        self._andor_target_temperature = QDoubleSpinBox()
        self._andor_target_temperature.setRange(-120.0, 30.0)
        self._andor_target_temperature.setDecimals(1)
        self._andor_target_temperature.setSuffix(" °C")
        form.addRow("Temperature target:", self._andor_target_temperature)

        self._andor_fan = QComboBox()
        self._andor_fan.addItems(["full", "low", "off"])
        form.addRow("Fan:", self._andor_fan)

        self._andor_read_mode = QComboBox()
        self._andor_read_mode.addItem("1D spectrum (FVB)", "fvb")
        self._andor_read_mode.addItem("2D full sensor", "image")
        form.addRow("Sensor mode:", self._andor_read_mode)

        binning_row = QHBoxLayout()
        self._andor_hbin = QSpinBox()
        self._andor_hbin.setRange(1, 32)
        self._andor_vbin = QSpinBox()
        self._andor_vbin.setRange(1, 32)
        binning_row.addWidget(QLabel("H"))
        binning_row.addWidget(self._andor_hbin)
        binning_row.addWidget(inline_divider())
        binning_row.addWidget(QLabel("V"))
        binning_row.addWidget(self._andor_vbin)
        form.addRow("Full-sensor binning:", binning_row)

        self._andor_temperature_status = QLabel("Cooling status: —")
        self._andor_temperature_status.setWordWrap(True)
        form.addRow("", self._andor_temperature_status)

        self._andor_calibration = QLabel("Stored calibration: not read")
        self._andor_calibration.setWordWrap(True)
        self._andor_calibration.setToolTip(
            "Reads the wavelength mapping derived from coefficients already stored "
            "in the Shamrock. The app never fits or overwrites them."
        )
        form.addRow("", self._andor_calibration)

        action_row = QHBoxLayout()
        self._andor_refresh = QPushButton("Refresh all")
        self._andor_apply = QPushButton("Apply + verify")
        action_row.addWidget(self._andor_refresh)
        action_row.addWidget(self._andor_apply)
        form.addRow("", action_row)

        self._andor_diagnostics = QPushButton("View diagnostics")
        form.addRow("", self._andor_diagnostics)

        return group

    def _wire(self):
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(lambda: self._ctrl.disconnect_instrument())
        self._ctrl.connected.connect(self._on_connected)
        self._ctrl.disconnected.connect(self._on_disconnected)
        self._ctrl.error.connect(self._on_error)
        acquisition_readback = getattr(self._ctrl, 'acquisition_settings_readback', None)
        if acquisition_readback is not None:
            acquisition_readback.connect(self._on_detector_acquisition_readback)
        read_temperature = getattr(self._ctrl, "read_temperature", None)
        if callable(read_temperature):
            self._temperature_refresh.clicked.connect(self._request_temperature)
        self._warm_acquisition.toggled.connect(self._on_warm_acquisition_toggled)
        override_changed = getattr(self._ctrl, "temperature_override_changed", None)
        if override_changed is not None:
            override_changed.connect(self._on_temperature_override_changed)
        self._cooler.toggled.connect(self._on_cooler_toggled)
        temperature_ready = getattr(self._ctrl, "temperature_ready", None)
        if temperature_ready is not None:
            temperature_ready.connect(self._on_temperature_ready)
        snapshot_ready = getattr(self._ctrl, "temperature_snapshot_ready", None)
        if snapshot_ready is not None:
            snapshot_ready.connect(self._on_temperature_snapshot)
        monitor_state = getattr(self._ctrl, "temperature_monitor_state", None)
        if monitor_state is not None:
            monitor_state.connect(self._on_temperature_monitor_state)
        cooler_changed = getattr(self._ctrl, "cooler_changed", None)
        if cooler_changed is not None:
            cooler_changed.connect(self._on_cooler_changed)
        andor_status = getattr(self._ctrl, "andor_status_ready", None)
        if andor_status is not None:
            andor_status.connect(self._on_andor_status)
        andor_applied = getattr(self._ctrl, "andor_controls_applied", None)
        if andor_applied is not None:
            andor_applied.connect(self._on_andor_controls_applied)
        follow_actual_center(self._ctrl, self._andor_wavelength)
        self._andor_refresh.clicked.connect(self._refresh_andor_status)
        self._andor_apply.clicked.connect(self._apply_andor_controls)
        self._andor_diagnostics.clicked.connect(self._show_andor_diagnostics)
        self._backend.currentIndexChanged.connect(self._update_connection_actions)
        self._backend.activated.connect(self._on_setup_selected)
        self._mock_chk.toggled.connect(self._update_connection_actions)
        self._lf_route.currentIndexChanged.connect(self._update_connection_actions)
        self._winspec_route.currentIndexChanged.connect(self._update_connection_actions)
        self._winspec_acquisition_backend.currentIndexChanged.connect(self._update_connection_actions)
        lock_signal = getattr(self._ctrl, "switching_lock_changed", None)
        if lock_signal is not None:
            lock_signal.connect(self._update_connection_actions)
        state_signal = getattr(self._ctrl, "state_changed", None)
        if state_signal is not None:
            state_signal.connect(self._on_active_setup_state)
        background_signal = getattr(self._ctrl, "backend_temperature_snapshot", None)
        if background_signal is not None:
            background_signal.connect(self._on_background_temperature)

    @Slot(int)
    def _on_setup_selected(self, _index):
        if self._station.currentData() == ATTO1000_STATION_ID:
            return
        route = getattr(self._ctrl, 'select_setup_path', None)
        if callable(route):
            route(self._backend.currentData(), use_mock=self._mock_chk.isChecked())

    def _on_background_temperature(self, payload):
        backend, snapshot = payload
        if snapshot:
            self._background_temperatures[backend] = snapshot
            self._update_connection_actions()

    @Slot(object)
    def _on_active_setup_state(self, state):
        # Scan activation emits READY without a connected notification. Keep
        # this display-only: connected handlers can schedule SDK refreshes.
        if (getattr(state, 'value', state) != 'READY'
                or not bool(getattr(self._ctrl, 'spectrum_actions_blocked', False))
                or not bool(getattr(self._ctrl, 'is_connected', False))):
            return
        self._update_connection_actions()
        active = self._ctrl.backend
        index = self._backend.findData(active)
        label = self._backend.itemText(index) if index >= 0 else active
        route = (getattr(self._ctrl, 'identity', {}) or {}).get('output_route')
        self._status.setText(f'In use: {label}' + (f' · Exit: {route}' if route else ''))

    def _show_station(self, station_id):
        with QSignalBlocker(self._station):
            self._station.setCurrentIndex(max(0, self._station.findData(station_id)))
        station_id = self._station.currentData()
        if self._displayed_station != station_id:
            named_station = station_id == ATTO1000_STATION_ID
            with QSignalBlocker(self._mock_chk):
                if named_station:
                    self._other_station_mock = self._mock_chk.isChecked()
                    self._mock_chk.setChecked(False)
                elif self._displayed_station == ATTO1000_STATION_ID:
                    self._mock_chk.setChecked(self._other_station_mock)
            self._mock_chk.setVisible(not named_station)
            self._displayed_station = station_id
            options = ([(self._ATTO1000_LABELS[backend], backend) for backend in ATTO1000_BACKENDS]
                       if named_station else self._GENERAL_SETUPS)
            preferred = self._backend.currentData() or cfg.lf6.backend
            with QSignalBlocker(self._backend):
                self._backend.clear()
                for label, backend in options:
                    self._backend.addItem(label, backend)
                self._backend.setCurrentIndex(max(0, self._backend.findData(preferred)))
            self._backend.setToolTip(
                'The selected camera uses its assigned LightField exit when you connect or use the setup.'
                if named_station else
                'Choose a detector and spectrograph, then connect. Selecting a real setup routes MFF101 '
                'when automatic routing is enabled. PIXIS and WinSpec share a LightField session.'
            )
            self._route_controls.setVisible(not named_station)
            self._legacy_winspec_settings.setVisible(not named_station)
        self._update_connection_actions()

    def _change_station(self, _index):
        change = getattr(self._ctrl, "set_station", None)
        if callable(change):
            change(self._station.currentData())
        self._show_station(cfg.lf6.station_id)

    def _selected_winspec_backend(self):
        if self._station.currentData() == ATTO1000_STATION_ID:
            return cfg.lf6.effective_winspec_acquisition_backend
        return self._winspec_acquisition_backend.currentData()

    def _update_connection_actions(self, *_args):
        locked = self._pending_configuration is not None or bool(getattr(self._ctrl, "switching_locked", False))
        self._station.setEnabled(not locked and callable(getattr(self._ctrl, "set_station", None)))
        connected = bool(getattr(self._ctrl, "is_connected", False))
        active = getattr(self._ctrl, "backend", "")
        if connected and bool(getattr(self._ctrl, 'spectrum_actions_blocked', False)):
            index = self._backend.findData(active)
            if index >= 0 and index != self._backend.currentIndex():
                blocked = self._backend.blockSignals(True)
                self._backend.setCurrentIndex(index)
                self._backend.blockSignals(blocked)
                # A previous detector's temperature must not follow the setup
                # label to the next detector. Idle polling fills these again.
                self._winspec_readback = None
                self._winspec_readback_time = None
                self._temperature.setText('Detector: N/A')
                set_style_role(self._temperature, 'text')
                self._temperature_detail.clear()
                self._temperature_monitor.clear()
        online = tuple(getattr(self._ctrl, "connected_backends", ()))
        named_station = self._station.currentData() == ATTO1000_STATION_ID
        self._route_controls.setEnabled(not named_station and not locked
                                        and not any(key in online for key in ('lightfield', 'winspec_ingaas')))
        selected = self._backend.currentData()
        local_winusb = self._selected_winspec_backend() == 'winusb_local'
        self._winspec_host.setEnabled(not locked and "winspec_ingaas" not in online and not local_winusb)
        self._winspec_port.setEnabled(not locked and "winspec_ingaas" not in online and not local_winusb)
        self._winspec_acquisition_backend.setEnabled(not named_station and not locked and 'winspec_ingaas' not in online)
        self._winspec_start_acceleration.setEnabled(
            not named_station and not locked and 'winspec_ingaas' not in online
            and self._winspec_acquisition_backend.currentData() == 'winspec')
        self._backend.setEnabled(not locked)
        self._connect_btn.setText("Use setup" if selected in online else "Connect")
        if named_station and selected in online:
            self._connect_btn.setToolTip("Select this detector and apply its assigned spectrograph exit.")
        else:
            self._connect_btn.setToolTip("Switch to this setup" if selected in online else "Connect the devices required by the selected measurement setup")
        self._connect_btn.setEnabled(not locked and (named_station or not connected or selected != active))
        self._mock_chk.setEnabled(not named_station and not locked and selected not in online)
        self._disconnect_btn.setEnabled(not locked and connected)
        self._disconnect_btn.setText("Disconnect")
        self._disconnect_btn.setToolTip("Disconnect the current device. For Andor, this closes both camera and spectrograph. Use Spectrum → Andor controls to disconnect only Shamrock.")
        labels = {self._backend.itemData(i): self._backend.itemText(i) for i in range(self._backend.count())}
        simulation = (str((getattr(self._ctrl, 'identity', {}) or {}).get('backend', '')).startswith('mock_')
                      if selected == active and connected else self._mock_chk.isChecked() and selected not in online)
        if selected in ('lightfield', 'winspec_ingaas'):
            if named_station:
                route = cfg.lf6.effective_output_route(selected).capitalize()
                if selected == 'winspec_ingaas':
                    route += ' · Local WinUSB'
                setup_help = 'Shared LightField spectrograph · PIXIS at the front exit · InGaAs at the side exit via Local WinUSB'
            else:
                route = self._winspec_route.currentText() if selected == 'winspec_ingaas' else self._lf_route.currentText()
                setup_help = (f'Shared spectrograph · PIXIS: {self._lf_route.currentText()} '
                              f'· InGaAs: {self._winspec_route.currentText()}')
            self._setup_help.setText(('Simulation mode — no hardware.\n' if simulation else '') + setup_help)
            requirements = [('LightField spectrograph', 'lightfield')]
            if selected == 'winspec_ingaas':
                requirements.append(('Local USB InGaAs' if local_winusb else 'XP WinSpec InGaAs', 'winspec_ingaas'))
            else:
                requirements.append(('PIXIS / CCD via LightField', 'lightfield'))
        else:
            self._setup_help.setText(('Simulation mode — no hardware.\n' if simulation else '') + 'Shamrock spectrograph and the selected Andor detector.')
            requirements = [('Andor Shamrock', selected), ('Andor detector', selected)]
        self._connections_status.setText('\n'.join(
            f'{name}: {"Connected" if key in online else "Not connected"}' for name, key in requirements)
            + '\nActive setup: ' + (labels.get(active, active) if connected else 'none'))
        short_labels = {'lightfield': 'LightField / PIXIS', 'winspec_ingaas': 'WinSpec InGaAs',
                        'andor_si': 'Andor Si', 'andor_ingaas': 'Andor InGaAs'}
        if named_station:
            short_labels['winspec_ingaas'] = 'Local USB InGaAs'
        self._setup_summary.setText(
            ('Simulation · ' if simulation else '') +
            (f'Exit: {route}' if selected in ('lightfield', 'winspec_ingaas') else 'Shamrock + Andor detector'))
        summary = ['Active: ' + (short_labels.get(active, active) if connected else 'none')]
        if online:
            summary.append('Online: ' + ', '.join(short_labels.get(key, key) for key in online))
        for key, snapshot in self._background_temperatures.items():
            if key in online and key != active:
                detail = ("temperature read failed" if "error" in snapshot else
                          f"{float(snapshot['temperature_c']):.1f} °C · Cooler {'on' if snapshot.get('cooler_on') else 'off'}")
                self._connections_status.setText(self._connections_status.text() + f"\n{labels.get(key, key)}: {detail}")
                summary.append(f"{short_labels.get(key, key)}: {detail}")
        self._connection_summary.setText('\n'.join(summary))
        self._connection_summary.setToolTip(self._connections_status.text())
        winspec = selected == 'winspec_ingaas'
        self._acquisition_condition.setVisible(winspec)
        self._cooler.setVisible(self._real_andor)
        self._temperature_refresh.setVisible(self._real_andor or winspec)
        if not winspec:
            self._sync_warm_acquisition(False, False, False)
        if winspec:
            self._update_winspec_temperature()

    def _temperature_gates(self):
        """Return (paused, switching) for the temperature widgets.

        The controller's own idle read holds the setup busy for a moment. That is
        not a measurement, so it must not blink the labels and buttons.
        """
        ctrl = self._ctrl
        own_read = getattr(ctrl, 'temperature_read_in_flight', False) is True
        paused = bool(getattr(ctrl, 'temperature_monitor_paused', False) or getattr(ctrl, 'is_busy', False))
        switching = bool(getattr(ctrl, 'switching_locked', False))
        if own_read:
            paused = switching = False
        return paused, self._pending_configuration is not None or switching

    def _update_winspec_temperature(self):
        """Refresh only changed temperature fields; never query hardware here."""
        if self._backend.currentData() != 'winspec_ingaas':
            return
        identity = getattr(self._ctrl, 'identity', {}) or {}
        active_winspec = (getattr(self._ctrl, 'is_connected', False)
                          and getattr(self._ctrl, 'backend', None) == 'winspec_ingaas')
        if (identity.get('acquisition_backend') == 'winusb_local'
                or not active_winspec and self._selected_winspec_backend() == 'winusb_local'):
            self._update_local_winusb_temperature(identity if active_winspec else {})
            return
        import math
        connected = bool(getattr(self._ctrl, 'is_connected', False)) and self._ctrl.backend == 'winspec_ingaas'
        paused, locked = self._temperature_gates()
        self._temperature_refresh.setEnabled(connected and not paused and not locked)
        self._sync_warm_acquisition(False, False, False)
        data = self._winspec_readback or {}
        age = ((datetime.now(timezone.utc) - self._winspec_readback_time).total_seconds()
               if self._winspec_readback_time else float('inf'))
        value = data.get('temperature_c')
        valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        locked_temp = data.get('temperature_status') == 'Locked'
        temperature = f'InGaAs: {value:.1f} °C · {"Locked" if locked_temp else "Not locked"}' if valid else 'InGaAs: —'
        detail = f'Setpoint: {data.get("temperature_setpoint_c", "—")} °C' if valid else ''
        tooltip = (f'Last idle read: {self._winspec_readback_time.astimezone().strftime("%H:%M:%S")}'
                   if self._winspec_readback_time else 'No idle temperature reading yet')
        tone = 'muted'
        if not connected:
            temperature, detail, monitor = 'InGaAs temperature: unavailable', '', ''
            condition = 'Select and connect this setup first'
        elif paused:
            monitor = 'Measurement in progress · Refresh paused'
            condition = 'Measuring; showing last idle reading'
        elif age > 15 or 'error' in data or not valid:
            temperature, detail = 'InGaAs temperature: no fresh readback', ''
            monitor = 'Waiting for idle temperature readback'
            condition = 'Fresh temperature required before acquisition'
        else:
            monitor = 'Idle refresh: 10 s'
            tone = 'success' if locked_temp else 'warning'
            allowed = value <= -100 or locked_temp
            condition = 'Temperature satisfied; rechecked at acquisition' if allowed else 'Blocked: requires Locked or <= -100 C'
        for label, text in ((self._temperature, temperature), (self._temperature_detail, detail),
                            (self._temperature_monitor, monitor), (self._acquisition_condition, 'Acquisition: ' + condition)):
            if label.text() != text:
                label.setText(text)
        if self._temperature_monitor.toolTip() != tooltip:
            self._temperature_monitor.setToolTip(tooltip)
        set_style_role(self._temperature, 'text', tone=tone, strong=True)

    _WARM_ACQUISITION_TIP = (
        'Lets manual Spectrum acquisitions run while the detector is not yet at its target. '
        'Scans and other unattended runs stay blocked. Switches off by itself when the detector '
        'reaches its target, and on reconnect. Frames taken this way are marked manual_override.')

    def _sync_warm_acquisition(self, visible, enabled, checked, tip=''):
        """Write the override button's state, touching only what changed."""
        button = self._warm_acquisition
        if button.isHidden() == visible:
            button.setVisible(visible)
        if button.isEnabled() != enabled:
            button.setEnabled(enabled)
        if button.isChecked() != checked:
            blocked = button.blockSignals(True)
            button.setChecked(checked)
            button.blockSignals(blocked)
        if button.toolTip() != tip:
            button.setToolTip(tip)

    @Slot(bool)
    def _on_warm_acquisition_toggled(self, on):
        request = getattr(self._ctrl, 'set_temperature_override', None)
        if callable(request):
            request(bool(on))
        self._update_winspec_temperature()

    @Slot(bool)
    def _on_temperature_override_changed(self, active):
        """The setup's actual answer, which may refuse the request."""
        if self._warm_acquisition.isChecked() != bool(active):
            blocked = self._warm_acquisition.blockSignals(True)
            self._warm_acquisition.setChecked(bool(active))
            self._warm_acquisition.blockSignals(blocked)
        self._update_winspec_temperature()

    def _update_local_winusb_temperature(self, identity):
        import math
        connected = (bool(getattr(self._ctrl, 'is_connected', False))
                     and identity.get('acquisition_backend') == 'winusb_local')
        supported = connected and identity.get('supports_temperature_readout') is True
        paused, switching = self._temperature_gates()
        self._temperature_refresh.setEnabled(supported and not paused and not switching)
        refresh_tip = ('Read temperature now. Automatic idle monitoring pauses during acquisition.'
                       if supported else '')
        if self._temperature_refresh.toolTip() != refresh_tip:
            self._temperature_refresh.setToolTip(refresh_tip)
        gated = supported and identity.get('temperature_policy') == 'locked_at_setpoint'
        self._sync_warm_acquisition(gated, gated and not paused and not switching,
                                    gated and self._warm_acquisition.isChecked(),
                                    self._WARM_ACQUISITION_TIP if gated else '')
        temperature = 'InGaAs temperature: unverified'
        tone = 'muted'
        detail = 'Cooling is not controlled by the local backend'
        monitor = 'Local WinUSB · experimental'
        tooltip = ''
        locked_at_setpoint = False
        if supported:
            data = self._winspec_readback or {}
            monitor = 'Measurement in progress · Refresh paused' if paused else 'Automatic idle refresh'
            if 'error' in data:
                tooltip = str(data['error'])
                if not paused:
                    monitor = 'Controller temperature read failed'
                    tone = 'danger'
            elif (data.get('acquisition_backend') == 'winusb_local' and data.get('temperature_protocol') == 1
                    and self._winspec_readback_time is not None
                    and (datetime.now(timezone.utc) - self._winspec_readback_time).total_seconds() <= 15):
                status = data.get('temperature_status')
                estimate = data.get('temperature_estimate_c')
                # Only a runtime that writes the cooling target reports one. Without
                # it the controller regulates, and locks, at its power-on value.
                setpoint = data.get('temperature_setpoint_c')
                programmed = type(setpoint) in (int, float) and math.isfinite(setpoint)
                if programmed:
                    detail = f'Setpoint {setpoint:.1f} °C written at session start'
                if status == 'Locked' and programmed:
                    tone = 'success'
                    locked_at_setpoint = True
                    temperature = f'InGaAs Locked at setpoint {setpoint:.1f} °C'
                    if type(estimate) in (int, float) and math.isfinite(estimate):
                        temperature += f' · reading {estimate:.1f} °C'
                elif status == 'Locked':
                    tone = 'warning'
                    temperature = 'InGaAs lock flag set · setpoint not programmed'
                    detail = 'This runtime does not write the cooling target; the lock may be near -25 °C'
                    factory_default = data.get('factory_default_c')
                    if type(factory_default) in (int, float) and math.isfinite(factory_default):
                        detail += f' (factory target {factory_default:.1f} °C)'
                elif status == 'Range endpoint':
                    tone = 'warning'
                    limit = data.get('temperature_range_limit_c')
                    if limit == -25.0:
                        temperature = 'InGaAs Unlocked · warm limit (≈ -25 °C or warmer)'
                    elif limit == -152.0:
                        temperature = 'InGaAs Unlocked · cold limit (≈ -152 °C or colder)'
                    else:
                        temperature = 'InGaAs Unlocked · controller reading at range endpoint'
                elif status == 'Unlocked' and type(estimate) in (int, float) and math.isfinite(estimate):
                    tone = 'warning'
                    temperature = f'InGaAs Unlocked · controller estimate {estimate:.1f} °C'
                    if programmed:
                        temperature += f' → {setpoint:.1f} °C'
            elif not paused:
                monitor = 'Waiting for an idle native session and fresh controller readback'
        set_style_role(self._temperature, 'text', tone='muted' if paused else tone, strong=True)
        for label, text in ((self._temperature, temperature), (self._temperature_detail, detail),
                            (self._temperature_monitor, monitor)):
            if label.text() != text:
                label.setText(text)
        if self._temperature_monitor.toolTip() != tooltip:
            self._temperature_monitor.setToolTip(tooltip)
        recipe = ('manual exposure and accumulation' if identity.get('max_accumulations')
                  else '100 ms single frame' if connected else '1D acquisition')
        policy = identity.get('temperature_policy')
        if policy == 'locked_at_setpoint':
            condition = ('temperature satisfied; rechecked at each exposure' if locked_at_setpoint
                         else 'manual acquisition allowed while warm; scans still require the detector at setpoint'
                         if self._warm_acquisition.isChecked()
                         else 'requires Locked at setpoint; checked at each exposure')
        elif policy == 'monitor_only':
            condition = 'temperature recorded, not enforced'
        else:
            condition = 'temperature unverified'
        condition_text = f'Acquisition: {recipe} · {condition}'
        if self._acquisition_condition.text() != condition_text:
            self._acquisition_condition.setText(condition_text)

    @Slot()
    def _on_connect(self):
        if self._station.currentData() != ATTO1000_STATION_ID:
            if self._route_controls.isEnabled():
                name = self._optical_profile.currentText().strip() or 'Custom setup'
                cfg.lf6.optical_profiles[name] = {'lightfield': self._lf_route.currentData(),
                                                 'winspec_ingaas': self._winspec_route.currentData()}
                cfg.lf6.optical_profile = name
            cfg.lf6.winspec_host = self._winspec_host.text().strip()
            cfg.lf6.winspec_port = self._winspec_port.value()
            cfg.lf6.winspec_acquisition_backend = self._winspec_acquisition_backend.currentData()
            cfg.lf6.winspec_start_acceleration = (
                self._winspec_start_acceleration.isChecked()
                and cfg.lf6.winspec_acquisition_backend == 'winspec')
            cfg.save()
        self._status.setText("Connecting…")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        self._connect_btn.setEnabled(False)
        self._backend.setEnabled(False)
        self._mock_chk.setEnabled(False)
        target = self._backend.currentData()
        use_mock = self._station.currentData() != ATTO1000_STATION_ID and self._mock_chk.isChecked()
        if target == 'winspec_ingaas' and not use_mock and 'lightfield' not in tuple(getattr(self._ctrl, 'connected_backends', ())):
            self._pending_configuration = target
            target = 'lightfield'
        self._ctrl.connect_instrument(
            use_mock=use_mock,
            backend=target,
        )

    def _load_optical_profile(self, name):
        profile = cfg.lf6.optical_profiles.get(name)
        if profile:
            for combo, key in ((self._lf_route, 'lightfield'), (self._winspec_route, 'winspec_ingaas')):
                combo.setCurrentIndex(max(0, combo.findData(profile.get(key, 'disabled'))))

    @Slot(list)
    def _on_connected(self, experiments: list):
        self._capture_cache_error_device = None
        active = getattr(self._ctrl, "backend", "")
        if self._pending_configuration == 'winspec_ingaas' and active == 'lightfield':
            self._status.setText('LightField connected; connecting InGaAs…')
            # Other panels queue their initial optics refresh on this signal.
            # Let that request run, then wait for its connection/settings lock.
            QTimer.singleShot(50, self._continue_configuration)
            return
        index = self._backend.findData(active)
        if index >= 0:
            self._backend.blockSignals(True)
            self._backend.setCurrentIndex(index)
            self._backend.blockSignals(False)
        self._winspec_readback = None
        self._winspec_readback_time = None
        self._last_andor_snapshot = {}
        self._temperature.setText("Detector: N/A")
        set_style_role(self._temperature, 'text')
        self._temperature_detail.clear()
        self._temperature_monitor.clear()
        identity = getattr(self._ctrl, "identity", {}) or {}
        self._mock_chk.blockSignals(True)
        self._mock_chk.setChecked(str(identity.get('backend', '')).startswith('mock_'))
        self._mock_chk.blockSignals(False)
        role = str(identity.get("camera_role", "")).strip()
        self._show_connected_status(identity)
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        self._backend.setEnabled(False)
        self._mock_chk.setEnabled(False)
        self._exp_combo.setEnabled(bool(experiments))
        self._exp_combo.clear()
        self._exp_combo.addItems(experiments)
        real_andor = str(identity.get("backend", "")) == "andor_sdk2"
        self._real_andor = real_andor
        self._andor_group.setVisible(False)
        self._temperature_refresh.setEnabled(real_andor)
        self._cooler.setEnabled(real_andor)
        role_key = role.lower() if role.lower() in {"si", "ingaas"} else "ingaas"
        self._andor_target_temperature.setValue(
            float(
                getattr(
                    cfg.lf6,
                    f"andor_{role_key}_temperature_c",
                    cfg.lf6.andor_temperature_c,
                )
            )
        )
        self._andor_fan.setCurrentText(
            str(
                getattr(
                    cfg.lf6,
                    f"andor_{role_key}_fan_mode",
                    cfg.lf6.andor_fan_mode,
                )
            )
        )
        read_temperature = getattr(self._ctrl, "read_temperature", None)
        if real_andor and callable(read_temperature):
            read_temperature()
        if real_andor and identity.get("shamrock_connected", True):
            QTimer.singleShot(0, self._refresh_andor_status)
        self._update_connection_actions()

    def _show_connected_status(self, identity):
        serial = str(identity.get("camera_serial", "")).strip()
        role = str(identity.get("camera_role", "")).strip()
        detail = ""
        if identity.get("backend") == "winspec_ingaas":
            acquisition = {'pvcam': 'PVCAM', 'winusb_local': 'Local WinUSB'}.get(identity.get('acquisition_backend'), 'WinSpec')
            detail = f" · {acquisition} InGaAs + LightField · Exit: {identity.get('output_route', identity.get('required_output_port', 'unknown'))} · Raw pixel data"
        elif role in {"si", "ingaas"}:
            detail = f" · Shamrock + {role.upper()} CCD"
        if serial:
            detail += f" · S/N {serial}"
        model = str(identity.get("camera_model", "")).strip()
        if model:
            detail += f" · {model}"
        self._status.setText(f"Connected{detail}")
        warnings = identity.get("connection_warnings", [])
        if isinstance(warnings, list) and warnings:
            self._status.setToolTip("\n".join(str(item) for item in warnings))
        else:
            self._status.setToolTip("")
        set_style_role(self._status, 'text', tone='success', strong=True)

    def _continue_configuration(self):
        if self._pending_configuration != 'winspec_ingaas':
            return
        if bool(getattr(self._ctrl, 'switching_locked', False)):
            QTimer.singleShot(50, self._continue_configuration)
            return
        self._pending_configuration = None
        self._ctrl.connect_instrument(use_mock=False, backend='winspec_ingaas')

    @Slot()
    def _on_disconnected(self):
        self._pending_configuration = None
        self._capture_cache_error_device = None
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)
        self._status.setToolTip("")
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._backend.setEnabled(True)
        self._mock_chk.setEnabled(True)
        self._exp_combo.setEnabled(False)
        self._exp_combo.clear()
        self._temperature.setText("Detector: N/A")
        set_style_role(self._temperature, 'text')
        self._temperature_detail.clear()
        self._temperature_monitor.clear()
        self._temperature_read_error = ""
        self._last_andor_snapshot = {}
        self._real_andor = False
        self._andor_group.setVisible(False)
        self._temperature_refresh.setEnabled(False)
        self._sync_warm_acquisition(False, False, False)
        self._cooler.setEnabled(False)

        self._update_connection_actions()

    @Slot(str)
    def _on_error(self, message: str):
        self._pending_configuration = None
        first_line = str(message).splitlines()[0]
        self._capture_cache_error_device = None
        identity = getattr(self._ctrl, 'identity', {}) or {}
        if (identity.get('acquisition_backend') == 'winusb_local'
                and first_line.startswith('Spectrometer acquire failed: Capture cache limit reached')):
            self._capture_cache_error_device = identity.get('device_instance')
            first_line = first_line.removeprefix('Spectrometer acquire failed: ').partition(';')[0]
        self._status.setText(f"Error: {first_line}")
        set_style_role(self._status, 'text', tone='danger', strong=True)
        self._status.setToolTip(str(message))
        connected = bool(getattr(self._ctrl, "is_connected", False))
        self._connect_btn.setEnabled(not connected)
        self._disconnect_btn.setEnabled(connected)
        self._backend.setEnabled(not connected)
        self._mock_chk.setEnabled(not connected)
        self._andor_refresh.setEnabled(connected and self._real_andor)
        self._andor_apply.setEnabled(connected and self._real_andor)
        self._update_connection_actions()

    @Slot(object)
    def _on_detector_acquisition_readback(self, data):
        device = self._capture_cache_error_device
        if not device or not getattr(self._ctrl, 'is_connected', False):
            return
        identity = getattr(self._ctrl, 'identity', {}) or {}
        if identity.get('acquisition_backend') != 'winusb_local' or identity.get('device_instance') != device:
            return
        native = (data or {}).get('winspec_native_capture') or {}
        if native.get('acquisition_backend') != 'winusb_local':
            return
        frames = native.get('frames') or [native]
        if any(frame.get('device_instance') != device for frame in frames):
            return
        self._capture_cache_error_device = None
        self._show_connected_status(identity)

    @Slot(bool)
    def _on_cooler_toggled(self, _on: bool):
        set_cooler = getattr(self._ctrl, "set_cooler", None)
        if self._cooler.isEnabled() and callable(set_cooler):
            set_cooler(self._cooler.isChecked())

    @Slot(object)
    def _on_temperature_snapshot(self, data):
        if (getattr(self._ctrl, 'identity', {}) or {}).get('backend') == 'winspec_ingaas':
            first_readback = self._winspec_readback is None
            self._winspec_readback = dict(data)
            self._winspec_readback_time = datetime.now(timezone.utc)
            if 'temperature_override' in data and self._warm_acquisition.isChecked() != bool(data['temperature_override']):
                blocked = self._warm_acquisition.blockSignals(True)
                self._warm_acquisition.setChecked(bool(data['temperature_override']))
                self._warm_acquisition.blockSignals(blocked)
            if first_readback:
                self._update_connection_actions()
            else:
                self._update_winspec_temperature()
            return
        if not self._real_andor:
            return
        if "error" in data:
            self._temperature_read_error = str(data["error"])
            self._temperature_monitor.setText("Temperature read failed; showing last reading. Retrying…")
            self._temperature_monitor.setToolTip(str(data["error"]))
            return
        self._on_temperature_ready(data["temperature_c"])
        self._temperature_read_error = ""
        summary = temperature_summary(data)
        self._temperature_detail.setText(summary.partition(" · ")[2])
        self._andor_temperature_status.setText(summary)
        self._temperature_monitor.setText("Auto refresh: 2 s")
        self._temperature_monitor.setToolTip("Temperature stability does not block measurement.")

    @Slot(str)
    def _on_temperature_monitor_state(self, state):
        if self._backend.currentData() == 'winspec_ingaas':
            self._update_winspec_temperature()
            return
        if self._real_andor:
            suffix = " · Last temperature read failed" if self._temperature_read_error else ""
            self._temperature_monitor.setText(state + suffix)

    @Slot()
    def _request_temperature(self):
        poll = getattr(self._ctrl, "poll_temperature", None)
        identity = getattr(self._ctrl, 'identity', {}) or {}
        if (callable(poll) and identity.get('acquisition_backend') == 'winusb_local'
                and identity.get('supports_temperature_readout') is True):
            poll(start_local_session=True)
        elif (self._real_andor or identity.get('backend') == 'winspec_ingaas') and callable(poll):
            poll()
        else:
            self._ctrl.read_temperature()

    @Slot(object)
    def _on_temperature_ready(self, value):
        try:
            temperature = float(value)
            self._temperature.setText(f"Detector: {temperature:.1f} °C")
            _record_spectrum_readback(self, "detector_temperature", {"temperature_c": temperature})
        except (TypeError, ValueError):
            self._temperature.setText(f"Detector: {value}")

    @Slot(bool)
    def _on_cooler_changed(self, on: bool):
        self._cooler.blockSignals(True)
        self._cooler.setChecked(bool(on))
        self._cooler.blockSignals(False)

    @Slot()
    def _refresh_andor_status(self) -> None:
        method = getattr(self._ctrl, "refresh_andor_status", None)
        if self._real_andor and callable(method):
            self._status.setText("Reading Andor status…")
            self._andor_refresh.setEnabled(False)
            method()

    @Slot()
    def _apply_andor_controls(self) -> None:
        method = getattr(self._ctrl, "apply_andor_controls", None)
        if not self._real_andor or not callable(method):
            return
        role = str((getattr(self._ctrl, "identity", {}) or {}).get("camera_role", "ingaas"))
        role = role if role in {"si", "ingaas"} else "ingaas"
        cfg.lf6.center_nm = float(self._andor_wavelength.value())
        cfg.lf6.andor_grating = int(self._andor_grating.value())
        cfg.lf6.andor_slit_width_um = float(self._andor_slit.value())
        setattr(
            cfg.lf6,
            f"andor_{role}_temperature_c",
            float(self._andor_target_temperature.value()),
        )
        setattr(cfg.lf6, f"andor_{role}_fan_mode", self._andor_fan.currentText())
        if role == "si":
            cfg.lf6.andor_si_horizontal_binning = int(self._andor_hbin.value())
            cfg.lf6.andor_si_vertical_binning = int(self._andor_vbin.value())
        cfg.lf6.andor_shamrock_shutter_mode = self._andor_spec_shutter.currentText()
        self._andor_apply.setEnabled(False)
        self._status.setText("Applying and verifying Andor controls…")
        settings = {
                "wavelength_nm": float(self._andor_wavelength.value()),
                "grating": int(self._andor_grating.value()),
                "input_slit_width_um": float(self._andor_slit.value()),
                "shutter_mode": self._andor_spec_shutter.currentText(),
                "temperature_setpoint_c": float(
                    self._andor_target_temperature.value()
                ),
                "cooler_on": bool(self._cooler.isChecked()),
                "fan_mode": self._andor_fan.currentText(),
            }
        if role == "si":
            settings.update(
                {
                    "read_mode": self._andor_read_mode.currentData(),
                    "horizontal_binning": int(self._andor_hbin.value()),
                    "vertical_binning": int(self._andor_vbin.value()),
                }
            )
        method(settings)

    @Slot(object)
    def _on_andor_status(self, snapshot: object) -> None:
        data = dict(snapshot or {})
        self._last_andor_snapshot = data
        _record_spectrum_readback(self, "andor_status", data)
        self._andor_refresh.setEnabled(self._real_andor)
        self._andor_apply.setEnabled(self._real_andor)
        camera_serial = data.get("camera_serial", "?")
        spec_serial = data.get("spectrograph_serial", "?")
        detector = data.get("detector_size", "?")
        camera_role = str(data.get("camera_role", ""))
        self._andor_identity.setText(
            f"Camera {camera_role.upper()} S/N {camera_serial}, "
            f"detector {detector}\nShamrock S/N {spec_serial}"
        )

        def set_value(widget, key):
            if key in data and data[key] is not None:
                widget.blockSignals(True)
                widget.setValue(data[key])
                widget.blockSignals(False)

        wavelength_limits = data.get("wavelength_limits_nm")
        if (
            isinstance(wavelength_limits, (tuple, list))
            and len(wavelength_limits) == 2
            and float(wavelength_limits[1]) > float(wavelength_limits[0])
        ):
            self._andor_wavelength.setRange(
                float(wavelength_limits[0]), float(wavelength_limits[1])
            )
        if data.get("gratings_number"):
            self._andor_grating.setRange(1, int(data["gratings_number"]))
        grating_infos = data.get("grating_infos", [])
        if isinstance(grating_infos, list):
            grating_lines = []
            for item in grating_infos:
                if not isinstance(item, dict):
                    continue
                info = item.get("info", {})
                if isinstance(info, dict):
                    description = ", ".join(
                        f"{key}={value}" for key, value in info.items()
                    )
                else:
                    description = str(info)
                grating_lines.append(f"Grating {item.get('index')}: {description}")
            self._andor_grating.setToolTip("\n".join(grating_lines))
        temperature_range = data.get("temperature_range_c")
        if (
            isinstance(temperature_range, (tuple, list))
            and len(temperature_range) == 2
            and float(temperature_range[1]) > float(temperature_range[0])
        ):
            self._andor_target_temperature.setRange(
                float(temperature_range[0]), float(temperature_range[1])
            )
        set_value(self._andor_wavelength, "wavelength_nm")
        set_value(self._andor_grating, "grating")
        set_value(self._andor_slit, "input_slit_width_um")
        set_value(self._andor_target_temperature, "temperature_setpoint_c")
        if "fan_mode" in data and data["fan_mode"] in {"full", "low", "off"}:
            self._andor_fan.setCurrentText(str(data["fan_mode"]))
        if "shutter_mode" in data:
            self._andor_spec_shutter.setCurrentText(str(data["shutter_mode"]))
        self._andor_slit.setEnabled(bool(data.get("input_slit_present", False)))
        self._andor_spec_shutter.setEnabled(bool(data.get("shutter_present", False)))
        si_camera = camera_role == "si"
        self._andor_read_mode.setEnabled(si_camera)
        self._andor_hbin.setEnabled(si_camera)
        self._andor_vbin.setEnabled(si_camera)
        if not si_camera:
            self._andor_read_mode.setCurrentIndex(
                self._andor_read_mode.findData("fvb")
            )
        elif data.get("read_mode") in {"fvb", "image"}:
            self._andor_read_mode.setCurrentIndex(
                self._andor_read_mode.findData(data["read_mode"])
            )
        roi = data.get("roi")
        if isinstance(roi, (tuple, list)) and len(roi) >= 6:
            self._andor_hbin.setValue(int(roi[4]))
            self._andor_vbin.setValue(int(roi[5]))
        if "temperature_c" in data:
            self._on_temperature_ready(data["temperature_c"])
        if "cooler_on" in data:
            self._on_cooler_changed(bool(data["cooler_on"]))
        temperature_status = str(data.get("temperature_status", "unknown"))
        status_labels = {
            "off": "Cooler off",
            "not_reached": "Cooling",
            "not_stabilized": "Cooling; not stabilized",
            "stabilized": "Temperature stable",
            "drifted": "Temperature drifted",
        }
        self._andor_temperature_status.setText(
            f"Cooling status: {status_labels.get(temperature_status, temperature_status)}"
        )
        pixel_count = data.get("calibration_pixel_count")
        cal_range = data.get("calibration_range_nm")
        if pixel_count and cal_range:
            self._andor_calibration.setText(
                "Stored calibration: "
                f"{pixel_count} pixels, {float(cal_range[0]):.2f} to "
                f"{float(cal_range[1]):.2f} nm"
            )
        errors = data.get("readback_errors", {})
        if isinstance(errors, dict) and errors:
            details = "\n".join(f"{key}: {value}" for key, value in errors.items())
            self._status.setText("Connected · Andor status has readback warnings")
            self._status.setToolTip(details)
            set_style_role(self._status, 'text', tone='warning', strong=True)
        else:
            self._status.setText("Connected · Andor controls verified")
            self._status.setToolTip("")
            set_style_role(self._status, 'text', tone='success', strong=True)

    @Slot(object)
    def _on_andor_controls_applied(self, snapshot: object) -> None:
        self._on_andor_status(snapshot)
        self._status.setText("Connected · Andor controls applied and verified")

    @Slot()
    def _show_andor_diagnostics(self) -> None:
        data = self._last_andor_snapshot
        if not data:
            QMessageBox.information(
                self, "Andor diagnostics", "No Andor status has been read yet."
            )
            return
        lines = [
            f"Camera role: {data.get('camera_role', '—')}",
            f"Camera serial: {data.get('camera_serial', '—')}",
            f"Detector size: {data.get('detector_size', '—')}",
            f"Shamrock serial: {data.get('spectrograph_serial', '—')}",
            f"Center wavelength: {data.get('wavelength_nm', '—')} nm",
            f"Grating: {data.get('grating', '—')}",
            f"Input slit: {data.get('input_slit_width_um', '—')} µm",
            f"Shutter: {data.get('shutter_mode', '—')}",
            f"Temperature: {data.get('temperature_c', '—')} °C",
            f"Temperature status: {data.get('temperature_status', '—')}",
            f"Cooler: {data.get('cooler_on', '—')}",
            f"Fan: {data.get('fan_mode', '—')}",
            f"Read mode: {data.get('read_mode', '—')}",
            f"ROI/binning: {data.get('roi', '—')}",
            f"Calibration source: {data.get('calibration_source', '—')}",
            f"Calibration pixels: {data.get('calibration_pixel_count', '—')}",
            f"Calibration range: {data.get('calibration_range_nm', '—')} nm",
        ]
        errors = data.get("readback_errors", {})
        if isinstance(errors, dict) and errors:
            lines.append("")
            lines.append("Readback errors:")
            lines.extend(f"• {key}: {value}" for key, value in errors.items())
        QMessageBox.information(self, "Andor diagnostics", "\n".join(lines))


# ── SMU Section ───────────────────────────────────────────────────────────────

class _SMUSection(QWidget):
    _CURRENT_RANGES = (
        ("1 µA", 1e-6),
        ("10 µA", 10e-6),
        ("100 µA", 100e-6),
        ("1 mA", 1e-3),
        ("10 mA", 10e-3),
        ("100 mA", 100e-3),
        ("1 A", 1.0),
    )

    def __init__(self, smu_ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = smu_ctrl
        self._visa_resources: list[str] = []
        self._pending_role_map: dict[str, Optional[str]] = {}
        self._pending_termination_text = cfg.smu.termination or r"\n"
        self._compliance_by_addr: dict[str, dict[str, float]] = {}
        raw_compliance = getattr(cfg.smu, "compliance_by_addr", {})
        if isinstance(raw_compliance, dict):
            for address, values in raw_compliance.items():
                if not isinstance(values, dict):
                    continue
                try:
                    self._compliance_by_addr[str(address)] = {
                        "curr": float(values.get("curr", cfg.smu.curr_compliance_A)),
                        "volt": float(values.get("volt", cfg.smu.volt_compliance_V)),
                        "curr_range": values.get("curr_range"),
                    }
                except (TypeError, ValueError):
                    continue
        self._role_last_addr: dict[str, str] = {}
        self._build()
        self._populate_role_combos(prefer_saved=True)
        self._wire()

    def _build(self):
        lay = QVBoxLayout(self)

        # VISA resource list + refresh
        visa_row = QHBoxLayout()
        self._refresh_btn = QPushButton("Refresh VISA")
        visa_row.addWidget(self._refresh_btn)
        self._termination = QComboBox()
        self._termination.addItems([r"\n", r"\r", r"\r\n", "<none>"])
        term_idx = self._termination.findText(cfg.smu.termination or r"\n")
        self._termination.setCurrentIndex(max(term_idx, 0))
        self._termination.setFixedWidth(80)
        self._termination.setToolTip(
            "Read/write termination character sent to the instrument.\n"
            "Most GPIB instruments use \\n; use <none> only if the driver handles it."
        )
        _term_lbl = QLabel("Term:")
        _term_lbl.setToolTip(self._termination.toolTip())
        visa_row.addWidget(_term_lbl)
        visa_row.addWidget(self._termination)
        lay.addLayout(visa_row)

        self._scan_status = QLabel("")
        set_style_role(self._scan_status, 'text', tone='muted', size='caption')
        lay.addWidget(self._scan_status)

        # Role mapping + per-address compliance. The stacked rows fit the
        # narrow instrument sidebar without horizontal scrolling.
        self._role_vbg   = QComboBox()
        self._role_vtg   = QComboBox()
        self._role_vbias = QComboBox()
        self._role_vbias2 = QComboBox()
        self._bias2_reveal = QCheckBox("Configure second bias")
        self._bias2_reveal.setChecked(bool(getattr(cfg.smu, "vbias2_resource", "")))
        lay.addWidget(self._bias2_reveal)
        self._role_combos = {
            "Vbg": self._role_vbg,
            "Vtg": self._role_vtg,
            "Vbias": self._role_vbias,
            "Vbias2": self._role_vbias2,
        }
        self._curr_comp_by_role: dict[str, QDoubleSpinBox] = {}
        self._volt_comp_by_role: dict[str, QDoubleSpinBox] = {}
        self._curr_range_by_role: dict[str, QLabel] = {}
        self._curr_range_actual: dict[str, Optional[float]] = {}
        self._apply_limits_by_role: dict[str, QPushButton] = {}
        self._limit_status_by_role: dict[str, QLabel] = {}
        limit_widgets: list[QWidget] = []
        role_tips = {
            "Vbg": "VISA address of the SMU channel used as back-gate (Vbg).",
            "Vtg": "VISA address of the SMU channel used as top-gate (Vtg).",
            "Vbias": "VISA address of the SMU channel used as source-drain bias (Vbias).",
            "Vbias2": "VISA address of the optional second, independent Keithley bias source.",
        }
        for role, combo in self._role_combos.items():
            combo.addItem("<none>")
            combo.setToolTip(role_tips[role])
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(8)
            combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

            addr_row = QHBoxLayout()
            addr_label = QLabel(f"{role} addr:")
            addr_label.setMinimumWidth(58)
            addr_row.addWidget(addr_label)
            addr_row.addWidget(combo, stretch=1)
            lay.addLayout(addr_row)
            if role == "Vbias2":
                for widget in (addr_label, combo):
                    widget.setVisible(self._bias2_reveal.isChecked())
                    self._bias2_reveal.toggled.connect(widget.setVisible)

            curr = QDoubleSpinBox()
            curr.setRange(1.0, 1_050_000_000.0)
            curr.setDecimals(3)
            curr.setSingleStep(100.0)
            curr.setValue(cfg.smu.curr_compliance_A * 1e9)
            curr.setSuffix(" nA")
            curr.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            curr.setToolTip(
                f"Current compliance for the Keithley assigned to {role}.\n"
                "Displayed in nA; the instrument receives Amperes."
            )
            volt = QDoubleSpinBox()
            volt.setRange(0.1, 200.0)
            volt.setDecimals(1)
            volt.setValue(cfg.smu.volt_compliance_V)
            volt.setSuffix(" V")
            volt.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            volt.setToolTip(
                f"Voltage source range for the Keithley assigned to {role}."
            )
            current_range = QLabel("")
            set_style_role(current_range, 'text', tone='muted', size='caption')
            current_range.setToolTip(
                "Selected automatically as the smallest Keithley range that supports "
                "the requested current compliance."
            )
            apply_limits = QPushButton("Apply")
            apply_limits.setToolTip(
                f"Apply and verify the current compliance and ranges for {role}."
            )
            limit_status = QLabel("Not connected")
            # Status text must not change the height of the compact sidebar
            # card. Detailed readback and errors are shown in its tooltip.
            limit_status.setWordWrap(False)
            limit_status.setSizePolicy(
                QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
            )
            limit_status.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            set_style_role(limit_status, 'text', tone='muted', size='caption')
            self._curr_comp_by_role[role] = curr
            self._volt_comp_by_role[role] = volt
            self._curr_range_by_role[role] = current_range
            self._apply_limits_by_role[role] = apply_limits
            self._limit_status_by_role[role] = limit_status

            limit_widget = QFrame()
            limit_widget.setObjectName(f"SMULimits{role}")
            limit_widget.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            limit_layout = QVBoxLayout(limit_widget)
            limit_layout.setContentsMargins(4, 3, 4, 5)
            limit_layout.setSpacing(3)
            limit_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            limit_header = QHBoxLayout()
            role_label = QLabel(role)
            set_style_role(role_label, 'text', strong=True)
            limit_header.addWidget(role_label)
            limit_header.addStretch()
            limit_header.addWidget(limit_status)
            limit_layout.addLayout(limit_header)

            curr_row = QHBoxLayout()
            curr_label = QLabel("Current limit:")
            curr_label.setMinimumWidth(72)
            curr_row.addWidget(curr_label)
            curr_row.addWidget(curr, stretch=1)
            limit_layout.addLayout(curr_row)

            range_row = QHBoxLayout()
            range_label = QLabel("Current range:")
            range_label.setMinimumWidth(72)
            range_row.addWidget(range_label)
            range_row.addWidget(current_range, stretch=1)
            limit_layout.addLayout(range_row)

            volt_row = QHBoxLayout()
            volt_label = QLabel("Voltage range:")
            volt_label.setMinimumWidth(72)
            volt_row.addWidget(volt_label)
            volt_row.addWidget(volt, stretch=1)
            volt_row.addWidget(apply_limits)
            limit_layout.addLayout(volt_row)
            limit_widgets.append(limit_widget)
            if role == "Vbias2":
                limit_widget.setVisible(self._bias2_reveal.isChecked())
                self._bias2_reveal.toggled.connect(limit_widget.setVisible)
                combo.currentTextChanged.connect(lambda text: self._bias2_reveal.setChecked(True) if text and text != "<none>" else None)

            apply_limits.clicked.connect(
                lambda _checked=False, r=role: self._apply_role_limits(r)
            )
            curr.valueChanged.connect(
                lambda _value, r=role: self._on_limit_edited(r)
            )
            volt.valueChanged.connect(
                lambda _value, r=role: self._on_limit_edited(r)
            )

            combo.currentTextChanged.connect(
                lambda text, r=role: self._on_role_address_changed(r, text)
            )

        btn_row = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setToolTip(
            "Connect each assigned Keithley, apply the displayed default "
            "limits, preserve its voltage setpoint, and ensure its output is ON."
        )
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._disconnect_btn)
        lay.addLayout(btn_row)

        self._status = _status_label("Disconnected", 'muted')
        lay.addWidget(self._status)

        limits_group = QGroupBox("Compliance and ranges")
        limits_group.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        limits_group.setToolTip(
            "Connect applies these values as the initial limits. After connecting, "
            "edit them and click Apply to update the Keithley live."
        )
        limits_layout = QVBoxLayout(limits_group)
        limits_layout.setContentsMargins(6, 8, 6, 6)
        limits_layout.setSpacing(2)
        limits_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        for widget in limit_widgets:
            limits_layout.addWidget(widget)
        self._apply_all_limits_btn = QPushButton("Apply all assigned SMUs")
        self._apply_all_limits_btn.setEnabled(False)
        self._apply_all_limits_btn.clicked.connect(self._apply_all_limits)
        limits_layout.addWidget(self._apply_all_limits_btn)
        self._limits_group = limits_group
        lay.addWidget(limits_group)

    @staticmethod
    def _usable_address(text: str) -> str:
        text = str(text or "").strip()
        return "" if text == "<none>" else text

    def _remember_role_compliance(self, role: str, address: Optional[str] = None) -> None:
        address = self._usable_address(
            address if address is not None else self._role_combos[role].currentText()
        )
        if not address:
            return
        self._compliance_by_addr[address] = {
            "curr": self._curr_comp_by_role[role].value() * 1e-9,
            "volt": self._volt_comp_by_role[role].value(),
            "curr_range": self._recommended_current_range(
                self._curr_comp_by_role[role].value() * 1e-9, role
            ),
        }

    def _remember_visible_compliance(self) -> None:
        for role in self._role_combos:
            self._remember_role_compliance(role)

    def _smu_info(self, role: str) -> Optional[dict]:
        getter = getattr(self._ctrl, "smu_info", None)
        if not callable(getter) or not bool(getattr(self._ctrl, "is_connected", False)):
            return None
        try:
            info = getter(role)
        except Exception:
            return None
        return info if isinstance(info, dict) else None

    def _range_list_A(self, role: str) -> tuple:
        """Current ranges of the connected instrument for ``role`` (else the default)."""
        info = self._smu_info(role)
        if info and info.get("current_ranges_A"):
            return tuple(info["current_ranges_A"])
        return tuple(value for _label, value in self._CURRENT_RANGES)

    def _recommended_current_range(self, compliance_A: float, role: str = "") -> float:
        compliance_A = float(compliance_A)
        ranges = self._range_list_A(role)
        for current_range_A in ranges:
            if (
                current_range_A * 0.001
                <= compliance_A
                <= current_range_A * 1.05
            ):
                return current_range_A
        return ranges[-1]

    def _show_current_range(self, role: str, actual: Optional[float] = None, *, known: bool = False) -> None:
        """Show the auto range: the instrument's after a readback, else the recommended."""
        if known:
            self._curr_range_actual[role] = actual
        elif role in self._curr_range_actual:
            actual, known = self._curr_range_actual[role], True
        if known:
            text = "Auto" if actual is None else f"{self._format_current_A(actual)} (auto)"
        else:
            compliance_A = self._curr_comp_by_role[role].value() * 1e-9
            text = f"{self._format_current_A(self._recommended_current_range(compliance_A, role))} (auto)"
        label = self._curr_range_by_role[role]
        label.setText(text)
        # The Quick sidebar mirrors this label and only re-reads it on a
        # property or layout change; a width-pinned label emits neither.
        label.setProperty("rangeText", text)

    def _sync_current_range_for_role(self, role: str) -> float:
        compliance_A = self._curr_comp_by_role[role].value() * 1e-9
        self._curr_range_actual.pop(role, None)
        self._show_current_range(role)
        return self._recommended_current_range(compliance_A, role)

    def _load_role_compliance(self, role: str, address: str) -> None:
        address = self._usable_address(address)
        values = self._compliance_by_addr.get(address, {})
        try:
            curr_A = float(values.get("curr", cfg.smu.curr_compliance_A))
        except (TypeError, ValueError):
            curr_A = cfg.smu.curr_compliance_A
        try:
            volt_V = float(values.get("volt", cfg.smu.volt_compliance_V))
        except (TypeError, ValueError):
            volt_V = cfg.smu.volt_compliance_V
        curr = self._curr_comp_by_role[role]
        volt = self._volt_comp_by_role[role]
        curr.blockSignals(True)
        volt.blockSignals(True)
        curr.setValue(curr_A * 1e9)
        volt.setValue(volt_V)
        curr.blockSignals(False)
        volt.blockSignals(False)
        self._curr_range_actual.pop(role, None)
        self._show_current_range(role)
        curr.setEnabled(bool(address))
        volt.setEnabled(bool(address))
        connected = bool(getattr(self._ctrl, "is_connected", False))
        self._apply_limits_by_role[role].setEnabled(bool(address) and connected)
        applied = bool(address and connected)
        self._limit_status_by_role[role].setText(
            "Not applied" if applied else "Not connected"
        )
        self._limit_status_by_role[role].setToolTip("")
        set_style_role(
            self._limit_status_by_role[role], 'text',
            tone='warning' if applied else 'muted', size='caption',
        )
        selected_text = address or "No Keithley assigned"
        model = (self._smu_info(role) or {}).get("model") if address else None
        model_text = f"\nModel: {model}" if model else ""
        self._role_combos[role].setToolTip(
            f"Keithley assigned to {role}.\nSelected: {selected_text}{model_text}"
        )
        self._role_last_addr[role] = address

    @Slot(str, str)
    def _on_role_address_changed(self, role: str, text: str) -> None:
        old_address = self._role_last_addr.get(role, "")
        if old_address:
            self._remember_role_compliance(role, old_address)
        self._load_role_compliance(role, text)

    @staticmethod
    def _format_current_A(value: float) -> str:
        value = float(value)
        if abs(value) < 1e-9:
            return f"{value * 1e12:g} pA"
        if abs(value) < 1e-6:
            return f"{value * 1e9:g} nA"
        if abs(value) < 1e-3:
            return f"{value * 1e6:g} µA"
        return f"{value * 1e3:g} mA"

    def _on_limit_edited(self, role: str) -> None:
        address = self._usable_address(self._role_combos[role].currentText())
        if not address:
            return
        self._sync_current_range_for_role(role)
        self._remember_role_compliance(role)
        mark_dirty = getattr(self._ctrl, "mark_smu_limits_dirty", None)
        if callable(mark_dirty):
            mark_dirty(address)
        self._limit_status_by_role[role].setText("Modified - Apply")
        self._limit_status_by_role[role].setToolTip(
            "The displayed limits differ from the instrument. Click Apply."
        )
        set_style_role(self._limit_status_by_role[role], 'text', tone='warning', size='caption')
        self._apply_limits_by_role[role].setEnabled(
            bool(getattr(self._ctrl, "is_connected", False))
        )

    def _validate_role_limits(self, role: str) -> Optional[str]:
        compliance_A = self._curr_comp_by_role[role].value() * 1e-9
        ranges = self._range_list_A(role)
        minimum = min(ranges) * 0.001
        maximum = max(ranges) * 1.05
        if compliance_A < minimum * (1 - 1e-9) or compliance_A > maximum * (1 + 1e-9):
            return (
                f"Current limit must be {self._format_current_A(minimum)} to "
                f"{self._format_current_A(maximum)} for this instrument."
            )
        return None

    def _apply_role_limits(self, role: str) -> None:
        address = self._usable_address(self._role_combos[role].currentText())
        status = self._limit_status_by_role[role]
        if not address:
            status.setText("No SMU")
            status.setToolTip("No Keithley is assigned to this role.")
            return
        if not bool(getattr(self._ctrl, "is_connected", False)):
            status.setText("Connect first")
            status.setToolTip("Connect the assigned Keithley before applying limits.")
            set_style_role(status, 'text', tone='danger', size='caption')
            return
        self._sync_current_range_for_role(role)
        error = self._validate_role_limits(role)
        if error:
            status.setText("Invalid value")
            status.setToolTip(error)
            set_style_role(status, 'text', tone='danger', size='caption')
            return
        apply_method = getattr(self._ctrl, "apply_smu_limits", None)
        if not callable(apply_method):
            status.setText("Unavailable")
            status.setToolTip("Controller does not support live limit changes.")
            set_style_role(status, 'text', tone='danger', size='caption')
            return
        self._remember_role_compliance(role)
        values = self._compliance_by_addr[address]
        status.setText("Applying...")
        status.setToolTip("Applying and reading back the requested limits.")
        set_style_role(status, 'text', tone='warning', size='caption')
        self._apply_limits_by_role[role].setEnabled(False)
        apply_method(
            address,
            float(values["curr"]),
            None,
            float(values["volt"]),
        )

    @Slot()
    def _apply_all_limits(self) -> None:
        seen: set[str] = set()
        for role, combo in self._role_combos.items():
            address = self._usable_address(combo.currentText())
            if address and address not in seen:
                seen.add(address)
                self._apply_role_limits(role)

    @Slot(str, str, object)
    def _on_limits_result(self, action: str, address: str, settings) -> None:
        values = dict(settings or {})
        roles = [
            role
            for role, combo in self._role_combos.items()
            if self._usable_address(combo.currentText()) == str(address)
        ]
        compliance = float(values.get("curr", 0.0))
        current_range = values.get("curr_range_actual", values.get("curr_range"))
        voltage_range = float(values.get("volt", 0.0))
        range_text = (
            "Auto range"
            if current_range is None
            else f"{self._format_current_A(float(current_range))} range"
        )
        prefix = "Applied" if action == "apply" else "Instrument readback"
        details = (
            f"{prefix}: {self._format_current_A(compliance)}; "
            f"{range_text}; {voltage_range:g} V"
        )
        if action != "apply":
            details += ". Apply to send the displayed values."
        if action == "apply":
            self._compliance_by_addr[str(address)] = {
                "curr": compliance,
                "curr_range": values.get("curr_range"),
                "volt": voltage_range,
            }
            cfg.smu.compliance_by_addr = {
                key: dict(item) for key, item in self._compliance_by_addr.items()
            }
            try:
                cfg.save()
            except Exception as exc:
                self._scan_status.setText(f"Limits applied, but config save failed: {exc}")
                set_style_role(self._scan_status, 'text', tone='warning', size='caption')
        for role in roles:
            label = self._limit_status_by_role[role]
            label.setText("Applied" if action == "apply" else "Read back")
            label.setToolTip(details)
            set_style_role(label, tone="success" if action == "apply" else "warning", size="caption")
            self._apply_limits_by_role[role].setEnabled(True)
            self._show_current_range(
                role,
                None if current_range is None else float(current_range),
                known=True,
            )

    @Slot(str, str, str)
    def _on_limits_error(self, action: str, address: str, message: str) -> None:
        for role, combo in self._role_combos.items():
            if self._usable_address(combo.currentText()) != str(address):
                continue
            label = self._limit_status_by_role[role]
            label.setText("Apply failed" if action == "apply" else "Read failed")
            label.setToolTip(str(message))
            set_style_role(label, 'text', tone='danger', size='caption')
            self._apply_limits_by_role[role].setEnabled(True)

    def compliance_by_addr(self) -> dict[str, dict[str, float]]:
        self._remember_visible_compliance()
        result: dict[str, dict[str, float]] = {}
        for combo in self._role_combos.values():
            address = self._usable_address(combo.currentText())
            if address and address in self._compliance_by_addr:
                result[address] = dict(self._compliance_by_addr[address])
        return result

    def _wire(self):
        self._refresh_btn.clicked.connect(self._on_refresh)
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(self._ctrl.disconnect_instrument)
        self._ctrl.connected.connect(self._on_connected)
        self._ctrl.disconnected.connect(self._on_disconnected)
        self._ctrl.error.connect(self._on_error)
        if hasattr(self._ctrl, "limits_result"):
            self._ctrl.limits_result.connect(self._on_limits_result)
        if hasattr(self._ctrl, "limits_error"):
            self._ctrl.limits_error.connect(self._on_limits_error)
        self._scan_thread: Optional[QThread] = None

    def _set_scan_status(self, text: str) -> None:
        self._scan_status.setText(text)
        set_style_role(self._scan_status, 'text', tone='muted', size='caption')

    @Slot()
    def _on_refresh(self):
        if self._scan_thread and self._scan_thread.isRunning():
            return  # already scanning
        self._refresh_btn.setEnabled(False)
        self._set_scan_status("Scanning GPIB VISA resources...")

        self._scan_worker = _VisaScanWorker(("GPIB",))
        self._scan_thread = QThread()
        self._scan_worker.moveToThread(self._scan_thread)
        self._scan_thread.started.connect(self._scan_worker.run)
        self._scan_worker.finished.connect(self._on_scan_done)
        self._scan_worker.finished.connect(self._scan_thread.quit)
        self._scan_thread.start()

    @Slot(list)
    def _on_scan_done(self, resources: list):
        self._visa_resources = resources
        self._populate_role_combos()
        self._refresh_btn.setEnabled(True)
        n = len(resources)
        self._set_scan_status(f"{n} resource{'s' if n != 1 else ''} found.")

    def _saved_smu_resources(self) -> list[str]:
        resources = []
        for resource in (
            cfg.smu.vbg_resource,
            cfg.smu.vtg_resource,
            cfg.smu.vbias_resource,
            getattr(cfg.smu, "vbias2_resource", ""),
        ):
            resource = str(resource or "").strip()
            if resource.startswith("GPIB") and resource not in resources:
                resources.append(resource)
        return resources

    def _populate_role_combos(self, *, prefer_saved: bool = False):
        """Fill Vbg/Vtg/Vbias combos with all currently listed resources."""
        self._remember_visible_compliance()
        options = ["<none>"]
        for resource in self._saved_smu_resources() + self._visa_resources:
            if resource.startswith("GPIB") and resource not in options:
                options.append(resource)

        for role, combo, saved in (
            ("Vbg", self._role_vbg, cfg.smu.vbg_resource),
            ("Vtg", self._role_vtg, cfg.smu.vtg_resource),
            ("Vbias", self._role_vbias, cfg.smu.vbias_resource),
            ("Vbias2", self._role_vbias2, getattr(cfg.smu, "vbias2_resource", "")),
        ):
            prev = combo.currentText()
            wanted = str(saved or "").strip() if prefer_saved else prev
            if not wanted or wanted == "<none>":
                wanted = prev
            # A saved GPIB role must never silently fall back to "<none>"
            # just because the current VISA scan does not list it (e.g. the
            # instrument is unplugged or the scan ran before it powered up).
            if (
                prefer_saved
                and wanted
                and wanted != "<none>"
                and wanted.startswith("GPIB")
                and wanted not in options
            ):
                options.append(wanted)
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(options)
            idx = combo.findText(wanted)
            combo.setCurrentIndex(max(0, idx))
            combo.blockSignals(False)
            self._load_role_compliance(role, combo.currentText())

    @Slot()
    def _on_connect(self):
        def addr(combo):
            t = combo.currentText()
            return t if t != "<none>" else None

        role_map = {
            "Vbg":   addr(self._role_vbg),
            "Vtg":   addr(self._role_vtg),
            "Vbias": addr(self._role_vbias),
            "Vbias2": addr(self._role_vbias2),
        }
        visa_addrs = [a for a in role_map.values() if a]
        if not visa_addrs:
            self._status.setText("Select at least one VISA resource.")
            return
        if any(not addr.startswith("GPIB") for addr in visa_addrs):
            self._status.setText("Keithley resources must be GPIB addresses.")
            set_style_role(self._status, 'text', tone='danger', strong=True)
            return
        if len(set(visa_addrs)) != len(visa_addrs):
            self._status.setText("Assign a different Keithley address to each role.")
            set_style_role(self._status, 'text', tone='danger', strong=True)
            return

        term_text = self._termination.currentText()
        termination = "" if term_text == "<none>" else term_text.replace("\\n", "\n").replace("\\r", "\r")

        for role in self._role_combos:
            self._sync_current_range_for_role(role)
        compliance = self.compliance_by_addr()
        self._pending_role_map = role_map.copy()
        self._pending_termination_text = term_text
        self._status.setText("Connecting…")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        self._connect_btn.setEnabled(False)
        self._ctrl.connect_instrument(
            visa_addrs, role_map, termination, compliance
        )

    @Slot(str)
    def _on_error(self, msg: str):
        full = str(msg)
        summary = full.splitlines()[0] if full else "SMU error"
        if len(summary) > 140:
            summary = summary[:137] + "..."
        self._status.setText(f"Error: {summary}")
        # Full diagnostics (PRIMARY FAILURE / POST-FAILURE DIAGNOSTICS) stay
        # available on hover; nothing is truncated from the message.
        self._status.setToolTip(full)
        set_style_role(self._status, 'text', tone='danger', strong=True)
        if not self._ctrl.is_connected:
            self._connect_btn.setEnabled(True)
            self._disconnect_btn.setEnabled(False)

    @Slot(list)
    def _on_connected(self, opened: list):
        models = {}
        for role, combo in self._role_combos.items():
            address = self._usable_address(combo.currentText())
            info = self._smu_info(role) if address else None
            if info and info.get("model"):
                models.setdefault(address, str(info["model"]))
        labels = [
            f"{address} ({models[str(address)]})" if str(address) in models else str(address)
            for address in opened
        ]
        self._status.setText(f"Connected: {', '.join(labels)}")
        set_style_role(self._status, 'text', tone='success', strong=True)
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        opened_set = {str(address) for address in opened}
        self._apply_all_limits_btn.setEnabled(bool(opened_set))
        for role, combo in self._role_combos.items():
            address = self._usable_address(combo.currentText())
            available = bool(address and address in opened_set)
            self._apply_limits_by_role[role].setEnabled(available)
            if available:
                self._limit_status_by_role[role].setText("Verifying...")
                self._limit_status_by_role[role].setToolTip(
                    "Connected; applying and reading back the default limits."
                )
                set_style_role(self._limit_status_by_role[role], 'text', tone='warning', size='caption')
        self._apply_model_limits()
        role_map = self._pending_role_map or {}
        cfg.smu.vbg_resource = role_map.get("Vbg") or ""
        cfg.smu.vtg_resource = role_map.get("Vtg") or ""
        cfg.smu.vbias_resource = role_map.get("Vbias") or ""
        cfg.smu.vbias2_resource = role_map.get("Vbias2") or ""
        cfg.smu.termination = self._pending_termination_text
        self._remember_visible_compliance()
        cfg.smu.compliance_by_addr = {
            address: dict(values)
            for address, values in self._compliance_by_addr.items()
        }
        if opened:
            first = cfg.smu.compliance_by_addr.get(opened[0], {})
            cfg.smu.curr_compliance_A = float(
                first.get("curr", cfg.smu.curr_compliance_A)
            )
            cfg.smu.volt_compliance_V = float(
                first.get("volt", cfg.smu.volt_compliance_V)
            )
        try:
            cfg.save()
        except Exception as exc:
            self._scan_status.setText(f"Connected, but config save failed: {exc}")
            set_style_role(self._scan_status, 'text', tone='warning', size='caption')

    def _set_spin_ranges(self, role: str, volt_max: float, curr_min_nA: float, curr_max_nA: float) -> bool:
        """Set the role's spinbox ranges silently; True if a displayed value was clamped."""
        clamped = False
        for spin, low, high in (
            (self._volt_comp_by_role[role], 0.1, volt_max),
            (self._curr_comp_by_role[role], curr_min_nA, curr_max_nA),
        ):
            before = spin.value()
            spin.blockSignals(True)
            spin.setRange(low, high)
            spin.blockSignals(False)
            clamped = clamped or abs(spin.value() - before) > 1e-12
        return clamped

    def _apply_model_limits(self) -> None:
        """Limit the spinboxes to what each connected SMU model supports."""
        for role, combo in self._role_combos.items():
            address = self._usable_address(combo.currentText())
            info = self._smu_info(role) if address else None
            if not info:
                continue
            ranges = self._range_list_A(role)
            clamped = self._set_spin_ranges(
                role,
                float(info.get("max_voltage_V", 200.0)),
                min(ranges) * 0.001 * 1e9,
                max(ranges) * 1.05 * 1e9,
            )
            model = info.get("model")
            if model:
                combo.setToolTip(
                    f"Keithley assigned to {role}.\nSelected: {address}\nModel: {model}"
                )
            self._show_current_range(role)
            if clamped:
                self._on_limit_edited(role)

    @Slot()
    def _on_disconnected(self):
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)
        for role in self._role_combos:
            self._set_spin_ranges(role, 200.0, 1.0, 1_050_000_000.0)
            self._curr_range_actual.pop(role, None)
            self._show_current_range(role)
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._apply_all_limits_btn.setEnabled(False)
        for role in self._role_combos:
            self._apply_limits_by_role[role].setEnabled(False)
            self._limit_status_by_role[role].setText("Not connected")
            self._limit_status_by_role[role].setToolTip("")
            set_style_role(self._limit_status_by_role[role], 'text', tone='muted', size='caption')


# ── Manual Control (Keithley) ─────────────────────────────────────────────────

class _ManualControlSection(QWidget):
    """Compact, collapsible front-panel controls for each Keithley role."""

    _CHANNELS = ("Vbg", "Vtg", "Vbias", "Vbias2")

    def __init__(self, smu_ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = smu_ctrl
        self._busy = False
        self._readback_timer = QTimer(self)
        self._readback_timer.setSingleShot(True)
        self._readback_timer.setInterval(200)
        self._readback_timer.timeout.connect(self._on_debounced_readback)
        self._confirmed_voltage: dict[str, float] = {}
        self._requested_voltage: dict[str, float] = {}
        self._pending_targets: dict[str, float] = {}
        self._pending_order: list[str] = []
        self._fast_active_role: Optional[str] = None
        self._fast_active_target: Optional[float] = None
        self._ramp_active_role: Optional[str] = None
        self._target_dirty: set[str] = set()
        self._readback_role: Optional[str] = None
        self._last_step_role: Optional[str] = None
        self._background_read_queue: list[str] = []
        self._background_read_active: Optional[str] = None
        self._build()
        self._wire()
        self._set_controls_enabled()

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        self.setObjectName("ManualSMUControls")
        lay.setContentsMargins(2, 4, 2, 4)
        lay.setSpacing(4)

        step_row = QHBoxLayout()
        step_row.addWidget(QLabel("Step size:"))
        self._step_spn = QDoubleSpinBox()
        self._step_spn.setRange(0.001, 200.0)
        self._step_spn.setDecimals(3)
        self._step_spn.setSingleStep(0.1)
        self._step_spn.setValue(
            max(0.001, float(getattr(cfg.smu, "manual_step_V", 0.1)))
        )
        self._step_spn.setSuffix(" V")
        self._step_spn.setAccessibleName("Manual voltage step size")
        self._step_spn.setToolTip(
            "Voltage change for each Up or Down click. Default: 0.1 V."
        )
        step_row.addWidget(self._step_spn, stretch=1)
        lay.addLayout(step_row)

        self._bias2_link = Bias2Control()
        self._bias2_link.mode.setCurrentIndex(self._bias2_link.mode.findData("follow"))
        self._bias2_link.mode.setEnabled(False)
        self._bias2_link.enable.setText("Link Vbias2 to Vbias")
        self._bias2_link.set_voltage_visible(False)
        lay.addWidget(self._bias2_link)

        self._voltage_lbl: dict[str, QLabel] = {}
        self._current_lbl: dict[str, QLabel] = {}
        self._output_lbl: dict[str, QLabel] = {}
        self._down_btn: dict[str, QPushButton] = {}
        self._read_btn_by_role: dict[str, QPushButton] = {}
        self._up_btn: dict[str, QPushButton] = {}
        self._zero_btn_by_role: dict[str, QPushButton] = {}
        self._target_spn: dict[str, QDoubleSpinBox] = {}
        self._ramp_btn_by_role: dict[str, QPushButton] = {}
        self._channel_widgets: dict[str, QWidget] = {}

        for role in self._CHANNELS:
            box = QFrame()
            self._channel_widgets[role] = box
            box.setProperty("fluentRole", "channelRow")
            box.setAccessibleName(f"{role} manual controls")
            box_lay = QVBoxLayout(box)
            box_lay.setContentsMargins(4, 5, 4, 5)
            box_lay.setSpacing(3)

            reading_row = QHBoxLayout()
            channel = QLabel(role)
            channel.setProperty("fluentRole", "sectionTitle")
            reading_row.addWidget(channel)
            output = QLabel("Output —")
            set_style_role(output, 'text', tone='muted', size='caption')
            output.setToolTip(f"Whether the {role} source output is switched on.")
            self._output_lbl[role] = output
            voltage = QLabel("Voltage: —")
            voltage.setToolTip(f"Last measured {role} output voltage.")
            current = QLabel("Current: —")
            current.setAlignment(Qt.AlignmentFlag.AlignRight)
            # The "(at limit)" suffix must never widen the narrow sidebar.
            current.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            current.setToolTip(f"Last measured {role} current.")
            self._voltage_lbl[role] = voltage
            self._current_lbl[role] = current
            reading_row.addWidget(voltage, stretch=1)
            reading_row.addWidget(inline_divider())
            reading_row.addWidget(current, stretch=2)
            box_lay.addLayout(reading_row)

            target_row = QHBoxLayout()
            target_row.setSpacing(3)
            target_row.addWidget(QLabel("Target:"))
            target = QDoubleSpinBox()
            target.setRange(-200.0, 200.0)
            target.setDecimals(3)
            target.setSingleStep(0.1)
            target.setSuffix(" V")
            target.setKeyboardTracking(False)
            target.setAccessibleName(f"{role} target voltage")
            target.setToolTip(
                f"Requested {role} voltage. The field keeps the requested value "
                "while the measured voltage remains visible above."
            )
            ramp = QPushButton("Ramp")
            ramp.setAccessibleName(f"Ramp {role} to target")
            ramp.setMinimumWidth(50)
            ramp.setToolTip(
                f"Read the live {role} voltage, then ramp safely to this target."
            )
            self._target_spn[role] = target
            self._ramp_btn_by_role[role] = ramp
            target.valueChanged.connect(
                lambda _value, r=role: self._target_dirty.add(r)
            )
            target.lineEdit().textEdited.connect(
                lambda _text, r=role: self._target_dirty.add(r)
            )
            target.lineEdit().returnPressed.connect(
                lambda r=role: self._on_ramp_to(r)
            )
            ramp.clicked.connect(lambda _=False, r=role: self._on_ramp_to(r))
            target_row.addWidget(target, stretch=1)
            target_row.addWidget(ramp)
            box_lay.addLayout(target_row)

            button_row = QHBoxLayout()
            button_row.setSpacing(3)
            down = QPushButton()
            read = QPushButton("Read")
            up = QPushButton()
            zero = QPushButton("0 V")
            down.setMinimumWidth(64)
            read.setMinimumWidth(44)
            up.setMinimumWidth(64)
            zero.setMinimumWidth(38)
            for button in (down, read, up, zero):
                button.setSizePolicy(
                    QSizePolicy.Policy.MinimumExpanding,
                    QSizePolicy.Policy.Fixed,
                )
            down.setToolTip(
                f"Decrease {role} by the selected step. All readings refresh after clicking pauses."
            )
            read.setToolTip(f"Refresh only the {role} voltage and current reading.")
            up.setToolTip(
                f"Increase {role} by the selected step. All readings refresh after clicking pauses."
            )
            zero.setToolTip(f"Read {role}, then ramp it safely to 0 V.")
            # Same role as the sweep Stop buttons; the Quick sidebar only
            # carries spectralRole across, not fluentAppearance.
            set_style_role(zero, 'stopAction')
            for button, action in ((down, "Decrease"), (read, "Read"), (up, "Increase"), (zero, "Zero")):
                button.setAccessibleName(f"{action} {role}")
            self._down_btn[role] = down
            self._read_btn_by_role[role] = read
            self._up_btn[role] = up
            self._zero_btn_by_role[role] = zero
            down.clicked.connect(lambda _=False, r=role: self._on_step(r, -1.0))
            read.clicked.connect(lambda _=False, r=role: self._launch("read_role", r))
            up.clicked.connect(lambda _=False, r=role: self._on_step(r, 1.0))
            zero.clicked.connect(lambda _=False, r=role: self._launch("zero", r))
            button_row.addWidget(down, stretch=1)
            button_row.addWidget(read)
            button_row.addWidget(up, stretch=1)
            button_row.addWidget(inline_divider())
            button_row.addWidget(zero)
            button_row.addWidget(output)
            box_lay.addLayout(button_row)
            lay.addWidget(box)

        self._update_step_button_text()
        self._step_spn.valueChanged.connect(self._update_step_button_text)
        self._bias2_link.changed.connect(self._set_controls_enabled)
        self._bias2_link.changed.connect(self._update_link_target)
        self._target_spn["Vbias"].valueChanged.connect(self._update_link_target)

        global_row = QHBoxLayout()
        self._read_all_btn = QPushButton("Read All")
        self._zero_all_btn = QPushButton("All → 0 V")
        set_style_role(self._zero_all_btn, 'stopAction')
        self._read_all_btn.setToolTip("Refresh all connected Keithley readings.")
        self._zero_all_btn.setToolTip("Ramp every connected Keithley safely to 0 V.")
        self._read_all_btn.clicked.connect(self._on_read)
        self._zero_all_btn.clicked.connect(lambda: self._launch("zero_all"))
        global_row.addWidget(self._read_all_btn)
        global_row.addWidget(self._zero_all_btn)
        lay.addLayout(global_row)

        self._status_lbl = QLabel("Idle — connect SMU first.")
        set_style_role(self._status_lbl, 'text', tone='muted', size='caption')
        self._status_lbl.setWordWrap(True)
        lay.addWidget(self._status_lbl)

    def _wire(self) -> None:
        if self._ctrl is None:
            return
        self._ctrl.connected.connect(self._on_smu_connected)
        self._ctrl.disconnected.connect(self._on_smu_disconnected)
        self._ctrl.readings_ready.connect(self._on_controller_readings_ready)
        manual_finished = getattr(self._ctrl, "manual_finished", None)
        if manual_finished is not None:
            manual_finished.connect(self._on_manual_finished)
        manual_error = getattr(self._ctrl, "manual_error", None)
        if manual_error is not None:
            manual_error.connect(self._on_manual_error)

    @Slot()
    def _update_step_button_text(self) -> None:
        text = f"{self._step_spn.value():g}"
        for role in self._CHANNELS:
            self._down_btn[role].setText(f"▼ -{text}")
            self._up_btn[role].setText(f"▲ +{text}")

    def _role_available(self, role: str) -> bool:
        if not self._ctrl or not getattr(self._ctrl, "is_connected", False):
            return False
        check = getattr(self._ctrl, "role_is_available", None)
        if callable(check):
            try:
                return bool(check(role))
            except Exception:
                return False
        return True

    def _set_controls_enabled(self) -> None:
        connected = bool(
            self._ctrl and getattr(self._ctrl, "is_connected", False)
        )
        linked = self._bias2_link.settings()["bias2_mode"] == "follow"
        self._bias2_link.refresh_visibility(bool(getattr(cfg.smu, "vbias2_resource", "")) or (connected and self._role_available("Vbias2")))
        self._bias2_link.setEnabled(not self._busy and self._fast_active_role is None)
        for role in self._CHANNELS:
            if role == "Vbias2":
                self._channel_widgets[role].setVisible(linked or bool(getattr(cfg.smu, "vbias2_resource", "")) or (connected and self._role_available(role)))
            enabled = connected and self._role_available(role) and not self._busy
            self._down_btn[role].setEnabled(enabled)
            self._read_btn_by_role[role].setEnabled(enabled)
            self._up_btn[role].setEnabled(enabled)
            self._zero_btn_by_role[role].setEnabled(enabled)
            self._target_spn[role].setEnabled(enabled)
            self._ramp_btn_by_role[role].setEnabled(enabled)
            if role == "Vbias2" and linked:
                for control in (self._down_btn[role], self._up_btn[role], self._zero_btn_by_role[role], self._target_spn[role], self._ramp_btn_by_role[role]):
                    control.setEnabled(False)
        self._read_all_btn.setEnabled(connected and not self._busy)
        self._zero_all_btn.setEnabled(connected and not self._busy)
        self._step_spn.setEnabled(not self._busy)

    def _launch(self, action: str, role: str = "", value: float = 0.0) -> None:
        if self._busy:
            return
        self._cancel_background_refresh()
        if not self._ctrl or not getattr(self._ctrl, "is_connected", False):
            self._on_manual_error("SMU not connected.")
            return
        command = getattr(self._ctrl, "manual_control", None)
        if not callable(command):
            self._on_manual_error("Manual Keithley control is unavailable.")
            return
        self._busy = True
        self._set_controls_enabled()
        set_style_role(self._status_lbl, 'text', tone='warning', size='caption')
        if action == "read_role":
            self._status_lbl.setText(f"Reading {role} voltage and current...")
        elif action == "step":
            direction = "up" if value > 0 else "down"
            self._status_lbl.setText(f"Reading {role}, then stepping {direction}…")
        elif action == "ramp_to":
            self._status_lbl.setText(f"Reading {role}, then ramping to {value:+.3f} V…")
        elif action == "read":
            self._status_lbl.setText("Reading Keithley voltages and currents…")
        elif action == "zero_all":
            self._status_lbl.setText("Ramping all Keithleys to 0 V…")
        else:
            self._status_lbl.setText(f"Reading {role}, then ramping to 0 V…")
        ramp_step = self._step_spn.value() if action == "ramp_to" else cfg.ramp.step_V
        command(
            action,
            role,
            float(value),
            ramp_step_V=ramp_step,
            delay_s=cfg.ramp.delay_s,
            **({"bias2_settings": self._bias2_link.settings()} if role == "Vbias" and self._bias2_link.settings()["bias2_mode"] == "follow" else {}),
        )

    def _set_target_value(self, role: str, value: float) -> None:
        target = self._target_spn[role]
        target.blockSignals(True)
        try:
            target.setValue(float(value))
        finally:
            target.blockSignals(False)
        if role == "Vbias":
            self._update_link_target()

    def _update_link_target(self, *_):
        settings = self._bias2_link.settings()
        if settings["bias2_mode"] == "follow":
            target = self._target_spn["Vbias"].value() + settings["bias2_offset_v"]
            self._set_target_value("Vbias2", target)
            self._bias2_link.summary.setText(f"Vbias2 = Vbias + offset = {target:+.6g} V")

    @Slot(str)
    def _on_ramp_to(self, role: str) -> None:
        if self._busy:
            return
        if not self._role_available(role):
            self._on_manual_error(f"No connected Keithley is assigned to {role}.")
            return
        target_editor = self._target_spn[role]
        target_editor.interpretText()
        target = float(target_editor.value())
        self._target_dirty.add(role)
        self._ramp_active_role = role
        self._launch("ramp_to", role, target)

    @Slot(str, float)
    def _on_step(self, role: str, direction: float) -> None:
        if self._busy:
            return
        if not self._ctrl or not getattr(self._ctrl, "is_connected", False):
            self._on_manual_error("SMU not connected.")
            return
        if not self._role_available(role):
            self._on_manual_error(f"No connected Keithley is assigned to {role}.")
            return
        command = getattr(self._ctrl, "manual_control", None)
        if not callable(command):
            self._on_manual_error("Manual Keithley control is unavailable.")
            return

        self._cancel_background_refresh()
        base = self._requested_voltage.get(role)
        if base is None:
            base = self._confirmed_voltage.get(role)
        if base is None:
            self._launch("read_role", role)
            return

        self._readback_timer.stop()
        self._readback_role = None
        self._last_step_role = role
        target = base + float(direction) * self._step_spn.value()
        self._requested_voltage[role] = target
        self._target_dirty.discard(role)
        self._set_target_value(role, target)
        self._pending_targets[role] = target
        if role not in self._pending_order:
            self._pending_order.append(role)
        self._voltage_lbl[role].setText(f"Voltage: {target:+.3f} V")
        set_style_role(self._status_lbl, 'text', tone='success', size='caption')
        self._status_lbl.setText(f"{role} target: {target:+.3f} V")
        self._dispatch_next_fast()

    def _dispatch_next_fast(self) -> None:
        if self._busy or self._fast_active_role is not None:
            return
        if not self._ctrl or not getattr(self._ctrl, "is_connected", False):
            return
        command = getattr(self._ctrl, "manual_control", None)
        if not callable(command):
            return
        while self._pending_order:
            role = self._pending_order.pop(0)
            target = self._pending_targets.pop(role, None)
            if target is None or not self._role_available(role):
                continue
            self._fast_active_role = role
            self._fast_active_target = target
            self._bias2_link.setEnabled(False)
            command(
                "set_fast",
                role,
                target,
                ramp_step_V=cfg.ramp.step_V,
                delay_s=0.0,
                **({"bias2_settings": self._bias2_link.settings()} if role == "Vbias" and self._bias2_link.settings()["bias2_mode"] == "follow" else {}),
            )
            return

    def _cancel_background_refresh(self) -> None:
        """Cancel delayed and not-yet-started reads, preserving an in-flight read."""
        self._readback_timer.stop()
        self._readback_role = None
        self._background_read_queue.clear()

    def _dispatch_next_background_read(self) -> None:
        if (
            self._busy
            or self._background_read_active is not None
            or self._fast_active_role is not None
            or self._pending_targets
        ):
            return
        command = getattr(self._ctrl, "manual_control", None)
        if not callable(command):
            self._background_read_queue.clear()
            return
        while self._background_read_queue:
            role = self._background_read_queue.pop(0)
            if not self._role_available(role):
                continue
            self._background_read_active = role
            command(
                "read_role",
                role,
                0.0,
                ramp_step_V=cfg.ramp.step_V,
                delay_s=cfg.ramp.delay_s,
            )
            return

    @Slot()
    def _on_read(self) -> None:
        self._launch("read")

    @Slot()
    def _on_debounced_readback(self) -> None:
        """Refresh every Keithley, adjusted role first, one query at a time."""
        role = self._readback_role
        self._readback_role = None
        if (
            not role
            or self._busy
            or self._fast_active_role is not None
            or role in self._pending_targets
            or not self._role_available(role)
        ):
            return
        self._background_read_queue = [role]
        self._background_read_queue.extend(
            candidate
            for candidate in self._CHANNELS
            if candidate != role and self._role_available(candidate)
        )
        self._dispatch_next_background_read()

    @staticmethod
    def _finite_float(value) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number == number and abs(number) != float("inf") else None

    @Slot(object)
    def _on_controller_readings_ready(self, readings: object) -> None:
        if not isinstance(readings, dict):
            return
        _record_spectrum_readback(self, "smu", dict(readings))
        for role, voltage_key, current_key in (
            ("Vbg", "Vbg_meas", "Ibg"),
            ("Vtg", "Vtg_meas", "Itg"),
            ("Vbias", "Vbias_meas", "Ibias"),
            ("Vbias2", "Vbias2_meas", "Ibias2"),
        ):
            if voltage_key not in readings and current_key not in readings:
                continue
            if f"{role}_output" in readings:
                self._set_output_state(role, readings.get(f"{role}_output"))
            voltage = self._finite_float(readings.get(voltage_key))
            current = self._finite_float(readings.get(current_key))
            if voltage_key in readings:
                if voltage is not None:
                    self._confirmed_voltage[role] = voltage
                    if (
                        role != self._fast_active_role
                        and role not in self._pending_targets
                    ):
                        self._requested_voltage[role] = voltage
                        self._voltage_lbl[role].setText(
                            f"Voltage: {voltage:+.3f} V"
                        )
                    if (
                        role not in self._target_dirty
                        and role != self._ramp_active_role
                        and role != self._fast_active_role
                        and role not in self._pending_targets
                    ):
                        self._set_target_value(role, voltage)
                elif (
                    role != self._fast_active_role
                    and role not in self._pending_targets
                ):
                    self._voltage_lbl[role].setText("Voltage: —")
            if current_key in readings:
                self._show_current(role, current)

    def _set_output_state(self, role: str, state) -> None:
        label = self._output_lbl[role]
        if state is True:
            label.setText("Output ON")
            set_style_role(label, 'text', tone='info', size='caption', strong=True)
        elif state is False:
            label.setText("Output OFF")
            set_style_role(label, 'text', tone='muted', size='caption')
        else:
            label.setText("Output —")
            set_style_role(label, 'text', tone='muted', size='caption')

    def _show_current(self, role: str, current: Optional[float]) -> None:
        label = self._current_lbl[role]
        current_text = "Current: —" if current is None else f"Current: {current * 1e9:.4g} nA"
        limit = None
        getter = getattr(self._ctrl, "applied_current_limit", None)
        if current is not None and callable(getter):
            try:
                limit = getter(role)
                limit = None if limit is None else float(limit)
            except Exception:
                limit = None
        fraction = float(getattr(cfg.smu, "compliance_trip_fraction", 0.95))
        at_limit = current is not None and limit and abs(current) >= fraction * limit
        if at_limit:
            current_text += " (at limit)"
            tooltip = (f"The {role} SMU is current-limited, so the sample is not at "
                       "the requested voltage.")
        else:
            tooltip = f"Last measured {role} current."
        label.setText(current_text)
        if label.toolTip() != tooltip:
            label.setToolTip(tooltip)
        set_style_role(label, 'text' if at_limit else '', tone='danger' if at_limit else '')

    @Slot(list)
    def _on_smu_connected(self, _opened: list) -> None:
        self._cancel_background_refresh()
        self._background_read_active = None
        self._busy = False
        self._set_controls_enabled()
        set_style_role(self._status_lbl, 'text', tone='muted', size='caption')
        self._status_lbl.setText("Connected — live readings shown above.")

    @Slot()
    def _on_smu_disconnected(self) -> None:
        self._cancel_background_refresh()
        self._spectrum_readbacks = {}
        self._busy = False
        self._confirmed_voltage.clear()
        self._requested_voltage.clear()
        self._pending_targets.clear()
        self._pending_order.clear()
        self._fast_active_role = None
        self._fast_active_target = None
        self._ramp_active_role = None
        self._target_dirty.clear()
        self._readback_role = None
        self._last_step_role = None
        self._background_read_active = None
        for role in self._CHANNELS:
            self._voltage_lbl[role].setText("Voltage: —")
            self._show_current(role, None)
            self._set_output_state(role, None)
            self._set_target_value(role, 0.0)
        self._set_controls_enabled()
        set_style_role(self._status_lbl, 'text', tone='muted', size='caption')
        self._status_lbl.setText("Idle — connect SMU first.")

    @Slot(str, str, float)
    def _on_manual_finished(self, action: str, role: str, _voltage: float) -> None:
        if action == "read_role" and role == self._background_read_active:
            self._background_read_active = None
            self._dispatch_next_background_read()
            return

        if action == "set_fast":
            voltage = self._finite_float(_voltage)
            if role == self._fast_active_role:
                if voltage is not None:
                    self._confirmed_voltage[role] = voltage
                self._fast_active_role = None
                self._fast_active_target = None
            set_style_role(self._status_lbl, 'text', tone='success', size='caption')
            if voltage is not None:
                self._status_lbl.setText(f"{role} set to {voltage:+.3f} V")
            else:
                self._status_lbl.setText(f"{role} voltage updated.")
            if self._pending_order:
                self._dispatch_next_fast()
            else:
                self._readback_role = self._last_step_role or role
                self._last_step_role = None
                self._readback_timer.start()
            return

        was_busy = self._busy
        self._busy = False
        self._set_controls_enabled()
        set_style_role(self._status_lbl, 'text', tone='success', size='caption')
        if action == "ramp_to":
            voltage = self._finite_float(_voltage)
            self._ramp_active_role = None
            if voltage is not None:
                self._requested_voltage[role] = voltage
                self._set_target_value(role, voltage)
            self._target_dirty.discard(role)
            self._status_lbl.setText(
                f"{role} reached {voltage:+.3f} V."
                if voltage is not None
                else f"{role} ramp completed."
            )
        elif action == "zero":
            self._requested_voltage[role] = 0.0
            self._confirmed_voltage[role] = 0.0
            self._target_dirty.discard(role)
            self._set_target_value(role, 0.0)
            self._status_lbl.setText(f"{role} reached 0 V.")
        elif action == "zero_all":
            for candidate in self._CHANNELS:
                if self._role_available(candidate):
                    self._requested_voltage[candidate] = 0.0
                    self._confirmed_voltage[candidate] = 0.0
                    self._target_dirty.discard(candidate)
                    self._set_target_value(candidate, 0.0)
            self._status_lbl.setText("All connected Keithleys reached 0 V.")
        elif action == "read_role":
            if was_busy:
                self._status_lbl.setText(f"{role} reading refreshed.")
        else:
            self._status_lbl.setText("Keithley readings refreshed.")
        self._dispatch_next_fast()

    @Slot(str)
    def _on_manual_error(self, message: str) -> None:
        if self._background_read_active is not None:
            self._background_read_active = None
            set_style_role(self._status_lbl, 'text', tone='danger', size='caption')
            self._status_lbl.setText(f"Read error: {str(message)[:155]}")
            self._dispatch_next_background_read()
            return

        self._readback_timer.stop()
        self._busy = False
        failed_role = self._fast_active_role
        self._fast_active_role = None
        self._fast_active_target = None
        self._ramp_active_role = None
        self._pending_targets.clear()
        self._pending_order.clear()
        self._readback_role = None
        self._last_step_role = None
        self._background_read_queue.clear()
        if failed_role:
            self._confirmed_voltage.pop(failed_role, None)
            self._requested_voltage.pop(failed_role, None)
        self._set_controls_enabled()
        set_style_role(self._status_lbl, 'text', tone='danger', size='caption')
        self._status_lbl.setText(f"Error: {str(message)[:160]}")


# ── Motion / PM workers ───────────────────────────────────────────────────────

class _RotWorker(QObject):
    """Read angle or move to target for one rotation slot."""
    position  = Signal(float)   # current angle in degrees
    finished  = Signal()
    error     = Signal(str)

    def __init__(self, rot_ctrl, slot: str, mode: str, target: float = 0.0):
        super().__init__()
        self._ctrl   = rot_ctrl
        self._slot   = slot
        self._mode   = mode     # "read" | "move" | "home"
        self._target = target

    @Slot()
    def run(self):
        import time
        try:
            adapter = self._ctrl.adapter(self._slot)
            if self._mode == "read":
                pos = float(adapter.get_position())
                self.position.emit(pos)
            elif self._mode == "home":
                adapter.home()
                time.sleep(0.3)
                pos = float(adapter.get_position())
                self.position.emit(pos)
            else:  # "move"
                pos = move_and_verify(adapter, self._target)
                self.position.emit(pos)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class _StageWorker(QObject):
    """Read position or move to target for the linear stage."""
    position  = Signal(float)
    finished  = Signal()
    error     = Signal(str)

    def __init__(self, stage_ctrl, mode: str, target: float = 0.0):
        super().__init__()
        self._ctrl   = stage_ctrl
        self._mode   = mode     # "read" | "move" | "home"
        self._target = target

    @Slot()
    def run(self):
        import time
        try:
            adapter = self._ctrl.adapter
            if self._mode == "read":
                pos = float(adapter.get_position())
                self.position.emit(pos)
            elif self._mode == "home":
                adapter.home()
                time.sleep(0.3)
                pos = float(adapter.get_position())
                self.position.emit(pos)
            else:  # "move"
                pos = move_and_verify(adapter, self._target)
                self.position.emit(pos)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class _PMReadWorker(QObject):
    """Single power reading from PM100D."""
    reading  = Signal(float)   # power in Watts
    details = Signal(object)
    finished = Signal()
    error    = Signal(str)

    def __init__(self, pm_ctrl):
        super().__init__()
        self._ctrl = pm_ctrl

    @Slot()
    def run(self):
        try:
            from app.power_reading import read_power
            reading = read_power(self._ctrl.adapter)
            self.reading.emit(reading.corrected_w)
            self.details.emit(reading)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


# ── Rotation Section ──────────────────────────────────────────────────────────

_ROTATION_DISPLAY_NAMES = {
    "rot1": "RotIn (Excitation)",
    "rot2": "RotOut (Detection)",
}

class _RotationBlock(QWidget):
    """One rotation mount block (rot1 or rot2)."""

    def __init__(self, slot: str, rot_ctrl, parent=None):
        super().__init__(parent)
        self._slot = slot
        self._ctrl = rot_ctrl
        self._axes: list[int] = [1]
        self._cfg = getattr(cfg.rotation, slot)
        self._axes_known = False
        self._pending_operation = ""
        self._operation_error = ""
        self._rot_worker: Optional[object] = None   # keep Python ref so GC can't destroy it
        self._build()
        self._wire()

    def _build(self):
        lay = QVBoxLayout(self)

        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("Type:"))
        self._type_combo = QComboBox()
        self._type_combo.addItems([
            "<none>", "Thorlabs Elliptec", "Newport ESP300 (shared)",
            "Newport ESP301 (shared)",
        ])
        type_map = {
            "none": "<none>",
            "elliptec": "Thorlabs Elliptec",
            "esp300": "Newport ESP300 (shared)",
            "esp301": "Newport ESP301 (shared)",
        }
        self._type_combo.setCurrentText(type_map.get((self._cfg.backend or "none").lower(), "<none>"))
        type_row.addWidget(self._type_combo)
        lay.addLayout(type_row)

        addr_row = QHBoxLayout()
        self._refresh_btn = QPushButton("Refresh")
        self._addr_combo  = QComboBox()
        self._addr_combo.setMinimumWidth(160)
        self._asrl_chk = QCheckBox("incl. ASRL VISA")
        self._asrl_chk.setToolTip(
            "Also scan ASRL (serial) VISA resources when refreshing.\n"
            "Warning: slow — each COM port is opened and timed out.\n"
            "COM ports are always listed as ASRL::COMx::INSTR for free\n"
            "(no scan needed). Only enable this if you need full VISA ASRL."
        )
        addr_row.addWidget(self._refresh_btn)
        addr_row.addWidget(self._asrl_chk)
        addr_row.addWidget(self._addr_combo)
        lay.addLayout(addr_row)

        self._axis_row_widget = QWidget()
        axis_layout = QVBoxLayout(self._axis_row_widget)
        axis_layout.setContentsMargins(0, 0, 0, 0)
        axis_row = QHBoxLayout()
        axis_layout.addLayout(axis_row)
        self._scan_axes_btn = QPushButton("Scan Axes")
        self._axis_combo = QComboBox()
        self._axis_combo.addItem(str(int(self._cfg.esp300_axis or (1 if self._slot == "rot1" else 2))))
        axis_row.addWidget(self._scan_axes_btn)
        axis_row.addWidget(QLabel("Axis:"))
        axis_row.addWidget(self._axis_combo)
        self._serial_row_widget = QWidget()
        serial_row = QHBoxLayout(self._serial_row_widget)
        serial_row.setContentsMargins(0, 0, 0, 0)
        serial_row.addWidget(QLabel("Serial link:"))
        self._baud_combo = QComboBox()
        self._baud_combo.addItem("USB · 921600 baud", 921600)
        self._baud_combo.addItem("RS-232 · 19200 baud", 19200)
        for baud in (9600, 38400, 57600, 115200):
            self._baud_combo.addItem(f"RS-232 · {baud} baud", baud)
        saved_baud = int(getattr(self._cfg, "esp301_baud", 921600))
        baud_index = self._baud_combo.findData(saved_baud)
        self._baud_combo.setCurrentIndex(max(0, baud_index))
        self._baud_combo.setToolTip(
            "ESP301 USB uses 921600 baud. For an RS-232 cable, match the "
            "controller's serial setting (default 19200). This only changes the PC connection."
        )
        serial_row.addWidget(self._baud_combo)
        axis_layout.addWidget(self._serial_row_widget)
        self._axis_row_widget.setVisible(False)
        lay.addWidget(self._axis_row_widget)

        btn_row = QHBoxLayout()
        self._connect_btn    = QPushButton("Connect")
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._disconnect_btn)
        lay.addLayout(btn_row)

        self._status = _status_label("Disconnected", 'muted')
        self._status.setWordWrap(True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self._status)

        self._mapping_hint = QLabel("")
        self._mapping_hint.setWordWrap(True)
        set_style_role(self._mapping_hint, 'text', tone='muted', size='caption')
        lay.addWidget(self._mapping_hint)

        self._profile_group = QGroupBox("Newport per-axis motion profile")
        profile_lay = QVBoxLayout(self._profile_group)
        fraction_row = QHBoxLayout()
        fraction_row.addWidget(QLabel("Velocity:"))
        self._velocity_pct = QDoubleSpinBox()
        self._velocity_pct.setRange(1.0, 100.0)
        self._velocity_pct.setDecimals(0)
        self._velocity_pct.setSuffix("% of VU")
        self._velocity_pct.setValue(
            100.0 * float(getattr(self._cfg, "esp300_velocity_fraction", 1.0))
        )
        fraction_row.addWidget(self._velocity_pct)
        fraction_row.addWidget(QLabel("Accel/decel:"))
        self._acceleration_pct = QDoubleSpinBox()
        self._acceleration_pct.setRange(1.0, 100.0)
        self._acceleration_pct.setDecimals(0)
        self._acceleration_pct.setSuffix("% of AU")
        self._acceleration_pct.setValue(
            100.0 * float(getattr(self._cfg, "esp300_acceleration_fraction", 0.5))
        )
        fraction_row.addWidget(self._acceleration_pct)
        profile_lay.addLayout(fraction_row)
        profile_buttons = QHBoxLayout()
        self._query_profile_btn = QPushButton("Query")
        self._apply_profile_btn = QPushButton("Apply + verify")
        self._save_profile_btn = QPushButton("Save controller (SM)")
        self._save_profile_btn.setToolTip(
            "Save the complete shared Newport configuration for all axes to non-volatile memory."
        )
        profile_buttons.addWidget(self._query_profile_btn)
        profile_buttons.addWidget(self._apply_profile_btn)
        profile_buttons.addWidget(self._save_profile_btn)
        profile_lay.addLayout(profile_buttons)
        self._profile_status = QLabel("Connect to query this axis's limits.")
        self._profile_status.setWordWrap(True)
        profile_lay.addWidget(self._profile_status)
        self._profile_group.setVisible(False)
        lay.addWidget(self._profile_group)

        lay.addWidget(_separator())

        # ── position / control (enabled after connect) ────────────────────
        pos_row = QHBoxLayout()
        pos_row.addWidget(QLabel("Angle:"))
        self._pos_lbl = QLabel("— °")
        set_style_role(self._pos_lbl, 'text', tone='muted')
        self._pos_lbl.setToolTip("Last read angle. Click Read to refresh.")
        self._pos_lbl.setMinimumWidth(72)
        pos_row.addWidget(self._pos_lbl)
        self._read_pos_btn = QPushButton("Read")
        _set_sidebar_action_button_width(self._read_pos_btn)
        self._read_pos_btn.setToolTip("Read the current angle from the motor.")
        self._read_pos_btn.setEnabled(False)
        pos_row.addWidget(self._read_pos_btn)
        lay.addLayout(pos_row)

        move_row = QHBoxLayout()
        move_row.addWidget(QLabel("Target:"))
        self._target_spn = QDoubleSpinBox()
        self._target_spn.setRange(-3600.0, 3600.0)
        self._target_spn.setDecimals(3)
        self._target_spn.setSuffix(" °")
        self._target_spn.setToolTip("Absolute angle to move to.")
        self._target_spn.setEnabled(False)
        move_row.addWidget(self._target_spn)
        self._move_btn = QPushButton("Move")
        _set_sidebar_action_button_width(self._move_btn)
        self._move_btn.setToolTip("Move to the target angle.")
        self._move_btn.setEnabled(False)
        self._home_btn = QPushButton("Home")
        _set_sidebar_action_button_width(self._home_btn)
        self._home_btn.setToolTip("Move to the home (0°) position.")
        self._home_btn.setEnabled(False)
        move_row.addWidget(self._move_btn)
        move_row.addWidget(self._home_btn)
        lay.addLayout(move_row)

        jog_row = QHBoxLayout()
        jog_row.addWidget(QLabel("Jog:"))
        self._jog_spn = QDoubleSpinBox()
        self._jog_spn.setRange(0.001, 360.0)
        self._jog_spn.setDecimals(3)
        self._jog_spn.setValue(1.0)
        self._jog_spn.setSuffix(" °")
        self._jog_spn.setToolTip("Step size for jog buttons.")
        self._jog_spn.setEnabled(False)
        jog_row.addWidget(self._jog_spn)
        self._jog_neg_btn = QPushButton("−")
        _set_sidebar_action_button_width(self._jog_neg_btn, compact=True)
        self._jog_neg_btn.setToolTip("Jog by −step.")
        self._jog_neg_btn.setEnabled(False)
        self._jog_pos_btn = QPushButton("+")
        _set_sidebar_action_button_width(self._jog_pos_btn, compact=True)
        self._jog_pos_btn.setToolTip("Jog by +step.")
        self._jog_pos_btn.setEnabled(False)
        jog_row.addWidget(self._jog_neg_btn)
        jog_row.addWidget(self._jog_pos_btn)
        lay.addLayout(jog_row)

        self._ctrl_widgets = [
            self._read_pos_btn, self._target_spn, self._move_btn,
            self._home_btn, self._jog_spn, self._jog_neg_btn, self._jog_pos_btn,
        ]
        self._rot_thread: Optional[QThread] = None

    def _wire(self):
        self._type_combo.currentTextChanged.connect(self._on_type_changed)
        self._refresh_btn.clicked.connect(self._on_refresh)
        self._addr_combo.currentTextChanged.connect(self._on_addr_changed)
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(self._on_disconnect)
        self._scan_axes_btn.clicked.connect(self._on_scan_axes)
        self._axis_combo.currentTextChanged.connect(self._on_axis_changed)
        self._baud_combo.currentIndexChanged.connect(self._on_baud_changed)
        self._ctrl.connected.connect(self._on_connected)
        self._ctrl.disconnected.connect(self._on_disconnected)
        self._ctrl.error.connect(self._on_controller_error)
        self._ctrl.axes_scanned.connect(self._on_axes_scanned)
        if hasattr(self._ctrl, "operation_finished"):
            self._ctrl.operation_finished.connect(self._on_operation_finished)
        if hasattr(self._ctrl, "motion_profile_ready"):
            self._ctrl.motion_profile_ready.connect(self._on_motion_profile)
        if hasattr(self._ctrl, "settings_saved"):
            self._ctrl.settings_saved.connect(self._on_settings_saved)
        self._rot_scan_thread: Optional[QThread] = None
        self._read_pos_btn.clicked.connect(lambda: self._launch_rot("read"))
        self._move_btn.clicked.connect(self._on_move)
        self._home_btn.clicked.connect(lambda: self._launch_rot("home"))
        self._jog_neg_btn.clicked.connect(lambda: self._on_jog(-1))
        self._jog_pos_btn.clicked.connect(lambda: self._on_jog(+1))
        self._query_profile_btn.clicked.connect(
            lambda: self._ctrl.inspect_motion_profile(self._slot)
        )
        self._apply_profile_btn.clicked.connect(self._apply_motion_profile)
        self._save_profile_btn.clicked.connect(self._save_motion_profile)
        self._on_type_changed(self._type_combo.currentText())
        self._apply_saved_address()
        self._apply_mapping_hint()

    def _set_ctrl_enabled(self, enabled: bool):
        for w in self._ctrl_widgets:
            w.setEnabled(enabled)

    def _set_profile_enabled(self, enabled: bool):
        for widget in (
            self._query_profile_btn, self._apply_profile_btn, self._save_profile_btn,
            self._velocity_pct, self._acceleration_pct,
        ):
            widget.setEnabled(bool(enabled))

    def _launch_rot(self, mode: str, target: float = 0.0):
        if self._rot_thread and self._rot_thread.isRunning():
            return
        self._set_ctrl_enabled(False)
        worker = _RotWorker(self._ctrl, self._slot, mode, target)
        thread = QThread()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.position.connect(self._on_position)
        # Use proper @Slot methods (not lambdas) so Qt AutoConnection queues
        # delivery to the GUI thread instead of executing on the worker thread.
        worker.error.connect(self._on_rot_error)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._on_rot_done)
        self._rot_worker = worker   # prevent Python GC from destroying the worker
        self._rot_thread = thread
        thread.start()

    @Slot(str)
    def _on_rot_error(self, msg: str):
        self._show_rotation_error(msg)

    def _show_rotation_error(self, message: str):
        # Keep the complete first diagnostic line visible, with normal layout
        # wrapping. Tracebacks and any additional controller details remain
        # available without truncation to mouse and accessibility users.
        summary = next((line.strip() for line in message.splitlines() if line.strip()), "Unknown error")
        self._status.setText(f"Rotation error\n{summary}")
        self._status.setToolTip(message)
        self._status.setAccessibleDescription(message)
        set_style_role(self._status, 'text', tone='danger', strong=True)

    @Slot()
    def _on_rot_done(self):
        self._rot_worker = None   # allow GC now that the thread is done
        self._set_ctrl_enabled(self._ctrl.is_connected(self._slot))

    @Slot()
    def _on_move(self):
        self._launch_rot("move", self._target_spn.value())

    @Slot(int)
    def _on_jog(self, sign: int):
        # Read current display value and offset by jog step
        cur_text = self._pos_lbl.text().replace("°", "").strip()
        try:
            cur = float(cur_text)
        except ValueError:
            cur = 0.0
        target = cur + sign * self._jog_spn.value()
        self._target_spn.setValue(target)
        self._launch_rot("move", target)

    @Slot(float)
    def _on_position(self, pos: float):
        self._pos_lbl.setText(f"{pos:+.3f} °")
        set_style_role(self._pos_lbl, 'text', tone='primary')
        self._target_spn.setValue(pos)
        _record_spectrum_readback(self, "rotation_" + self._slot, {"position_deg": float(pos)})

    @Slot(str)
    def _on_type_changed(self, type_str: str):
        self._cfg.backend = {
            "<none>": "none",
            "Thorlabs Elliptec": "elliptec",
            "Newport ESP300 (shared)": "esp300",
            "Newport ESP301 (shared)": "esp301",
        }.get(type_str, "none")
        is_esp = self._newport_model() is not None
        self._axis_row_widget.setVisible(is_esp)
        self._profile_group.setVisible(is_esp)
        self._set_profile_enabled(is_esp and self._ctrl.is_connected(self._slot))
        self._axes_known = False
        self._update_connection_controls()
        self._apply_mapping_hint()

    def _newport_model(self):
        return {
            "Newport ESP300 (shared)": "esp300",
            "Newport ESP301 (shared)": "esp301",
        }.get(self._type_combo.currentText())

    def _newport_options(self):
        model = self._newport_model() or "esp300"
        return {"model": model, "baud": (
            int(self._baud_combo.currentData()) if model == "esp301" else None
        )}

    def _update_connection_controls(self):
        busy = bool(self._pending_operation)
        connected = self._ctrl.is_connected(self._slot)
        for widget in (self._type_combo, self._addr_combo, self._axis_combo,
                       self._baud_combo, self._refresh_btn, self._asrl_chk):
            widget.setEnabled(not busy and not connected)
        self._scan_axes_btn.setEnabled(not busy and not connected and bool(self._newport_model()))
        can_connect = (not self._newport_model() or not self._axes_known
                       or bool(self._axes))
        self._connect_btn.setEnabled(not busy and not connected and can_connect)
        self._disconnect_btn.setEnabled(not busy and connected)
        self._serial_row_widget.setVisible(
            self._newport_model() == "esp301"
            and self._addr_combo.currentText().upper().startswith(("ASRL", "COM"))
        )

    def _begin_connection_operation(self, operation):
        self._pending_operation = operation
        self._operation_error = ""
        self._update_connection_controls()

    @Slot(str, str)
    def _on_operation_finished(self, slot, operation):
        if slot != self._slot or operation != self._pending_operation:
            return
        self._pending_operation = ""
        self._update_connection_controls()

    @Slot(str)
    def _on_controller_error(self, message):
        # A shared controller emits errors for both mounts. Keep them local.
        if not message.startswith(f"Rotation {self._slot} "):
            return
        self._operation_error = message.splitlines()[0]
        self._show_rotation_error(message)

    @Slot(int)
    def _on_baud_changed(self, _index):
        self._cfg.esp301_baud = int(self._baud_combo.currentData())
        self._axes_known = False
        self._update_connection_controls()
        self._apply_mapping_hint()

    @Slot()
    def _on_refresh(self):
        if self._pending_operation or self._ctrl.is_connected(self._slot):
            return
        t = self._type_combo.currentText()
        if t == "Thorlabs Elliptec":
            self._set_address_choices(_list_com_ports())
        elif self._newport_model():
            if self._rot_scan_thread and self._rot_scan_thread.isRunning():
                return
            self._begin_connection_operation("resources")
            # Build COM-port-derived ASRL addresses instantly (no VISA timeout)
            self._fast_asrl = _com_ports_as_asrl()
            self._set_address_choices(self._fast_asrl)
            # Then kick off a background VISA scan for GPIB/USB (and optionally ASRL)
            prefixes = ("ASRL", "GPIB", "USB") if self._asrl_chk.isChecked() \
                       else ("GPIB", "USB")
            self._refresh_btn.setEnabled(False)
            self._status.setText("Scanning VISA…")
            set_style_role(self._status, 'text', tone='warning', strong=True)
            self._rot_scan_worker = _VisaScanWorker(prefixes)
            self._rot_scan_thread = QThread()
            self._rot_scan_worker.moveToThread(self._rot_scan_thread)
            self._rot_scan_thread.started.connect(self._rot_scan_worker.run)
            self._rot_scan_worker.finished.connect(self._on_rot_scan_done)
            self._rot_scan_worker.finished.connect(self._rot_scan_thread.quit)
            self._rot_scan_thread.start()
        else:
            self._addr_combo.clear()
            self._apply_mapping_hint()

    @Slot(list)
    def _on_rot_scan_done(self, resources: list):
        if self._pending_operation != "resources" or self._ctrl.is_connected(self._slot):
            # A late result must not replace the mapping of an active mount.
            self._on_operation_finished(self._slot, "resources")
            return
        # Merge fast ASRL list with VISA scan results, dedup, preserve order
        combined = list(dict.fromkeys(
            getattr(self, "_fast_asrl", []) + resources
        ))
        self._set_address_choices(combined)
        self._on_operation_finished(self._slot, "resources")
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)

    @Slot()
    def _on_scan_axes(self):
        if self._pending_operation or self._ctrl.is_connected(self._slot):
            return
        addr = self._addr_combo.currentText()
        if not addr:
            self._status.setText("Select a VISA resource first.")
            return
        self._begin_connection_operation("scan")
        self._status.setText("Reading available Newport axes…")
        self._ctrl.scan_axes(self._slot, addr, **self._newport_options())

    @Slot(str, list)
    def _on_axes_scanned(self, slot: str, axes: list):
        if slot != self._slot:
            return
        if self._ctrl.is_connected(self._slot):
            return
        selected = str(self._cfg.esp300_axis)
        self._axes = sorted({int(ax) for ax in axes if int(ax) in (1, 2, 3)})
        self._axes_known = True
        with QSignalBlocker(self._axis_combo):
            self._axis_combo.clear()
            self._axis_combo.addItems([str(ax) for ax in self._axes])
            idx = self._axis_combo.findText(selected)
            self._axis_combo.setCurrentIndex(idx if idx >= 0 else (0 if self._axes else -1))
        if self._axes:
            self._cfg.esp300_axis = int(self._axis_combo.currentText())
            self._status.setText(
                f"{len(self._axes)} usable {'axis' if len(self._axes) == 1 else 'axes'}: "
                + ", ".join(str(ax) for ax in self._axes)
            )
        elif not self._operation_error:
            self._status.setText("No usable axes detected. Check the controller and stage cables.")
        if not hasattr(self._ctrl, "operation_finished"):
            self._pending_operation = ""
        self._update_connection_controls()
        self._apply_mapping_hint()

    def _set_address_choices(self, resources):
        saved = self._addr_combo.currentText() or (
            self._cfg.visa_resource if self._newport_model() else self._cfg.com_port
        )
        with QSignalBlocker(self._addr_combo):
            self._addr_combo.clear()
            self._addr_combo.addItems(resources)
            _select_or_insert_combo_text(self._addr_combo, saved)
        self._on_addr_changed(self._addr_combo.currentText())

    def _apply_saved_address(self):
        saved = (
            self._cfg.visa_resource
            if self._newport_model()
            else self._cfg.com_port
        )
        if not saved:
            return
        _select_or_insert_combo_text(self._addr_combo, saved)

    def _apply_mapping_hint(self):
        display_name = _ROTATION_DISPLAY_NAMES.get(self._slot, self._slot.upper())
        type_text = self._type_combo.currentText()
        if self._newport_model():
            addr = self._addr_combo.currentText().strip() or self._cfg.visa_resource or "<select VISA>"
            axis = self._axis_combo.currentText().strip() or "none detected"
            self._mapping_hint.setText(
                f"{display_name}: {self._newport_model().upper()} at {addr}, axis {axis}. "
                + ("" if self._axes_known or self._ctrl.is_connected(self._slot)
                   else "Scan Axes to verify available stages.")
            )
        elif type_text == "Thorlabs Elliptec":
            addr = self._addr_combo.currentText().strip() or self._cfg.com_port or "<select COM>"
            self._mapping_hint.setText(f"{display_name} uses an independent Elliptec controller on {addr}.")
        else:
            self._mapping_hint.setText(f"{display_name} is not connected.")

    @Slot(str)
    def _on_addr_changed(self, value: str):
        self._axes_known = False
        if self._newport_model():
            self._cfg.visa_resource = value.strip()
        elif self._type_combo.currentText() == "Thorlabs Elliptec":
            self._cfg.com_port = value.strip()
        self._update_connection_controls()
        self._apply_mapping_hint()

    @Slot(str)
    def _on_axis_changed(self, value: str):
        try:
            self._cfg.esp300_axis = int(value)
        except ValueError:
            pass
        self._apply_mapping_hint()

    @Slot()
    def _on_connect(self):
        if self._pending_operation:
            return
        t = self._type_combo.currentText()
        addr = self._addr_combo.currentText()
        if t == "<none>" or not addr:
            self._status.setText("Select type and address first.")
            return
        if self._newport_model() and not self._axis_combo.currentText():
            self._status.setText("Scan Axes and select an available axis first.")
            return
        self._begin_connection_operation("connect")
        self._status.setText("Connecting…")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        if t == "Thorlabs Elliptec":
            self._cfg.com_port = addr
            self._ctrl.connect_elliptec(self._slot, addr)
        else:
            try:
                axis = int(self._axis_combo.currentText())
            except ValueError:
                self._on_operation_finished(self._slot, "connect")
                self._status.setText("Select a valid axis first.")
                return
            self._cfg.visa_resource = addr
            self._cfg.esp300_axis = axis
            self._cfg.esp300_velocity_fraction = self._velocity_pct.value() / 100.0
            self._cfg.esp300_acceleration_fraction = self._acceleration_pct.value() / 100.0
            self._ctrl.connect_esp300(
                self._slot,
                addr,
                axis,
                self._cfg.esp300_velocity_fraction,
                self._cfg.esp300_acceleration_fraction,
                **self._newport_options(),
            )

    @Slot()
    def _on_disconnect(self):
        if self._pending_operation:
            return
        self._begin_connection_operation("disconnect")
        self._ctrl.disconnect(self._slot)

    @Slot(str, str)
    def _on_connected(self, slot: str, adapter_type: str):
        if slot != self._slot:
            return
        self._status.setToolTip("")
        self._status.setAccessibleDescription("")
        if adapter_type in ("esp300", "esp301"):
            self._status.setText(
                f"Connected ({adapter_type.upper()} · axis {int(self._cfg.esp300_axis or 1)})"
                "\nMotor ON · verified"
            )
        else:
            self._status.setText(f"Connected ({adapter_type})")
        set_style_role(self._status, 'text', tone='success', strong=True)
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        self._set_ctrl_enabled(True)
        self._set_profile_enabled(adapter_type in ("esp300", "esp301"))
        self._update_connection_controls()
        self._apply_mapping_hint()
        try:
            cfg.save()
        except Exception as exc:
            self._mapping_hint.setText(f"Connected, but config save failed: {exc}")
        self._launch_rot("read")   # auto-read position on connect

    @Slot(str)
    def _on_disconnected(self, slot: str):
        if slot != self._slot:
            return
        self._status.setToolTip("")
        self._status.setAccessibleDescription("")
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._set_ctrl_enabled(False)
        self._pos_lbl.setText("— °")
        set_style_role(self._pos_lbl, 'text', tone='muted')
        self._set_profile_enabled(False)
        self._update_connection_controls()

    @Slot()
    def _apply_motion_profile(self):
        self._cfg.esp300_velocity_fraction = self._velocity_pct.value() / 100.0
        self._cfg.esp300_acceleration_fraction = self._acceleration_pct.value() / 100.0
        self._profile_status.setText("Applying profile and verifying readback…")
        self._ctrl.apply_motion_profile(
            self._slot,
            self._cfg.esp300_velocity_fraction,
            self._cfg.esp300_acceleration_fraction,
        )
        try:
            cfg.save()
        except Exception:
            pass

    @Slot()
    def _save_motion_profile(self):
        answer = QMessageBox.question(
            self,
            "Save Newport settings",
            "This writes the complete shared Newport configuration for every axis "
            "(including any linear stage) to non-volatile memory. Save now?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Save:
            return
        self._profile_status.setText("Saving complete Newport configuration…")
        self._ctrl.save_esp300_settings(self._slot)

    @Slot(str, object)
    def _on_motion_profile(self, slot: str, profile):
        if slot != self._slot:
            return
        self._profile_status.setText(
            f"Axis {int(profile.axis)} {profile.stage_id}: "
            f"VA {profile.velocity:g}/{profile.max_velocity:g}, "
            f"AC {profile.acceleration:g}, AG {profile.deceleration:g}/"
            f"AU {profile.max_acceleration:g}. Verified."
        )

    @Slot(str, str)
    def _on_settings_saved(self, slot: str, resource: str):
        if slot != self._slot:
            return
        self._profile_status.setText(
            f"Saved complete Newport configuration to non-volatile memory ({resource})."
        )


# ── Stage Section ─────────────────────────────────────────────────────────────

class _StageSection(QWidget):
    def __init__(self, stage_ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = stage_ctrl
        self._stage_thread: Optional[QThread] = None
        self._stage_worker: Optional[object] = None   # keep Python ref so GC can't destroy it
        self._stage_axes: list[int] = [int(cfg.stage.esp300_axis or 3)]
        self._build()
        self._wire()

    def _build(self):
        lay = QVBoxLayout(self)

        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("Controller:"))
        self._type_combo = QComboBox()
        self._type_combo.addItem("Thorlabs Elliptec", "elliptec")
        self._type_combo.addItem("Newport ESP300", "esp300")
        idx = self._type_combo.findData((cfg.stage.backend or "elliptec").lower())
        self._type_combo.setCurrentIndex(max(idx, 0))
        type_row.addWidget(self._type_combo)
        lay.addLayout(type_row)

        addr_row = QHBoxLayout()
        self._refresh_btn = QPushButton("Refresh")
        self._addr_combo = QComboBox()
        addr_row.addWidget(self._refresh_btn)
        addr_row.addWidget(self._addr_combo)
        lay.addLayout(addr_row)

        self._axis_row = QHBoxLayout()
        self._scan_axes_btn = QPushButton("Scan Axes")
        self._axis_combo = QComboBox()
        self._axis_row.addWidget(self._scan_axes_btn)
        self._axis_row.addWidget(self._axis_combo)
        lay.addLayout(self._axis_row)

        btn_row = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._disconnect_btn)
        lay.addLayout(btn_row)

        self._status = _status_label("Disconnected", 'muted')
        lay.addWidget(self._status)

        self._range_hint = QLabel("")
        self._range_hint.setWordWrap(True)
        set_style_role(self._range_hint, 'text', tone='muted', size='caption')
        lay.addWidget(self._range_hint)

        lay.addWidget(_separator())

        pos_row = QHBoxLayout()
        pos_row.addWidget(QLabel("Position:"))
        self._pos_lbl = QLabel("-")
        set_style_role(self._pos_lbl, 'text', tone='muted')
        self._pos_lbl.setToolTip("Last read stage position. Click Read to refresh.")
        self._pos_lbl.setMinimumWidth(72)
        pos_row.addWidget(self._pos_lbl)
        self._read_pos_btn = QPushButton("Read")
        _set_sidebar_action_button_width(self._read_pos_btn)
        self._read_pos_btn.setEnabled(False)
        pos_row.addWidget(self._read_pos_btn)
        lay.addLayout(pos_row)

        move_row = QHBoxLayout()
        move_row.addWidget(QLabel("Target:"))
        self._target_spn = QDoubleSpinBox()
        self._target_spn.setDecimals(3)
        self._target_spn.setEnabled(False)
        move_row.addWidget(self._target_spn)
        self._move_btn = QPushButton("Move")
        _set_sidebar_action_button_width(self._move_btn)
        self._move_btn.setEnabled(False)
        self._home_btn = QPushButton("Home")
        _set_sidebar_action_button_width(self._home_btn)
        self._home_btn.setEnabled(False)
        move_row.addWidget(self._move_btn)
        move_row.addWidget(self._home_btn)
        lay.addLayout(move_row)

        jog_row = QHBoxLayout()
        jog_row.addWidget(QLabel("Jog:"))
        self._jog_spn = QDoubleSpinBox()
        self._jog_spn.setDecimals(3)
        self._jog_spn.setValue(1.0)
        self._jog_spn.setEnabled(False)
        jog_row.addWidget(self._jog_spn)
        self._jog_neg_btn = QPushButton("-")
        _set_sidebar_action_button_width(self._jog_neg_btn, compact=True)
        self._jog_neg_btn.setEnabled(False)
        self._jog_pos_btn = QPushButton("+")
        _set_sidebar_action_button_width(self._jog_pos_btn, compact=True)
        self._jog_pos_btn.setEnabled(False)
        jog_row.addWidget(self._jog_neg_btn)
        jog_row.addWidget(self._jog_pos_btn)
        lay.addLayout(jog_row)

        self._ctrl_widgets = [
            self._read_pos_btn,
            self._target_spn,
            self._move_btn,
            self._home_btn,
            self._jog_spn,
            self._jog_neg_btn,
            self._jog_pos_btn,
        ]

    def _set_ctrl_enabled(self, enabled: bool):
        for w in self._ctrl_widgets:
            w.setEnabled(enabled)

    def _current_backend(self) -> str:
        return str(self._type_combo.currentData() or "elliptec")

    def _current_profile(self):
        return get_linear_stage_profile(self._current_backend())

    def _load_saved_address_only(self):
        backend = self._current_backend()
        saved_addr = cfg.stage.visa_resource if backend == "esp300" else cfg.stage.com_port
        self._addr_combo.clear()
        _select_or_insert_combo_text(self._addr_combo, saved_addr)

    def _load_axis_options(self, axes: list[int]):
        selected = int(cfg.stage.esp300_axis or 3)
        self._stage_axes = [int(ax) for ax in axes] or [selected]
        self._axis_combo.blockSignals(True)
        self._axis_combo.clear()
        for ax in self._stage_axes:
            self._axis_combo.addItem(str(ax), int(ax))
        idx = self._axis_combo.findData(selected)
        if idx < 0 and self._stage_axes:
            idx = self._axis_combo.findData(self._stage_axes[0])
        self._axis_combo.setCurrentIndex(max(idx, 0))
        self._axis_combo.blockSignals(False)

    def _sync_backend_widgets(self):
        is_esp300 = self._current_backend() == "esp300"
        self._refresh_btn.setText("Refresh VISA" if is_esp300 else "Refresh COMs")
        self._addr_combo.setToolTip(
            "Select the VISA resource for the Newport ESP300 controller."
            if is_esp300
            else "Select the COM port for the Thorlabs Elliptec linear stage."
        )
        for w in (self._scan_axes_btn, self._axis_combo):
            w.setVisible(is_esp300)
        self._load_saved_address_only()
        self._load_axis_options(self._stage_axes)

    def _apply_stage_profile(self):
        profile = self._current_profile()
        low = float(profile.minimum_position)
        high = float(profile.maximum_position)
        unit = profile.position_unit
        self._target_spn.setRange(low, high)
        self._target_spn.setSingleStep(max((high - low) / 100.0, 0.001))
        self._target_spn.setSuffix(f" {unit}" if unit else "")
        self._target_spn.setValue(min(max(self._target_spn.value(), low), high))
        jog_max = max(high - low, 0.001)
        self._jog_spn.setRange(0.001, jog_max)
        self._jog_spn.setSingleStep(max(jog_max / 100.0, 0.001))
        self._jog_spn.setSuffix(f" {unit}" if unit else "")
        self._jog_spn.setValue(min(max(self._jog_spn.value(), 0.001), jog_max))
        self._read_pos_btn.setToolTip(f"Read the current {profile.display_name} position.")
        self._move_btn.setToolTip(
            f"Move the {profile.display_name} to a position from {low:g} to {high:g} {unit}."
        )
        self._home_btn.setToolTip(
            f"Move the {profile.display_name} to home ({low:g} {unit})."
        )
        axis_hint = ""
        if profile.backend_key == "esp300":
            axis_hint = f" on axis {int(self._axis_combo.currentData() or cfg.stage.esp300_axis or 3)}"
        self._range_hint.setText(
            f"{profile.display_name}{axis_hint} valid range: {low:g} to {high:g} {unit}."
        )
        self._set_position_label(None)

    def _set_position_label(self, value: Optional[float]):
        unit = self._current_profile().position_unit
        if value is None:
            self._pos_lbl.setText(f"- {unit}".strip())
            set_style_role(self._pos_lbl, 'text', tone='muted')
            return
        self._pos_lbl.setText(f"{float(value):.3f} {unit}".strip())
        set_style_role(self._pos_lbl, 'text', tone='primary')

    def _launch_stage(self, mode: str, target: float = 0.0):
        if self._stage_thread and self._stage_thread.isRunning():
            return
        self._set_ctrl_enabled(False)
        worker = _StageWorker(self._ctrl, mode, target)
        thread = QThread()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.position.connect(self._on_position)
        # Use proper @Slot methods (not lambdas) so Qt AutoConnection queues
        # delivery to the GUI thread instead of executing on the worker thread.
        worker.error.connect(self._on_stage_error)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._on_stage_done)
        self._stage_worker = worker   # prevent Python GC from destroying the worker
        self._stage_thread = thread
        thread.start()

    @Slot(str)
    def _on_stage_error(self, msg: str):
        self._status.setText(f"Error: {msg[:60]}")

    @Slot()
    def _on_stage_done(self):
        self._stage_worker = None   # allow GC now that the thread is done
        self._set_ctrl_enabled(True)

    def _wire(self):
        self._type_combo.currentIndexChanged.connect(self._on_backend_changed)
        self._refresh_btn.clicked.connect(self._on_refresh)
        self._scan_axes_btn.clicked.connect(self._on_scan_axes)
        self._axis_combo.currentIndexChanged.connect(self._on_axis_changed)
        self._addr_combo.currentTextChanged.connect(self._on_address_changed)
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(self._ctrl.disconnect_instrument)
        self._ctrl.connected.connect(self._on_connected)
        self._ctrl.disconnected.connect(self._on_disconnected)
        self._ctrl.error.connect(lambda msg: self._status.setText(f"Error: {msg[:60]}"))
        self._ctrl.axes_scanned.connect(self._on_axes_scanned)
        self._read_pos_btn.clicked.connect(lambda: self._launch_stage("read"))
        self._move_btn.clicked.connect(lambda: self._launch_stage("move", self._target_spn.value()))
        self._home_btn.clicked.connect(lambda: self._launch_stage("home"))
        self._jog_neg_btn.clicked.connect(lambda: self._on_jog(-1))
        self._jog_pos_btn.clicked.connect(lambda: self._on_jog(+1))
        self._sync_backend_widgets()
        self._apply_stage_profile()

    @Slot(int)
    def _on_jog(self, sign: int):
        unit = self._current_profile().position_unit
        cur_text = self._pos_lbl.text().replace(unit, "").strip()
        try:
            cur = float(cur_text)
        except ValueError:
            cur = 0.0
        target = cur + sign * self._jog_spn.value()
        self._target_spn.setValue(target)
        self._launch_stage("move", self._target_spn.value())

    @Slot(float)
    def _on_position(self, pos: float):
        self._set_position_label(pos)
        self._target_spn.setValue(pos)
        _record_spectrum_readback(self, "stage", {"position": float(pos)})

    @Slot()
    def _on_refresh(self):
        backend = self._current_backend()
        saved_addr = cfg.stage.visa_resource if backend == "esp300" else cfg.stage.com_port
        self._addr_combo.clear()
        if backend == "esp300":
            self._addr_combo.addItems(_list_visa_resources(("ASRL", "GPIB", "USB")))
        else:
            self._addr_combo.addItems(_list_com_ports())
        _select_or_insert_combo_text(self._addr_combo, saved_addr)

    @Slot()
    def _on_scan_axes(self):
        visa_resource = self._addr_combo.currentText().strip()
        if not visa_resource:
            self._status.setText("Select a VISA resource first.")
            return
        self._status.setText("Scanning axes...")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        self._ctrl.scan_axes(visa_resource)

    @Slot(list)
    def _on_axes_scanned(self, axes: list):
        axes = [int(ax) for ax in axes] or [3]
        self._load_axis_options(axes)
        self._apply_stage_profile()
        self._status.setText(f"Axes found: {', '.join(map(str, axes))}")
        set_style_role(self._status, 'text', tone='success', strong=True)

    @Slot()
    def _on_axis_changed(self):
        cfg.stage.esp300_axis = int(self._axis_combo.currentData() or cfg.stage.esp300_axis or 3)
        self._apply_stage_profile()

    @Slot(str)
    def _on_address_changed(self, value: str):
        if self._current_backend() == "esp300":
            cfg.stage.visa_resource = value.strip()
        else:
            cfg.stage.com_port = value.strip()

    @Slot()
    def _on_backend_changed(self):
        cfg.stage.backend = self._current_backend()
        self._sync_backend_widgets()
        self._apply_stage_profile()
        if self._ctrl.is_connected:
            self._status.setText("Controller changed. Reconnect to apply.")
            set_style_role(self._status, 'text', tone='warning', strong=True)

    @Slot()
    def _on_connect(self):
        backend = self._current_backend()
        address = self._addr_combo.currentText().strip()
        if not address:
            self._status.setText(
                "Select a VISA resource first." if backend == "esp300" else "Select a COM port first."
            )
            return
        self._status.setText("Connecting...")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        cfg.stage.backend = backend
        if backend == "esp300":
            cfg.stage.visa_resource = address
            cfg.stage.esp300_axis = int(self._axis_combo.currentData() or cfg.stage.esp300_axis or 3)
            self._ctrl.connect_esp300(address, axis=cfg.stage.esp300_axis)
        else:
            cfg.stage.com_port = address
            self._ctrl.connect_elliptec(address)

    @Slot(str)
    def _on_connected(self, backend_key: str):
        profile = get_linear_stage_profile(backend_key)
        extra = ""
        if backend_key == "esp300":
            extra = f" on axis {int(self._axis_combo.currentData() or cfg.stage.esp300_axis or 3)}"
        self._status.setText(f"Connected: {profile.display_name}{extra}")
        set_style_role(self._status, 'text', tone='success', strong=True)
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        self._set_ctrl_enabled(True)
        try:
            cfg.save()
        except Exception as exc:
            self._range_hint.setText(f"Connected, but config save failed: {exc}")
        self._launch_stage("read")

    @Slot()
    def _on_disconnected(self):
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._set_ctrl_enabled(False)
        self._set_position_label(None)


# PM100D Section ────────────────────────────────────────────────────────────

class _PM100DSection(QWidget):
    def __init__(self, pm_ctrl, parent=None):
        super().__init__(parent)
        self._ctrl = pm_ctrl
        self._pm_thread: Optional[QThread] = None
        self._pm_worker: Optional[object] = None   # keep Python ref so GC can't destroy it
        self._retired_reads: list = []             # threads that stalled; keep refs so Qt can't crash on GC
        self._external_busy = False
        self._poll_timer = QTimer()
        self._poll_timer.timeout.connect(self._do_read)
        self._build()
        self._wire()

    def _build(self):
        lay = QVBoxLayout(self)

        scan_row = QHBoxLayout()
        self._scan_btn = QPushButton("Scan Devices")
        self._device_combo = QComboBox()
        self._device_combo.setMinimumWidth(200)
        scan_row.addWidget(self._scan_btn)
        scan_row.addWidget(self._device_combo)
        lay.addLayout(scan_row)

        btn_row = QHBoxLayout()
        self._connect_btn    = QPushButton("Connect")
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._disconnect_btn)
        lay.addLayout(btn_row)

        self._status = _status_label("Disconnected", 'muted')
        lay.addWidget(self._status)

        lay.addWidget(_separator())

        # ── wavelength calibration ────────────────────────────────────────
        wl_row = QHBoxLayout()
        wl_row.addWidget(QLabel("Wavelength:"))
        self._wl_spn = QDoubleSpinBox()
        self._wl_spn.setRange(200.0, 1100.0)
        self._wl_spn.setDecimals(1)
        self._wl_spn.setValue(850.0)
        self._wl_spn.setSuffix(" nm")
        self._wl_spn.setToolTip(
            "Calibration wavelength for the photodiode response correction.\n"
            "Set to your laser wavelength before reading power."
        )
        self._wl_spn.setEnabled(False)
        self._set_wl_btn = QPushButton("Set")
        _set_sidebar_action_button_width(self._set_wl_btn)
        self._set_wl_btn.setToolTip("Send the wavelength to the PM100D.")
        self._set_wl_btn.setEnabled(False)
        wl_row.addWidget(self._wl_spn)
        wl_row.addWidget(self._set_wl_btn)
        lay.addLayout(wl_row)

        # ── power readout ─────────────────────────────────────────────────
        factor_row = QHBoxLayout()
        factor_row.addWidget(QLabel("Power correction factor:"))
        self._factor_spn = QDoubleSpinBox(self)
        self._factor_spn.setRange(0.000001, 1_000_000.0)
        self._factor_spn.setDecimals(6)
        self._factor_spn.setValue(float(cfg.pm100d.correction_factor))
        self._factor_spn.setToolTip(
            "Corrected sample power = raw meter power × factor. Applies to all "
            "meter readings; sweeps keep the factor captured at run start. "
            "Manual sample power is used directly."
        )
        self._factor_spn.valueChanged.connect(self._on_factor_changed)
        factor_row.addWidget(self._factor_spn)
        lay.addLayout(factor_row)

        pwr_row = QHBoxLayout()
        self._pwr_lbl = QLabel("— W")
        set_style_role(self._pwr_lbl, 'text', tone='muted', size='heading', strong=True)
        self._pwr_lbl.setToolTip("Corrected sample power from the last meter reading.")
        self._pwr_lbl.setMinimumWidth(110)
        pwr_row.addWidget(self._pwr_lbl)
        self._read_pwr_btn = QPushButton("Read")
        _set_sidebar_action_button_width(self._read_pwr_btn)
        self._read_pwr_btn.setToolTip("Take a single power reading.")
        self._read_pwr_btn.setEnabled(False)
        pwr_row.addWidget(self._read_pwr_btn)
        lay.addLayout(pwr_row)

        # ── auto-read (polling) ───────────────────────────────────────────
        auto_row = QHBoxLayout()
        self._auto_chk = QCheckBox("Auto-read every")
        self._auto_chk.setToolTip(
            "Continuously poll power at the set interval.\n"
            "Useful for finding the beam or monitoring stability."
        )
        self._auto_chk.setEnabled(False)
        self._interval_spn = QDoubleSpinBox()
        self._interval_spn.setRange(0.2, 60.0)
        self._interval_spn.setDecimals(1)
        self._interval_spn.setValue(1.0)
        self._interval_spn.setSuffix(" s")
        self._interval_spn.setToolTip("Polling interval for auto-read.")
        self._interval_spn.setEnabled(False)
        auto_row.addWidget(self._auto_chk)
        auto_row.addWidget(self._interval_spn)
        lay.addLayout(auto_row)

        self._ctrl_widgets = [
            self._wl_spn, self._set_wl_btn,
            self._read_pwr_btn, self._auto_chk, self._interval_spn,
        ]

    def _set_ctrl_enabled(self, enabled: bool):
        for w in self._ctrl_widgets:
            w.setEnabled(enabled)

    def _do_read(self):
        if self._external_busy or not self.isEnabled():
            return
        if self._pm_thread and self._pm_thread.isRunning():
            return
        worker = _PMReadWorker(self._ctrl)
        thread = QThread()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.reading.connect(self._on_reading)
        worker.details.connect(self._on_reading_details)
        worker.error.connect(self._on_pm_error)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._on_pm_done)
        self._pm_worker = worker   # prevent Python GC from destroying the worker
        self._pm_thread = thread
        thread.start()

    @Slot(float)
    def _on_factor_changed(self, value):
        from app.power_reading import power_correction_factor
        cfg.pm100d.correction_factor = power_correction_factor(value)
        self._pwr_lbl.setText("— W")
        self._pwr_lbl.setToolTip("Factor changed; take a new reading. Active sweeps retain their starting factor.")

    @Slot(object)
    def _on_reading_details(self, reading):
        self._pwr_lbl.setToolTip(
            f"Raw: {reading.raw_w * 1e6:g} µW\n"
            f"Correction factor: {reading.correction_factor:g}\n"
            f"Corrected sample power: {reading.corrected_w * 1e6:g} µW"
        )

    def _wire(self):
        self._scan_btn.clicked.connect(self._ctrl.scan_devices)
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(self._ctrl.disconnect_instrument)
        self._ctrl.devices_scanned.connect(self._on_devices_scanned)
        self._ctrl.connected.connect(self._on_connected)
        self._ctrl.disconnected.connect(self._on_disconnected)
        self._ctrl.error.connect(lambda msg: self._status.setText(f"Error: {msg}"))
        self._read_pwr_btn.clicked.connect(self._do_read)
        self._set_wl_btn.clicked.connect(self._on_set_wavelength)
        self._auto_chk.toggled.connect(self._on_auto_toggled)
        self._interval_spn.valueChanged.connect(self._on_interval_changed)

    @Slot()
    def _on_set_wavelength(self):
        if self._external_busy or not self.isEnabled():
            return
        try:
            from app.power_reading import power_reading_lock
            with power_reading_lock:
                self._ctrl.adapter.set_wavelength(self._wl_spn.value())
            self._status.setText(f"Wavelength set to {self._wl_spn.value():.1f} nm")
        except Exception as exc:
            self._status.setText(f"WL error: {exc}")

    @Slot(bool)
    def _on_auto_toggled(self, checked: bool):
        if self._external_busy:
            self._poll_timer.stop()
            return
        if checked:
            interval_ms = int(self._interval_spn.value() * 1000)
            self._poll_timer.start(interval_ms)
            self._read_pwr_btn.setEnabled(False)
            self._interval_spn.setEnabled(False)
        else:
            self._poll_timer.stop()
            self._read_pwr_btn.setEnabled(True)
            self._interval_spn.setEnabled(True)

    @Slot(float)
    def _on_interval_changed(self, val: float):
        if self._poll_timer.isActive():
            self._poll_timer.setInterval(int(val * 1000))

    @Slot(str)
    def _on_pm_error(self, msg: str):
        self._status.setText(f"Error: {msg}")

    @Slot()
    def _on_pm_done(self):
        self._pm_worker = None   # allow GC now that the thread is done
        self._pm_thread = None   # clear the slot so the next read isn't blocked

    @Slot(float)
    def _on_reading(self, p_w: float):
        # Auto-range display: W, mW, µW, nW
        if abs(p_w) >= 1e-3:
            txt = f"{p_w*1e3:.4g} mW"
        elif abs(p_w) >= 1e-6:
            txt = f"{p_w*1e6:.4g} µW"
        elif abs(p_w) >= 1e-9:
            txt = f"{p_w*1e9:.4g} nW"
        else:
            txt = f"{p_w:.4g} W"
        self._pwr_lbl.setText(txt)
        set_style_role(self._pwr_lbl, 'text', tone='success', size='heading', strong=True)

        _record_spectrum_readback(self, "power_meter", {"power_w": float(p_w)})

    @Slot(list)
    def _on_devices_scanned(self, devices: list):
        self._device_combo.clear()
        self._device_combo.addItems(devices)

    @Slot()
    def _on_connect(self):
        name = self._device_combo.currentText()
        if not name:
            self._status.setText("Scan devices first.")
            return
        self._status.setText("Connecting…")
        set_style_role(self._status, 'text', tone='warning', strong=True)
        self._ctrl.connect_instrument(name)

    @Slot()
    def _on_connected(self):
        self._status.setText("Connected")
        set_style_role(self._status, 'text', tone='success', strong=True)
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        self._set_ctrl_enabled(True)

    @Slot()
    def _on_disconnected(self):
        self._poll_timer.stop()
        # Retire any in-flight read thread. If a measPower() call stalled, the
        # thread may still be running; keep a reference so Qt doesn't abort on
        # GC of a live QThread, but free the active slot so a later reconnect
        # can issue fresh reads instead of being blocked forever.
        if self._pm_thread is not None:
            if self._pm_thread.isRunning():
                self._retired_reads.append((self._pm_thread, self._pm_worker))
            self._pm_thread = None
            self._pm_worker = None
        self._auto_chk.setChecked(False)
        self._status.setText("Disconnected")
        set_style_role(self._status, 'text', tone='muted', strong=True)
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._set_ctrl_enabled(False)
        self._pwr_lbl.setText("— W")
        set_style_role(self._pwr_lbl, 'text', tone='muted', size='heading', strong=True)

    @Slot(bool)
    def set_external_busy(self, busy: bool):
        """Suspend PM polling and manual PM writes while a sweep owns the meter."""
        self._external_busy = bool(busy)
        if self._external_busy:
            self._poll_timer.stop()
        elif self._auto_chk.isChecked() and self.isEnabled():
            self._poll_timer.start(int(self._interval_spn.value() * 1000))


# ── Main panel ────────────────────────────────────────────────────────────────

class InstrumentPanel(QScrollArea):
    """
    Scrollable panel containing all instrument connection sections,
    each wrapped in a collapsible _Expander.

    Usage:
        panel = InstrumentPanel(
            lf6_ctrl=lf6,
            smu_ctrl=smu,
            rotation_ctrl=rot,
            stage_ctrl=stage,
            pm_ctrl=pm,
        )
    """

    def __init__(
        self,
        lf6_ctrl=None,
        smu_ctrl=None,
        rotation_ctrl=None,
        stage_ctrl=None,
        imaging_stage_ctrl=None,
        pm_ctrl=None,
        parent: Optional[QWidget] = None,
        mff101_ctrl=None,
    ):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # ── outer wrapper: font toolbar + scrollable content ──────────────
        outer = QWidget()
        outer_lay = QVBoxLayout(outer)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(0)

        container = QWidget()
        lay = QVBoxLayout(container)
        lay.setContentsMargins(4, 4, 4, 6)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        lay.setSpacing(3)
        self._sections: dict[str, QWidget] = {}
        self._expanders: dict[str, _Expander] = {}

        if lf6_ctrl is not None:
            section = _LF6Section(lf6_ctrl)
            expander = _Expander("Spectrum Detector", section)
            self._sections["lf6"] = section
            self._expanders["lf6"] = expander
            lay.addWidget(expander)

        if smu_ctrl is not None:
            lay.addWidget(_Expander("SMU — Keithley (VISA)", _SMUSection(smu_ctrl)))
            lay.addWidget(_Expander(
                "Manual Control — Keithley",
                _ManualControlSection(smu_ctrl),
                collapsed=True,
            ))

        if rotation_ctrl is not None:
            slots_getter = getattr(rotation_ctrl, "logical_slots", None)
            slots = slots_getter() if callable(slots_getter) else getattr(
                rotation_ctrl, "ROTATION_SLOTS", ("rot1", "rot2")
            )
            for slot in tuple(slots):
                lay.addWidget(_Expander(
                    _ROTATION_DISPLAY_NAMES.get(str(slot), f"Rotation — {str(slot).upper()}"),
                    _RotationBlock(str(slot), rotation_ctrl),
                ))

        if stage_ctrl is not None:
            lay.addWidget(_Expander("Linear Stage", _StageSection(stage_ctrl)))

        if imaging_stage_ctrl is not None:
            lay.addWidget(_Expander("Sample Imaging Stage (ESP32)", _ESP32ImagingStageSection(imaging_stage_ctrl)))

        if pm_ctrl is not None:
            lay.addWidget(_Expander("PM100D Power Meter", _PM100DSection(pm_ctrl)))

        if mff101_ctrl is not None:
            lay.addWidget(_Expander("MFF101 Flipper", MFF101Section(mff101_ctrl)))

        lay.addStretch()
        for expander in container.findChildren(_Expander):
            section = expander._content
            key = ""
            if isinstance(section, _LF6Section):
                key = "lf6"
            elif isinstance(section, _SMUSection):
                key = "smu"
            elif isinstance(section, _ManualControlSection):
                key = "manual_smu"
            elif isinstance(section, _RotationBlock):
                key = section._slot
            elif isinstance(section, _StageSection):
                key = "stage"
            elif isinstance(section, _ESP32ImagingStageSection):
                key = "imaging_stage"
            elif isinstance(section, _PM100DSection):
                key = "pm100d"
            elif isinstance(section, MFF101Section):
                key = "mff101"
            if key:
                self._sections[key] = section
                self._expanders[key] = expander

        scroll_area = QScrollArea()
        self._scroll_area = scroll_area
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setWidget(container)
        outer_lay.addWidget(scroll_area, stretch=1)

        self.setWidget(outer)

    def capture_spectrum_readbacks(self) -> dict:
        """Return cached sidebar readbacks with their source timestamps.

        Values come from successful controller callbacks in the sidebar.  A
        missing section is represented explicitly so spectrum metadata never
        invents zero-valued readings.
        """
        result: dict[str, object] = {"captured_utc": datetime.now(timezone.utc).isoformat(), "instruments": {}}
        for key, section in self._sections.items():
            cache = getattr(section, "_spectrum_readbacks", {})
            controller = getattr(section, "_ctrl", None)
            connected = getattr(controller, "is_connected", False)
            if callable(connected):
                try:
                    connected = bool(connected(key) if key.startswith("rot") else connected())
                except Exception:
                    connected = False
            elif not isinstance(connected, bool):
                connected = bool(connected)
            readbacks = (copy.deepcopy(cache) if isinstance(cache, dict) and cache else {
                "available": False,
                "reason": "No successful readback has been received for this section",
            })
            result["instruments"][key] = {
                "connected": connected,
                "readbacks": readbacks,
            }
        # The SMU controller's shared readings signal is consumed by the
        # Manual Control section; expose that cache under the owning SMU
        # instrument entry as well.
        manual = result["instruments"].get("manual_smu")
        if isinstance(manual, dict) and manual.get("readbacks", {}).get("available", True):
            smu = result["instruments"].setdefault(
                "smu", {"connected": manual.get("connected", False), "readbacks": {}}
            )
            if isinstance(manual["readbacks"], dict):
                smu.setdefault("readbacks", {}).update(copy.deepcopy(manual["readbacks"]))
        try:
            result["settings"] = self.capture_session_state()
        except Exception as exc:
            result["settings"] = {"available": False, "reason": f"Sidebar settings snapshot failed: {exc}"}
        return result

    @Slot(bool)
    def set_external_busy(self, busy: bool):
        """Forward shared-instrument ownership to sections with background I/O."""
        section = self._sections.get("pm100d")
        if section is not None and hasattr(section, "set_external_busy"):
            section.set_external_busy(bool(busy))

    @Slot()
    def refresh_mff101_paths(self):
        section = self._sections.get("mff101")
        if section is not None:
            section.refresh_path_labels()

    def capture_session_state(self) -> dict:
        """Capture connection setup and harmless UI preferences only."""
        state: dict = {
            "scroll_y": int(self._scroll_area.verticalScrollBar().value()),
            "expanded": {
                key: bool(expander._btn.isChecked())
                for key, expander in self._expanders.items()
            },
        }
        flipper = self._sections.get("mff101")
        if flipper is not None:
            state["mff101"] = flipper.capture_session_state()
        lf6 = self._sections.get("lf6")
        if isinstance(lf6, _LF6Section):
            state["lf6"] = {
                "use_mock": bool(lf6._mock_chk.isChecked()),
                "backend": str(lf6._backend.currentData()),
                "experiment": lf6._exp_combo.currentText(),
                "cooler": bool(lf6._cooler.isChecked()),
                "andor_wavelength": float(lf6._andor_wavelength.value()),
                "andor_grating": int(lf6._andor_grating.value()),
                "andor_slit_um": float(lf6._andor_slit.value()),
                "andor_shutter": lf6._andor_spec_shutter.currentText(),
                "andor_temperature_c": float(lf6._andor_target_temperature.value()),
                "andor_fan": lf6._andor_fan.currentText(),
                "andor_read_mode": lf6._andor_read_mode.currentData(),
                "andor_hbin": int(lf6._andor_hbin.value()),
                "andor_vbin": int(lf6._andor_vbin.value()),
            }
        smu = self._sections.get("smu")
        if isinstance(smu, _SMUSection):
            state["smu"] = {
                "vbg_resource": smu._role_vbg.currentText(),
                "vtg_resource": smu._role_vtg.currentText(),
                "vbias_resource": smu._role_vbias.currentText(),
                "vbias2_resource": smu._role_vbias2.currentText(),
                "termination": smu._termination.currentText(),
                "compliance_by_addr": smu.compliance_by_addr(),
            }
        manual_smu = self._sections.get("manual_smu")
        if isinstance(manual_smu, _ManualControlSection):
            state["manual_smu"] = {
                "step_v": float(manual_smu._step_spn.value()),
                "targets": {role: float(widget.value()) for role, widget in manual_smu._target_spn.items() if role != "Vbias2" or not manual_smu._channel_widgets[role].isHidden()},
                "bias2_link": manual_smu._bias2_link.settings(),
            }
        for key in ("rot1", "rot2"):
            rotation = self._sections.get(key)
            if isinstance(rotation, _RotationBlock):
                state[key] = {
                    "backend": rotation._type_combo.currentText(),
                    "address": rotation._addr_combo.currentText(),
                    "axis": rotation._axis_combo.currentText(),
                    "include_asrl": bool(rotation._asrl_chk.isChecked()),
                    "jog": float(rotation._jog_spn.value()),
                    "target": float(rotation._target_spn.value()),
                    "velocity_pct": float(rotation._velocity_pct.value()),
                    "acceleration_pct": float(rotation._acceleration_pct.value()),
                }
        stage = self._sections.get("stage")
        if isinstance(stage, _StageSection):
            state["stage"] = {
                "backend": stage._type_combo.currentText(),
                "address": stage._addr_combo.currentText(),
                "axis": stage._axis_combo.currentText(),
                "jog": float(stage._jog_spn.value()),
                "target": float(stage._target_spn.value()),
            }
        pm = self._sections.get("pm100d")
        if isinstance(pm, _PM100DSection):
            state["pm100d"] = {
                "device": pm._device_combo.currentText(),
                "wavelength_nm": float(pm._wl_spn.value()),
                "poll_interval_s": float(pm._interval_spn.value()),
                "auto_read": bool(pm._auto_chk.isChecked()),
                # Observe the canonical config value so MainWindow's session
                # watcher schedules the normal debounced cfg.save() after a
                # sidebar edit.  Restore intentionally leaves this field
                # alone: cfg.pm100d is the startup source of truth and an old
                # session snapshot must not overwrite it.
                "correction_factor": float(cfg.pm100d.correction_factor),
            }
        imaging = self._sections.get("imaging_stage")
        if isinstance(imaging, _ESP32ImagingStageSection):
            imaging.save_state()
            state["imaging_stage"] = {"port": imaging._port.currentText(), "jog": float(imaging._jog.value()), "frequency": int(imaging._speed.currentData()), "preset": imaging._preset.currentText(), "fine_mm": imaging._fine_mm.value(), "medium_mm": imaging._medium_mm.value(), "coarse_mm": imaging._coarse_mm.value(), "slow_hz": imaging._slow_hz.value(), "normal_hz": imaging._normal_hz.value(), "maximum_mm": imaging._maximum.value(), "direction": imaging._direction.currentData(), "scale": imaging._scale.currentData(), "target_mm": imaging._target.value(), "advanced": bool(imaging._advanced_btn.isChecked())}
        return state

    def restore_session_state(self, state: dict) -> None:
        """Restore controls without connecting, polling, moving, or setting outputs."""
        flipper = self._sections.get("mff101")
        if flipper is not None and isinstance(state, dict) and isinstance(state.get("mff101"), dict):
            flipper.restore_session_state(state["mff101"])
        if not isinstance(state, dict):
            return
        expanded = state.get("expanded")
        if isinstance(expanded, dict):
            for key, value in expanded.items():
                expander = self._expanders.get(str(key))
                if expander is not None:
                    expander._btn.setChecked(bool(value))

        lf6_state = state.get("lf6")
        lf6 = self._sections.get("lf6")
        if isinstance(lf6_state, dict) and isinstance(lf6, _LF6Section):
            if "use_mock" in lf6_state and lf6._station.currentData() != ATTO1000_STATION_ID:
                lf6._mock_chk.setChecked(bool(lf6_state["use_mock"]))
            backend = lf6_state.get("backend")
            if isinstance(backend, str):
                index = lf6._backend.findData(backend)
                if index >= 0:
                    lf6._backend.setCurrentIndex(index)
            widgets = (
                lf6._exp_combo, lf6._cooler, lf6._andor_wavelength,
                lf6._andor_grating, lf6._andor_slit, lf6._andor_spec_shutter,
                lf6._andor_target_temperature, lf6._andor_fan,
                lf6._andor_read_mode, lf6._andor_hbin, lf6._andor_vbin,
            )
            for widget in widgets:
                widget.blockSignals(True)
            try:
                if isinstance(lf6_state.get("experiment"), str):
                    _select_or_insert_combo_text(lf6._exp_combo, lf6_state["experiment"])
                if isinstance(lf6_state.get("cooler"), bool):
                    lf6._cooler.setChecked(lf6_state["cooler"])
                for key, widget in (("andor_wavelength", lf6._andor_wavelength), ("andor_slit_um", lf6._andor_slit), ("andor_temperature_c", lf6._andor_target_temperature)):
                    if key in lf6_state:
                        try: widget.setValue(float(lf6_state[key]))
                        except (TypeError, ValueError): pass
                if "andor_grating" in lf6_state:
                    try: lf6._andor_grating.setValue(int(lf6_state["andor_grating"]))
                    except (TypeError, ValueError): pass
                for key, combo in (("andor_shutter", lf6._andor_spec_shutter), ("andor_fan", lf6._andor_fan), ("andor_read_mode", lf6._andor_read_mode)):
                    value = lf6_state.get(key)
                    if value is not None:
                        idx = combo.findData(value)
                        if idx < 0: idx = combo.findText(str(value))
                        if idx >= 0: combo.setCurrentIndex(idx)
                for key, widget in (("andor_hbin", lf6._andor_hbin), ("andor_vbin", lf6._andor_vbin)):
                    if key in lf6_state:
                        try: widget.setValue(int(lf6_state[key]))
                        except (TypeError, ValueError): pass
            finally:
                for widget in widgets:
                    widget.blockSignals(False)

        smu_state = state.get("smu")
        smu = self._sections.get("smu")
        if isinstance(smu_state, dict) and isinstance(smu, _SMUSection):
            saved_compliance = smu_state.get("compliance_by_addr")
            if isinstance(saved_compliance, dict):
                for address, values in saved_compliance.items():
                    if not isinstance(values, dict):
                        continue
                    try:
                        smu._compliance_by_addr[str(address)] = {
                            "curr": float(values["curr"]),
                            "volt": float(values["volt"]),
                            "curr_range": values.get("curr_range"),
                        }
                    except (KeyError, TypeError, ValueError):
                        continue
            for key, combo in (
                ("vbg_resource", smu._role_vbg),
                ("vtg_resource", smu._role_vtg),
                ("vbias_resource", smu._role_vbias),
                ("vbias2_resource", smu._role_vbias2),
                ("termination", smu._termination),
            ):
                value = smu_state.get(key)
                if isinstance(value, str):
                    _select_or_insert_combo_text(combo, value)
            for role, combo in smu._role_combos.items():
                smu._load_role_compliance(role, combo.currentText())

            if not isinstance(saved_compliance, dict):
                try:
                    legacy_curr = float(smu_state["current_compliance_na"])
                    legacy_volt = float(smu_state["voltage_compliance_v"])
                except (KeyError, TypeError, ValueError):
                    pass
                else:
                    for role, combo in smu._role_combos.items():
                        if not smu._usable_address(combo.currentText()):
                            continue
                        smu._curr_comp_by_role[role].setValue(legacy_curr)
                        smu._volt_comp_by_role[role].setValue(legacy_volt)
                        smu._remember_role_compliance(role)

        manual_state = state.get("manual_smu")
        manual_smu = self._sections.get("manual_smu")
        if isinstance(manual_state, dict) and isinstance(
            manual_smu, _ManualControlSection
        ):
            manual_smu._bias2_link.set_settings(manual_state.get("bias2_link", {}))
            manual_smu._bias2_link.mode.setCurrentIndex(manual_smu._bias2_link.mode.findData("follow"))
            try:
                manual_smu._step_spn.setValue(float(manual_state["step_v"]))
            except (KeyError, TypeError, ValueError):
                pass
            targets = manual_state.get("targets")
            if isinstance(targets, dict):
                for role, value in targets.items():
                    widget = manual_smu._target_spn.get(str(role))
                    if widget is None:
                        continue
                    try:
                        widget.blockSignals(True)
                        widget.setValue(float(value))
                    except (TypeError, ValueError):
                        pass
                    finally:
                        widget.blockSignals(False)

        for key in ("rot1", "rot2"):
            rotation_state = state.get(key)
            rotation = self._sections.get(key)
            if not isinstance(rotation_state, dict) or not isinstance(rotation, _RotationBlock):
                continue
            backend = rotation_state.get("backend")
            if isinstance(backend, str) and rotation._type_combo.findText(backend) >= 0:
                rotation._type_combo.setCurrentText(backend)
            address = rotation_state.get("address")
            if isinstance(address, str):
                _select_or_insert_combo_text(rotation._addr_combo, address)
            axis = rotation_state.get("axis")
            if isinstance(axis, str):
                _select_or_insert_combo_text(rotation._axis_combo, axis)
            if "include_asrl" in rotation_state:
                rotation._asrl_chk.setChecked(bool(rotation_state["include_asrl"]))
            try:
                rotation._jog_spn.setValue(float(rotation_state["jog"]))
            except (KeyError, TypeError, ValueError):
                pass
            for key, widget in (("target", rotation._target_spn), ("velocity_pct", rotation._velocity_pct), ("acceleration_pct", rotation._acceleration_pct)):
                try:
                    widget.blockSignals(True)
                    widget.setValue(float(rotation_state[key]))
                except (KeyError, TypeError, ValueError):
                    pass
                finally:
                    widget.blockSignals(False)

        stage_state = state.get("stage")
        stage = self._sections.get("stage")
        if isinstance(stage_state, dict) and isinstance(stage, _StageSection):
            backend = stage_state.get("backend")
            if isinstance(backend, str) and stage._type_combo.findText(backend) >= 0:
                stage._type_combo.setCurrentText(backend)
            address = stage_state.get("address")
            if isinstance(address, str):
                _select_or_insert_combo_text(stage._addr_combo, address)
            axis = stage_state.get("axis")
            if isinstance(axis, str):
                _select_or_insert_combo_text(stage._axis_combo, axis)
            try:
                stage._jog_spn.setValue(float(stage_state["jog"]))
            except (KeyError, TypeError, ValueError):
                pass
            try:
                stage._target_spn.blockSignals(True)
                stage._target_spn.setValue(float(stage_state["target"]))
            except (KeyError, TypeError, ValueError):
                pass
            finally:
                stage._target_spn.blockSignals(False)

        imaging_state = state.get("imaging_stage")
        imaging = self._sections.get("imaging_stage")
        if isinstance(imaging_state, dict) and isinstance(imaging, _ESP32ImagingStageSection):
            port = imaging_state.get("port")
            if isinstance(port, str): _select_or_insert_combo_text(imaging._port, port)
            try:
                frequency = int(imaging_state["frequency"])
                idx = imaging._speed.findData(frequency)
                if idx >= 0: imaging._speed.setCurrentIndex(idx)
            except (KeyError, TypeError, ValueError): pass
            for key, widget in (("maximum_mm", imaging._maximum), ("target_mm", imaging._target)):
                try:
                    widget.blockSignals(True)
                    widget.setValue(float(imaging_state[key]))
                except (KeyError, TypeError, ValueError): pass
                finally: widget.blockSignals(False)
            for key, combo in (("direction", imaging._direction), ("scale", imaging._scale)):
                value = imaging_state.get(key)
                if value is not None:
                    idx = combo.findData(value)
                    if idx >= 0:
                        combo.blockSignals(True); combo.setCurrentIndex(idx); combo.blockSignals(False)
            if isinstance(imaging_state.get("advanced"), bool):
                imaging._advanced_btn.setChecked(imaging_state["advanced"])
            preset = imaging_state.get("preset")
            if isinstance(preset, str):
                idx = imaging._preset.findText(preset)
                if idx >= 0: imaging._preset.setCurrentIndex(idx)
            for key, spin in (("fine_mm", imaging._fine_mm), ("medium_mm", imaging._medium_mm), ("coarse_mm", imaging._coarse_mm), ("slow_hz", imaging._slow_hz), ("normal_hz", imaging._normal_hz)):
                try: spin.setValue(float(imaging_state[key]))
                except (KeyError, TypeError, ValueError): pass
            imaging._sync_presets()
            if isinstance(preset, str):
                idx = imaging._preset.findText(preset)
                if idx >= 0: imaging._preset.setCurrentIndex(idx)
            try:
                frequency = int(imaging_state["frequency"])
                idx = imaging._speed.findData(frequency)
                if idx >= 0: imaging._speed.setCurrentIndex(idx)
            except (KeyError, TypeError, ValueError): pass

        pm_state = state.get("pm100d")
        pm = self._sections.get("pm100d")
        if isinstance(pm_state, dict) and isinstance(pm, _PM100DSection):
            device = pm_state.get("device")
            if isinstance(device, str):
                _select_or_insert_combo_text(pm._device_combo, device)
            for key, spin in (
                ("wavelength_nm", pm._wl_spn),
                ("poll_interval_s", pm._interval_spn),
            ):
                try:
                    spin.setValue(float(pm_state[key]))
                except (KeyError, TypeError, ValueError):
                    pass
            if isinstance(pm_state.get("auto_read"), bool):
                # Never start a polling timer during profile restore.
                pm._auto_chk.blockSignals(True)
                pm._auto_chk.setChecked(pm_state["auto_read"])
                pm._auto_chk.blockSignals(False)
                if not pm_state["auto_read"]:
                    pm._poll_timer.stop()
                connected = bool(getattr(pm._ctrl, "is_connected", False))
                active_auto = bool(pm_state["auto_read"]) and connected and not pm._external_busy
                pm._read_pwr_btn.setEnabled(connected and not active_auto and not pm._external_busy)
                pm._interval_spn.setEnabled(connected and not active_auto and not pm._external_busy)
            # ``correction_factor`` is captured for change observation only.
            # The sidebar was initialized from cfg.pm100d after config load;
            # applying a duplicated session value here could resurrect stale
            # settings over the canonical persisted value.
        try:
            scroll_y = max(0, int(state.get("scroll_y", 0)))
        except (TypeError, ValueError):
            scroll_y = 0
        QTimer.singleShot(
            0, lambda: self._scroll_area.verticalScrollBar().setValue(scroll_y)
        )

