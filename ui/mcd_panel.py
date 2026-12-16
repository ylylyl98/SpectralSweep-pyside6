"""Continuous two-angle MCD measurement panel."""

from __future__ import annotations

from ui.style_roles import set_style_role

import csv
from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
import uuid
import time
from typing import Optional

import numpy as np
import pyqtgraph as pg
from ui.plot_factory import create_plot, create_image_view
from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from ui.workflow_sections import CompactRow, bind_log_toggle, disclosure_toggle, inline_divider
from ui.mcd_workspace import (add_mcd_gate_settings, configure_mcd_workspace, mcd_settings_pane,
                              mcd_control_actions, mcd_control_fields, mcd_readouts, add_mcd_field_settings,
                              populate_mcd_gate_entry)
from ui.table_layout import batch_table_updates, fit_table_columns
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from utils.config import cfg
from app.devices.aps100_field_policy import APS100FieldLimits
from app.devices.winusb_ingaas import LocalWinUSBScanCancelled
from app.lightfield_metadata import bind_lightfield_metadata, set_lightfield_context
from copy import deepcopy
from ui.sensor_readout_preflight import ensure_sensor_readout
from utils.spectral_axis import spectrum_column_headers, validate_pixel_spectrum
from app.engine.mcd_paired_spectra import MCDPairedSpectra
from ui.station_pair_controls import StationPairControls
from ui.center_follow import follow_actual_center
from ui.local_exposure import ExposureEditor
from app.experiment_metadata import ExperimentMetadataService, instrument_inventory
from app.engine.mcd_point_pairing import field_points, FieldStability, validate_pair_fields
from app.engine.mcd_metadata import condition_metadata_summary, finalize_mcd_metadata
from utils.filename_builder import (
    FilenameContext,
    build_base_filename,
    format_compact_number,
    make_unique_stem,
    sanitize_token,
)
from utils.mcd_common import (
    MODE_DIRECT,
    MODE_DOPING_EFIELD,
    build_condition_batch,
    gate_ratio_from_factors,
    mcd_coordinates,
    parse_numeric_spec,
    validate_gate_conditions,
    vtg_vbg_from_doping_efield,
    resolve_condition_line as _resolve_mcd_condition_line,
)


# After Stop, how long a paired (dual-detector) capture may take to drain.
_PAIR_STOP_TIMEOUT_S = 30.0


class _MCDStopRequested(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", str(value).strip())
    return cleaned.strip(" .") or "MCD"


def _spectrum_1d(wavelengths, counts) -> tuple[np.ndarray, np.ndarray]:
    wl = np.asarray(wavelengths, dtype=float).ravel()
    data = np.asarray(counts, dtype=float)
    if data.ndim == 2:
        if data.shape[-1] == wl.size:
            data = np.nanmean(data, axis=0)
        elif data.shape[0] == wl.size:
            data = np.nanmean(data, axis=1)
        else:
            data = data.ravel()
    else:
        data = data.ravel()
    n = min(wl.size, data.size)
    if n < 2:
        raise RuntimeError("LightField returned an empty spectrum")
    return wl[:n], data[:n]


class _ElidedLabel(QLabel):
    """QLabel that truncates long text with an ellipsis to fit its fixed width.

    Used for the run-status line above the plot so long filenames never force
    the layout (and therefore the plot) wider.  The full text is shown as a
    tooltip whenever truncation is active.
    """

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(str(text), parent)
        self._full_text = str(text)
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.setMinimumWidth(0)
        self.setWordWrap(False)

    def setText(self, text: str) -> None:
        text = str(text)
        if text != self._full_text:
            self._full_text = text
            self._apply_elision()

    def text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elision()

    def _apply_elision(self) -> None:
        width = self.width()
        if width <= 0:
            return
        metrics = self.fontMetrics()
        elided = metrics.elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle, max(1, width - 4)
        )
        if elided != super().text():
            super().setText(elided)
        if elided != self._full_text:
            self.setToolTip(self._full_text)


MCD_SCALAR_FIELDS = [
    "timestamp_start_utc",
    "timestamp_end_utc",
    "leg",
    "direction",
    "rotation_angle_deg",
    "B0_T",
    "B1_T",
    "Bmid_T",
    "Vtg_V",
    "Vbg_V",
    "Vbias_V",
    "Doping_V",
    "Efield_V",
    "sample_T0_K",
    "sample_T1_K",
    "sample_Tmid_K",
]


def _mcd_coordinates(vtg_v: float, vbg_v: float, ratio: float) -> tuple[float, float]:
    return mcd_coordinates(vtg_v, vbg_v, ratio)


def _vtg_vbg_from_doping_efield(
    doping_v: float, efield_v: float, ratio: float
) -> tuple[float, float]:
    return vtg_vbg_from_doping_efield(doping_v, efield_v, ratio)


def resolve_mcd_gate_condition(condition: dict, ratio: float) -> dict:
    """Compatibility facade used by legacy MCD/preset integrations."""
    return _resolve_mcd_condition_line(condition, ratio)


def build_mcd_filename_base(params: dict) -> str:
    """Build a Dual-Gate-style base name plus fixed MCD context tokens."""
    style = str(params.get("decimal_style", "dot")).strip().lower()
    context = FilenameContext(
        device_id=params.get("sample_id", ""),
        point=params.get("point", ""),
        tag="",
        temperature=params.get("temperature", ""),
        mode=params.get("measurement_mode", "Ref"),
        laser_nm=params.get("laser_nm", ""),
        nominal_power_uw=params.get("power_uw", ""),
        center_nm=params.get("center_nm"),
        exposure_ms=params.get("exposure_ms"),
        accumulations=params.get("frames"),
        condition_label=params.get("condition_label", ""),
        power_coefficient=float(params.get("power_coefficient", 1.0)),
        decimal_style=style,
    )
    enabled_parts = [
        part
        for part in (params.get("filename_parts") or [])
        if part in {"temp_mode", "laser_power", "center", "exposure", "condition"}
    ]
    standard = build_base_filename(context, enabled_parts)

    def number(value, *, signed=False, decimals=4):
        return format_compact_number(
            value,
            keep_sign=signed,
            decimals=decimals,
            decimal_style=style,
        )

    doping, efield = _mcd_coordinates(
        params["vtg_v"], params["vbg_v"], params["gate_ratio"]
    )
    rotator_index = "1" if str(params["rotator"]).lower() == "rot1" else "2"
    suffix = [
        "MCD",
        f"B{number(params['start_t'], signed=True)}to{number(params['stop_t'], signed=True)}T",
        (
            f"Rot{rotator_index}-{number(params['angle_a_deg'], signed=True)}"
            f"to{number(params['angle_b_deg'], signed=True)}deg"
        ),
        f"D{number(doping)}V",
        f"E{number(efield)}V",
        f"Vtg{number(params['vtg_v'], signed=True)}",
        f"Vbg{number(params['vbg_v'], signed=True)}",
        f"Vb{number(params['vbias_v'], signed=True)}",
        f"r{number(params['gate_ratio'])}",
    ]
    return "_".join(
        [sanitize_token(standard)] + [sanitize_token(token) for token in suffix]
    )


def _mcd_field_limit(adapter=None) -> float:
    limit = APS100FieldLimits.from_config(cfg.magnet).mcd_limit
    hardware_limit = float(getattr(adapter, "maximum_field_t", limit))
    if not math.isfinite(hardware_limit) or hardware_limit <= 0:
        raise ValueError("APS100 hardware field limit must be finite and positive")
    return min(limit, hardware_limit)


def _mcd_readback_limit(adapter=None) -> float:
    """Allow small readback deviations without relaxing Driven/hardware limits."""
    limits = APS100FieldLimits.from_config(cfg.magnet)
    hard_limit = min(limits.manual_limit("driven"),
                     float(getattr(adapter, "maximum_field_t", limits.maximum_field_t)))
    tolerance = float(cfg.magnet.field_tolerance_t)
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("APS100 field tolerance must be finite and non-negative")
    return min(_mcd_field_limit(adapter) + min(tolerance, 0.002), hard_limit)


class _SweepProgress:
    """Measure direction and cumulative retreat against the leg's high-water mark."""

    def __init__(self, initial, direction, epsilon, tolerance):
        self.direction = direction
        self.previous = self.best = self.progress_mark = float(initial)
        self.epsilon = float(epsilon)
        self.tolerance = float(tolerance)
        if not math.isfinite(self.tolerance) or self.tolerance < 0:
            raise ValueError("Sweep field tolerance must be finite and non-negative")

    def observe(self, current):
        previous = self.previous
        self.previous = current
        if self.direction * (current - self.best) > 0:
            self.best = current
        retreat = max(0.0, self.direction * (self.best - current))
        advanced = self.direction * (self.best - self.progress_mark) > 0 and (
            self.direction * (self.best - self.progress_mark) >= self.epsilon
        )
        if advanced:
            self.progress_mark = self.best
        return previous, retreat, advanced


class _ContinuousMCDWorker(QObject):
    log = Signal(str)
    progress = Signal(float, float, int, int)  # field, percentage, condition_index, count
    spectrum = Signal(object, object, str, float)
    spectral_axis = Signal(str)
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, params: dict, magnet_ctrl, lf6_ctrl, rotation_ctrl, smu_ctrl, metadata_run=None):
        super().__init__()
        self._p = params
        self._magnet_ctrl = magnet_ctrl
        self._lf6_ctrl = lf6_ctrl
        self._local_winusb = (not params.get("paired_backend")
                             and bool(getattr(lf6_ctrl, "local_winusb_active", False)))
        self._axis_unit = "nm"
        self._output_axis_units: dict[str, str] = {}
        self._rotation_ctrl = rotation_ctrl
        self._smu_ctrl = smu_ctrl
        self._metadata_run = metadata_run
        self._stop = threading.Event()
        self._csv_path: Optional[Path] = None
        self._output_csv_paths: list[str] = []
        self._station_pair = None
        self._point_id = None
        self._metadata_path: Optional[Path] = None
        self._metadata: dict = {}
        self._spectra_written = 0
        self._total_legs = 1
        self._leg_index = 0
        self._leg_start_t = 0.0
        self._leg_target_t = 0.0
        self._legs_completed = 0
        self._leg_active = False
        self._condition_index = 1
        self._condition_count = 1
        self._total_spectra = 0

    def request_stop(self) -> None:
        self._stop.set()
        if self._local_winusb:
            return  # The local scan adapter holds this event through the native drain.
        abort = getattr(self._lf6_ctrl, "abort_acquisition", None)
        if callable(abort):
            try:
                abort()
            except Exception:
                pass

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _MCDStopRequested("MCD stop requested")

    def _ensure_lightfield_ready(self) -> None:
        if self._p.get("paired_backend"):
            self._lf6_ctrl.validate_station_pair(self._p["paired_backend"], self._p["paired_recipes"])
            return
        if not getattr(self._lf6_ctrl, "is_connected", False):
            raise RuntimeError("LightField is not connected")
        ensure_ready = getattr(self._lf6_ctrl, "ensure_ready", None)
        if callable(ensure_ready):
            ensure_ready(
                timeout_s=float(self._p.get("lightfield_ready_timeout_s", 15.0)),
                poll_interval_s=0.05,
            )
        ready = getattr(self._lf6_ctrl, "is_ready", None)
        if ready is not None and not bool(ready):
            raise RuntimeError("LightField is not ready")
        if bool(getattr(self._lf6_ctrl, "is_busy", False)):
            raise RuntimeError("LightField is busy")
        if getattr(self._lf6_ctrl, "adapter", None) is None:
            raise RuntimeError("LightField acquisition adapter is unavailable")

    def _validate_magnet_snapshot(
        self,
        snapshot,
        *,
        expected_direction: Optional[str] = None,
        target_t: Optional[float] = None,
    ) -> float:
        mode = str(getattr(snapshot, "operating_mode", "Manual")).strip()
        if mode.lower() != "manual":
            raise RuntimeError(
                f"APS100 operating mode changed to {mode!r}; the Z magnet requires Manual mode"
            )
        units = str(getattr(snapshot, "units", "G")).strip()
        if units.lower() not in {"g", "kg", "t"}:
            raise RuntimeError(f"APS100 field units changed unexpectedly: {units!r}")
        status = getattr(snapshot, "status", None)
        if status is None:
            raise RuntimeError("APS100 status telemetry is unavailable")
        if bool(getattr(status, "quench", False)):
            raise RuntimeError("APS100 reports a quench condition")
        if bool(getattr(status, "power_module_failure", False)):
            raise RuntimeError("APS100 reports a power-module failure")
        if bool(getattr(status, "menu_locked", False)):
            raise RuntimeError("APS100 front-panel menu is blocking remote commands")
        if not bool(getattr(snapshot, "heater_on", False)):
            raise RuntimeError("APS100 left driven mode (persistent heater is OFF)")

        numeric = (
            "field_t", "output_field_t", "output_current_a", "lower_limit_t",
            "upper_limit_t", "voltage_limit_v", "magnet_voltage_v",
            "output_voltage_v",
        )
        for name in numeric:
            value = getattr(snapshot, name, None)
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise RuntimeError(f"APS100 returned non-finite {name} telemetry")
        field_t = float(snapshot.field_t)
        maximum = _mcd_readback_limit(self._magnet_ctrl.adapter)
        if abs(field_t) > maximum:
            raise RuntimeError(
                f"APS100 field telemetry {field_t:g} T exceeds configured ±{maximum:g} T"
            )

        if expected_direction is not None and target_t is not None:
            tolerance = abs(float(self._p["field_tolerance_t"]))
            sign = 1.0 if expected_direction == "up" else -1.0
            at_target = sign * (field_t - float(target_t)) >= -tolerance
            state = str(getattr(snapshot, "sweep_state", "")).lower()
            active = bool(getattr(status, "sweep_active", False))
            if not at_target:
                if "pause" in state or not active:
                    raise RuntimeError(
                        f"APS100 paused at {field_t:.6g} T before reaching {float(target_t):.6g} T"
                    )
                if expected_direction not in state:
                    raise RuntimeError(
                        f"APS100 reported {state!r} during an expected {expected_direction} sweep"
                    )
                if bool(getattr(status, "standby", False)):
                    raise RuntimeError("APS100 entered standby during an active sweep")
        return field_t

    def _check_field_faults(self, field_t, status, *, heater_on=None) -> float:
        field_t = float(field_t)
        if not math.isfinite(field_t):
            raise RuntimeError("APS100 returned non-finite field telemetry")
        maximum = _mcd_readback_limit(self._magnet_ctrl.adapter)
        if abs(field_t) > maximum:
            raise RuntimeError(
                f"APS100 field telemetry {field_t:g} T exceeds configured ±{maximum:g} T"
            )
        if status is None:
            raise RuntimeError("APS100 status telemetry is unavailable")
        if bool(getattr(status, "quench", False)):
            raise RuntimeError("APS100 reports a quench condition")
        if bool(getattr(status, "power_module_failure", False)):
            raise RuntimeError("APS100 reports a power-module failure")
        if bool(getattr(status, "menu_locked", False)):
            raise RuntimeError("APS100 front-panel menu is blocking remote commands")
        if heater_on is not None and not bool(heater_on):
            raise RuntimeError("APS100 left driven mode (persistent heater is OFF)")
        return field_t

    def _read_light_progress(self):
        """Cheap mid-leg telemetry: field, sweep text, status, heater (4 queries)."""
        magnet = self._magnet_ctrl.adapter
        return (
            float(magnet.get_field_t()),
            str(magnet.get_sweep_state()).lower(),
            magnet.get_status(),
            bool(magnet.get_heater_status()),
        )

    def _read_field_status(self):
        """Cheap before/after-acquisition telemetry: field + status (2 queries)."""
        magnet = self._magnet_ctrl.adapter
        return float(magnet.get_field_t()), magnet.get_status()

    def _validate_progress(
        self, field_t, state, status, heater_on, *, expected_direction, target_t
    ) -> float:
        """Fast mid-leg safety check using field, sweep text, and status bits."""
        field_t = self._check_field_faults(field_t, status, heater_on=heater_on)
        state = str(state).lower()
        tolerance = abs(float(self._p["field_tolerance_t"]))
        sign = 1.0 if expected_direction == "up" else -1.0
        target_t = float(target_t)
        at_target = sign * (field_t - target_t) >= -tolerance
        if not at_target:
            active = bool(getattr(status, "sweep_active", False))
            if "pause" in state or not active:
                raise RuntimeError(
                    f"APS100 paused at {field_t:.6g} T before reaching {target_t:.6g} T"
                )
            if expected_direction not in state:
                raise RuntimeError(
                    f"APS100 reported {state!r} during an expected {expected_direction} sweep"
                )
            if bool(getattr(status, "standby", False)):
                raise RuntimeError("APS100 entered standby during an active sweep")
        return field_t

    def _validate_endpoint_field(
        self, field_t, status, *, expected_direction, target_t
    ) -> float:
        """Fast before/after-acquisition check: faults plus early-pause bit."""
        field_t = self._check_field_faults(field_t, status)
        tolerance = abs(float(self._p["field_tolerance_t"]))
        sign = 1.0 if expected_direction == "up" else -1.0
        target_t = float(target_t)
        at_target = sign * (field_t - target_t) >= -tolerance
        if not at_target and not bool(getattr(status, "sweep_active", False)):
            raise RuntimeError(
                f"APS100 paused at {field_t:.6g} T before reaching {target_t:.6g} T"
            )
        return field_t

    def _emit_log(self, text: str) -> None:
        self.log.emit(f"[{datetime.now().strftime('%H:%M:%S')}] {text}")

    @Slot()
    def run(self) -> None:
        result: dict = {}
        try:
            result = self._run()
        except _MCDStopRequested:
            self._emit_log("Measurement stopped by user.")
            result["stopped"] = True
        except Exception as exc:
            self.error.emit(str(exc))
            result["error"] = str(exc)
        finally:
            adapter = self._magnet_ctrl.adapter
            if adapter is not None:
                try:
                    adapter.pause()
                    self._emit_log("APS100 sweep paused and confirmed.")
                except Exception as exc:
                    self._emit_log(f"WARNING: could not confirm APS100 pause: {exc}")
            if result.get("stopped"):
                self._set_metadata_status("stopped")
            elif result.get("error"):
                self._set_metadata_status("failed", error=result["error"])
            # Keep even partially written conditions in the output inventory.
            # Do the one terminal manifest write on this worker, before the UI
            # releases the run lock or announces completion.
            result["csv_paths"] = list(dict.fromkeys(
                list(result.get("csv_paths", [])) + self._output_csv_paths))
            if result["csv_paths"]:
                result["csv_path"] = result["csv_paths"][-1]
            result["file_details"] = [dict(path=path, axis_unit=unit)
                                      for path, unit in self._output_axis_units.items()]
            try:
                if self._metadata_run is not None:
                    self._emit_log("Saving experiment metadata…")
                    finalize_mcd_metadata(self._metadata_run, result)
            except Exception as exc:
                result["metadata_error"] = str(exc)
                self.error.emit(f"Metadata finalization failed: {exc}")
            self.finished.emit(result)

    def _run(self) -> dict:
        p = self._p
        if p.get("acquisition_mode") == "point_pairing":
            tolerance = float(p.get("point_tolerance_t", 0.010))
            step = float(p.get("point_step_t", 0.050))
            hold = float(p.get("point_hold_s", 1.0))
            if not all(math.isfinite(v) for v in (tolerance, step, hold)) or tolerance <= 0 or step <= 0 or hold < 0:
                raise ValueError("Point step and tolerance must be positive and hold time non-negative")
            field_points(float(p["start_t"]), float(p["stop_t"]), step)
        magnet = self._magnet_ctrl.adapter
        maximum = _mcd_field_limit(magnet)
        for name in ("start_t", "stop_t"):
            target = float(p[name])
            if not math.isfinite(target) or abs(target) > maximum:
                raise ValueError(f"MCD fields are limited to ±{maximum:g} T in Driven mode")
        sweep_mode = str(p.get("sweep_mode", "one_way")).strip().lower()
        if sweep_mode == "round_trip":
            legs = [p["stop_t"], p["start_t"]]
        else:
            legs = [p["stop_t"]]
        if magnet is None or not getattr(magnet, "connected", False):
            raise RuntimeError("APS100 is not connected")
        conditions = self._resolve_conditions(p)
        if any(c.get("bias2_mode", "off") != "off" for c in conditions):
            from utils.mcd_common import smu_readiness_issues, validate_gate_conditions
            validate_gate_conditions(conditions, getattr(cfg.smu, "volt_compliance_V", 20.0))
            from utils.mcd_common import validate_bias2_device_targets
            validate_bias2_device_targets(self._smu_ctrl, conditions)
            roles = ("Vbg", "Vtg", "Vbias2")
            if any(c.get("bias2_mode") == "follow" or float(c.get("vbias_v", 0.0)) != 0 for c in conditions): roles += ("Vbias",)
            issues = smu_readiness_issues(self._smu_ctrl, roles)
            if issues: raise RuntimeError(issues[0])
        self._ensure_lightfield_ready()
        rotator = self._rotation_ctrl.adapter(p["rotator"])
        if rotator is None:
            raise RuntimeError(f"{p['rotator'].upper()} is not connected")

        magnet.take_remote()
        require_manual = getattr(magnet, "require_manual_mode", None)
        if callable(require_manual):
            require_manual()
        select_units = getattr(magnet, "select_field_units", None)
        if callable(select_units):
            select_units()
        initial = magnet.read_snapshot()
        self._validate_magnet_snapshot(initial)
        if initial.status.faulted:
            raise RuntimeError("APS100 reports a quench or power-module failure")
        if not initial.heater_on:
            raise RuntimeError("APS100 is not in driven mode (persistent heater is OFF)")
        sweep_state = str(initial.sweep_state).lower()
        paused = (
            "pause" in sweep_state or "standby" in sweep_state
        ) and not initial.status.sweep_active
        if not paused:
            raise RuntimeError("APS100 must be paused before starting MCD")

        conditions = self._resolve_conditions(p)
        total = len(conditions)
        self._condition_count = total
        self._total_legs = len(legs) * total
        summary: list = []
        result: dict = {"csv_paths": [], "conditions": []}
        pending_error: Optional[BaseException] = None
        self._total_spectra = 0
        total_cycles = 0
        for index, condition in enumerate(conditions, start=1):
            if self._stop.is_set():
                break
            self._condition_index = index
            self._emit_log(
                f"Condition {index}/{total}: Vtg={condition.get('vtg_v', 0.0):.4g} V, "
                f"Vbg={condition.get('vbg_v', 0.0):.4g} V, "
                f"Vbias={condition.get('vbias_v', 0.0):.4g} V."
            )
            try:
                paths = self._run_condition(condition, index, total, legs)
            except _MCDStopRequested:
                summary.append({"condition": index, "status": "stopped"})
                result["stopped"] = True
                break
            except Exception as exc:
                summary.append(
                    {"condition": index, "status": "failed", "error": str(exc)}
                )
                pending_error = exc
                break
            summary.append(
                {
                    "condition": index,
                    "status": "completed",
                    "data_file": paths["csv_path"],
                }
            )
            result["csv_paths"].append(paths["csv_path"])
            self._total_spectra += paths["spectra_written"]
            total_cycles += paths["cycles"]
            if self._stop.is_set():
                result["stopped"] = True
                break
        for index in range(len(summary) + 1, total + 1):
            summary.append({"condition": index, "status": "not_started"})
        result["conditions"] = list(summary)
        result["cycles"] = total_cycles
        result["spectra_written"] = self._total_spectra
        if result["csv_paths"]:
            result["csv_path"] = result["csv_paths"][-1]
        if pending_error is not None:
            raise pending_error
        return result

    def _resolve_conditions(self, p: dict) -> list[dict]:
        conditions = [
            dict(condition)
            for condition in p.get("conditions", [])
            if bool(condition.get("enabled", True))
        ]
        if not conditions:
            conditions = [
                {
                    "enabled": True,
                    "vtg_v": float(p.get("vtg_v", 0.0)),
                    "vbg_v": float(p.get("vbg_v", 0.0)),
                    "vbias_v": float(p.get("vbias_v", 0.0)),
                }
            ]
        return conditions

    def _move_to_mcd_field(self, magnet, target, tolerance, timeout):
        """Leave an already paused, in-tolerance field alone; otherwise move."""
        self._check_stop()
        snapshot = magnet.read_snapshot()
        field = self._validate_magnet_snapshot(snapshot)
        state = str(snapshot.sweep_state).lower()
        if snapshot.status.sweep_active or not ("pause" in state or "standby" in state):
            raise RuntimeError("APS100 did not confirm paused holding state")
        if abs(field - float(target)) < float(tolerance):
            self._emit_progress(field)
            return field
        return magnet.move_to_field(
            target, tolerance_t=tolerance, timeout_s=timeout,
            stop_event=self._stop, progress=lambda value: self._emit_progress(value),
        )

    @staticmethod
    def _ab_order(alternate: bool, completed_pairs: int) -> str:
        return "BA" if alternate and completed_pairs % 2 else "AB"

    def _position_mcd_angle(self, rotator, p, label: str, *, repeated: bool) -> float:
        angle = float(p["angle_a_deg"] if label == "A" else p["angle_b_deg"])
        tolerance = float(p.get("rotation_tolerance_deg", 0.25))

        def in_tolerance(position: float) -> bool:
            return (math.isfinite(position)
                    and abs((position - angle + 180.0) % 360.0 - 180.0) <= tolerance)

        self._check_stop()
        if repeated:
            position = float(rotator.get_position())
            self._check_stop()
            if not math.isfinite(position):
                raise RuntimeError(f"Invalid rotation readback {position:.6g}°")
            if in_tolerance(position):
                return position

        rotator.move_to(angle)
        self._sleep_stop_aware(p["rotation_settle_s"])
        self._check_stop()
        position = float(rotator.get_position())
        self._check_stop()
        if not in_tolerance(position):
            raise RuntimeError(
                f"Rotation readback {position:.6g}° is not within tolerance of {angle:.6g}°"
            )
        return position

    def _run_condition(
        self, condition: dict, index: int, total: int, legs: list
    ) -> dict:
        p = dict(self._p)
        p.update(
            {
                "vtg_v": float(condition.get("vtg_v", 0.0)),
                "vbg_v": float(condition.get("vbg_v", 0.0)),
                "vbias_v": float(condition.get("vbias_v", 0.0)),
                **{key: condition.get(key, default) for key, default in (("bias2_mode", "off"), ("vbias2_v", 0.0), ("bias2_offset_v", 0.0))},
                "condition_index": index,
                "condition_count": total,
            }
        )
        magnet = self._magnet_ctrl.adapter
        rotator = self._rotation_ctrl.adapter(p["rotator"])
        if rotator is None:
            raise RuntimeError(f"{p['rotator'].upper()} is not connected")
        self._csv_path, self._metadata_path = self._create_output_paths(p)
        self._output_csv_paths.append(str(self._csv_path))

        if self._metadata_run is not None:
            condition_id = f"condition-{int(p.get('condition_index', 1))}"
            self._metadata_run.register_condition(
                {"vtg_v": float(p.get("vtg_v", 0.0)),
                 "vbg_v": float(p.get("vbg_v", 0.0)),
                 "vbias_v": float(p.get("vbias_v", 0.0)),
                 **{key: p.get(key, default) for key, default in (("bias2_mode", "off"), ("vbias2_v", 0.0), ("bias2_offset_v", 0.0))}},
                condition_id=condition_id)
            self._metadata_run.record_event(
                "condition_started",
                condition_id=condition_id,
                condition={
                    "index": int(p.get("condition_index", 1)),
                    "count": int(p.get("condition_count", 1)),
                    "vtg_v": float(p.get("vtg_v", 0.0)),
                    "vbg_v": float(p.get("vbg_v", 0.0)),
                    "vbias_v": float(p.get("vbias_v", 0.0)),
                },
            )

        identity = getattr(magnet, "identity", None)
        doping, efield = _mcd_coordinates(
            p["vtg_v"], p["vbg_v"], p["gate_ratio"]
        )
        point_pairing = p.get("acquisition_mode") == "point_pairing"
        alternate_ab_order = bool(p.get("alternate_ab_order", True))
        p["alternate_ab_order"] = alternate_ab_order
        scalar_columns = list(MCD_SCALAR_FIELDS)
        if point_pairing:
            scalar_columns.extend(["target_field_T", "pair_id", "angle_label"])
        scalar_columns.append("field_quality")
        if p.get("paired_backend"):
            scalar_columns.append("point_id")
        self._metadata = {
            "created_utc": _utc_now(),
            "status": "running",
            "mode": "continuous_two_angle_mcd",
            "measurement_mode": "continuous",
            "magnet_backend": "aps100_attodry1000",
            "alternate_ab_order": alternate_ab_order,
            "parameters": p,
            "condition_index": index,
            "condition_count": total,
            "condition": {
                **{key: p.get(key, default) for key, default in (("bias2_mode", "off"), ("vbias2_v", 0.0), ("bias2_offset_v", 0.0))},
                "vtg_v": p["vtg_v"],
                "vbg_v": p["vbg_v"],
                "vbias_v": p["vbias_v"],
                "doping_v": doping,
                "efield_v": efield,
            },
            "data_file": self._csv_path.name,
            "csv_scalar_columns": scalar_columns,
            "csv_schema": "mcd1000_field_quality_v1",
            "field_quality_definition": (
                "reverse_readback indicates a field reading moved opposite to the "
                "leg direction since the previous reading; it does not establish physical reversal"
            ),
            "sweep_mode": str(p.get("sweep_mode", "one_way")).strip().lower(),
            "legs": [],
            "field_definition": "mean of APS100 field readings before and after acquisition",
            "doping_definition": "Doping_V = Vtg_V + gate_ratio * Vbg_V",
            "efield_definition": "Efield_V = Vtg_V - gate_ratio * Vbg_V",
            "aps100_identity": asdict(identity) if identity is not None else {},
            "initial_snapshot": self._snapshot_dict(magnet.read_snapshot()),
        }
        if point_pairing:
            self._metadata["mode"] = "point_pairing"
            self._metadata["measurement_mode"] = "point_pairing"
            self._metadata["pair_journal"] = self._csv_path.with_suffix(".pairs.jsonl").name
            self._metadata["field_stability_note"] = "Sampled before and after exposures; field is not continuously monitored during rotation or exposure."
        self._write_metadata()

        self._configure_lightfield(p)
        if not p.get("paired_backend"):
            self._axis_unit = getattr(self._lf6_ctrl, "scan_axis_unit", "nm")
            self._metadata["axis_unit"] = self._axis_unit
        else:
            self._axis_unit = "nm"
        bias_info = self._apply_voltages(p)
        self._metadata["applied_bias"] = bias_info["applied_bias"]
        self._metadata["bias_skipped_reason"] = bias_info["bias_skipped_reason"]
        self._metadata["post_ramp_readback"] = bias_info.get("readback", {})
        self._metadata["condition"]["vbias2_target_v"] = bias_info.get("bias2_target_v")
        self._metadata["gate_settle_s"] = bias_info.get("gate_settle_s", 0.0)
        self._metadata["gate_settle_phase"] = bias_info.get(
            "gate_settle_phase", "none"
        )
        self._write_metadata()
        self._check_stop()

        low_t = min(p["start_t"], p["stop_t"])
        high_t = max(p["start_t"], p["stop_t"])
        rate_profile = [
            {
                "index": rate_index,
                "upper_range_a": upper_range_a,
                "rate_t_per_min": rate_t_per_min,
            }
            for rate_index, (upper_range_a, rate_t_per_min) in magnet.get_rates().items()
        ]
        self._metadata["aps100_slow_rate_profile"] = rate_profile
        self._metadata["aps100_fast_rate_t_per_min"] = float(
            magnet.get_rate_t_per_min(5)
        )
        self._write_metadata()

        self._emit_log(
            f"Moving to start field {p['start_t']:.4f} T using the APS100 "
            "normal range-dependent rate profile (RATE 0–4)."
        )
        self._leg_active = False
        start_tolerance = (p.get("point_tolerance_t", 0.010)
                           if point_pairing
                           else p["field_tolerance_t"])
        self._move_to_mcd_field(magnet, p["start_t"], start_tolerance,
                                p["move_timeout_s"])
        actual_limits = magnet.set_limits_t(low_t, high_t)
        if p["start_settle_s"] > 0:
            self._sleep_stop_aware(p["start_settle_s"])

        spec = self._lf6_ctrl.adapter
        if p.get("paired_backend"):
            self._station_pair = MCDPairedSpectra(self._lf6_ctrl, p["paired_backend"], p["paired_recipes"],
                                                  self._csv_path.parent, self._csv_path.stem,
                                                  metadata_run=self._metadata_run)
            wavelengths = np.array([])
            wl_headers = []
        else:
            wavelengths = np.asarray(spec.calibration_wavelengths(force=True), dtype=float).ravel()
            if wavelengths.size < 2:
                raise RuntimeError("Could not obtain the spectrometer axis")
            wl_headers = spectrum_column_headers(wavelengths, self._axis_unit)
            self._output_axis_units[str(self._csv_path)] = self._axis_unit
        self.spectral_axis.emit(self._axis_unit)
        cycle = 0
        self._spectra_written = 0
        timing = {"acquire_s": 0.0, "read_s": 0.0, "acquisitions": 0, "reads": 0}
        assert self._csv_path is not None
        with self._csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(scalar_columns + wl_headers)
            handle.flush()
            try:
                if point_pairing:
                    cycle = self._run_point_pairs(p, legs, index, magnet, rotator, spec, wavelengths, writer, handle, doping, efield)
                else:
                    leg_log: list = []
                    for leg_index, target in enumerate(legs, start=1):
                        self._check_stop()
                        leg_dir = magnet.start_sweep_to(target)
                        leg_direction = 1.0 if leg_dir == "up" else -1.0
                        leg_log.append(
                            {
                                "leg": leg_index,
                                "target": float(target),
                                "direction": leg_dir,
                                "first_angle_order": self._ab_order(alternate_ab_order, cycle),
                            }
                        )
                        self._metadata["legs"] = list(leg_log)
                        self._emit_log(
                            f"Sweep leg {leg_index}/{len(legs)}: {leg_dir} "
                            f"toward {target:.4f} T."
                        )
                        self._leg_index = (index - 1) * len(legs) + (leg_index - 1)
                        leg_snapshot = magnet.read_snapshot()
                        self._leg_start_t = self._validate_magnet_snapshot(
                            leg_snapshot,
                            expected_direction=leg_dir,
                            target_t=target,
                        )
                        leg_label = "forward" if leg_index == 1 else "backward"
                        self._leg_target_t = float(target)
                        self._leg_active = True
                        leg_started = time.monotonic()
                        last_progress = leg_started
                        stable_reads = 0
                        required_stable_reads = max(
                            1, int(p.get("endpoint_stable_reads", 3))
                        )
                        progress_epsilon = max(
                            0.0, float(p.get("sweep_progress_epsilon_t", 0.0001))
                        )
                        progress = _SweepProgress(
                            self._leg_start_t, leg_direction, progress_epsilon,
                            abs(float(p["field_tolerance_t"])),
                        )
                        pending_reverse = [False]
                        def observe_field(value, source, row):
                            previous, retreat, advanced = progress.observe(value)
                            if leg_direction * (value - previous) < 0:
                                pending_reverse[0] = True
                                event = {
                                    "time_utc": _utc_now(), "leg": leg_index,
                                    "direction": leg_dir, "source": source,
                                    "previous_field_T": previous, "field_T": value,
                                    "best_field_T": progress.best, "retreat_T": retreat,
                                    "tolerance_T": progress.tolerance,
                                    "action": "stopped" if retreat > progress.tolerance else "continued",
                                    "csv_row": row,
                                }
                                self._metadata.setdefault("reverse_field_observations", []).append(event)
                                self._write_metadata()
                            if retreat > progress.tolerance:
                                raise RuntimeError(
                                    f"APS100 field moved the wrong way: {progress.best:.6g} T "
                                    f"to {value:.6g} T during a {leg_dir} sweep"
                                )
                            return advanced
                        while True:
                            self._check_stop()
                            now = time.monotonic()
                            if now - leg_started > float(p.get("sweep_leg_timeout_s", 3600.0)):
                                raise RuntimeError(
                                    f"APS100 sweep leg timed out before reaching {target:g} T"
                                )
                            read_started = time.monotonic()
                            field_t, state, status, heater_on = self._read_light_progress()
                            current = self._validate_progress(
                                field_t, state, status, heater_on,
                                expected_direction=leg_dir, target_t=target,
                            )
                            timing["read_s"] += time.monotonic() - read_started
                            timing["reads"] += 1
                            self._emit_progress(current)
                            at_target = leg_direction * (current - target) >= -abs(
                                float(p["field_tolerance_t"])
                            )
                            if observe_field(current, "sweep_poll", None if at_target else self._spectra_written + 2):
                                last_progress = now
                            if at_target:
                                stable_reads += 1
                                if stable_reads >= required_stable_reads:
                                    break
                                self._sleep_stop_aware(float(p.get("field_poll_s", 0.2)))
                                continue
                            stable_reads = 0
                            if now - last_progress > float(
                                p.get("sweep_progress_timeout_s", 120.0)
                            ):
                                raise RuntimeError(
                                    f"APS100 sweep made no measurable progress for "
                                    f"{float(p.get('sweep_progress_timeout_s', 120.0)):g} s"
                                )
                            order = self._ab_order(alternate_ab_order, cycle)
                            for slot, label in enumerate(order):
                                measured_angle = self._position_mcd_angle(
                                    rotator, p, label,
                                    repeated=alternate_ab_order and cycle > 0 and slot == 0,
                                )
                                read_started = time.monotonic()
                                before_field, before_status = self._read_field_status()
                                field_before = self._validate_endpoint_field(
                                    before_field, before_status,
                                    expected_direction=leg_dir, target_t=target,
                                )
                                if observe_field(field_before, "before_exposure", self._spectra_written + 2):
                                    last_progress = time.monotonic()
                                timing["read_s"] += time.monotonic() - read_started
                                timing["reads"] += 1
                                timestamp_start = _utc_now()
                                acquire_started = time.monotonic()
                                wl, counts = self._capture_at_field(spec, p, field_before, measured_angle, label)
                                timing["acquire_s"] += time.monotonic() - acquire_started
                                timing["acquisitions"] += 1
                                timestamp_end = _utc_now()
                                read_started = time.monotonic()
                                after_field, after_status = self._read_field_status()
                                field_after = self._validate_endpoint_field(
                                    after_field, after_status,
                                    expected_direction=leg_dir, target_t=target,
                                )
                                if observe_field(field_after, "after_exposure", self._spectra_written + 2):
                                    last_progress = time.monotonic()
                                timing["read_s"] += time.monotonic() - read_started
                                timing["reads"] += 1
                                if self._station_pair:
                                    wavelengths = wl
                                if self._axis_unit == "pixel":
                                    validate_pixel_spectrum(wavelengths, wl, counts)
                                elif wl.size != wavelengths.size or not np.allclose(
                                    wl, wavelengths, rtol=0.0, atol=1e-6
                                ):
                                    counts = np.interp(wavelengths, wl, counts)
                                    wl = wavelengths
                                field_mean = (field_before + field_after) / 2.0
                                writer.writerow(
                                    [
                                        timestamp_start,
                                        timestamp_end,
                                        leg_label,
                                        leg_dir,
                                        measured_angle,
                                        field_before,
                                        field_after,
                                        field_mean,
                                        p["vtg_v"],
                                        p["vbg_v"],
                                        p["vbias_v"],
                                        doping,
                                        efield,
                                        None,
                                        None,
                                        None,
                                        "reverse_readback" if pending_reverse[0] else "",
                                    ]
                                    + ([self._point_id] if self._station_pair else counts.tolist())
                                )
                                handle.flush()
                                os.fsync(handle.fileno())
                                self._spectra_written += 1
                                pending_reverse[0] = False
                                self.spectrum.emit(wl, counts, label, field_mean)
                                self._emit_progress(field_after)
                            cycle += 1
                        self._legs_completed += 1
                if timing["acquisitions"]:
                    self._emit_log(
                        "Per-spectrum timing: "
                        f"{timing['acquire_s'] / timing['acquisitions']:.2f} s acquisition, "
                        f"{timing['read_s'] / max(1, timing['reads']):.2f} s per telemetry read"
                    )
                    self._metadata["timing"] = {
                        "acquisition_s": round(timing["acquire_s"], 4),
                        "telemetry_s": round(timing["read_s"], 4),
                        "spectra": timing["acquisitions"],
                        "telemetry_reads": timing["reads"],
                    }
            finally:
                magnet.pause()

        final_snapshot = magnet.read_snapshot()
        self._metadata.update(
            {
                "status": "completed",
                "completed_utc": _utc_now(),
                "final_snapshot": self._snapshot_dict(final_snapshot),
                "cycles": cycle,
                "spectra_written": self._spectra_written,
            }
        )
        self._write_metadata()
        if self._metadata_run is not None:
            # The JSON compatibility file remains useful to older tooling, but
            # the shared experiment journal owns the condition timing,
            # stabilization, cleanup, readbacks, and output association.
            self._metadata_run.record_event(
                "condition_completed",
                condition_id=f"condition-{int(p.get('condition_index', index))}",
                output={"file": self._csv_path.name, "rows": int(self._spectra_written)},
                condition_detail=condition_metadata_summary(self._metadata, self._metadata_path.name),
            )
        self._emit_log(f"MCD spectra saved to {self._csv_path}")
        return {
            "csv_path": str(self._csv_path),
            "cycles": cycle,
            "spectra_written": self._spectra_written,
        }

    def _run_point_pairs(self, p, legs, condition_index, magnet, rotator, spec,
                         wavelengths, writer, handle, doping, efield):
        tolerance = float(p.get("point_tolerance_t", 0.010))
        step = float(p.get("point_step_t", 0.050))
        hold = float(p.get("point_hold_s", 1.0))
        if not all(math.isfinite(v) for v in (tolerance, step, hold)) or tolerance <= 0 or step <= 0 or hold < 0:
            raise ValueError("Point step and tolerance must be positive and hold time non-negative")
        pair_id = 0
        alternate_ab_order = bool(p.get("alternate_ab_order", True))
        leg_start = float(p["start_t"])
        journal_registered = False
        for leg_index, leg_target in enumerate(legs, start=1):
            direction = "up" if leg_target > leg_start else "down"
            points = field_points(leg_start, float(leg_target), step)
            self._leg_index = (condition_index - 1) * len(legs) + leg_index - 1
            self._leg_start_t, self._leg_target_t = leg_start, float(leg_target)
            self._leg_active = True
            for target in points:
                self._check_stop()
                self._move_to_mcd_field(magnet, target, tolerance, p["move_timeout_s"])
                magnet.pause()
                stability = FieldStability(tolerance, hold)
                previous_point_field = [None]
                pending_fluctuation = [False]
                def observe_point_field(value, source):
                    previous = previous_point_field[0]
                    previous_point_field[0] = value
                    if previous is not None and (value - previous) * (1 if direction == "up" else -1) < 0:
                        pending_fluctuation[0] = True
                        pair_event("readback_fluctuation", json.dumps({
                            "source": source, "previous_field_T": previous,
                            "field_T": value, "csv_row": self._spectra_written + 2,
                        }))
                def read_hold():
                    snap = magnet.read_snapshot()
                    field = self._validate_magnet_snapshot(snap)
                    state = str(snap.sweep_state).lower()
                    if snap.status.sweep_active or not ("pause" in state or "standby" in state):
                        raise RuntimeError("APS100 did not confirm paused holding state")
                    observe_point_field(field, "hold")
                    return field
                def wait_stable():
                    started = time.monotonic()
                    while True:
                        self._check_stop()
                        if time.monotonic() - started > float(p.get("sweep_leg_timeout_s", 3600.0)):
                            raise RuntimeError("APS100 point stability timed out")
                        value = read_hold()
                        self._emit_progress(value)
                        if stability.observe(value, target, time.monotonic()):
                            return value
                        self._sleep_stop_aware(float(p.get("field_poll_s", 0.2)))
                order = self._ab_order(alternate_ab_order, pair_id)
                pair_id += 1
                def pair_event(status, detail=""):
                    nonlocal journal_registered
                    if self._csv_path is None:
                        return
                    path = self._csv_path.with_suffix(".pairs.jsonl")
                    with path.open("a", encoding="utf-8") as journal:
                        journal.write(json.dumps({"pair_id": pair_id, "target_field_T": target,
                                                  "leg": leg_index, "order": order, "status": status,
                                                  "detail": detail}) + "\n")
                        journal.flush()
                        os.fsync(journal.fileno())
                    if not journal_registered and self._metadata_run is not None:
                        self._metadata_run.register_file(
                            path, role="metadata", kind="mcd_point_pair_journal",
                            details={"spectrum_file": self._csv_path.name})
                        journal_registered = True
                pair_event("incomplete")
                fields = []
                for slot, label in enumerate(order):
                    measured_angle = self._position_mcd_angle(
                        rotator, p, label,
                        repeated=alternate_ab_order and pair_id > 1 and slot == 0,
                    )
                    stability.reset()
                    before = wait_stable()
                    timestamp_start = _utc_now()
                    wl, counts = self._capture_at_field(spec, p, before, measured_angle, label,
                                                       pair_id=pair_id, field_target_T=target)
                    timestamp_end = _utc_now()
                    after_error = None
                    after = float("nan")
                    try:
                        snapshot = magnet.read_snapshot()
                        after = float(snapshot.field_t)
                        self._validate_magnet_snapshot(snapshot)
                        state = str(snapshot.sweep_state).lower()
                        if snapshot.status.sweep_active or not ("pause" in state or "standby" in state):
                            raise RuntimeError("APS100 did not confirm paused holding state")
                        observe_point_field(after, "after_exposure")
                    except Exception as exc:
                        after_error = exc
                    if self._station_pair:
                        wavelengths = wl
                    if self._axis_unit == "pixel":
                        validate_pixel_spectrum(wavelengths, wl, counts)
                    elif wl.size != wavelengths.size or not np.allclose(wl, wavelengths, rtol=0.0, atol=1e-6):
                        counts = np.interp(wavelengths, wl, counts)
                        wl = wavelengths
                    mean = (before + after) / 2.0
                    writer.writerow([timestamp_start, timestamp_end,
                                     "forward" if leg_index == 1 else "backward",
                                     "increasing" if direction == "up" else "decreasing",
                                     measured_angle, before, after, mean, p["vtg_v"], p["vbg_v"],
                                     p["vbias_v"], doping, efield, None, None, None,
                                     target, pair_id, label,
                                     "reverse_readback" if pending_fluctuation[0] else ""]
                                    + ([self._point_id] if self._station_pair else counts.tolist()))
                    handle.flush()
                    os.fsync(handle.fileno())
                    self._spectra_written += 1
                    pending_fluctuation[0] = False
                    self.spectrum.emit(wl, counts, label, mean)
                    fields.extend((before, after))
                    if after_error is not None:
                        pair_event("rejected", str(after_error))
                        raise RuntimeError(f"APS100 post-exposure verification failed; raw spectrum retained: {after_error}") from after_error
                    if not validate_pair_fields(fields, target, tolerance):
                        pair_event("rejected", "field drift")
                        raise RuntimeError("APS100 field drift invalidated point pair; raw spectra retained")
                    stability.observe(after, target, time.monotonic())
                pair_event("accepted")
                self._emit_progress(after)
            self._legs_completed += 1
            leg_start = float(leg_target)
        return pair_id

    def _configure_lightfield(self, p: dict) -> None:
        if p.get("paired_backend"):
            self._lf6_ctrl.validate_station_pair(p["paired_backend"], p["paired_recipes"])
            return
        if not self._local_winusb and self._lf6_ctrl.setup is None:
            return
        prepare = getattr(self._lf6_ctrl, "configure_for_acquisition", None)
        if callable(prepare):
            options = {"stop_event": self._stop} if self._local_winusb else {}
            try:
                prepare(center_nm=float(p["center_nm"]), exposure_ms=float(p["exposure_ms"]),
                        frames=int(p["frames"]), **options)
            except LocalWinUSBScanCancelled as exc:
                raise _MCDStopRequested(str(exc)) from exc
            self._emit_log("Spectrometer settings applied.")
            return
        raise RuntimeError("LF6 acquisition preparation surface is unavailable")

    def _apply_voltages(self, p: dict) -> dict:
        """Apply per-condition gates and optional bias; return applied-bias info."""
        info = {"applied_bias": False, "bias_skipped_reason": None, "readback": {}}
        if not p["apply_voltages"]:
            return info
        if self._smu_ctrl is None or not self._smu_ctrl.is_connected:
            raise RuntimeError("Sample voltages requested, but SMUs are not connected")
        device = self._smu_ctrl.device
        if device is None:
            raise RuntimeError("SMU device is unavailable")

        def _fmt(value) -> str:
            try:
                x = float(value)
                if math.isfinite(x):
                    return f"{x:.4g}"
            except (TypeError, ValueError):
                pass
            return "n/a"

        # 1) Pre-ramp voltage readback (mirrors the Dual Gate tab ramp flow):
        #    read the current voltages, then ramp to the set values.
        pre_vbg = pre_vtg = pre_vbias = None
        if hasattr(device, "read_current_gates"):
            try:
                pre_vbg, pre_vtg = device.read_current_gates()
            except Exception:
                pass
        if hasattr(device, "read_current_bias"):
            try:
                pre_vbias = device.read_current_bias()
            except Exception:
                pass
        self._emit_log(
            "Pre-ramp readback: "
            f"Vbg={_fmt(pre_vbg)} V, Vtg={_fmt(pre_vtg)} V"
            + (
                f", Vbias={_fmt(pre_vbias)} V"
                if pre_vbias is not None
                else ", Vbias=skipped"
            )
        )

        # 2) Stop-aware stepped ramp to the set voltages.
        device.set_gates(
            Vbg=p["vbg_v"],
            Vtg=p["vtg_v"],
            ramp_step=p["voltage_ramp_step_v"],
            delay_s=p["voltage_step_delay_s"],
            stop_cb=self._stop.is_set,
            stop_exc=_MCDStopRequested,
        )
        vbias = float(p.get("vbias_v", 0.0))
        from utils.bias_control import apply_bias_pair, resolve_bias2
        has_role = getattr(device, "role_is_available", None) or getattr(device, "has_role", None)
        service_has_bias = getattr(self._smu_ctrl, "has_vbias", None)
        master_available = has_role("Vbias") if callable(has_role) else (service_has_bias() if callable(service_has_bias) else True)
        master = vbias if master_available else None
        if p.get("bias2_mode", "off") == "off":
            if master is not None and callable(getattr(device, "set_bias", None)):
                device.set_bias(Vbias=master, ramp_step=p.get("voltage_vbias_step_v", p["voltage_ramp_step_v"]),
                                delay_s=p["voltage_step_delay_s"], stop_cb=self._stop.is_set, stop_exc=_MCDStopRequested)
        else:
            apply_bias_pair(device, vbias=master, settings=p,
                            ramp_step=min(p.get("voltage_vbias_step_v", p["voltage_ramp_step_v"]), getattr(cfg.ramp, "vbias2_step_V", p["voltage_ramp_step_v"])) if p.get("bias2_mode", "off") != "off" else p.get("voltage_vbias_step_v", p["voltage_ramp_step_v"]),
                            delay_s=p["voltage_step_delay_s"], stop_cb=self._stop.is_set,
                            stop_exc=_MCDStopRequested)
        info["applied_bias"] = master is not None
        if master is None: info["bias_skipped_reason"] = "no connected Vbias channel"
        info["bias2_target_v"] = resolve_bias2(p, master)
        read_bias2 = getattr(device, "read_current_bias2", None)
        if info["bias2_target_v"] is not None:
            if not callable(read_bias2): raise RuntimeError("Vbias2 readback unavailable")
            value = float(read_bias2(strict=True))
            if not math.isfinite(value): raise RuntimeError("Vbias2 readback is non-finite")
            info["readback"]["Vbias2_V"] = value
            read_current2 = getattr(device, "read_bias2_current", None)
            if not callable(read_current2): raise RuntimeError("Vbias2 current readback unavailable")
            current2 = float(read_current2(strict=True))
            if not math.isfinite(current2): raise RuntimeError("Vbias2 current readback is non-finite")
            info["readback"]["Ibias2_A"] = current2

        # 3) Settle before the field sweep, like the 2100 tab: the first
        #    condition waits the initial settle, later conditions the shorter
        #    settle. Both are stop-aware, then the resulting currents are
        #    read once (not during the sweep / acquisition).
        condition_index = int(p.get("condition_index", 1))
        first_ramp = condition_index <= 1
        settle_s = float(
            p.get("initial_voltage_settle_s", p.get("voltage_settle_s", 0.0))
            if first_ramp
            else p.get("voltage_settle_s", 0.0)
        )
        self._emit_log(
            "Gate settling after "
            f"{'first' if first_ramp else 'later'} gate ramp: {settle_s:g} s"
        )
        self._sleep_stop_aware(settle_s)
        from utils.bias_control import verify_setpoints
        verify_setpoints(device, {"Vbg": p["vbg_v"], "Vtg": p["vtg_v"], "Vbias": master,
                                  "Vbias2": info["bias2_target_v"]})
        info["gate_settle_s"] = settle_s
        info["gate_settle_phase"] = "first" if first_ramp else "later"
        readback: dict = dict(info["readback"])
        if hasattr(device, "read_currents"):
            try:
                ibg, itg, ib = device.read_currents()
            except Exception:
                ibg = itg = ib = None
            readback.update({
                "Ibg_A": ibg,
                "Itg_A": itg,
                "Ibias_A": ib,
            })
            self._emit_log(
                "Post-ramp current: "
                f"Ibg={_fmt(ibg)} A, Itg={_fmt(itg)} A, Ibias={_fmt(ib)} A"
            )
        info["readback"] = readback
        if self._metadata_run is not None:
            self._metadata_run.update_applied({"mcd1000_gates": readback})
        self._emit_log("Sample voltages applied.")
        return info

    def _sleep_stop_aware(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < deadline:
            self._check_stop()
            time.sleep(min(0.05, deadline - time.monotonic()))

    def _capture_at_field(self, spec, params, field, angle, label, **scalars):
        if self._station_pair:
            scalars.update(field_before_T=field, angle_deg=angle, polarization=label,
                           Vtg=params["vtg_v"], Vbg=params["vbg_v"], Vbias=params["vbias_v"])
            return _spectrum_1d(*self._acquire_spectrum(spec, pair_scalars=scalars))
        if self._axis_unit == "pixel":
            self._check_stop()
            axis, counts = self._acquire_spectrum(spec)
            return np.asarray(axis, dtype=float), np.asarray(counts, dtype=float)
        return _spectrum_1d(*self._acquire_spectrum(spec))

    def _acquire_spectrum(self, spec, *, pair_scalars=None):
        """Acquire one spectrum while publishing live APS100 field reads.

        After Stop, a paired capture gets _PAIR_STOP_TIMEOUT_S to drain.

        LightField acquisitions can take tens of seconds.  The worker runs the
        acquisition on a helper thread and periodically emits the current field
        so the 1000 tab's live readout keeps moving, mirroring the 2100 tab.
        """
        result = {}
        completed = threading.Event()

        def capture() -> None:
            try:
                acquisition_id = str(uuid.uuid4())
                result["acquisition_id"] = acquisition_id
                if self._station_pair:
                    try:
                        result["value"] = self._station_pair.capture(acquisition_id, self._stop, pair_scalars)
                    except InterruptedError as exc:
                        raise _MCDStopRequested(str(exc)) from exc
                    self._point_id = acquisition_id
                    return
                set_lightfield_context(
                    self._lf6_ctrl, output_file=self._csv_path,
                    spectrum_index=self._spectra_written + 1,
                    acquisition_id=acquisition_id,
                )
                result["value"] = spec.acquire()
            except BaseException as exc:
                result["error"] = exc
            finally:
                completed.set()

        threading.Thread(
            target=capture, name="MCDLightFieldCapture", daemon=True
        ).start()
        telemetry_s = max(0.0, float(self._p.get("field_telemetry_s", 2.0)))
        last_emit = float("-inf")
        pair_stop_deadline = None
        while not completed.wait(0.5):
            if self._stop.is_set():
                if self._local_winusb:
                    continue  # Keep the run locked until the local adapter drains.
                if self._station_pair:
                    # The paired controller drains both owners on cancellation,
                    # but a hung detector call must not hold the run (and the
                    # application close) open forever.
                    if pair_stop_deadline is None:
                        pair_stop_deadline = time.monotonic() + _PAIR_STOP_TIMEOUT_S
                    if time.monotonic() < pair_stop_deadline:
                        continue
                    raise _MCDStopRequested(
                        "MCD stop requested; the paired capture did not return within "
                        f"{_PAIR_STOP_TIMEOUT_S:g} s. Reconnect the detectors before the next run."
                    )
                abort = getattr(spec, "abort_acquisition", None)
                if callable(abort):
                    try:
                        abort()
                    except Exception:
                        pass
                if not completed.wait(5.0):
                    raise _MCDStopRequested(
                        "MCD stop requested during LightField acquisition"
                    )
                raise _MCDStopRequested(
                    "MCD stop requested during LightField acquisition"
                )
            now = time.monotonic()
            if now - last_emit >= telemetry_s:
                last_emit = now
                try:
                    field = float(self._magnet_ctrl.adapter.get_field_t())
                except Exception:
                    continue
                if math.isfinite(field):
                    self._emit_progress(field)
        if "error" in result:
            if isinstance(result["error"], LocalWinUSBScanCancelled):
                raise _MCDStopRequested(str(result["error"])) from result["error"]
            raise result["error"]
        value = result.get("value")
        if value is None:
            raise RuntimeError("LightField acquisition returned no spectrum")
        if self._metadata_run is not None:
            observed = {"spectrum_index": int(self._spectra_written + 1),
                        "acquisition_id": result.get("acquisition_id")}
            try:
                observed["field_t"] = float(self._magnet_ctrl.adapter.get_field_t())
            except Exception:
                observed["field_t"] = None
            # ``self._p`` is the first condition's parameter dictionary and is
            # not replaced while a multi-condition worker is running.  Use
            # the active worker condition for both the metadata link and the
            # emitted observation.
            active_condition = int(self._condition_index)
            self._metadata_run.record_observation(
                observed, condition_id=f"condition-{active_condition}",
                acquisition_id=str(observed.get("acquisition_id")) if observed.get("acquisition_id") else None)
        return value

    def _emit_progress(self, field_t: float) -> None:
        if not self._leg_active:
            # Repositioning to the start field is not a measurement leg;
            # hold progress at the number of completed legs instead of
            # letting the field change drive the bar backwards.
            fraction = self._legs_completed / self._total_legs
        elif self._total_legs <= 1:
            start = self._p["start_t"]
            stop = self._p["stop_t"]
            fraction = (field_t - start) / (stop - start)
        else:
            span = self._leg_target_t - self._leg_start_t
            within = (
                (field_t - self._leg_start_t) / span
                if abs(span) > 1e-12
                else 0.0
            )
            within = min(1.0, max(0.0, within))
            fraction = (self._legs_completed + within) / self._total_legs
        self.progress.emit(
            field_t,
            min(100.0, max(0.0, fraction * 100.0)),
            self._condition_index,
            self._condition_count,
        )

    def _create_output_paths(self, p: dict) -> tuple[Path, Path, Path]:
        sample = _safe_name(p["sample_id"])
        subfolder = _safe_name(p.get("subfolder", "mcd"))
        out_dir = Path(p["base_output_dir"]) / sample / subfolder
        base_stem = build_mcd_filename_base(p)
        stem = make_unique_stem(out_dir, base_stem)
        suffix = 1
        while any(
            (out_dir / f"{stem}{extension}").exists()
            for extension in (".csv", ".meta.json")
        ):
            stem = f"{base_stem}_{suffix:03d}"
            suffix += 1
        return (
            out_dir / f"{stem}.csv",
            out_dir / f"{stem}.meta.json",
        )

    def _write_metadata(self) -> None:
        if self._metadata_path is not None:
            payload = self._metadata
            if self._metadata_run is not None:
                key = self._metadata_path.name
                payload = self._metadata_run.record_compatibility_state(key, self._metadata)
                if payload is None:
                    raise RuntimeError("shared compatibility metadata could not be recorded")
            temporary = self._metadata_path.with_name(
                self._metadata_path.name + ".tmp"
            )
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._metadata_path)

    def _set_metadata_status(self, status: str, *, error: Optional[str] = None) -> None:
        if not self._metadata:
            return
        if self._metadata.get("status") != "running":
            return
        self._metadata["status"] = str(status)
        self._metadata["ended_utc"] = _utc_now()
        self._metadata["spectra_written"] = self._spectra_written
        if error:
            self._metadata["error"] = str(error)
        try:
            self._write_metadata()
        except Exception:
            return
        if self._metadata_run is not None:
            try:
                self._metadata_run.record_event(
                    "condition_failed" if str(status).lower() == "failed" else "condition_stopped",
                    condition_id=f"condition-{int(self._metadata.get('condition_index', 1))}",
                    output={"file": self._csv_path.name} if self._csv_path else None,
                    condition_detail=condition_metadata_summary(self._metadata, self._metadata_path.name),
                )
            except Exception:
                pass

    @staticmethod
    def _snapshot_dict(snapshot) -> dict:
        result = asdict(snapshot)
        result["status"] = asdict(snapshot.status)
        return result

class MCDPanel(QWidget):
    run_state_changed = Signal(bool)

    def __init__(self, magnet_ctrl, lf6_ctrl, rotation_ctrl, smu_ctrl, parent=None):
        super().__init__(parent)
        self._magnet = magnet_ctrl
        self._lf6 = lf6_ctrl
        self._rotation = rotation_ctrl
        self._smu = smu_ctrl
        self._thread: Optional[QThread] = None
        self._worker: Optional[_ContinuousMCDWorker] = None
        self._externally_busy = False
        self._safe_magnet_operation_active = False
        self._safe_move_incomplete = ""
        self._last_snapshot = None
        self._updating_table = False
        self._filename_gate_context = None
        self._syncing_gate_ratio = False
        self._voltage_limit = abs(float(cfg.smu.volt_compliance_V))
        self._build_ui()
        self._wire_signals()
        self._local_exposure = ExposureEditor(self._exposure, self._lf6)
        self._local_exposure.adjusted.connect(self._update_coordinates_and_filename)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(self._splitter, 1)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setMinimumWidth(560)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setSpacing(6)
        self._scroll.setWidget(controls)
        self._splitter.addWidget(mcd_settings_pane(self, self._scroll))

        # APS100 connection and always-available pause.
        connection = QGroupBox("APS100 — attoDRY1000")
        conn_form = QFormLayout(connection)
        conn_form.setContentsMargins(8, 6, 8, 6)
        conn_form.setVerticalSpacing(4)
        conn_form.setHorizontalSpacing(8)
        connection.setToolTip(
            "Magnet power supply (Attocube APS100) connection, live status, "
            "and the always-available pause button."
        )
        self._resource = QLineEdit(cfg.magnet.visa_resource)
        self._resource.setToolTip(
            "VISA/serial address of the APS100 (e.g. ASRL5::INSTR) - "
            "where the magnet controller is connected."
        )
        self._mock = QCheckBox("Use mock APS100")
        self._mock.setToolTip(
            "Talk to a simulated APS100 instead of real hardware. "
            "Useful for testing the UI safely without an instrument."
        )
        resource_owner = QWidget()
        resource_owner.setProperty("quickSectionBoundary", True)
        resource_form = QFormLayout(resource_owner)
        resource_form.setContentsMargins(0, 0, 0, 0)
        self._resource.setProperty("quickLabelAbove", True)
        resource_form.addRow("VISA resource", self._resource)
        resource_form.addRow(self._mock)
        conn_form.addRow(resource_owner)
        conn_buttons = QGridLayout()
        conn_buttons.setHorizontalSpacing(6)
        conn_buttons.setVerticalSpacing(4)
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setToolTip(
            "Open the link and identify the APS100. Does not change its "
            "operating mode - use Take Remote to take control."
        )
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setToolTip(
            "Close the link. Returns the APS100 to local/front-panel mode "
            "if it was in remote mode."
        )
        self._remote_btn = QPushButton("Take Remote")
        self._remote_btn.setToolTip(
            "Hand control from the front panel to the computer (sends REMOTE). "
            "Required before ramping, sweeping, or heater transitions."
        )
        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.setToolTip(
            "Re-read field, heater, sweep state, and faults from the APS100."
        )
        for column, button in enumerate(
            (self._connect_btn, self._disconnect_btn, self._remote_btn)
        ):
            conn_buttons.addWidget(button, 0, column)
            conn_buttons.setColumnStretch(column, 1)
        conn_buttons.addWidget(self._refresh_btn, 1, 0)
        self._identity = QLabel("Disconnected")
        set_style_role(self._identity, 'text', tone='muted')
        self._identity.setToolTip("Device name reported by the APS100 (*IDN?).")
        self._field = QLabel("—")
        self._field.setToolTip(
            "APS100 IMAG value. With the heater ON it tracks output current; with "
            "the heater OFF it is the APS100 stored persistent field, not an "
            "independent magnet-current measurement."
        )
        self._output = QLabel("—")
        self._output.setToolTip(
            "Field from the power-supply leads, with the drive current in amperes."
        )
        self._heater = QLabel("—")
        self._heater.setToolTip(
            "Persistent heater ON = driven mode; OFF = persistent mode."
        )
        self._sweep = QLabel("—")
        self._sweep.setToolTip("APS100 sweep state (e.g. paused, sweeping).")
        self._fault = QLabel("—")
        self._fault.setToolTip(
            "Active faults: quench, power-module failure, or front-panel menu lock."
        )
        self._pause_btn = QPushButton("PAUSE MAGNET")
        self._pause_btn.setToolTip(
            "Immediately pause the sweep / hold the field. Also stops an active MCD run."
        )
        set_style_role(self._pause_btn, 'dangerAction')
        conn_buttons.addWidget(self._pause_btn, 1, 1, 1, 2)
        conn_form.addRow(mcd_control_actions("McdConnectActions",
            (self._connect_btn, self._disconnect_btn, self._remote_btn, self._refresh_btn)))

        def caption(text: str) -> QLabel:
            label = QLabel(text)
            set_style_role(label, 'text', tone='secondary')
            return label

        self._field_caption = caption("Magnet field")
        self._field_caption.setToolTip(self._field.toolTip())
        conn_form.addRow(mcd_readouts("McdConnectionReadouts", (
            ("Connection", self._identity), (self._field_caption, self._field),
            ("Lead/output", self._output), ("Heater / mode", self._heater),
            ("Sweep", self._sweep), ("Faults", self._fault),
        )))
        self._advanced_toggle = QToolButton()
        self._advanced_toggle.setCheckable(True)
        self._advanced_toggle.setText("Manual field control · advanced")
        self._advanced_toggle.setProperty("quickDisclosure", True)
        self._advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self._advanced_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self._advanced_toggle.setToolTip(
            "Expand or collapse the driven/persistent magnet mode "
            "transition controls."
        )
        self._transition_widget = QWidget()
        self._transition_widget.setProperty("quickSectionBoundary", True)
        transition_form = QFormLayout(self._transition_widget)
        transition_form.setContentsMargins(8, 6, 8, 6)
        transition_form.setVerticalSpacing(3)
        transition_form.setHorizontalSpacing(8)
        self._driven_btn = QPushButton("Enter Driven Mode")
        self._driven_btn.setToolTip(
            "Match the lead current to the magnet current, switch the persistent "
            "heater ON, and wait for warm-up. Required before sweeping the field."
        )
        self._persistent_btn = QPushButton("Enter Persistent Mode")
        self._persistent_btn.setToolTip(
            "Pause, switch the heater OFF, and wait for cooling so current is "
            "trapped in the superconducting coil."
        )
        self._zero_leads = QCheckBox("Zero leads after cooling (persistent)")
        self._zero_leads.setToolTip(
            "Only used when entering persistent mode: after the heater cools "
            "and the field is trapped in the magnet, ramp the power-supply "
            "leads to 0 A. Leave unchecked to keep the matched lead current "
            "for a quick return to driven mode."
        )
        self._zero_leads.setChecked(True)
        self._transition_status = QLabel("Idle")
        self._transition_status.setToolTip(
            "Live progress of the heater warm-up / cool-down transition."
        )
        transition_form.addRow(mcd_control_actions("McdModeActions",
            (self._driven_btn, self._persistent_btn)))
        transition_form.addRow(mcd_control_actions("McdZeroLeadsOption", (self._zero_leads,)))
        transition_form.addRow(mcd_readouts("McdTransitionStatus", (("Transition", self._transition_status),)))

        safe_group = QGroupBox("Safe Magnet Control")
        safe_group.setProperty("quickSectionBoundary", True)
        safe_group.setToolTip(
            "Atomically match persistent current when needed, enter Driven mode, "
            "move to the requested field, and finish in the selected safe mode."
        )
        safe_form = QVBoxLayout(safe_group)
        safe_form.setContentsMargins(8, 6, 8, 6)
        safe_form.setSpacing(10)
        self._safe_target = self._double_spin(
            -APS100FieldLimits.from_config(cfg.magnet).manual_limit("persistent"),
            APS100FieldLimits.from_config(cfg.magnet).manual_limit("persistent"),
            0.0,
            4,
            " T",
        )
        self._safe_target.setToolTip(
            "Requested final magnet field. The limit follows the selected final mode. "
            "A move ending Persistent may use a temporary driven ramp above the "
            "continuous driven limit."
        )
        self._safe_rate = QLabel("Stored APS100 RATE 0–4 · connect to read")
        self._safe_rate.setWordWrap(True)
        self._safe_rate.setToolTip(
            "Field ramps use stored RATE 0–4. Cooled, heater-off lead matching and "
            "zeroing start SLOW, then may use stored RATE 5 after zero magnet voltage "
            "is verified during lead movement. No rate-table values are changed."
        )
        self._safe_rates_refresh_btn = QPushButton("Refresh stored rates")
        self._safe_rates_refresh_btn.setToolTip(
            "Read RANGE 0–4, RATE 0–5 (including Fast), and VLIM without changing them."
        )
        vmag_limit = cfg.magnet.persistent_zero_max_magnet_voltage_v
        self._safe_vmag_limit = QLabel(
            f"±{float(vmag_limit):g} V"
            if vmag_limit is not None
            else "NOT COMMISSIONED — persistent lead zeroing is blocked"
        )
        self._safe_vmag_limit.setWordWrap(True)
        self._safe_vmag_limit.setToolTip(
            "Fail-closed VMAG limit used while SWEEP ZERO removes lead current "
            "after the persistent switch has cooled. Configure it from the magnet SOP."
        )
        self._safe_final_mode = QComboBox()
        self._safe_final_mode.addItem("Persistent — heater OFF", "persistent")
        self._safe_final_mode.addItem("Driven — heater ON", "driven")
        self._safe_final_mode.setToolTip(
            "Persistent traps the target field and can zero the leads. Driven "
            "keeps the heater ON and is required for field-sweep MCD."
        )
        self._safe_limit = QLabel()
        self._safe_limit.setWordWrap(True)
        self._safe_final_mode.currentIndexChanged.connect(self._update_safe_target_limit)
        self._update_safe_target_limit()
        self._safe_settle = self._double_spin(0.0, 300.0, 2.0, 1, " s")
        self._safe_settle.setToolTip(
            "Time the magnet field must remain within tolerance after the ramp "
            "before a persistent-mode transition may begin."
        )
        self._safe_move_btn = QPushButton("Execute Safe Move")
        self._safe_move_btn.setToolTip(
            "Run the complete guarded sequence from the current state to the "
            "target field and selected final mode."
        )
        self._safe_zero_btn = QPushButton("Safely Return to 0 T")
        self._safe_zero_btn.setToolTip(
            "From Persistent mode, first match the leads and warm the heater; "
            "then ramp the driven magnet to zero and finish Persistent at 0 T."
        )
        self._safe_state = QLabel("Idle — no safe move running")
        self._safe_state.setWordWrap(True)
        self._safe_state.setToolTip(
            "Current step or verified result of the high-level safe magnet operation."
        )
        safe_actions = QHBoxLayout()
        safe_actions.addWidget(self._safe_move_btn)
        safe_actions.addWidget(self._safe_zero_btn)
        safe_form.addWidget(mcd_control_fields("McdSafeTarget", (
            ("Target field", self._safe_target), ("Stable for", self._safe_settle))))
        safe_form.addWidget(mcd_control_fields("McdSafeFinalMode", (("Final mode", self._safe_final_mode),)))
        safe_form.addWidget(mcd_readouts("McdSafeLimits", (
            ("Field limits", self._safe_limit), ("Lead-zero voltage limit", self._safe_vmag_limit))))
        safe_form.addWidget(mcd_readouts("McdStoredRampRates", (("Stored ramp rates", self._safe_rate),)))
        safe_form.addWidget(mcd_control_actions("McdRefreshRates", (self._safe_rates_refresh_btn,)))
        safe_form.addWidget(mcd_control_actions("McdSafeMoveActions", (self._safe_move_btn, self._safe_zero_btn)))
        safe_form.addWidget(mcd_readouts("McdSafeMoveStatus", (("Operation", self._safe_state),)))
        transition_form.addRow(safe_group)
        self._transition_widget.setVisible(False)
        conn_form.addRow(self._advanced_toggle)
        conn_form.addRow(self._transition_widget)
        controls_layout.addWidget(connection)

        workflow = QGroupBox("APS100 MCD")
        workflow.setToolTip(
            "Continuous two-angle MCD 1000 workflow using the APS100 Z magnet."
        )
        workflow_layout = QVBoxLayout(workflow)
        workflow_layout.setContentsMargins(8, 8, 8, 8)
        workflow_layout.setSpacing(6)
        controls_layout.addWidget(workflow)

        magnet_group = QGroupBox("Field Sweep")
        magnet_group.setToolTip(
            "Field range for the continuous two-angle MCD measurement. The "
            "APS100 sweeps between these fields while spectra are acquired."
        )
        magnet_form = QFormLayout(magnet_group)
        magnet_form.setContentsMargins(8, 6, 8, 6)
        magnet_form.setVerticalSpacing(3)
        magnet_form.setHorizontalSpacing(8)
        self._start_t = self._double_spin(-_mcd_field_limit(), _mcd_field_limit(), cfg.mcd.start_field_t, 4, " T")
        self._start_t.setToolTip(
            "Field where the MCD run begins. The app moves here first and settles."
        )
        self._stop_t = self._double_spin(-_mcd_field_limit(), _mcd_field_limit(), cfg.mcd.stop_field_t, 4, " T")
        self._stop_t.setToolTip("End target of the continuous sweep.")
        self._start_settle = self._double_spin(0.0, 120.0, 3.0, 1, " s")
        self._start_settle.setToolTip(
            "Extra wait after reaching the start field before the first spectrum."
        )
        self._sweep_rate_label = QLabel(
            "Normal range-dependent rates (RATE 0–4)"
        )
        self._sweep_rate_label.setWordWrap(True)
        self._sweep_rate_label.setToolTip(
            "The APS100 automatically selects the stored RATE 0–4 value for "
            "the present output-current range. RATE 5 FAST mode is not used."
        )
        self._sweep_mode = QComboBox()
        self._sweep_mode.addItem("One-way", "one_way")
        self._sweep_mode.addItem("Round trip", "round_trip")
        self._sweep_mode.setCurrentIndex(
            1 if str(cfg.mcd.sweep_mode).strip().lower() == "round_trip" else 0
        )
        self._sweep_mode.setToolTip(
            "One-way: single sweep from the start field to the stop field. "
            "Round trip: sweep start -> stop, then reverse back to start once."
        )
        self._acquisition_mode = QComboBox()
        self._acquisition_mode.addItem("Continuous", "continuous")
        self._acquisition_mode.addItem("Point-paired A/B", "point_pairing")
        self._point_step_mt = self._double_spin(0.001, 3000.0, 50.0, 3, " mT")
        self._point_tolerance_mt = self._double_spin(0.001, 3000.0, 10.0, 3, " mT")
        self._point_hold_s = self._double_spin(0.0, 3600.0, 1.0, 2, " s")
        self._point_hold_s.setToolTip("Engineering default; not a manufacturer specification.")
        self.alternate_ab_order = add_mcd_field_settings(magnet_form, self._start_t, self._stop_t,
            self._acquisition_mode, self._point_step_mt, self._point_tolerance_mt, self._point_hold_s)
        magnet_form.addRow(mcd_control_fields("McdSweepOptions", (
            ("Sweep mode", self._sweep_mode), ("Start settle", self._start_settle))))
        magnet_form.addRow(mcd_readouts("McdSweepRate", (("Sweep rate", self._sweep_rate_label),)))

        rotation_group = QGroupBox("Rotation")
        rotation_group.setToolTip(
            "Sample rotation settings used at every measurement point."
        )
        rotation_form = QFormLayout(rotation_group)
        rotation_form.setContentsMargins(8, 6, 8, 6)
        rotation_form.setVerticalSpacing(3)
        rotation_form.setHorizontalSpacing(8)
        self._rotator = QComboBox()
        self._rotator.setToolTip(
            "Which rotation motor (rot1/rot2) rotates the sample."
        )
        self._rotator.addItems(["rot1", "rot2"])
        self._rotator.setCurrentText(cfg.mcd.rotator)
        self._angle_a = self._double_spin(-360.0, 360.0, cfg.mcd.angle_a_deg, 3, "°")
        self._angle_a.setToolTip(
            "Sample angle for spectrum A, taken once per sweep cycle."
        )
        self._angle_b = self._double_spin(-360.0, 360.0, cfg.mcd.angle_b_deg, 3, "°")
        self._angle_b.setToolTip(
            "Sample angle for spectrum B, taken once per sweep cycle."
        )
        self._rotation_settle = self._double_spin(0.0, 30.0, cfg.mcd.rotation_settle_s, 2, " s")
        self._rotation_settle.setToolTip(
            "Wait after the rotator reaches an angle before acquiring."
        )
        rotation_form.addRow(mcd_control_fields("McdRotationMotor", (
            ("Rotator", self._rotator), ("Rotation settle", self._rotation_settle))))
        rotation_form.addRow(mcd_control_fields("McdRotationAngles", (
            ("Angle A", self._angle_a), ("Angle B", self._angle_b))))

        lightfield_group = QGroupBox("LightField")
        lightfield_group.setToolTip(
            "Spectrometer settings used for every A/B spectrum pair."
        )
        lightfield_form = QFormLayout(lightfield_group)
        lightfield_form.setContentsMargins(8, 6, 8, 6)
        lightfield_form.setVerticalSpacing(3)
        lightfield_form.setHorizontalSpacing(8)
        self._exposure = self._double_spin(1.0, 600_000.0, cfg.lf6.exposure_ms, 1, " ms")
        self._exposure.setToolTip(
            "Spectrometer exposure time in ms per spectrum."
        )
        self._center = self._double_spin(1.0, 3000.0, cfg.lf6.center_nm, 2, " nm")
        self._center.setToolTip("Spectrometer center wavelength in nm.")
        follow_actual_center(self._lf6, self._center)
        self._frames = QSpinBox()
        self._frames.setToolTip(
            "LightField frames/accumulations averaged into each spectrum."
        )
        self._frames.setRange(1, 1000)
        self._frames.setValue(cfg.lf6.accumulations)
        self._compact(self._center, 100, 140)
        self._compact(self._exposure, 100, 140)
        self._compact(self._frames, 80, 100)
        self._single_detector_recipe = mcd_control_fields("McdSingleDetectorRecipe", (
            ("Center", self._center), ("Exposure", self._exposure), ("Frames / accums", self._frames)))
        self._pair_controls = StationPairControls(responsive_recipes=True)
        lightfield_form.addRow(self._pair_controls)
        lightfield_form.addRow(self._single_detector_recipe)
        self._pair_controls.bind_controller(self._lf6)
        self._pair_controls.backend_changed.connect(self._on_detector_mode_changed)
        self.run_state_changed.connect(lambda running: self._pair_controls.set_editing_enabled(not running))

        voltages = QGroupBox("Gate / SMU")
        voltages.setToolTip(
            "Gate and bias voltages are always ramped through the SMUs before "
            "each condition sweep. Ramping follows the Dual Gate tab settings "
            "(step, delay, settle)."
        )
        voltage_form = QFormLayout(voltages)
        voltage_form.setContentsMargins(8, 6, 8, 6)
        voltage_form.setVerticalSpacing(3)
        voltage_form.setHorizontalSpacing(8)
        self.gate_vtg_factor = self._double_spin(
            -100.0, 100.0, cfg.mcd.gate_vtg_factor, 6, ""
        )
        self.gate_vtg_factor.setToolTip(
            "Factor a in the relation a×Vtg = b×Vbg."
        )
        self.gate_vbg_factor = self._double_spin(
            -100.0, 100.0, cfg.mcd.gate_vbg_factor, 6, ""
        )
        self.gate_vbg_factor.setToolTip(
            "Factor b in the relation a×Vtg = b×Vbg. The canonical ratio "
            "r = b/a is used to derive Doping and E-field."
        )
        self._compact(self.gate_vtg_factor, 80, 110)
        self._compact(self.gate_vbg_factor, 80, 110)
        if (
            abs(float(cfg.mcd.gate_vtg_factor) - 1.0) <= 1e-12
            and abs(float(cfg.mcd.gate_vbg_factor) - 1.0) <= 1e-12
            and abs(float(cfg.mcd.gate_ratio) - 1.0) > 1e-12
        ):
            self.gate_vbg_factor.setValue(float(cfg.mcd.gate_ratio))
        self.gate_ratio_value = QLabel()
        self.gate_ratio_value.setToolTip(
            "Canonical gate ratio r = b/a used for Doping/E-field derivation."
        )
        self._gate_ratio = self._double_spin(
            -1000.0, 1000.0, cfg.mcd.gate_ratio, 4, ""
        )
        self._gate_ratio.setToolTip(
            "Ratio defining the derived coordinates: "
            "Doping = Vtg + r*Vbg and E-field = Vtg - r*Vbg. "
            "Must be non-zero to enter Doping/E-field directly; "
            "otherwise they are computed from Vtg/Vbg."
        )
        try:
            ratio = gate_ratio_from_factors(
                self.gate_vtg_factor.value(), self.gate_vbg_factor.value()
            )
        except ValueError:
            ratio = float(cfg.mcd.gate_ratio)
        self.gate_ratio_value.setText(f"r = {ratio:.6g}")
        self._gate_ratio.setValue(ratio)
        self._initial_voltage_settle = self._double_spin(
            0.0, 3600.0, cfg.mcd.initial_voltage_settle_s, 3, " s"
        )
        self._voltage_settle = self._double_spin(
            0.0, 3600.0, cfg.mcd.voltage_settle_s, 3, " s"
        )
        self._initial_voltage_settle.setSingleStep(0.5)
        self._voltage_settle.setSingleStep(0.1)
        self._compact(self._initial_voltage_settle, 88, 110)
        self._compact(self._voltage_settle, 88, 110)
        self._initial_voltage_settle.setToolTip(
            "Cancelable wait after ramping to the first gate condition, "
            "before the field sweep."
        )
        self._voltage_settle.setToolTip(
            "Cancelable wait after ramping to each later gate condition, "
            "before its field sweep."
        )
        entry_group = QGroupBox("New gate rows")
        self._gate_entry_mode = QComboBox()
        self._gate_entry_mode.addItem("Direct Vtg / Vbg", MODE_DIRECT)
        self._gate_entry_mode.addItem("Doping / E-field", MODE_DOPING_EFIELD)
        self._gate_entry_mode.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        self._gate_entry_mode.setMaximumWidth(150)
        self._gate_entry_a_label = QLabel()
        self._gate_entry_b_label = QLabel()
        self._gate_entry_a = QLineEdit("0")
        self._gate_entry_b = QLineEdit("0")
        for editor in (self._gate_entry_a, self._gate_entry_b):
            editor.setToolTip("Enter a scalar, comma-separated values, legacy start:step:stop, or (start,stop,step); a short preview is shown below.")
            editor.setMaximumWidth(130)
            editor.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
            )
        self._gate_entry_vbias = self._double_spin(-1000, 1000, 0.0, 4, " V")
        self._gate_entry_vbias.setMaximumWidth(110)
        self._gate_entry_expansion_label = QLabel("Combine")
        self._gate_entry_expansion = QComboBox()
        self._gate_entry_expansion.addItem("Match by position", "paired")
        self._gate_entry_expansion.addItem("Every combination", "grid")
        self._gate_entry_expansion.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        self._gate_entry_expansion.setMaximumWidth(120)
        self._gate_entry_add = QPushButton("Add 1 row")
        set_style_role(self._gate_entry_add, 'text', strong=True)
        self._gate_entry_add.setMaximumWidth(130)
        self._gate_entry_status = QLabel()
        self._gate_entry_status.setWordWrap(True)
        self._gate_entry_status.setMaximumWidth(420)
        self._gate_entry_rows: list = []
        populate_mcd_gate_entry(entry_group, self._gate_entry_mode,
                                self._gate_entry_a_label, self._gate_entry_a,
                                self._gate_entry_b_label, self._gate_entry_b,
                                self._gate_entry_vbias, self._gate_entry_expansion_label,
                                self._gate_entry_expansion, self._gate_entry_add,
                                self._gate_entry_status)
        from ui.bias_controls import Bias2Control
        self._bias2_entry = Bias2Control()
        self._bias2_entry.refresh_visibility(bool(getattr(cfg.smu, "vbias2_resource", "")))
        entry_group.layout().addWidget(self._bias2_entry)
        self._bias2_entry.changed.connect(self._update_gate_entry)
        self._bias2_values = QLineEdit()
        self._bias2_values.setPlaceholderText("Vbias2 list / range (optional)")
        self._bias2_values.setToolTip("Independent Vbias2 values cross with gate conditions")
        entry_group.layout().addWidget(self._bias2_values)
        self._bias2_values.setVisible(False)
        self._bias2_entry.changed.connect(lambda: self._bias2_values.setVisible(self._bias2_entry.settings()["bias2_mode"] == "independent"))
        self._bias2_values.textChanged.connect(self._update_gate_entry)
        for signal_name in ("connected", "disconnected"):
            signal = getattr(self._smu, signal_name, None)
            if hasattr(signal, "connect"):
                signal.connect(lambda *_: self._refresh_bias2_visibility())
        self._gate_entry_add.setToolTip(
            "Append the entered rows to the condition table. "
            "Direct mode uses Vtg/Vbg; Doping/E-field mode back-computes "
            "Vtg/Vbg from the gate ratio."
        )
        self._condition_table = QTableWidget(1, 7)
        self._condition_table.setProperty("quickMcdGateTable", True)
        self._condition_table.setHorizontalHeaderLabels(
            ["Use", "Vtg", "Vbg", "Vbias", "Doping", "E-field", "Vbias2"]
        )
        self._condition_table.setColumnHidden(6, not bool(getattr(cfg.smu, "vbias2_resource", "")))
        self._condition_table.setMinimumWidth(0)
        self._condition_table.verticalHeader().setVisible(False)
        fit_table_columns(self._condition_table, (40, 90, 90, 90, 90, 90))
        self._condition_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._condition_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._condition_table.setToolTip(
            "One row per voltage condition; the MCD sweep runs once per enabled row. "
            "Edit Vtg/Vbg to update Doping/E-field, or edit Doping/E-field to "
            "back-compute Vtg/Vbg (requires non-zero r). Vbias is skipped "
            "automatically when no Vbias channel is connected."
        )
        self._add_condition_btn = QPushButton("Add row")
        self._add_condition_btn.setToolTip(
            "Append a new voltage condition row."
        )
        self._remove_condition_btn = QPushButton("Remove row")
        self._remove_condition_btn.setToolTip(
            "Remove the selected voltage condition row."
        )
        condition_buttons = QHBoxLayout()
        condition_buttons.setSpacing(6)
        condition_buttons.addWidget(self._add_condition_btn)
        condition_buttons.addWidget(self._remove_condition_btn)
        add_mcd_gate_settings(
            voltage_form, self.gate_vtg_factor, self.gate_vbg_factor, self.gate_ratio_value,
            self._initial_voltage_settle, self._voltage_settle,
        )
        entry_row = QHBoxLayout()
        entry_row.addWidget(entry_group)
        entry_row.addStretch(1)
        voltage_form.addRow(entry_row)
        self._gate_table_hint = QLabel("Gate conditions · edit values directly; Enter or Tab to apply.")
        self._gate_table_hint.setWordWrap(True)
        self._gate_table_hint.setProperty("quickSectionBoundary", True)
        set_style_role(self._gate_table_hint, 'text', tone='secondary')
        voltage_form.addRow(self._gate_table_hint)
        voltage_form.addRow(self._condition_table)
        voltage_form.addRow(condition_buttons)
        self._seed_condition_table(cfg.mcd.conditions or [])
        self._update_condition_editable()

        self._row_a = QHBoxLayout()
        self._row_a.setContentsMargins(0, 0, 0, 0)
        self._row_a.setSpacing(6)
        self._row_a.addWidget(magnet_group, 1)
        self._row_a.addWidget(rotation_group, 1)
        row_a_widget = QWidget()
        row_a_widget.setLayout(self._row_a)
        workflow_layout.addWidget(row_a_widget)

        workflow_layout.addWidget(voltages)

        sample_group = QGroupBox("Sample / Device")
        sample_group.setToolTip(
            "Sample identity and point/location for the MCD 1000 run."
        )
        sample_form = QFormLayout(sample_group)
        sample_form.setContentsMargins(8, 6, 8, 6)
        sample_form.setVerticalSpacing(3)
        sample_form.setHorizontalSpacing(8)
        self._sample_id = QLineEdit(cfg.mcd.sample_id)
        self._sample_id.setToolTip(
            "Sample ID (required) - embedded in every filename and folder path."
        )
        self._sample_id.setPlaceholderText("Sample ID (required)")
        self._point = QLineEdit(cfg.mcd.point)
        self._point.setToolTip(
            "Measurement location (e.g. p1, center, edge) - embedded in filenames."
        )
        self._point.setPlaceholderText("p1, center, edge")
        self._compact(self._sample_id, 150, 300)
        self._compact(self._point, 80, 160)
        self._condition = QLineEdit(cfg.mcd.condition_label)
        self._condition.setToolTip(
            "Optional experiment condition label included in filenames."
        )
        self._condition.setPlaceholderText("Optional condition")
        self._temperature = QLineEdit(cfg.mcd.temperature)
        self._temperature.setToolTip(
            "Temperature token used in filenames, e.g. 6 or 1.8. "
            "Metadata only — the APS100 does not control sample temperature."
        )
        self._compact(self._temperature, 80, 160)
        self._mode = QComboBox()
        self._mode.setToolTip(
            "Measurement mode token (Ref or PL) used in filenames."
        )
        self._mode.addItems(["Ref", "PL"])
        self._mode.setCurrentText(cfg.mcd.measurement_mode or "Ref")
        self._laser = QLineEdit(cfg.mcd.laser_nm)
        self._laser.setToolTip(
            "Excitation laser wavelength in nm - recorded in filenames."
        )
        self._laser.setPlaceholderText("Laser nm")
        self._power = QLineEdit(cfg.mcd.power_uw)
        self._power.setToolTip(
            "Sample power in µW, used directly in filenames."
        )
        self._power.setPlaceholderText("Sample power µW")
        self._power_coefficient = self._double_spin(
            -1_000_000.0, 1_000_000.0, cfg.mcd.power_coefficient, 6, ""
        )
        self._power_coefficient.setMinimumWidth(140)
        self._power_coefficient.setToolTip(
            "Legacy filename coefficient; no longer applied."
        )
        sample_form.addRow(mcd_control_fields("McdSampleIdentity", (
            ("Sample ID", self._sample_id), ("Point / Location", self._point),
            ("Temperature · metadata", self._temperature))))

        self._metadata_toggle = QToolButton()
        self._metadata_toggle.setCheckable(True)
        self._metadata_toggle.setText("Filename metadata · optional")
        self._metadata_toggle.setProperty("quickDisclosure", True)
        self._metadata_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self._metadata_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self._metadata_toggle.setToolTip(
            "Show optional condition, Ref/PL, laser, power, and filename-token settings. "
            "All values are saved in the per-run JSON metadata."
        )
        self._metadata_widget = QWidget()
        self._metadata_widget.setProperty("quickSectionBoundary", True)
        metadata_form = QFormLayout(self._metadata_widget)
        metadata_form.setContentsMargins(8, 2, 0, 2)
        metadata_form.setVerticalSpacing(3)
        metadata_form.addRow("Condition", self._condition)
        optical_tokens = CompactRow([
            ("Mode", self._mode), ("Laser (nm)", self._laser), ("Power (µW)", self._power),
        ], labels_above=True)
        self._power_coefficient.setParent(self)
        self._power_coefficient.hide()
        metadata_form.addRow(optical_tokens)
        self._metadata_widget.setVisible(False)
        sample_form.addRow(self._metadata_toggle)
        sample_form.addRow(self._metadata_widget)

        workflow_layout.insertWidget(0, sample_group)
        workflow_layout.insertWidget(2, lightfield_group)

        filename_group = QGroupBox("Filename")
        filename_group.setToolTip(
            "Filename fields and live output-path preview for MCD 1000 data."
        )
        filename_form = QFormLayout(filename_group)
        filename_form.setContentsMargins(8, 6, 8, 6)
        filename_form.setVerticalSpacing(3)
        filename_form.setHorizontalSpacing(8)

        filename_part_tips = {
            "temp_mode": "Include temperature and mode (Ref/PL) tokens in filenames.",
            "laser_power": "Include laser wavelength and power tokens in filenames.",
            "center": "Include the center wavelength token in filenames.",
            "exposure": "Include the exposure time token in filenames.",
            "condition": "Include the condition label token in filenames.",
        }
        self._filename_part_checks = {}
        part_widgets = []
        for key, label in (
            ("temp_mode", "Temp+mode"),
            ("laser_power", "Laser+power"),
            ("center", "Center"),
            ("exposure", "Exposure"),
            ("condition", "Condition"),
        ):
            checkbox = QCheckBox(label)
            checkbox.setToolTip(filename_part_tips[key])
            checkbox.setChecked(key in (cfg.mcd.filename_parts or []))
            self._filename_part_checks[key] = checkbox
            part_widgets.append(checkbox)
        parts_widget = QWidget()
        parts_grid = QGridLayout(parts_widget)
        parts_grid.setContentsMargins(0, 0, 0, 0)
        parts_grid.setHorizontalSpacing(6)
        parts_grid.setVerticalSpacing(2)
        for index, checkbox in enumerate(part_widgets):
            row, column = divmod(index, 2)
            parts_grid.addWidget(checkbox, row, column)
            parts_grid.setColumnStretch(column, 1)
        metadata_form.addRow("Filename tokens", parts_widget)

        self._filename_preview = QLabel()
        self._filename_preview.setToolTip(
            "Live preview of the generated CSV filename."
        )
        self._filename_preview.setWordWrap(True)
        self._filename_preview.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._path_preview = QLabel()
        self._path_preview.setToolTip(
            "Live preview of the full output folder path."
        )
        self._path_preview.setWordWrap(True)
        self._path_preview.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._run_btn = QPushButton("Start MCD 1000")
        self._run_btn.setToolTip(
            "Run preflight checks, then start the continuous two-angle sweep "
            "with the settings above."
        )
        self._stop_btn = QPushButton("Stop / Cancel")
        self._stop_btn.setToolTip(
            "Request a clean stop and pause the APS100."
        )
        set_style_role(self._stop_btn, 'stopAction')
        self._stop_btn.setEnabled(False)
        self._progress = QProgressBar()
        self._progress.setToolTip(
            "Sweep progress from start field to stop field."
        )
        self._progress.setRange(0, 1000)
        self._run_status = _ElidedLabel("Ready")
        self._run_status.setToolTip(
            "Current run status: moves, spectra acquired, or errors."
        )
        self._mode_notice = QLabel("Connect the APS100 — MCD requires driven mode.")
        self._mode_notice.setWordWrap(True)
        set_style_role(self._mode_notice, 'text', tone='muted')
        self._mode_notice.setToolTip(
            "MCD sweep requires driven mode (persistent heater ON). "
            "Use the advanced transition controls if the heater is OFF."
        )
        filename_form.addRow("Filename preview", self._filename_preview)
        filename_form.addRow("Output folder", self._path_preview)

        run_group = QGroupBox("Run control")
        run_group.setToolTip(
            "Start or stop the selected MCD 1000 acquisition mode."
        )
        run_layout = QVBoxLayout(run_group)
        run_layout.setContentsMargins(8, 6, 8, 6)
        run_layout.setSpacing(6)
        run_layout.addWidget(self._mode_notice)
        run_buttons = QHBoxLayout()
        run_buttons.setSpacing(8)
        for button in (self._run_btn, self._stop_btn, self._pause_btn):
            button.setMinimumHeight(36)
            run_buttons.addWidget(button)
        run_layout.addLayout(run_buttons)

        workflow_layout.addWidget(filename_group)
        self._run_footer = run_group
        run_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        controls_layout.addStretch()

        display = QGroupBox("Status / Progress / Log")
        display_layout = QVBoxLayout(display)
        display_layout.setContentsMargins(8, 6, 8, 6)
        display_layout.setSpacing(6)
        display.setMinimumWidth(340)
        display_layout.addWidget(self._progress)
        self._current_field = QLabel("N/A")
        self._current_field.setToolTip(
            "Live APS100 field readout. Updates from controller telemetry "
            "when idle and from the run worker during a measurement."
        )
        field_row = QHBoxLayout()
        field_row.addWidget(QLabel("Current field"))
        field_row.addWidget(self._current_field, 1)
        display_layout.addLayout(field_row)
        status_row = QHBoxLayout()
        status_row.addWidget(QLabel("Status"))
        status_row.addWidget(self._run_status, 1)
        display_layout.addLayout(status_row)
        header = QHBoxLayout()
        title = QLabel("Live spectrum")
        set_style_role(title, 'text', strong=True)
        title.setWordWrap(True)
        title.setMinimumWidth(0)
        self._show_spectrum_chk = disclosure_toggle("Spectrum", expanded=True)
        self._show_spectrum_chk.setToolTip(
            "Hide or show the live spectrum. Hide it to give the log more room."
        )
        self._clear_log_btn = QPushButton("Clear log")
        self._clear_log_btn.setToolTip("Clear the run/event log text.")
        display_layout.addWidget(title)
        header.addWidget(self._show_spectrum_chk)
        self._show_log_chk = disclosure_toggle("Run log")
        header.addWidget(self._show_log_chk)
        header.addStretch()
        header.addWidget(self._clear_log_btn)
        display_layout.addLayout(header)
        self._plot = create_plot()
        self._plot.setToolTip(
            "Real-time spectra: A (blue) and B (orange), updated as each is acquired."
        )
        self._plot.setMinimumHeight(180)
        self._plot.setLabel("bottom", "Wavelength", units="nm")
        self._plot_axis_unit = "nm"
        self._plot.setLabel("left", "Intensity", units="counts")
        self._curve_a = self._plot.plot(pen=pg.mkPen("#2374c6", width=1.5), name="A")
        self._curve_a.setToolTip("Angle A spectrum (blue).")
        self._curve_b = self._plot.plot(pen=pg.mkPen("#c06020", width=1.5), name="B")
        self._curve_b.setToolTip("Angle B spectrum (orange).")
        self._plot.addLegend()
        self._log = QPlainTextEdit()
        self._log.setToolTip(
            "Chronological run/event/error log. Also saved alongside the CSV."
        )
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(2000)
        self._plot_log_splitter = QSplitter(Qt.Orientation.Vertical)
        self._plot_log_splitter.addWidget(self._plot)
        self._plot_log_splitter.addWidget(self._log)
        self._plot_log_splitter.setStretchFactor(0, 1)
        self._plot_log_splitter.setStretchFactor(1, 1)
        self._plot_log_splitter.setSizes([520, 140])
        bind_log_toggle(self._show_log_chk, self._plot_log_splitter, self._log)
        display_layout.addWidget(self._plot_log_splitter, stretch=1)
        display_layout.addWidget(run_group)
        self._splitter.addWidget(display)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setSizes([560, 440])
        configure_mcd_workspace(self, {
            "Sample": sample_group, "FieldSweep": magnet_group,
            "Rotation": rotation_group, "LightField": lightfield_group,
            "GateConditions": voltages, "Output": filename_group,
        }, (self._row_a,), 620)
        self._update_gate_entry()
        self._update_coordinates_and_filename()

    def _apply_responsive_layout(self) -> None:
        self._row_a.setDirection(QBoxLayout.Direction.TopToBottom)
        self._row_a.setStretch(0, 0)
        self._row_a.setStretch(1, 0)

    @staticmethod
    def _compact(widget, minimum: int, maximum: int) -> None:
        """Cap a widget's width so it never stretches across the whole form."""
        widget.setMinimumWidth(int(minimum))
        widget.setMaximumWidth(int(maximum))

    @staticmethod
    def _double_spin(low, high, value, decimals, suffix):
        spin = QDoubleSpinBox()
        spin.setRange(float(low), float(high))
        spin.setDecimals(int(decimals))
        spin.setValue(float(value))
        spin.setSuffix(suffix)
        spin.setKeyboardTracking(False)
        return spin

    def _wire_signals(self) -> None:
        self._connect_btn.clicked.connect(self._connect_magnet)
        self._disconnect_btn.clicked.connect(self._magnet.disconnect_instrument)
        self._remote_btn.clicked.connect(self._magnet.take_remote)
        self._refresh_btn.clicked.connect(self._magnet.refresh_snapshot)
        self._pause_btn.clicked.connect(self._pause_magnet)
        self._driven_btn.clicked.connect(self._enter_driven)
        self._persistent_btn.clicked.connect(self._enter_persistent)
        self._safe_move_btn.clicked.connect(self._start_safe_magnet_move)
        self._safe_zero_btn.clicked.connect(self._safe_return_to_zero)
        self._safe_rates_refresh_btn.clicked.connect(self._magnet.refresh_rates)
        self._run_btn.clicked.connect(self._start_run)
        self._stop_btn.clicked.connect(self._stop_run)
        self._show_spectrum_chk.toggled.connect(self._set_spectrum_visible)
        self._clear_log_btn.clicked.connect(self._log.clear)
        self._sweep_mode.currentIndexChanged.connect(
            self._update_coordinates_and_filename
        )
        self._condition_table.itemChanged.connect(self._on_condition_item_changed)
        self._add_condition_btn.clicked.connect(self._add_condition_row)
        self._remove_condition_btn.clicked.connect(self._remove_condition_row)
        self._gate_ratio.valueChanged.connect(self._on_gate_ratio_changed)
        self.gate_vtg_factor.valueChanged.connect(self._on_gate_factors_changed)
        self.gate_vbg_factor.valueChanged.connect(self._on_gate_factors_changed)
        self._gate_entry_mode.currentIndexChanged.connect(self._update_gate_entry)
        self._gate_entry_a.textChanged.connect(self._update_gate_entry)
        self._gate_entry_b.textChanged.connect(self._update_gate_entry)
        self._gate_entry_vbias.valueChanged.connect(self._update_gate_entry)
        self._gate_entry_expansion.currentIndexChanged.connect(self._update_gate_entry)
        self._gate_entry_add.clicked.connect(self._commit_gate_entry)
        self._advanced_toggle.toggled.connect(self._on_advanced_toggled)
        self._metadata_toggle.toggled.connect(self._on_metadata_toggled)
        self._magnet.connected.connect(self._on_magnet_connected)
        self._magnet.disconnected.connect(self._on_magnet_disconnected)
        self._magnet.snapshot_updated.connect(self._on_snapshot)
        rates_signal = getattr(self._magnet, "rates_updated", None)
        if rates_signal is not None:
            rates_signal.connect(self._on_rates_updated)
        audit_signal = getattr(self._magnet, "safe_move_audit", None)
        if audit_signal is not None:
            audit_signal.connect(self._on_safe_move_audit)
        self._magnet.transition_progress.connect(self._on_transition)
        self._magnet.operation_finished.connect(self._on_magnet_operation)
        self._magnet.error.connect(self._on_magnet_error)
        self._magnet.fault.connect(self._on_magnet_error)
        for edit in (
            self._sample_id,
            self._point,
            self._condition,
            self._temperature,
            self._laser,
            self._power,
        ):
            edit.textChanged.connect(self._update_coordinates_and_filename)
        for spin in (
            self._start_t,
            self._stop_t,
            self._angle_a,
            self._angle_b,
            self._exposure,
            self._center,
            self._frames,
            self._power_coefficient,
        ):
            spin.valueChanged.connect(self._update_coordinates_and_filename)
        for combo in (self._rotator, self._mode):
            combo.currentIndexChanged.connect(self._update_coordinates_and_filename)
        for checkbox in self._filename_part_checks.values():
            checkbox.toggled.connect(self._update_coordinates_and_filename)

    @Slot()
    def _connect_magnet(self) -> None:
        cfg.magnet.visa_resource = self._resource.text().strip() or "ASRL5::INSTR"
        try:
            cfg.save()
        except Exception:
            pass
        self._identity.setText("Connecting…")
        set_style_role(self._identity, 'text', tone='warning')
        self._magnet.connect_instrument(
            cfg.magnet.visa_resource,
            use_mock=self._mock.isChecked(),
        )

    @Slot(object)
    def _on_magnet_connected(self, identity) -> None:
        self._identity.setText(identity.display_name)
        set_style_role(self._identity, 'text', tone='success')
        self._append_log(f"Connected: {identity.display_name}")

    @Slot()
    def _on_magnet_disconnected(self) -> None:
        self._identity.setText("Disconnected")
        set_style_role(self._identity, 'text', tone='muted')
        self._field.setText("—")
        self._field_caption.setText("Magnet field")
        self._current_field.setText("N/A")
        self._output.setText("—")
        self._heater.setText("—")
        set_style_role(self._heater, '')
        self._sweep.setText("—")
        self._fault.setText("—")
        self._mode_notice.setText(
            "Connect the APS100 — MCD requires driven mode."
        )
        set_style_role(self._mode_notice, 'text', tone='muted')

    @Slot(object)
    def _on_snapshot(self, snapshot) -> None:
        self._last_snapshot = snapshot
        self._field.setText(f"{snapshot.field_t:+.6f} T")
        self._field_caption.setText(
            "Magnet field (live)" if snapshot.heater_on else "Magnet field (stored)"
        )
        self._current_field.setText(f"{snapshot.field_t:+.6f} T")
        self._output.setText(
            f"{snapshot.output_field_t:+.6f} T ({snapshot.output_current_a:+.5f} A)"
        )
        operating_mode = str(getattr(snapshot, "operating_mode", "Manual"))
        heater_text = "ON — driven" if snapshot.heater_on else "OFF — persistent"
        self._heater.setText(f"{heater_text} · {operating_mode}")
        set_style_role(self._heater, 'text', tone='warning' if snapshot.heater_on else 'muted')
        self._sweep.setText(snapshot.sweep_state)
        if (not math.isfinite(snapshot.field_t)
                or abs(snapshot.field_t) > _mcd_readback_limit(getattr(self._magnet, "adapter", None))):
            self._mode_notice.setText(
                f"MCD unavailable — return within ±{_mcd_field_limit():g} T using "
                "Safe Magnet Control before enabling continuous Driven operation."
            )
            set_style_role(self._mode_notice, 'text', tone='danger', strong=True)
        elif snapshot.heater_on:
            self._mode_notice.setText(
                "MCD ready — magnet in driven mode (heater ON)."
            )
            set_style_role(self._mode_notice, 'text', tone='success')
        else:
            self._mode_notice.setText(
                "MCD sweep requires driven mode — persistent heater is OFF. "
                "Use \"Enter Driven Mode\" first."
            )
            set_style_role(self._mode_notice, 'text', tone='danger', strong=True)
        faults = []
        if operating_mode.lower() != "manual":
            faults.append(f"unexpected {operating_mode} mode")
        if snapshot.status.quench:
            faults.append("QUENCH")
        if snapshot.status.power_module_failure:
            faults.append("MODULE FAILURE")
        if snapshot.status.menu_locked:
            faults.append("MENU LOCK")
        self._fault.setText(", ".join(faults) if faults else "None")
        if self._safe_move_incomplete:
            mode_name = "Driven" if snapshot.heater_on else "Persistent"
            self._safe_state.setText(
                f"INCOMPLETE — {self._safe_move_incomplete}\n"
                f"Observed: {mode_name} {snapshot.field_t:+.6f} T; "
                "requested final state was not verified."
            )
            set_style_role(self._safe_state, 'text', tone='danger', strong=True)
        elif not self._safe_magnet_operation_active and not faults:
            mode_name = "Driven" if snapshot.heater_on else "Persistent"
            lead_note = (
                " · leads zeroed"
                if not snapshot.heater_on and abs(snapshot.output_current_a) <= 0.01
                else ""
            )
            self._safe_state.setText(
                f"Observed — {mode_name} {snapshot.field_t:+.6f} T{lead_note}"
            )
            set_style_role(self._safe_state, 'text', tone='success', strong=True)

    @Slot(object)
    def _on_rates_updated(self, payload) -> None:
        rates = dict((payload or {}).get("rates") or {})
        lines = []
        lower = 0.0
        for index in range(5):
            if index not in rates:
                continue
            upper, rate = rates[index]
            lines.append(
                f"R{index}: {lower:g}–{float(upper):g} A @ {float(rate):g} T/min"
            )
            lower = float(upper)
        voltage = (payload or {}).get("voltage_limit_v")
        fast_rate = (payload or {}).get("fast_rate_a_per_s")
        fast_error = (payload or {}).get("fast_rate_error")
        if fast_rate is not None and math.isfinite(float(fast_rate)) and float(fast_rate) > 0:
            lines.append(f"FAST leads: {float(fast_rate):g} A/s (heater OFF only)")
        else:
            lines.append("FAST leads: unavailable — using SLOW")
        if not (payload or {}).get("fast_leads_enabled", cfg.magnet.fast_leads_enabled):
            lines.append("FAST lead operation disabled — using SLOW")
        if fast_error:
            self._append_log(f"APS100 Fast-rate read failed; leads will use SLOW: {fast_error}")
        if voltage is not None:
            lines.append(f"VLIM: {float(voltage):g} V")
        self._safe_rate.setText("\n".join(lines) or "Stored APS100 rates unavailable")

    @Slot(object)
    def _on_safe_move_audit(self, payload) -> None:
        """Persist the exact guarded request, snapshots, rates, and APS commands."""
        audit = dict(payload or {})
        try:
            audit_dir = Path(cfg.base_out) / "magnet_audit"
            audit_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            outcome = re.sub(r"[^a-z0-9_-]+", "_", str(audit.get("outcome", "unknown")).lower())
            path = audit_dir / f"aps100_safe_move_{stamp}_{outcome}.json"
            path.write_text(
                json.dumps(audit, indent=2, sort_keys=True, default=str),
                encoding="utf-8",
            )
            self._append_log(f"APS100 safe-move audit saved: {path}")
        except Exception as exc:
            self._append_log(f"APS100 AUDIT SAVE ERROR: {exc}")

    @Slot(str, float)
    def _on_transition(self, label: str, remaining: float) -> None:
        # Lead phases include the actual speed without changing the units of
        # their progress value (output-current equivalent in tesla).
        base_label = label.partition(" (")[0]
        field_steps = {
            "matching leads",
            "zeroing leads",
            "ramping field",
            "entering driven mode",
        }
        if base_label in field_steps and not math.isfinite(float(remaining)):
            text = f"{label}: telemetry unavailable"
        elif base_label in field_steps:
            text = f"{label}: {remaining:+.6f} T"
        else:
            text = f"{label}: {remaining:.1f} s remaining"

        # These are values already read and verified by the guarded adapter
        # operation. Updating the display here avoids concurrent APS100 queries
        # while normal polling is suspended by exclusive ownership.
        if base_label in field_steps and math.isfinite(float(remaining)):
            field_t = float(remaining)
            output_text = (
                f"{field_t:+.6f} T "
                f"({field_t / cfg.magnet.coil_constant_t_per_a:+.5f} A)"
            )
            if base_label == "ramping field":
                self._field.setText(f"{field_t:+.6f} T")
                self._field_caption.setText("Magnet field (live)")
                self._current_field.setText(f"{field_t:+.6f} T")
                self._output.setText(output_text)
                self._sweep.setText("ramping")
            elif base_label in {"matching leads", "zeroing leads"}:
                self._field_caption.setText("Magnet field (stored)")
                self._output.setText(output_text)
                self._sweep.setText(label)
        elif label == "heater warming":
            self._heater.setText("ON — driven · warming")
            set_style_role(self._heater, 'text', tone='warning')
            self._field_caption.setText("Magnet field (live)")
            self._sweep.setText("heater warming")
        elif label == "heater cooling":
            self._heater.setText("OFF — persistent · cooling")
            set_style_role(self._heater, 'text', tone='muted')
            self._field_caption.setText("Magnet field (stored)")
            self._sweep.setText("heater cooling")
        elif label == "field settling":
            self._sweep.setText("paused · settling")
        self._transition_status.setText(text)
        if self._safe_magnet_operation_active:
            self._safe_state.setText(text)
            set_style_role(self._safe_state, 'text', tone='warning', strong=True)

    @Slot(str)
    def _on_magnet_operation(self, operation: str) -> None:
        self._append_log(f"APS100 operation completed: {operation}")
        if operation.startswith("safe_move:"):
            self._safe_move_incomplete = ""
            parts = operation.split(":", 2)
            mode = parts[1].capitalize() if len(parts) > 1 else "Verified"
            target = parts[2] if len(parts) > 2 else "target"
            self._safe_state.setText(
                f"READY — {mode} {target} T · final state verified"
            )
            set_style_role(self._safe_state, 'text', tone='success', strong=True)
            self._transition_status.setText("Safe magnet move completed")
            self._release_safe_magnet_operation()
            return
        if operation == "enter_driven_mode":
            self._transition_status.setText(
                "Driven mode active — persistent heater ON"
            )
            self._mode_notice.setText(
                "MCD ready — driven mode confirmed, persistent heater is ON."
            )
            set_style_role(self._mode_notice, 'text', tone='success', strong=True)
            self._append_log(
                "DRIVEN MODE ACTIVE: persistent heater is ON; field sweeping is enabled."
            )
            QMessageBox.information(
                self,
                "APS100 driven mode active",
                "The APS100 confirmed Driven Mode.\n\n"
                "The persistent heater is ON and the configured warm-up wait "
                "has completed. The magnet is ready for an MCD field sweep.",
            )
            return
        self._transition_status.setText(f"Completed: {operation}")

    @Slot(str)
    def _on_magnet_error(self, message: str) -> None:
        self._show_log_chk.setChecked(True)
        self._append_log(f"ERROR: {message}")
        self._run_status.setText("Magnet error")
        if self._identity.text() == "Connecting…":
            set_style_role(self._identity, 'text', tone='danger')
        if self._safe_magnet_operation_active:
            self._safe_move_incomplete = message
            self._safe_state.setText(f"INCOMPLETE — {message}; final state not verified")
            set_style_role(self._safe_state, 'text', tone='danger', strong=True)
            self._release_safe_magnet_operation()

    @Slot(bool)
    def _set_spectrum_visible(self, visible: bool) -> None:
        self._plot.setVisible(bool(visible))
        if not visible:
            self._show_log_chk.setChecked(True)

    @Slot(float)
    def _on_gate_ratio_changed(self, value: float) -> None:
        if not self._syncing_gate_ratio:
            self._syncing_gate_ratio = True
            try:
                self.gate_vtg_factor.setValue(1.0)
                self.gate_vbg_factor.setValue(float(value))
            finally:
                self._syncing_gate_ratio = False
        self.gate_ratio_value.setText(f"r = {value:.6g}")
        set_style_role(self.gate_ratio_value, '')
        self._update_condition_editable()
        self._update_coordinates_and_filename()
        if hasattr(self, "_gate_entry_mode"):
            self._update_gate_entry()

    @Slot()
    def _on_gate_factors_changed(self, *_args) -> None:
        if self._syncing_gate_ratio:
            return
        try:
            ratio = gate_ratio_from_factors(
                self.gate_vtg_factor.value(), self.gate_vbg_factor.value()
            )
        except ValueError as exc:
            self.gate_ratio_value.setText(str(exc))
            set_style_role(self.gate_ratio_value, 'text', tone='danger')
            return
        self._syncing_gate_ratio = True
        try:
            self._gate_ratio.setValue(ratio)
        finally:
            self._syncing_gate_ratio = False
        self.gate_ratio_value.setText(f"r = {ratio:.6g}")
        set_style_role(self.gate_ratio_value, '')
        self._update_condition_editable()
        self._update_coordinates_and_filename()
        if hasattr(self, "_gate_entry_mode"):
            self._update_gate_entry()

    @Slot(bool)
    def _on_advanced_toggled(self, checked: bool) -> None:
        self._transition_widget.setVisible(checked)
        self._advanced_toggle.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )

    @Slot(bool)
    def _on_metadata_toggled(self, checked: bool) -> None:
        self._metadata_widget.setVisible(checked)
        self._metadata_toggle.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
        )

    def _refresh_bias2_visibility(self):
        device = getattr(self._smu, "device", None)
        checker = getattr(device, "role_is_available", None) or getattr(device, "has_role", None)
        configured = bool(getattr(cfg.smu, "vbias2_resource", "")) or (callable(checker) and bool(checker("Vbias2")))
        self._bias2_entry.refresh_visibility(configured)
        column = 6
        used = any((self._condition_table.item(row, 0).data(Qt.ItemDataRole.UserRole) or {}).get("bias2_mode", "off") != "off"
                   for row in range(self._condition_table.rowCount()) if self._condition_table.item(row, 0))
        self._condition_table.setColumnHidden(column, not (configured or used))

    def _condition_rows(self) -> list[dict]:
        rows = []
        for row in range(self._condition_table.rowCount()):
            check = self._condition_table.item(row, 0)
            enabled = bool(
                check is not None
                and check.checkState() == Qt.CheckState.Checked
            )
            rows.append(
                {
                    "enabled": enabled,
                    **((check.data(Qt.ItemDataRole.UserRole) or {}) if check else {}),
                    "vtg_v": self._row_value(row, 1),
                    "vbg_v": self._row_value(row, 2),
                    "vbias_v": self._row_value(row, 3),
                    "doping_v": self._row_value(row, 4),
                    "efield_v": self._row_value(row, 5),
                }
            )
        return rows

    def _condition_rows_raw(self) -> list[dict]:
        """Capture condition table text verbatim for editable drafts."""
        rows = []
        for row in range(self._condition_table.rowCount()):
            check = self._condition_table.item(row, 0)
            rows.append({
                "enabled": bool(check and check.checkState() == Qt.CheckState.Checked),
                **((check.data(Qt.ItemDataRole.UserRole) or {}) if check else {}),
                **{
                    key: (self._condition_table.item(row, column).text()
                          if self._condition_table.item(row, column) is not None else "")
                    for column, key in ((1, "vtg_v"), (2, "vbg_v"), (3, "vbias_v"),
                                        (4, "doping_v"), (5, "efield_v"))
                },
            })
        return rows

    def _update_gate_entry(self, *_args) -> None:
        """Rebuild the pending gate batch from the entry fields (like the 2100 tab)."""
        direct = self._gate_entry_mode.currentData() == MODE_DIRECT
        self._gate_entry_a_label.setText("Vtg values" if direct else "Doping values")
        self._gate_entry_b_label.setText("Vbg values" if direct else "E-field values")
        try:
            label_a = "Vtg" if direct else "Doping"
            label_b = "Vbg" if direct else "E-field"
            values_a = parse_numeric_spec(self._gate_entry_a.text(), label_a)
            values_b = parse_numeric_spec(self._gate_entry_b.text(), label_b)
            multiple_both = len(values_a) > 1 and len(values_b) > 1
            self._gate_entry_expansion_label.setVisible(multiple_both)
            self._gate_entry_expansion.setVisible(multiple_both)
            expansion = (
                self._gate_entry_expansion.currentData()
                if multiple_both else "paired"
            )
            rows = build_condition_batch(
                self._gate_entry_mode.currentData(),
                self._gate_entry_a.text(),
                self._gate_entry_b.text(),
                expansion,
                self._gate_ratio.value(),
                vbias_v=self._gate_entry_vbias.value(),
                voltage_limit=self._voltage_limit,
            )
            from utils.mcd_common import expand_bias2_conditions
            rows = expand_bias2_conditions(rows, self._bias2_entry.settings(), self._bias2_values.text(), self._gate_ratio.value())
            validate_gate_conditions(rows, self._voltage_limit)
        except ValueError as exc:
            self._gate_entry_rows = []
            self._gate_entry_status.setText(str(exc))
            set_style_role(self._gate_entry_status, 'text', tone='danger')
            self._gate_entry_add.setEnabled(False)
            self._gate_entry_add.setText("Add rows")
            return
        self._gate_entry_rows = rows
        count = len(rows)
        self._gate_entry_add.setText(f"Add {count} row{'s' if count != 1 else ''}")
        self._gate_entry_add.setEnabled(True)
        set_style_role(self._gate_entry_status, '')
        def _preview(values: list[float]) -> str:
            shown = ", ".join(f"{value:.6g}" for value in values[:4])
            return f"[{shown}{', …' if len(values) > 4 else ''}]"
        self._gate_entry_status.setText(
            f"{count} row{'s' if count != 1 else ''} ready · "
            f"A={_preview(values_a)}, B={_preview(values_b)}"
        )

    def _commit_gate_entry(self) -> None:
        self._update_gate_entry()
        rows = list(getattr(self, "_gate_entry_rows", []))
        if not rows:
            return
        self._append_gate_rows(rows)

    def _append_gate_rows(self, rows: list) -> None:
        """Append resolved gate rows to the condition table."""
        if not rows:
            raise ValueError("No gate rows were provided")
        table_rows = [
            {
                "enabled": bool(item.get("enabled", True)),
                **{key: item.get(key, default) for key, default in (("bias2_mode", "off"), ("vbias2_v", 0.0), ("bias2_offset_v", 0.0))},
                "vtg_v": float(item["vtg_v"]),
                "vbg_v": float(item["vbg_v"]),
                "vbias_v": float(item["vbias_v"]),
                "doping_v": float(item["doping_v"]),
                "efield_v": float(item["efield_v"]),
            }
            for item in rows
        ]
        existing = self._condition_rows()
        if (
            len(existing) == 1
            and existing[0].get("enabled", True)
            and existing[0].get("bias2_mode", "off") == "off"
            and abs(float(existing[0].get("vtg_v", 0.0))) <= 1e-12
            and abs(float(existing[0].get("vbg_v", 0.0))) <= 1e-12
            and abs(float(existing[0].get("vbias_v", 0.0))) <= 1e-12
        ):
            existing = []
        combined = existing + table_rows
        validate_gate_conditions(combined, self._voltage_limit)
        self._write_condition_rows(len(existing), table_rows)
        self._condition_table.selectRow(len(combined) - 1)
        self._update_condition_editable(first_row=len(existing))
        self._update_coordinates_and_filename()

    def _row_value(self, row: int, column: int) -> float:
        item = self._condition_table.item(row, column)
        if item is None:
            return 0.0
        try:
            return float(item.text())
        except (TypeError, ValueError):
            return 0.0

    def _set_row_value(self, row: int, column: int, value: float) -> None:
        item = self._condition_table.item(row, column)
        if item is None:
            item = QTableWidgetItem()
            self._condition_table.setItem(row, column, item)
        item.setText(f"{value:.6g}")

    def _set_row_value_text(self, row: int, column: int, value: str) -> None:
        item = self._condition_table.item(row, column)
        if item is None:
            item = QTableWidgetItem()
            self._condition_table.setItem(row, column, item)
        item.setText(str(value))

    def _seed_condition_table(self, conditions: list) -> None:
        self._write_condition_rows(0, conditions)

    def _write_condition_rows(self, first_row: int, conditions: list) -> None:
        self._filename_gate_context = None
        self._updating_table = True
        try:
            with batch_table_updates(self._condition_table):
                self._condition_table.setRowCount(max(1, first_row + len(conditions)))
                self._fill_condition_rows(first_row, conditions)
        finally:
            self._updating_table = False
        self._update_condition_table_height()

    def _fill_condition_rows(self, first_row: int, conditions: list) -> None:
        for row, condition in enumerate(conditions, start=first_row):
            check = QTableWidgetItem()
            check.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            check.setCheckState(
                Qt.CheckState.Checked
                if bool(condition.get("enabled", True))
                else Qt.CheckState.Unchecked
            )
            self._condition_table.setItem(row, 0, check)
            bias2 = {key: condition.get(key, default) for key, default in (("bias2_mode", "off"), ("vbias2_v", 0.0), ("bias2_offset_v", 0.0))}
            check.setData(Qt.ItemDataRole.UserRole, bias2)
            summary = bias2["bias2_mode"]
            if summary != "off":
                summary += " " + str(bias2["bias2_offset_v"] if summary == "follow" else bias2["vbias2_v"])
                self._condition_table.setColumnHidden(6, False)
            summary_item = QTableWidgetItem(summary)
            summary_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self._condition_table.setItem(row, 6, summary_item)
            for column, key in (
                (1, "vtg_v"),
                (2, "vbg_v"),
                (3, "vbias_v"),
                (4, "doping_v"),
                (5, "efield_v"),
            ):
                raw_value = condition.get(key, 0.0)
                try:
                    self._set_row_value(row, column, float(raw_value))
                except (TypeError, ValueError):
                    self._set_row_value_text(row, column, str(raw_value))
        for row in range(first_row, self._condition_table.rowCount()):
            if self._condition_table.item(row, 0) is None:
                check = QTableWidgetItem()
                check.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                check.setCheckState(Qt.CheckState.Checked)
                self._condition_table.setItem(row, 0, check)
            for column in range(1, 6):
                if self._condition_table.item(row, column) is None:
                    self._set_row_value(row, column, 0.0)

    def _update_condition_table_height(self) -> None:
        """Size the condition table to its rows so it never leaves blank space."""
        rows = max(1, self._condition_table.rowCount())
        visible_rows = min(8, max(4, rows))
        height = (
            self._condition_table.horizontalHeader().height()
            + visible_rows * self._condition_table.verticalHeader().defaultSectionSize()
            + 4
        )
        self._condition_table.setFixedHeight(height)

    def _update_condition_editable(self, *, first_row: int = 0) -> None:
        self._filename_gate_context = None
        editable = abs(self._gate_ratio.value()) > 1e-9
        self._updating_table = True
        try:
            for row in range(first_row, self._condition_table.rowCount()):
                doping, efield = _mcd_coordinates(
                    self._row_value(row, 1),
                    self._row_value(row, 2),
                    self._gate_ratio.value(),
                )
                self._set_row_value(row, 4, doping)
                self._set_row_value(row, 5, efield)
                for column in (4, 5):
                    item = self._condition_table.item(row, column)
                    if item is None:
                        continue
                    flags = item.flags()
                    if editable:
                        item.setFlags(flags | Qt.ItemFlag.ItemIsEditable)
                    else:
                        item.setFlags(flags & ~Qt.ItemFlag.ItemIsEditable)
        finally:
            self._updating_table = False

    @Slot(object)
    def _on_condition_item_changed(self, item) -> None:
        if self._updating_table or item is None:
            return
        self._filename_gate_context = None
        row = item.row()
        column = item.column()
        if column in (1, 2):
            doping, efield = _mcd_coordinates(
                self._row_value(row, 1),
                self._row_value(row, 2),
                self._gate_ratio.value(),
            )
            self._updating_table = True
            try:
                self._set_row_value(row, 4, doping)
                self._set_row_value(row, 5, efield)
            finally:
                self._updating_table = False
        elif column in (4, 5) and abs(self._gate_ratio.value()) > 1e-9:
            try:
                vtg, vbg = _vtg_vbg_from_doping_efield(
                    self._row_value(row, 4),
                    self._row_value(row, 5),
                    self._gate_ratio.value(),
                )
            except ValueError:
                return
            self._updating_table = True
            try:
                self._set_row_value(row, 1, vtg)
                self._set_row_value(row, 2, vbg)
            finally:
                self._updating_table = False
        self._update_coordinates_and_filename()

    def _add_condition_row(self) -> None:
        row = self._condition_table.rowCount()
        self._write_condition_rows(row, [{}])
        self._update_condition_editable(first_row=row)
        self._condition_table.selectRow(row)
        self._update_coordinates_and_filename()

    def _remove_condition_row(self) -> None:
        if self._condition_table.rowCount() <= 1:
            return
        row = self._condition_table.currentRow()
        if row < 0:
            row = self._condition_table.rowCount() - 1
        self._filename_gate_context = None
        self._condition_table.removeRow(row)
        self._update_condition_table_height()
        self._update_coordinates_and_filename()

    @Slot()
    def _pause_magnet(self) -> None:
        if self._worker is not None:
            self._worker.request_stop()
        self._magnet.pause()
        if self._safe_magnet_operation_active:
            self._safe_state.setText(
                "Stop requested — completing the current safe heater checkpoint…"
            )
        self._append_log("Pause requested.")

    @Slot()
    def _enter_driven(self) -> None:
        if self._last_snapshot is None:
            QMessageBox.warning(self, "APS100", "Refresh APS100 status first.")
            return
        self._begin_safe_magnet_move(self._last_snapshot.field_t, "driven")

    def _update_safe_target_limit(self, *_args) -> None:
        mode = str(self._safe_final_mode.currentData())
        limit = APS100FieldLimits.from_config(cfg.magnet).manual_limit(mode)
        previous = self._safe_target.value()
        self._safe_target.setRange(-limit, limit)
        text = f"{mode.capitalize()}: ±{limit:g} T · MCD: ±{_mcd_field_limit():g} T"
        if mode == "persistent":
            self._safe_limit.setToolTip("Persistent moves include a temporary driven ramp, then persistent-switch cooling.")
        if previous != self._safe_target.value():
            text += f" Target adjusted to {self._safe_target.value():+g} T for this mode."
        self._safe_limit.setText(text)

    @Slot()
    def _enter_persistent(self) -> None:
        if self._last_snapshot is None:
            QMessageBox.warning(self, "APS100", "Refresh APS100 status first.")
            return
        self._begin_safe_magnet_move(self._last_snapshot.field_t, "persistent")

    @Slot()
    def _start_safe_magnet_move(self) -> None:
        self._begin_safe_magnet_move(
            self._safe_target.value(),
            str(self._safe_final_mode.currentData() or "persistent"),
        )

    @Slot()
    def _safe_return_to_zero(self) -> None:
        self._safe_target.setValue(0.0)
        self._safe_final_mode.setCurrentIndex(
            self._safe_final_mode.findData("persistent")
        )
        self._begin_safe_magnet_move(0.0, "persistent")

    def _begin_safe_magnet_move(self, target_t: float, final_mode: str) -> None:
        if self._safe_magnet_operation_active or self._worker is not None:
            return
        try:
            target_t = APS100FieldLimits.from_config(cfg.magnet).validate_target(target_t, final_mode)
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "APS100 field limit", str(exc))
            return
        if not self._magnet.is_connected:
            QMessageBox.warning(self, "APS100", "Connect the APS100 first.")
            return
        snapshot = self._last_snapshot
        if snapshot is None:
            QMessageBox.warning(self, "APS100", "Refresh APS100 status first.")
            return
        needs_lead_zero = (
            final_mode == "persistent"
            and self._zero_leads.isChecked()
            and (
                bool(snapshot.heater_on)
                or abs(snapshot.output_field_t) > cfg.magnet.field_tolerance_t
                or abs(float(target_t) - snapshot.field_t) > cfg.magnet.field_tolerance_t
            )
        )
        if (
            needs_lead_zero
            and cfg.magnet.persistent_zero_max_magnet_voltage_v is None
        ):
            QMessageBox.critical(
                self,
                "Persistent lead-zero safety not commissioned",
                "Configure magnet.persistent_zero_max_magnet_voltage_v from the "
                "approved magnet SOP before automatic persistent lead zeroing.",
            )
            return
        mode_text = (
            "Persistent (heater OFF)"
            if final_mode == "persistent"
            else "Driven (heater ON)"
        )
        zero_line = (
            "The leads will be ramped to zero after cooling."
            if final_mode == "persistent" and self._zero_leads.isChecked()
            else "The leads will remain matched to the magnet."
        )
        stored_confirmation = ""
        if not snapshot.heater_on:
            stored_confirmation = (
                f"\n\nIMPORTANT: IMAG is the APS100 STORED persistent field "
                f"({snapshot.field_t:+.6f} T), not an independent measurement. "
                "Confirm that this value and polarity match the actual trapped field."
            )
        answer = QMessageBox.question(
            self,
            "Execute safe magnet move",
            f"Move the magnet to {target_t:+.4f} T and finish in {mode_text}?\n\n"
            "If currently Persistent, the APS100 will first match the lead current "
            "before turning the heater ON.\n"
            f"{zero_line}{stored_confirmation}",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        acquire = getattr(self._magnet, "acquire_exclusive", None)
        if callable(acquire) and not acquire("safe_magnet_control"):
            QMessageBox.warning(
                self,
                "APS100 busy",
                "The magnet is already owned by "
                f"{self._magnet.exclusive_owner or 'another operation'}.",
            )
            return
        self._safe_magnet_operation_active = True
        self._safe_move_incomplete = ""
        self._safe_move_btn.setEnabled(False)
        self._safe_zero_btn.setEnabled(False)
        self._driven_btn.setEnabled(False)
        self._persistent_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(False)
        self._run_btn.setEnabled(False)
        self._safe_state.setText("Starting guarded magnet sequence…")
        set_style_role(self._safe_state, 'text', tone='warning', strong=True)
        self._append_log(
            f"Safe magnet move requested: target={target_t:+.6f} T, final={final_mode}, "
            f"field rate=stored RATE 0–4, guarded FAST leads={cfg.magnet.fast_leads_enabled}, "
            f"zero_leads={self._zero_leads.isChecked()}"
        )
        self._magnet.safe_move_to_field(
            target_t,
            final_mode=final_mode,
            zero_leads=self._zero_leads.isChecked(),
            persistent_field_confirmed=not snapshot.heater_on,
            settle_s=self._safe_settle.value(),
            timeout_s=7200.0,
        )

    def _release_safe_magnet_operation(self) -> None:
        if not self._safe_magnet_operation_active:
            return
        self._safe_magnet_operation_active = False
        release = getattr(self._magnet, "release_exclusive", None)
        if callable(release):
            release("safe_magnet_control")
        idle = self._worker is None
        self._safe_move_btn.setEnabled(idle)
        self._safe_zero_btn.setEnabled(idle)
        self._driven_btn.setEnabled(idle)
        self._persistent_btn.setEnabled(idle)
        self._disconnect_btn.setEnabled(idle)
        self._run_btn.setEnabled(idle and not self._externally_busy)

    @Slot()
    def _update_coordinates_and_filename(self, *_args) -> None:
        try:
            preview_params = self._filename_params(require_sample=False)
            preview_params["sample_id"] = preview_params["sample_id"] or "SampleID"
            if self._filename_gate_context is None:
                try:
                    enabled = self._validate_conditions(self._condition_rows())
                    self._filename_gate_context = (enabled[0], len(enabled))
                except ValueError as exc:
                    self._filename_gate_context = str(exc)
            if isinstance(self._filename_gate_context, str):
                raise ValueError(self._filename_gate_context)
            first, count = self._filename_gate_context
            preview_params.update({key: first[key] for key in ("vbg_v", "vtg_v", "vbias_v")})
            stem = build_mcd_filename_base(preview_params)
            folder = (
                Path(preview_params["base_output_dir"])
                / _safe_name(preview_params["sample_id"])
                / _safe_name(preview_params["subfolder"])
            )
            suffix = f"  ·  {count} conditions" if count > 1 else ""
            self._filename_preview.setText(f"{stem}.csv{suffix}")
            self._path_preview.setText(str(folder))
        except Exception as exc:
            self._filename_preview.setText(f"Invalid filename settings: {exc}")
            self._path_preview.setText("—")

    def _on_detector_mode_changed(self, backend):
        self._single_detector_recipe.setVisible(not backend)
        for widget in (self._center, self._exposure, self._frames):
            widget.setEnabled(not backend)

    def _filename_params(self, *, require_sample: bool) -> dict:
        start = self._start_t.value()
        stop = self._stop_t.value()
        if math.isclose(start, stop, abs_tol=1e-12):
            raise ValueError("Start and stop fields must be different")
        if not all(math.isfinite(value) and abs(value) <= _mcd_field_limit() for value in (start, stop)):
            raise ValueError(
                f"MCD fields are limited to ±{_mcd_field_limit():g} T in Driven mode"
            )
        sample_id = self._sample_id.text().strip()
        if require_sample and not sample_id:
            raise ValueError("Sample ID is required")
        return {
            "start_t": start,
            "stop_t": stop,
            "rotator": self._rotator.currentText(),
            "angle_a_deg": self._angle_a.value(),
            "angle_b_deg": self._angle_b.value(),
            "exposure_ms": self._exposure.value(),
            "center_nm": self._center.value(),
            "frames": self._frames.value(),
            "gate_ratio": self._gate_ratio.value(),
            "sample_id": sample_id,
            "point": self._point.text().strip(),
            "condition_label": self._condition.text().strip(),
            "temperature": self._temperature.text().strip(),
            "measurement_mode": self._mode.currentText(),
            "laser_nm": self._laser.text().strip(),
            "power_uw": self._power.text().strip(),
            "power_coefficient": self._power_coefficient.value(),
            "decimal_style": "dot",
            "filename_parts": [
                key for key, checkbox in self._filename_part_checks.items() if checkbox.isChecked()
            ],
            "base_output_dir": str(cfg.base_out),
            "subfolder": "mcd",
        }

    def _validate_conditions(self, conditions: list[dict]) -> list[dict]:
        enabled = [c for c in conditions if c["enabled"]]
        if not enabled:
            raise ValueError("At least one enabled voltage condition is required")
        limit = self._voltage_limit
        for condition in enabled:
            for key in ("vtg_v", "vbg_v", "vbias_v"):
                if abs(condition[key]) > limit + 1e-9:
                    raise ValueError(
                        f"{key} is outside the ±{limit:g} V compliance limit"
                    )
        validate_gate_conditions(enabled, limit)
        return enabled

    def _collect_params(self, *, require_sample: bool = True) -> dict:
        params = self._filename_params(require_sample=require_sample)
        # Validate the current table before handing settings to a worker.
        conditions = self._condition_rows()
        first = self._validate_conditions(conditions)[0]
        params.update({
            "paired_backend": self._pair_controls.andor_backend,
            "paired_recipes": self._pair_controls.recipes(),
            "field_tolerance_t": cfg.magnet.field_tolerance_t,
            "move_timeout_s": 1800.0,
            "field_poll_s": cfg.mcd.field_poll_s,
            "sweep_leg_timeout_s": cfg.mcd.sweep_leg_timeout_s,
            "sweep_progress_timeout_s": cfg.mcd.sweep_progress_timeout_s,
            "sweep_progress_epsilon_t": cfg.mcd.sweep_progress_epsilon_t,
            "endpoint_stable_reads": cfg.mcd.endpoint_stable_reads,
            "rotation_tolerance_deg": cfg.mcd.rotation_tolerance_deg,
            "lightfield_ready_timeout_s": cfg.mcd.lightfield_ready_timeout_s,
            "start_settle_s": self._start_settle.value(),
            "rotation_settle_s": self._rotation_settle.value(),
            "sweep_mode": self._sweep_mode.currentData() or "one_way",
            "acquisition_mode": self._acquisition_mode.currentData(),
            "alternate_ab_order": self.alternate_ab_order.isChecked(),
            "point_step_t": self._point_step_mt.value() / 1000.0,
            "point_tolerance_t": self._point_tolerance_mt.value() / 1000.0,
            "point_hold_s": self._point_hold_s.value(),
            "apply_voltages": True,
            "conditions": conditions,
            **{key: first[key] for key in ("vbg_v", "vtg_v", "vbias_v")},
            "voltage_ramp_step_v": cfg.ramp.step_V,
            "voltage_vbias_step_v": cfg.ramp.vbias_step_V,
            "voltage_step_delay_s": cfg.ramp.delay_s,
            "initial_voltage_settle_s": self._initial_voltage_settle.value(),
            "voltage_settle_s": self._voltage_settle.value(),
        })
        build_mcd_filename_base(
            {**params, "sample_id": params["sample_id"] or "SampleID"}
        )
        return params

    @Slot()
    def _start_run(self) -> None:
        if getattr(self, "_sensor_preflight_pending", False):
            return
        if self._worker is not None or self._safe_magnet_operation_active:
            return
        if self._externally_busy:
            self._run_status.setText(
                "MCD 2100 is using the shared instruments"
            )
            return
        try:
            params = self._collect_params()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid MCD settings", str(exc))
            return
        if not self._magnet.is_connected:
            QMessageBox.warning(self, "APS100", "Connect the APS100 first.")
            return
        lf_ready = getattr(self._lf6, "is_ready", None)
        if not getattr(self._lf6, "is_connected", False) or (
            lf_ready is not None and not bool(lf_ready)
        ):
            QMessageBox.warning(
                self, "LightField", "LightField must be connected and ready before MCD."
            )
            return
        if bool(getattr(self._lf6, "is_busy", False)):
            QMessageBox.warning(self, "LightField", "LightField is currently busy.")
            return
        if self._last_snapshot is None or not self._last_snapshot.heater_on:
            QMessageBox.warning(self, "APS100", "The magnet must be in driven mode.")
            return
        if (not math.isfinite(self._last_snapshot.field_t)
                or abs(self._last_snapshot.field_t) > _mcd_readback_limit(getattr(self._magnet, "adapter", None))):
            QMessageBox.warning(
                self, "APS100 field limit",
                f"Return within ±{_mcd_field_limit():g} T using Safe Magnet Control before MCD.",
            )
            return
        if not self._magnet.acquire_exclusive("mcd"):
            QMessageBox.warning(
                self,
                "APS100 busy",
                f"The magnet is already owned by {self._magnet.exclusive_owner or 'another operation'}.",
            )
            return
        snapshot = self._last_snapshot
        mode_line = (
            "Magnet mode: DRIVEN (heater ON) — required for MCD sweep.\n"
            if snapshot is not None and snapshot.heater_on
            else "Magnet mode: PERSISTENT (heater OFF) — MCD sweep requires "
            "driven mode.\n"
        )
        if params["sweep_mode"] == "round_trip":
            sweep_line = (
                f"Round-trip sweep: {params['start_t']:+.3f} T → "
                f"{params['stop_t']:+.3f} T → {params['start_t']:+.3f} T\n"
            )
        else:
            sweep_line = (
                f"One-way sweep: {params['start_t']:+.3f} T → "
                f"{params['stop_t']:+.3f} T\n"
            )
        conditions = params.get("conditions") or []
        enabled = [c for c in conditions if c.get("enabled", True)]
        first = enabled[0] if enabled else {}
        cond_line = (
            f"{len(enabled)} condition(s); first: "
            f"Vtg={first.get('vtg_v', 0.0):+.4g} V, "
            f"Vbg={first.get('vbg_v', 0.0):+.4g} V, "
            f"Vbias={first.get('vbias_v', 0.0):+.4g} V\n"
        )
        summary = (
            sweep_line
            + cond_line
            + mode_line
            + "Rate: Normal range-dependent APS100 rates (RATE 0–4)\n"
            f"{params['rotator'].upper()}: {params['angle_a_deg']:.3f}° / "
            f"{params['angle_b_deg']:.3f}°\n"
            f"Angle order: {'AB, BA' if params.get('alternate_ab_order', True) else 'AB, AB'}\n"
            f"Output: {build_mcd_filename_base(params)}.csv\n"
            "The heater will remain ON. The APS100 will be paused on Stop or completion."
        )
        if params.get("acquisition_mode") == "point_pairing":
            summary += (f"\nPoint pairing: step {params['point_step_t'] * 1000:g} mT, "
                        f"tolerance {params['point_tolerance_t'] * 1000:g} mT, "
                        f"stable for {params['point_hold_s']:g} s."
                        "\nField is sampled before and after each exposure; "
                        "it is not continuously monitored during rotation or exposure.")
        if params.get("apply_voltages"):
            try:
                has_bias = bool(self._smu.has_vbias())
            except (AttributeError, TypeError):
                has_bias = True
            if not has_bias:
                summary += "\nVbias not connected — bias rows will be skipped."
        if QMessageBox.question(self, "Arm MCD", summary) != QMessageBox.StandardButton.Yes:
            self._magnet.release_exclusive("mcd")
            return
        if params.get("paired_backend"):
            try:
                self._lf6.validate_station_pair(params["paired_backend"], params["paired_recipes"])
            except (ValueError, RuntimeError) as exc:
                self._magnet.release_exclusive("mcd")
                QMessageBox.warning(self, "Dual detector setup", str(exc))
                return
        sensor_options = {"backends": ["lightfield"]} if params.get("paired_backend") else {}
        if not ensure_sensor_readout(self, self._lf6, mode="1d", **sensor_options):
            self._magnet.release_exclusive("mcd")
            return
        params["sensor_readout_intents"] = deepcopy(getattr(self._lf6, "sensor_readout_intents", {}))
        self._save_config_from_ui()
        self._last_run_params = dict(params)
        try:
            run_root = self._current_output_dir(params) if hasattr(self, "_current_output_dir") else Path(params["base_output_dir"]) / _safe_name(params["sample_id"]) / _safe_name(params.get("subfolder", "mcd"))
            self._experiment_run = ExperimentMetadataService(run_root).begin(
                "mcd_aps100", params["sample_id"], output_dir=run_root, settings=params,
                instruments=instrument_inventory(lightfield=self._lf6, magnet=self._magnet,
                                                 rotation=self._rotation, smu=self._smu)
            )
            self._experiment_run.record_event(
                "plan_requested", plan_id="mcd-aps100-plan-1",
                plan_summary={"condition_count": len(params.get("conditions", [])),
                              "leg_count": len(params.get("legs", []))},
            )
            bind_lightfield_metadata(self._lf6, self._experiment_run)
        except Exception as exc:
            QMessageBox.critical(self, "Metadata error", f"Experiment metadata could not be created; run blocked.\n\n{exc}")
            self._magnet.release_exclusive("mcd")
            return
        self._worker = _ContinuousMCDWorker(
            params, self._magnet, self._lf6, self._rotation, self._smu,
            metadata_run=self._experiment_run,
        )
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.log.connect(self._append_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.spectrum.connect(self._on_spectrum)
        self._worker.spectral_axis.connect(self._set_plot_axis_unit)
        self._worker.error.connect(self._on_run_error)
        self._worker.finished.connect(self._on_run_finished)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._on_run_thread_finished)
        self._thread.finished.connect(self._thread.deleteLater)
        self._set_running(True)
        self._log.clear()
        self._thread.start()

    @Slot()
    def _stop_run(self) -> None:
        if getattr(self, "_sensor_preflight_pending", False):
            self._sensor_preflight_cancelled = True
            abort = getattr(self._lf6, "abort_acquisition", None)
            if getattr(self._lf6, "sensor_preflight_pending", False) and callable(abort):
                abort()
            return
        if self._worker is not None:
            self._worker.request_stop()
        self._magnet.pause()
        self._stop_btn.setEnabled(False)
        self._run_status.setText("Stopping and pausing APS100…")

    @Slot(float, float, int, int)
    def _on_progress(
        self,
        field_t: float,
        percent: float,
        condition_index: int,
        condition_count: int,
    ) -> None:
        self._progress.setValue(round(percent * 10.0))
        self._current_field.setText(f"{field_t:+.6f} T")
        if condition_count > 1:
            self._run_status.setText(
                f"Cond {condition_index}/{condition_count} — "
                f"{field_t:+.6f} T — {percent:.1f}%"
            )
        else:
            self._run_status.setText(f"{field_t:+.6f} T — {percent:.1f}%")

    @Slot(object, object, str, float)
    def _on_spectrum(self, wl, counts, label: str, field_t: float) -> None:
        curve = self._curve_a if label == "A" else self._curve_b
        curve.setData(np.asarray(wl), np.asarray(counts))
        self._current_field.setText(f"{field_t:+.6f} T")
        self._run_status.setText(f"Angle {label} acquired at {field_t:+.6f} T")

    @Slot(str)
    def _set_plot_axis_unit(self, axis_unit: str) -> None:
        if axis_unit != self._plot_axis_unit:
            self._curve_a.clear()
            self._curve_b.clear()
            self._plot.setLabel("bottom", "Pixel" if axis_unit == "pixel" else "Wavelength",
                                units="" if axis_unit == "pixel" else "nm")
            self._plot_axis_unit = axis_unit

    @Slot(str)
    def _on_run_error(self, message: str) -> None:
        self._show_log_chk.setChecked(True)
        self._append_log(f"ERROR: {message}")
        self._run_status.setText("Error — APS100 pause requested")

    @Slot(object)
    def _on_run_finished(self, result: dict) -> None:
        if result.get("metadata_status") == "failed" or result.get("metadata_error"):
            self._run_status.setText("Metadata finalization failed — check log")
        elif result.get("error"):
            self._run_status.setText("Error — check log and APS100")
        elif result.get("stopped"):
            self._run_status.setText("Stopped — APS100 paused")
        elif result.get("csv_path"):
            self._run_status.setText(f"Completed: {result['csv_path']}")
        else:
            self._run_status.setText("Finished")
        self._magnet.release_exclusive("mcd")
        self._magnet.refresh_snapshot()
        if result.get("metadata_error"):
            self._run_status.setText("Metadata finalization failed — check log")
            self._append_log(f"Metadata finalization error: {result['metadata_error']}")
            QMessageBox.critical(self, "Metadata error", str(result["metadata_error"]))

    @Slot()
    def _on_run_thread_finished(self) -> None:
        self._worker = None
        self._thread = None
        self._set_running(False)

    def _set_running(self, running: bool) -> None:
        safe_enabled = not running and not self._safe_magnet_operation_active
        self._run_btn.setEnabled(safe_enabled and not self._externally_busy)
        self._stop_btn.setEnabled(running)
        self._disconnect_btn.setEnabled(safe_enabled)
        self._driven_btn.setEnabled(safe_enabled)
        self._persistent_btn.setEnabled(safe_enabled)
        self._safe_move_btn.setEnabled(safe_enabled)
        self._safe_zero_btn.setEnabled(safe_enabled)
        self.run_state_changed.emit(bool(running))

    def set_externally_busy(self, busy: bool) -> None:
        """Narrow integration hook for cross-MCD shared-instrument exclusion."""
        self._externally_busy = bool(busy)
        self._run_btn.setEnabled(self._worker is None and not self._externally_busy
                                 and not self._safe_magnet_operation_active)

    def _append_log(self, message: str) -> None:
        self._log.appendPlainText(str(message))

    def _save_config_from_ui(self) -> None:
        cfg.mcd.start_field_t = self._start_t.value()
        cfg.mcd.stop_field_t = self._stop_t.value()
        cfg.mcd.sample_id = self._sample_id.text().strip()
        cfg.mcd.point = self._point.text().strip()
        cfg.mcd.condition_label = self._condition.text().strip()
        cfg.mcd.temperature = self._temperature.text().strip()
        cfg.mcd.measurement_mode = self._mode.currentText()
        cfg.mcd.laser_nm = self._laser.text().strip()
        cfg.mcd.power_uw = self._power.text().strip()
        cfg.mcd.power_coefficient = self._power_coefficient.value()
        cfg.mcd.decimal_style = "dot"
        cfg.mcd.filename_parts = [
            key
            for key, checkbox in self._filename_part_checks.items()
            if checkbox.isChecked()
        ]
        cfg.mcd.rotator = self._rotator.currentText()
        cfg.mcd.angle_a_deg = self._angle_a.value()
        cfg.mcd.angle_b_deg = self._angle_b.value()
        cfg.mcd.rotation_settle_s = self._rotation_settle.value()
        cfg.mcd.sweep_mode = self._sweep_mode.currentData() or "one_way"
        conditions = self._condition_rows()
        cfg.mcd.conditions = conditions
        first = next(
            (c for c in conditions if c["enabled"]),
            conditions[0] if conditions else {},
        )
        cfg.mcd.vbg_v = float(first.get("vbg_v", 0.0))
        cfg.mcd.vtg_v = float(first.get("vtg_v", 0.0))
        cfg.mcd.vbias_v = float(first.get("vbias_v", 0.0))
        cfg.mcd.gate_ratio = self._gate_ratio.value()
        cfg.mcd.gate_vtg_factor = self.gate_vtg_factor.value()
        cfg.mcd.gate_vbg_factor = self.gate_vbg_factor.value()
        cfg.mcd.initial_voltage_settle_s = self._initial_voltage_settle.value()
        cfg.mcd.voltage_settle_s = self._voltage_settle.value()
        if self._local_exposure.capability is None:
            cfg.lf6.exposure_ms = self._exposure.value()
        cfg.lf6.center_nm = self._center.value()
        cfg.lf6.accumulations = self._frames.value()
        try:
            cfg.save()
        except Exception as exc:
            self._append_log(f"Configuration save warning: {exc}")

    def capture_session_state(self) -> dict:
        return {
            "sample_id": self._sample_id.text(),
            "point": self._point.text(),
            "start_t": self._start_t.value(),
            "stop_t": self._stop_t.value(),
            "angle_a_deg": self._angle_a.value(),
            "angle_b_deg": self._angle_b.value(),
            "rotator": self._rotator.currentText(),
            "sweep_mode": self._sweep_mode.currentData(),
            "acquisition_mode": self._acquisition_mode.currentData(),
            "alternate_ab_order": self.alternate_ab_order.isChecked(),
            "point_step_mt": self._point_step_mt.value(),
            "point_tolerance_mt": self._point_tolerance_mt.value(),
            "point_hold_s": self._point_hold_s.value(),
            "condition_label": self._condition.text(),
            "temperature": self._temperature.text(),
            "measurement_mode": self._mode.currentText(),
            "laser_nm": self._laser.text(),
            "power_uw": self._power.text(),
            "power_coefficient": self._power_coefficient.value(),
            "filename_parts": [
                key for key, checkbox in self._filename_part_checks.items()
                if checkbox.isChecked()
            ],
            "center_nm": self._center.value(),
            **self._local_exposure.capture_session_fields(),
            "frames": self._frames.value(),
            "gate_ratio": self._gate_ratio.value(),
            "gate_vtg_factor": self.gate_vtg_factor.value(),
            "gate_vbg_factor": self.gate_vbg_factor.value(),
            "initial_voltage_settle_s": self._initial_voltage_settle.value(),
            "voltage_settle_s": self._voltage_settle.value(),
            "start_settle_s": self._start_settle.value(),
            "splitter_sizes": [int(v) for v in self._splitter.sizes()],
            "plot_log_sizes": [int(v) for v in self._plot_log_splitter.sizes()],
            "log_visible": self._show_log_chk.isChecked(),
            "spectrum_visible": bool(self._show_spectrum_chk.isChecked()),
            "conditions": self._condition_rows_raw(),
            "safe_target_t": self._safe_target.value(),
            "safe_final_mode": self._safe_final_mode.currentData(),
            "safe_settle_s": self._safe_settle.value(),
            "safe_zero_leads": self._zero_leads.isChecked(),
            "gate_entry_mode": self._gate_entry_mode.currentData(),
            "gate_entry_a": self._gate_entry_a.text(),
            "gate_entry_b": self._gate_entry_b.text(),
            "gate_entry_vbias": self._gate_entry_vbias.value(),
            "bias2_entry": self._bias2_entry.settings(),
            "bias2_values": self._bias2_values.text(),
            "gate_entry_expansion": self._gate_entry_expansion.currentData(),
        }

    def apply_saved_experiment_settings(self, settings: dict, *, keys_only: bool = False) -> dict:
        allowed = {
            "acquisition_mode": lambda v: self._acquisition_mode.setCurrentIndex(max(0, self._acquisition_mode.findData(v))),
            "alternate_ab_order": lambda v: self.alternate_ab_order.setChecked(bool(v)),
            "point_step_t": lambda v: self._point_step_mt.setValue(float(v) * 1000.0),
            "point_tolerance_t": lambda v: self._point_tolerance_mt.setValue(float(v) * 1000.0),
            "point_hold_s": lambda v: self._point_hold_s.setValue(float(v)),
            "start_t": lambda v: self._start_t.setValue(float(v)),
            "stop_t": lambda v: self._stop_t.setValue(float(v)),
            "center_nm": lambda v: self._center.setValue(float(v)),
            "exposure_ms": lambda v: self._local_exposure.restore_session_fields({"exposure_ms": float(v)}),
            "frames": lambda v: self._frames.setValue(int(v)),
            "gate_ratio": lambda v: self._gate_ratio.setValue(float(v)),
            "gate_vtg_factor": lambda v: self.gate_vtg_factor.setValue(float(v)),
            "gate_vbg_factor": lambda v: self.gate_vbg_factor.setValue(float(v)),
            "initial_voltage_settle_s": lambda v: self._initial_voltage_settle.setValue(float(v)),
            "voltage_settle_s": lambda v: self._voltage_settle.setValue(float(v)),
        }
        if keys_only:
            return {"supported_keys": ["paired_recipes", *allowed]}
        if "acquisition_mode" in settings and "alternate_ab_order" not in settings:
            self.alternate_ab_order.setChecked(True)
        self._pair_controls.restore_measurement_mode(settings.get("paired_recipes"))
        skipped = []
        for key, value in dict(settings or {}).items():
            if key == "paired_recipes":
                continue
            setter = allowed.get(key)
            if setter is None:
                skipped.append(key)
                continue
            try:
                setter(value)
            except Exception:
                skipped.append(key)
        return {"applied": [k for k in settings if k not in skipped], "skipped": skipped}

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        for key, widget in (
            ("sample_id", self._sample_id), ("point", self._point),
            ("condition_label", self._condition),
            ("temperature", self._temperature), ("laser_nm", self._laser),
            ("power_uw", self._power),
        ):
            value = state.get(key)
            if isinstance(value, str):
                widget.setText(value)
        for key, widget in (("start_t", self._start_t), ("stop_t", self._stop_t),
                            ("power_coefficient", self._power_coefficient),
                            ("angle_a_deg", self._angle_a), ("angle_b_deg", self._angle_b),
                            ("center_nm", self._center),
                            ("gate_ratio", self._gate_ratio),
                            ("gate_vtg_factor", self.gate_vtg_factor),
                            ("gate_vbg_factor", self.gate_vbg_factor),
                            ("initial_voltage_settle_s", self._initial_voltage_settle),
                            ("voltage_settle_s", self._voltage_settle)):
            try:
                if key in state:
                    widget.setValue(float(state[key]))
            except (TypeError, ValueError):
                pass
        try:
            if "frames" in state:
                self._frames.setValue(int(state["frames"]))
        except (TypeError, ValueError):
            pass
        for key, combo in (("rotator", self._rotator), ("measurement_mode", self._mode)):
            value = state.get(key)
            if isinstance(value, str) and combo.findText(value) >= 0:
                combo.setCurrentText(value)
        for key, widget in (("point_step_mt", self._point_step_mt), ("point_tolerance_mt", self._point_tolerance_mt), ("point_hold_s", self._point_hold_s)):
            if key in state:
                try:
                    widget.setValue(float(state[key]))
                except (TypeError, ValueError):
                    pass
        acquisition_mode = self._acquisition_mode.findData(state.get("acquisition_mode"))
        if acquisition_mode >= 0:
            self._acquisition_mode.setCurrentIndex(acquisition_mode)
            self.alternate_ab_order.setChecked(bool(state.get("alternate_ab_order", True)))
        mode = state.get("sweep_mode")
        if mode is not None:
            index = self._sweep_mode.findData(mode)
            if index >= 0:
                self._sweep_mode.setCurrentIndex(index)
        parts = state.get("filename_parts")
        if isinstance(parts, list):
            selected = {str(value) for value in parts}
            for key, checkbox in self._filename_part_checks.items():
                checkbox.setChecked(key in selected)
        if isinstance(state.get("spectrum_visible"), bool):
            self._show_spectrum_chk.setChecked(state["spectrum_visible"])
        if isinstance(state.get("conditions"), list):
            self._seed_condition_table(state["conditions"])
            self._update_condition_editable()
            self._update_coordinates_and_filename()
        try:
            self._start_settle.setValue(float(state.get("start_settle_s", self._start_settle.value())))
        except (TypeError, ValueError):
            pass
        mode_index = self._safe_final_mode.findData(state.get("safe_final_mode"))
        if mode_index >= 0:
            self._safe_final_mode.setCurrentIndex(mode_index)
        try:
            self._safe_target.setValue(
                float(state.get("safe_target_t", self._safe_target.value()))
            )
            self._safe_settle.setValue(
                float(state.get("safe_settle_s", self._safe_settle.value()))
            )
        except (TypeError, ValueError):
            pass
        if isinstance(state.get("safe_zero_leads"), bool):
            self._zero_leads.setChecked(state["safe_zero_leads"])
        gate_mode = state.get("gate_entry_mode")
        if gate_mode is not None:
            index = self._gate_entry_mode.findData(gate_mode)
            if index >= 0:
                self._gate_entry_mode.setCurrentIndex(index)
        for key, widget in (("gate_entry_a", self._gate_entry_a), ("gate_entry_b", self._gate_entry_b)):
            if isinstance(state.get(key), str):
                widget.setText(state[key])
        try:
            if "gate_entry_vbias" in state:
                self._gate_entry_vbias.setValue(float(state["gate_entry_vbias"]))
            self._bias2_entry.set_settings(state.get("bias2_entry", {}))
            self._bias2_values.setText(str(state.get("bias2_values", "")))
        except (TypeError, ValueError):
            pass
        expansion = state.get("gate_entry_expansion")
        if expansion is not None:
            index = self._gate_entry_expansion.findData(expansion)
            if index >= 0:
                self._gate_entry_expansion.setCurrentIndex(index)
        sizes = state.get("splitter_sizes")
        if isinstance(sizes, (list, tuple)) and len(sizes) == 2:
            try:
                self._splitter.setSizes([int(sizes[0]), int(sizes[1])])
            except (TypeError, ValueError):
                pass
        plot_log_sizes = state.get("plot_log_sizes")
        if isinstance(plot_log_sizes, (list, tuple)) and len(plot_log_sizes) == 2:
            try:
                self._plot_log_splitter.setSizes(
                    [int(plot_log_sizes[0]), int(plot_log_sizes[1])]
                )
            except (TypeError, ValueError):
                pass
        self._show_log_chk.setChecked(bool(state.get("log_visible", not self._show_spectrum_chk.isChecked())))
        if self._show_log_chk.isChecked() and self._plot_log_splitter.sizes()[1] < 80:
            self._plot_log_splitter.setSizes([520, 140])
        self._local_exposure.restore_session_fields(state)

    def shutdown(self, timeout_ms: int = 30_000) -> bool:
        """Stop an active run and wait until its worker no longer owns hardware."""
        if self._worker is not None:
            self._worker.request_stop()
            self._magnet.pause()
        thread = self._thread
        if thread is not None and thread.isRunning():
            thread.quit()
            return bool(thread.wait(max(0, int(timeout_ms))))
        return True
