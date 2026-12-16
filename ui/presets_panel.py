# ui/presets_panel.py
# ──────────────────────────────────────────────────────────────────────────────
# Presets sweep panel.
#
# Loop table changes (vs original):
#   - "Parameter" column is now a QComboBox dropdown (not free text).
#   - "Level" renamed to "Group".
#   - Three loop modes selected via combobox above the table:
#       Synchronize  – each enabled row = its own loop level, nested from top
#                      to bottom (row 1 = outermost, row 2 = next inner, …).
#                      Result is a Cartesian product.
#       Zip          – all enabled rows are zipped together (must have equal
#                      number of values).
#       Customized   – user assigns a Group number per row.  Rows with the
#                      same Group are zipped; Groups are producted (same
#                      as the old Level system).
#   - Group column hidden in Synchronize and Zip modes; visible in Customized.
#
# Batch table changes:
#   - Column order: Run | When | MeasurePower | condition_label | repeat |
#     frames | Vbg_start | Vbg_stop | Vtg_start | Vtg_stop |
#     Vbias_start | Vbias_stop
#   - Column widths tuned so important fields are always visible.
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

from ui.style_roles import set_style_role

import bisect
import itertools
import json
import math
import re
import sys
import time
import threading
import traceback
import uuid
from copy import deepcopy
from contextlib import nullcontext
from ui.sensor_readout_preflight import ensure_sensor_readout
from collections import Counter
from functools import lru_cache, wraps
from types import MappingProxyType
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from PySide6.QtCore import Qt, QThread, QObject, Signal, Slot, QTimer, QItemSelection, QItemSelectionModel, QSignalBlocker, QRect
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QSplitter,
    QGroupBox, QLabel, QPushButton, QLineEdit, QTabWidget,
    QTableWidget, QTableWidgetItem, QHeaderView,
    QProgressBar, QTextEdit, QSizePolicy, QFormLayout,
    QCheckBox, QAbstractItemView, QComboBox, QFrame, QToolButton,
    QCompleter, QAbstractItemDelegate, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QMessageBox, QDoubleSpinBox, QSpinBox,
    QAbstractSpinBox, QMenu, QScrollArea, QRadioButton, QButtonGroup, QInputDialog,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.config import ATTO1000_BACKENDS, ATTO1000_STATION_ID, cfg
from app.optical_station import EXIT_SWITCH_ALLOWANCE_S, validate_atto1000_scan_backends
from utils.numeric_sequences import (
    MAX_SEQUENCE_VALUES, NUMERIC_SEQUENCE_HELP, parse_numeric_sequence,
)
from app.lightfield_metadata import bind_lightfield_metadata, set_lightfield_context
from app.dual_gate_metadata import DualGateFileMetadata
from app.paired_spectra import PAIRED_STATION_ID
from app.paired_spectrum_files import PairedSpectrumFiles
from app.experiment_metadata import ExperimentMetadataService, instrument_inventory
from app.power_reading import power_correction_factor, read_power
from app.run_time_estimate import RunTimeEstimate
from ui.workflow_sections import divide_grid_fields, inline_divider
from ui.table_layout import batch_table_updates, fit_table_columns
from ui.signal_connections import SignalConnections
from ui.local_exposure import local_detector_identity
from utils.local_exposure import local_exposure
from utils.hardware_incidents import (
    HardwareIncidentRecorder,
    build_hardware_incident,
    incident_display_text,
)
from utils.when_condition import (
    evaluate_when_expression,
    validate_when_expression,
)
from app.devices.stage_profiles import get_linear_stage_profile
from app.devices.spectrum_alignment import (
    align_wavelengths_to_image,
    align_wavelengths_to_intensities,
    validate_local_pixel_axis,
)
from app.devices.winusb_ingaas import LocalWinUSBScanCancelled
from utils.filename_builder import (
    sample_folder_name,
    FilenameContext,
    PART_SPECS,
    build_base_filename,
    build_condition_display_label,
    build_filename_tokens,
    build_part_values,
    clean_condition_label,
    make_unique_stem,
    resolve_power_uw,
)
from utils.mcd_common import (
    mcd_coordinates as _mcd_coordinates,
    vtg_vbg_from_doping_efield as _vtg_vbg_from_doping_efield,
    resolve_condition_line as _resolve_mcd_condition_line,
)


def resolve_mcd_gate_condition(condition, ratio):
    """Compatibility facade for the shared D/F gate equations."""
    return _resolve_mcd_condition_line(condition, ratio)
from ui.preview_widget import create_run_plan_preview
from ui.dual_gate_spectrum_viewer import DualGateSpectrumViewer
from ui.setup_sequence_editor import SetupSequenceDialog
from ui.loop_run_selection import LoopRunSelections, RunSelectionCombo, LoopSelectionDialog
from utils.dual_gate_preview import load_last_dual_gate_acquisition
from utils.spectral_axis import spectrum_column_headers
from ui.dual_gate_plan_build import PlanBuildThread

# ── Schema constants ───────────────────────────────────────────────────────────

# Ordered list of selectable loop parameters (shown in dropdown).
LOOP_PARAMS = [
    "Center Wavelength (nm)",
    "Exposure Time (ms)",
    "Accumulations (EPF)",
    "Rotation1 Angle (deg)",
    "Rotation2 Angle (deg)",
    "Stage Position",
    "Measurement setup",
]
_SETUP_PARAM = "Measurement setup"
_LIVE_DRAFT_SPECTRA_LIMIT = 2_000
_PLAN_CONTEXT_LIMIT = 100_000
_PLAN_TASK_LIMIT = 100_000
_ASYNC_PLAN_THRESHOLD = _LIVE_DRAFT_SPECTRA_LIMIT
_PLAN_BUILD_CONTEXT = threading.local()
_SETUP_LABELS = {
    "lightfield": "PIXIS",
    "winspec_ingaas": "WinSpec",
    "andor_ingaas": "Andor InGaAs",
    "andor_si": "Andor Silicon",
    "pixis_andor_ingaas": "PIXIS + Andor InGaAs",
    "pixis_andor_si": "PIXIS + Andor Silicon",
}
_PAIRED_SETUPS = {"pixis_andor_si": "andor_si", "pixis_andor_ingaas": "andor_ingaas"}
_SPECTROMETER_PARAMS = ("Center Wavelength (nm)", "Exposure Time (ms)", "Accumulations (EPF)")
_ANDOR_PARAMS = tuple(f"Andor {parameter}" for parameter in _SPECTROMETER_PARAMS)
# attoDRY1000 measures PIXIS and InGaAs one after the other. Its loop table
# uses the same second value column; the stored records are named "InGaAs ...".
_INGAAS_PARAMS = tuple(f"InGaAs {parameter}" for parameter in _SPECTROMETER_PARAMS)
_RECIPE_PARAMS = (_SETUP_PARAM, *_SPECTROMETER_PARAMS, *_ANDOR_PARAMS, *_INGAAS_PARAMS)
# With a PIXIS + Andor setup the loop table shows one row per optical
# parameter and a second value column for the Andor. The stored loop keeps one
# record per detector parameter, so planning and saved recipes are unchanged.
_ANDOR_COLUMN = 5
_ANDOR_TWINS = dict(zip(_SPECTROMETER_PARAMS, _ANDOR_PARAMS))
_INGAAS_TWINS = dict(zip(_SPECTROMETER_PARAMS, _INGAAS_PARAMS))
_ALL_TWIN_FAMILIES = (_ANDOR_TWINS, _INGAAS_TWINS)
_EXIT_SWITCH_ALLOWANCE_S = EXIT_SWITCH_ALLOWANCE_S
_LOOP_ROW_ID_ROLE = Qt.ItemDataRole.UserRole + 92
# Stage, rotation and setup rows are not per detector: their Andor cell says so.
_SHARED_VALUE_TEXT = "same for both detectors"
_INGAAS_EMPTY_TIP = "Empty: InGaAs uses the PIXIS values"


def _setup_choices() -> dict:
    if cfg.lf6.station_id == ATTO1000_STATION_ID:
        return {backend: _SETUP_LABELS[backend] for backend in ATTO1000_BACKENDS}
    return {backend: label for backend, label in _SETUP_LABELS.items()
            if backend not in _PAIRED_SETUPS or cfg.lf6.station_id == PAIRED_STATION_ID}


def _requested_setups(schedule) -> set:
    return {_setup_backend(task["ctx"][_SETUP_PARAM])
            for task in schedule if _SETUP_PARAM in task["ctx"]}


def _physical_setups(requested) -> set:
    paired = set(requested).intersection(_PAIRED_SETUPS)
    return set(requested).difference(paired).union(
        ("lightfield", *(_PAIRED_SETUPS[setup] for setup in paired)) if paired else ())


def _scan_station_issue(requested, *, active_backend=None) -> str:
    try:
        validate_atto1000_scan_backends(cfg.lf6.station_id, active_backend, requested)
    except ValueError as exc:
        return str(exc)
    if cfg.lf6.station_id != PAIRED_STATION_ID and set(requested).intersection(_PAIRED_SETUPS):
        return "Concurrent PIXIS + Andor measurement setups require the AttoDRY2100 station."
    return ""


def _setup_backend(value: Any) -> str:
    aliases = {"pixis": "lightfield", "lightfield": "lightfield",
               "lightfield + pixis": "lightfield", "winspec": "winspec_ingaas",
               "winspec_ingaas": "winspec_ingaas", "lightfield + winspec": "winspec_ingaas",
               "andor_ingaas": "andor_ingaas", "andor ingaas": "andor_ingaas",
               "andor_si": "andor_si", "andor si": "andor_si", "andor silicon": "andor_si"}
    token = str(value).strip().lower()
    backend = aliases.get(token, _PAIR_SETUP_ALIASES.get(token))
    if backend is None:
        raise ValueError(f"Unknown measurement setup '{value}'. Use {', '.join(_setup_choices().values())}.")
    return backend


_PAIR_SETUP_ALIASES = {token: setup for setup in _PAIRED_SETUPS
                       for token in (setup, _SETUP_LABELS[setup].lower())}


def _resolve_sequential_detector_ctx(ctx: Dict[str, Any], setup: Any = None) -> Dict[str, Any]:
    """Turn a context with InGaAs twin values into an ordinary single-detector one.

    A WinSpec (InGaAs) step uses its InGaAs values in place of the base
    parameters; a PIXIS step ignores them. No ``InGaAs ...`` key is returned.
    ``setup`` names the step's setup when ``ctx`` is only part of a context.
    """
    if not any(key in ctx for key in _INGAAS_PARAMS):
        return ctx
    resolved = {key: value for key, value in ctx.items() if key not in _INGAAS_PARAMS}
    if setup is None:
        setup = ctx.get(_SETUP_PARAM)
    if setup is not None and _setup_backend(setup) == "winspec_ingaas":
        for parameter, twin in _INGAAS_TWINS.items():
            if twin in ctx:
                resolved[parameter] = ctx[twin]
    return resolved


def _count_setup_switches(schedule: Sequence[Dict[str, Any]]) -> int:
    """Number of times consecutive tasks change measurement setup."""
    switches, previous = 0, None
    for task in schedule:
        ctx = task.get("ctx", {})
        if _SETUP_PARAM not in ctx:
            continue
        setup = _setup_backend(ctx[_SETUP_PARAM])
        switches += previous is not None and setup != previous
        previous = setup
    return switches


def _exit_switch_boundaries(schedule: Sequence[Dict[str, Any]]) -> List[int]:
    """Completed-point counts at which the next task switches setup."""
    boundaries, previous, points = [], None, 0
    for task in schedule:
        ctx = task.get("ctx", {})
        if _SETUP_PARAM in ctx:
            setup = _setup_backend(ctx[_SETUP_PARAM])
            if previous is not None and setup != previous:
                boundaries.append(points)
            previous = setup
        row = task["row"]
        points += max(int(row.get("repeat", 1) or 1), 1) * _sweep_point_count(row)
    return boundaries


def _exit_switch_allowance_s(boundaries: Sequence[int], done_points: int) -> float:
    """Allowance for the exit switches still ahead of ``done_points``."""
    return _EXIT_SWITCH_ALLOWANCE_S * (len(boundaries) - bisect.bisect_left(boundaries, done_points))


def _validate_setup_group(active: Sequence[tuple]) -> dict:
    """Validate optical values; ordinary loop groups determine pairing/products."""
    setup_count = sum(str(parameter) == _SETUP_PARAM for _, parameter, _, _ in active)
    uses_andor_params = any(parameter in _ANDOR_PARAMS for _, parameter, _, _ in active)
    uses_ingaas_params = any(parameter in _INGAAS_PARAMS for _, parameter, _, _ in active)
    ingaas_message = "InGaAs loop parameters require a Measurement setup row with both PIXIS and WinSpec."
    if not setup_count:
        if uses_andor_params:
            raise ValueError("Andor loop parameters require a concurrent PIXIS + Andor setup.")
        if uses_ingaas_params:
            raise ValueError(ingaas_message)
        return {}
    if setup_count != 1:
        raise ValueError("Use one Measurement setup row with comma-separated setups.")
    optics = [(str(parameter), raw) for _, parameter, raw, _ in active if str(parameter) in _RECIPE_PARAMS]
    if len({parameter for parameter, _ in optics}) != len(optics):
        raise ValueError("Each optical parameter must appear once in the setup recipe.")
    parsed = {}
    for parameter, raw in optics:
        values = _parse_values(str(raw), parameter)
        if not values:
            raise ValueError(f"Enter values for {parameter} in the setup recipe.")
        parsed[parameter] = values
    if uses_andor_params and not set(parsed[_SETUP_PARAM]).intersection(_PAIRED_SETUPS):
        raise ValueError("Andor loop parameters require a concurrent PIXIS + Andor setup.")
    if uses_ingaas_params:
        setups = set(parsed[_SETUP_PARAM])
        if setups.intersection(_PAIRED_SETUPS):
            raise ValueError("InGaAs loop parameters cannot be combined with a PIXIS + Andor setup.")
        if cfg.lf6.station_id != ATTO1000_STATION_ID:
            raise ValueError("InGaAs loop parameters are only available on the attoDRY1000 station.")
        if not {"lightfield", "winspec_ingaas"} <= setups:
            raise ValueError(ingaas_message)
    return parsed


def _setup_readiness_issues(controller, schedule, requested=None) -> List[str]:
    if requested is None:
        requested = _requested_setups(schedule)
    station_issue = _scan_station_issue(requested, active_backend=getattr(controller, "backend", ""))
    if station_issue:
        return [station_issue]
    status = getattr(controller, "capture_status", {})
    if isinstance(status, dict) and status.get("recovery_required"):
        return ["LightField acquisition stalled; disconnect and reconnect after the hardware call returns."]
    if isinstance(status, dict) and status.get("active"):
        return ["Wait for the current LightField acquisition to finish before starting another run."]
    missing = _physical_setups(requested) - set(getattr(controller, 'connected_backends', ()))
    return (["Connect all requested setups before running: " + ", ".join(_SETUP_LABELS[b] for b in sorted(missing))]
            if missing else [])

_LOOP_PARAM_DISPLAY = {
    "Rotation1 Angle (deg)": "RotIn Angle (deg)",
    "Rotation2 Angle (deg)": "RotOut Angle (deg)",
}

# Loop table columns.  Group is hidden in Synchronize/Zip modes.
LOOP_SCHEMA = ["Enable", "Parameter", "Values", "Group"]

# Batch table columns – important filter/flag columns first.
BATCH_SCHEMA = [
    "Run", "When", "MeasurePower",
    "condition_label", "repeat", "frames",
    "Vbg_start", "Vbg_stop", "Vtg_start", "Vtg_stop",
    "Vbias_start", "Vbias_stop",
    "bias2_mode", "Vbias2_start", "Vbias2_stop", "bias2_offset_v",
]

# Source-drain bias columns stay visible; blank values still mean skip.
_VBIAS_COLUMNS = ("Vbias_start", "Vbias_stop")

_BATCH_BOOL_COLUMNS = {"Run", "MeasurePower"}
_BATCH_INT_COLUMNS = {"repeat", "frames"}
_BATCH_FLOAT_COLUMNS = {"Vbg_start", "Vbg_stop", "Vtg_start", "Vtg_stop", "Vbias_start", "Vbias_stop", "Vbias2_start", "Vbias2_stop", "bias2_offset_v"}


# Loop mode labels and their tooltips.
LOOP_MODES = {
    "Synchronize": (
        "Each enabled row is a separate loop level.\n"
        "Row 1 = outermost loop, row 2 = inner, …\n"
        "Result: Cartesian product of all enabled parameters."
    ),
    "Zip": (
        "All enabled rows are iterated together in lockstep.\n"
        "All must have the same number of values.\n"
        "Result: N sequences where N = number of values per row."
    ),
    "Customized": (
        "Rows with the same Group number are zipped together.\n"
        "Different Groups form a Cartesian product.\n"
        "Shows the Group column for manual assignment."
    ),
}

ACQUISITION_GROUPINGS = {
    "loop_first": "At each loop setting, run all batch rows",
    "batch_first": "For each batch row, run all loop settings",
}

# A nested execution order is intentionally represented as data rather than as
# another copy of the loop/batch tables.  This keeps saved plans portable and
# lets the preview, counters, and worker consume one resolved schedule.
EXECUTION_ORDER_KINDS = ("group", "conditions", "points")
_EXECUTION_ORDER_VERSION = 1

_INVALID_CHARS = r'<>:"/\|?*'

# ── Default table contents ─────────────────────────────────────────────────────

_DEFAULT_LOOP = pd.DataFrame([
    {"Enable": True,  "Parameter": "Center Wavelength (nm)", "Values": "860",  "Group": 1},
    {"Enable": False, "Parameter": "Exposure Time (ms)",     "Values": "2000", "Group": 1},
    {"Enable": False, "Parameter": "Accumulations (EPF)",    "Values": "1",    "Group": 1},
    {"Enable": False, "Parameter": "Rotation1 Angle (deg)",  "Values": "0",    "Group": 2},
    {"Enable": False, "Parameter": "Rotation2 Angle (deg)",  "Values": "0",    "Group": 2},
    {"Enable": False, "Parameter": "Stage Position",         "Values": "0",    "Group": 2},
])

_DEFAULT_BATCH = pd.DataFrame([{
    "Run": True, "When": "", "MeasurePower": False,
    "condition_label": "baseline", "repeat": 1, "frames": 1,
    "Vbg_start": 0.0, "Vbg_stop": 0.0,
    "Vtg_start": 0.0, "Vtg_stop": 0.0,
    "Vbias_start": "", "Vbias_stop": "",
    "bias2_mode": "off", "Vbias2_start": "", "Vbias2_stop": "", "bias2_offset_v": "",
}])


# ── Pure data helpers ──────────────────────────────────────────────────────────

def _to_bool(x) -> bool:
    if isinstance(x, bool): return x
    if isinstance(x, str):  return x.strip().lower() in ("true", "1", "yes", "x", "\u2713")
    try: return bool(int(x))
    except Exception: return False


def _sanitize(s: str) -> str:
    for ch in _INVALID_CHARS:
        s = s.replace(ch, "")
    return s.strip()


def _measurement_output_dir(root: Path, run_meta: Dict[str, Any]) -> Path:
    """Return the mode folder below one experiment output directory."""
    mode = str((run_meta or {}).get("measurement_mode", "")).strip().upper()
    return Path(root) / ("REF" if mode in {"REF", "REFERENCE"} else "PL")


def _experiment_output_files(root: Path) -> List[Path]:
    """List files directly in the experiment root and its two mode folders."""
    root = Path(root)
    files = [path for path in root.glob("*") if path.is_file()]
    for mode_dir in (root / "PL", root / "REF"):
        if mode_dir.exists():
            files.extend(path for path in mode_dir.glob("*") if path.is_file())
    return files


class _LoopRunLabels(Sequence[str]):
    """Format only picker rows requested by the bounded combo or list view."""

    def __init__(self, values, parameter, wavelength_peers=()):
        self._values = tuple(values)
        self._parameter = parameter
        self._peers = tuple(tuple(peer) for peer in wavelength_peers)
        self._counts = None

    def __len__(self):
        return len(self._values)

    def __getitem__(self, position):
        if isinstance(position, slice):
            return [self[index] for index in range(*position.indices(len(self)))]
        if position < 0:
            position += len(self)
        if not 0 <= position < len(self):
            raise IndexError(position)
        value = self._values[position]
        if self._parameter == _SETUP_PARAM:
            label = _SETUP_LABELS.get(value, str(value))
        else:
            label = str(int(value)) if float(value).is_integer() else str(value)
        for peers in self._peers:
            if position < len(peers):
                center = peers[position]
                label += f" · {str(int(center)) if float(center).is_integer() else str(center)} nm"
        if self._counts is None:
            self._counts = Counter(self._values)
        if self._counts[value] > 1:
            label += f" (#{position + 1})"
        return label


def _parse_values(s: str, param: str = "") -> Optional[List[Any]]:
    if not s or not str(s).strip():
        return None
    # Callers historically receive mutable lists. Keep cached values immutable
    # so a planner or value selector cannot change another caller's input.
    return list(_parsed_values(str(s).strip(), str(param)))


@lru_cache(maxsize=16)
def _parsed_values(raw: str, param: str) -> tuple:
    if param == _SETUP_PARAM:
        return tuple(_setup_backend(value) for value in raw.replace(';', ',').split(','))
    values = parse_numeric_sequence(raw)
    if param in (*_SPECTROMETER_PARAMS, *_ANDOR_PARAMS, *_INGAAS_PARAMS) and any(value <= 0 for value in values):
        raise ValueError(f"{param} requires finite positive values.")
    if param in (_SPECTROMETER_PARAMS[2], _ANDOR_PARAMS[2], _INGAAS_PARAMS[2]) and any(not value.is_integer() for value in values):
        raise ValueError(f"{param} requires positive integers.")
    return tuple(values)


_NUMERIC_VALUES_VERSION = 1


def _migrate_legacy_loop_values(state: dict) -> dict:
    """Keep old Loop point arrays intact when loading unversioned recipes."""
    if state.get("numeric_values_version"):
        return state
    state = deepcopy(state)
    for key in ("draft_loop", "applied_loop"):
        records = state.get(key)
        if not isinstance(records, list):
            continue
        for row in records:
            if not isinstance(row, dict) or row.get("Parameter") == _SETUP_PARAM:
                continue
            raw = str(row.get("Values", "")).strip()
            previous = _legacy_numeric_loop_values(raw, str(row.get("Parameter", "")))
            if not previous or not all(np.isfinite(value) for value in previous):
                continue  # Keep incomplete/invalid drafts available for repair.
            try:
                current = parse_numeric_sequence(raw)
            except ValueError:
                current = None
            if current != previous:
                row["Values"] = json.dumps(previous, allow_nan=False)
    state["numeric_values_version"] = _NUMERIC_VALUES_VERSION
    return state


def _legacy_numeric_loop_values(raw: str, param: str) -> Optional[List[float]]:
    """Read the pre-versioned syntax only for migration, never for new input."""
    raw_lower = raw.lower()
    paren_linspace = raw.startswith("(") and raw.endswith(")")
    linspace_mode = paren_linspace
    if raw_lower.startswith("linspace(") and raw.endswith(")"):
        raw = raw[len("linspace("):-1].strip()
        linspace_mode = True
    if paren_linspace:
        raw = raw[1:-1].strip()
    try:
        nums = [float(x.strip()) for x in raw.replace(";", ",").split(",") if x.strip()]
    except ValueError:
        return None
    if str(param).startswith("Stage Position") and linspace_mode and len(nums) == 3:
        a, b, n = nums
        if float(n).is_integer() and int(n) >= 2:
            if n > MAX_SEQUENCE_VALUES:
                return None
            with np.errstate(over="ignore", invalid="ignore"):
                return np.linspace(a, b, int(n)).tolist()
    return nums


def _normalize_loop(df: pd.DataFrame) -> pd.DataFrame:
    df = (df if isinstance(df, pd.DataFrame) else pd.DataFrame()).copy()
    if "_run_id" in df:
        df.attrs["loop_row_ids"] = df["_run_id"].tolist()
    for c in LOOP_SCHEMA:
        if c not in df.columns:
            df[c] = "" if c not in ("Group",) else 1
    df = df[LOOP_SCHEMA].reset_index(drop=True)
    df["Enable"] = df["Enable"].map(_to_bool)
    df["Group"]  = pd.to_numeric(df["Group"], errors="coerce").fillna(1).astype(int)
    return df


def _normalize_batch(df: pd.DataFrame) -> pd.DataFrame:
    df = (df if isinstance(df, pd.DataFrame) else pd.DataFrame()).copy()
    for c in BATCH_SCHEMA:
        if c not in df.columns:
            df[c] = ""
    df = df[BATCH_SCHEMA].reset_index(drop=True)
    df["Run"]          = df["Run"].map(_to_bool)
    df["MeasurePower"] = df["MeasurePower"].map(_to_bool)
    for c in ("repeat", "frames"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(1).astype(int)
    for c in ("Vbg_start", "Vbg_stop", "Vtg_start", "Vtg_stop"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    for c in ("Vbias_start", "Vbias_stop"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("Vbias2_start", "Vbias2_stop", "bias2_offset_v"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["bias2_mode"] = df["bias2_mode"].fillna("").astype(str).str.strip().str.lower().replace("", "off")
    df["When"] = df["When"].fillna("").astype(str)
    return df


def _when_ok(when_str: str, ctx: dict) -> bool:
    return evaluate_when_expression(when_str, ctx)


def _detector_exposure_ms(meta, ctx):
    setup = ctx.get(_SETUP_PARAM)
    if setup is not None:
        setup = _setup_backend(setup)
    else:
        setup = meta.get('active_detector_setup')
    generic = meta.get('spectrometer_defaults', {}).get(_SPECTROMETER_PARAMS[1], cfg.lf6.exposure_ms)
    default = meta.get('local_winusb_exposure_ms', generic) if setup == 'winspec_ingaas' else generic
    return ctx.get(_SPECTROMETER_PARAMS[1], default)


def _outer_ctx(ctx: dict) -> dict:
    out = dict(ctx)
    for k, v in list(ctx.items()):
        short = k.split("(")[0].strip().replace(" ", "_")
        if short not in out:
            out[short] = v
    return out


def _active_stage_profile():
    frozen = getattr(_PLAN_BUILD_CONTEXT, "stage_profile", None)
    if frozen is not None:
        return frozen
    return get_linear_stage_profile(getattr(cfg.stage, "backend", "elliptec"))


class _PlanBuildCancelled(Exception):
    pass


def _check_plan_build_cancelled():
    cancelled = getattr(_PLAN_BUILD_CONTEXT, "cancelled", None)
    if cancelled is not None and cancelled.is_set():
        raise _PlanBuildCancelled()


def _validate_stage_position_value(value: Any) -> float:
    profile = _active_stage_profile()
    pos = float(value)
    if not (profile.minimum_position <= pos <= profile.maximum_position):
        raise ValueError(
            f"Stage Position {pos:g} is outside the active {profile.display_name} range "
            f"({profile.minimum_position:g} to {profile.maximum_position:g} {profile.position_unit})."
        )
    return pos


def _plan_context_count(groups: Sequence[Dict[str, Any]]) -> int:
    count = 1
    for group in groups:
        count *= len(group["contexts"])
    return count


def _frame_records(frame):
    """Plain row mappings for the fixed scalar table schemas, without Series."""
    columns = tuple(frame.columns)
    return [dict(zip(columns, values)) for values in frame.to_numpy(dtype=object).tolist()]


def _validate_plan_budget(
    context_count: int,
    batch_df: pd.DataFrame,
    *,
    nested: bool = False,
    _enabled_rows: Optional[Sequence[dict]] = None,
) -> Dict[str, int]:
    """Bound planning work before products, repeat options or vectors allocate.

    When expressions are deliberately not evaluated: even rejected candidates
    cost planning time. Nested execution also visits the longest point range
    for every condition, including conditions with fewer actual points.
    """
    advice = "Reduce loop values, frames or repeats, or split the plan into smaller runs."
    if context_count > _PLAN_CONTEXT_LIMIT:
        raise ValueError(
            f"Combined plan has {context_count:,} loop contexts; the total limit is "
            f"{_PLAN_CONTEXT_LIMIT:,} (separate from the per-row value limit). {advice}"
        )
    rows = (_enabled_rows if _enabled_rows is not None
            else [row for row in _frame_records(batch_df) if _to_bool(row.get("Run", True))])
    counts = [(_sweep_point_count(row), max(int(row.get("repeat", 1) or 1), 1)) for row in rows]
    spectra = context_count * sum(frames * repeats for frames, repeats in counts)
    candidates = context_count * (
        sum(repeats for _, repeats in counts) * max((frames for frames, _ in counts), default=0)
        if nested else len(rows)
    )
    if spectra > _PLAN_TASK_LIMIT or candidates > _PLAN_TASK_LIMIT:
        raise ValueError(
            f"Combined plan may require {spectra:,} spectra and {candidates:,} planning steps "
            f"before When filtering; each total is limited to {_PLAN_TASK_LIMIT:,}. {advice}"
        )
    return {"contexts": context_count, "potential_spectra": spectra, "candidate_steps": candidates}


def _build_plan(
    loop_df: pd.DataFrame,
    batch_df: pd.DataFrame,
    mode: str = "Synchronize",
    *,
    acquisition_grouping: str = "loop_first",
    parameter_order: Optional[Sequence[str]] = None,
    include_schedule: bool = False,
    _include_legacy_schedule: bool = True,
    _normalized: bool = False,
    _groups=None,
):
    """
    Return (final_sequence, enabled_df_batch, total_acq), optionally with schedule.

    mode:
      "Synchronize" – each enabled row = its own Level (Cartesian product,
                      ordered top-to-bottom in the table).
      "Zip"         – all enabled rows share Level 1 (zipped together).
      "Customized"  – use the Group column as Level.
    """
    groups = (_loop_group_combinations(loop_df, mode, _normalized=_normalized)
              if _groups is None else _groups)
    batch = batch_df if _normalized else _normalize_batch(batch_df)
    batch = batch[batch["Run"]].reset_index(drop=True)
    batch_rows = batch.to_dict("records")
    _validate_plan_budget(_plan_context_count(groups), batch, _enabled_rows=batch_rows)
    if mode == "Synchronize" and parameter_order:
        priority = {parameter: index for index, parameter in enumerate(parameter_order)}
        groups = sorted(groups, key=lambda group: priority.get(group["parameters"][0], len(priority)))
    level_combos = [group["contexts"] for group in groups]

    if not level_combos:
        final_sequence = [{}]
    else:
        final_sequence = []
        for combo in itertools.product(*level_combos):
            _check_plan_build_cancelled()
            ctx: dict = {}
            for d in combo:
                ctx.update(d)
            final_sequence.append(_resolve_sequential_detector_ctx(ctx))

    schedule = _build_acquisition_schedule(
        final_sequence,
        batch,
        acquisition_grouping=acquisition_grouping,
        _enabled_rows=batch_rows,
    ) if _include_legacy_schedule else []
    total_acq = sum(
        max(int(task["row"].get("repeat", 1)), 1)
        for task in schedule
    )

    result = (final_sequence, batch, max(total_acq, 0))
    return (*result, schedule) if include_schedule else result


def _resolve_execution_plan(
    loop_df: pd.DataFrame,
    batch_df: pd.DataFrame,
    *,
    mode: str,
    acquisition_grouping: str,
    parameter_order: Optional[Sequence[str]] = None,
    execution_order: Optional[Sequence[Any]] = None,
    _normalized: bool = False,
):
    """Build one reusable result for Apply and session restoration."""
    if not _normalized:
        loop_df = _normalize_loop(loop_df)
    groups = _loop_group_combinations(loop_df, mode, _normalized=True)
    if not _normalized:
        batch_df = _normalize_batch(batch_df)
    if execution_order:
        _validate_plan_budget(_plan_context_count(groups), batch_df, nested=True)
    seq, batch, total, schedule = _build_plan(
        loop_df, batch_df, mode=mode, acquisition_grouping=acquisition_grouping,
        parameter_order=parameter_order, include_schedule=True,
        _include_legacy_schedule=not bool(execution_order),
        _normalized=True, _groups=groups,
    )
    if execution_order:
        schedule = _build_nested_execution_schedule(
            loop_df, batch_df, mode=mode, execution_order=execution_order,
            _normalized=True, _groups=groups,
        )
        total = _count_logical_streams(schedule)
    return seq, batch, total, schedule


def _build_acquisition_schedule(
    final_sequence: Sequence[Dict[str, Any]],
    batch_df: pd.DataFrame,
    *,
    acquisition_grouping: str = "loop_first",
    _normalized: bool = False,
    _enabled_rows: Optional[Sequence[dict]] = None,
) -> List[Dict[str, Any]]:
    """Flatten loop contexts and batch rows into their exact execution order."""
    if _enabled_rows is None:
        batch = batch_df if _normalized else _normalize_batch(batch_df)
        _enabled_rows = [row for row in batch.to_dict("records") if row["Run"]]
    _validate_plan_budget(len(final_sequence), batch_df, _enabled_rows=_enabled_rows)
    when_contexts = {}
    schedule: List[Dict[str, Any]] = []

    def append_if_applicable(seq_i: int, row_i: int) -> None:
        _check_plan_build_cancelled()
        ctx = final_sequence[seq_i]
        row = _enabled_rows[row_i]
        when = row.get("When", "")
        if when:
            if seq_i not in when_contexts:
                when_contexts[seq_i] = _outer_ctx(ctx)
            if not _when_ok(when, when_contexts[seq_i]):
                return
        schedule.append(
            {
                "seq_i": int(seq_i),
                "row_i": int(row_i),
                "ctx": dict(ctx),
                "row": dict(row),
            }
        )

    if acquisition_grouping == "batch_first":
        for row_i in range(len(_enabled_rows)):
            for seq_i in range(len(final_sequence)):
                append_if_applicable(seq_i, row_i)
    else:
        for seq_i in range(len(final_sequence)):
            for row_i in range(len(_enabled_rows)):
                append_if_applicable(seq_i, row_i)
    return schedule


def _loop_group_combinations(
    loop_df: pd.DataFrame,
    mode: str = "Synchronize",
    *, metadata_only: bool = False, _normalized: bool = False,
) -> List[Dict[str, Any]]:
    """Resolve each enabled loop group independently.

    The legacy planner resolves the complete Cartesian product in table order.
    Nested execution needs the individual products so a group can be moved
    around the gate condition/point levels without duplicating table values.
    Each returned entry has a stable ``id`` and a list of context dictionaries.
    Metadata callers can request a range with the same context count, while
    retaining all parsing, group and stage-range validation.
    """
    loop = loop_df if _normalized else _normalize_loop(loop_df)
    active = [row for row in loop.itertuples(index=False, name=None) if row[0]]
    setup_values = _validate_setup_group(active)
    rows_by_level = {}
    for position, (_, parameter, raw, group) in enumerate(active, 1):
        level = 1 if mode == "Zip" else position if mode == "Synchronize" else int(group)
        rows_by_level.setdefault(level, []).append((str(parameter), str(raw)))

    grouped: List[Dict[str, Any]] = []
    for level, rows in sorted(rows_by_level.items()):
        specs = []
        for parameter, raw in rows:
            values = setup_values.get(parameter) or _parse_values(raw, parameter)
            if values and parameter.startswith("Stage Position"):
                values = [_validate_stage_position_value(v) for v in values]
            if values:
                specs.append((parameter, values))
        if not specs:
            continue
        lengths = [len(values) for _, values in specs]
        if len(set(lengths)) == 2 and min(lengths) == 1:
            # A single value is held fixed while the group's arrays step.
            specs = [(parameter, values * max(lengths) if len(values) == 1 else values)
                     for parameter, values in specs]
            lengths = [max(lengths)] * len(specs)
        if len(set(lengths)) > 1:
            raise ValueError(
                f"Group {level}: value-count mismatch {lengths}. "
                "All rows in the same group must have the same number of values."
            )
        selection = loop.attrs.get("loop_run_positions", {}).get(level)
        if selection == "reselect":
            raise ValueError(f"Group {level}: values or pairing changed; select values again for this run.")
        positions = range(lengths[0]) if metadata_only else list(range(lengths[0]))
        if selection is not None:
            if (not isinstance(selection, (list, tuple)) or not selection
                    or any(type(i) is not int or i < 0 or i >= lengths[0] for i in selection)):
                raise ValueError(f"Group {level}: select at least one valid value for this run.")
            positions = sorted(set(selection))
        contexts = range(len(positions)) if metadata_only else [
            {parameter: values[index] for parameter, values in specs}
            for index in positions
        ]
        parameters = [parameter for parameter, _ in specs]
        label = " + ".join(parameter.replace("Rotation1", "RotIn").replace("Rotation2", "RotOut")
                           for parameter in parameters)
        grouped.append({"id": f"group:{level}", "group": level, "label": label,
                        "parameters": parameters, "contexts": contexts, "positions": positions})
    if cfg.lf6.station_id == ATTO1000_STATION_ID and len(setup_values.get(_SETUP_PARAM, ())) > 1:
        # By default the whole plan is measured with one detector, then the
        # exit switches once. An explicit execution order overrides this.
        grouped.sort(key=lambda group: _SETUP_PARAM not in group["parameters"])
    return grouped


def _default_execution_order(loop_df: pd.DataFrame, mode: str = "Synchronize", *, groups=None) -> List[Dict[str, Any]]:
    """Return the displayable outer-to-inner order for a loop definition."""
    groups = _loop_group_combinations(loop_df, mode) if groups is None else groups
    return [
        *({"kind": "group", "id": item["id"], "label": item["label"], "parameters": list(item["parameters"])} for item in groups),
        {"kind": "conditions", "id": "conditions", "label": "Gate conditions"},
        {"kind": "points", "id": "points", "label": "Gate points"},
    ]


def _normalize_execution_order(
    execution_order: Optional[Sequence[Any]],
    loop_df: pd.DataFrame,
    mode: str = "Synchronize",
    *, groups=None,
) -> List[Dict[str, Any]]:
    """Normalize old/string/dict order entries and enforce gate invariants."""
    groups = _loop_group_combinations(loop_df, mode) if groups is None else groups
    by_id = {str(item["id"]): item for item in groups}
    if not execution_order:
        return _default_execution_order(loop_df, mode, groups=groups)
    # Match saved groups by parameter membership, not their mutable row/group
    # number. A regrouping must be explicitly reset by the operator.
    signed_groups = [raw for raw in execution_order if isinstance(raw, dict) and raw.get("kind") == "group" and "parameters" in raw]
    memberships = {tuple(sorted(item["parameters"])): item for item in groups}
    active_params = {param for item in groups for param in item["parameters"]}
    if signed_groups:
        saved_memberships = {tuple(sorted(raw["parameters"])) for raw in signed_groups}
        if any(membership not in saved_memberships for membership in memberships):
            raise ValueError("Loop grouping changed. Reset execution order, then review and Apply the new nesting.")
    normalized: List[Dict[str, Any]] = []
    for raw in execution_order:
        if isinstance(raw, str):
            text = raw.strip()
            if text in {"conditions", "gate_conditions", "Gate conditions"}:
                raw = {"kind": "conditions", "id": "conditions"}
            elif text in {"points", "gate_points", "Gate points"}:
                raw = {"kind": "points", "id": "points"}
            else:
                raw = {"kind": "group", "id": text}
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind", "")).strip().lower()
        if kind in {"gate", "gate_condition", "gate_conditions", "condition"}:
            kind = "conditions"
        elif kind in {"gate_point", "gate_points", "point"}:
            kind = "points"
        elif kind in {"loop", "loop_group"}:
            kind = "group"
        item_id = str(raw.get("id", raw.get("group", "")))
        if kind == "group" and not item_id.startswith("group:"):
            item_id = f"group:{item_id}"
        if kind not in EXECUTION_ORDER_KINDS:
            continue
        if kind != "group":
            item_id = kind
        elif "parameters" in raw:
            membership = tuple(sorted(raw["parameters"]))
            matched = memberships.get(membership)
            if matched is None:
                if any(param in active_params for param in membership):
                    raise ValueError("Loop grouping changed. Reset execution order, then review and Apply the new nesting.")
                continue  # A wholly disabled group no longer participates.
            item_id = matched["id"]
        elif item_id not in by_id:
            continue
        if any(item["id"] == item_id for item in normalized):
            continue
        label = by_id[item_id]["label"] if kind == "group" else ("Gate conditions" if kind == "conditions" else "Gate points")
        entry = {"kind": kind, "id": item_id, "label": label}
        if kind == "group":
            entry["parameters"] = list(by_id[item_id]["parameters"])
        normalized.append(entry)
    # New groups are appended deterministically, while fixed levels are added
    # exactly once.  Gate points may not escape their condition level.
    seen_ids = {item["id"] for item in normalized}
    for group in groups:
        if group["id"] not in seen_ids:
            normalized.append({"kind": "group", "id": group["id"], "label": group["label"], "parameters": list(group["parameters"])})
    if not any(item["kind"] == "conditions" for item in normalized):
        normalized.append({"kind": "conditions", "id": "conditions", "label": "Gate conditions"})
    if not any(item["kind"] == "points" for item in normalized):
        normalized.append({"kind": "points", "id": "points", "label": "Gate points"})
    c_i = next(i for i, item in enumerate(normalized) if item["kind"] == "conditions")
    p_i = next(i for i, item in enumerate(normalized) if item["kind"] == "points")
    if p_i < c_i:
        raise ValueError("Gate points must stay inside Gate conditions in the execution order.")
    return normalized


def _reject_setup_inside_gate_points(order, by_group) -> None:
    """attoDRY1000 may switch exits once per gate condition at most, never per point."""
    if cfg.lf6.station_id != ATTO1000_STATION_ID:
        return
    point_level = next((i for i, item in enumerate(order) if item["kind"] == "points"), len(order))
    for level_i, item in enumerate(order):
        group = by_group.get(item["id"]) if item["kind"] == "group" else None
        if group is None or level_i < point_level or _SETUP_PARAM not in group["parameters"]:
            continue
        contexts = group["contexts"]
        if isinstance(contexts, list) and len({_setup_backend(ctx[_SETUP_PARAM]) for ctx in contexts}) > 1:
            raise ValueError(
                "The Measurement setup loop cannot be placed inside Gate points: the spectrograph "
                "exit would switch at every point. Move it outside Gate points (at most one switch "
                "per gate condition).")


def _build_nested_execution_schedule(
    loop_df: pd.DataFrame,
    batch_df: pd.DataFrame,
    *,
    mode: str = "Synchronize",
    execution_order: Optional[Sequence[Any]] = None,
    max_tasks: Optional[int] = None,
    _normalized: bool = False,
    _groups=None,
) -> List[Dict[str, Any]]:
    """Resolve a nested group/condition/point schedule into acquisition tasks.

    Every returned task is one spectrum (``frames=1``), which makes an
    interleaved order unambiguous and prevents CSV rows from being attributed to
    a later loop setting.  The legacy ``_build_acquisition_schedule`` remains
    unchanged and is used unless the panel explicitly enables this schedule.
    """
    groups = (_loop_group_combinations(loop_df, mode, _normalized=_normalized)
              if _groups is None else _groups)
    batch = batch_df if _normalized else _normalize_batch(batch_df)
    enabled_rows = [
        (i, row) for i, row in enumerate(batch.to_dict("records")) if row["Run"]
    ]
    _validate_plan_budget(_plan_context_count(groups), batch, nested=True,
                          _enabled_rows=[row for _, row in enabled_rows])
    order = _normalize_execution_order(execution_order, loop_df, mode, groups=groups)
    by_group = {item["id"]: item for item in groups}
    _reject_setup_inside_gate_points(order, by_group)
    group_order_by_param: Dict[str, int] = {}
    for order_i, level in enumerate(order):
        if level["kind"] != "group" or level["id"] not in by_group:
            continue
        group_order_by_param.update({param: order_i for param in by_group[level["id"]]["parameters"]})
    options: List[List[Dict[str, Any]]] = []
    for level in order:
        kind = level["kind"]
        if kind == "group":
            options.append([
                {"ctx": dict(ctx), "group_id": level["id"], "context_i": position}
                for position, ctx in zip(by_group[level["id"]]["positions"], by_group[level["id"]]["contexts"])
            ])
        elif kind == "conditions":
            condition_options: List[Dict[str, Any]] = []
            for row_i, row in enabled_rows:
                repeats = max(int(row.get("repeat", 1) or 1), 1)
                for repeat_i in range(repeats):
                    condition_options.append({
                        "row_i": row_i,
                        "row": dict(row),
                        "repeat_i": repeat_i,
                        "repeat_total": repeats,
                    })
            options.append(condition_options)
        elif kind == "points":
            # Point indices are filtered after the complete context/condition
            # is assembled because frame counts may differ per condition.
            max_frames = max(
                (_sweep_point_count(row) for _row_i, row in enabled_rows),
                default=1,
            )
            options.append([{"point_i": point_i} for point_i in range(max_frames)])

    if not options:
        options = [[{}]]
    schedule: List[Dict[str, Any]] = []
    sweeps: Dict[int, Dict[str, Any]] = {}
    for product in itertools.product(*options):
        _check_plan_build_cancelled()
        ctx: Dict[str, Any] = {}
        group_values: Dict[str, Dict[str, Any]] = {}
        group_instances: Dict[str, int] = {}
        row_i: Optional[int] = None
        row: Optional[Dict[str, Any]] = None
        point_i = 0
        repeat_i = 0
        repeat_total = 1
        for part in product:
            ctx.update(part.get("ctx", {}))
        setup = ctx.get(_SETUP_PARAM)
        ctx = _resolve_sequential_detector_ctx(ctx)
        for part in product:
            if part.get("group_id"):
                group_id = str(part["group_id"])
                group_values[group_id] = _resolve_sequential_detector_ctx(dict(part.get("ctx", {})), setup)
                # Keep the occurrence identity even when a group deliberately
                # repeats an equal value (for example 0, 90, 0 degrees).  The
                # value alone is not a logical output stream identity.
                group_instances[group_id] = int(part.get("context_i", 0))
            if "row_i" in part:
                row_i, row = int(part["row_i"]), dict(part["row"])
                repeat_i = int(part.get("repeat_i", 0))
                repeat_total = int(part.get("repeat_total", 1))
            if "point_i" in part:
                point_i = int(part["point_i"])
        if row is None:
            if enabled_rows:
                row_i, row = enabled_rows[0][0], dict(enabled_rows[0][1])
            else:
                continue
        if not _when_ok(row.get("When", ""), _outer_ctx(ctx)):
            continue
        if point_i >= _sweep_point_count(row):
            continue
        if row_i not in sweeps:
            sweeps[row_i] = _resolve_sweep_vectors(row)
        sweep = sweeps[row_i]
        point = {
            "point_i": point_i,
            "point_number": point_i + 1,
            "point_total": int(sweep["point_count"]),
            "Vbg": float(sweep["vbg_points"][point_i]),
            "Vtg": float(sweep["vtg_points"][point_i]),
            "Vbias2": (float(sweep["vbias2_points"][point_i]) if sweep["vbias2_points"] is not None else None),
            "Vbias": (
                float(sweep["vbias_points"][point_i])
                if sweep["vbias_points"] is not None else None
            ),
        }
        row["frames"] = 1
        row["_nested_original_frames"] = int(sweep["point_count"])
        row["_gate_point"] = dict(point)
        row["repeat"] = 1
        schedule.append({
            "seq_i": len(schedule),
            "row_i": int(row_i),
            "ctx": ctx,
            "row": dict(row),
            "gate_point": point,
            "repeat_i": repeat_i,
            "repeat_total": repeat_total,
            "nested": True,
            # These plan-local definitions are read-only after compilation.
            # Share them instead of allocating the same containers per point.
            "execution_order": order,
            "group_order_by_param": group_order_by_param,
            "group_values": group_values,
            "group_instances": group_instances,
        })
        if max_tasks is not None and len(schedule) >= max_tasks:
            break
    context_ids = {}
    for task in schedule:
        key = tuple(sorted(task["group_instances"].items()))
        task["loop_context_i"] = context_ids.setdefault(key, len(context_ids))
    for task in schedule:
        task["loop_context_total"] = len(context_ids)
    return schedule


def _schedule_stream_key(task: Dict[str, Any]) -> Tuple[Any, ...]:
    """Stable logical output stream key for nested point tasks."""
    return (
        repr(sorted(dict(task.get("ctx", {})).items())),
        int(task.get("row_i", 0)),
        int(task.get("repeat_i", 0)),
        repr(sorted(dict(task.get("group_instances", {})).items())),
    )


def _nested_gate_scope(task: Dict[str, Any]) -> Tuple[Any, ...]:
    """Identity of one gate sweep for transition/ramp safety decisions."""
    order = list(task.get("execution_order", []))
    point_level = next(
        (i for i, item in enumerate(order) if item.get("kind") == "points"),
        len(order),
    )
    outer_ids = {
        str(item.get("id"))
        for i, item in enumerate(order)
        if item.get("kind") == "group" and i < point_level
    }
    return (
        int(task.get("row_i", 0)),
        int(task.get("repeat_i", 0)),
        repr(sorted(
            (group_id, task.get("group_instances", {}).get(group_id), dict(task.get("group_values", {}).get(group_id, {})))
            for group_id in outer_ids
        )),
    )


def _nested_gate_transition(task: Dict[str, Any], previous_state):
    """Classify actual gate actions consistently for validation, timing and run."""
    point = task["gate_point"]
    values = (float(point["Vbg"]), float(point["Vtg"]),
              float(point["Vbias"]) if point.get("Vbias") is not None else None,
              float(point["Vbias2"]) if point.get("Vbias2") is not None else None)
    state = (_nested_gate_scope(task), values)
    if previous_state is None or previous_state[0] != state[0]:
        return state, "initial"
    return state, "direct" if previous_state[1] != values else "reuse"


def _count_logical_streams(schedule: Sequence[Dict[str, Any]]) -> int:
    """Count output files represented by a resolved schedule."""
    keys = set()
    for task in schedule:
        _check_plan_build_cancelled()
        if task.get("nested"):
            keys.add(_schedule_stream_key(task))
        else:
            keys.add((int(task.get("seq_i", 0)), int(task.get("row_i", 0))))
    return len(keys)


def _sweep_point_count(row: Dict[str, Any]) -> int:
    return max(int(row.get("frames", 1) or 1), 1)


def _task_point_count(task: Dict[str, Any]) -> int:
    row = task["row"]
    return max(int(row.get("repeat", 1) or 1), 1) * _sweep_point_count(row)


def _local_winusb_scan_frames(schedule, default_accumulations, setup_sequence, stop_event):
    """Count physical InGaAs exposures from the applied schedule."""
    frames = 0
    for task in schedule:
        if stop_event.is_set():
            raise RuntimeError("Capture cache check cancelled")
        ctx = task["ctx"]
        if setup_sequence and _setup_backend(ctx[_SETUP_PARAM]) != "winspec_ingaas":
            continue
        accumulations = int(ctx.get("Accumulations (EPF)", default_accumulations))
        frames += _task_point_count(task) * accumulations
    return frames


def _count_total_points(
    final_sequence: Sequence[Dict[str, Any]],
    batch_df: pd.DataFrame,
    acquisition_schedule: Optional[Sequence[Dict[str, Any]]] = None,
) -> int:
    schedule = list(acquisition_schedule) if acquisition_schedule is not None else (
        _build_acquisition_schedule(final_sequence, batch_df)
    )
    total_points = 0
    for task in schedule:
        _check_plan_build_cancelled()
        total_points += _task_point_count(task)
    return max(int(total_points), 0)


def _format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60.0:
        return f"{seconds:g} s"
    if seconds >= 3600.0:
        hours, remainder = divmod(seconds, 3600.0)
        minutes, trailing_seconds = divmod(remainder, 60.0)
        parts = [f"{int(hours)} h"]
        if minutes >= 1.0:
            parts.append(f"{int(minutes)} min")
        if trailing_seconds >= 0.05:
            parts.append(f"{trailing_seconds:g} s")
        return " ".join(parts)
    minutes, remainder = divmod(seconds, 60.0)
    if remainder < 0.05:
        return f"{minutes:g} min"
    return f"{int(minutes)} min {remainder:g} s"


def _run_clock(seconds: float) -> str:
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _resolve_sweep_vectors(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        vbg_s = float(row["Vbg_start"])
        vbg_e = float(row["Vbg_stop"])
        vtg_s = float(row["Vtg_start"])
        vtg_e = float(row["Vtg_stop"])
    except Exception:
        vbg_s = vbg_e = vtg_s = vtg_e = 0.0

    point_count = _sweep_point_count(row)
    vbg_points = np.linspace(vbg_s, vbg_e, point_count, dtype=float).tolist()
    vtg_points = np.linspace(vtg_s, vtg_e, point_count, dtype=float).tolist()

    vbias_s = _valid_bias_value(row.get("Vbias_start"))
    vbias_e = _valid_bias_value(row.get("Vbias_stop"))
    vbias_points: Optional[List[float]] = None
    if vbias_s is not None or vbias_e is not None:
        vb0 = vbias_s if vbias_s is not None else vbias_e
        vb1 = vbias_e if vbias_e is not None else vbias_s
        vbias_s = float(vb0) if vb0 is not None else None
        vbias_e = float(vb1) if vb1 is not None else None
        if vbias_s is not None and vbias_e is not None:
            vbias_points = np.linspace(vbias_s, vbias_e, point_count, dtype=float).tolist()

    mode = str(row.get("bias2_mode", "off") or "off").strip().lower()
    if mode not in ("off", "independent", "follow"):
        raise ValueError("Vbias2 mode must be off, independent, or follow.")
    vbias2_points = None
    if mode == "independent":
        start = _valid_bias_value(row.get("Vbias2_start"))
        stop = _valid_bias_value(row.get("Vbias2_stop"))
        if start is None and stop is None:
            raise ValueError("Independent Vbias2 requires a start or stop voltage.")
        start = start if start is not None else stop
        stop = stop if stop is not None else start
        vbias2_points = np.linspace(start, stop, point_count, dtype=float).tolist()
    elif mode == "follow":
        if vbias_points is None:
            raise ValueError("Vbias2 follow requires Vbias at every point.")
        offset = _valid_bias_value(row.get("bias2_offset_v"))
        if offset is None:
            raise ValueError("Vbias2 follow requires a numeric offset.")
        vbias2_points = [v + offset for v in vbias_points]
    if vbias2_points is not None and any(not np.isfinite(v) or abs(v) > 200 for v in vbias2_points):
        raise ValueError("Vbias2 target must be within -200 to 200 V.")

    if not vbg_points or not vtg_points or len(vbg_points) != len(vtg_points):
        raise ValueError("Invalid gate sweep vectors.")
    if vbias_points is not None and len(vbias_points) != len(vbg_points):
        raise ValueError("Invalid bias sweep vector.")

    def _step_size(start: Optional[float], stop: Optional[float], points: int) -> Optional[float]:
        if start is None or stop is None:
            return None
        return abs(float(stop) - float(start)) / max(int(points) - 1, 1)

    return {
        "frames": point_count,
        "point_count": point_count,
        "vbg_start": vbg_s,
        "vbg_stop": vbg_e,
        "vtg_start": vtg_s,
        "vtg_stop": vtg_e,
        "vbias_start": vbias_s,
        "vbias_stop": vbias_e,
        "vbg_step": _step_size(vbg_s, vbg_e, point_count),
        "vtg_step": _step_size(vtg_s, vtg_e, point_count),
        "vbias_step": _step_size(vbias_s, vbias_e, point_count) if vbias_s is not None and vbias_e is not None else None,
        "vbg_points": vbg_points,
        "vtg_points": vtg_points,
        "vbias_points": vbias_points,
        "vbias2_points": vbias2_points,
        "vbias2_start": vbias2_points[0] if vbias2_points else None,
        "vbias2_stop": vbias2_points[-1] if vbias2_points else None,
        "vbias2_step": _step_size(vbias2_points[0], vbias2_points[-1], point_count) if vbias2_points else None,
    }


def _validate_safe_jumps(
    final_sequence: Sequence[Dict[str, Any]],
    batch_df: pd.DataFrame,
    safe_jump_v: float,
    acquisition_schedule: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[str]:
    issues: List[str] = []
    limit = float(safe_jump_v)
    schedule = list(acquisition_schedule) if acquisition_schedule is not None else (
        _build_acquisition_schedule(final_sequence, batch_df)
    )
    previous_point: Optional[Tuple[float, float, Optional[float]]] = None
    previous_scope: Optional[Tuple[Any, ...]] = None
    sweeps = {}
    for task_i, task in enumerate(schedule, start=1):
        _check_plan_build_cancelled()
        row_dict = task["row"]
        row_i = int(task.get("row_i", 0))
        label = build_condition_display_label(
            row_dict.get("condition_label", ""),
            row_dict.get("Vbias_start"),
            row_dict.get("Vbias_stop"),
        ) or clean_condition_label(row_dict.get("condition_label", "")) or f"row {row_i + 1}"
        sweep_row = dict(row_dict)
        if task.get("nested") and row_dict.get("_nested_original_frames") is not None:
            sweep_row["frames"] = int(row_dict.get("_nested_original_frames"))
        sweep_key = tuple(sweep_row.get(key) for key in (
            "frames", "Vbg_start", "Vbg_stop", "Vtg_start", "Vtg_stop",
            "Vbias_start", "Vbias_stop", "bias2_mode", "Vbias2_start", "Vbias2_stop", "bias2_offset_v",
        ))
        if sweep_key not in sweeps:
            sweeps[sweep_key] = _resolve_sweep_vectors(sweep_row)
        sweep = sweeps[sweep_key]
        if task.get("nested") and isinstance(task.get("gate_point"), dict):
            point = task["gate_point"]
            current_point = (
                float(point.get("Vbg", 0.0)),
                float(point.get("Vtg", 0.0)),
                (float(point["Vbias"]) if point.get("Vbias") is not None else None),
                (float(point["Vbias2"]) if point.get("Vbias2") is not None else None),
            )
            previous_state = (previous_scope, previous_point) if previous_point is not None else None
            (current_scope, current_point), transition = _nested_gate_transition(task, previous_state)
            if transition == "direct":
                for axis_i, axis in enumerate(("Vbg", "Vtg", "Vbias", "Vbias2")):
                    before, after = previous_point[axis_i], current_point[axis_i]
                    if before is None or after is None:
                        continue
                    if abs(after - before) > limit + 1e-12:
                        issues.append(
                            f"Unsafe {axis} jump in nested step {task_i}, {label}: "
                            f"{before:g} -> {after:g} V exceeds the safe jump limit of {limit:g} V."
                        )
                        break
            previous_point = current_point
            previous_scope = current_scope
        frames = int(sweep["frames"])
        for channel, start_key, stop_key, step_key in (
            ("Vtg", "vtg_start", "vtg_stop", "vtg_step"),
            ("Vbg", "vbg_start", "vbg_stop", "vbg_step"),
            ("Vbias", "vbias_start", "vbias_stop", "vbias_step"),
            ("Vbias2", "vbias2_start", "vbias2_stop", "vbias2_step"),
        ):
            start = sweep[start_key]
            stop = sweep[stop_key]
            step = sweep[step_key]
            if start is None or stop is None or step is None:
                continue
            if step > limit + 1e-12:
                issues.append(
                    f"Unsafe {channel} sweep in step {task_i}, {label}: "
                    f"start={float(start):g} V, stop={float(stop):g} V, frames={frames} "
                    f"-> step size={float(step):g} V, which exceeds the safe jump limit of {limit:g} V. "
                    f"Increase frames or reduce the sweep range."
                )
    return issues


def _compile_apply_snapshot(snapshot, cancelled):
    """Compile and validate pure captured data, without widgets or devices."""
    _PLAN_BUILD_CONTEXT.stage_profile = snapshot["stage_profile"]
    _PLAN_BUILD_CONTEXT.cancelled = cancelled
    try:
        _check_plan_build_cancelled()
        order = (_normalize_execution_order(snapshot["execution_order"], snapshot["loop"], snapshot["mode"])
                 if snapshot["nested"] else None)
        resolved = _resolve_execution_plan(
            snapshot["loop"], snapshot["batch"], mode=snapshot["mode"],
            acquisition_grouping=snapshot["grouping"],
            parameter_order=snapshot["legacy_order"] if not snapshot["nested"] else None,
            execution_order=order,
        )
        _check_plan_build_cancelled()
        seq, batch, total, schedule = resolved
        points = _count_total_points(seq, batch, schedule)
        first = min(total, points)
        later = max(points - first, 0)
        if order:
            first = later = 0
            previous = None
            for task in schedule:
                _check_plan_build_cancelled()
                previous, transition = _nested_gate_transition(task, previous)
                first += transition == "initial"
                later += transition == "direct"
        jumps = _validate_safe_jumps(seq, batch, snapshot["safe_jump"], schedule)
        _check_plan_build_cancelled()
        requirements = (
            schedule, _required_smu_roles(seq, batch, schedule),
            _required_optical_axes(seq, schedule),
            _requested_setups(schedule),
        )
        # Wavelength advice depends only on this pairing. Preserve an absent
        # center so future default edits remain live without a schedule scan.
        wavelength_contexts = {}
        for task in schedule:
            _check_plan_build_cancelled()
            ctx = task["ctx"]
            key = (ctx.get(_SETUP_PARAM, ""), _SPECTROMETER_PARAMS[0] in ctx,
                   ctx.get(_SPECTROMETER_PARAMS[0]), ctx.get(_ANDOR_PARAMS[0]))
            wavelength_contexts.setdefault(key, {
                name: ctx[name] for name in (_SETUP_PARAM, _SPECTROMETER_PARAMS[0], _ANDOR_PARAMS[0]) if name in ctx
            })
        filename_contexts = {}
        for row in snapshot["batch"].to_dict("records"):
            expression = str(row.get("When", ""))
            if expression not in filename_contexts:
                filename_contexts[expression] = _first_applicable_seq_ctx(seq, row)
        _check_plan_build_cancelled()
        sequence_index = None
        if not order:
            from app.dual_gate_sequence_model import prepare_flat_sequence_index
            sequence_index = prepare_flat_sequence_index(
                schedule, sequence_count=len(seq), batch_count=len(batch),
                grouping=snapshot["grouping"], cancelled=cancelled,
            )
        _check_plan_build_cancelled()
        return {"resolved": resolved, "order": order, "points": points,
                "settle_counts": (first, later), "requirements": requirements,
                "jumps": jumps, "safe_jump": snapshot["safe_jump"],
                "wavelength_contexts": tuple(wavelength_contexts.values()),
                "filename_contexts": filename_contexts, "sequence_index": sequence_index}
    finally:
        del _PLAN_BUILD_CONTEXT.stage_profile
        del _PLAN_BUILD_CONTEXT.cancelled


def _safe_float(value) -> Optional[float]:
    try:
        x = float(value)
    except Exception:
        return None
    return x if np.isfinite(x) else None


def _valid_bias_value(value) -> Optional[float]:
    x = _safe_float(value)
    return x if x is not None else None


_SMU_ROLE_ORDER = ("Vbg", "Vtg", "Vbias", "Vbias2")


def _required_smu_roles(
    final_sequence: Sequence[Dict[str, Any]],
    batch_df: pd.DataFrame,
    acquisition_schedule: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[str, ...]:
    """Return the Keithley roles used by at least one applicable batch row."""
    required = set()
    schedule = list(acquisition_schedule) if acquisition_schedule is not None else (
        _build_acquisition_schedule(final_sequence, batch_df)
    )
    for task in schedule:
        _check_plan_build_cancelled()
        row = task["row"]
        required.update(("Vbg", "Vtg"))
        if (
            _valid_bias_value(row.get("Vbias_start")) is not None
            or _valid_bias_value(row.get("Vbias_stop")) is not None
        ):
            required.add("Vbias")
        if str(row.get("bias2_mode", "off")).strip().lower() not in ("", "off"):
            required.add("Vbias2")
    return tuple(role for role in _SMU_ROLE_ORDER if role in required)


def _smu_readiness_issues(smu_ctrl, required_roles: Sequence[str]) -> List[str]:
    """Validate that every requested Keithley role is connected and healthy."""
    roles = tuple(role for role in _SMU_ROLE_ORDER if role in set(required_roles))
    if not roles:
        return []
    role_text = ", ".join(roles)
    if smu_ctrl is None or not bool(getattr(smu_ctrl, "is_connected", False)):
        return [f"Required Keithley channels are not connected: {role_text}."]

    device = getattr(smu_ctrl, "device", None)
    if device is None:
        return [f"Required Keithley channels are unavailable: {role_text}."]

    missing: List[str] = []
    for role in roles:
        try:
            availability_check = getattr(device, "role_is_available", None)
            if callable(availability_check):
                available = bool(availability_check(role))
            else:
                has_role = getattr(device, "has_role", None)
                available = bool(callable(has_role) and has_role(role))
        except Exception:
            available = False
        if not available:
            missing.append(role)
    if missing:
        return [f"Required Keithley channels are missing: {', '.join(missing)}."]

    health_states = getattr(device, "health_states", {})
    if not isinstance(health_states, dict):
        health_states = {}
    unhealthy = [
        f"{role}={health_states.get(role, 'unknown')}"
        for role in roles
        if health_states.get(role, "ready") != "ready"
    ]
    if unhealthy:
        return [
            "Reconnect the Keithley SMUs before running "
            f"({', '.join(unhealthy)})."
        ]
    if bool(getattr(device, "requires_reconnect", False)):
        return ["Reconnect the Keithley SMUs after the hardware fault."]
    limits_check = getattr(smu_ctrl, "limits_are_applied_for_roles", None)
    if callable(limits_check) and not bool(limits_check(roles)):
        return [
            "Apply and verify the compliance settings for: "
            f"{', '.join(roles)}."
        ]
    return []


def _required_optical_axes(
    final_sequence: Sequence[Dict[str, Any]],
    acquisition_schedule: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[str, ...]:
    """Return optical axes that are actually requested by a resolved plan."""
    contexts = ((task.get("ctx", {}) for task in acquisition_schedule)
                if acquisition_schedule else iter(final_sequence))
    axes = set()
    for ctx in contexts:
        _check_plan_build_cancelled()
        if ctx.get("Rotation1 Angle (deg)") is not None:
            axes.add("rot1")
        if ctx.get("Rotation2 Angle (deg)") is not None:
            axes.add("rot2")
        if ctx.get("Stage Position") is not None:
            axes.add("stage")
    return tuple(axis for axis in ("rot1", "rot2", "stage") if axis in axes)


def _optical_readiness_issues(
    rotation_ctrl,
    stage_ctrl,
    required_axes: Sequence[str],
) -> List[str]:
    """Fail closed when a requested optical axis has no live controller."""
    issues: List[str] = []
    def connected(axis: str) -> bool:
        if rotation_ctrl is None:
            return False
        check = getattr(rotation_ctrl, "is_connected", False)
        try:
            return bool(check(axis)) if callable(check) else bool(check)
        except Exception:
            return False
    if "rot1" in required_axes:
        if not connected("rot1"):
            issues.append("RotIn (Excitation) is requested but is not connected.")
    if "rot2" in required_axes:
        if not connected("rot2"):
            issues.append("RotOut (Detection) is requested but is not connected.")
    if "stage" in required_axes:
        if stage_ctrl is None or not bool(getattr(stage_ctrl, "is_connected", False)):
            issues.append("Stage Position is requested but the linear stage is not connected.")
    return issues


def _format_current_readback(
    ibg: Optional[float],
    itg: Optional[float],
    ibias: Optional[float],
    *,
    include_bias: bool,
) -> str:
    def _fmt(value: Optional[float]) -> str:
        current = _safe_float(value)
        return f"{current:.4e} A" if current is not None else "unavailable"

    parts = [f"Ibg={_fmt(ibg)}", f"Itg={_fmt(itg)}"]
    if include_bias:
        parts.append(f"Ibias={_fmt(ibias)}")
    return "Keithley current readback: " + ", ".join(parts)


def _solve_condition_line(
    op: str,
    ratio: float,
    constant: float,
    vtg_min: float,
    vtg_max: float,
    vbg_min: float,
    vbg_max: float,
    doping_min: float = -float("inf"),
    doping_max: float = float("inf"),
    efield_min: float = -float("inf"),
    efield_max: float = float("inf"),
) -> Optional[Tuple[float, float, float, float]]:
    """Return the longest condition-line segment inside all supplied limits.

    The line is parameterized by ``t = Vbg`` and uses the same physical
    coordinate definition as Mega Sweep:

        D = Vtg + r*Vbg
        F = Vtg - r*Vbg
    """
    r = float(ratio)
    eff = r if op == "−" else -r
    C = float(constant)
    if (
        vtg_min >= vtg_max
        or vbg_min >= vbg_max
        or doping_min >= doping_max
        or efield_min >= efield_max
    ):
        return None

    t_lo = float(vbg_min)
    t_hi = float(vbg_max)

    def _intersect_linear(
        lo: float,
        hi: float,
        intercept: float,
        slope: float,
        value_min: float,
        value_max: float,
    ) -> Optional[Tuple[float, float]]:
        if abs(slope) < 1e-12:
            if value_min <= intercept <= value_max:
                return lo, hi
            return None
        bound_a = (value_min - intercept) / slope
        bound_b = (value_max - intercept) / slope
        return max(lo, min(bound_a, bound_b)), min(hi, max(bound_a, bound_b))

    # Vtg = C + eff*t; D = C + (eff+r)*t; F = C + (eff-r)*t.
    for intercept, slope, value_min, value_max in (
        (C, eff, float(vtg_min), float(vtg_max)),
        (C, eff + r, float(doping_min), float(doping_max)),
        (C, eff - r, float(efield_min), float(efield_max)),
    ):
        clipped = _intersect_linear(
            t_lo, t_hi, intercept, slope, value_min, value_max
        )
        if clipped is None:
            return None
        t_lo, t_hi = clipped
        if t_lo >= t_hi - 1e-12:
            return None

    # For fixed D, decreasing Vbg sweeps F from low to high.
    if eff - r < 0:
        return t_hi, t_lo, C + eff * t_hi, C + eff * t_lo
    return t_lo, t_hi, C + eff * t_lo, C + eff * t_hi


def _compute_frames_from_step(vbg_start: float, vbg_stop: float, vbg_step: float) -> int:
    vbg_range = abs(float(vbg_stop) - float(vbg_start))
    return max(2, int(round(vbg_range / max(float(vbg_step), 1e-12))) + 1)


def _parse_sweep_constants(text: str, *, max_values: int = 500) -> List[float]:
    """Apply the calculator's size and voltage limits to shared numeric syntax."""
    values = parse_numeric_sequence(text, max_values=max_values)
    for value in values:
        if value < -200.0 or value > 200.0:
            raise ValueError("Constants must be between -200 and 200 V.")
    return values


def _format_condition_label(op: str, ratio: float, constant: float) -> str:
    def _fmt(x: float) -> str:
        if abs(x - round(x)) < 1e-12:
            return str(int(round(x)))
        return f"{x:.4g}".rstrip("0").rstrip(".")
    return f"TG{op}{_fmt(float(ratio))}BG={_fmt(float(constant))}"


class _RunFlowError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.message = message


class _StopRequested(Exception):
    """Internal cooperative-stop signal used to unwind into safe cleanup."""


def _find_smu_communication_error(exc: BaseException):
    from app.devices.iv_adapter import SMUCommunicationError

    current: Optional[BaseException] = exc
    seen = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, SMUCommunicationError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _enabled_filename_parts() -> List[str]:
    parts = list(cfg.filename.enabled_parts or [])
    return parts or ["device_id", "temp_mode", "center", "exposure", "condition"]


_LOOP_PARAM_FILENAME_PARTS: Dict[str, str] = {
    "Center Wavelength (nm)": "center",
    "Exposure Time (ms)": "exposure",
    "Accumulations (EPF)": "exposure",
    "Rotation1 Angle (deg)": "rotation1",
    "Rotation2 Angle (deg)": "rotation2",
    "Stage Position": "stage_position",
}


def _effective_filename_parts(selected_parts: Sequence[str], ctx: Dict[str, Any]) -> List[str]:
    selected = set(selected_parts or [])
    # MeasurePower is a per-row request and must be visible in both PL and Ref
    # filenames even when the global optional part was left unchecked.
    if _to_bool(ctx.get("MeasurePower", False)):
        selected.add("laser_power")
    return [key for key, _label in PART_SPECS if key in selected]


def _first_applicable_seq_ctx(seq: Sequence[Dict[str, Any]], row: Dict[str, Any], *, first_contexts=None) -> Dict[str, Any]:
    when_expr = row.get("When", "")
    if first_contexts is not None and str(when_expr) in first_contexts:
        return first_contexts[str(when_expr)]
    for seq_ctx in seq:
        _check_plan_build_cancelled()
        if _when_ok(when_expr, _outer_ctx(seq_ctx)):
            return seq_ctx
    return dict(seq[0]) if seq else {}


def _filename_context_from_row(
    meta: Dict[str, Any],
    ctx: Dict[str, Any],
    row: Dict[str, Any],
    *,
    measured_power_uw: Optional[float] = None,
) -> FilenameContext:
    cond_label = build_condition_display_label(
        row.get("condition_label", ""),
        row.get("Vbias_start"),
        row.get("Vbias_stop"),
    )
    return FilenameContext(
        device_id=meta.get("device_id", ""),
        tag=meta.get("tag", ""),
        temperature=meta.get("temperature", ""),
        mode=meta.get("measurement_mode", ""),
        laser_nm=meta.get("laser_nm", ""),
        nominal_power_uw=meta.get("power_uw"),
        center_nm=ctx.get("Center Wavelength (nm)", meta.get("spectrometer_defaults", {}).get("Center Wavelength (nm)", cfg.lf6.center_nm)),
        exposure_ms=_detector_exposure_ms(meta, ctx),
        accumulations=ctx.get("Accumulations (EPF)", meta.get("spectrometer_defaults", {}).get("Accumulations (EPF)", cfg.lf6.accumulations)),
        rotation1_deg=ctx.get("Rotation1 Angle (deg)"),
        rotation2_deg=ctx.get("Rotation2 Angle (deg)"),
        stage_position=ctx.get("Stage Position"),
        condition_label=cond_label,
        point=meta.get("point", ""),
        measure_power=_to_bool(row.get("MeasurePower", False)),
        measured_power_uw=measured_power_uw,
        power_coefficient=float(meta.get("power_coefficient", 1.0) or 1.0),
        rotation_labels=True,
    )


def _andor_filename_ctx(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Context that names the paired Andor file by its own recipe, not PIXIS's."""
    named = dict(ctx)
    for parameter, andor_parameter in zip(_SPECTROMETER_PARAMS, _ANDOR_PARAMS):
        if andor_parameter in ctx:
            named[parameter] = ctx[andor_parameter]
        else:
            named.pop(parameter, None)
    return named


def _build_run_filename_base(
    meta: Dict[str, Any],
    ctx: Dict[str, Any],
    row: Dict[str, Any],
    *,
    measured_power_uw: Optional[float] = None,
    enabled_parts: Optional[List[str]] = None,
    andor_token: bool = True,
) -> Tuple[str, FilenameContext, List[Tuple[str, str]]]:
    fname_ctx = _filename_context_from_row(
        meta,
        ctx,
        row,
        measured_power_uw=measured_power_uw,
    )
    parts = _effective_filename_parts(
        enabled_parts or _enabled_filename_parts(),
        {**dict(ctx), "MeasurePower": row.get("MeasurePower", False)},
    )
    tokens = build_filename_tokens(fname_ctx, parts)
    base = build_base_filename(fname_ctx, parts)
    # Paired files already end in _PIXIS / _Andor_*, so the setup label would repeat them.
    if _SETUP_PARAM in ctx and _setup_backend(ctx[_SETUP_PARAM]) not in _PAIRED_SETUPS:
        setup_label = _SETUP_LABELS[_setup_backend(ctx[_SETUP_PARAM])]
        base += f"_{setup_label}"
        tokens.append(("setup", setup_label))
    # A single detector's file is named by that detector's recipe only; the
    # shared pair journal keeps both.
    if andor_token and any(param in ctx for param in _ANDOR_PARAMS):
        # Looped Andor settings: without them, outputs that differ only in the
        # Andor centre or exposure are told apart by a _001 suffix alone.
        from utils.filename_builder import format_center_token, format_exposure_token

        defaults = meta.get("spectrometer_defaults", {})

        def andor_value(index):
            return ctx.get(_ANDOR_PARAMS[index], defaults.get(_SPECTROMETER_PARAMS[index]))

        andor_parts = []
        if _ANDOR_PARAMS[0] in ctx:
            andor_parts.append(format_center_token(andor_value(0)))
        if _ANDOR_PARAMS[1] in ctx or _ANDOR_PARAMS[2] in ctx:
            andor_parts.append(format_exposure_token(andor_value(1), andor_value(2)))
        andor_token = "_".join(["Andor", *(part for part in andor_parts if part)])
        if andor_token != "Andor":
            base += "_" + andor_token
            tokens.append(("andor", andor_token))
    mode2 = str(row.get("bias2_mode", "off") or "off").strip().lower()
    if mode2 in ("independent", "follow"):
        # Nested schedules carry one point per row (frames=1); name the file by
        # the row's whole Vbias2 sweep, as the condition label does for Vbias.
        sweep_row = dict(row)
        if row.get("_nested_original_frames") is not None:
            sweep_row["frames"] = int(row["_nested_original_frames"])
        sweep2 = _resolve_sweep_vectors(sweep_row)
        points2 = sweep2["vbias2_points"]
        token2 = f"Vbias2_{points2[0]:g}V"
        if points2[-1] != points2[0]:
            token2 += f"_to_{points2[-1]:g}V"
        base += "_" + token2
        tokens.append(("Vbias2", token2))
    return base, fname_ctx, tokens


# ── Cell-widget helpers for the loop table ─────────────────────────────────────

def _make_check_cell(checked: bool) -> QWidget:
    """Return a centred-checkbox widget for use in table cells."""
    container = QWidget()
    lay = QHBoxLayout(container)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
    cb = QCheckBox()
    cb.setChecked(checked)
    lay.addWidget(cb)
    return container


def _cell_checked(widget: QWidget) -> bool:
    if widget is None:
        return False
    cb = widget.findChild(QCheckBox)
    return cb.isChecked() if cb else False


def _make_param_combo(current: str) -> QComboBox:
    combo = QComboBox()
    _configure_param_combo(combo, current)
    return combo


def _configure_param_combo(combo: QComboBox, current: str) -> None:
    # Andor values are entered in the Andor column; a separate Andor row is
    # only kept when a saved recipe cannot be shown beside its PIXIS row.
    andor_params = tuple(param for param in (*_ANDOR_PARAMS, *_INGAAS_PARAMS) if param == current)
    with QSignalBlocker(combo):
        combo.clear()
        for parameter in (*LOOP_PARAMS, *andor_params):
            combo.addItem(_LOOP_PARAM_DISPLAY.get(parameter, parameter), parameter)
        combo.setCurrentIndex(max(0, combo.findData(current)))


def _detector_wavelength_contexts(contexts):
    for ctx in contexts:
        pair_backend = _PAIRED_SETUPS.get(ctx.get(_SETUP_PARAM))
        if pair_backend is None:
            yield ctx
            continue
        yield {**ctx, _SETUP_PARAM: "lightfield"}
        yield {_SETUP_PARAM: pair_backend, _SPECTROMETER_PARAMS[0]:
               ctx.get(_ANDOR_PARAMS[0], cfg.lf6.center_nm)}


# ── When-column delegate ──────────────────────────────────────────────────────

def _param_to_expr_name(param: str) -> tuple[str, str]:
    """
    Return the (full_name, short_name) as they appear in the _when_ok namespace.

    _when_ok does:  re.sub(r"[^a-zA-Z0-9_]", "_", k)  on every ctx key.
    _outer_ctx adds: k.split("(")[0].strip().replace(" ", "_")  as a shorthand.
    """
    full  = re.sub(r"[^a-zA-Z0-9_]", "_", param)
    short = re.sub(r"[^a-zA-Z0-9_]", "_", param.split("(")[0].strip())
    return full, short


class _WhenDelegate(QStyledItemDelegate):
    """
    Cell editor for the 'When' column.

    Opens a QLineEdit with a QCompleter pre-populated from the loop table's
    current parameter names (both the full sanitised form and the short form
    used by _outer_ctx / _when_ok).  The user can still type any expression
    freely; the completer just shows valid name fragments.
    """

    def __init__(self, loop_table: QTableWidget, parent=None):
        super().__init__(parent)
        self._loop_table = loop_table

    def _completions(self) -> list[str]:
        seen: list[str] = []
        for r in range(self._loop_table.rowCount()):
            combo = self._loop_table.cellWidget(r, 1)
            if combo is None:
                continue
            full, short = _param_to_expr_name(combo.currentText())
            for name in (short, full):   # short first — easier to type
                if name and name not in seen:
                    seen.append(name)
        return seen

    def createEditor(self, parent, option, index):
        editor = QLineEdit(parent)
        completions = self._completions()
        if completions:
            completer = QCompleter(completions, editor)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
            editor.setCompleter(completer)
        tip_names = "\n  ".join(completions) if completions else "(no loop parameters enabled)"
        editor.setToolTip(
            "Safe condition — row runs only when this evaluates to True.\n"
            "Leave blank to run unconditionally.\n\n"
            "Available parameter names:\n"
            f"  {tip_names}\n\n"
            "Examples:\n"
            "  Center_Wavelength__nm_ == 860\n"
            "  Rotation1_Angle_ > 45\n"
            "  Stage_Position != 0\n\n"
            "Use == to compare values. Invalid conditions block Apply and Run."
        )
        return editor

    def setEditorData(self, editor, index):
        editor.setText(index.data() or "")

    def setModelData(self, editor, model, index):
        model.setData(index, editor.text())


class _IntSpinDelegate(QStyledItemDelegate):
    def __init__(self, minimum: int = 1, maximum: int = 100000, parent=None):
        super().__init__(parent)
        self._minimum = int(minimum)
        self._maximum = int(maximum)

    def createEditor(self, parent, option, index):
        editor = QSpinBox(parent)
        editor.setRange(self._minimum, self._maximum)
        editor.setFrame(False)
        editor.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        editor.setAlignment(Qt.AlignmentFlag.AlignCenter)
        editor.setKeyboardTracking(False)
        return editor

    def setEditorData(self, editor, index):
        try:
            value = int(float(index.data() or self._minimum))
        except Exception:
            value = self._minimum
        editor.setValue(max(self._minimum, min(self._maximum, value)))
        editor.lineEdit().selectAll()

    def setModelData(self, editor, model, index):
        model.setData(index, str(editor.value()))


class _OptionalFloatDelegate(QStyledItemDelegate):
    def __init__(self, minimum: float = -1e6, maximum: float = 1e6, decimals: int = 4, parent=None):
        super().__init__(parent)
        self._minimum = float(minimum)
        self._maximum = float(maximum)
        self._decimals = int(decimals)

    def createEditor(self, parent, option, index):
        editor = QDoubleSpinBox(parent)
        editor.setRange(self._minimum, self._maximum)
        editor.setDecimals(self._decimals)
        editor.setSingleStep(0.1)
        editor.setFrame(False)
        editor.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        editor.setAlignment(Qt.AlignmentFlag.AlignCenter)
        editor.setKeyboardTracking(False)
        editor.setSpecialValueText("")
        return editor

    def setEditorData(self, editor, index):
        text = str(index.data() or "").strip()
        if text == "":
            editor.lineEdit().selectAll()
            return
        try:
            editor.setValue(float(text))
        except Exception:
            editor.lineEdit().selectAll()
            return
        editor.lineEdit().selectAll()

    def setModelData(self, editor, model, index):
        text = editor.text().strip()
        if text == "":
            model.setData(index, "")
            return
        model.setData(index, f"{editor.value():g}")


class _SafeDoubleSpinBox(QDoubleSpinBox):
    """Calculator spin box without arrow buttons or accidental wheel changes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setKeyboardTracking(False)

    def wheelEvent(self, event):
        event.ignore()


class _SafeSpinBox(QSpinBox):
    """Integer counterpart used for the calculator frame count."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setKeyboardTracking(False)

    def wheelEvent(self, event):
        event.ignore()


class _SweepLineCalculator(QGroupBox):
    add_rows_requested = Signal(list)
    expanded_changed = Signal(bool)

    def __init__(self, smu_ctrl=None, safe_jump_spin=None, parent=None):
        super().__init__(parent)
        self._smu = smu_ctrl
        self._safe_jump_spin = safe_jump_spin
        self._label_auto = True
        self._body_visible = False
        self._calculated_rows: List[dict] = []
        self._calc_timer = QTimer(self)
        self._calc_timer.setSingleShot(True)
        self._calc_timer.setInterval(50)
        self._calc_timer.timeout.connect(self._recalculate)
        self._build()
        self._wire()
        self._recalculate()

    def _build(self):
        self.setObjectName("SweepLineCalculator")
        set_style_role(self, 'sweepCalculator')
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 3, 8, 3)
        root.setSpacing(6)

        self._toggle = QToolButton()
        self._toggle.setObjectName("SweepLineCalculatorToggle")
        self._toggle.setText("Sweep Line Calculator")
        self._toggle.setAccessibleName("Sweep Line Calculator")
        self._toggle.setProperty("fluentRole", "sectionHeader")
        self._toggle.setCheckable(True)
        self._toggle.setChecked(False)
        self._toggle.setArrowType(Qt.RightArrow)
        self._toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._toggle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        root.addWidget(self._toggle)

        self._body = QWidget()
        self._body.setVisible(False)
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        columns = QGridLayout()
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setHorizontalSpacing(8)
        columns.setVerticalSpacing(0)
        body.addLayout(columns)

        left_card = QFrame()
        left_card.setObjectName("SweepCalcCard")
        left_card.setMinimumWidth(500)
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(10, 8, 10, 9)
        left_layout.setSpacing(5)
        left_title = QLabel("Sweep definition")
        left_title.setObjectName("SweepCalcSectionTitle")
        left_layout.addWidget(left_title)

        right_card = QFrame()
        right_card.setObjectName("SweepCalcCard")
        right_card.setMinimumWidth(330)
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(10, 8, 10, 9)
        right_layout.setSpacing(5)

        columns.addWidget(left_card, 0, 0)
        columns.addWidget(right_card, 0, 1)
        columns.setColumnStretch(0, 3)
        columns.setColumnStretch(1, 2)

        eq = QGridLayout()
        eq.setContentsMargins(0, 0, 0, 0)
        eq.setHorizontalSpacing(5)
        eq.setVerticalSpacing(1)
        cond_lbl = QLabel("Condition:")
        cond_lbl.setFixedWidth(64)
        tg_lbl = QLabel("TG")
        set_style_role(tg_lbl, 'text', strong=True)
        self._op_combo = QComboBox()
        self._op_combo.addItems(["−", "+"])
        self._op_combo.setMinimumWidth(48)
        self._op_combo.setMaximumWidth(58)
        self._ratio_spin = _SafeDoubleSpinBox()
        self._ratio_spin.setRange(0.0, 100.0)
        self._ratio_spin.setDecimals(4)
        self._ratio_spin.setValue(0.9)
        self._ratio_spin.setMinimumWidth(96)
        self._ratio_spin.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        bg_lbl = QLabel("× BG =")
        set_style_role(bg_lbl, 'text', strong=True)
        self._constant_edit = QLineEdit("0")
        self._constant_edit.setPlaceholderText("0  or  [-4, 0, 4]  or  linspace(-4, 4, 5)")
        self._constant_edit.setMinimumWidth(150)
        self._constant_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._constant_edit.setToolTip(
            "Condition constants (V), between -200 and 200; at most 500 values.\n"
            + NUMERIC_SEQUENCE_HELP
        )
        eq.addWidget(cond_lbl, 0, 0)
        eq.addWidget(tg_lbl, 0, 1)
        eq.addWidget(self._op_combo, 0, 2)
        eq.addWidget(self._ratio_spin, 0, 3)
        eq.addWidget(bg_lbl, 0, 4)
        eq.addWidget(self._constant_edit, 0, 5)
        eq.setColumnStretch(3, 1)
        eq.setColumnStretch(5, 1)

        hint = QLabel("D = TG + r·BG     F = TG − r·BG")
        hint.setToolTip(
            "Doping D = TG + r·BG\n"
            "E-field F = TG − r·BG\n"
            "The condition row holds either D or F constant."
        )
        set_style_role(hint, 'text', tone='muted', size='caption')
        eq.addWidget(hint, 1, 1, 1, 5)
        left_layout.addLayout(eq)

        step_row = QHBoxLayout()
        step_row.setSpacing(5)
        step_lbl = QLabel("Vbg step:")
        step_lbl.setFixedWidth(78)
        self._vbg_step_spin = _SafeDoubleSpinBox()
        self._vbg_step_spin.setRange(0.001, 10.0)
        self._vbg_step_spin.setDecimals(4)
        self._vbg_step_spin.setValue(0.1)
        self._vbg_step_spin.setMinimumWidth(104)
        self._vbg_step_spin.setMaximumWidth(150)
        self._vbg_step_spin.setSuffix(" V")
        self._vbg_step_spin.setToolTip("Spacing between consecutive Vbg values. Sets the frames count. The Vtg step is derived: Vtg step = ratio × Vbg step.")
        step_row.addWidget(step_lbl)
        step_row.addWidget(self._vbg_step_spin)
        step_row.addStretch()
        left_layout.addLayout(step_row)

        limits_grid = QGridLayout()
        limits_grid.setContentsMargins(0, 0, 0, 0)
        limits_grid.setHorizontalSpacing(5)
        limits_grid.setVerticalSpacing(2)
        voltage_title = QLabel("Voltage limits  (min → max)")
        physical_title = QLabel("Physical limits  (min → max)")
        for label in (voltage_title, physical_title):
            set_style_role(label, 'text', tone='muted', size='caption', strong=True)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        limits_grid.addWidget(voltage_title, 0, 0, 1, 3)
        limits_grid.addWidget(physical_title, 0, 4, 1, 3)

        def _limit_spin(value: float, tooltip: str):
            spin = _SafeDoubleSpinBox()
            spin.setRange(-200.0, 200.0)
            spin.setDecimals(2)
            spin.setValue(value)
            spin.setMinimumWidth(98)
            spin.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            spin.setSuffix(" V")
            spin.setToolTip(tooltip)
            return spin

        self._vtg_min_spin = _limit_spin(-10.0, "Minimum Vtg")
        self._vtg_max_spin = _limit_spin(10.0, "Maximum Vtg")
        self._vbg_min_spin = _limit_spin(-10.0, "Minimum Vbg")
        self._vbg_max_spin = _limit_spin(10.0, "Maximum Vbg")
        self._doping_min_spin = _limit_spin(-20.0, "Minimum doping D")
        self._doping_max_spin = _limit_spin(20.0, "Maximum doping D")
        self._efield_min_spin = _limit_spin(-20.0, "Minimum E-field F")
        self._efield_max_spin = _limit_spin(20.0, "Maximum E-field F")

        for row, left_name, left_min, left_max, right_name, right_min, right_max in (
            (1, "Vtg", self._vtg_min_spin, self._vtg_max_spin,
             "D", self._doping_min_spin, self._doping_max_spin),
            (2, "Vbg", self._vbg_min_spin, self._vbg_max_spin,
             "F", self._efield_min_spin, self._efield_max_spin),
        ):
            limits_grid.addWidget(QLabel(left_name), row, 0)
            limits_grid.addWidget(left_min, row, 1)
            limits_grid.addWidget(left_max, row, 2)
            limits_grid.addWidget(QLabel(right_name), row, 4)
            limits_grid.addWidget(right_min, row, 5)
            limits_grid.addWidget(right_max, row, 6)
        limits_grid.setColumnMinimumWidth(3, 8)
        limits_grid.setColumnStretch(7, 1)
        left_layout.addLayout(limits_grid)

        vb_row = QHBoxLayout()
        vb_row.setSpacing(5)
        vb_lbl = QLabel("Fixed Vbias:")
        vb_lbl.setFixedWidth(78)
        self._vbias_spin = _SafeDoubleSpinBox()
        self._vbias_spin.setRange(-200.0, 200.0)
        self._vbias_spin.setDecimals(4)
        self._vbias_spin.setValue(0.0)
        self._vbias_spin.setMinimumWidth(104)
        self._vbias_spin.setMaximumWidth(150)
        self._vbias_spin.setSuffix(" V")
        self._include_vbias_chk = QCheckBox("Include")
        self._include_vbias_chk.setToolTip("Include this fixed source-drain bias in the batch row.")
        self._vbias_badge = QLabel("Vbias unavailable")
        self._vbias_badge.setToolTip("No usable Vbias Keithley channel is connected.")
        set_style_role(self._vbias_badge, 'text', tone='warning', size='caption')
        vb_row.addWidget(vb_lbl)
        vb_row.addWidget(self._vbias_spin)
        vb_row.addWidget(self._include_vbias_chk)
        vb_row.addWidget(self._vbias_badge)
        vb_row.addStretch()
        left_layout.addLayout(vb_row)
        from ui.bias_controls import Bias2Control
        self._bias2_control = Bias2Control(self)
        for spin in (self._bias2_control.voltage, self._bias2_control.offset):
            spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self._bias2_control.refresh_visibility(bool(getattr(cfg.smu, "vbias2_resource", "")))
        left_layout.addWidget(self._bias2_control)
        left_layout.addStretch(1)

        calc_hdr = QLabel("Calculated sweep")
        calc_hdr.setObjectName("SweepCalcSectionTitle")
        right_layout.addWidget(calc_hdr)

        def _res_spin():
            s = _SafeDoubleSpinBox()
            s.setRange(-200.0, 200.0)
            s.setDecimals(4)
            s.setReadOnly(True)
            s.setToolTip(
                "Calculated endpoint. Change the condition or limits to update this value."
            )
            s.setMinimumWidth(118)
            s.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            return s

        results_grid = QGridLayout()
        results_grid.setContentsMargins(0, 0, 0, 0)
        results_grid.setHorizontalSpacing(8)
        results_grid.setVerticalSpacing(2)
        start_title = QLabel("Start")
        stop_title = QLabel("Stop")
        for label in (start_title, stop_title):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            set_style_role(label, 'text', tone='muted', size='caption')
        results_grid.addWidget(start_title, 0, 1)
        results_grid.addWidget(stop_title, 0, 2)

        results_grid.addWidget(QLabel("Vtg"), 1, 0)
        self._vtg_start_spin = _res_spin()
        results_grid.addWidget(self._vtg_start_spin, 1, 1)
        self._vtg_stop_spin = _res_spin()
        results_grid.addWidget(self._vtg_stop_spin, 1, 2)

        results_grid.addWidget(QLabel("Vbg"), 2, 0)
        self._vbg_start_spin = _res_spin()
        results_grid.addWidget(self._vbg_start_spin, 2, 1)
        self._vbg_stop_spin = _res_spin()
        results_grid.addWidget(self._vbg_stop_spin, 2, 2)
        results_grid.setColumnStretch(3, 1)
        results_grid.setColumnStretch(1, 1)
        results_grid.setColumnStretch(2, 1)
        right_layout.addLayout(results_grid)

        self._derived_range_lbl = QLabel("D  —    F  —")
        self._derived_range_lbl.setToolTip("Derived doping D and E-field F at the start and stop points.")
        set_style_role(self._derived_range_lbl, 'text', tone='muted', size='caption')
        self._derived_range_lbl.setWordWrap(True)
        self._derived_range_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        right_layout.addWidget(self._derived_range_lbl)

        self._multi_preview = QTableWidget(0, 4)
        self._multi_preview.setHorizontalHeaderLabels(
            ["Condition", "Vtg start → stop", "Vbg start → stop", "Frames"]
        )
        self._multi_preview.verticalHeader().setVisible(False)
        self._multi_preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._multi_preview.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._multi_preview.setAlternatingRowColors(True)
        self._multi_preview.setMaximumHeight(150)
        self._multi_preview.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        fit_table_columns(self._multi_preview, (120, 160, 160, 56))
        for column, tooltip in enumerate(
            (
                "Generated condition label.",
                "Top-gate voltage from sweep start to stop.",
                "Back-gate voltage from sweep start to stop.",
                "Number of sweep points.",
            )
        ):
            header_item = self._multi_preview.horizontalHeaderItem(column)
            if header_item is not None:
                header_item.setToolTip(tooltip)
        self._multi_preview.setToolTip(
            "Preview of every batch row generated from the constant array."
        )
        self._multi_preview.hide()
        right_layout.addWidget(self._multi_preview)

        row_c = QHBoxLayout()
        row_c.setSpacing(6)
        row_c.addWidget(QLabel("Frames"))
        self._frames_spin = _SafeSpinBox()
        self._frames_spin.setRange(2, 1_000_000)
        self._frames_spin.setFixedWidth(72)
        row_c.addWidget(self._frames_spin)
        row_c.addSpacing(8)
        repeat_label = QLabel("Repeat")
        repeat_label.setToolTip(
            "Number of file acquisitions assigned to every batch row generated "
            "by this calculator."
        )
        self._repeat_spin = _SafeSpinBox()
        self._repeat_spin.setRange(1, 100_000)
        self._repeat_spin.setValue(1)
        self._repeat_spin.setFixedWidth(68)
        self._repeat_spin.setToolTip(
            "Repeat each generated sweep row this many times."
        )
        row_c.addWidget(repeat_label)
        row_c.addWidget(self._repeat_spin)
        self._vtg_step_lbl = QLabel("ΔVtg 0.0000 V")
        self._vbg_step_lbl = QLabel("ΔVbg 0.0000 V")
        set_style_role(self._vtg_step_lbl, 'text', tone='secondary', size='caption')
        set_style_role(self._vbg_step_lbl, 'text', tone='secondary', size='caption')
        row_c.addWidget(self._vtg_step_lbl)
        row_c.addWidget(self._vbg_step_lbl)
        row_c.addStretch()
        right_layout.addLayout(row_c)

        row_d = QHBoxLayout()
        row_d.setSpacing(6)
        row_d.addWidget(QLabel("Condition label"))
        self._condition_edit = QLineEdit()
        row_d.addWidget(self._condition_edit, stretch=1)
        right_layout.addLayout(row_d)

        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        right_layout.addWidget(self._status_lbl)
        right_layout.addStretch(1)

        self._add_btn = QPushButton("Add to Batch Table  ▸")
        self._add_btn.setObjectName("SweepCalcPrimary")
        right_layout.addWidget(self._add_btn)

        root.addWidget(self._body)

    def _wire(self):
        self._toggle.toggled.connect(self._on_toggle)
        for w in (
            self._op_combo,
            self._ratio_spin,
            self._vbg_step_spin,
            self._vtg_min_spin,
            self._vtg_max_spin,
            self._vbg_min_spin,
            self._vbg_max_spin,
            self._doping_min_spin,
            self._doping_max_spin,
            self._efield_min_spin,
            self._efield_max_spin,
        ):
            if hasattr(w, "valueChanged"):
                w.valueChanged.connect(self._schedule_recalc)
            else:
                w.currentTextChanged.connect(self._on_equation_changed)
        self._op_combo.currentTextChanged.connect(self._on_equation_changed)
        self._ratio_spin.valueChanged.connect(self._on_equation_changed)
        self._constant_edit.textChanged.connect(self._on_equation_changed)
        self._condition_edit.textEdited.connect(self._on_label_edited)
        self._frames_spin.valueChanged.connect(self._update_result_step_labels)
        self._repeat_spin.valueChanged.connect(self._recalculate)
        for w in (self._vtg_start_spin, self._vtg_stop_spin, self._vbg_start_spin, self._vbg_stop_spin):
            w.valueChanged.connect(self._on_result_edited)
        self._include_vbias_chk.toggled.connect(self._recalculate)
        self._vbias_spin.valueChanged.connect(self._recalculate)
        self._bias2_control.changed.connect(self._recalculate)
        self._add_btn.clicked.connect(self._on_add_clicked)
        self.set_vbias_available(self._vbias_available())

    def _on_toggle(self, checked: bool):
        self._body.setVisible(checked)
        self._toggle.setArrowType(Qt.DownArrow if checked else Qt.RightArrow)
        self.updateGeometry()
        self.expanded_changed.emit(bool(checked))

    def _schedule_recalc(self, *_args):
        self._add_btn.setEnabled(False)
        self._calc_timer.start()

    def _on_equation_changed(self, *_args):
        self._label_auto = True
        self._schedule_recalc()

    def _on_label_edited(self, *_args):
        self._label_auto = False
        self._schedule_recalc()

    def _set_status(self, text: str = "", tone: str = "muted"):
        self._status_lbl.setText(text)
        set_style_role(self._status_lbl, tone=tone)
        self._status_lbl.setVisible(bool(text))

    def _update_result(self, result_tuple, frames: int):
        vbg_start, vbg_stop, vtg_start, vtg_stop = result_tuple
        for spin, value in (
            (self._vtg_start_spin, vtg_start),
            (self._vtg_stop_spin, vtg_stop),
            (self._vbg_start_spin, vbg_start),
            (self._vbg_stop_spin, vbg_stop),
        ):
            spin.blockSignals(True)
            spin.setValue(float(value))
            spin.blockSignals(False)
        if not self._frames_spin.hasFocus():
            self._frames_spin.blockSignals(True)
            self._frames_spin.setValue(max(2, int(frames)))
            self._frames_spin.blockSignals(False)
        self._update_result_step_labels()

    def _update_result_step_labels(self):
        frames = max(int(self._frames_spin.value()), 2)
        vtg_step = abs(self._vtg_stop_spin.value() - self._vtg_start_spin.value()) / max(frames - 1, 1)
        vbg_step = abs(self._vbg_stop_spin.value() - self._vbg_start_spin.value()) / max(frames - 1, 1)
        self._vtg_step_lbl.setText(f"ΔVtg {vtg_step:.4f} V")
        self._vbg_step_lbl.setText(f"ΔVbg {vbg_step:.4f} V")
        ratio = float(self._ratio_spin.value())
        d0 = self._vtg_start_spin.value() + ratio * self._vbg_start_spin.value()
        d1 = self._vtg_stop_spin.value() + ratio * self._vbg_stop_spin.value()
        f0 = self._vtg_start_spin.value() - ratio * self._vbg_start_spin.value()
        f1 = self._vtg_stop_spin.value() - ratio * self._vbg_stop_spin.value()
        self._derived_range_lbl.setText(
            f"D  {d0:.4f} → {d1:.4f} V     "
            f"F  {f0:.4f} → {f1:.4f} V"
        )

    def _calculated_row_error(self) -> Optional[str]:
        return self._endpoint_error(
            (
                self._vbg_start_spin.value(),
                self._vbg_stop_spin.value(),
                self._vtg_start_spin.value(),
                self._vtg_stop_spin.value(),
            )
        )

    def _endpoint_error(self, result_tuple) -> Optional[str]:
        ratio = float(self._ratio_spin.value())
        vtg_tolerance = 0.5 * (10.0 ** -self._vtg_start_spin.decimals()) + 1e-12
        vbg_tolerance = 0.5 * (10.0 ** -self._vbg_start_spin.decimals()) + 1e-12
        physical_tolerance = vtg_tolerance + abs(ratio) * vbg_tolerance
        vbg_start, vbg_stop, vtg_start, vtg_stop = result_tuple
        endpoints = (
            (vtg_start, vbg_start),
            (vtg_stop, vbg_stop),
        )
        limits = (
            ("Vtg", self._vtg_min_spin.value(), self._vtg_max_spin.value(), vtg_tolerance),
            ("Vbg", self._vbg_min_spin.value(), self._vbg_max_spin.value(), vbg_tolerance),
            (
                "Doping",
                self._doping_min_spin.value(),
                self._doping_max_spin.value(),
                physical_tolerance,
            ),
            (
                "E-field",
                self._efield_min_spin.value(),
                self._efield_max_spin.value(),
                physical_tolerance,
            ),
        )
        for index, (vtg, vbg) in enumerate(endpoints, start=1):
            values = (vtg, vbg, vtg + ratio * vbg, vtg - ratio * vbg)
            if not all(np.isfinite(value) for value in values):
                return "Calculated row contains a non-finite value."
            for value, (name, lower, upper, tolerance) in zip(values, limits):
                if value < lower - tolerance or value > upper + tolerance:
                    return (
                        f"Endpoint {index} has {name} = {value:.4f} V, outside "
                        f"the {lower:.4f} to {upper:.4f} V limits."
                    )
        return None

    def _on_result_edited(self, *_args):
        self._update_result_step_labels()
        error = self._calculated_row_error()
        if error:
            self._set_status(f"✗ {error}", 'danger')
            self._add_btn.setEnabled(False)
        else:
            self._set_status("")
            self._add_btn.setEnabled(True)

    def set_vbias_available(self, available: bool):
        self._vbias_badge.setVisible(not available)
        self._recalculate()

    def _vbias_available(self) -> bool:
        if self._smu is None:
            return False
        if hasattr(self._smu, "has_vbias"):
            return bool(getattr(self._smu, "has_vbias"))
        return bool(getattr(self._smu, "is_connected", False))

    def _recalculate(self):
        self._calculated_rows = []
        self._multi_preview.hide()
        self._add_btn.setText("Add to Batch Table  ▸")
        op = self._op_combo.currentText()
        ratio = float(self._ratio_spin.value())
        try:
            constants = _parse_sweep_constants(self._constant_edit.text())
        except ValueError as exc:
            self._calculated_rows = []
            self._multi_preview.hide()
            self._set_status(f"✗ {exc}", 'danger')
            self._add_btn.setText("Add to Batch Table")
            self._add_btn.setEnabled(False)
            return
        constant = constants[0]
        vbg_step = float(self._vbg_step_spin.value())
        vtg_min = float(self._vtg_min_spin.value())
        vtg_max = float(self._vtg_max_spin.value())
        vbg_min = float(self._vbg_min_spin.value())
        vbg_max = float(self._vbg_max_spin.value())
        doping_min = float(self._doping_min_spin.value())
        doping_max = float(self._doping_max_spin.value())
        efield_min = float(self._efield_min_spin.value())
        efield_max = float(self._efield_max_spin.value())

        if vtg_min >= vtg_max:
            self._set_status("✗ Vtg limit: min must be less than max.", 'danger')
            self._add_btn.setEnabled(False)
            return
        if vbg_min >= vbg_max:
            self._set_status("✗ Vbg limit: min must be less than max.", 'danger')
            self._add_btn.setEnabled(False)
            return
        if doping_min >= doping_max:
            self._set_status("✗ Doping limit: min must be less than max.", 'danger')
            self._add_btn.setEnabled(False)
            return
        if efield_min >= efield_max:
            self._set_status("✗ E-field limit: min must be less than max.", 'danger')
            self._add_btn.setEnabled(False)
            return

        if len(constants) > 1:
            self._recalculate_multiple(
                constants,
                op=op,
                ratio=ratio,
                vbg_step=vbg_step,
                vtg_min=vtg_min,
                vtg_max=vtg_max,
                vbg_min=vbg_min,
                vbg_max=vbg_max,
                doping_min=doping_min,
                doping_max=doping_max,
                efield_min=efield_min,
                efield_max=efield_max,
            )
            return

        result = _solve_condition_line(
            op,
            ratio,
            constant,
            vtg_min,
            vtg_max,
            vbg_min,
            vbg_max,
            doping_min,
            doping_max,
            efield_min,
            efield_max,
        )
        if result is None:
            if ratio < 1e-9 and not (vtg_min <= constant <= vtg_max):
                self._set_status(f"✗ Vtg = {constant:.4f} V is outside the Vtg limits.", 'danger')
            else:
                self._set_status(
                    "✗ No valid segment satisfies the Vtg, Vbg, doping, and E-field limits.",
                    'danger',
                )
            self._add_btn.setEnabled(False)
            return

        frames = _compute_frames_from_step(result[0], result[1], vbg_step)
        if frames < 2:
            self._set_status("✗ Segment too short for one step: reduce Vbg step or widen limits.", 'danger')
            self._add_btn.setEnabled(False)
            return

        self._update_result(result, frames)
        endpoint_error = self._calculated_row_error()
        if endpoint_error:
            self._set_status(f"✗ {endpoint_error}", 'danger')
            self._add_btn.setEnabled(False)
            return
        if self._label_auto:
            self._condition_edit.blockSignals(True)
            self._condition_edit.setText(_format_condition_label(op, ratio, constant))
            self._condition_edit.blockSignals(False)

        frames_now = max(int(self._frames_spin.value()), 2)
        vtg_step = abs(self._vtg_stop_spin.value() - self._vtg_start_spin.value()) / max(frames_now - 1, 1)
        vbg_step_actual = abs(self._vbg_stop_spin.value() - self._vbg_start_spin.value()) / max(frames_now - 1, 1)
        safe_jump = float(self._safe_jump_spin.value()) if self._safe_jump_spin is not None else float("inf")
        msg = ""
        tone = 'muted'
        if ratio < 1e-9:
            msg = f"ℹ Ratio ≈ 0: sweeping Vbg across limits at fixed Vtg = {constant:.4f} V."
        elif not np.isfinite(vtg_step) or not np.isfinite(vbg_step_actual):
            msg = "✗ Calculation produced invalid values — check inputs."
            tone = 'danger'
            self._add_btn.setEnabled(False)
            self._set_status(msg, tone)
            return
        elif vtg_step > safe_jump + 1e-12:
            max_vbg = safe_jump / max(ratio, 1e-12)
            msg = f"⚠ Vtg step ≈ {vtg_step:.4f} V exceeds safe jump {safe_jump:.3f} V. Reduce Vbg step to ≤ {max_vbg:.4f} V."
            tone = 'warning'
        elif vbg_step_actual > safe_jump + 1e-12:
            needed = int(np.ceil(abs(self._vbg_stop_spin.value() - self._vbg_start_spin.value()) / safe_jump)) + 1
            msg = f"⚠ Vbg step ≈ {vbg_step_actual:.4f} V exceeds safe jump {safe_jump:.3f} V. Increase frames to ≥ {needed}."
            tone = 'warning'
        elif frames_now > 10000:
            msg = f"⚠ Large sweep: {frames_now} points."
            tone = 'warning'
        elif abs(self._vbg_stop_spin.value() - self._vbg_start_spin.value()) < 2.0 * vbg_step:
            msg = f"⚠ Only {frames_now} point(s) will be sampled. Reduce step size."
            tone = 'warning'
        elif self._include_vbias_chk.isChecked() and not self._vbias_available():
            msg = f"⚠ Vbias set to {self._vbias_spin.value():.4f} V, but its Keithley channel is unavailable."
            tone = 'warning'
        self._set_status(msg, tone)
        displayed_result = (
            self._vbg_start_spin.value(),
            self._vbg_stop_spin.value(),
            self._vtg_start_spin.value(),
            self._vtg_stop_spin.value(),
        )
        self._calculated_rows = [
            self._batch_row_for_result(constant, displayed_result, frames_now, 1)
        ]
        self._add_btn.setEnabled(True)

    def _batch_row_for_result(
        self,
        constant: float,
        result_tuple,
        frames: int,
        total: int,
    ) -> dict:
        vbg_start, vbg_stop, vtg_start, vtg_stop = result_tuple
        auto_label = _format_condition_label(
            self._op_combo.currentText(), self._ratio_spin.value(), constant
        )
        custom_label = self._condition_edit.text().strip()
        if self._label_auto or not custom_label:
            label = auto_label
        elif total == 1:
            label = custom_label
        else:
            constant_token = auto_label.rsplit("=", 1)[-1]
            label = f"{custom_label}_{constant_token}"
        return {
            "Run": True,
            "When": "",
            "MeasurePower": False,
            "condition_label": label,
            "repeat": int(self._repeat_spin.value()),
            "frames": int(frames),
            "Vbg_start": float(vbg_start),
            "Vbg_stop": float(vbg_stop),
            "Vtg_start": float(vtg_start),
            "Vtg_stop": float(vtg_stop),
            "Vbias_start": float(self._vbias_spin.value()) if self._include_vbias_chk.isChecked() else "",
            "Vbias_stop": float(self._vbias_spin.value()) if self._include_vbias_chk.isChecked() else "",
            "bias2_mode": self._bias2_control.settings()["bias2_mode"],
            "Vbias2_start": self._bias2_control.settings()["vbias2_v"],
            "Vbias2_stop": self._bias2_control.settings()["vbias2_v"],
            "bias2_offset_v": self._bias2_control.settings()["bias2_offset_v"],
        }

    def _show_multi_preview(self, entries: Sequence[Tuple[float, Optional[dict], str]]):
        table = self._multi_preview
        table.setRowCount(len(entries))
        for row_index, (constant, row, error) in enumerate(entries):
            if row is None:
                values = [
                    _format_condition_label(
                        self._op_combo.currentText(), self._ratio_spin.value(), constant
                    ),
                    "Invalid", "", "",
                ]
            else:
                values = [
                    row["condition_label"],
                    f"{row['Vtg_start']:.4g} → {row['Vtg_stop']:.4g}",
                    f"{row['Vbg_start']:.4g} → {row['Vbg_stop']:.4g}",
                    str(row["frames"]),
                ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if error:
                    item.setToolTip(error)
                    item.setBackground(QColor("#fde8e7"))
                table.setItem(row_index, column, item)
        table.setVisible(True)

    def _recalculate_multiple(
        self,
        constants: Sequence[float],
        *,
        op: str,
        ratio: float,
        vbg_step: float,
        vtg_min: float,
        vtg_max: float,
        vbg_min: float,
        vbg_max: float,
        doping_min: float,
        doping_max: float,
        efield_min: float,
        efield_max: float,
    ):
        entries: List[Tuple[float, Optional[dict], str]] = []
        rows: List[dict] = []
        warnings: List[str] = []
        total = len(constants)
        safe_jump = (
            float(self._safe_jump_spin.value())
            if self._safe_jump_spin is not None
            else float("inf")
        )

        for constant in constants:
            result = _solve_condition_line(
                op,
                ratio,
                constant,
                vtg_min,
                vtg_max,
                vbg_min,
                vbg_max,
                doping_min,
                doping_max,
                efield_min,
                efield_max,
            )
            if result is None:
                error = "No valid segment satisfies all voltage and physical limits."
                entries.append((constant, None, error))
                continue
            frames = _compute_frames_from_step(result[0], result[1], vbg_step)
            if frames < 2:
                error = "Segment too short for one step."
                entries.append((constant, None, error))
                continue
            displayed_result = tuple(round(float(value), 4) for value in result)
            error = self._endpoint_error(displayed_result)
            if error:
                entries.append((constant, None, error))
                continue
            row = self._batch_row_for_result(
                constant, displayed_result, frames, total
            )
            rows.append(row)
            entries.append((constant, row, ""))
            vtg_step = abs(row["Vtg_stop"] - row["Vtg_start"]) / max(frames - 1, 1)
            vbg_step_actual = abs(row["Vbg_stop"] - row["Vbg_start"]) / max(frames - 1, 1)
            if max(vtg_step, vbg_step_actual) > safe_jump + 1e-12:
                warnings.append(row["condition_label"])

        self._show_multi_preview(entries)
        first_valid = next((entry[1] for entry in entries if entry[1] is not None), None)
        if first_valid is not None:
            self._update_result(
                (
                    first_valid["Vbg_start"],
                    first_valid["Vbg_stop"],
                    first_valid["Vtg_start"],
                    first_valid["Vtg_stop"],
                ),
                first_valid["frames"],
            )
            if self._label_auto:
                self._condition_edit.blockSignals(True)
                self._condition_edit.setText(first_valid["condition_label"])
                self._condition_edit.blockSignals(False)

        invalid_count = total - len(rows)
        if invalid_count:
            first_error = next(error for _constant, _row, error in entries if error)
            self._calculated_rows = []
            self._set_status(
                f"✗ {invalid_count} of {total} constants are invalid. {first_error}",
                'danger',
            )
            self._add_btn.setText(f"Add {total} Rows to Batch Table")
            self._add_btn.setEnabled(False)
            return

        self._calculated_rows = rows
        self._add_btn.setText(f"Add All {total} Rows to Batch Table  ▸")
        if warnings:
            self._set_status(
                f"⚠ Calculated {total} rows; {len(warnings)} exceed the configured safe jump.",
                'warning',
            )
        elif self._include_vbias_chk.isChecked() and not self._vbias_available():
            self._set_status(
                f"⚠ Calculated {total} rows with Vbias, but its Keithley channel is unavailable.",
                'warning',
            )
        else:
            self._set_status(f"✓ Calculated {total} sweep rows.", 'success')
        self._add_btn.setEnabled(True)

    def _on_add_clicked(self):
        if not self._calculated_rows:
            return
        if len(self._calculated_rows) == 1:
            constant = _parse_sweep_constants(self._constant_edit.text())[0]
            displayed_result = (
                self._vbg_start_spin.value(),
                self._vbg_stop_spin.value(),
                self._vtg_start_spin.value(),
                self._vtg_stop_spin.value(),
            )
            error = self._endpoint_error(displayed_result)
            if error:
                self._set_status(f"✗ {error}", 'danger')
                self._add_btn.setEnabled(False)
                return
            self._calculated_rows = [
                self._batch_row_for_result(
                    constant,
                    displayed_result,
                    int(self._frames_spin.value()),
                    1,
                )
            ]
        if self._include_vbias_chk.isChecked() and not self._vbias_available():
            QMessageBox.information(
                self,
                "Vbias Keithley unavailable",
                f"The generated rows include Vbias = {self._vbias_spin.value():.4f} V. Run will remain blocked until a healthy Vbias Keithley channel is connected.",
            )
        self.add_rows_requested.emit(
            [dict(row) for row in self._calculated_rows]
        )


# ── Run worker ────────────────────────────────────────────────────────────────

class _RunWorker(QObject):
    log            = Signal(str)
    progress       = Signal(int, int)          # (done_files, total_files) — drives tree
    frame_progress = Signal(int, int)          # (done_frames, total_frames) — drives progress bar
    active_frame   = Signal(int, str, int, int, int)
    tree_update    = Signal(int, str, int)
    incident       = Signal(object)
    acquisition_ready = Signal(object)
    finalizing     = Signal()
    startup_phase  = Signal(str)
    metadata_ready = Signal(object)
    finished       = Signal(bool, str)
    error          = Signal(str)

    def __init__(
        self,
        final_sequence: List[dict],
        df_batch: pd.DataFrame,
        *,
        lf6_ctrl=None, smu_ctrl=None,
        rotation_ctrl=None, stage_ctrl=None, pm_ctrl=None,
        out_dir: Path,
        run_meta: Dict[str, Any],
        filename_parts: List[str],
        stop_event: threading.Event,
        preview_event: Optional[threading.Event] = None,
        acquisition_schedule: Optional[Sequence[Dict[str, Any]]] = None,
        metadata_run=None,
        files_before: Optional[Sequence[Path]] = None,
        startup_metadata: Optional[dict] = None,
    ) -> None:
        super().__init__()
        self._seq      = final_sequence
        self._batch    = df_batch
        self._lf6      = lf6_ctrl
        self._smu      = smu_ctrl
        self._rot      = rotation_ctrl
        self._stage    = stage_ctrl
        self._pm       = pm_ctrl
        self._out_dir  = out_dir
        self._meta     = dict(run_meta)
        self._meta["power_correction_factor"] = power_correction_factor(run_meta.get("power_correction_factor"))
        self._spectrometer_defaults = dict(run_meta.get("spectrometer_defaults") or {
            "Center Wavelength (nm)": float(cfg.lf6.center_nm),
            "Exposure Time (ms)": float(cfg.lf6.exposure_ms),
            "Accumulations (EPF)": int(cfg.lf6.accumulations),
        })
        self._meta["spectrometer_defaults"] = dict(self._spectrometer_defaults)
        self._meta.setdefault('active_detector_setup', getattr(lf6_ctrl, 'backend', None))
        identity = local_detector_identity(lf6_ctrl, 'winspec_ingaas')
        if identity is not None:
            preferred = getattr(cfg.lf6, 'local_winusb_exposure_ms', None)
            default_exposure = self._spectrometer_defaults[_SPECTROMETER_PARAMS[1]] if preferred is None else preferred
            self._meta.setdefault('local_winusb_exposure_ms', local_exposure(identity).default(default_exposure))
        self._parts    = list(filename_parts)
        self._stop     = stop_event
        self._preview_event = preview_event
        self._schedule = list(acquisition_schedule) if acquisition_schedule is not None else (
            _build_acquisition_schedule(self._seq, self._batch)
        )
        self._active_run_context: Dict[str, Any] = {}
        self._metadata_run = metadata_run
        self._startup_metadata = dict(startup_metadata) if startup_metadata is not None else None
        self.preparing_run = startup_metadata is not None
        self._file_metadata = DualGateFileMetadata(metadata_run)
        self._metadata_finalizing = threading.Event()
        self.metadata_failed = False
        self.cleanup_failed = False
        self._files_before = set(files_before or []) if startup_metadata is not None else (
            set(files_before) if files_before is not None else set(_experiment_output_files(out_dir)))
        self._setup_sequence = False
        self._requested_setups = set()
        self._active_recipe = None
        self._required_smu_roles = ()
        self._required_optical_axes = ()
        if startup_metadata is None:
            self._resolve_run_requirements()

    def _resolve_run_requirements(self):
        self._requested_setups = _requested_setups(self._schedule)
        self._setup_sequence = bool(self._requested_setups)
        self._required_smu_roles = _required_smu_roles(self._seq, self._batch, self._schedule)
        self._required_optical_axes = _required_optical_axes(self._seq, self._schedule)

    def _prepare_run_metadata(self):
        """Validate and durably save the applied plan before any device command."""
        if self._startup_metadata is None:
            return
        started = time.monotonic()
        self.startup_phase.emit("Validating run plan...")
        self.log.emit("Validating the applied run plan...")
        if self._stop.is_set():
            raise _StopRequested()
        _validate_plan_budget(len(self._seq), self._batch,
                              nested=bool(self._startup_metadata.get("nested")))
        issues = _validate_safe_jumps(self._seq, self._batch,
                                     self._startup_metadata["safe_jump_V"], self._schedule)
        if issues:
            raise _RunFlowError("planning", issues[0])
        self._resolve_run_requirements()
        station_issue = _scan_station_issue(self._requested_setups, active_backend=getattr(self._lf6, "backend", ""))
        if station_issue:
            raise _RunFlowError("acquisition", station_issue)
        if self._stop.is_set():
            raise _StopRequested()
        self.log.emit(f"Run plan validated in {time.monotonic() - started:.2f} s.")
        self.startup_phase.emit("Saving run plan...")
        self.log.emit("Saving run plan before instrument preparation...")
        started = time.monotonic()
        try:
            # One worker-owned inventory scan also excludes older outputs from
            # terminal registration. Never scan this directory on the GUI thread.
            self._files_before = set(_experiment_output_files(self._out_dir))
            if self._stop.is_set():
                raise _StopRequested()
            self._metadata_run = ExperimentMetadataService(self._out_dir).begin(
                "dual_gate_sweep", self._meta["device_id"], output_dir=self._out_dir,
                settings=self._meta, instruments=self._startup_metadata["instruments"])
            self._file_metadata = DualGateFileMetadata(self._metadata_run)
            self.metadata_ready.emit(self._metadata_run)
            plan = self._meta.get("executed_plan", {})
            recorded = self._metadata_run.record_event(
                "plan_requested", plan_id="dual-gate-plan-1",
                plan_summary={"sequence_count": len(plan.get("sequence", [])),
                              "batch_rows": len(plan.get("batch_table", []))})
            if recorded is None:
                raise RuntimeError("Run plan event could not be durably recorded")
        except _StopRequested:
            raise
        except Exception as exc:
            self.metadata_failed = True
            raise _RunFlowError("metadata", f"Run plan could not be saved: {exc}") from exc
        self.log.emit(f"Run plan saved in {time.monotonic() - started:.2f} s.")
        if self._stop.is_set():
            raise _StopRequested()
        self.startup_phase.emit("Preparing instruments...")
        self.log.emit("Preparing instruments...")

    @property
    def metadata_finalizing(self) -> bool:
        return self._metadata_finalizing.is_set()

    def _finalize_metadata(self, failed: bool, stopped: bool, message: str) -> None:
        run = self._metadata_run
        if run is None:
            return
        self._metadata_finalizing.set()
        self.finalizing.emit()
        self.log.emit("Saving experiment metadata...")
        try:
            run.metadata.setdefault("summary", {}).update(
                completed_points=self._file_metadata.completed_points,
                metadata_recording_policy="file")
            files = [
                {"path": path, "role": "raw" if path.suffix.lower() == ".csv" else "intermediate"}
                for path in _experiment_output_files(run.path.parent)
                if path != run.path and path not in self._files_before
                and path.suffix.lower() in {".csv", ".log", ".json", ".jsonl", ".txt"}
            ]
            if failed:
                result = run.fail(message, files=files)
            elif stopped:
                result = run.cancel(message, files=files)
            else:
                result = run.complete({"message": message,
                                       "completed_points": self._file_metadata.completed_points,
                                       "metadata_recording_policy": "file"}, files=files)
            if not failed and result["status"] == "failed":
                raise RuntimeError((result.get("error") or {}).get("message", "Metadata recording failed"))
        finally:
            self._metadata_finalizing.clear()

    def _wait_for_voltage_settle(self, *, initial_ramp: bool) -> None:
        """Wait after a completed voltage move while keeping Stop responsive."""
        setting_key = (
            "initial_voltage_settle_s" if initial_ramp else "voltage_settle_s"
        )
        fallback_settle_s = (
            self._meta.get("voltage_settle_s", cfg.ramp.settle_s)
            if initial_ramp
            else cfg.ramp.settle_s
        )
        settle_s = max(
            0.0,
            float(self._meta.get(setting_key, fallback_settle_s)),
        )
        if settle_s <= 0:
            return
        phase = "initial ramp" if initial_ramp else "voltage step"
        self.log.emit(f"    Settling after {phase} for {settle_s:g} s...")
        if self._stop.wait(settle_s):
            raise _StopRequested()

    def _record_interruption(self, status, message):
        try:
            self._file_metadata.interrupt(status, message, self._active_run_context)
        except Exception as exc:
            # Recording failure must not replace the original error or change
            # the hardware cleanup policy of an operator Stop.
            self.metadata_failed = True
            self.log.emit(f"Could not save interruption metadata: {exc}")

    def _close_output(self, writer, path, *, status, error=None):
        close_error = None
        try:
            writer.close()
        except Exception as exc:
            close_error = exc
        try:
            self._file_metadata.finish(
                path, status="failed" if close_error else status,
                csv_closed=close_error is None, error=error, close_error=close_error)
        except Exception as exc:
            self.metadata_failed = True
            self.log.emit(f"Could not save file metadata: {exc}")
            if error is None and close_error is None and status == "completed":
                raise _RunFlowError("metadata", str(exc)) from exc
        if close_error is not None:
            self.metadata_failed = True
            self.log.emit(f"CSV close error: {close_error}")
            if error is None:
                raise _RunFlowError("save", f"CSV close error: {close_error}") from close_error

    def _require_smu_ready(self):
        issues = _smu_readiness_issues(self._smu, self._required_smu_roles)
        if issues:
            raise _RunFlowError("SMU safety", issues[0])
        return self._smu.device

    def _recipe(self, ctx):
        setup = _setup_backend(ctx[_SETUP_PARAM])
        defaults = tuple(self._spectrometer_defaults[param] for param in _SPECTROMETER_PARAMS)
        pixis = tuple(ctx.get(param, default) for param, default in zip(_SPECTROMETER_PARAMS, defaults))
        if setup in _PAIRED_SETUPS:
            andor = tuple(ctx.get(param, default) for param, default in zip(_ANDOR_PARAMS, defaults))
            return (setup, *pixis, *andor)
        return (setup, float(pixis[0]), float(_detector_exposure_ms(self._meta, ctx)), int(pixis[2]))

    @staticmethod
    def _paired_recipes(recipe):
        keys = ("center_nm", "exposure_ms", "frames")
        andor_backend = _PAIRED_SETUPS[recipe[0]]
        return {"lightfield": dict(zip(keys, recipe[1:4])), andor_backend: dict(zip(keys, recipe[4:7]))}

    def _write_paired_point(self, writer, andor_backend, recipes, scalars, point_number, point_total):
        if self._stop.is_set():
            raise _StopRequested()
        try:
            records = self._lf6.acquire_station_pair(andor_backend, recipes, self._stop, owner="presets")
        except Exception as exc:
            if self._stop.is_set():
                raise _StopRequested() from exc
            raise _RunFlowError("acquisition", f"Detector pair error: {exc}") from exc
        try:
            paths = writer.write_point(point_number, records, scalars=scalars)
        except Exception as exc:
            written = ", ".join(
                _SETUP_LABELS.get(backend, str(backend))
                for backend in getattr(exc, "paths", {})
            )
            raise _RunFlowError(
                "save",
                f"Paired point {point_number} was not saved completely: {exc}"
                + (f" (written: {written})" if written else ""),
            ) from exc
        for backend, path in reversed(tuple(paths.items())):
            record = records[backend]
            settings = record.get("settings") or recipes[backend]
            payload = {
                **scalars, "csv_path": str(path), "measurement_setup": backend,
                "center_nm": settings.get("center_nm"), "exposure_ms": settings.get("exposure_ms"),
                "accumulations": settings.get("frames"), "mode": "spectrum",
                "axis_unit": record.get("axis_unit", "nm"),
                "point_index": point_number - 1, "point_number": point_number, "point_total": point_total,
            }
            if self._preview_event is not None and self._preview_event.is_set():
                payload["wavelengths"] = np.asarray(record["wavelengths"], dtype=float).copy()
                payload["data"] = np.asarray(record["counts"], dtype=float).copy()
            self.acquisition_ready.emit(payload)
        if len(paths) == 2:
            self._file_metadata.completed_points += 1
            return
        requires_recovery = any(record.get("recovery_required") for record in records.values())
        if self._stop.is_set() and not requires_recovery:
            raise _StopRequested()
        failed = ("{}: {}".format(_SETUP_LABELS[backend], records.get(backend, {}).get("error", "No capture result received"))
                  for backend in recipes if backend not in paths)
        raise _RunFlowError("acquisition", "Incomplete detector pair. " + ". ".join(failed))

    def _announce_detector(self, recipe) -> None:
        if len(self._requested_setups) > 1:
            self.log.emit(f"Detector: {_SETUP_LABELS[recipe[0]]}")

    def _prepare_setup(self, recipe) -> None:
        if self._stop.is_set():
            raise _StopRequested()
        if recipe[0] in _PAIRED_SETUPS:
            # The concurrent launcher configures each detector on its SDK owner.
            return
        prepare = getattr(self._lf6, 'prepare_scan_condition', None)
        if not callable(prepare):
            raise _RunFlowError('acquisition', 'Multi-setup scan preparation is unavailable.')
        try:
            identity = local_detector_identity(self._lf6, recipe[0])
            if identity is not None:
                local_exposure(identity).require(recipe[2])
            prepare(*recipe, 'device', self._stop)
            self._file_metadata.configuration_changed()
            if self._metadata_run is not None:
                bind_lightfield_metadata(self._lf6, self._metadata_run, capture_policy="file")
        except LocalWinUSBScanCancelled as exc:
            raise _StopRequested() from exc
        except Exception as exc:
            if self._stop.is_set() and not getattr(self._lf6, "local_winusb_active", False):
                raise _StopRequested() from exc
            raise _RunFlowError('acquisition', str(exc)) from exc

    @staticmethod
    def _same_spectral_headers(stored, current, axis_unit):
        if len(stored) != len(current):
            return False
        if axis_unit == "pixel":
            return stored == current
        return np.issubdtype(np.asarray(stored).dtype, np.number) and np.allclose(
            stored, current, rtol=0.0, atol=0.00005)

    def _configure_single_detector(self, prepare, **settings):
        if not getattr(self._lf6, "local_winusb_active", False):
            return prepare(**settings)
        try:
            identity = local_detector_identity(self._lf6)
            if identity is not None:
                local_exposure(identity).require(settings['exposure_ms'])
            return prepare(**settings, stop_event=self._stop)
        except LocalWinUSBScanCancelled as exc:
            raise _StopRequested() from exc

    def _return_smu_to_zero(self, device):
        settings = dict(ramp_step=max(float(cfg.ramp.step_V) * .5, 1e-6),
                        delay_s=float(cfg.ramp.delay_s) * 2., coordinated_gates=True)
        if "Vbias2" in self._required_smu_roles:
            settings["include_bias2"] = True
        if not hasattr(device, "ramp_all_to_zero_report"):
            return {}, list(device.ramp_all_to_zero(**settings) or [])
        roles = device.ramp_all_to_zero_report(**settings)
        errors = [f"{role}: {result.get('error', result.get('status'))}"
                  for role, result in roles.items() if result.get("status") != "reached_zero"]
        errors.extend(f"{role}: no zero-return report"
                      for role in self._required_smu_roles if role not in roles)
        return roles, errors

    def _zero_before_setup_switch(self) -> None:
        """A failed return to zero must block all later detector/gate commands."""
        self.log.emit('Returning gates to zero before switching measurement setup...')
        device = self._require_smu_ready()
        try:
            roles, errors = self._return_smu_to_zero(device)
            if errors:
                self._active_run_context["setup_switch_zero"] = {"roles": roles, "errors": errors}
                raise RuntimeError('; '.join(errors)) from getattr(device, "last_communication_error", None)
        except Exception as exc:
            self.cleanup_failed = True
            raise _RunFlowError('hardware', f'Return-to-zero failed before setup switch: {exc}') from exc
        if self._stop.is_set():
            raise _StopRequested()

    def _require_optical_ready(self) -> None:
        issues = _optical_readiness_issues(
            self._rot, self._stage, self._required_optical_axes
        )
        if issues:
            raise _RunFlowError("optical motion", issues[0])

    def _move_optical_checked(self, axis: str, target: float) -> None:
        """Move an axis with bounded completion and genuine readback checks."""
        if self._stop.is_set():
            raise _StopRequested()
        if axis in ("rot1", "rot2"):
            adapter = self._rot.adapter(axis) if self._rot is not None else None
        else:
            adapter = getattr(self._stage, "adapter", None) if self._stage is not None else None
        if adapter is None:
            raise _RunFlowError("optical motion", f"{axis} is requested but its adapter is unavailable.")
        try:
            from app.devices.motion_verification import move_and_verify

            actual = move_and_verify(adapter, float(target), stop_event=self._stop)
        except Exception as exc:
            if isinstance(exc, _StopRequested):
                raise
            if self._stop.is_set():
                raise _StopRequested() from exc
            raise _RunFlowError("optical motion", f"{axis} move to {float(target):g} failed: {exc}") from exc

    @Slot()
    def run(self) -> None:
        from app.engine.csv_writer import CSVWriter

        total_acq = sum(
            max(int(task["row"].get("repeat", 1)), 1)
            for task in self._schedule
        )
        if any(task.get("nested") for task in self._schedule):
            total_acq = _count_logical_streams(self._schedule)
        total_points = _count_total_points(
            self._seq, self._batch, self._schedule
        )
        done = 0
        done_frames = 0
        failed = False
        summary = "Run complete."
        hardware_error = None
        hardware_stage = "smu_io"
        hardware_traceback = ""
        hardware_started = False
        cleanup_report: Dict[str, Any] = {
            "attempted": False,
            "roles": {},
        }
        # Nested point tasks share one logical CSV stream across interleaved
        # points. Legacy whole-sweep tasks keep their original lifecycle.
        writer_cache: Dict[Tuple[Any, ...], Any] = {}
        stream_paths: Dict[Tuple[Any, ...], Path] = {}
        stream_power: Dict[Tuple[Any, ...], Tuple[Optional[float], Any]] = {}

        try:
            try:
                self._prepare_run_metadata()
            finally:
                self.preparing_run = False
            if self._stop.is_set():
                raise _StopRequested()
            setup_issues = _setup_readiness_issues(self._lf6, self._schedule, self._requested_setups)
            if setup_issues:
                raise _RunFlowError("acquisition", setup_issues[0])
            self._require_smu_ready()
            if "Vbias2" in self._required_smu_roles:
                validate_targets = getattr(self._smu, "validate_voltage_targets", None)
                if callable(validate_targets):
                    checked = set()
                    try:
                        for task in self._schedule:
                            point = task.get("gate_point") if task.get("nested") else None
                            if isinstance(point, dict):
                                pairs = [(point.get("Vbias"), point.get("Vbias2"))]
                            else:
                                sweep = _resolve_sweep_vectors(task["row"])
                                second = sweep["vbias2_points"]
                                first = sweep["vbias_points"]
                                pairs = zip(first if first is not None else [None] * len(second or []), second or [])
                            for first, second in pairs:
                                if second is None or (first, second) in checked:
                                    continue
                                checked.add((first, second))
                                targets = {"Vbias2": float(second)}
                                if first is not None:
                                    targets["Vbias"] = float(first)
                                validate_targets(targets)
                    except Exception as exc:
                        raise _RunFlowError("SMU safety", f"Bias voltage preflight failed: {exc}") from exc
            self._require_optical_ready()
            recipes = dict.fromkeys(self._recipe(task["ctx"]) for task in self._schedule) if self._setup_sequence else {}
            for recipe in recipes:
                if recipe[0] not in _PAIRED_SETUPS:
                    continue
                if self._stop.is_set():
                    raise _StopRequested()
                try:
                    self._lf6.validate_station_pair(_PAIRED_SETUPS[recipe[0]], self._paired_recipes(recipe))
                except Exception as exc:
                    raise _RunFlowError("acquisition", f"Detector pair preflight failed: {exc}") from exc
            if self._metadata_run is not None:
                bind_lightfield_metadata(self._lf6, self._metadata_run, capture_policy="file")
            hardware_started = True
            if self._setup_sequence:
                # Configure every distinct complete recipe before any gate write.
                for recipe_i, recipe in enumerate(recipes, 1):
                    self.log.emit(f"Preparing detector recipe {recipe_i}/{len(recipes)}: {recipe[0]}, {recipe[1]:g} nm...")
                    self._prepare_setup(recipe)
                self._active_recipe = None
            validate_centers = getattr(self._lf6, 'validate_scan_centers', None)
            if not self._setup_sequence and callable(validate_centers):
                try:
                    validate_centers([
                        task['ctx'].get('Center Wavelength (nm)', self._spectrometer_defaults['Center Wavelength (nm)'])
                        for task in self._schedule
                    ])
                except Exception as exc:
                    raise _RunFlowError('acquisition', str(exc)) from exc
            if self._setup_sequence and len(self._requested_setups) > 1:
                self.log.emit(f"Detector exit switches: {_count_setup_switches(self._schedule)}.")
            self.log.emit(
                f"Resolved run plan: {len(self._schedule)} ordered step(s), "
                f"{len(self._seq)} loop context(s), "
                f"{total_acq} logical acquisition(s), {total_points} sweep point(s)."
            )
            self.log.emit(
                f"Direct-jump mode active. Safe jump limit={float(cfg.ramp.safe_jump_V):g} V. "
                + ("Return to zero after measurement and before outer setup switches. "
                   if self._setup_sequence else "Return to zero after measurement. ")
                + "The paired gate ramp uses half the configured step and twice the delay per pair."
            )
            initial_settle_s = max(
                0.0,
                float(
                    self._meta.get(
                        "initial_voltage_settle_s",
                        self._meta.get("voltage_settle_s", cfg.ramp.settle_s),
                    )
                ),
            )
            point_settle_s = max(
                0.0,
                float(self._meta.get("voltage_settle_s", cfg.ramp.settle_s)),
            )
            self.log.emit(
                "Post-voltage settling: "
                f"{initial_settle_s:g} s after each initial ramp; "
                f"{point_settle_s:g} s after each later sweep step."
            )
            previous_ctx: Optional[Dict[str, Any]] = None
            # The gate state is scoped by the levels outside Gate points.  Inner
            # groups (for example a rotation pair) must not re-ramp or rewrite
            # an unchanged gate point for every spectrum.
            previous_gate_state: Optional[Tuple[Any, Tuple[float, float, Optional[float]]]] = None
            last_motion_values: Dict[str, Any] = {}
            stream_last_schedule: Dict[Tuple[Any, ...], int] = {
                _schedule_stream_key(task): index
                for index, task in enumerate(self._schedule)
                if task.get("nested")
            }

            def apply_nested_groups(task: Dict[str, Any], ctx: Dict[str, Any], *, before_point: bool) -> None:
                """Apply loop groups in the user-visible order around Gate points."""
                order_items = list(task.get("execution_order", []))
                point_level = next(
                    (i for i, item in enumerate(order_items) if item.get("kind") == "points"),
                    len(order_items),
                )
                values_by_group = dict(task.get("group_values", {}))
                for level_i, item in enumerate(order_items):
                    if item.get("kind") != "group":
                        continue
                    if (level_i < point_level) != bool(before_point):
                        continue
                    values = dict(values_by_group.get(str(item.get("id")), {}))
                    if self._setup_sequence and _SETUP_PARAM in values:
                        recipe = self._recipe(ctx)
                        if recipe != self._active_recipe:
                            if (before_point and self._active_recipe is not None
                                    and recipe[0] != self._active_recipe[0]):
                                self._zero_before_setup_switch()
                            self._prepare_setup(recipe)
                            self._active_recipe = recipe
                            self._announce_detector(recipe)
                    for param, value in values.items():
                        if self._stop.is_set():
                            raise _StopRequested()
                        if param in ("Center Wavelength (nm)", "Exposure Time (ms)", "Accumulations (EPF)"):
                            if self._setup_sequence:
                                continue
                            # A group owns only the parameters it contains.  Do
                            # not configure a later spectrometer parameter while
                            # applying an earlier group (CW/Exposure order is
                            # observable in both the controller and metadata).
                            if self._lf6 and self._lf6.is_connected and last_motion_values.get(param) != value:
                                prepare = getattr(self._lf6, "configure_for_acquisition", None)
                                if not callable(prepare):
                                    raise _RunFlowError("acquisition", "Spectrometer acquisition preparation is unavailable.")
                                spec_values = {
                                    "Center Wavelength (nm)": float(last_motion_values.get("Center Wavelength (nm)", self._spectrometer_defaults["Center Wavelength (nm)"])),
                                    "Exposure Time (ms)": float(last_motion_values.get("Exposure Time (ms)", _detector_exposure_ms(self._meta, {}))),
                                    "Accumulations (EPF)": int(last_motion_values.get("Accumulations (EPF)", self._spectrometer_defaults["Accumulations (EPF)"])),
                                }
                                spec_values[param] = value
                                self._configure_single_detector(
                                    prepare, center_nm=spec_values["Center Wavelength (nm)"],
                                    exposure_ms=spec_values["Exposure Time (ms)"],
                                    frames=spec_values["Accumulations (EPF)"],
                                )
                                self._file_metadata.configuration_changed()
                                last_motion_values[param] = value
                        elif param == "Rotation1 Angle (deg)" and last_motion_values.get(param) != value:
                            self._move_optical_checked("rot1", float(value))
                            last_motion_values[param] = value
                        elif param == "Rotation2 Angle (deg)" and last_motion_values.get(param) != value:
                            self._move_optical_checked("rot2", float(value))
                            last_motion_values[param] = value
                        elif param == "Stage Position" and last_motion_values.get(param) != value:
                            target = _validate_stage_position_value(value)
                            self._move_optical_checked("stage", target)
                            last_motion_values[param] = value

            for schedule_i, task in enumerate(self._schedule):
                if self._stop.is_set():
                    summary = "Run stopped by user."
                    break

                # Keep the existing signal contract: its first index now denotes
                # an ordered acquisition step, not a unique loop context.
                seq_i = schedule_i
                ctx = dict(task["ctx"])
                pair_backend = _PAIRED_SETUPS.get(_setup_backend(ctx[_SETUP_PARAM])) if _SETUP_PARAM in ctx else None
                pair_recipes = self._paired_recipes(self._recipe(ctx)) if pair_backend else None
                target_row_i = int(task["row_i"])
                center   = float(ctx.get("Center Wavelength (nm)", self._spectrometer_defaults["Center Wavelength (nm)"]))
                exp_ms   = float(_detector_exposure_ms(self._meta, ctx))
                accum    = int(ctx.get("Accumulations (EPF)",      self._spectrometer_defaults["Accumulations (EPF)"]))
                val_rot1  = ctx.get("Rotation1 Angle (deg)")
                val_rot2  = ctx.get("Rotation2 Angle (deg)")
                val_stage = ctx.get("Stage Position")
                ctx_bits = []
                for key in (*_RECIPE_PARAMS, "Rotation1 Angle (deg)", "Rotation2 Angle (deg)", "Stage Position"):
                    if key in ctx and ctx.get(key) is not None:
                        ctx_bits.append(f"{key}={ctx.get(key)}")
                self.log.emit(
                    f"Step {seq_i+1}/{len(self._schedule)} resolved: "
                    + (", ".join(ctx_bits) if ctx_bits else "(defaults only)")
                )

                if task.get("nested"):
                    apply_nested_groups(task, ctx, before_point=True)
                    if not self._setup_sequence and self._lf6 and self._lf6.is_connected and not any(
                        param in ("Center Wavelength (nm)", "Exposure Time (ms)", "Accumulations (EPF)")
                        for values in task.get("group_values", {}).values()
                        for param in values
                    ) and not any(
                        key in last_motion_values
                        for key in ("Center Wavelength (nm)", "Exposure Time (ms)", "Accumulations (EPF)")
                    ):
                        prepare = getattr(self._lf6, "configure_for_acquisition", None)
                        if not callable(prepare):
                            raise _RunFlowError("acquisition", "Spectrometer acquisition preparation is unavailable.")
                        self._configure_single_detector(prepare, center_nm=center, exposure_ms=exp_ms, frames=accum)
                        self._file_metadata.configuration_changed()
                        last_motion_values.update({
                            "Center Wavelength (nm)": center,
                            "Exposure Time (ms)": exp_ms,
                            "Accumulations (EPF)": accum,
                        })
                    previous_ctx = dict(ctx)
                elif previous_ctx != ctx:
                    if self._setup_sequence:
                        recipe = self._recipe(ctx)
                        if recipe != self._active_recipe:
                            if self._active_recipe is not None and recipe[0] != self._active_recipe[0]:
                                self._zero_before_setup_switch()
                            self._prepare_setup(recipe)
                            self._active_recipe = recipe
                            self._announce_detector(recipe)
                    elif self._lf6 and self._lf6.is_connected and (
                        previous_ctx is None
                        or any(previous_ctx.get(key) != ctx.get(key) for key in (
                            "Center Wavelength (nm)", "Exposure Time (ms)", "Accumulations (EPF)"
                        ))
                    ):
                        prepare = getattr(
                            self._lf6, "configure_for_acquisition", None
                        )
                        if not callable(prepare):
                            raise _RunFlowError(
                                "acquisition",
                                "Spectrometer acquisition preparation is unavailable.",
                            )
                        self._configure_single_detector(
                            prepare,
                            center_nm=center,
                            exposure_ms=exp_ms,
                            frames=accum,
                        )
                        self._file_metadata.configuration_changed()

                    if val_rot1 is not None and (
                        last_motion_values.get("Rotation1 Angle (deg)") != val_rot1
                    ):
                        self._move_optical_checked("rot1", float(val_rot1))
                        last_motion_values["Rotation1 Angle (deg)"] = val_rot1
                    if val_rot2 is not None and (
                        last_motion_values.get("Rotation2 Angle (deg)") != val_rot2
                    ):
                        self._move_optical_checked("rot2", float(val_rot2))
                        last_motion_values["Rotation2 Angle (deg)"] = val_rot2
                    if val_stage is not None and (
                        last_motion_values.get("Stage Position") != val_stage
                    ):
                        stage_target = _validate_stage_position_value(val_stage)
                        stage_profile = _active_stage_profile()
                        stage_axis = getattr(self._stage.adapter, "axis", None)
                        axis_text = f", axis {stage_axis}" if stage_axis is not None else ""
                        self.log.emit(
                            f"Linear stage ({stage_profile.display_name}{axis_text}) -> {stage_target:g} "
                            f"{stage_profile.position_unit}"
                        )
                        self._move_optical_checked("stage", stage_target)
                        last_motion_values["Stage Position"] = val_stage
                    previous_ctx = dict(ctx)
                else:
                    self.log.emit("  Reusing unchanged loop hardware settings.")

                outer = _outer_ctx(ctx)
                rows_to_execute = (
                    [(target_row_i, pd.Series(task["row"]))]
                    if task.get("nested") else self._batch.iterrows()
                )
                for row_i, row in rows_to_execute:
                    if int(row_i) != target_row_i:
                        continue
                    if not _when_ok(row.get("When", ""), outer):
                        continue
                    if self._stop.is_set():
                        summary = "Run stopped by user."
                        break

                    nested_point = task.get("gate_point") if bool(task.get("nested")) else None
                    row_dict = dict(task.get("row", {})) if nested_point is not None else row.to_dict()
                    cond_label = build_condition_display_label(
                        row_dict.get("condition_label", ""),
                        row_dict.get("Vbias_start"),
                        row_dict.get("Vbias_stop"),
                    ) or clean_condition_label(row_dict.get("condition_label", "")) or "condition"
                    n_rep    = max(int(row_dict.get("repeat", 1) or 1), 1)
                    display_rep_i = int(task.get("repeat_i", 0)) + 1 if nested_point is not None else 1
                    display_rep_total = int(task.get("repeat_total", n_rep)) if nested_point is not None else n_rep
                    stream_key = _schedule_stream_key(task) if nested_point is not None else None
                    try:
                        sweep = _resolve_sweep_vectors(row_dict)
                    except Exception as e:
                        raise _RunFlowError("planning", f"Sweep parse error for '{cond_label}': {e}") from e

                    n_points = int(sweep["frames"])
                    point_count = int(sweep["point_count"])
                    vbg_s = float(sweep["vbg_start"]); vbg_e = float(sweep["vbg_stop"])
                    vtg_s = float(sweep["vtg_start"]); vtg_e = float(sweep["vtg_stop"])
                    vbias_s = sweep["vbias_start"]
                    vbias_e = sweep["vbias_stop"]
                    vbg_step = sweep["vbg_step"]
                    vtg_step = sweep["vtg_step"]
                    vbias_step = sweep["vbias_step"]
                    vbg_points = sweep["vbg_points"]
                    vtg_points = sweep["vtg_points"]
                    vbias_points = sweep["vbias_points"]
                    vbias2_points = sweep["vbias2_points"]

                    if nested_point is not None:
                        # The planner already resolved the original frame
                        # vector.  This task acquires exactly one point while
                        # retaining its original point number for metadata and
                        # the compact/full previews.
                        vbg_points = [float(nested_point["Vbg"])]
                        vtg_points = [float(nested_point["Vtg"])]
                        vbias_points = (
                            [float(nested_point["Vbias"])]
                            if nested_point.get("Vbias") is not None else None
                        )
                        vbias2_points = [float(nested_point["Vbias2"])] if nested_point.get("Vbias2") is not None else None
                        n_points = point_count = 1
                        vbg_s = vbg_e = vbg_points[0]
                        vtg_s = vtg_e = vtg_points[0]
                        vbias_s = vbias_e = (
                            vbias_points[0] if vbias_points is not None else None
                        )
                        vbg_step = vtg_step = vbias_step = 0.0

                    self.log.emit(
                        f"  Sweep plan | {cond_label}: "
                        f"Vbg {vbg_s:g}->{vbg_e:g} V, "
                        f"Vtg {vtg_s:g}->{vtg_e:g} V, "
                        + (
                            f"Vbias {vbias_s:g}->{vbias_e:g} V, "
                            if vbias_s is not None and vbias_e is not None else ""
                        )
                        + f"frames={n_points}, points={point_count}, "
                        + f"step(Vbg)={float(vbg_step):g} V, step(Vtg)={float(vtg_step):g} V, "
                        + (f"step(Vbias)={float(vbias_step):g} V, " if vbias_step is not None else "")
                        + ("mode=direct-jump, zero-ramp=post-run and outer setup switches, "
                           if self._setup_sequence else "mode=direct-jump, zero-ramp=post-run only, ")
                        + f"repeat={n_rep}"
                    )

                    self.tree_update.emit(seq_i, cond_label, display_rep_i - 1)

                    for r_i in range(n_rep):
                        if self._stop.is_set():
                            summary = "Run stopped by user."
                            break

                        self.tree_update.emit(seq_i, cond_label, r_i)
                        self.log.emit(
                            f"Step {seq_i+1}/{len(self._schedule)} | {cond_label} "
                            f"rep {display_rep_i}/{display_rep_total}"
                        )

                        # Open each logical stream only after the first target
                        # is fully configured, settled and power has been read.
                        writer = writer_cache.get(stream_key) if stream_key is not None else None
                        csv_path = stream_paths.get(stream_key) if stream_key is not None else None
                        measured_power_uw, power_reading = stream_power.get(stream_key, (None, None))
                        try:
                            for frame_i, (vbg_set, vtg_set) in enumerate(zip(vbg_points, vtg_points), start=1):
                                if self._stop.is_set():
                                    summary = "Run stopped by user."
                                    break

                                vbias_set = vbias_points[frame_i - 1] if vbias_points is not None else None
                                vbias2_set = vbias2_points[frame_i - 1] if vbias2_points is not None else None
                                if nested_point is None:
                                    is_start_point = (frame_i == 1)
                                else:
                                    current_gate_state = (
                                        float(vbg_set),
                                        float(vtg_set),
                                        (float(vbias_set) if vbias_set is not None else None),
                                    )
                                    current_state, transition = _nested_gate_transition(task, previous_gate_state)
                                    gate_scope, current_gate_state = current_state
                                    is_start_point = transition == "initial"
                                write_gate_point = nested_point is None or transition != "reuse"
                                original_point_total = int(
                                    nested_point.get("point_total", point_count)
                                    if nested_point is not None else point_count
                                )
                                original_point_number = int(
                                    nested_point.get("point_number", frame_i)
                                    if nested_point is not None else frame_i
                                )
                                self._active_run_context = {
                                    "sequence": int(task.get("loop_context_i", task.get("seq_i", 0))) + 1,
                                    "sequence_total": int(task.get("loop_context_total", len(self._seq))),
                                    "acquisition_step": seq_i + 1,
                                    "acquisition_step_total": len(self._schedule),
                                    "condition": cond_label,
                                    "repetition": display_rep_i if nested_point is not None else r_i + 1,
                                    "repetition_total": display_rep_total,
                                    "frame": original_point_number,
                                    "frame_total": original_point_total,
                                    "gate_point_index": original_point_number - 1,
                                    "gate_point_total": original_point_total,
                                    "csv_path": str(csv_path) if csv_path is not None else None,
                                    "Vbg_set_V": float(vbg_set),
                                    "Vtg_set_V": float(vtg_set),
                                    "Vbias2_set_V": float(vbias2_set) if vbias2_set is not None else None,
                                    "bias2_mode": str(row_dict.get("bias2_mode", "off")),
                                    "bias2_offset_v": _valid_bias_value(row_dict.get("bias2_offset_v")),
                                    "Vbias_set_V": (
                                        float(vbias_set) if vbias_set is not None else None
                                    ),
                                }
                                dev = self._require_smu_ready()
                                dev.set_operation_context(
                                    **self._active_run_context
                                )
                                self.active_frame.emit(seq_i, cond_label, r_i, original_point_number, original_point_total)
                                self.log.emit(
                                    f"    Point {original_point_number}/{original_point_total}: "
                                    f"Vbg={float(vbg_set):g} V, Vtg={float(vtg_set):g} V"
                                    + (f", Vbias={float(vbias_set):g} V" if vbias_set is not None else "")
                                    + (f", Vbias2={float(vbias2_set):g} V" if vbias2_set is not None else "")
                                    + (" | ramp to sweep start" if is_start_point else " | direct setpoint jump")
                                )

                                try:
                                    if is_start_point:
                                        try:
                                            vbg_now, vtg_now = dev.read_current_gates()
                                        except Exception:
                                            vbg_now = vtg_now = float("nan")
                                        vbias_now = None
                                        if vbias_set is not None and hasattr(dev, "read_current_bias"):
                                            try:
                                                vbias_now = dev.read_current_bias()
                                            except Exception:
                                                vbias_now = None

                                        def _fmt_v(value):
                                            try:
                                                x = float(value)
                                                if np.isfinite(x):
                                                    return f"{x:.3f}"
                                            except Exception:
                                                pass
                                            return "n/a"

                                        self.log.emit(
                                            "    Pre-ramp readback: "
                                            f"Vbg={_fmt_v(vbg_now)} V, "
                                            f"Vtg={_fmt_v(vtg_now)} V"
                                            + (
                                                f", Vbias={_fmt_v(vbias_now)} V"
                                                if vbias_set is not None else
                                                ", Vbias=skipped"
                                            )
                                        )
                                        self.log.emit(
                                            "    Ramping to sweep start: "
                                            f"Vbg {_fmt_v(vbg_now)} -> {float(vbg_set):.3f} V, "
                                            f"Vtg {_fmt_v(vtg_now)} -> {float(vtg_set):.3f} V"
                                            + (
                                                f", Vbias {_fmt_v(vbias_now)} -> {float(vbias_set):.3f} V"
                                                if vbias_set is not None else
                                                ", Vbias skipped"
                                            )
                                        )
                                    if write_gate_point:
                                        dev.set_gates(
                                            Vbg=float(vbg_set), Vtg=float(vtg_set),
                                            ramp_step=(cfg.ramp.step_V if is_start_point else 0.0),
                                            delay_s=(cfg.ramp.delay_s if is_start_point else 0.0),
                                            stop_cb=self._stop.is_set,
                                            stop_exc=_StopRequested,
                                        )
                                        if vbias2_set is not None:
                                            from utils.bias_control import apply_bias_pair
                                            apply_bias_pair(dev, vbias=vbias_set,
                                                settings={"bias2_mode": "independent", "vbias2_v": vbias2_set},
                                                ramp_step=min(float(cfg.ramp.vbias_step_V), float(getattr(cfg.ramp, "vbias2_step_V", cfg.ramp.vbias_step_V))),
                                                delay_s=(cfg.ramp.delay_s if is_start_point else 0.0),
                                                stop_cb=self._stop.is_set, stop_exc=_StopRequested)
                                        elif vbias_set is not None:
                                            dev.set_bias(Vbias=float(vbias_set),
                                                ramp_step=(cfg.ramp.vbias_step_V if is_start_point else 0.0),
                                                delay_s=(cfg.ramp.delay_s if is_start_point else 0.0),
                                                stop_cb=self._stop.is_set, stop_exc=_StopRequested)
                                except _StopRequested:
                                    raise
                                except Exception as e:
                                    raise _RunFlowError("hardware", f"Gate set error: {e}") from e
                                if write_gate_point:
                                    self._wait_for_voltage_settle(
                                        initial_ramp=is_start_point
                                    )
                                # Groups placed after Gate points are true
                                # inner levels: move them only after the gate
                                # point has settled and immediately before the
                                # spectrum acquisition.
                                if nested_point is not None:
                                    apply_nested_groups(task, ctx, before_point=False)
                                    previous_gate_state = (gate_scope, current_gate_state)

                                if self._stop.is_set():
                                    raise _StopRequested()
                                if writer is None:
                                    if _to_bool(row_dict.get("MeasurePower", False)):
                                        if not (self._pm and self._pm.is_connected):
                                            raise _RunFlowError("power", "MeasurePower requested but PM100D is unavailable.")
                                        try:
                                            power_reading = read_power(self._pm.adapter, factor=self._meta["power_correction_factor"])
                                            measured_power_uw = power_reading.corrected_w * 1e6
                                            if not np.isfinite(measured_power_uw):
                                                raise ValueError("Meter returned a non-finite reading")
                                        except Exception as exc:
                                            raise _RunFlowError("power", f"Power read failed: {exc}") from exc
                                        self.log.emit(f"  Measured power: {measured_power_uw:g} uW")
                                    try:
                                        stem_base, _resolved_ctx, _tokens = _build_run_filename_base(
                                            self._meta, ctx, row_dict,
                                            measured_power_uw=measured_power_uw,
                                            enabled_parts=self._parts,
                                        )
                                        repetition = display_rep_i if nested_point is not None else r_i + 1
                                        rep_suffix = f"_rep{repetition:02d}" if display_rep_total > 1 else ""
                                        measurement_dir = _measurement_output_dir(self._out_dir, self._meta)
                                        measurement_dir.mkdir(parents=True, exist_ok=True)
                                        stem_final = make_unique_stem(measurement_dir, stem_base + rep_suffix)
                                        if pair_backend:
                                            detector_stems = [
                                                _build_run_filename_base(
                                                    self._meta, detector_ctx, row_dict,
                                                    measured_power_uw=measured_power_uw,
                                                    enabled_parts=self._parts, andor_token=False,
                                                )[0] + rep_suffix + stem_final[len(stem_base + rep_suffix):]
                                                for detector_ctx in (ctx, _andor_filename_ctx(ctx))]
                                            writer = PairedSpectrumFiles(
                                                measurement_dir, stem_final, pair_backend,
                                                pixis_stem=detector_stems[0], andor_stem=detector_stems[1])
                                            csv_path = writer.manifest_path
                                        else:
                                            csv_path = measurement_dir / f"{stem_final}.csv"
                                            writer = CSVWriter(
                                                out_dir=str(csv_path.parent), file_base=csv_path.stem,
                                                wavelength_headers=[],
                                                scalar_fields_order=[
                                                    "Vbg_set", "Vbg_meas", "Vtg_set", "Vtg_meas",
                                                    "Vbias_set", "Vbias_meas", "Ibg", "Itg", "Ibias",
                                                    *(["Vbias2_set", "Vbias2_meas", "Ibias2"] if vbias2_points is not None else []),
                                                    *(["Power_uW", "Power_raw_uW", "Power_correction_factor"] if power_reading is not None else []),
                                                ],
                                            )
                                        if stream_key is not None:
                                            stream_paths[stream_key] = csv_path
                                            writer_cache[stream_key] = writer
                                            stream_power[stream_key] = (measured_power_uw, power_reading)
                                        self.log.emit(f"  -> {csv_path.name}")
                                    except Exception as exc:
                                        raise _RunFlowError("metadata", f"Filename error: {exc}") from exc
                                self._active_run_context["csv_path"] = str(csv_path)
                                dev.set_operation_context(**self._active_run_context)

                                if self._stop.is_set():
                                    summary = "Run stopped by user."
                                    break

                                self._require_smu_ready()
                                wl = np.array([]); cts = np.array([])
                                axis_unit = getattr(self._lf6, "scan_axis_unit", "nm")
                                if not pair_backend and self._lf6 and self._lf6.is_connected:
                                    try:
                                        set_lightfield_context(self._lf6,
                                            output_file=self._file_metadata.output_path(csv_path),
                                            output_file_is_portable=self._metadata_run is not None,
                                            point_index=original_point_number,
                                            Vbg_set=float(vbg_set), Vtg_set=float(vtg_set),
                                            measurement_setup=getattr(self._lf6, 'backend', None),
                                            center_nm=center, exposure_ms=exp_ms, accumulations=accum,
                                            axis_unit=axis_unit)
                                        self._file_metadata.before_capture(
                                            self._lf6, csv_path, point_index=original_point_number,
                                            planned_points=original_point_total,
                                            context={**self._active_run_context,
                                                     "measurement_setup": getattr(self._lf6, "backend", None),
                                                     "center_nm": center, "exposure_ms": exp_ms,
                                                     "accumulations": accum, "axis_unit": axis_unit})
                                        if self._stop.is_set():
                                            raise _StopRequested()
                                        wl, cts = self._lf6.adapter.acquire()
                                    except _StopRequested:
                                        raise
                                    except LocalWinUSBScanCancelled as exc:
                                        raise _StopRequested() from exc
                                    except Exception as e:
                                        raise _RunFlowError("acquisition", f"Acquire error: {e}") from e
                                elif not pair_backend:
                                    raise _RunFlowError("acquisition", "LF6 is not connected.")

                                if self._stop.is_set():
                                    raise _StopRequested()

                                Ibg = Itg = Ib = None
                                Vbg_meas = Vtg_meas = float("nan")
                                Vbias_meas = float(vbias_set) if vbias_set is not None else None
                                Vbias2_meas = Ibias2 = None
                                dev = self._require_smu_ready()
                                try:
                                    Ibg, Itg, Ib = dev.read_currents(strict=True)
                                    Vbg_meas, Vtg_meas = dev.read_current_gates(strict=True)
                                    if vbias_set is not None and hasattr(dev, "read_current_bias"):
                                        vb_read = dev.read_current_bias(strict=True)
                                        if vb_read is not None:
                                            Vbias_meas = float(vb_read)
                                    if vbias2_set is not None:
                                        Vbias2_meas = dev.read_current_bias2(strict=True)
                                        Ibias2 = dev.read_bias2_current(strict=True)
                                        if _safe_float(Vbias2_meas) is None or _safe_float(Ibias2) is None:
                                            raise RuntimeError("Vbias2 voltage or current readback unavailable")
                                except Exception as exc:
                                    if (
                                        self._stop.is_set()
                                        and _find_smu_communication_error(exc) is None
                                    ):
                                        raise _StopRequested() from exc
                                    raise _RunFlowError(
                                        "readback", f"SMU read failed: {exc}"
                                    ) from exc
                                try:
                                    from utils.bias_control import check_setpoint_readings
                                    check_setpoint_readings(
                                        dev,
                                        {"Vbg": vbg_set, "Vtg": vtg_set,
                                         "Vbias": vbias_set, "Vbias2": vbias2_set},
                                        {"Vbg": (Vbg_meas, Ibg), "Vtg": (Vtg_meas, Itg),
                                         "Vbias": (Vbias_meas, Ib),
                                         "Vbias2": (Vbias2_meas, Ibias2)},
                                    )
                                except Exception as exc:
                                    raise _RunFlowError("hardware", str(exc)) from exc
                                self.log.emit(
                                    "    "
                                    + _format_current_readback(
                                        Ibg,
                                        Itg,
                                        Ib,
                                        include_bias=vbias_set is not None,
                                    )
                                    + (f", Ibias2={Ibias2:g} A" if Ibias2 is not None else "")
                                )

                                row_data = {
                                    "Vbg_set": float(vbg_set), "Vbg_meas": Vbg_meas,
                                    "Vtg_set": float(vtg_set), "Vtg_meas": Vtg_meas,
                                    "Ibg": Ibg, "Itg": Itg, "Ibias": Ib,
                                }
                                if power_reading is not None:
                                    row_data.update(power_reading.csv_values())
                                if vbias_set is not None:
                                    row_data["Vbias_set"] = float(vbias_set)
                                    row_data["Vbias_meas"] = Vbias_meas
                                if vbias2_set is not None:
                                    row_data["Vbias2_set"] = float(vbias2_set)
                                    row_data["Vbias2_meas"] = Vbias2_meas
                                    row_data["Ibias2"] = Ibias2
                                if pair_backend:
                                    self._write_paired_point(
                                        writer, pair_backend, pair_recipes, row_data,
                                        original_point_number, original_point_total)
                                    done_frames += 1
                                    self.frame_progress.emit(done_frames, total_points)
                                    continue

                                if axis_unit != "pixel" and wl.size == 0:
                                    raise _RunFlowError("acquisition", "No wavelength headers were returned by the spectrometer.")
                                acquired = np.asarray(cts, dtype=float)
                                try:
                                    if axis_unit == "pixel":
                                        wl = validate_local_pixel_axis(wl)
                                        if acquired.shape != wl.shape or not np.all(np.isfinite(acquired)):
                                            raise ValueError("Local InGaAs requires one finite intensity value per detector pixel.")
                                        headers = spectrum_column_headers(wl, axis_unit)
                                        is_full_sensor = False
                                    elif acquired.ndim == 2:
                                        wl, acquired = align_wavelengths_to_image(wl, acquired)
                                        headers = wl.tolist()
                                        is_full_sensor = True
                                    else:
                                        wl, acquired = align_wavelengths_to_intensities(wl, acquired)
                                        headers = wl.tolist()
                                        is_full_sensor = False
                                except ValueError as exc:
                                    detector_label = "Local InGaAs" if axis_unit == "pixel" else "LightField"
                                    raise _RunFlowError(
                                        "acquisition",
                                        f"{detector_label} data/axis mismatch: {exc}",
                                    ) from exc
                                if getattr(writer, "_data_rows_written", 0) == 0 and hasattr(writer, "set_wavelength_headers"):
                                    writer.set_wavelength_headers(headers)
                                elif not self._same_spectral_headers(writer.wavelength_headers, headers, axis_unit):
                                    description = "Detector pixel axis" if axis_unit == "pixel" else "Wavelength calibration"
                                    raise _RunFlowError("acquisition", f"{description} changed within a sweep CSV; acquisition stopped before writing mismatched data.")
                                if is_full_sensor:
                                    writer.write_matrix(
                                        row_data,
                                        acquired,
                                    point_index=(original_point_number - 1),
                                        y_pixels=list(range(acquired.shape[0])),
                                    )
                                else:
                                    writer.write_row(row_data, acquired.tolist())
                                self._file_metadata.point_written(
                                    csv_path, original_point_number, getattr(writer, "_data_rows_written", 0))
                                preview_payload = {
                                    "csv_path": str(csv_path),
                                    "measurement_setup": getattr(self._lf6, 'backend', None),
                                    "center_nm": center,
                                    "exposure_ms": exp_ms,
                                    "accumulations": accum,
                                    "axis_unit": axis_unit,
                                    "mode": "full_sensor" if is_full_sensor else "spectrum",
                                    "point_index": original_point_number - 1,
                                    "point_number": original_point_number,
                                    "point_total": original_point_total,
                                    **row_data,
                                }
                                if self._preview_event is not None and self._preview_event.is_set():
                                    preview_payload["wavelengths"] = wl.copy()
                                    preview_payload["data"] = acquired.copy()
                                    if is_full_sensor:
                                        preview_payload["y_pixels"] = np.arange(acquired.shape[0], dtype=float)
                                self.acquisition_ready.emit(preview_payload)
                                done_frames += 1
                                self.frame_progress.emit(done_frames, total_points)
                        except (_RunFlowError, _StopRequested):
                            raise
                        except Exception as e:
                            raise _RunFlowError("save", f"CSV write error: {e}") from e
                        finally:
                            if writer is not None and pair_backend:
                                # Paired outputs are closed per point by their
                                # writer, but the interruption still belongs in
                                # the run record, not only in the pair journal.
                                pair_error = sys.exc_info()[1]
                                if pair_error is not None or self._stop.is_set():
                                    pair_failed = (pair_error is not None
                                                   and not isinstance(pair_error, _StopRequested))
                                    self._record_interruption(
                                        "failed" if pair_failed else "stopped",
                                        pair_error or "Run stopped by user.")
                            if writer is not None and stream_key is None and not pair_backend:
                                primary_error = sys.exc_info()[1]
                                stopped_here = self._stop.is_set() or isinstance(primary_error, _StopRequested)
                                file_status = ("failed" if primary_error is not None and not isinstance(primary_error, _StopRequested)
                                               else "stopped" if stopped_here else "completed")
                                if file_status != "completed":
                                    self._record_interruption(file_status, primary_error or "Run stopped by user.")
                                self._close_output(writer, csv_path, status=file_status, error=primary_error)

                        if self._stop.is_set():
                            summary = "Run stopped by user."
                            break

                        if stream_key is None:
                            done += 1
                            self.progress.emit(done, total_acq)
                        elif stream_last_schedule.get(stream_key) == schedule_i:
                            # A nested stream can span interleaved tasks, but
                            # once its last point is saved it must release its
                            # file handle and buffers before the next stream.
                            # Otherwise long runs retain every completed CSV.
                            finished_writer = writer_cache.pop(stream_key)
                            if not pair_backend:
                                self._close_output(finished_writer, csv_path, status="completed")
                            del stream_paths[stream_key]
                            del stream_power[stream_key]
                            done += 1
                            self.progress.emit(done, total_acq)

                    if failed or self._stop.is_set():
                        break

                if failed or self._stop.is_set():
                    break

        except _StopRequested:
            summary = "Run stopped by user."
            self.log.emit(summary)

        except _RunFlowError as exc:
            failed = True
            smu_error = _find_smu_communication_error(exc)
            if smu_error is not None:
                hardware_error = smu_error
                hardware_traceback = traceback.format_exc()
                diagnosis = smu_error.diagnosis.get("summary")
                summary = (
                    f"Hardware incident: {diagnosis}"
                    if diagnosis
                    else f"Hardware incident: {smu_error}"
                )
            else:
                summary = f"{exc.stage.capitalize()} failed: {exc.message}"
            self.log.emit(summary)
            self.error.emit(summary)

        except Exception as exc:
            failed = True
            smu_error = _find_smu_communication_error(exc)
            if smu_error is not None:
                hardware_error = smu_error
                hardware_traceback = traceback.format_exc()
                diagnosis = smu_error.diagnosis.get("summary")
                summary = (
                    f"Hardware incident: {diagnosis}"
                    if diagnosis
                    else f"Hardware incident: {smu_error}"
                )
            else:
                summary = f"Unexpected failure: {exc}"
            self.log.emit(summary)
            self.error.emit(summary)
        finally:
            if failed or self._stop.is_set():
                self._record_interruption("failed" if failed else "stopped", summary)
            close_failed = False
            for cached_key, cached_writer in list(writer_cache.items()):
                if isinstance(cached_writer, PairedSpectrumFiles):
                    continue
                try:
                    self._close_output(
                        cached_writer, stream_paths.get(cached_key),
                        status="failed" if failed else "stopped",
                        error=summary if failed else None)
                except Exception as exc:
                    close_failed = True
                    self.log.emit(str(exc))
                    if not failed:
                        summary = str(exc)
            writer_cache.clear()
            if not hardware_started:
                cleanup_report.update(attempted=False, status="skipped_before_instrument_preparation")
            elif self._smu and self._smu.is_connected and failed:
                cleanup_report.update({
                    "attempted": False,
                    "status": "skipped_preserve_last_smu_state",
                    "reason": (
                        "Run failed; no SMU read, status, diagnostic, or ramp "
                        "commands were sent after the error."
                    ),
                })
                self.log.emit(
                    "Run failed: preserving the last commanded SMU state; "
                    "automatic ramp-to-zero was skipped."
                )
            elif self._smu and self._smu.is_connected:
                self.log.emit("Returning biases to zero, then stepping Vbg and Vtg to zero together...")
                cleanup_report["attempted"] = True
                cleanup_exception = None
                try:
                    roles, cleanup_errors = self._return_smu_to_zero(self._smu.device)
                    cleanup_report["roles"] = roles
                except Exception as exc:
                    cleanup_exception = _find_smu_communication_error(exc)
                    cleanup_report["error"] = str(exc)
                    cleanup_errors = [str(exc)]
                if cleanup_errors:
                    self.cleanup_failed = failed = True
                    cleanup_report["errors"] = cleanup_errors
                    summary = "Return-to-zero failed: " + "; ".join(cleanup_errors)
                    self.log.emit(summary)
                    self.error.emit(summary)
                else:
                    self.log.emit("Zero setpoints sent for all available SMU channels.")

                if hardware_error is None:
                    cleanup_error = cleanup_exception or getattr(
                        self._smu.device, "last_communication_error", None
                    )
                    if cleanup_error is not None:
                        hardware_error = cleanup_error
                        hardware_stage = "smu_cleanup"
                        failed = True
                        diagnosis = cleanup_error.diagnosis.get("summary")
                        summary = (
                            f"Hardware incident during cleanup: {diagnosis}"
                            if diagnosis
                            else f"Hardware incident during cleanup: {cleanup_error}"
                        )

            if hardware_error is not None:
                incident = build_hardware_incident(
                    hardware_error,
                    stage=hardware_stage,
                    run_context=self._active_run_context,
                    cleanup=cleanup_report,
                    traceback_text=hardware_traceback,
                )
                try:
                    recorder = HardwareIncidentRecorder(self._out_dir)
                    incident["report_path"] = str(recorder.path)
                    report_path = recorder.write(incident)
                    self.log.emit("HARDWARE INCIDENT: " + incident_display_text(incident))
                    self.log.emit(f"Incident report saved: {report_path}")
                except Exception as report_exc:
                    incident["report_write_error"] = str(report_exc)
                    self.log.emit(f"Incident report could not be saved: {report_exc}")
                self.log.emit(
                    "Run will not resume automatically. Disconnect/reconnect the "
                    "SMUs before starting another run."
                )
                self.incident.emit(incident)

            if hardware_started and self._smu and self._smu.is_connected:
                try:
                    self._smu.device.clear_operation_context()
                except Exception:
                    pass

            stopped = self._stop.is_set()
            failed = failed or close_failed or self.metadata_failed
            try:
                self._finalize_metadata(failed, stopped, summary)
            except Exception as exc:
                failed = True
                self.metadata_failed = True
                summary = f"Metadata finalization failed: {exc}"
                self.log.emit(summary)
                self.error.emit(summary)
            if failed:
                self.log.emit("Run failed.")
            elif stopped:
                self.log.emit("Run stopped.")
            else:
                self.log.emit("Run complete.")
            self.finished.emit(not failed and not stopped, summary)


# ── Loop table read / write ────────────────────────────────────────────────────

def _same_loop_group(first, second) -> bool:
    return (_to_bool(first.get("Enable", False)) == _to_bool(second.get("Enable", False))
            and str(first.get("Group", "")).strip() == str(second.get("Group", "")).strip())


def _active_twin_families() -> tuple:
    """Detector parameter families the loop table can fold on this station."""
    return (_INGAAS_TWINS,) if cfg.lf6.station_id == ATTO1000_STATION_ID else (_ANDOR_TWINS,)


def _fold_loop_records(records: list[dict], families=None) -> list[dict]:
    """Show a second detector's parameter beside its PIXIS row when both step together."""
    names = [str(record.get("Parameter", "")) for record in records]
    folded, hidden = {}, set()
    for twins in _active_twin_families() if families is None else families:
        for parameter, andor_parameter in twins.items():
            if names.count(parameter) == 1 and names.count(andor_parameter) == 1:
                base, twin = names.index(parameter), names.index(andor_parameter)
                if base not in folded and _same_loop_group(records[base], records[twin]):
                    folded[base] = twin
                    hidden.add(twin)
    rows = []
    for index, record in enumerate(records):
        if index in hidden:
            continue
        row = dict(record)
        if index in folded:
            twin = records[folded[index]]
            row.update(Andor=str(twin.get("Values", "")), _andor_id=twin.get("_run_id"),
                       _twin=str(twin.get("Parameter", "")))
        rows.append(row)
    return rows


def _canonical_loop_order(df: pd.DataFrame) -> pd.DataFrame:
    """Row order as the table reads it: each shown Andor value follows its PIXIS row."""
    records = df.to_dict("records")
    for index, record in enumerate(records):
        record["_position"] = index
    order = []
    for row in _fold_loop_records(records):
        order.append(row["_position"])
        if "Andor" in row:
            order.append(next(record["_position"] for record in records
                              if str(record.get("Parameter", "")) == row["_twin"]))
    return df.iloc[order].reset_index(drop=True)


def _has_andor_column(table: QTableWidget) -> bool:
    return table.columnCount() > _ANDOR_COLUMN


def _extra_twins(table: QTableWidget) -> dict:
    """Twin parameters stored by the table's second value column."""
    return getattr(table, "_extra_twins", _ANDOR_TWINS)


def _populate_loop_table(table: QTableWidget, df: pd.DataFrame) -> None:
    """Fill the loop table from a DataFrame, using cell widgets."""
    # A partially inserted row is not a user edit. In particular setItem's
    # text/identity/style changes must not rebuild and validate the entire plan.
    saved_ids = df.attrs.get("loop_row_ids", [])
    records = []
    for r, row in enumerate(df.to_dict("records")):
        row["_run_id"] = row.get("_run_id") or (saved_ids[r] if r < len(saved_ids) else None)
        records.append(row)
    rows = _fold_loop_records(records) if _has_andor_column(table) else records
    with QSignalBlocker(table), batch_table_updates(table):
        table.setRowCount(0)
        table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            _populate_loop_row(table, r, row, row.get("_run_id"))
        _sync_andor_column(table)


def _populate_loop_row(table, row_index, values, row_id=None):
    table.setCellWidget(row_index, 0, _make_check_cell(_to_bool(values.get("Enable", False))))
    table.setCellWidget(row_index, 1, _make_param_combo(str(values.get("Parameter", LOOP_PARAMS[0]))))
    item = QTableWidgetItem(str(values.get("Values", "")))
    item.setData(_LOOP_ROW_ID_ROLE, str(row_id or uuid.uuid4()))
    table.setItem(row_index, 2, item)
    # Preserve unfinished input for draft validation and undo.
    group = values.get("Group", 1)
    table.setItem(row_index, 3, QTableWidgetItem("" if group is None else str(group)))
    if _has_andor_column(table):
        andor = QTableWidgetItem(str(values.get("Andor", "")))
        andor.setData(_LOOP_ROW_ID_ROLE, str(values.get("_andor_id") or uuid.uuid4()))
        table.setItem(row_index, _ANDOR_COLUMN, andor)


def _paired_andor_label(table: QTableWidget) -> str:
    """Name of the second detector the enabled setup row asks the table to show.

    A PIXIS + Andor setup shows the Andor. On attoDRY1000 a setup row listing
    both PIXIS and WinSpec shows the InGaAs; they run one after the other.
    """
    for row in range(table.rowCount()):
        combo, item = table.cellWidget(row, 1), table.item(row, 2)
        if (combo is None or item is None or combo.currentData() != _SETUP_PARAM
                or not _cell_checked(table.cellWidget(row, 0))):
            continue
        backends = set()
        for token in item.text().replace(';', ',').split(','):
            try:
                backend = _setup_backend(token)
            except ValueError:
                continue
            if backend in _PAIRED_SETUPS:
                return _SETUP_LABELS[_PAIRED_SETUPS[backend]]
            backends.add(backend)
        if cfg.lf6.station_id == ATTO1000_STATION_ID and {"lightfield", "winspec_ingaas"} <= backends:
            return "InGaAs"
    return ""


def _sync_andor_column(table: QTableWidget) -> None:
    """Show the Andor value column only while a PIXIS + Andor setup is selected."""
    if not _has_andor_column(table):
        return
    label = _paired_andor_label(table)
    sequential = label == "InGaAs"
    table._extra_twins = _INGAAS_TWINS if sequential else _ANDOR_TWINS
    table.horizontalHeaderItem(_ANDOR_COLUMN).setToolTip(
        "Values for the InGaAs detector, measured after the PIXIS.\n"
        "Leave a cell empty to use the PIXIS value. Uses the row's Group."
        if sequential else
        "Values for the Andor detector of a PIXIS + Andor setup.\n"
        "Shown only while that setup is selected; uses the row's Group.")
    blocked = table.blockSignals(True)
    try:
        for column, text in ((2, "PIXIS" if label else "Values"), (_ANDOR_COLUMN, label or "Andor")):
            header = table.horizontalHeaderItem(column)
            if header is not None and header.text() != text:
                header.setText(text)
        if table.isColumnHidden(_ANDOR_COLUMN) == bool(label):
            table.setColumnHidden(_ANDOR_COLUMN, not label)
        editable = Qt.ItemFlag.ItemIsEditable
        for row in range(table.rowCount()):
            combo, item = table.cellWidget(row, 1), table.item(row, _ANDOR_COLUMN)
            if combo is None or item is None:
                continue
            optical = combo.currentData() in _ANDOR_TWINS
            empty_tip = _INGAAS_EMPTY_TIP if sequential else ""
            if bool(item.flags() & editable) != optical:
                item.setFlags(item.flags() | editable if optical else item.flags() & ~editable)
            shared = "" if optical else "—" if combo.currentData() == _SETUP_PARAM else _SHARED_VALUE_TEXT
            if not optical and item.text() != shared:
                item.setText(shared)
                item.setForeground(table.palette().brush(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text))
                item.setToolTip("This setting applies to the whole measurement, so both detectors use it.")
            elif optical and item.text() in (_SHARED_VALUE_TEXT, "—"):
                item.setText("")
                item.setData(Qt.ItemDataRole.ForegroundRole, None)
                item.setToolTip(empty_tip)
            elif optical and item.toolTip() in ("", _INGAAS_EMPTY_TIP) and item.toolTip() != empty_tip:
                item.setToolTip(empty_tip)
    finally:
        table.blockSignals(blocked)


def _read_loop_table(table: QTableWidget) -> pd.DataFrame:
    rows = _read_loop_table_raw(table)
    for row in rows:
        try:
            row["Group"] = int(row["Group"]) if row["Group"].strip() else 1
        except ValueError:
            row["Group"] = 1
    result = pd.DataFrame(rows, columns=LOOP_SCHEMA) if rows else pd.DataFrame(columns=LOOP_SCHEMA)
    result.attrs["loop_row_ids"] = [row["_run_id"] for row in rows]
    result.attrs["loop_run_positions"] = deepcopy(getattr(table, "_loop_run_positions", {}))
    return result


def _read_loop_table_rows(table: QTableWidget) -> list[dict]:
    """One record per visible table row, including its Andor cell."""
    rows = []
    for r in range(table.rowCount()):
        combo = table.cellWidget(r, 1)
        value_item = table.item(r, 2)
        group_item = table.item(r, 3)
        andor_item = table.item(r, _ANDOR_COLUMN) if _has_andor_column(table) else None
        rows.append({
            "Enable": _cell_checked(table.cellWidget(r, 0)),
            "Parameter": (
                str(combo.currentData())
                if combo is not None and combo.currentData() is not None
                else (combo.currentText() if combo else LOOP_PARAMS[0])
            ),
            "Values": value_item.text() if value_item is not None else "",
            "Group": group_item.text() if group_item is not None else "",
            "_run_id": str(value_item.data(_LOOP_ROW_ID_ROLE)) if value_item is not None else "",
            "Andor": (andor_item.text() if andor_item is not None
                      and andor_item.text() not in (_SHARED_VALUE_TEXT, "—") else ""),
            "_andor_id": str(andor_item.data(_LOOP_ROW_ID_ROLE)) if andor_item is not None else "",
        })
    return rows


def _loop_record_cells(table: QTableWidget, rows=None) -> list[tuple]:
    """(table row, value column) of every stored loop record, in record order."""
    paired = _has_andor_column(table) and not table.isColumnHidden(_ANDOR_COLUMN)
    cells = []
    for r, row in enumerate(_read_loop_table_rows(table) if rows is None else rows):
        cells.append((r, 2))
        if paired and row["Parameter"] in _extra_twins(table) and row["Andor"].strip():
            cells.append((r, _ANDOR_COLUMN))
    return cells


def _read_loop_table_raw(table: QTableWidget) -> list[dict]:
    """Capture editable loop cells without coercing unfinished input."""
    rows = _read_loop_table_rows(table)
    records = []
    for r, column in _loop_record_cells(table, rows):
        row = rows[r]
        record = {key: row[key] for key in ("Enable", "Parameter", "Values", "Group", "_run_id")}
        if column == _ANDOR_COLUMN:
            record.update(Parameter=_extra_twins(table)[row["Parameter"]], Values=row["Andor"], _run_id=row["_andor_id"])
        records.append(record)
    return records


# ── Batch table read / write ───────────────────────────────────────────────────

def _populate_batch_table(table: QTableWidget, df: pd.DataFrame) -> None:
    signals_were_blocked = table.blockSignals(True)
    updates_were_enabled = table.updatesEnabled()
    table.setUpdatesEnabled(False)
    try:
        table.setRowCount(len(df))
        table.setColumnCount(len(BATCH_SCHEMA))
        table.setHorizontalHeaderLabels(BATCH_SCHEMA)
        for r, row in df.iterrows():
            for c, col in enumerate(BATCH_SCHEMA):
                table.setItem(r, c, _make_batch_table_item(col, row.get(col, "off" if col == "bias2_mode" else "")))
        _configure_batch_table_columns(table)
    finally:
        table.setUpdatesEnabled(updates_were_enabled)
        table.blockSignals(signals_were_blocked)
    if updates_were_enabled:
        table.viewport().update()


def _configure_batch_table_columns(table: QTableWidget) -> None:
    """Keep every batch field visible with explicit, compact headers."""
    titles = ("Run", "When", "Measure\npower", "Condition", "Repeat", "Frames",
              "Vbg\nstart (V)", "Vbg\nstop (V)", "Vtg\nstart (V)", "Vtg\nstop (V)",
              "Vbias\nstart (V)", "Vbias\nstop (V)", "Bias2\nmode", "Vbias2\nstart (V)", "Vbias2\nstop (V)", "Bias2\noffset (V)")
    for column, title in enumerate(titles):
        item = table.horizontalHeaderItem(column)
        if item is not None:
            item.setText(title)
            if not item.toolTip():
                item.setToolTip(BATCH_SCHEMA[column])
    fit_table_columns(table, (34, 104, 58, 120, 48, 50, 72, 72, 72, 72, 72, 72, 80, 72, 72, 72))
    configured = bool(getattr(cfg.smu, "vbias2_resource", "")) or bool(table.property("bias2Configured"))
    modes = []
    blocked = table.blockSignals(True)
    try:
        for r in range(table.rowCount()):
            item = table.item(r, BATCH_SCHEMA.index("bias2_mode"))
            mode = item.text().strip().lower() if item else "off"
            modes.append(mode)
            for name, relevant in (("Vbias2_start", mode == "independent"),
                                   ("Vbias2_stop", mode == "independent"),
                                   ("bias2_offset_v", mode == "follow")):
                cell = table.item(r, BATCH_SCHEMA.index(name))
                if cell is not None:
                    flags = cell.flags()
                    editable = bool(flags & Qt.ItemFlag.ItemIsEditable)
                    if editable != relevant:
                        cell.setFlags(flags | Qt.ItemFlag.ItemIsEditable if relevant else flags & ~Qt.ItemFlag.ItemIsEditable)
    finally:
        table.blockSignals(blocked)
    used = any(mode not in ("", "off") for mode in modes)
    table.setColumnHidden(BATCH_SCHEMA.index("bias2_mode"), not (configured or used))
    for name in ("Vbias2_start", "Vbias2_stop"):
        table.setColumnHidden(BATCH_SCHEMA.index(name), "independent" not in modes)
    table.setColumnHidden(BATCH_SCHEMA.index("bias2_offset_v"), "follow" not in modes)


def _read_batch_table(table: QTableWidget) -> pd.DataFrame:
    cached = getattr(table, "_batch_read_snapshot", None)
    if cached is not None:
        # Derived readers may normalize/mutate their return value. A transaction
        # shares the expensive QWidget read, never a mutable DataFrame.
        return cached.copy(deep=True)
    rows = []
    for r in range(table.rowCount()):
        row = {}
        for c, col in enumerate(BATCH_SCHEMA):
            item = table.item(r, c)
            if col in _BATCH_BOOL_COLUMNS:
                row[col] = bool(item and item.checkState() == Qt.CheckState.Checked)
            else:
                row[col] = item.text() if item else ""
        rows.append(row)
    return pd.DataFrame(rows, columns=BATCH_SCHEMA) if rows else pd.DataFrame(columns=BATCH_SCHEMA)


def _coalesce_batch_updates(method):
    """Keep an installed Quick editor from rebuilding intermediate row states."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        editor = getattr(self._batch_table, "_quick_editor", None)
        batch_updates = getattr(getattr(editor, "model", None), "batch_updates", nullcontext)
        with batch_updates():
            return method(self, *args, **kwargs)
    return wrapped


def _batch_read_transaction(method):
    """Read Batch cells once during a synchronous, non-editing refresh chain."""
    @wraps(method)
    def refresh(self, *args, **kwargs):
        table = getattr(self, "_batch_table", None)
        if not isinstance(table, QTableWidget) or getattr(table, "_batch_read_snapshot", None) is not None:
            return method(self, *args, **kwargs)
        table._batch_read_snapshot = _read_batch_table(table)
        try:
            return method(self, *args, **kwargs)
        finally:
            del table._batch_read_snapshot
    return refresh


def _make_batch_table_item(col: str, val: Any) -> QTableWidgetItem:
    if col in _BATCH_BOOL_COLUMNS:
        item = QTableWidgetItem("")
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(Qt.CheckState.Checked if _to_bool(val) else Qt.CheckState.Unchecked)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        return item

    text = "" if (isinstance(val, float) and pd.isna(val)) else str(val)
    item = QTableWidgetItem(text)
    if col in _BATCH_INT_COLUMNS or col in _BATCH_FLOAT_COLUMNS:
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    return item


def _is_checkable_batch_item(item: Optional[QTableWidgetItem]) -> bool:
    return bool(item and (item.flags() & Qt.ItemFlag.ItemIsUserCheckable))


class _MeasurementModeSelector(QWidget):
    """Visible, exclusive choices with the existing filename-binding interface."""

    currentTextChanged = Signal(str)
    _modes = ("PL", "Ref")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName("Measurement mode")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        for index, mode in enumerate(self._modes):
            button = QRadioButton(mode)
            button.setProperty("fluentRole", "modeOption")
            button.setAccessibleName(f"Measurement mode {mode}")
            button.setToolTip(f"Use {mode} in measurement filenames.")
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._group.addButton(button, index)
            row.addWidget(button)
        self._group.button(0).setChecked(True)
        self.setFocusProxy(self._group.button(0))
        self._group.buttonToggled.connect(self._on_toggled)

    def _on_toggled(self, button, checked):
        if checked:
            self.setFocusProxy(button)
            self.currentTextChanged.emit(button.text())

    def currentText(self):
        return self._group.checkedButton().text()

    def findText(self, text):
        return self._modes.index(text) if text in self._modes else -1

    def setCurrentText(self, text):
        index = self.findText(text)
        if index >= 0:
            self._group.button(index).setChecked(True)


# ── Main panel ────────────────────────────────────────────────────────────────

class PresetsPanel(QWidget):
    """
    Dual Gate sweep panel.

    Usage:
        panel = PresetsPanel(lf6_ctrl=lf6, smu_ctrl=smu, ...)
    """

    plan_build_idle = Signal()

    def __init__(
        self,
        lf6_ctrl=None, smu_ctrl=None,
        rotation_ctrl=None, stage_ctrl=None, pm_ctrl=None,
        parent: Optional[QWidget] = None,
        *, bind_controller: bool = True, initialize_plan: bool = True,
    ):
        super().__init__(parent)
        self._controller_connections = SignalConnections(self)
        self._viewer_connections = SignalConnections(self)
        self._lf6   = lf6_ctrl
        self._smu   = smu_ctrl
        self._rot   = rotation_ctrl
        self._stage = stage_ctrl
        self._pm    = pm_ctrl

        self._loop_src  = _normalize_loop(_DEFAULT_LOOP)
        self._loop_run_selections = LoopRunSelections()
        self._applied_loop_run_selections = []
        self._batch_src = _normalize_batch(_DEFAULT_BATCH)
        self._applied_mode = "Synchronize"
        self._applied_acquisition_grouping = "loop_first"
        self._applied_execution_order: Optional[List[Dict[str, Any]]] = None
        # ``None`` preserves the historical one-file-per-sweep behaviour until
        # the user edits the explicit nested order table.  Once edited, the
        # resolved point-level schedule is used by preview and worker alike.
        self._execution_order: Optional[List[Dict[str, Any]]] = None
        self._nested_schedule_enabled = False
        # Table layout may change without converting a legacy sweep to the
        # point scheduler (which has different batch repetition nesting).
        self._legacy_loop_order: List[str] = []
        self._applied_legacy_loop_order: List[str] = []
        self._tables_dirty = False
        self._last_power_uw: Optional[float] = None
        self._batch_row_clipboard: List[Dict[str, Any]] = []
        self._batch_history: List[pd.DataFrame] = []
        self._batch_history_index = -1
        self._batch_history_restoring = False

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._metadata_readiness_pending = False
        self._preview_timer.timeout.connect(self._refresh_pending_previews)

        self._run_thread: Optional[QThread]      = None
        self._plan_apply_pending = False
        self._plan_apply_generation = 0
        self._plan_apply_snapshot = None
        self._plan_build_threads = set()
        self._run_worker: Optional[_RunWorker]   = None
        self._stop_event = threading.Event()
        self._preview_event = threading.Event()
        self._spectrum_viewer: Optional[DualGateSpectrumViewer] = None
        self._last_acquisition_ref: Optional[dict[str, Any]] = None
        self._hardware_incident_active = False

        self._final_seq:   List[dict] = []
        self._df_batch:    pd.DataFrame = self._batch_src.copy()
        self._acquisition_schedule: List[Dict[str, Any]] = []
        self._total_acq:   int = 0
        self._total_points: int = 0
        self._done_acq: int = 0
        self._done_frames: int = 0
        self._current_seq_i: int = -1
        self._current_label: str = ""
        self._current_rep_i: int = 0
        self._current_frame_i: int = 0
        self._current_frame_total: int = 0
        self._run_outcome: str = "idle"
        self._run_time_estimate = RunTimeEstimate()
        self._run_time_timer = QTimer(self)
        self._run_time_timer.setInterval(1000)
        self._run_time_timer.timeout.connect(self._refresh_run_time)
        self._run_time_finalizing = False
        self._manual_filename_parts = set(_enabled_filename_parts())

        self._build()
        self._refresh_tables()
        self._connect_plan_build_invalidation()
        if initialize_plan:
            self._update_plan()
            self._refresh_draft_state()
        if bind_controller:
            self.bind_controller_signals()

    # ── build UI ──────────────────────────────────────────────────────────────

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # ── top meta row ───────────────────────────────────────────────────
        meta = QGridLayout()
        meta.setSpacing(5)
        self._sample_edit    = QLineEdit(); self._sample_edit.setPlaceholderText("Sample ID")
        self._sample_edit.setToolTip("Sample ID — included at the start of saved filenames.")
        self._sample_edit.setMinimumWidth(100)
        self._point_edit     = QLineEdit(); self._point_edit.setPlaceholderText("p1")
        self._point_edit.setToolTip("Measurement location (e.g. p1, center, edge) — included in filenames.")
        self._point_edit.setMinimumWidth(80)
        self._tag_edit       = QLineEdit(); self._tag_edit.setPlaceholderText("")
        self._tag_label = QLabel("Run note:")
        self._tag_edit.setToolTip("Short run tag or note — appended to filenames.")
        self._laser_edit     = QLineEdit(); self._laser_edit.setPlaceholderText("Laser nm")
        self._laser_edit.setMinimumWidth(80)
        self._laser_edit.setToolTip("Excitation laser wavelength in nm — recorded in filename.")
        self._power_edit     = QLineEdit(); self._power_edit.setPlaceholderText("Sample µW")
        self._power_edit.setMinimumWidth(80)
        self._power_edit.setToolTip(
            "Sample power in µW — used directly in the filename.\n"
            "Overwritten by a live PM100D reading when MeasurePower is enabled."
        )
        self._subfolder_edit = QLineEdit(); self._subfolder_edit.setPlaceholderText("Initial Data")
        self._subfolder_edit.setToolTip("Optional subfolder created under the base output directory.")
        self._subfolder_edit.setMinimumWidth(100)
        self._tag_edit.setParent(self)
        self._tag_label.setParent(self)
        self._temp_edit = QLineEdit()
        self._temp_edit.setPlaceholderText("Temp (K)")
        self._temp_edit.setMinimumWidth(70)
        self._temp_edit.setText(str(cfg.filename.temperature))
        self._temp_edit.setToolTip("Temperature token used in filenames, for example 6 or 1.8.")
        self._mode_combo_name = _MeasurementModeSelector()
        self._mode_combo_name.setCurrentText(str(cfg.filename.measurement_mode or "PL"))
        self._mode_combo_name.setMinimumWidth(64)
        self._mode_combo_name.setToolTip("Measurement mode token used in filenames.")
        self._power_coeff_edit = QLineEdit(self)  # Legacy session compatibility only
        self._power_coeff_edit.setFixedWidth(66)
        self._power_coeff_edit.setText(f"{float(cfg.filename.power_coefficient):g}")
        self._power_coeff_edit.setToolTip(
            "Legacy coefficient; ignored. Meter correction is configured "
            "in the Power Meter section."
        )
        self._tag_edit.hide()
        self._tag_label.hide()
        # Retain the source for run/session compatibility; edit it in Settings.
        self._subfolder_edit.setText(cfg.filename.dual_gate_subfolder)
        self._subfolder_edit.setParent(self)
        self._subfolder_edit.hide()
        fields = (
            ("Sample ID:", self._sample_edit), ("Point:", self._point_edit),
            ("Temp (K):", self._temp_edit), ("Mode:", self._mode_combo_name),
            ("Laser (nm):", self._laser_edit), ("Power (µW):", self._power_edit),
        )
        for i, (title, editor) in enumerate(fields):
            row, column = divmod(i, 4)
            label = QLabel(title)
            label.setBuddy(editor)
            meta.addWidget(label, row, column * 2)
            meta.addWidget(editor, row, column * 2 + 1, 1, 3 if i == 6 else 1)
        for column in (1, 3, 5, 7):
            meta.setColumnStretch(column, 1)
        divide_grid_fields(meta, 6, (0,))
        divide_grid_fields(meta, 4, (0, 1))
        divide_grid_fields(meta, 2, (0, 1))
        self._power_coeff_edit.hide()

        # Wrap meta row in a styled frame
        meta_frame = QFrame()
        meta_frame.setFrameShape(QFrame.Shape.NoFrame)
        meta_frame.setLayout(meta)
        root.addWidget(meta_frame)

        # ── main splitter ──────────────────────────────────────────────────
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter = self._splitter
        root.addWidget(splitter, stretch=1)

        # ── left: tables ──────────────────────────────────────────────────
        left = QWidget()
        lay_left = QVBoxLayout(left)
        lay_left.setContentsMargins(0, 0, 0, 0)
        lay_left.setSpacing(6)
        self._workflow_content = left
        self._workflow_layout = lay_left

        # Loop table group
        loop_grp = QGroupBox("LOOP VARIABLES")
        loop_grp.setObjectName("DualGateLoopSection")
        set_style_role(loop_grp, 'loopSection')
        self._loop_group = loop_grp
        loop_lay = QVBoxLayout(loop_grp)
        loop_lay.setContentsMargins(6, 8, 6, 6)
        loop_lay.setSpacing(4)

        # Mode selector row
        mode_row = QHBoxLayout()
        _mode_lbl = QLabel("Loop mode:")
        _mode_lbl.setToolTip(
            "Controls how enabled loop rows are combined:\n"
            "  Synchronize — nested Cartesian product (row 1 = outermost)\n"
            "  Zip         — all rows stepped together in lockstep\n"
            "  Customized  — manual Group assignment; see Group column"
        )
        mode_row.addWidget(_mode_lbl)
        self._mode_combo = QComboBox()
        for mode, tip in LOOP_MODES.items():
            self._mode_combo.addItem(mode)
            self._mode_combo.setItemData(
                self._mode_combo.count() - 1, tip, Qt.ItemDataRole.ToolTipRole
            )
        self._mode_combo.setToolTip(LOOP_MODES["Synchronize"])
        self._mode_hint = QLabel("")
        set_style_role(self._mode_hint, 'text', tone='muted', size='caption')
        self._mode_hint.setWordWrap(True)
        mode_row.addWidget(self._mode_combo)
        mode_row.addStretch()
        loop_lay.addLayout(mode_row)
        loop_lay.addWidget(self._mode_hint)

        acquisition_row = QHBoxLayout()
        acquisition_row.setSpacing(6)
        acquisition_label = QLabel("Measurement order:")
        self._legacy_acquisition_label = acquisition_label
        acquisition_label.setToolTip(
            "Choose which values stay fixed while the other table is traversed."
        )
        self._acquisition_group_combo = QComboBox()
        for key, label in ACQUISITION_GROUPINGS.items():
            self._acquisition_group_combo.addItem(label, key)
        self._acquisition_group_combo.setToolTip(
            "At each loop setting: keep the current loop values fixed and run every "
            "applicable batch row.\n"
            "For each batch row: keep its gate sweep fixed and run every loop setting; "
            "this keeps comparable measurements closer together in time."
        )
        acquisition_row.addWidget(acquisition_label)
        acquisition_row.addWidget(self._acquisition_group_combo, stretch=1)
        acquisition_row.addStretch()
        loop_lay.addLayout(acquisition_row)
        self._measurement_order_indicator = QLabel()
        self._measurement_order_indicator.setTextFormat(Qt.TextFormat.RichText)
        self._measurement_order_indicator.setWordWrap(True)
        set_style_role(self._measurement_order_indicator, 'orderIndicator')
        self._measurement_order_indicator.setToolTip(
            "The left item is the outer group that stays fixed while the right item is traversed."
        )
        loop_lay.addWidget(self._measurement_order_indicator)
        # The explicit execution-order editor on the right supersedes this
        # legacy two-choice selector visually; the widgets remain available
        # for old tests/session code and continue to drive legacy plans.
        acquisition_label.hide()
        self._acquisition_group_combo.hide()
        self._measurement_order_indicator.hide()

        # Loop table itself
        self._loop_table = QTableWidget(0, len(LOOP_SCHEMA) + 2)
        self._loop_table.setObjectName("DualGateLoopTable")
        set_style_role(self._loop_table, 'loopTable')
        self._loop_table.setMinimumHeight(80)
        self._loop_table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._loop_table.setHorizontalHeaderLabels([*LOOP_SCHEMA, "This run", "Andor"])
        self._loop_table.horizontalHeader().moveSection(4, 3)
        # Shown order: Enable, Parameter, Values (PIXIS), Andor, This run, Group.
        self._loop_table.horizontalHeader().moveSection(_ANDOR_COLUMN, 3)
        self._loop_table.setColumnHidden(_ANDOR_COLUMN, True)
        self._loop_table.horizontalHeaderItem(_ANDOR_COLUMN).setToolTip(
            "Values for the Andor detector of a PIXIS + Andor setup.\n"
            "Shown only while that setup is selected; uses the row's Group.")
        self._loop_table.horizontalHeaderItem(4).setToolTip(
            "Choose All values, one value, or several values for this run.\n"
            "Rows paired in the same group share this choice; the full Values arrays are kept.")
        self._loop_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._loop_table.verticalHeader().setVisible(False)
        # Column header tooltips
        _loop_hdr_tips = {
            "Enable":    "Check to include this row in the sweep.",
            "Parameter": "Instrument parameter to sweep over.",
            "Values":    (
                "Numeric values use the selected parameter's units; at most 100,000 per row.\n"
                + NUMERIC_SEQUENCE_HELP
                + "\nMeasurement setup: choose setup names from the picker."
            ),
            "Group":     (
                "Customized mode only.\n"
                "Rows sharing the same Group number are zipped (stepped together).\n"
                "Different Group numbers are Cartesian-producted."
            ),
        }
        for i, col in enumerate(LOOP_SCHEMA):
            item = self._loop_table.horizontalHeaderItem(i)
            if item and col in _loop_hdr_tips:
                item.setToolTip(_loop_hdr_tips[col])
        fit_table_columns(self._loop_table, (52, 190, 250, 54, 170, 200))
        loop_btn_row = QHBoxLayout()
        loop_btn_row.setSpacing(4)
        self._loop_add_btn = QPushButton("+ Row"); self._loop_add_btn.setFixedWidth(64)
        self._loop_add_btn.setToolTip("Append a new empty row to the loop table.")
        self._loop_del_btn = QPushButton("− Row"); self._loop_del_btn.setFixedWidth(64)
        self._loop_del_btn.setToolTip("Delete the selected row(s) from the loop table.")
        self._loop_up_btn = QPushButton("↑ Up")
        self._loop_down_btn = QPushButton("↓ Down")
        self._loop_top_btn = QPushButton("Top")
        self._loop_bottom_btn = QPushButton("Bottom")
        loop_btn_row.addWidget(self._loop_add_btn)
        loop_btn_row.addWidget(self._loop_del_btn)
        for button, label in ((self._loop_up_btn, 'up'), (self._loop_down_btn, 'down'),
                              (self._loop_top_btn, 'to the top'), (self._loop_bottom_btn, 'to the bottom')):
            button.setAccessibleName(f"Move selected loop row {label}")
            button.setToolTip(f"Move the selected row {label}. Keep values, groups and the current execution order.")
            button.setEnabled(False)
            loop_btn_row.addWidget(button)
        for button in (self._loop_add_btn, self._loop_del_btn):
            set_style_role(button, 'loopAction')
        loop_btn_row.addStretch()
        loop_lay.addWidget(self._loop_table)
        loop_lay.addLayout(loop_btn_row)
        setup_help = QLabel(
            "Click setup Values to select detectors. Same Group: pair values by position (equal counts). "
            "Different Groups: measure all combinations. Use Execution order to change loop nesting."
        )
        setup_help.setWordWrap(True)
        loop_lay.addWidget(setup_help)
        self._detector_warning_lbl = QLabel()
        self._detector_warning_lbl.setObjectName("DualGateDetectorWavelengthReminder")
        self._detector_warning_lbl.setAccessibleName("Detector wavelength reminder")
        self._detector_warning_lbl.setWordWrap(True)
        self._detector_warning_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._detector_warning_lbl.setBackgroundRole(QPalette.ColorRole.Base)
        self._detector_warning_lbl.setForegroundRole(QPalette.ColorRole.Text)
        self._detector_warning_lbl.setAutoFillBackground(True)
        self._detector_warning_lbl.setMargin(4)
        self._detector_warning_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._detector_warning_lbl.hide()
        loop_lay.addWidget(self._detector_warning_lbl)
        lay_left.addWidget(loop_grp)

        # Batch table group
        batch_grp = QGroupBox("BATCH SWEEP ROWS")
        batch_grp.setObjectName("DualGateBatchSection")
        set_style_role(batch_grp, 'batchSection')
        self._batch_group = batch_grp
        batch_lay = QVBoxLayout(batch_grp)
        batch_lay.setContentsMargins(6, 8, 6, 6)
        batch_lay.setSpacing(4)
        self._batch_table = QTableWidget(0, len(BATCH_SCHEMA))
        self._batch_table.setObjectName("DualGateBatchTable")
        self._batch_table.setProperty("quickSingleLineRows", True)
        self._batch_table.setProperty("quickFillAvailableHeight", True)
        self._batch_table.setHorizontalHeaderLabels(BATCH_SCHEMA)
        self._batch_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._batch_table.verticalHeader().setVisible(False)
        self._batch_table.verticalHeader().setDefaultSectionSize(30)
        self._batch_table.setMinimumHeight(100)
        self._batch_table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        set_style_role(self._batch_table, 'batchTable')
        # Batch column header tooltips
        _batch_hdr_tips = {
            "Run":             "Check to include this row in the batch.",
            "When":            (
                "Optional safe condition — row runs only when this evaluates to True.\n"
                "Leave blank (or 'always') to run unconditionally.\n"
                "Use == to compare values. Example: Center_Wavelength == 860\n"
                "Invalid conditions are highlighted and block Apply and Run."
            ),
            "MeasurePower":    (
                "If checked, the PM100D reads laser power just before acquisition.\n"
                "The measured value overwrites the manual Power field in the filename."
            ),
            "condition_label": "Short label appended to the filename to identify this Dual Gate condition.",
            "repeat":          "Number of times to repeat this file acquisition.",
            "frames":          "Number of measured sweep points. Example: 0->1 V with frames=11 measures 11 points spaced by 0.1 V.",
            "Vbg_start":       "Back-gate voltage at the first Dual Gate sweep point (V).",
            "Vbg_stop":        "Back-gate voltage at the final Dual Gate sweep point (V).",
            "Vtg_start":       "Top-gate voltage at the first Dual Gate sweep point (V).",
            "Vtg_stop":        "Top-gate voltage at the final Dual Gate sweep point (V).",
            "Vbias_start":     "Source-drain bias at the first sweep point (V). Leave blank to skip.",
            "Vbias_stop":      "Source-drain bias at the final sweep point (V). Leave blank to skip.",
        }
        for i, col in enumerate(BATCH_SCHEMA):
            item = self._batch_table.horizontalHeaderItem(i)
            if item and col in _batch_hdr_tips:
                item.setToolTip(_batch_hdr_tips[col])
        class _Bias2ModeDelegate(QStyledItemDelegate):
            choices = ("off", "independent", "follow")
            def createEditor(self, parent, option, index):
                editor = QComboBox(parent)
                editor.addItems(["off", "independent", "follow"])
                return editor
            def setEditorData(self, editor, index):
                editor.setCurrentText(str(index.data() or "off"))
            def setModelData(self, editor, model, index):
                model.setData(index, editor.currentText())
        self._bias2_mode_delegate = _Bias2ModeDelegate(self._batch_table)
        self._batch_table.setItemDelegateForColumn(BATCH_SCHEMA.index("bias2_mode"), self._bias2_mode_delegate)
        # When-column delegate — autocomplete from loop table parameter names
        self._when_delegate = _WhenDelegate(self._loop_table, self._batch_table)
        _when_col = BATCH_SCHEMA.index("When")
        self._batch_table.setItemDelegateForColumn(_when_col, self._when_delegate)
        self._batch_int_delegate = _IntSpinDelegate(parent=self._batch_table)
        self._batch_float_delegate = _OptionalFloatDelegate(parent=self._batch_table)
        for col_name in _BATCH_INT_COLUMNS:
            self._batch_table.setItemDelegateForColumn(BATCH_SCHEMA.index(col_name), self._batch_int_delegate)
        for col_name in _BATCH_FLOAT_COLUMNS:
            self._batch_table.setItemDelegateForColumn(BATCH_SCHEMA.index(col_name), self._batch_float_delegate)
        self._batch_table.setAlternatingRowColors(True)
        self._batch_table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        _configure_batch_table_columns(self._batch_table)

        batch_btn_row = QHBoxLayout()
        batch_btn_row.setSpacing(4)
        self._batch_add_btn = QPushButton("+ Row"); self._batch_add_btn.setFixedWidth(64)
        self._batch_add_btn.setToolTip(
            "Insert a new empty row below the selected row. Appends when no row is selected."
        )
        self._batch_duplicate_btn = QPushButton("Duplicate")
        self._batch_duplicate_btn.setFixedWidth(82)
        self._batch_duplicate_btn.setToolTip(
            "Copy the selected batch row and insert the duplicate directly below it."
        )
        self._batch_rev_btn = QPushButton("Rev")
        self._batch_rev_btn.setFixedWidth(58)
        self._batch_rev_btn.setToolTip(
            "Create a reverse sweep below the selected row by swapping every "
            "start/stop voltage and appending _Rev to the label."
        )
        self._batch_del_btn = QPushButton("− Row"); self._batch_del_btn.setFixedWidth(64)
        self._batch_del_btn.setToolTip("Delete the selected row(s) from the batch table.")
        self._batch_up_btn = QPushButton("↑ Up"); self._batch_up_btn.setFixedWidth(64)
        self._batch_up_btn.setToolTip("Move selected batch rows up one position, keeping their order.")
        self._batch_down_btn = QPushButton("↓ Down"); self._batch_down_btn.setFixedWidth(72)
        self._batch_down_btn.setToolTip("Move selected batch rows down one position, keeping their order.")
        self._batch_actions_btn = QToolButton()
        self._batch_actions_btn.setText("Batch Actions")
        self._batch_actions_btn.setToolTip(
            "More batch tools: run-state controls, copy/paste, arrangement, "
            "quick repeat, auto-frames, validation, and undo/redo."
        )
        self._batch_actions_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly
        )
        self._batch_actions_btn.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        self._batch_actions_btn.setMinimumWidth(76)
        self._build_batch_actions()
        batch_btn_row.addWidget(self._batch_add_btn)
        batch_btn_row.addWidget(self._batch_duplicate_btn)
        batch_btn_row.addWidget(self._batch_rev_btn)
        batch_btn_row.addWidget(self._batch_del_btn)
        batch_btn_row.addSpacing(8)
        batch_btn_row.addWidget(self._batch_up_btn)
        batch_btn_row.addWidget(self._batch_down_btn)
        batch_btn_row.addWidget(self._batch_actions_btn)
        batch_btn_row.addStretch()

        # The existing objects remain the single state/command source for both
        # native and Quick workflows; their controls live in Batch Actions.
        self._batch_repeat_spin = _SafeSpinBox(self)
        self._batch_repeat_spin.setRange(1, 100_000)
        self._batch_repeat_spin.setValue(1)
        self._batch_repeat_spin.hide()
        self._batch_repeat_selected_btn = QPushButton("Set Selected", self)
        self._batch_repeat_selected_btn.hide()
        self._batch_repeat_all_btn = QPushButton("Set All", self)
        self._batch_repeat_all_btn.hide()
        batch_lay.addWidget(self._batch_table)
        batch_lay.addLayout(batch_btn_row)
        lay_left.addWidget(batch_grp, stretch=1)

        self._sweep_calc = _SweepLineCalculator(
            smu_ctrl=self._smu,
            safe_jump_spin=self._safe_jump_spin if hasattr(self, "_safe_jump_spin") else None,
        )
        self._sweep_calc.add_rows_requested.connect(self._on_calculator_add_rows)
        self._sweep_calc.expanded_changed.connect(self._on_calculator_expanded)
        lay_left.addWidget(self._sweep_calc)

        # The plan controls are placed in the fixed run footer below.  Keeping
        # the same widget instances here lets the entire plan (loop, gate and
        # execution order) share one apply/discard state without duplicating
        # actions in individual editors.
        apply_row = QHBoxLayout()
        apply_row.setSpacing(6)
        self._apply_btn   = QPushButton("Apply plan")
        self._apply_btn.setMinimumHeight(26)
        self._apply_btn.setMinimumWidth(80)
        self._apply_btn.setToolTip(
            "Apply all pending loop, gate-condition and execution-order edits, and rebuild the run plan preview."
        )
        set_style_role(self._apply_btn, 'applyAction')
        self._discard_btn = QPushButton("Discard")
        self._discard_btn.setMinimumHeight(26)
        self._discard_btn.setToolTip("Revert the tables to the last applied state.")
        self._draft_badge = QLabel("Plan applied")
        self._draft_badge.setObjectName("DualGateDraftBadge")
        set_style_role(self._draft_badge, 'badge', tone='success')
        apply_row.addWidget(self._draft_badge)
        self._draft_detail_lbl = QLabel("")
        set_style_role(self._draft_detail_lbl, 'text', tone='warning', size='caption')
        self._draft_detail_lbl.setWordWrap(True)
        apply_row.addStretch()
        apply_row.addWidget(self._discard_btn)
        apply_row.addWidget(self._apply_btn)

        self._workflow_scroll = QScrollArea()
        self._workflow_scroll.setMinimumWidth(520)
        self._workflow_scroll.setObjectName("DualGateWorkflowScroll")
        self._workflow_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._workflow_scroll.setWidgetResizable(True)
        self._workflow_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._workflow_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._workflow_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._workflow_scroll.setWidget(left)
        splitter.addWidget(self._workflow_scroll)

        # ── right: tree + progress + run/stop + log ───────────────────────
        right = QWidget()
        lay_right = QVBoxLayout(right)
        lay_right.setContentsMargins(4, 0, 0, 0)
        lay_right.setSpacing(6)
        output_content = QWidget()
        output_layout = QVBoxLayout(output_content)
        output_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._summary_lbl = QLabel("Apply tables to update the Dual Gate plan.")
        self._summary_lbl.setWordWrap(True)
        self._summary_lbl.setAccessibleName("Applied plan summary")
        self._summary_lbl.hide()
        self._applied_plan_details = ""

        # Explicit nested execution order.  The rows are derived from the
        # loop table and therefore never duplicate parameter values or gate
        # settings.  Acquisition is a fixed footer and cannot be moved.
        self._execution_order_group = QGroupBox("EXECUTION ORDER · outer → inner")
        self._execution_order_group.setObjectName("DualGateExecutionOrder")
        self._execution_order_group.setToolTip(
            "Move loop groups around the gate sweep. Gate points stay inside "
            "their gate condition and acquisition is always last."
        )
        execution_lay = QVBoxLayout(self._execution_order_group)
        execution_lay.setContentsMargins(6, 6, 6, 6)
        execution_note = QLabel(
            "Rows reference enabled loop groups and the batch table. "
            "The first row changes slowest; acquisition stays last."
        )
        execution_note.setWordWrap(True)
        set_style_role(execution_note, 'text', tone='secondary', size='caption')
        reset_order = QPushButton("Reset order")
        reset_order.setToolTip("Rebuild the order from the current loop groups. Review the result and Apply it.")
        reset_order.clicked.connect(self._reset_execution_order)
        order_header = QHBoxLayout()
        order_header.addWidget(execution_note, 1)
        order_header.addWidget(reset_order)
        execution_lay.addLayout(order_header)
        self._execution_order_table = QTableWidget(0, 3)
        self._execution_order_table.setObjectName("DualGateExecutionOrderTable")
        self._execution_order_table.setHorizontalHeaderLabels(["Level", "Defined by", "Move"])
        self._execution_order_table.horizontalHeaderItem(0).setToolTip("Execution order, outer to inner")
        self._execution_order_table.verticalHeader().setVisible(False)
        self._execution_order_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._execution_order_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._execution_order_table.setMinimumHeight(108)
        self._execution_order_table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        execution_lay.addWidget(self._execution_order_table)
        self._execution_order_hint = QLabel(
            "↳ Gate points remain inside Gate conditions · Acquire spectrum is always last"
        )
        set_style_role(self._execution_order_hint, 'text', tone='muted', size='caption')
        self._execution_order_hint.setWordWrap(True)
        execution_lay.addWidget(self._execution_order_hint)
        self._readiness_lbl = QLabel("")
        self._readiness_lbl.setWordWrap(True)
        self._readiness_lbl.setObjectName("DualGateReadiness")

        self._safety_bar = QFrame()
        self._safety_bar.setObjectName("DualGateSafetyBar")
        self._safety_bar.setMaximumHeight(36)
        self._safety_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        set_style_role(self._safety_bar, 'safetyBar')
        safety_row = QHBoxLayout(self._safety_bar)
        safety_row.setContentsMargins(8, 3, 8, 3)
        safety_row.setSpacing(6)
        safety_title = QLabel("Safety")
        set_style_role(safety_title, 'text', tone='secondary', strong=True)
        safety_label = QLabel("Max jump / step:")
        self._safe_jump_spin = QDoubleSpinBox()
        self._safe_jump_spin.setRange(0.01, 100.0)
        self._safe_jump_spin.setDecimals(3)
        self._safe_jump_spin.setSingleStep(0.1)
        self._safe_jump_spin.setValue(float(cfg.ramp.safe_jump_V))
        self._safe_jump_spin.setSuffix(" V")
        self._safe_jump_spin.setFixedWidth(96)
        self._safe_jump_spin.setMaximumHeight(26)
        self._safe_jump_spin.setToolTip(
            "Maximum allowed direct voltage jump between Dual Gate sweep points. "
            "Runs are blocked if any resolved Vtg, Vbg, or Vbias jump exceeds this limit."
        )
        safety_label.setToolTip(self._safe_jump_spin.toolTip())
        safety_title.setToolTip(self._safe_jump_spin.toolTip())
        safety_row.addWidget(safety_title)
        safety_row.addWidget(safety_label)
        safety_row.addWidget(self._safe_jump_spin)
        safety_row.addStretch()
        output_layout.addWidget(self._safety_bar)

        self._voltage_timing_bar = QFrame()
        self._voltage_timing_bar.setObjectName("DualGateVoltageTimingBar")
        self._voltage_timing_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._voltage_timing_bar.setProperty("fluentRole", "compactBar")
        timing_row = QHBoxLayout(self._voltage_timing_bar)
        timing_row.setContentsMargins(6, 3, 6, 3)
        timing_row.setSpacing(3)
        timing_title = QLabel("Voltage settling")
        timing_title.setProperty("fluentRole", "sectionTitle")
        initial_settle_label = QLabel("First:")
        self._initial_voltage_settle_spin = QDoubleSpinBox()
        self._initial_voltage_settle_spin.setAccessibleName("Voltage settling after first ramp")
        initial_settle_label.setBuddy(self._initial_voltage_settle_spin)
        self._initial_voltage_settle_spin.setRange(0.0, 3600.0)
        self._initial_voltage_settle_spin.setDecimals(3)
        self._initial_voltage_settle_spin.setSingleStep(0.5)
        self._initial_voltage_settle_spin.setValue(float(cfg.ramp.settle_s))
        self._initial_voltage_settle_spin.setSuffix(" s")
        self._initial_voltage_settle_spin.setFixedWidth(96)
        self._initial_voltage_settle_spin.setMaximumHeight(26)
        self._initial_voltage_settle_spin.setToolTip(
            "Wait after ramping from the previous voltage to the first point of "
            "each sweep or repetition. This can be longer for hysteretic samples. "
            "Examples: 120 s = 2 min; 600 s = 10 min; 3600 s = 1 hour."
        )
        initial_settle_label.setToolTip(
            self._initial_voltage_settle_spin.toolTip()
        )
        point_settle_label = QLabel("Next:")
        self._voltage_settle_spin = QDoubleSpinBox()
        self._voltage_settle_spin.setAccessibleName("Voltage settling after each later step")
        point_settle_label.setBuddy(self._voltage_settle_spin)
        self._voltage_settle_spin.setRange(0.0, 3600.0)
        self._voltage_settle_spin.setDecimals(3)
        self._voltage_settle_spin.setSingleStep(0.1)
        self._voltage_settle_spin.setValue(float(cfg.ramp.settle_s))
        self._voltage_settle_spin.setSuffix(" s")
        self._voltage_settle_spin.setFixedWidth(96)
        self._voltage_settle_spin.setMaximumHeight(26)
        self._voltage_settle_spin.setToolTip(
            "Wait after each subsequent Vbg, Vtg, and optional Vbias sweep step "
            "before starting the spectrum acquisition. Examples: 120 s = 2 min; "
            "600 s = 10 min; 3600 s = 1 hour."
        )
        point_settle_label.setToolTip(self._voltage_settle_spin.toolTip())
        timing_title.setToolTip(
            "Separate settling delays for the larger initial ramp and later sweep steps."
        )
        timing_row.addWidget(timing_title)
        timing_row.addWidget(initial_settle_label)
        timing_row.addWidget(self._initial_voltage_settle_spin)
        timing_row.addWidget(inline_divider())
        timing_row.addWidget(point_settle_label)
        timing_row.addWidget(self._voltage_settle_spin)
        timing_row.addStretch(1)
        output_layout.addWidget(self._voltage_timing_bar)

        file_grp = QGroupBox("Filename preview")
        file_lay = QVBoxLayout(file_grp)
        self._filename_parts_table = QTableWidget(len(PART_SPECS), 3)
        self._filename_parts_table.setHorizontalHeaderLabels(["Use", "Part", "Preview"])
        self._filename_parts_table.verticalHeader().setVisible(False)
        self._filename_parts_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        fit_table_columns(self._filename_parts_table, (36, 150, 122))
        self._filename_parts_table.setMaximumHeight(200)
        self._filename_parts_table.setAlternatingRowColors(True)
        self._filename_parts_table.hide()
        self._filename_preview_lbl = QLabel("Filename: -")
        self._filename_preview_lbl.setWordWrap(True)
        self._filename_preview_lbl.setMinimumWidth(0)
        self._filename_preview_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        set_style_role(self._filename_preview_lbl, 'monospace')
        self._save_path_preview_lbl = QLabel("Folder: -")
        self._save_path_preview_lbl.setWordWrap(True)
        self._save_path_preview_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        set_style_role(self._save_path_preview_lbl, 'text', tone='muted')
        self._preview_note_lbl = QLabel("")
        self._preview_note_lbl.setWordWrap(True)
        set_style_role(self._preview_note_lbl, 'text', tone='muted', size='caption')
        self._upcoming_preview = QTextEdit()
        self._upcoming_preview.setAccessibleName("Upcoming filenames")
        self._upcoming_preview.setProperty("quickSectionBoundary", True)
        self._upcoming_preview.setReadOnly(True)
        self._upcoming_preview.setMaximumHeight(72)
        set_style_role(self._upcoming_preview, 'monospace', size='status')
        file_lay.addWidget(self._filename_preview_lbl)
        self._filename_details_toggle = QToolButton()
        self._filename_details_toggle.setText("Filename details")
        self._filename_details_toggle.setCheckable(True)
        self._filename_details_toggle.setProperty("quickDisclosure", True)
        self._filename_details_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._filename_details_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self._filename_details = QWidget()
        details_lay = QVBoxLayout(self._filename_details)
        details_lay.setContentsMargins(0, 0, 0, 0)
        details_lay.addWidget(self._save_path_preview_lbl)
        details_lay.addWidget(self._preview_note_lbl)
        details_lay.addWidget(self._filename_parts_table)
        self._filename_parts_table.show()
        details_lay.addWidget(QLabel("Upcoming filenames"))
        details_lay.addWidget(self._upcoming_preview)
        self._filename_details.hide()
        self._filename_details_toggle.toggled.connect(self._filename_details.setVisible)
        self._filename_details_toggle.toggled.connect(lambda opened: self._filename_details_toggle.setArrowType(Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow))
        file_lay.addWidget(self._filename_details_toggle)
        file_lay.addWidget(self._filename_details)
        output_layout.insertWidget(0, file_grp)

        sequence_title = QToolButton()
        sequence_title.setText("Measurement sequence")
        sequence_title.setObjectName("DualGateSequenceToggle")
        sequence_title.setCheckable(True)
        sequence_title.setProperty("quickDisclosure", True)
        sequence_title.setChecked(True)
        sequence_title.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        sequence_title.setArrowType(Qt.ArrowType.DownArrow)
        self._sequence_toggle = sequence_title
        set_style_role(sequence_title, 'text', strong=True)
        sequence_title.setToolTip(
            "Shows loop inputs, batch-row gate sweeps, the exact acquisition order, "
            "and combinations skipped by When conditions."
        )
        sequence_header = QHBoxLayout()
        sequence_header.addWidget(sequence_title)
        sequence_header.addStretch()
        self._full_sequence_btn = QPushButton("Full sequence...")
        sequence_header.addWidget(self._full_sequence_btn)
        sequence_panel = QWidget()
        sequence_lay = QVBoxLayout(sequence_panel)
        sequence_lay.setContentsMargins(0, 0, 0, 0)
        sequence_lay.setSpacing(4)
        sequence_lay.addLayout(sequence_header)
        sequence_lay.addWidget(self._summary_lbl)
        self._tree = create_run_plan_preview()
        self._full_sequence_btn.clicked.connect(self._tree.show_full_sequence)
        if hasattr(self._tree, "sequence_model"):
            # Quick supplies its own heading and full-review action. Leave
            # enough room for adjacent steps below its navigation controls;
            # the surrounding right pane scrolls independently of the footer.
            self._full_sequence_btn.hide()
            self._tree.setMinimumHeight(360)
        else:
            self._tree.setMinimumHeight(140)
        sequence_lay.addWidget(self._tree, stretch=1)
        def toggle_sequence(opened):
            sequence_title.setArrowType(Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow)
            self._tree.setVisible(opened)
            self._summary_lbl.setVisible(opened)
            self._full_sequence_btn.setVisible(opened and not hasattr(self._tree, "sequence_model"))
            sequence_panel.setMaximumHeight(16777215 if opened else sequence_header.sizeHint().height())

        self._set_sequence_expanded = toggle_sequence
        sequence_title.toggled.connect(toggle_sequence)

        # Give operators a useful vertical divider between editing execution
        # order and inspecting the resolved sequence while preserving the
        # existing left/right pane split and fixed run footer.
        self._preview_splitter = QSplitter(Qt.Orientation.Vertical)
        self._preview_splitter.setObjectName("DualGateOrderPreviewSplitter")
        self._preview_splitter.addWidget(self._execution_order_group)
        self._preview_splitter.addWidget(sequence_panel)
        self._preview_splitter.setChildrenCollapsible(False)
        self._preview_splitter.setStretchFactor(0, 0)
        self._preview_splitter.setStretchFactor(1, 1)
        self._preview_splitter.setSizes([250, 360])
        lay_right.addWidget(self._preview_splitter, stretch=1)

        run_footer = QWidget()
        footer_lay = QVBoxLayout(run_footer)
        footer_lay.setContentsMargins(4, 4, 4, 4)
        footer_lay.setSpacing(4)
        footer_lay.addLayout(apply_row)
        footer_lay.addWidget(self._draft_detail_lbl)
        self._order_reset_notice = QLabel("")
        self._order_reset_notice.setObjectName("DualGateOrderResetNotice")
        self._order_reset_notice.setWordWrap(True)
        set_style_role(self._order_reset_notice, 'message', tone='warning')
        self._order_reset_notice.hide()
        footer_lay.addWidget(self._order_reset_notice)
        footer_lay.addWidget(self._readiness_lbl)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setFormat("%p% · %v/%m points")
        self._progress.setAccessibleName("Measurement progress")
        footer_lay.addWidget(self._progress)

        self._run_time_lbl = QLabel("Elapsed 00:00 · Remaining —")
        self._run_time_lbl.setWordWrap(True)
        self._run_time_lbl.setAccessibleName("Measurement elapsed and estimated remaining time")
        self._run_time_lbl.setToolTip(
            "Estimated remaining time uses the observed time per completed measurement point, "
            "including acquisition, settling and intervening work. It adapts as measurements "
            "complete; waits can extend the estimate. Final saving and stopping have no fixed ETA."
        )
        set_style_role(self._run_time_lbl, 'text', tone='secondary')
        footer_lay.addWidget(self._run_time_lbl)

        self._status_lbl = QLabel("Idle")
        self._status_lbl.setWordWrap(True)
        set_style_role(self._status_lbl, 'text', tone='muted', size='status')
        footer_lay.addWidget(self._status_lbl)

        run_row = QHBoxLayout()
        run_row.setSpacing(8)
        self._run_btn  = QPushButton("▶  Run")
        self._run_btn.setMinimumHeight(32)
        self._run_btn.setMinimumWidth(110)
        set_style_role(self._run_btn, 'runAction')
        self._run_btn.setToolTip(
            "Start the sweep.\n"
            "Click Apply first to lock in any table edits."
        )
        self._stop_btn = QPushButton("■  Stop")
        self._stop_btn.setMinimumHeight(32)
        self._stop_btn.setMinimumWidth(90)
        set_style_role(self._stop_btn, 'stopAction')
        self._stop_btn.setToolTip(
            "Request a graceful stop after the current acquisition finishes.\n"
            "Voltages are ramped back to zero before the run exits."
        )
        self._stop_btn.setEnabled(False)
        self._spectrum_btn = QPushButton("Show Spectrum")
        self._spectrum_btn.setProperty("quickPresentationAction", True)
        self._spectrum_btn.setProperty("spectrumViewerVisible", False)
        self._spectrum_btn.setMinimumHeight(32)
        self._spectrum_btn.setToolTip(
            "The spectrum window displays the most recent completed LightField acquisition."
        )
        run_row.addWidget(self._run_btn)
        run_row.addWidget(self._stop_btn)
        run_row.addWidget(self._spectrum_btn)
        run_row.addStretch()
        footer_lay.addLayout(run_row)

        log_grp = QWidget()
        log_grp.setObjectName("DualGateRunLog")
        log_lay = QVBoxLayout(log_grp)
        self._log_text = QTextEdit()
        self._log_text.setReadOnly(True)
        self._log_text.setMinimumHeight(80)
        self._log_text.setAccessibleName("Run log entries")
        set_style_role(self._log_text, 'log')
        clear_log_btn = QPushButton("Clear")
        clear_log_btn.setFixedWidth(55)
        clear_log_btn.clicked.connect(self._log_text.clear)
        log_hdr = QHBoxLayout()
        log_hdr.addStretch()
        log_hdr.addWidget(clear_log_btn)
        log_lay.addLayout(log_hdr)
        log_lay.addWidget(self._log_text, 1)

        self._results_content = right
        self._results_scroll = QScrollArea()
        self._results_scroll.setObjectName("DualGateResultsScroll")
        self._results_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._results_scroll.setWidgetResizable(True)
        self._results_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._results_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._results_scroll.setMinimumWidth(380)
        self._results_scroll.setWidget(right)
        self._output_scroll = QScrollArea()
        self._output_scroll.setObjectName("DualGateOutputScroll")
        self._output_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._output_scroll.setWidgetResizable(True)
        self._output_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._output_scroll.setWidget(output_content)
        self._results_tabs = QTabWidget()
        self._results_tabs.setObjectName("DualGateReviewTabs")
        self._results_tabs.setAccessibleName("Dual Gate run inspector")
        self._results_tabs.setDocumentMode(True)
        self._results_tabs.addTab(self._results_scroll, "Sequence")
        self._results_tabs.addTab(self._output_scroll, "Output && safety")
        self._results_tabs.addTab(log_grp, "Run log")
        results_pane = QWidget()
        results_lay = QVBoxLayout(results_pane)
        results_lay.setContentsMargins(0, 0, 0, 0)
        results_lay.setSpacing(0)
        results_lay.addWidget(self._results_tabs, 1)
        results_lay.addWidget(run_footer)
        splitter.addWidget(results_pane)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 11)
        splitter.setStretchFactor(1, 7)
        splitter.setSizes([880, 500])
        self._results_pane = results_pane
        order_table = self._execution_order_table

        def execution_order_minimum_widths():
            header = order_table.horizontalHeader()
            actions = order_table.cellWidget(0, 2)
            actions_width = 0
            if actions is not None:
                hint = actions.sizeHint()
                option = QStyleOptionViewItem()
                option.initFrom(order_table)
                option.rect = QRect(0, 0, hint.width(), hint.height())
                option.features = QStyleOptionViewItem.ViewItemFeature.HasDisplay
                content = order_table.style().subElementRect(
                    QStyle.SubElement.SE_ItemViewItemText, option, order_table)
                # Embedded widgets live inside the styled item and grid insets.
                actions_width = hint.width() + max(0, hint.width() - content.width()) + int(order_table.showGrid())
            return (header.sectionSizeHint(0), header.sectionSizeHint(1),
                    max(header.sectionSizeHint(2), actions_width))

        fit_table_columns(order_table, (125, 255, 84), minimum_widths=execution_order_minimum_widths)
        QTimer.singleShot(0, self, self._fit_workflow_layout)

        # ── wire ──────────────────────────────────────────────────────────
        self._mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self._acquisition_group_combo.currentIndexChanged.connect(
            self._on_acquisition_order_changed
        )
        self._apply_btn.clicked.connect(self._on_apply)
        self._discard_btn.clicked.connect(self._on_discard)
        self._loop_add_btn.clicked.connect(self._add_loop_row)
        self._loop_del_btn.clicked.connect(self._del_loop_row)
        self._loop_up_btn.clicked.connect(lambda: self._move_loop_row(-1))
        self._loop_down_btn.clicked.connect(lambda: self._move_loop_row(1))
        self._loop_top_btn.clicked.connect(lambda: self._move_loop_row(-self._loop_table.rowCount()))
        self._loop_bottom_btn.clicked.connect(lambda: self._move_loop_row(self._loop_table.rowCount()))
        self._batch_add_btn.clicked.connect(self._add_batch_row)
        self._batch_duplicate_btn.clicked.connect(self._duplicate_batch_row)
        self._batch_rev_btn.clicked.connect(self._create_rev_batch_row)
        self._batch_del_btn.clicked.connect(self._del_batch_row)
        self._batch_up_btn.clicked.connect(self._move_batch_row_up)
        self._batch_down_btn.clicked.connect(self._move_batch_row_down)
        self._batch_repeat_selected_btn.clicked.connect(
            self._set_selected_rows_repeat
        )
        self._batch_repeat_all_btn.clicked.connect(self._set_all_rows_repeat)
        self._run_btn.clicked.connect(self._on_run)
        self._stop_btn.clicked.connect(self._on_stop)
        self._spectrum_btn.clicked.connect(lambda: self._toggle_spectrum_viewer(
            not self._spectrum_btn.property("spectrumViewerVisible")))
        self._loop_table.itemChanged.connect(self._on_draft_edited)
        self._batch_table.itemChanged.connect(self._on_batch_item_changed)
        self._batch_table.itemSelectionChanged.connect(self._on_batch_selection_changed)
        self._loop_table.itemSelectionChanged.connect(self._update_loop_row_buttons)
        self._mode_combo.currentTextChanged.connect(lambda _mode: self._update_filename_preview())
        self._mode_combo_name.currentTextChanged.connect(self._update_filename_preview)
        self._safe_jump_spin.valueChanged.connect(self._on_safety_changed)
        self._initial_voltage_settle_spin.valueChanged.connect(self._refresh_plan_timing)
        self._voltage_settle_spin.valueChanged.connect(self._refresh_plan_timing)
        for widget in (
            self._sample_edit,
            self._point_edit,
            self._tag_edit,
            self._temp_edit,
            self._laser_edit,
            self._power_edit,
            self._power_coeff_edit,
            self._subfolder_edit,
        ):
            widget.textChanged.connect(self._on_metadata_edited)

        # Initialise mode UI (sets hint label + Group column visibility)
        self._populate_filename_parts()
        self._on_mode_changed(self._mode_combo.currentText())
        self._on_acquisition_order_changed()
        self._sweep_calc._safe_jump_spin = self._safe_jump_spin
        self._sweep_calc._recalculate()
        self._update_batch_row_buttons()

    def _refresh_bias2_visibility(self, *_args):
        configured = bool(getattr(cfg.smu, "vbias2_resource", "")) or bool(getattr(self._smu, "has_vbias2", False))
        self._sweep_calc._bias2_control.refresh_visibility(configured)
        self._batch_table.setProperty("bias2Configured", configured)
        _configure_batch_table_columns(self._batch_table)

    def bind_controller_signals(self) -> None:
        """Own only this page's subscriptions; never reconnect instruments."""
        self.unbind_controller_signals()
        connect = self._controller_connections.connect
        if self._smu is not None:
            connect(self._smu.connected,
                lambda *_: self._sweep_calc.set_vbias_available(self._smu.has_vbias)
            )
            connect(self._smu.connected, self._refresh_bias2_visibility)
            connect(self._smu.disconnected, self._refresh_bias2_visibility)
            connect(self._smu.connected, self._on_smu_reconnected)
            connect(self._smu.disconnected, lambda: self._sweep_calc.set_vbias_available(False))
            connect(self._smu.connected, self._refresh_readiness)
            connect(self._smu.disconnected, self._refresh_readiness)
            if hasattr(self._smu, "limits_result"):
                connect(self._smu.limits_result, self._refresh_readiness)
            if hasattr(self._smu, "limits_error"):
                connect(self._smu.limits_error, self._refresh_readiness)
            if hasattr(self._smu, "limits_state_changed"):
                connect(self._smu.limits_state_changed, self._refresh_readiness)
        if self._lf6 is not None:
            connect(self._lf6.connected, self._refresh_readiness)
            connect(self._lf6.disconnected, self._refresh_readiness)
            if hasattr(self._lf6, 'capture_status_changed'):
                connect(self._lf6.capture_status_changed, self._on_capture_status_changed)
            if hasattr(self._lf6, 'settings_applied'):
                connect(self._lf6.settings_applied, self._refresh_detector_wavelength_advice)
            if hasattr(self._lf6, "station_changed"):
                connect(self._lf6.station_changed, self._refresh_station_choices)
        if self._pm is not None:
            connect(self._pm.connected, self._refresh_readiness)
            connect(self._pm.disconnected, self._refresh_readiness)
            connect(self._pm.power_ready, self._cache_preview_power)

    def unbind_controller_signals(self) -> None:
        self._controller_connections.clear()

    def dispose_reloaded_page(self) -> None:
        """Stop local presentation work after an idle page has been replaced."""
        if self.plan_build_running():
            raise RuntimeError("Wait for the sequence build to finish before disposing Dual Gate.")
        self.unbind_controller_signals()
        self._viewer_connections.clear()
        self._preview_timer.stop()
        self._run_time_timer.stop()
        self._sweep_calc._calc_timer.stop()
        shutdown_preview = getattr(self._tree, "shutdown", None)
        if shutdown_preview is not None:
            shutdown_preview()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_workflow_layout()
        # Other pages edit the shared defaults even without applying hardware
        # settings. Recheck those defaults whenever this page becomes visible.
        self._refresh_detector_wavelength_advice()

    def _resume_close_after_plan_build(self):
        self._plan_close_retry_pending = False
        self.close()

    def closeEvent(self, event):
        if self.plan_build_running():
            self.cancel_plan_builds()
            if not getattr(self, "_plan_close_retry_pending", False):
                self._plan_close_retry_pending = True
                self.plan_build_idle.connect(
                    self._resume_close_after_plan_build, Qt.ConnectionType.SingleShotConnection)
            event.ignore()
            return
        super().closeEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_workflow_layout()

    def _fit_workflow_layout(self):
        if not hasattr(self, "_results_pane"):
            return
        # Dense batch tables need the page width at ordinary desktop sizes.
        quick_editors = bool(self.property("quickEditorsInstalled"))
        horizontal = self.width() >= (1120 if quick_editors else 1320)
        target = Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical
        self._workflow_scroll.setMinimumWidth((520 if quick_editors else 850) if horizontal else 0)
        self._results_scroll.setMinimumWidth(380 if horizontal else 0)
        self._workflow_scroll.setMinimumHeight(0 if horizontal else 260)
        self._results_pane.setMinimumHeight(0 if horizontal else 240)
        if self._splitter.orientation() != target:
            self._splitter.setOrientation(target)
            extent = self._splitter.width() if horizontal else self._splitter.height()
            self._splitter.setSizes([int(extent * .62), int(extent * .38)])

    @staticmethod
    def _session_records(df: pd.DataFrame) -> List[dict]:
        """Convert a table to JSON-native records (including NaN -> null)."""
        return json.loads(df.to_json(orient="records"))

    def _set_inspector_page(self, page):
        if not isinstance(page, str):
            return
        tabs = self._results_tabs
        for index in range(tabs.count()):
            if tabs.widget(index).objectName() == page:
                tabs.setCurrentIndex(index)
                return

    def capture_session_state(self) -> dict:
        """Capture both the edited draft and last applied Dual Gate recipe."""
        calc = self._sweep_calc
        return {
            "numeric_values_version": _NUMERIC_VALUES_VERSION,
            "metadata": {
                "sample_id": self._sample_edit.text(),
                "point": self._point_edit.text(),
                "tag": self._tag_edit.text(),
                "temperature": self._temp_edit.text(),
                "measurement_mode": self._mode_combo_name.currentText(),
                "laser_nm": self._laser_edit.text(),
                "power_uw": self._power_edit.text(),
                "power_coefficient": self._power_coeff_edit.text(),
                "subfolder": self._subfolder_edit.text(),
            },
            "loop_mode": self._mode_combo.currentText(),
            "applied_loop_mode": self._applied_mode,
            "acquisition_grouping": self._current_acquisition_grouping(),
            "applied_acquisition_grouping": self._applied_acquisition_grouping,
            "execution_order_version": _EXECUTION_ORDER_VERSION,
            "applied_execution_order": [dict(item) for item in (self._applied_execution_order or [])],
            "execution_order": [dict(item) for item in (self._execution_order or [])],
            "nested_schedule_enabled": bool(self._nested_schedule_enabled),
            "legacy_loop_order": list(self._legacy_loop_order),
            "applied_legacy_loop_order": list(self._applied_legacy_loop_order),
            "draft_loop": _read_loop_table_raw(self._loop_table),
            "loop_run_selections": self._loop_run_selections.export(),
            "applied_loop_run_selections": deepcopy(self._applied_loop_run_selections),
            "applied_loop_row_ids": list(self._loop_src.attrs.get("loop_row_ids", [])),
            "draft_batch": self._session_records(_read_batch_table(self._batch_table)),
            "applied_loop": self._session_records(self._loop_src),
            "applied_batch": self._session_records(self._batch_src),
            "safe_jump_v": float(self._safe_jump_spin.value()),
            "initial_voltage_settle_s": float(
                self._initial_voltage_settle_spin.value()
            ),
            "voltage_settle_s": float(self._voltage_settle_spin.value()),
            "filename_parts": [
                key for key, _label in PART_SPECS
                if key in self._manual_filename_parts
            ],
            "calculator": {
                "open": bool(calc._toggle.isChecked()),
                "operator": calc._op_combo.currentText(),
                "ratio": float(calc._ratio_spin.value()),
                "constant": calc._constant_edit.text(),
                "vbg_step": float(calc._vbg_step_spin.value()),
                "vtg_min": float(calc._vtg_min_spin.value()),
                "vtg_max": float(calc._vtg_max_spin.value()),
                "vbg_min": float(calc._vbg_min_spin.value()),
                "vbg_max": float(calc._vbg_max_spin.value()),
                "doping_min": float(calc._doping_min_spin.value()),
                "doping_max": float(calc._doping_max_spin.value()),
                "efield_min": float(calc._efield_min_spin.value()),
                "efield_max": float(calc._efield_max_spin.value()),
                "vbias": float(calc._vbias_spin.value()),
                "repeat": int(calc._repeat_spin.value()),
                "include_vbias": bool(calc._include_vbias_chk.isChecked()),
                "bias2": calc._bias2_control.settings(),
                "condition_label": calc._condition_edit.text(),
            },
            "splitter_sizes": [int(v) for v in self._splitter.sizes()],
            "splitter_orientation": self._splitter.orientation().name,
            "preview_splitter_sizes": [int(v) for v in self._preview_splitter.sizes()],
            "inspector_page": self._results_tabs.currentWidget().objectName(),
            "sequence_expanded": self._sequence_toggle.isChecked(),
        }

    def apply_saved_experiment_settings(self, settings: dict, *, keys_only: bool = False) -> dict:
        allowed = {
            "safe_jump_v": lambda v: self._safe_jump_spin.setValue(float(v)),
            "initial_voltage_settle_s": lambda v: (
                self._initial_voltage_settle_spin.setValue(float(v))
            ),
            "voltage_settle_s": lambda v: self._voltage_settle_spin.setValue(float(v)),
        }
        if keys_only:
            return {"supported_keys": [*allowed, "paired_station_required"]}
        if settings.get("paired_station_required") and cfg.lf6.station_id != PAIRED_STATION_ID:
            raise ValueError("The saved PIXIS + Andor recipe requires the AttoDRY2100 station.")
        skipped = []
        for key, value in dict(settings or {}).items():
            if key == "paired_station_required":
                continue
            setter = allowed.get(key)
            if setter is None:
                skipped.append(key)
                continue
            try:
                setter(value)
            except Exception:
                skipped.append(key)
        return {"applied": [k for k in allowed if k in settings and k not in skipped], "skipped": skipped}

    def restore_session_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        state = _migrate_legacy_loop_values(state)
        metadata = state.get("metadata")
        if isinstance(metadata, dict):
            for key, edit in (
                ("sample_id", self._sample_edit),
                ("point", self._point_edit),
                ("tag", self._tag_edit),
                ("temperature", self._temp_edit),
                ("laser_nm", self._laser_edit),
                ("power_uw", self._power_edit),
                ("power_coefficient", self._power_coeff_edit),
                ("subfolder", self._subfolder_edit),
            ):
                value = metadata.get(key)
                if isinstance(value, str):
                    edit.setText(value)
            mode_name = metadata.get("measurement_mode")
            if (
                isinstance(mode_name, str)
                and self._mode_combo_name.findText(mode_name) >= 0
            ):
                self._mode_combo_name.setCurrentText(mode_name)

        loop_mode = state.get("loop_mode")
        if isinstance(loop_mode, str) and self._mode_combo.findText(loop_mode) >= 0:
            self._mode_combo.setCurrentText(loop_mode)
        applied_loop_mode = state.get("applied_loop_mode", loop_mode)
        if (
            isinstance(applied_loop_mode, str)
            and self._mode_combo.findText(applied_loop_mode) >= 0
        ):
            self._applied_mode = applied_loop_mode
        grouping = state.get("acquisition_grouping", "loop_first")
        applied_grouping = state.get(
            "applied_acquisition_grouping", grouping
        )
        self._set_acquisition_grouping(
            grouping if grouping in ACQUISITION_GROUPINGS else "loop_first"
        )
        self._applied_acquisition_grouping = (
            applied_grouping
            if applied_grouping in ACQUISITION_GROUPINGS
            else "loop_first"
        )
        saved_order = state.get("execution_order")
        if isinstance(saved_order, list) and saved_order:
            self._execution_order = [dict(item) for item in saved_order if isinstance(item, dict)]
            self._nested_schedule_enabled = bool(state.get("nested_schedule_enabled", True))
        else:
            # Older sessions have no order.  Their legacy grouping remains
            # active and the table is populated as a preview-only affordance.
            self._execution_order = None
            self._nested_schedule_enabled = False
        applied_order = state.get("applied_execution_order", saved_order)
        self._legacy_loop_order = [str(value) for value in state.get('legacy_loop_order', [])]
        self._applied_legacy_loop_order = [str(value) for value in state.get('applied_legacy_loop_order', [])]
        self._applied_execution_order = (
            [dict(item) for item in applied_order if isinstance(item, dict)]
            if isinstance(applied_order, list) and applied_order else None
        )
        self._on_acquisition_order_changed()
        try:
            self._safe_jump_spin.setValue(float(state["safe_jump_v"]))
        except (KeyError, TypeError, ValueError):
            pass
        saved_point_settle = state.get("voltage_settle_s")
        if saved_point_settle is not None:
            try:
                self._voltage_settle_spin.setValue(float(saved_point_settle))
            except (TypeError, ValueError):
                pass
        saved_initial_settle = state.get(
            "initial_voltage_settle_s", saved_point_settle
        )
        if saved_initial_settle is not None:
            try:
                self._initial_voltage_settle_spin.setValue(
                    float(saved_initial_settle)
                )
            except (TypeError, ValueError):
                pass

        parts = state.get("filename_parts")
        if isinstance(parts, list):
            allowed = {key for key, _label in PART_SPECS}
            self._manual_filename_parts = {
                str(key) for key in parts if str(key) in allowed
            }
            self._populate_filename_parts()

        def records_frame(key: str, normalizer, fallback: pd.DataFrame) -> pd.DataFrame:
            records = state.get(key)
            if not isinstance(records, list):
                return fallback.copy()
            try:
                return normalizer(pd.DataFrame(records))
            except Exception:
                return fallback.copy()

        def raw_records_frame(key: str, fallback: pd.DataFrame) -> pd.DataFrame:
            records = state.get(key)
            if not isinstance(records, list):
                return fallback.copy()
            try:
                frame = pd.DataFrame(records)
                for column in LOOP_SCHEMA:
                    if column not in frame:
                        frame[column] = "" if column in ("Values", "Group") else False
                return frame.loc[:, [*LOOP_SCHEMA, *(["_run_id"] if "_run_id" in frame else [])]].copy()
            except Exception:
                return fallback.copy()

        self._loop_src = records_frame(
            "applied_loop", _normalize_loop, self._loop_src
        )
        self._loop_src.attrs["loop_row_ids"] = list(state.get("applied_loop_row_ids", []))
        self._applied_loop_run_selections = deepcopy(state.get("applied_loop_run_selections", []))
        applied_selection = LoopRunSelections(self._applied_loop_run_selections)
        applied_rows = self._session_records(self._loop_src)
        saved_ids = self._loop_src.attrs["loop_row_ids"]
        for row_i, row in enumerate(applied_rows):
            row["_run_id"] = saved_ids[row_i] if row_i < len(saved_ids) else str(uuid.uuid4())
        self._loop_src.attrs["loop_row_ids"] = [row["_run_id"] for row in applied_rows]
        applied_selection.synchronize(applied_rows, self._applied_mode, _parse_values)
        self._loop_src.attrs["loop_run_positions"] = applied_selection.positions()
        self._loop_run_selections = LoopRunSelections(state.get("loop_run_selections", []))
        self._loop_selection_sync_key = None
        self._batch_src = records_frame(
            "applied_batch", _normalize_batch, self._batch_src
        )
        draft_loop = raw_records_frame("draft_loop", self._loop_src)
        draft_batch = None
        batch_records = state.get("draft_batch")
        if isinstance(batch_records, list):
            try:
                frame = pd.DataFrame(batch_records)
                for column in BATCH_SCHEMA:
                    if column not in frame:
                        frame[column] = "" if column not in _BATCH_BOOL_COLUMNS else False
                draft_batch = frame.loc[:, BATCH_SCHEMA].copy()
            except Exception:
                draft_batch = self._batch_src.copy()
        else:
            draft_batch = self._batch_src.copy()
        for attribute, definition, mode in (
            ("_execution_order", draft_loop, self._mode_combo.currentText()),
            ("_applied_execution_order", self._loop_src, self._applied_mode),
        ):
            order = getattr(self, attribute)
            if order:
                try:
                    setattr(self, attribute, _normalize_execution_order(order, definition, mode))
                except ValueError:
                    pass  # Keep invalid input visible; never silently replace its semantics.
        _populate_loop_table(self._loop_table, draft_loop)
        _populate_batch_table(self._batch_table, draft_batch)
        self._connect_loop_param_signals()
        self._on_mode_changed(self._mode_combo.currentText())

        calculator = state.get("calculator")
        if isinstance(calculator, dict):
            operator = calculator.get("operator")
            if isinstance(operator, str) and self._sweep_calc._op_combo.findText(operator) >= 0:
                self._sweep_calc._op_combo.setCurrentText(operator)
            constant = calculator.get("constant")
            if isinstance(constant, (str, int, float)):
                self._sweep_calc._constant_edit.setText(str(constant))
            for key, spin in (
                ("ratio", self._sweep_calc._ratio_spin),
                ("vbg_step", self._sweep_calc._vbg_step_spin),
                ("vtg_min", self._sweep_calc._vtg_min_spin),
                ("vtg_max", self._sweep_calc._vtg_max_spin),
                ("vbg_min", self._sweep_calc._vbg_min_spin),
                ("vbg_max", self._sweep_calc._vbg_max_spin),
                ("doping_min", self._sweep_calc._doping_min_spin),
                ("doping_max", self._sweep_calc._doping_max_spin),
                ("efield_min", self._sweep_calc._efield_min_spin),
                ("efield_max", self._sweep_calc._efield_max_spin),
                ("vbias", self._sweep_calc._vbias_spin),
            ):
                try:
                    spin.setValue(float(calculator[key]))
                except (KeyError, TypeError, ValueError):
                    pass
            try:
                self._sweep_calc._repeat_spin.setValue(
                    max(1, int(calculator["repeat"]))
                )
            except (KeyError, TypeError, ValueError):
                pass
            if "include_vbias" in calculator:
                self._sweep_calc._include_vbias_chk.setChecked(
                    bool(calculator["include_vbias"])
                )
            if isinstance(calculator.get("bias2"), dict):
                self._sweep_calc._bias2_control.set_settings(calculator["bias2"])
            condition = calculator.get("condition_label")
            if isinstance(condition, str):
                self._sweep_calc._condition_edit.setText(condition)
            if "open" in calculator:
                self._sweep_calc._toggle.setChecked(bool(calculator["open"]))
            self._sweep_calc._recalculate()

        sizes = state.get("splitter_sizes")
        self._fit_workflow_layout()
        saved_orientation = state.get("splitter_orientation", "Horizontal")
        if (saved_orientation == self._splitter.orientation().name
                and isinstance(sizes, list) and len(sizes) == 2):
            try:
                self._splitter.setSizes([max(0, int(v)) for v in sizes])
            except (TypeError, ValueError):
                pass
        sizes = state.get("preview_splitter_sizes")
        if isinstance(sizes, list) and len(sizes) == 2:
            try:
                self._preview_splitter.setSizes([max(0, int(v)) for v in sizes])
            except (TypeError, ValueError):
                pass
        if isinstance(state.get("sequence_expanded"), bool):
            self._sequence_toggle.setChecked(state["sequence_expanded"])
        self._set_inspector_page(state.get("inspector_page"))
        self._update_plan()
        self._refresh_draft_state()
        self._refresh_filename_preview()
        self._reset_batch_history()

    # ── mode ──────────────────────────────────────────────────────────────────

    @Slot(str)
    def _on_mode_changed(self, mode: str):
        # Update tooltip on the combo
        self._mode_combo.setToolTip(LOOP_MODES.get(mode, ""))
        # Update hint label
        hints = {
            "Synchronize": "Outer → inner nesting by row order.  Cartesian product.",
            "Zip":          "All enabled rows stepped together.  Must have equal value counts.",
            "Customized":   "Rows sharing the same Group number are zipped; groups are producted.",
        }
        self._mode_hint.setText(hints.get(mode, ""))
        # Show/hide the Group column
        show_group = (mode == "Customized")
        self._loop_table.setColumnHidden(3, not show_group)
        if hasattr(self, "_draft_badge"):
            self._on_draft_edited()
        else:
            self._refresh_execution_order_table()

    def _draft_loop_groups(self, loop_df=None):
        """Borrow checked group metadata; only a planner needs context dictionaries."""
        if loop_df is None:
            loop_df = _normalize_loop(_read_loop_table(self._loop_table))
        mode = self._mode_combo.currentText()
        stage_profile = (_active_stage_profile() if any(
            enabled and str(parameter).startswith("Stage Position")
            for enabled, parameter in zip(loop_df["Enable"], loop_df["Parameter"])
        ) else None)
        key = (mode, tuple(zip(*(loop_df[col] for col in LOOP_SCHEMA))),
               repr(loop_df.attrs.get("loop_run_positions", {})), stage_profile)
        cached = getattr(self, "_draft_loop_groups_cache", None)
        if cached is None or cached[0] != key:
            groups = _loop_group_combinations(loop_df, mode, metadata_only=True, _normalized=True)
            frozen = tuple(MappingProxyType({
                **group, "parameters": tuple(group["parameters"]),
                "positions": (group["positions"] if isinstance(group["positions"], range)
                              else tuple(group["positions"])),
            }) for group in groups)
            cached = self._draft_loop_groups_cache = (key, frozen)
        return cached[1]

    def _execution_order_entries(self, *, loop_df=None, groups=None) -> List[Dict[str, Any]]:
        try:
            if loop_df is None:
                loop_df = _normalize_loop(_read_loop_table(self._loop_table))
            groups = self._draft_loop_groups(loop_df) if groups is None else groups
            default = _default_execution_order(loop_df, self._mode_combo.currentText(), groups=groups)
            if not self._nested_schedule_enabled and self._mode_combo.currentText() == 'Synchronize' and self._legacy_loop_order:
                priority = {parameter: index for index, parameter in enumerate(self._legacy_loop_order)}
                ordered_groups = [item for item in default if item['kind'] == 'group']
                ordered_groups.sort(key=lambda item: priority.get(item['parameters'][0], len(priority)))
                default = ordered_groups + [item for item in default if item['kind'] != 'group']
            if not self._execution_order and self._current_acquisition_grouping() == "batch_first":
                default = [item for item in default if item["kind"] == "conditions"] + [item for item in default if item["kind"] != "conditions"]
            order = self._execution_order or default
            entries = _normalize_execution_order(order, loop_df, self._mode_combo.currentText(), groups=groups)
            self._execution_order_error = ""
            return entries
        except Exception as exc:
            self._execution_order_error = str(exc)
            return []

    def _refresh_execution_order_table(self, loop_df=None) -> None:
        table = getattr(self, "_execution_order_table", None)
        if table is None:
            return
        if loop_df is None:
            loop_df = _read_loop_table(self._loop_table)
        try:
            groups = self._draft_loop_groups(loop_df)
        except Exception as exc:
            groups, entries = (), []
            self._execution_order_error = str(exc)
        else:
            entries = self._execution_order_entries(loop_df=loop_df, groups=groups)
        by_id = {group["id"]: group for group in groups}
        self._execution_order_hint.setText(getattr(self, "_execution_order_error", "") or "Gate points remain inside Gate conditions - Acquire spectrum is always last")
        captions = []
        for index, entry in enumerate(entries, start=1):
            label = entry["label"]
            if entry["kind"] == "group":
                group = by_id[entry["id"]]
                label = f"Group {group['group']} {'ZIP ' if len(group['parameters']) > 1 else ''}x{len(group['contexts'])}"
            captions.append(f"{index}. {label}")
        if entries == getattr(self, "_displayed_execution_order", None) and table.rowCount() == len(entries):
            for row_i, caption in enumerate(captions):
                item = table.item(row_i, 0)
                if item.text() != caption:
                    item.setText(caption)
            return
        with batch_table_updates(table), QSignalBlocker(table):
            table.setRowCount(0)
            table.setRowCount(len(entries))
            for row_i, entry in enumerate(entries):
                kind = str(entry.get("kind", ""))
                defined = {
                    "group": "Enabled loop rows",
                    "conditions": "Enabled batch rows",
                    "points": "Gate sweep frames",
                }.get(kind, "")
                if kind == "group":
                    group = by_id[entry["id"]]
                    defined = " + ".join(_LOOP_PARAM_DISPLAY.get(param, param).replace(" Angle (deg)", "").replace(" (nm)", "").replace(" (ms)", "").replace(" (EPF)", "") for param in group["parameters"])
                for column, text in enumerate((captions[row_i], defined)):
                    item = QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    table.setItem(row_i, column, item)
                table.item(row_i, 0).setToolTip(entry["label"])
                table.item(row_i, 1).setToolTip(defined)
                table.item(row_i, 0).setData(Qt.ItemDataRole.UserRole, dict(entry))
                cell = QWidget(table)
                row_lay = QHBoxLayout(cell)
                row_lay.setContentsMargins(1, 1, 1, 1)
                row_lay.setSpacing(2)
                up = QPushButton("↑")
                down = QPushButton("↓")
                for button in (up, down):
                    # The application button padding/minimum height is intended
                    # for full-size forms, not controls embedded in table rows.
                    set_style_role(button, 'tableAction')
                    button.ensurePolished()
                    button.setFixedSize(
                        max(38, button.sizeHint().width()),
                        max(26, button.sizeHint().height()),
                    )
                up.setToolTip("Move this level toward the outer loop.")
                down.setToolTip("Move this level toward the acquisition.")
                def can_move(direction: int) -> bool:
                    target = row_i + direction
                    if not (0 <= target < len(entries)):
                        return False
                    candidate = list(entries)
                    candidate[row_i], candidate[target] = candidate[target], candidate[row_i]
                    try:
                        _normalize_execution_order(
                            candidate,
                            loop_df,
                            self._mode_combo.currentText(),
                            groups=groups,
                        )
                        return True
                    except (ValueError, KeyError):
                        return False
                up.setEnabled(can_move(-1))
                down.setEnabled(can_move(1))
                if not up.isEnabled():
                    up.setToolTip("Already the outermost level." if row_i == 0 else "Gate points must remain inside Gate conditions.")
                if not down.isEnabled():
                    down.setToolTip("Acquisition is always last; this is the innermost configurable level." if row_i == len(entries) - 1 else "Gate points must remain inside Gate conditions.")
                up.clicked.connect(lambda _checked=False, i=row_i: self._move_execution_order(i, -1))
                down.clicked.connect(lambda _checked=False, i=row_i: self._move_execution_order(i, 1))
                row_lay.addWidget(up)
                row_lay.addWidget(down)
                table.setCellWidget(row_i, 2, cell)
                table.setRowHeight(row_i, max(32, cell.sizeHint().height() + 2))
        self._displayed_execution_order = entries

    def _reset_execution_order(self) -> None:
        self._execution_order = _default_execution_order(
            _normalize_loop(_read_loop_table(self._loop_table)), self._mode_combo.currentText()
        )
        self._nested_schedule_enabled = True
        self._on_draft_edited()

    def _move_execution_order(self, row_i: int, delta: int) -> None:
        entries = self._execution_order_entries()
        target = int(row_i) + int(delta)
        if not (0 <= row_i < len(entries) and 0 <= target < len(entries)):
            return
        candidate = list(entries)
        candidate[row_i], candidate[target] = candidate[target], candidate[row_i]
        try:
            candidate = _normalize_execution_order(
                candidate, _normalize_loop(_read_loop_table(self._loop_table)), self._mode_combo.currentText()
            )
        except ValueError:
            return
        self._execution_order = candidate
        self._nested_schedule_enabled = True
        self._on_draft_edited()
        # Keep the moved level selected and visible so a reorder gives clear
        # feedback even when the editor is scrolled to a later row.
        table = self._execution_order_table
        if 0 <= target < table.rowCount():
            table.selectRow(target)
            table.scrollTo(
                table.model().index(target, 0),
                QAbstractItemView.ScrollHint.EnsureVisible,
            )

    def _current_acquisition_grouping(self) -> str:
        value = self._acquisition_group_combo.currentData()
        return str(value) if value in ACQUISITION_GROUPINGS else "loop_first"

    def _set_acquisition_grouping(self, grouping: str) -> None:
        index = self._acquisition_group_combo.findData(grouping)
        if index >= 0:
            self._acquisition_group_combo.setCurrentIndex(index)

    @Slot()
    def _on_acquisition_order_changed(self, *_args):
        if hasattr(self, "_measurement_order_indicator"):
            loop = (
                '<span style="color:#6D28D9; font-weight:700;">LOOP SETTING</span>'
            )
            batch = (
                '<span style="color:#1D4ED8; font-weight:700;">BATCH ROW</span>'
            )
            if self._current_acquisition_grouping() == "batch_first":
                order = f"{batch} &nbsp;→&nbsp; {loop}"
                explanation = "finish all loop settings for one batch row"
            else:
                order = f"{loop} &nbsp;→&nbsp; {batch}"
                explanation = "finish all batch rows for one loop setting"
            self._measurement_order_indicator.setText(
                f"<b>Execution grouping:</b> {order}"
                f'<span style="color:#6B7280;"> &nbsp;({explanation})</span>'
            )
        if hasattr(self, "_draft_badge"):
            self._on_draft_edited()

    # ── table helpers ─────────────────────────────────────────────────────────

    @Slot(bool)
    def _on_calculator_expanded(self, expanded: bool):
        """Reflow inside the workflow scroller without resizing the window."""
        self._workflow_layout.invalidate()
        self._workflow_content.updateGeometry()
        self._workflow_scroll.viewport().update()
        QTimer.singleShot(
            0,
            self,
            lambda expanded=bool(expanded): self._finish_workflow_reflow(expanded),
        )

    def _finish_workflow_reflow(self, expanded: bool):
        self._workflow_layout.activate()
        self._workflow_content.updateGeometry()
        target = self._batch_table
        self._workflow_scroll.ensureWidgetVisible(target, 0, 10)

    def _build_batch_actions(self):
        menu = QMenu(self._batch_actions_btn)
        menu.setToolTipsVisible(True)

        def add_action(
            label: str,
            callback,
            *,
            tooltip: str = "",
            shortcut=None,
            target_menu: Optional[QMenu] = None,
        ) -> QAction:
            action = QAction(label, self)
            action.triggered.connect(callback)
            if tooltip:
                action.setToolTip(tooltip)
                action.setStatusTip(tooltip)
            if shortcut is not None:
                action.setShortcuts(shortcut)
                action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            (target_menu or menu).addAction(action)
            return action

        edit_menu = menu.addMenu("Edit")
        edit_menu.setToolTipsVisible(True)
        self._batch_undo_action = add_action(
            "Undo Batch Edit",
            self._undo_batch_edit,
            tooltip="Restore the previous batch-table state.",
            shortcut=QKeySequence.StandardKey.Undo,
            target_menu=edit_menu,
        )
        self._batch_redo_action = add_action(
            "Redo Batch Edit",
            self._redo_batch_edit,
            tooltip="Reapply the most recently undone batch-table edit.",
            shortcut=QKeySequence.StandardKey.Redo,
            target_menu=edit_menu,
        )
        edit_menu.addSeparator()
        self._batch_copy_action = add_action(
            "Copy Selected Rows",
            self._copy_batch_rows,
            tooltip="Copy all selected rows to the internal row clipboard.",
            shortcut=QKeySequence.StandardKey.Copy,
            target_menu=edit_menu,
        )
        self._batch_paste_action = add_action(
            "Paste Rows Below",
            self._paste_batch_rows,
            tooltip="Paste copied rows below the selection, or append them.",
            shortcut=QKeySequence.StandardKey.Paste,
            target_menu=edit_menu,
        )
        self._batch_duplicate_action = add_action(
            "Duplicate Selected Row",
            self._duplicate_batch_row,
            tooltip="Insert an exact copy below the selected row.",
            target_menu=edit_menu,
        )
        self._batch_rev_action = add_action(
            "Create Rev Sweep",
            self._create_rev_batch_row,
            tooltip="Duplicate the row, swap start/stop values, and append _Rev.",
            target_menu=edit_menu,
        )
        run_menu = menu.addMenu("Rows to Run")
        run_menu.setToolTipsVisible(True)
        self._batch_enable_selected_action = add_action(
            "Enable Selected Rows",
            lambda: self._set_selected_rows_run_state(True),
            target_menu=run_menu,
        )
        self._batch_disable_selected_action = add_action(
            "Disable Selected Rows",
            lambda: self._set_selected_rows_run_state(False),
            target_menu=run_menu,
        )
        self._batch_only_selected_action = add_action(
            "Enable Only Selected Rows",
            self._run_only_selected_rows,
            tooltip="Enable selected rows and disable every other row.",
            target_menu=run_menu,
        )
        self._batch_enable_all_action = add_action(
            "Enable All Rows",
            lambda: self._set_all_rows_run_state(True),
            target_menu=run_menu,
        )
        self._batch_disable_all_action = add_action(
            "Disable All Rows",
            lambda: self._set_all_rows_run_state(False),
            target_menu=run_menu,
        )
        arrange_menu = menu.addMenu("Arrange and Clean Up")
        arrange_menu.setToolTipsVisible(True)
        self._batch_move_top_action = add_action(
            "Move Selected Rows to Top",
            lambda: self._move_batch_row_to_edge(top=True),
            target_menu=arrange_menu,
        )
        self._batch_move_bottom_action = add_action(
            "Move Selected Rows to Bottom",
            lambda: self._move_batch_row_to_edge(top=False),
            target_menu=arrange_menu,
        )
        self._batch_delete_disabled_action = add_action(
            "Delete Disabled Rows",
            self._delete_disabled_batch_rows,
            target_menu=arrange_menu,
        )
        repeat_menu = menu.addMenu("Quick Repeat")
        repeat_menu.setToolTipsVisible(True)
        self._batch_repeat_selected_action = add_action(
            "Set Repeat for Selected Rows…",
            lambda: self._prompt_batch_repeat(selected=True),
            tooltip="Set one repeat count for the selected batch rows.",
            target_menu=repeat_menu,
        )
        self._batch_repeat_all_action = add_action(
            "Set Repeat for All Rows…",
            lambda: self._prompt_batch_repeat(selected=False),
            tooltip="Set one repeat count for every batch row.",
            target_menu=repeat_menu,
        )
        tools_menu = menu.addMenu("Sweep Tools")
        tools_menu.setToolTipsVisible(True)
        self._batch_auto_frames_action = add_action(
            "Auto Frames for Selected",
            self._auto_frames_for_selected_rows,
            tooltip="Set the minimum frame count that satisfies the max jump/step.",
            target_menu=tools_menu,
        )
        self._batch_validate_action = add_action(
            "Validate All Rows",
            self._show_batch_validation,
            tooltip="Check conditions, labels, numeric values, frames, and safe jumps.",
            target_menu=tools_menu,
        )

        self._batch_actions_menu = menu
        self._batch_actions_btn.setMenu(menu)
        self._batch_table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._batch_table.customContextMenuRequested.connect(
            lambda pos: menu.popup(self._batch_table.viewport().mapToGlobal(pos))
        )
        # Shortcut actions must also be attached to the table after grouping.
        for action in (self._batch_undo_action, self._batch_redo_action,
                       self._batch_copy_action, self._batch_paste_action):
            self._batch_table.addAction(action)

    def _refresh_tables(self):
        _populate_loop_table(self._loop_table, self._loop_src)
        self._loop_selection_sync_key = None
        _populate_batch_table(self._batch_table, self._batch_src)
        # Reapply mode (column visibility may have changed)
        self._on_mode_changed(self._mode_combo.currentText())
        self._connect_loop_param_signals()
        self._reset_batch_history()
        self._update_filename_preview()

    def _batch_snapshot(self) -> pd.DataFrame:
        return _read_batch_table(self._batch_table)

    def _reset_batch_history(self):
        if not hasattr(self, "_batch_table"):
            return
        self._batch_history = [self._batch_snapshot()]
        self._batch_history_index = 0
        self._update_batch_row_buttons()

    def _record_batch_history(self):
        if self._batch_history_restoring:
            return
        snapshot = self._batch_snapshot()
        if (
            0 <= self._batch_history_index < len(self._batch_history)
            and snapshot.equals(self._batch_history[self._batch_history_index])
        ):
            self._update_batch_action_states()
            return
        self._batch_history = self._batch_history[: self._batch_history_index + 1]
        self._batch_history.append(snapshot)
        if len(self._batch_history) > 50:
            self._batch_history.pop(0)
        self._batch_history_index = len(self._batch_history) - 1
        self._update_batch_action_states()

    def _restore_batch_history(self, index: int):
        if not (0 <= index < len(self._batch_history)):
            return
        selected = self._selected_batch_rows()
        # Ctrl-deselecting keeps a current cell even with no selected rows.
        # Undo should retain that location instead of falling back to row 0.
        preferred_row = selected[0] if selected else max(0, self._batch_table.currentRow())
        snapshot = self._batch_history[index]
        self._batch_history_restoring = True
        try:
            bias2_changed = self._restore_batch_values(snapshot)
            self._batch_history_index = index
            if self._batch_table.rowCount():
                self._batch_table.selectRow(
                    min(preferred_row, self._batch_table.rowCount() - 1)
                )
        finally:
            self._batch_history_restoring = False
        self._update_batch_row_buttons()
        if bias2_changed:
            _configure_batch_table_columns(self._batch_table)
        table = self._batch_table
        # All changed cells now match the target snapshot. Its listeners only
        # read the draft or restore display roles during this refresh.
        table._batch_read_snapshot = snapshot
        try:
            self._on_batch_draft_edited()
        finally:
            del table._batch_read_snapshot

    @_coalesce_batch_updates
    def _restore_batch_values(self, snapshot):
        """Undo only the changed row span, retaining all unaffected cell items."""
        table = self._batch_table
        before = _frame_records(_read_batch_table(table))
        after = _frame_records(snapshot)
        first = 0
        while first < min(len(before), len(after)) and before[first] == after[first]:
            first += 1
        tail = 0
        while (tail < min(len(before), len(after)) - first
               and before[len(before) - tail - 1] == after[len(after) - tail - 1]):
            tail += 1
        old_count, new_count = len(before) - first - tail, len(after) - first - tail
        blocked = table.blockSignals(True)
        updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            if old_count > new_count:
                table.model().removeRows(first + new_count, old_count - new_count)
            elif new_count > old_count:
                table.model().insertRows(first + old_count, new_count - old_count)
            for row in range(first, first + new_count):
                for column, name in enumerate(BATCH_SCHEMA):
                    value = after[row][name]
                    item = table.item(row, column)
                    if item is None:
                        table.setItem(row, column, _make_batch_table_item(name, value))
                    elif name in _BATCH_BOOL_COLUMNS:
                        checked = Qt.CheckState.Checked if value else Qt.CheckState.Unchecked
                        if item.checkState() != checked:
                            item.setCheckState(checked)
                    elif item.text() != value:
                        item.setText(value)
        finally:
            table.blockSignals(blocked)
            table.setUpdatesEnabled(updates)
        return old_count != new_count or any(
            before[row]["bias2_mode"] != after[row]["bias2_mode"]
            for row in range(first, first + new_count)
        )

    @Slot()
    def _undo_batch_edit(self):
        self._restore_batch_history(self._batch_history_index - 1)

    @Slot()
    def _redo_batch_edit(self):
        self._restore_batch_history(self._batch_history_index + 1)

    @_batch_read_transaction
    def _commit_batch_change(self):
        self._record_batch_history()
        self._on_batch_draft_edited()

    def _when_names_for_loop(self, loop_df: pd.DataFrame) -> set[str]:
        names: set[str] = set()
        for enabled, param in zip(loop_df.get("Enable", ()), loop_df.get("Parameter", ())):
            if not _to_bool(enabled):
                continue
            full, short = _param_to_expr_name(str(param))
            names.update(name for name in (full, short) if name)
        return names

    def _validate_when_rows(
        self,
        loop_df: pd.DataFrame,
        batch_df: pd.DataFrame,
        *,
        mark_cells: bool = False,
    ) -> List[Tuple[int, str]]:
        names = self._when_names_for_loop(loop_df)
        errors: List[Tuple[int, str]] = []
        runs = batch_df["Run"].tolist() if "Run" in batch_df else itertools.repeat(True)
        conditions = batch_df["When"].tolist() if "When" in batch_df else itertools.repeat("")
        for row, (enabled, condition) in enumerate(itertools.islice(zip(runs, conditions), len(batch_df))):
            if _to_bool(enabled):
                error = validate_when_expression(condition, names)
                if error:
                    errors.append((row, error))
        if mark_cells:
            table = self._batch_table
            when_column = BATCH_SCHEMA.index("When")
            invalid_rows = {row for row, _error in errors}
            with QSignalBlocker(table):
                for item in list(getattr(self, "_batch_error_items", {}).values()):
                    if isValid(item) and item.column() == when_column and item.row() not in invalid_rows:
                        self._mark_batch_draft_error(item, "")
                for row, error in errors:
                    item = table.item(row, when_column)
                    if item is not None:
                        self._mark_batch_draft_error(item, f"Invalid When condition: {error}")
        return errors

    def _draft_frames(self, loop_df=None) -> Tuple[pd.DataFrame, pd.DataFrame]:
        return (
            _normalize_loop(_read_loop_table(self._loop_table) if loop_df is None else loop_df),
            _normalize_batch(_read_batch_table(self._batch_table)),
        )

    def _draft_change_reasons(self, draft_frames=None) -> List[str]:
        """Return stable operator-facing reasons for pending plan changes."""
        reasons: List[str] = []
        try:
            loop_df, batch_df = draft_frames if draft_frames is not None else self._draft_frames()
            if (not loop_df.equals(self._loop_src) and not loop_df.equals(_normalize_loop(self._loop_src))
                    and not loop_df.reset_index(drop=True).equals(_canonical_loop_order(_normalize_loop(self._loop_src)))):
                reasons.append("Loop variables changed")
            if loop_df.attrs.get("loop_run_positions", {}) != self._loop_src.attrs.get("loop_run_positions", {}):
                reasons.append("Run selection changed")
            if not batch_df.equals(self._batch_src) and not batch_df.equals(_normalize_batch(self._batch_src)):
                reasons.append("Gate conditions changed")
        except Exception:
            reasons.append("Plan tables changed")

        order_changed = (
            self._mode_combo.currentText() != self._applied_mode
            or self._current_acquisition_grouping() != self._applied_acquisition_grouping
            or bool(self._nested_schedule_enabled) != bool(self._applied_execution_order)
        )
        if self._nested_schedule_enabled and self._applied_execution_order:
            try:
                order_changed = order_changed or (
                    self._execution_order_entries(loop_df=loop_df)
                    != [dict(item) for item in self._applied_execution_order]
                )
            except Exception:
                order_changed = True
        if order_changed:
            reasons.append("Execution order changed")
        return reasons

    @staticmethod
    def _mark_draft_error(item: QTableWidgetItem, message: str) -> None:
        # Save only the roles we override, so repairing an input restores any
        # existing relevance styling and help text. Call with signals blocked.
        role = Qt.ItemDataRole.UserRole + 91
        original = item.data(role)
        if message:
            if original is None:
                item.setData(role, [item.data(Qt.ItemDataRole.BackgroundRole), item.toolTip()])
            item.setBackground(QColor("#fde8e7"))
            item.setToolTip(message)
        elif original is not None:
            item.setData(Qt.ItemDataRole.BackgroundRole, original[0])
            item.setToolTip(original[1])
            item.setData(role, None)

    def _mark_batch_draft_error(self, item, message):
        marked = getattr(self, "_batch_error_items", None)
        if marked is None:
            marked = self._batch_error_items = {}
        if message:
            self._mark_draft_error(item, message)
            marked[id(item)] = item
        elif id(item) in marked:
            self._mark_draft_error(item, "")
            marked.pop(id(item), None)

    def _draft_validation_issues(self, loop_df=None) -> List[str]:
        """Validate the draft without interrupting editing with dialogs."""
        if loop_df is None:
            loop_df = _read_loop_table(self._loop_table)
        batch_df = _read_batch_table(self._batch_table)
        issues: List[str] = []
        # Valid cells have no error roles to restore. Retain item identity so
        # reordering also moves its error, and ignore items deleted by undo.
        blocked = self._batch_table.blockSignals(True)
        try:
            for item in getattr(self, "_batch_error_items", {}).values():
                if isValid(item):
                    self._mark_draft_error(item, "")
            self._batch_error_items = {}
        finally:
            self._batch_table.blockSignals(blocked)
        issues.extend(
            f"Batch row {row + 1}: {error}"
            for row, error in self._validate_when_rows(
                loop_df, batch_df, mark_cells=True
            )
        )

        table = self._batch_table
        signals_were_blocked = table.blockSignals(True)
        try:
            for row_index, row in enumerate(_frame_records(batch_df)):
                if not _to_bool(row.get("Run", True)):
                    continue
                row_number = int(row_index) + 1

                def mark(column: str, message: str) -> None:
                    column_index = BATCH_SCHEMA.index(column)
                    item = table.item(int(row_index), column_index)
                    if item is not None:
                        self._mark_batch_draft_error(item, message)

                label = str(row.get("condition_label", "")).strip()
                if not label:
                    message = f"Batch row {row_number}: enter a condition label."
                    issues.append(message)
                    mark("condition_label", message)
                for name in ("repeat", "frames"):
                    raw = str(row.get(name, "")).strip()
                    try:
                        value = int(raw)
                        valid = value >= 1
                    except (TypeError, ValueError):
                        valid = False
                    if not valid:
                        message = f"Batch row {row_number}: {name} must be a positive integer."
                        issues.append(message)
                        mark(name, message)
                for name in ("Vbg_start", "Vbg_stop", "Vtg_start", "Vtg_stop"):
                    number = _safe_float(row.get(name))
                    if number is None or not math.isfinite(number):
                        message = f"Batch row {row_number}: {name} must be numeric."
                        issues.append(message)
                        mark(name, message)
                for name in ("Vbias_start", "Vbias_stop", "Vbias2_start", "Vbias2_stop", "bias2_offset_v"):
                    raw = str(row.get(name, "")).strip()
                    number = _safe_float(raw)
                    if raw and (number is None or not math.isfinite(number)):
                        message = f"Batch row {row_number}: {name} must be numeric or blank."
                        issues.append(message)
                        mark(name, message)
        finally:
            table.blockSignals(signals_were_blocked)

        table = self._loop_table
        signals_were_blocked = table.blockSignals(True)
        try:
            cells = _loop_record_cells(table)
            paired = _has_andor_column(table) and not table.isColumnHidden(_ANDOR_COLUMN)
            for table_row in range(table.rowCount()):
                for column in (2, 3, _ANDOR_COLUMN):
                    item = table.item(table_row, column)
                    if item is not None:
                        self._mark_draft_error(item, "")
            for record_index, row in enumerate(_frame_records(loop_df)):
                row_index, value_column = cells[record_index] if record_index < len(cells) else (record_index, 2)
                if not row["Enable"]:
                    continue
                andor_item = table.item(int(row_index), _ANDOR_COLUMN) if paired else None
                if (value_column == 2 and row["Parameter"] in _ANDOR_TWINS
                        and _extra_twins(table) is _ANDOR_TWINS and andor_item is not None and not andor_item.text().strip()):
                    message = f"Loop row {row_index + 1}: enter the Andor value."
                    issues.append(message)
                    self._mark_draft_error(andor_item, message)
                try:
                    values = _parse_values(str(row["Values"]), str(row["Parameter"]))
                    # Numeric parsing already rejects nonfinite values; repeating
                    # a Python/NumPy check here walks long arrays on every edit.
                    valid_values = bool(values)
                    value_error = 'enter valid numeric values.'
                    if row["Parameter"] == _SETUP_PARAM and values:
                        station_issue = _scan_station_issue(values)
                        if station_issue:
                            valid_values, value_error = False, station_issue
                except ValueError as exc:
                    valid_values, value_error = False, str(exc)
                if not valid_values:
                    message = f"Loop row {row_index + 1}: {value_error}"
                    issues.append(message)
                    self._mark_draft_error(table.item(int(row_index), value_column), message)
                if value_column == 2 and self._mode_combo.currentText() == "Customized":
                    item = table.item(int(row_index), 3)
                    try:
                        valid = int(item.text()) >= 1
                    except (ValueError, AttributeError):
                        valid = False
                    if not valid:
                        message = f"Loop row {row_index + 1}: Group must be a positive integer."
                        issues.append(message)
                        if item is not None:
                            self._mark_draft_error(item, message)
        finally:
            table.blockSignals(signals_were_blocked)

        try:
            # Validate the independent groups without expanding their Cartesian
            # product on every keystroke. The preview resolves a valid draft once.
            groups = self._draft_loop_groups(loop_df)
            _validate_plan_budget(
                _plan_context_count(groups), batch_df, nested=self._nested_schedule_enabled,
            )
        except Exception as exc:
            issues.append(f"Plan: {exc}")
            if getattr(self, "_execution_order_error", ""):
                set_style_role(self._execution_order_hint, 'text', tone='danger', size='caption')
        else:
            set_style_role(self._execution_order_hint, 'text', tone='muted', size='caption')
            if self._nested_schedule_enabled:
                try:
                    _normalize_execution_order(
                        self._execution_order, loop_df, self._mode_combo.currentText(), groups=groups
                    )
                except Exception as exc:
                    message = f'Execution order: {exc}. Click "Reset order", review the rebuilt order, then click "Apply plan".'
                    issues.append(message)
                    self._order_reset_required = message
                    self._execution_order_hint.setText(message)
                    set_style_role(self._execution_order_hint, 'text', tone='danger', size='caption')
        return issues

    def _draft_is_different(self) -> bool:
        return bool(self._draft_change_reasons() or getattr(self, "_draft_issues", []))

    @Slot()
    def _on_draft_edited(self, *_args):
        self._filename_selection_independent = False
        self._sync_setup_value_editors()
        self._update_loop_row_buttons()
        self._refresh_draft_state(refresh_order=True)
        self._update_filename_preview()

    def _on_batch_draft_edited(self):
        # Batch values cannot change loop editors or execution-order levels.
        # Keep those controls intact while validating and resolving the new
        # draft through the same synchronous safety/readiness path.
        self._filename_selection_independent = False
        self._refresh_draft_state()
        self._update_filename_preview()

    @Slot()
    def _on_metadata_edited(self, *_args):
        # Text remains live in the source editor and Run validates it afresh.
        # Only derived presentation waits for the already coalesced preview.
        self._metadata_readiness_pending = True
        self._run_btn.setEnabled(False)
        self._update_filename_preview()

    @Slot()
    def _refresh_pending_previews(self):
        if self._metadata_readiness_pending:
            self._metadata_readiness_pending = False
            # Metadata cannot change loop/When validity; hardware admission is
            # still checked now, and independently again by Run.
            self._refresh_readiness(validation_issues=getattr(self, "_draft_issues", []))
        self._refresh_filename_preview()

    @Slot(float)
    def _cache_preview_power(self, power_w: float):
        try:
            self._last_power_uw = float(power_w) * 1e6
        except (TypeError, ValueError):
            self._last_power_uw = None
        # Filenames use a fresh reading after setting each acquisition's
        # conditions. Monitor readbacks cannot change their PowerPending
        # placeholder, and rebuilding the draft here blocks active typing.

    @Slot()
    def _on_discard(self):
        self._loop_run_selections = LoopRunSelections(self._applied_loop_run_selections)
        self._loop_selection_sync_key = None
        self._mode_combo.blockSignals(True)
        self._mode_combo.setCurrentText(self._applied_mode)
        self._mode_combo.blockSignals(False)
        self._acquisition_group_combo.blockSignals(True)
        self._set_acquisition_grouping(self._applied_acquisition_grouping)
        self._acquisition_group_combo.blockSignals(False)
        self._refresh_tables()
        self._execution_order = [dict(item) for item in (self._applied_execution_order or [])] or None
        self._nested_schedule_enabled = bool(self._applied_execution_order)
        self._legacy_loop_order = list(self._applied_legacy_loop_order)
        self._refresh_execution_order_table()
        self._on_mode_changed(self._applied_mode)
        self._on_acquisition_order_changed()
        self._refresh_draft_state()
        self._refresh_filename_preview()

    @_batch_read_transaction
    def _refresh_draft_state(self, *, refresh_readiness: bool = True, refresh_order: bool = False):
        if not hasattr(self, "_draft_badge"):
            return
        self._sync_loop_run_selectors()
        loop_df = _read_loop_table(self._loop_table)
        if refresh_order:
            self._refresh_execution_order_table(loop_df)
        self._order_reset_required = ""
        try:
            validation_issues = self._draft_validation_issues(loop_df)
        except Exception as exc:
            validation_issues = [str(exc)]
        self._draft_issues = validation_issues
        self._order_reset_notice.setText(self._order_reset_required)
        self._order_reset_notice.setVisible(bool(self._order_reset_required))
        try:
            draft_frames = self._draft_frames(loop_df)
        except Exception:
            draft_frames = None
        reasons = self._draft_change_reasons(draft_frames)
        self._tables_dirty = bool(reasons or validation_issues)

        if validation_issues:
            self._draft_badge.setText("Invalid draft")
            self._draft_detail_lbl.setText(validation_issues[0])
            self._draft_detail_lbl.setToolTip("\n".join(validation_issues))
            set_style_role(self._draft_detail_lbl, 'text', tone='danger', size='caption')
            set_style_role(self._draft_badge, 'badge', tone='danger')
        elif self._tables_dirty:
            reason_text = "Pending: " + " · ".join(reasons or ["Plan changed"])
            # Keep the compact badge text stable for existing integrations;
            # the adjacent detail label carries the specific pending reason.
            self._draft_badge.setText("Unapplied changes")
            self._draft_detail_lbl.setText(reason_text)
            self._draft_detail_lbl.setToolTip(reason_text)
            set_style_role(self._draft_detail_lbl, 'text', tone='warning', size='caption')
            set_style_role(self._draft_badge, 'badge', tone='warning')
        else:
            self._draft_badge.setText("Plan applied")
            self._draft_detail_lbl.setText("")
            self._draft_detail_lbl.setToolTip("")
            set_style_role(self._draft_badge, 'badge', tone='success')
        self._draft_detail_lbl.setVisible(bool(self._draft_detail_lbl.text()))
        running = bool(self._run_thread and self._run_thread.isRunning())
        self._apply_btn.setEnabled(self._tables_dirty and not validation_issues and not running
                                   and not getattr(self, "_plan_apply_pending", False))
        self._discard_btn.setEnabled(self._tables_dirty)
        if refresh_readiness:
            self._refresh_readiness(validation_issues=validation_issues)
            self._refresh_sequence_preview(draft_frames)

    def _refresh_sequence_preview(self, draft_frames=None) -> None:
        """Render the editable draft when valid; otherwise explain applied data."""
        if not hasattr(self, "_tree"):
            return
        if getattr(self, "_plan_apply_pending", False):
            return
        if self._run_thread and self._run_thread.isRunning():
            self._refresh_detector_wavelength_advice()
            return
        if not self._tables_dirty:
            self._draft_preview_key = None
            if (self._tree._last_plan or {}).get("preview_state") != "Applied sequence":
                self._show_applied_sequence()
            self._refresh_detector_wavelength_advice()
            return
        unavailable = "Applied sequence · draft unavailable"
        try:
            if getattr(self, "_draft_issues", []):
                raise ValueError(self._draft_issues[0])
            loop_df, batch_df = draft_frames if draft_frames is not None else self._draft_frames()
            mode = self._mode_combo.currentText()
            grouping = self._current_acquisition_grouping()
            context_count = _plan_context_count(self._draft_loop_groups(loop_df))
            count = context_count * sum(
                max(int(repeats), 1) * max(int(frames), 1)
                for enabled, repeats, frames in zip(batch_df["Run"], batch_df["repeat"], batch_df["frames"])
                if enabled
            )
            if context_count > _LIVE_DRAFT_SPECTRA_LIMIT or count > _LIVE_DRAFT_SPECTRA_LIMIT:
                unavailable = "Applied sequence · apply to preview large draft"
                raise ValueError(f"Live draft preview is limited to {_LIVE_DRAFT_SPECTRA_LIMIT:,} potential spectra.")
            key = repr((
                _frame_records(loop_df), _frame_records(batch_df),
                mode, grouping, self._nested_schedule_enabled, self._execution_order,
                self._legacy_loop_order, self._loop_run_selections.positions(),
            ))
            if key == getattr(self, "_draft_preview_key", None):
                self._refresh_detector_wavelength_advice()
                return
            seq, batch, total, schedule = _build_plan(
                loop_df,
                batch_df,
                mode=mode,
                acquisition_grouping=grouping,
                parameter_order=self._legacy_loop_order if not self._nested_schedule_enabled else None,
                include_schedule=True,
                _include_legacy_schedule=not self._nested_schedule_enabled,
                _normalized=True,
            )
            if self._nested_schedule_enabled:
                schedule = _build_nested_execution_schedule(
                    loop_df,
                    batch_df,
                    mode=mode,
                    execution_order=self._execution_order,
                    _normalized=True,
                )
                total = _count_logical_streams(schedule)
            draft_param_order = [
                str(param)
                for param in loop_df.loc[loop_df["Enable"], "Parameter"].tolist()
                if str(param).strip()
            ]
            self._tree.update_plan(
                seq,
                batch,
                done=0,
                total_acq=total,
                param_order=draft_param_order or self._tree_param_order(),
                acquisition_schedule=schedule,
                prepared_sequence_index=self._prepared_sequence_index_for(schedule),
                acquisition_grouping=grouping,
                loop_definition=loop_df,
                loop_mode=mode,
                run_outcome="idle",
                preview_state="Draft sequence",
            )
        except Exception as exc:
            # The applied plan remains the only runnable plan while the draft
            # is invalid.  Its label makes that distinction explicit in both
            # compact and full sequence views.
            self._draft_preview_key = None
            if (self._tree._last_plan or {}).get("preview_state") != unavailable:
                self._show_applied_sequence(unavailable)
            self._tree.setToolTip(str(exc))
        else:
            self._draft_preview_key = key
            self._tree.setToolTip("")
        self._refresh_detector_wavelength_advice()

    def _refresh_detector_wavelength_advice(self):
        from ui.detector_wavelength_advice import sequence_wavelength_warning
        preview = getattr(self._tree, '_last_plan', None) or {}
        state = preview.get('preview_state', '')
        schedule = preview.get('acquisition_schedule', [])
        identity = getattr(self._lf6, 'identity', {})
        key = (state, repr(identity), cfg.lf6.center_nm)
        cached = getattr(self, '_detector_advice_cache', None)
        if cached is not None and cached[0] is schedule and cached[1] == key:
            return
        if 'draft unavailable' in state or 'apply to preview large draft' in state:
            message = 'Detector wavelength check pending: resolve the draft and Apply to check its measurement combinations.'
        else:
            wavelength_contexts = getattr(self, '_plan_wavelength_contexts_cache', None)
            contexts = (wavelength_contexts[1]
                        if wavelength_contexts is not None and wavelength_contexts[0] is schedule
                        else (task['ctx'] for task in schedule))
            message = sequence_wavelength_warning(
                _detector_wavelength_contexts(contexts), identity, cfg.lf6.center_nm)
            if message:
                message = 'Detector wavelength reminder\n' + message
        self._detector_warning_lbl.setText(message)
        self._detector_warning_lbl.setToolTip(message)
        self._detector_warning_lbl.setVisible(bool(message))
        self._detector_advice_cache = (schedule, key)

    def _show_applied_sequence(self, preview_state="Applied sequence") -> None:
        self._tree.update_plan(
            self._final_seq, self._df_batch,
            done=self._done_acq, total_acq=self._total_acq,
            current_seq_i=self._current_seq_i,
            current_label=self._current_label,
            current_rep_i=self._current_rep_i,
            current_frame_i=self._current_frame_i,
            current_frame_total=self._current_frame_total,
            completed_points=self._done_frames,
            param_order=self._tree_param_order(),
            acquisition_schedule=self._acquisition_schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(self._acquisition_schedule),
            acquisition_grouping=self._applied_acquisition_grouping,
            loop_definition=self._loop_src, loop_mode=self._applied_mode,
            run_outcome=self._run_outcome, preview_state=preview_state,
        )
        self._tree.setToolTip("")

    def _readiness_issues(
        self,
        when_errors: Optional[List[Tuple[int, str]]] = None,
        validation_issues: Optional[List[str]] = None,
    ) -> List[str]:
        if getattr(self, "_plan_apply_pending", False):
            return ["Building sequence…"]
        issues: List[str] = []
        if validation_issues is not None:
            issues.extend(validation_issues)
        elif self._tables_dirty:
            issues.extend(getattr(self, "_draft_issues", []))
        else:
            if when_errors is None:
                when_errors = self._validate_when_rows(
                    self._loop_src, self._batch_src, mark_cells=not self._tables_dirty
                )
            if when_errors:
                row, error = when_errors[0]
                prefix = f"Batch row {row + 1}: " if row >= 0 else ""
                issues.append(prefix + error)
        if self._tables_dirty:
            issues.append("Apply or discard the plan changes before running (tables or execution order).")
        if self._tables_dirty:
            return issues
        run_meta = self._current_run_meta(include_executed_plan=False)
        if not run_meta["device_id"].strip():
            issues.append("Sample ID is required.")
        if not run_meta["temperature"].strip():
            issues.append("Temperature is required.")
        if not self._selected_filename_parts():
            issues.append("At least one filename part is required.")
        if not self._lf6 or not self._lf6.is_connected:
            issues.append("LF6 is not connected or in mock mode.")
        requirements = getattr(self, "_plan_readiness_cache", None)
        if requirements is None or requirements[0] is not self._acquisition_schedule:
            requirements = (
                self._acquisition_schedule,
                _required_smu_roles(self._final_seq, self._df_batch, self._acquisition_schedule),
                _required_optical_axes(self._final_seq, self._acquisition_schedule),
                _requested_setups(self._acquisition_schedule),
            )
            self._plan_readiness_cache = requirements
        issues.extend(_setup_readiness_issues(self._lf6, self._acquisition_schedule, requirements[3]))
        required_smu_roles = requirements[1]
        issues.extend(_smu_readiness_issues(self._smu, required_smu_roles))
        issues.extend(
            _optical_readiness_issues(
                self._rot,
                self._stage,
                requirements[2],
            )
        )
        if self._hardware_incident_active:
            issues.append("Reconnect the SMUs after the hardware fault.")
        if (
            not self._final_seq
            or self._df_batch.empty
            or not self._acquisition_schedule
            or self._total_acq <= 0
        ):
            issues.append("The applied plan has no runnable acquisitions.")
        if any(
            _to_bool(row.get("MeasurePower", False))
            for _, row in self._df_batch.iterrows()
        ) and (not self._pm or not self._pm.is_connected):
            issues.append("MeasurePower requires a connected PM100D.")
        limit = float(self._safe_jump_spin.value())
        cached = getattr(self, "_readiness_jump_cache", None)
        if cached is None or cached[0] is not self._acquisition_schedule or cached[1] != limit:
            cached = (self._acquisition_schedule, limit, _validate_safe_jumps(
                self._final_seq, self._df_batch, limit, self._acquisition_schedule,
            ))
            self._readiness_jump_cache = cached
        jump_issues = cached[2]
        if jump_issues:
            issues.append(jump_issues[0])
        return issues

    @Slot()
    @Slot()
    def _refresh_readiness(self, *_args, when_errors=None, validation_issues=None):
        if not hasattr(self, "_readiness_lbl"):
            return
        if getattr(self, "_plan_apply_pending", False):
            self._readiness_lbl.setText("Building sequence…")
            self._readiness_lbl.setToolTip("Preparing and checking the requested sequence.")
            set_style_role(self._readiness_lbl, 'message', tone='warning')
            self._run_btn.setEnabled(False)
            self._apply_btn.setEnabled(False)
            return
        running = bool(self._run_thread and self._run_thread.isRunning())
        # The selector cache includes run state. Refresh it before the running
        # branch returns, so start/finish transitions lock and restore selectors
        # even when no table cell was edited during the run.
        self._sync_loop_run_selectors()
        if running:
            self._update_loop_row_buttons()
            self._readiness_lbl.setText("Running the applied plan.")
            set_style_role(self._readiness_lbl, 'message', tone='warning')
            self._run_btn.setEnabled(False)
            self._apply_btn.setEnabled(False)
            self._readiness_lbl.setToolTip("Edits remain a draft until this run finishes.")
            return
        self._update_loop_row_buttons()
        self._refresh_detector_wavelength_advice()
        self._apply_btn.setEnabled(self._tables_dirty and not getattr(self, "_draft_issues", []))
        issues = self._readiness_issues(
            when_errors=when_errors, validation_issues=validation_issues
        )
        if issues:
            extra = f"  (+{len(issues) - 1} more)" if len(issues) > 1 else ""
            self._readiness_lbl.setText(f"Not ready: {issues[0]}{extra}")
            self._readiness_lbl.setToolTip("\n".join(issues))
            self._run_btn.setToolTip(
                "Cannot start the sweep:\n"
                + "\n".join(f"• {issue}" for issue in issues)
            )
            set_style_role(self._readiness_lbl, 'message', tone='danger')
            self._run_btn.setEnabled(False)
        else:
            required_roles = self._plan_readiness_cache[1]
            role_status = "/".join(required_roles)
            if "Vbias" not in required_roles:
                role_status = f"{role_status}; Vbias optional"
            self._readiness_lbl.setText(
                f"Ready to run · {self._total_points} sweep point(s) · "
                f"{self._total_acq} file(s)"
            )
            self._readiness_lbl.setToolTip(
                f"{self._applied_plan_details}\n"
                f"Keithley safety check passed: {role_status}."
            )
            self._run_btn.setToolTip(
                "Start the applied sweep plan.\n"
                f"Keithley safety check passed: {role_status}."
            )
            set_style_role(self._readiness_lbl, 'message', tone='success')
            self._run_btn.setEnabled(True)

    def _connect_loop_param_signals(self):
        for row in range(self._loop_table.rowCount()):
            self._connect_loop_row_signals(row)
        self._sync_setup_value_editors()
        self._sync_loop_run_selectors()

    @Slot(str)
    def _refresh_station_choices(self, _station):
        for row in range(self._loop_table.rowCount()):
            combo = self._loop_table.cellWidget(row, 1)
            if isinstance(combo, QComboBox):
                _configure_param_combo(combo, combo.currentData())
        self._refresh_draft_state()

    def _connect_loop_row_signals(self, row):
        check_widget = self._loop_table.cellWidget(row, 0)
        checkbox = check_widget.findChild(QCheckBox) if check_widget is not None else None
        if checkbox is not None and not checkbox.property("draft_connected"):
            checkbox.toggled.connect(self._on_draft_edited)
            checkbox.setProperty("draft_connected", True)
        combo = self._loop_table.cellWidget(row, 1)
        if combo is not None and not combo.property("draft_connected"):
            combo.currentTextChanged.connect(self._on_draft_edited)
            combo.setProperty("draft_connected", True)

    def _sync_loop_run_selectors(self):
        table = self._loop_table
        blocked = table.blockSignals(True)
        try:
            used = set()
            for row_i in range(table.rowCount()):
                for column in (2, _ANDOR_COLUMN):
                    item = table.item(row_i, column)
                    if item is None:
                        continue
                    row_id = item.data(_LOOP_ROW_ID_ROLE)
                    if not row_id or row_id in used:
                        row_id = str(uuid.uuid4())
                        item.setData(_LOOP_ROW_ID_ROLE, row_id)
                    used.add(row_id)
            rows = _read_loop_table_raw(table)
            cells = _loop_record_cells(table)
            running = bool(self._run_thread and self._run_thread.isRunning())
            mode = self._mode_combo.currentText()
            key = (mode, tuple(
                (row["_run_id"], row["Parameter"], row["Values"], row["Group"])
                if row["Enable"] else (row["_run_id"], row["Parameter"])
                for row in rows
            ))
            definition_changed = key != getattr(self, "_loop_selection_sync_key", None)
            if not definition_changed and running == self._loop_selectors_running:
                return
            if definition_changed:
                # Invalid Group text stays in the table for draft validation.
                for row in rows:
                    try:
                        row["Group"] = int(row["Group"] or 1)
                    except ValueError:
                        row["Group"] = 1
                self._loop_run_selections.synchronize(rows, mode, _parse_values)
                table._loop_run_positions = self._loop_run_selections.positions()
            by_row = {}
            for group in self._loop_run_selections.groups.values():
                lengths = {len(spec["values"] or []) for spec in group["baseline"].values()}
                enabled = group["valid"] and len(lengths) == 1
                for row_i, _row in group["members"]:
                    by_row[row_i] = group, enabled
            for row_i, row in enumerate(rows):
                table_row, value_column = cells[row_i]
                if value_column != 2:
                    continue  # The Andor value shares its row's selector.
                combo = table.cellWidget(table_row, 4)
                if not isinstance(combo, RunSelectionCombo):
                    combo = RunSelectionCombo()
                    combo.tab_to_group = lambda target=combo: self._tab_loop_run_to_group(target)
                    combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    combo.activated.connect(lambda index, target=combo: self._choose_loop_run_value(target, index))
                    table.setCellWidget(table_row, 4, combo)
                identity = (row["_run_id"], row["Parameter"])
                if identity != getattr(combo, "_loop_row_identity", None):
                    combo._loop_row_identity = identity
                    combo.setProperty("loop_row_id", row["_run_id"])
                    combo.setAccessibleName(f"This run: {row['Parameter']}")
                if row_i not in by_row:
                    if combo.summary != "Disabled":
                        combo.configure([], "all", "Disabled")
                    combo._loop_label_sources = ()
                    combo.setEnabled(False)
                    continue
                group, enabled = by_row[row_i]
                combo.setEnabled(enabled and not running)
                if not definition_changed:
                    continue
                state = self._loop_run_selections.states[group["key"]]
                baseline = group["baseline"]
                values = baseline[row["_run_id"]]
                peers = tuple(baseline[peer["_run_id"]] for _, peer in group["members"]
                              if peer["Parameter"] == "Center Wavelength (nm)") if row["Parameter"] == _SETUP_PARAM else ()
                sources = (values, *peers)
                previous = getattr(combo, "_loop_label_sources", ())
                same_labels = len(sources) == len(previous) and all(
                    source is old for source, old in zip(sources, previous)
                )
                labels = combo.labels
                if not same_labels:
                    labels = _LoopRunLabels(values["values"] or [], row["Parameter"],
                                            [peer["values"] or [] for peer in peers])
                    if len(labels) <= 100:
                        labels = list(labels)
                    combo._loop_label_sources = sources
                positions = state["positions"]
                if state.get("stale"):
                    choice, summary = "reselect", "Select again…"
                elif positions is None:
                    choice, summary = "all", "All values"
                elif len(positions) == 1 and 0 <= positions[0] < len(labels):
                    choice, summary = positions[0], labels[positions[0]]
                else:
                    choice, summary = "subset", f"{len(positions)} selected"
                if (not same_labels or combo.choice != choice or combo.summary != summary
                        or combo.currentData() != choice or combo.currentText() != summary):
                    combo.configure(labels, choice, summary)
                    table.setRowHeight(table_row, max(table.rowHeight(table_row), combo.sizeHint().height() + 1))
            self._loop_selection_sync_key = key
            self._loop_selectors_running = running
        finally:
            table.blockSignals(blocked)

    def _set_loop_run_selection(self, row, positions):
        self._sync_loop_run_selectors()
        for level, group in self._loop_run_selections.groups.items():
            if any(row_i == row for row_i, _ in group["members"]):
                self._loop_run_selections.choose(level, positions)
                self._loop_selection_sync_key = None
                self._on_draft_edited()
                return
        raise ValueError("Enable this loop row before selecting values.")

    def _tab_loop_run_to_group(self, combo):
        table = self._loop_table
        if table.isColumnHidden(3):
            return False
        row_id = combo.property("loop_row_id")
        for row, record in enumerate(_read_loop_table_rows(table)):
            if record["_run_id"] == row_id:
                table.setCurrentCell(row, 3)
                table.editItem(table.item(row, 3))
                return True
        return False

    def _choose_loop_run_value(self, combo, index):
        row_id = combo.property("loop_row_id")
        row = next((i for i, item in enumerate(_read_loop_table_raw(self._loop_table)) if item["_run_id"] == row_id), None)
        if row is None:
            return
        choice = combo.itemData(index)
        if choice == "all":
            self._set_loop_run_selection(row, None)
        elif type(choice) is int:
            self._set_loop_run_selection(row, [choice])
        elif choice == "several":
            group = next(group for group in self._loop_run_selections.groups.values()
                         if any(i == row for i, _ in group["members"]))
            state = self._loop_run_selections.states[group["key"]]
            positions = [] if state.get("stale") else state["positions"]
            dialog = LoopSelectionDialog(combo.labels, positions, self)
            accepted = dialog.exec() == LoopSelectionDialog.DialogCode.Accepted
            selected = dialog.positions() if accepted else None
            dialog.deleteLater()
            if accepted:
                self._set_loop_run_selection(row, selected)
            else:
                self._loop_selection_sync_key = None
                self._sync_loop_run_selectors()

    def _sync_setup_value_editors(self):
        """Keep the saved Values item authoritative; only setup rows use a picker."""
        table = self._loop_table
        blocked = table.blockSignals(True)
        try:
            for row in range(table.rowCount()):
                parameter = table.cellWidget(row, 1)
                item = table.item(row, 2)
                if parameter is None or item is None:
                    continue
                is_setup = parameter.currentData() == _SETUP_PARAM
                button = table.cellWidget(row, 2)
                if is_setup and isinstance(button, QLineEdit):
                    # Qt still owns the in-place Values editor. Finish its
                    # edit before replacing that index with the setup picker.
                    table.commitData(button)
                    table.closeEditor(button, QAbstractItemDelegate.EndEditHint.NoHint)
                    button = None
                flags = item.flags()
                editable_flag = Qt.ItemFlag.ItemIsEditable
                if bool(flags & editable_flag) == is_setup:
                    item.setFlags(flags & ~editable_flag if is_setup else flags | editable_flag)
                if not is_setup:
                    # cellWidget() also returns Qt's transient line editor
                    # during commit. Removing it here strands EditingState.
                    if isinstance(button, QPushButton):
                        table.removeCellWidget(row, 2)
                    continue
                if not isinstance(button, QPushButton) or getattr(button, "_setup_value_item", None) is not item:
                    button = QPushButton()
                    button._setup_value_item = item
                    button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    button.setAccessibleName("Select measurement setups")
                    button.clicked.connect(lambda _checked=False, target=item: self._edit_setup_values(target))
                    table.setCellWidget(row, 2, button)
                raw = item.text()
                if getattr(button, "_setup_value_text", None) == raw:
                    continue
                try:
                    labels = [_SETUP_LABELS[value] for value in (_parse_values(raw, _SETUP_PARAM) or [])]
                    summary = ', '.join(labels[:3])
                    if len(labels) > 3:
                        summary += f' (+{len(labels) - 3})'
                    button.setText(f"{summary}  |  Edit..." if summary else "Select setups...")
                    detail = ', '.join(labels) or 'No setups selected'
                except ValueError as exc:
                    button.setText("Fix setup selection...")
                    detail = str(exc)
                button.setToolTip(detail + "\nClick to select, add, remove or reorder setups.")
                button.setAccessibleDescription(button.toolTip())
                button.ensurePolished()
                table.setRowHeight(row, max(table.rowHeight(row), button.sizeHint().height() + 1))
                button._setup_value_text = raw
        finally:
            table.blockSignals(blocked)
        _sync_andor_column(table)

    def _edit_setup_values(self, item):
        # Retain each unrecognized old value as an unselected position so
        # opening/cancelling cannot silently substitute another detector.
        values = []
        for token in item.text().replace(';', ',').split(',') if item.text().strip() else []:
            try:
                values.append(_setup_backend(token))
            except ValueError:
                values.append(token.strip())
        dialog = SetupSequenceDialog(values, _setup_choices(), self,
                                     concurrent_choices=cfg.lf6.station_id == PAIRED_STATION_ID)
        def finish(result):
            if not isValid(item) or item.tableWidget() is not self._loop_table:
                return
            button = self._loop_table.cellWidget(item.row(), 2)
            if getattr(button, "_setup_value_item", None) is item:
                if result == SetupSequenceDialog.DialogCode.Accepted:
                    item.setText(', '.join(_SETUP_LABELS[value] for value in dialog.selected_backends()))
                if button.isVisible():
                    button.setFocus()

        # Return to the table's Quick click handler before processing dialog input.
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(finish)
        dialog.open()

    def _populate_filename_parts(self):
        enabled = set(self._manual_filename_parts)
        self._filename_parts_table.setRowCount(len(PART_SPECS))
        for r, (key, label) in enumerate(PART_SPECS):
            self._filename_parts_table.setCellWidget(r, 0, _make_check_cell(key in enabled))
            for column, text in ((1, label), (2, "")):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self._filename_parts_table.setItem(r, column, item)
            cb = self._filename_parts_table.cellWidget(r, 0).findChild(QCheckBox)
            if cb and not cb.property("preview_connected"):
                cb.toggled.connect(self._on_filename_parts_changed)
                cb.setProperty("preview_connected", True)
        self._sync_filename_parts_from_loop_table()

    def _selected_filename_parts(self) -> List[str]:
        selected = self._manual_filename_parts | self._auto_filename_parts_from_loop_table()
        return [key for key, _label in PART_SPECS if key in selected]

    def _auto_filename_parts_from_loop_table(self, loop_df=None) -> set[str]:
        auto_parts: set[str] = set()
        if loop_df is None:
            try:
                loop_df = _normalize_loop(_read_loop_table(self._loop_table))
            except Exception:
                return auto_parts
        if loop_df.empty:
            return auto_parts
        active = loop_df[loop_df["Enable"]]
        for param in active["Parameter"].tolist():
            key = _LOOP_PARAM_FILENAME_PARTS.get(str(param))
            if key:
                auto_parts.add(key)
        return auto_parts

    def _sync_filename_parts_from_loop_table(self, loop_df=None) -> List[str]:
        auto_parts = self._auto_filename_parts_from_loop_table(loop_df)
        selected = self._manual_filename_parts | auto_parts
        for r, (key, _label) in enumerate(PART_SPECS):
            widget = self._filename_parts_table.cellWidget(r, 0)
            cb = widget.findChild(QCheckBox) if widget is not None else None
            if cb is None:
                continue
            desired = key in selected
            if cb.isChecked() != desired:
                cb.blockSignals(True)
                cb.setChecked(desired)
                cb.blockSignals(False)
            if key in auto_parts:
                cb.setToolTip("Auto-included because this parameter is enabled in the loop table.")
            else:
                cb.setToolTip("")
        return [key for key, _label in PART_SPECS if key in selected]

    def _on_filename_parts_changed(self, *_args):
        auto_parts = self._auto_filename_parts_from_loop_table()
        current_checked = {
            key
            for r, (key, _label) in enumerate(PART_SPECS)
            if _cell_checked(self._filename_parts_table.cellWidget(r, 0))
        }
        self._manual_filename_parts = current_checked - auto_parts
        cfg.filename.enabled_parts = [key for key, _label in PART_SPECS if key in self._manual_filename_parts]
        cfg.filename.temperature = self._temp_edit.text().strip() or cfg.filename.temperature
        cfg.filename.measurement_mode = self._mode_combo_name.currentText()
        coeff = _safe_float(self._power_coeff_edit.text())
        cfg.filename.power_coefficient = coeff if coeff is not None else 1.0
        self._sync_filename_parts_from_loop_table()
        self._update_filename_preview()
        self._refresh_readiness()

    def _on_safety_changed(self, value: float):
        cfg.ramp.safe_jump_V = float(value)
        if hasattr(self, "_sweep_calc"):
            self._sweep_calc._recalculate()
        self._refresh_readiness()

    def _draft_loop_and_batch(self, loop_df=None) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[List[dict]], pd.DataFrame]:
        """Reuse resolved preview data; defer large drafts before planning them."""
        if loop_df is None:
            loop_df = _normalize_loop(_read_loop_table(self._loop_table))
        batch_df = _normalize_batch(_read_batch_table(self._batch_table))
        mode = self._mode_combo.currentText()
        grouping = self._current_acquisition_grouping()
        enabled_batch = batch_df[batch_df["Run"]].reset_index(drop=True)
        visible_plan = self._tree._last_plan or {}
        cached_loop = visible_plan.get("loop_definition")
        cached_batch = visible_plan.get("df_batch")
        if (
            (visible_plan.get("preview_state") == "Draft sequence" or
             (visible_plan.get("preview_state") == "Applied sequence" and not self._tables_dirty))
            and "final_sequence" in visible_plan
            and visible_plan.get("loop_mode") == mode
            and visible_plan.get("acquisition_grouping") == grouping
            and isinstance(cached_loop, pd.DataFrame) and cached_loop.equals(loop_df)
            and cached_loop.attrs.get("loop_run_positions", {}) == loop_df.attrs.get("loop_run_positions", {})
            and isinstance(cached_batch, pd.DataFrame) and cached_batch.equals(enabled_batch)
        ):
            return loop_df, batch_df, visible_plan["final_sequence"], cached_batch

        context_count = _plan_context_count(self._draft_loop_groups(loop_df))
        _validate_plan_budget(context_count, batch_df, nested=self._nested_schedule_enabled)
        potential_spectra = context_count * sum(
            max(int(row["repeat"]), 1) * max(int(row["frames"]), 1)
            for row in _frame_records(enabled_batch)
        )
        # Contexts themselves must also fit when every batch row is disabled.
        if context_count > _LIVE_DRAFT_SPECTRA_LIMIT or potential_spectra > _LIVE_DRAFT_SPECTRA_LIMIT:
            return loop_df, batch_df, None, enabled_batch
        seq, batch, _total = _build_plan(
            loop_df,
            batch_df,
            mode=mode,
            acquisition_grouping=grouping,
            parameter_order=self._legacy_loop_order if not self._nested_schedule_enabled else None,
            _normalized=True,
        )
        return loop_df, batch_df, seq, batch

    def _current_run_meta(self, *, include_executed_plan: bool = True) -> Dict[str, Any]:
        meta = {
            "device_id": self._sample_edit.text().strip(),
            "point": self._point_edit.text().strip(),
            "tag": "",
            "temperature": self._temp_edit.text().strip(),
            "measurement_mode": self._mode_combo_name.currentText(),
            "laser_nm": self._laser_edit.text().strip(),
            "power_uw": self._power_edit.text().strip(),
            "power_coefficient": 1.0,
            "power_correction_factor": power_correction_factor(),
            "subfolder": self._subfolder_edit.text().strip() or "Initial Data",
            "initial_voltage_settle_s": float(
                self._initial_voltage_settle_spin.value()
            ),
            "voltage_settle_s": float(self._voltage_settle_spin.value()),
            "spectrometer_defaults": {
                "Center Wavelength (nm)": float(cfg.lf6.center_nm),
                "Exposure Time (ms)": float(cfg.lf6.exposure_ms),
                "Accumulations (EPF)": int(cfg.lf6.accumulations),
            },
            "active_detector_setup": getattr(self._lf6, 'backend', None),
            "rotation_roles": {
                "rot1": "RotIn (Excitation)",
                "rot2": "RotOut (Detection)",
            },
        }
        identity = local_detector_identity(self._lf6, 'winspec_ingaas')
        if identity is not None:
            preferred = getattr(cfg.lf6, 'local_winusb_exposure_ms', None)
            meta['local_winusb_exposure_ms'] = local_exposure(identity).default(
                cfg.lf6.exposure_ms if preferred is None else preferred)
        # The worker executes these derived structures, so they are part of
        # the authoritative experiment record rather than UI-only state.
        if include_executed_plan and getattr(self, "_final_seq", None):
            meta["executed_plan"] = {
                "numeric_values_version": _NUMERIC_VALUES_VERSION,
                "sequence": list(self._final_seq),
                "batch_table": getattr(self, "_df_batch", pd.DataFrame()),
                "batch_definition": getattr(self, "_batch_src", pd.DataFrame()),
                "acquisition_schedule": list(getattr(self, "_acquisition_schedule", []) or []),
                "loop_definition": getattr(self, "_loop_src", pd.DataFrame()),
                "loop_run_positions": deepcopy(self._loop_src.attrs.get("loop_run_positions", {})),
                "loop_run_selections": deepcopy(self._applied_loop_run_selections),
                "loop_row_ids": list(self._loop_src.attrs.get("loop_row_ids", [])),
                "acquisition_grouping": getattr(self, "_applied_acquisition_grouping", "loop_first"),
                "execution_order": [dict(item) for item in (getattr(self, "_applied_execution_order", None) or [])],
                "nested_schedule_enabled": bool(getattr(self, "_applied_execution_order", None)),
                "legacy_loop_order": list(self._applied_legacy_loop_order),
            }
        return meta

    def _current_output_dir(self, run_meta: Dict[str, Any]) -> Path:
        device_id = sample_folder_name(run_meta["device_id"], "SampleID")
        subfolder = run_meta["subfolder"].strip() or "Initial Data"
        return cfg.base_out / device_id / subfolder

    def _selected_batch_row_dict(self, batch_df: pd.DataFrame) -> Dict[str, Any]:
        rows = self._batch_table.selectionModel().selectedRows() if self._batch_table.selectionModel() else []
        if rows:
            row_idx = rows[0].row()
            if 0 <= row_idx < len(batch_df):
                return batch_df.iloc[row_idx].to_dict()
        if len(batch_df):
            return batch_df.iloc[0].to_dict()
        return {c: "" for c in BATCH_SCHEMA}

    @Slot()
    def _update_filename_preview(self, *_args):
        """Coalesce rapid table edits into one preview rebuild."""
        self._preview_timer.start()

    @Slot()
    def _on_batch_selection_changed(self):
        self._update_batch_row_buttons()
        # Invalid/large-draft placeholders describe the whole draft, not a row.
        # Selection must not revalidate that entire table merely to repeat it.
        if not getattr(self, "_filename_selection_independent", False):
            self._update_filename_preview()

    @Slot()
    def _refresh_filename_preview(self):
        if not hasattr(self, "_filename_preview_lbl"):
            return
        self._filename_selection_independent = False
        loop_df = None
        try:
            loop_df = _normalize_loop(_read_loop_table(self._loop_table))
            loop_df, batch_df, seq, _batch = self._draft_loop_and_batch(loop_df)
        except Exception as exc:
            self._sync_filename_parts_from_loop_table(loop_df if loop_df is not None else pd.DataFrame())
            self._filename_selection_independent = True
            self._filename_preview_lbl.setText(f"Filename: invalid draft ({exc})")
            self._save_path_preview_lbl.setText("Folder: -")
            self._preview_note_lbl.setText("Fix table errors to update the filename preview.")
            self._upcoming_preview.setPlainText("")
            return

        selected_parts = self._sync_filename_parts_from_loop_table(loop_df)
        if seq is None:
            self._filename_selection_independent = True
            message = "Apply this large draft to preview filenames."
            self._filename_preview_lbl.setText(f"Filename: {message}")
            self._filename_preview_lbl.setToolTip(message)
            self._save_path_preview_lbl.setText("Folder: -")
            self._preview_note_lbl.setText(message)
            self._upcoming_preview.setPlainText(message)
            return

        run_meta = self._current_run_meta(include_executed_plan=False)
        out_dir = _measurement_output_dir(self._current_output_dir(run_meta), run_meta)
        selected_row = self._selected_batch_row_dict(batch_df)
        cached_contexts = getattr(self, "_plan_filename_contexts_cache", None)
        ctx = _first_applicable_seq_ctx(
            seq, selected_row,
            first_contexts=(cached_contexts[1] if cached_contexts is not None and cached_contexts[0] is seq else None),
        )
        # A previous meter reading may belong to a different optical setup.
        # The run takes its own reading after setting this row's conditions.
        power_pending = _to_bool(selected_row.get("MeasurePower", False))

        try:
            base_name, fname_ctx, _tokens = _build_run_filename_base(
                run_meta,
                ctx,
                selected_row,
                enabled_parts=selected_parts,
            )
            if power_pending:
                base_name += "_PowerPending"
            pair_backend = _PAIRED_SETUPS.get(ctx.get(_SETUP_PARAM))
            filename = f"{base_name}.csv"
            if pair_backend:
                andor_name = "Andor_InGaAs" if pair_backend == "andor_ingaas" else "Andor_Si"
                pixis_base, andor_base = (
                    _build_run_filename_base(
                        run_meta, detector_ctx, selected_row,
                        enabled_parts=selected_parts, andor_token=False,
                    )[0] + ("_PowerPending" if power_pending else "")
                    for detector_ctx in (ctx, _andor_filename_ctx(ctx)))
                filename = f"{pixis_base}_PIXIS.csv\n{andor_base}_{andor_name}.csv\n{base_name}_pairs.jsonl"
            self._filename_preview_lbl.setText(f"Filename: {filename}")
            self._filename_preview_lbl.setToolTip(
                f"{filename}\nPowerPending is a preview placeholder. The saved filename uses a fresh measured value in uW."
                if power_pending else filename
            )
            self._save_path_preview_lbl.setText(f"Folder: {out_dir}")
            note = (
                "Files are saved under output_root / Sample ID / Subfolder / PL or REF. "
                "Numeric suffixes like _001 are added only when a name collision exists."
            )
            if _to_bool(selected_row.get("MeasurePower", False)):
                note = (
                    "MeasurePower is enabled. PowerPending is a preview placeholder; "
                    "the saved filename includes fresh corrected power in uW, in both PL and Ref."
                )
            self._preview_note_lbl.setText(note)
            part_values = build_part_values(fname_ctx)
            if power_pending:
                part_values["laser_power"] = part_values.get("laser_power", "") + " PowerPending"
            for r, (key, _label) in enumerate(PART_SPECS):
                item = self._filename_parts_table.item(r, 2)
                if item is not None:
                    item.setText(part_values.get(key, ""))
        except Exception as exc:
            self._filename_preview_lbl.setText(f"Filename: invalid ({exc})")
            self._save_path_preview_lbl.setText("Folder: -")
            self._preview_note_lbl.setText("Fix the filename inputs before running.")

        upcoming: List[str] = []
        if self._nested_schedule_enabled and getattr(self, "_execution_order_error", ""):
            self._upcoming_preview.setPlainText(self._execution_order_error)
            return
        visible_plan = self._tree._last_plan or {}
        if (visible_plan.get("preview_state") == "Draft sequence" or
                (visible_plan.get("preview_state") == "Applied sequence" and not self._tables_dirty)):
            draft_schedule = visible_plan.get("acquisition_schedule") or []
        elif self._nested_schedule_enabled:
            draft_schedule = _build_nested_execution_schedule(
                loop_df,
                batch_df,
                mode=self._mode_combo.currentText(),
                execution_order=self._execution_order,
                max_tasks=4,
            )
        else:
            draft_schedule = _build_acquisition_schedule(
                seq,
                batch_df,
                acquisition_grouping=self._current_acquisition_grouping(),
            )
        for task in draft_schedule[:4]:
            try:
                base_name, _fc, _tokens = _build_run_filename_base(
                    run_meta,
                    task["ctx"],
                    task["row"],
                    enabled_parts=selected_parts,
                )
                if _to_bool(task["row"].get("MeasurePower", False)):
                    base_name += "_PowerPending"
                upcoming.append(base_name)
            except Exception:
                continue
        self._upcoming_preview.setPlainText("\n".join(upcoming) if upcoming else "No upcoming filenames yet.")

    def _validate_before_run(self, *, defer_plan_checks: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        # Run startup checks the resolved schedule on its worker. Keep this
        # GUI pass limited to the editable inputs and local connection state.
        self._refresh_draft_state(refresh_readiness=not defer_plan_checks)
        if self._draft_issues:
            return None, self._draft_issues[0]
        if self._tables_dirty:
            return None, "Apply or discard the plan changes before running (tables or execution order)."
        if not defer_plan_checks:
            try:
                _validate_plan_budget(
                    len(self._final_seq), self._df_batch, nested=bool(self._applied_execution_order),
                )
            except ValueError as exc:
                return None, str(exc)
        when_errors = self._validate_when_rows(self._loop_src, self._batch_src)
        if when_errors:
            row, error = when_errors[0]
            return None, f"Batch row {row + 1} has an invalid When condition: {error}"

        run_meta = self._current_run_meta()
        if not run_meta["device_id"].strip():
            return None, "Sample ID is required before running."
        if not run_meta["temperature"].strip():
            return None, "Temperature is required before running."
        if not self._selected_filename_parts():
            return None, "Enable at least one filename part."
        if not self._lf6 or not self._lf6.is_connected:
            return None, "LF6 must be connected or running in mock mode before a sweep can start."
        if not defer_plan_checks:
            setup_issues = _setup_readiness_issues(self._lf6, self._acquisition_schedule)
            if setup_issues:
                return None, setup_issues[0]
        if self._df_batch.empty or not self._final_seq or not self._acquisition_schedule:
            return None, "No runnable plan is available."
        if not defer_plan_checks:
            required_smu_roles = _required_smu_roles(
                self._final_seq, self._df_batch, self._acquisition_schedule
            )
            smu_issues = _smu_readiness_issues(self._smu, required_smu_roles)
            if smu_issues:
                return None, smu_issues[0]
            optical_issues = _optical_readiness_issues(
                self._rot,
                self._stage,
                _required_optical_axes(self._final_seq, self._acquisition_schedule),
            )
            if optical_issues:
                return None, optical_issues[0]
        elif not self._smu or not self._smu.is_connected:
            return None, "Required Keithley channels are not connected."
        if any(_to_bool(row.get("MeasurePower", False)) for _, row in self._df_batch.iterrows()):
            if not self._pm or not self._pm.is_connected:
                return None, "MeasurePower rows require a connected PM100D."
        if not defer_plan_checks:
            jump_issues = _validate_safe_jumps(
                self._final_seq,
                self._df_batch,
                float(self._safe_jump_spin.value()),
                self._acquisition_schedule,
            )
            if jump_issues:
                for issue in jump_issues:
                    self._log(issue)
                return None, jump_issues[0]
        out_dir = self._current_output_dir(run_meta)
        if not defer_plan_checks:
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                return None, f"Save path is invalid: {exc}"
        try:
            first_task = self._acquisition_schedule[0]
            _build_run_filename_base(
                run_meta,
                first_task["ctx"],
                first_task["row"],
                enabled_parts=self._selected_filename_parts(),
            )
        except Exception as exc:
            return None, f"Filename metadata is incomplete: {exc}"
        return run_meta, None

    def _add_loop_row(self):
        table = self._loop_table
        # A new row goes directly below the selection, or at the end without one.
        selected = [index.row() for index in table.selectionModel().selectedRows()]
        row = max(selected) + 1 if selected else table.rowCount()
        with batch_table_updates(table):
            with QSignalBlocker(table):
                table.insertRow(row)
                _populate_loop_row(table, row, {})
            self._connect_loop_row_signals(row)
            self._on_draft_edited()
        if selected:
            table.selectRow(row)
            table.scrollTo(table.model().index(row, 1), QAbstractItemView.ScrollHint.EnsureVisible)

    def _update_loop_row_buttons(self):
        rows = {index.row() for index in self._loop_table.selectionModel().selectedRows()}
        row = next(iter(rows)) if len(rows) == 1 else -1
        running = bool(self._run_thread and self._run_thread.isRunning())
        for button in (self._loop_up_btn, self._loop_top_btn):
            button.setEnabled(not running and row > 0)
        for button in (self._loop_down_btn, self._loop_bottom_btn):
            button.setEnabled(not running and 0 <= row < self._loop_table.rowCount() - 1)

    def _move_loop_row(self, offset):
        table = self._loop_table
        rows = {index.row() for index in table.selectionModel().selectedRows()}
        if len(rows) != 1 or (self._run_thread and self._run_thread.isRunning()):
            return
        source = next(iter(rows))
        target = min(max(source + int(offset), 0), table.rowCount() - 1)
        if target == source:
            return
        values = _read_loop_table_rows(table)
        # Capture topology without parsing unfinished Values or changing legacy
        # repeat/frame semantics. Explicit nested orders already use membership.
        if not self._nested_schedule_enabled and self._mode_combo.currentText() == 'Synchronize':
            for row in values:
                if row['Enable'] and row['Parameter'] not in self._legacy_loop_order:
                    self._legacy_loop_order.append(row['Parameter'])
        values.insert(target, values.pop(source))
        column = max(table.currentColumn(), 0)
        blocked = table.blockSignals(True)
        updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            # Cell widgets belong to their indexes. Update the moved range in
            # place so unaffected editors and their connections stay intact.
            start, stop = sorted((source, target))
            for row in range(start, stop + 1):
                value = values[row]
                checkbox = table.cellWidget(row, 0).findChild(QCheckBox)
                combo = table.cellWidget(row, 1)
                with QSignalBlocker(checkbox), QSignalBlocker(combo):
                    checkbox.setChecked(value["Enable"])
                    combo.setCurrentIndex(max(0, combo.findData(value["Parameter"])))
                item = table.item(row, 2)
                item.setData(_LOOP_ROW_ID_ROLE, value["_run_id"])
                item.setText(value["Values"])
                table.item(row, 3).setText(value["Group"])
                andor = table.item(row, _ANDOR_COLUMN)
                if andor is not None:
                    andor.setData(_LOOP_ROW_ID_ROLE, value["_andor_id"])
                    andor.setText(value["Andor"])
            model = table.model()
            model.dataChanged.emit(model.index(start, 0), model.index(stop, 1), [])
            table.setCurrentCell(target, column)
            table.selectRow(target)
        finally:
            table.setUpdatesEnabled(updates)
            table.blockSignals(blocked)
        self._on_draft_edited()
        table.scrollTo(table.model().index(target, column), QAbstractItemView.ScrollHint.EnsureVisible)

    @Slot()
    def _del_loop_row(self):
        table = self._loop_table
        rows = {index.row() for index in table.selectionModel().selectedRows()}
        with batch_table_updates(table):
            with QSignalBlocker(table):
                for row in sorted(rows, reverse=True):
                    table.removeRow(row)
            self._on_draft_edited()

    @Slot()
    def _add_batch_row(self):
        selected = (
            self._batch_table.selectionModel().selectedRows()
            if self._batch_table.selectionModel()
            else []
        )
        r = (
            max(
                (index.row() for index in selected),
                default=self._batch_table.rowCount() - 1,
            )
            + 1
        )
        defaults = {
            "Run": True, "When": "", "MeasurePower": False,
            "condition_label": "baseline", "repeat": "1", "frames": "1",
            "Vbg_start": "0", "Vbg_stop": "0",
            "Vtg_start": "0", "Vtg_stop": "0",
            "Vbias_start": "", "Vbias_stop": "",
        }
        self._insert_batch_rows(r, [defaults])

    @Slot()
    @_coalesce_batch_updates
    def _del_batch_row(self):
        self._remove_batch_rows(self._selected_batch_rows())

    def _remove_batch_rows(self, rows):
        """Remove sorted row indices in contiguous ranges, from bottom to top."""
        if not rows:
            return
        table = self._batch_table
        with QSignalBlocker(table):
            first = last = rows[-1]
            for row in reversed(rows[:-1]):
                if row + 1 != first:
                    table.model().removeRows(first, last - first + 1)
                    last = row
                first = row
            table.model().removeRows(first, last - first + 1)
        if table.rowCount():
            table.selectRow(min(rows[0], table.rowCount() - 1))
        self._update_batch_row_buttons()
        self._commit_batch_change()

    def _selected_batch_row_index(self) -> int:
        rows = self._selected_batch_rows()
        if len(rows) != 1:
            return -1
        return rows[0]

    def _selected_batch_rows(self) -> List[int]:
        selection_model = self._batch_table.selectionModel()
        if selection_model is None:
            return []
        return sorted({int(index.row()) for index in selection_model.selectedRows()})

    def _batch_row_values(self, row: int) -> Dict[str, Any]:
        values: Dict[str, Any] = {}
        for column, name in enumerate(BATCH_SCHEMA):
            item = self._batch_table.item(row, column)
            if name in _BATCH_BOOL_COLUMNS:
                values[name] = bool(
                    item and item.checkState() == Qt.CheckState.Checked
                )
            else:
                values[name] = item.text() if item is not None else ""
        return values

    @_coalesce_batch_updates
    def _insert_batch_rows(
        self,
        target: int,
        rows: Sequence[Dict[str, Any]],
    ):
        if not rows:
            return
        table = self._batch_table
        target = min(max(int(target), 0), table.rowCount())
        current_column = max(0, table.currentColumn())
        signals_were_blocked = table.blockSignals(True)
        updates_were_enabled = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            table.model().insertRows(target, len(rows))
            for offset, values in enumerate(rows):
                row_index = target + offset
                for column, name in enumerate(BATCH_SCHEMA):
                    table.setItem(
                        row_index,
                        column,
                        _make_batch_table_item(name, values.get(name, "")),
                    )
            selected_row = target + len(rows) - 1
            table.setCurrentCell(selected_row, current_column)
            table.selectRow(selected_row)
        finally:
            table.setUpdatesEnabled(updates_were_enabled)
            table.blockSignals(signals_were_blocked)
        if updates_were_enabled:
            table.viewport().update()
        _configure_batch_table_columns(table)
        table.scrollTo(table.model().index(selected_row, current_column))
        self._update_batch_row_buttons()
        self._commit_batch_change()

    @Slot()
    def _update_batch_row_buttons(self):
        rows = self._selected_batch_rows()
        self._batch_duplicate_btn.setEnabled(len(rows) == 1)
        self._batch_rev_btn.setEnabled(len(rows) == 1)
        self._batch_up_btn.setEnabled(bool(rows) and rows != list(range(len(rows))))
        self._batch_down_btn.setEnabled(
            bool(rows)
            and rows != list(range(self._batch_table.rowCount() - len(rows), self._batch_table.rowCount()))
        )
        self._batch_repeat_selected_btn.setEnabled(bool(rows))
        self._batch_repeat_all_btn.setEnabled(self._batch_table.rowCount() > 0)
        self._batch_repeat_selected_action.setEnabled(bool(rows))
        self._batch_repeat_all_action.setEnabled(self._batch_table.rowCount() > 0)
        self._update_batch_action_states(rows)

    def _update_batch_action_states(self, rows: Optional[List[int]] = None):
        if not hasattr(self, "_batch_undo_action"):
            return
        rows = self._selected_batch_rows() if rows is None else rows
        has_rows = bool(rows)
        single_row = rows[0] if len(rows) == 1 else -1
        row_count = self._batch_table.rowCount()
        def update(action, enabled, reason, normal_tip=""):
            action.setEnabled(enabled)
            tip = normal_tip if enabled else reason
            action.setToolTip(tip)
            action.setStatusTip(tip)

        update(self._batch_undo_action, self._batch_history_index > 0,
               "No batch edit to undo.", "Restore the previous batch-table state.")
        update(self._batch_redo_action,
               0 <= self._batch_history_index < len(self._batch_history) - 1,
               "No batch edit to redo.", "Reapply the most recently undone batch-table edit.")
        update(self._batch_copy_action, has_rows, "Select one or more rows first.",
               "Copy all selected rows to the internal row clipboard.")
        update(self._batch_paste_action, bool(self._batch_row_clipboard),
               "Copy rows first; the row clipboard is empty.",
               "Paste copied rows below the selection, or append them.")
        single_reason = "Select exactly one row first."
        update(self._batch_duplicate_action, single_row >= 0, single_reason,
               "Insert an exact copy below the selected row.")
        update(self._batch_rev_action, single_row >= 0, single_reason,
               "Duplicate the row, swap start/stop values, and append _Rev.")
        for action in (self._batch_enable_selected_action, self._batch_disable_selected_action,
                       self._batch_only_selected_action):
            update(action, has_rows, "Select one or more rows first.",
                   "Enable selected rows and disable every other row."
                   if action is self._batch_only_selected_action else "")
        for action in (self._batch_enable_all_action, self._batch_disable_all_action):
            update(action, row_count > 0, "The batch table is empty.")
        update(self._batch_auto_frames_action, has_rows, "Select one or more rows first.",
               "Set the minimum frame count that satisfies the max jump/step.")
        update(self._batch_move_top_action, has_rows and rows != list(range(len(rows))),
               "Select one or more rows first." if not has_rows else "Selected rows are already at the top.")
        update(self._batch_move_bottom_action,
               has_rows and rows != list(range(row_count - len(rows), row_count)),
               "Select one or more rows first." if not has_rows else "Selected rows are already at the bottom.")
        has_disabled = (
            self._batch_history_index >= 0
            and not bool(self._batch_history[self._batch_history_index]["Run"].all())
        )
        update(self._batch_delete_disabled_action, has_disabled,
               "The batch table is empty." if not row_count else "There are no disabled rows.")

    @Slot()
    def _duplicate_batch_row(self):
        source = self._selected_batch_row_index()
        if source < 0:
            return
        self._insert_batch_rows(source + 1, [self._batch_row_values(source)])

    @Slot()
    def _create_rev_batch_row(self):
        source = self._selected_batch_row_index()
        if source < 0:
            return
        values = self._batch_row_values(source)
        for start_name, stop_name in (
            ("Vbg_start", "Vbg_stop"),
            ("Vtg_start", "Vtg_stop"),
            ("Vbias_start", "Vbias_stop"),
            ("Vbias2_start", "Vbias2_stop"),
        ):
            values[start_name], values[stop_name] = (
                values.get(stop_name, ""),
                values.get(start_name, ""),
            )

        label = str(values.get("condition_label", "")).strip() or "Sweep"
        existing = {
            str(self._batch_row_values(row).get("condition_label", "")).strip()
            for row in range(self._batch_table.rowCount())
        }
        candidate = f"{label}_Rev"
        suffix = 2
        while candidate in existing:
            candidate = f"{label}_Rev{suffix}"
            suffix += 1
        values["condition_label"] = candidate
        self._insert_batch_rows(source + 1, [values])

    @Slot()
    def _copy_batch_rows(self):
        rows = self._selected_batch_rows()
        if not rows:
            return
        self._batch_row_clipboard = [
            dict(self._batch_row_values(row)) for row in rows
        ]
        self._update_batch_action_states(rows)
        self._log(
            f"Copied {len(self._batch_row_clipboard)} batch row(s)."
        )

    @Slot()
    def _paste_batch_rows(self):
        if not self._batch_row_clipboard:
            return
        rows = self._selected_batch_rows()
        target = max(rows) + 1 if rows else self._batch_table.rowCount()
        self._insert_batch_rows(
            target,
            [dict(row) for row in self._batch_row_clipboard],
        )

    def _set_rows_run_state(self, rows: Sequence[int], enabled: bool):
        run_column = BATCH_SCHEMA.index("Run")
        table = self._batch_table
        signals_were_blocked = table.blockSignals(True)
        try:
            for row in rows:
                if not (0 <= int(row) < table.rowCount()):
                    continue
                item = table.item(int(row), run_column)
                if item is not None:
                    item.setCheckState(
                        Qt.CheckState.Checked
                        if enabled
                        else Qt.CheckState.Unchecked
                    )
        finally:
            table.blockSignals(signals_were_blocked)
        self._commit_batch_change()

    def _set_selected_rows_run_state(self, enabled: bool):
        rows = self._selected_batch_rows()
        if rows:
            self._set_rows_run_state(rows, enabled)

    def _set_all_rows_run_state(self, enabled: bool):
        self._set_rows_run_state(
            range(self._batch_table.rowCount()),
            enabled,
        )

    def _set_rows_repeat(self, rows: Sequence[int], repeat: int):
        table = self._batch_table
        repeat_column = BATCH_SCHEMA.index("repeat")
        repeat_value = max(1, int(repeat))
        valid_rows = sorted(
            {
                int(row)
                for row in rows
                if 0 <= int(row) < table.rowCount()
            }
        )
        if not valid_rows:
            return

        signals_were_blocked = table.blockSignals(True)
        try:
            for row in valid_rows:
                item = table.item(row, repeat_column)
                if item is None:
                    item = _make_batch_table_item("repeat", repeat_value)
                    table.setItem(row, repeat_column, item)
                else:
                    item.setText(str(repeat_value))
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        finally:
            table.blockSignals(signals_were_blocked)
        self._commit_batch_change()

    def _prompt_batch_repeat(self, *, selected: bool):
        value, accepted = QInputDialog.getInt(
            self, "Quick Repeat", "Repeat count:",
            self._batch_repeat_spin.value(), self._batch_repeat_spin.minimum(),
            self._batch_repeat_spin.maximum(), 1,
        )
        if accepted:
            self._batch_repeat_spin.setValue(value)
            if selected:
                self._set_selected_rows_repeat()
            else:
                self._set_all_rows_repeat()

    @Slot()
    def _set_selected_rows_repeat(self):
        self._set_rows_repeat(
            self._selected_batch_rows(),
            self._batch_repeat_spin.value(),
        )

    @Slot()
    def _set_all_rows_repeat(self):
        self._set_rows_repeat(
            range(self._batch_table.rowCount()),
            self._batch_repeat_spin.value(),
        )

    @Slot()
    def _run_only_selected_rows(self):
        selected = set(self._selected_batch_rows())
        if not selected:
            return
        run_column = BATCH_SCHEMA.index("Run")
        table = self._batch_table
        signals_were_blocked = table.blockSignals(True)
        try:
            for row in range(table.rowCount()):
                item = table.item(row, run_column)
                if item is not None:
                    item.setCheckState(
                        Qt.CheckState.Checked
                        if row in selected
                        else Qt.CheckState.Unchecked
                    )
        finally:
            table.blockSignals(signals_were_blocked)
        self._commit_batch_change()

    def _move_batch_row_to_edge(self, *, top: bool):
        rows = self._selected_batch_rows()
        if not rows:
            return
        selected = set(rows)
        remaining = [row for row in range(self._batch_table.rowCount()) if row not in selected]
        self._reorder_batch_rows(rows + remaining if top else remaining + rows)
        self._batch_table.scrollTo(
            self._batch_table.model().index(
                self._batch_table.currentRow(), self._batch_table.currentColumn(),
            )
        )

    @Slot()
    @_coalesce_batch_updates
    def _delete_disabled_batch_rows(self):
        run_column = BATCH_SCHEMA.index("Run")
        disabled = [
            row
            for row in range(self._batch_table.rowCount())
            if (
                self._batch_table.item(row, run_column) is None
                or self._batch_table.item(
                    row, run_column
                ).checkState() != Qt.CheckState.Checked
            )
        ]
        self._remove_batch_rows(disabled)

    @Slot()
    def _auto_frames_for_selected_rows(self):
        rows = self._selected_batch_rows()
        if not rows:
            return
        safe_jump = max(float(self._safe_jump_spin.value()), 1e-12)
        frames_column = BATCH_SCHEMA.index("frames")
        table = self._batch_table
        signals_were_blocked = table.blockSignals(True)
        try:
            for row in rows:
                values = self._batch_row_values(row)
                largest_range = 0.0
                for start_name, stop_name in (
                    ("Vbg_start", "Vbg_stop"),
                    ("Vtg_start", "Vtg_stop"),
                    ("Vbias_start", "Vbias_stop"),
                    ("Vbias2_start", "Vbias2_stop"),
                ):
                    start = _safe_float(values.get(start_name))
                    stop = _safe_float(values.get(stop_name))
                    if start is not None and stop is not None:
                        largest_range = max(
                            largest_range, abs(float(stop) - float(start))
                        )
                frames = (
                    1
                    if largest_range <= 1e-12
                    else int(np.ceil(largest_range / safe_jump)) + 1
                )
                item = table.item(row, frames_column)
                if item is not None:
                    item.setText(str(max(frames, 1)))
        finally:
            table.blockSignals(signals_were_blocked)
        self._commit_batch_change()

    def _batch_validation_issues(self) -> List[str]:
        issues: List[str] = []
        loop_df, batch_df = self._draft_frames()
        for row, error in self._validate_when_rows(loop_df, batch_df):
            issues.append(f"Row {row + 1} When: {error}")

        raw = _read_batch_table(self._batch_table)
        for row_index, row in raw.iterrows():
            row_number = int(row_index) + 1
            if _to_bool(row.get("Run", True)) and not str(
                row.get("condition_label", "")
            ).strip():
                issues.append(f"Row {row_number}: condition label is empty.")
            for name in ("repeat", "frames"):
                try:
                    value = int(str(row.get(name, "")).strip())
                    if value < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    issues.append(
                        f"Row {row_number}: {name} must be a positive integer."
                    )
            for name in (
                "Vbg_start",
                "Vbg_stop",
                "Vtg_start",
                "Vtg_stop",
            ):
                if _safe_float(row.get(name)) is None:
                    issues.append(
                        f"Row {row_number}: {name} must be numeric."
                    )
            for name in ("Vbias_start", "Vbias_stop", "Vbias2_start", "Vbias2_stop", "bias2_offset_v"):
                value = str(row.get(name, "")).strip()
                if value and _safe_float(value) is None:
                    issues.append(
                        f"Row {row_number}: {name} must be numeric or blank."
                    )

        if issues:
            return issues
        try:
            seq, enabled_batch, _total = _build_plan(
                loop_df,
                batch_df,
                mode=self._mode_combo.currentText(),
                acquisition_grouping=self._current_acquisition_grouping(),
                parameter_order=self._legacy_loop_order if not self._nested_schedule_enabled else None,
            )
            schedule = _build_acquisition_schedule(
                seq,
                enabled_batch,
                acquisition_grouping=self._current_acquisition_grouping(),
            )
        except ValueError as exc:
            return [f"Plan: {exc}"]
        issues.extend(
            _validate_safe_jumps(
                seq,
                enabled_batch,
                float(self._safe_jump_spin.value()),
                schedule,
            )
        )
        return issues

    @Slot()
    def _show_batch_validation(self):
        issues = self._batch_validation_issues()
        if issues:
            shown = "\n".join(f"• {issue}" for issue in issues[:12])
            if len(issues) > 12:
                shown += f"\n• …and {len(issues) - 12} more issue(s)."
            QMessageBox.warning(
                self,
                "Batch validation",
                shown,
            )
            return
        QMessageBox.information(
            self,
            "Batch validation",
            "All batch rows and safe-jump limits are valid.",
        )

    def _move_batch_row(self, offset: int):
        rows = self._selected_batch_rows()
        if not rows or not offset:
            return
        order = list(range(self._batch_table.rowCount()))
        selected = set(rows)
        direction = -1 if offset < 0 else 1
        for _ in range(abs(int(offset))):
            positions = sorted(selected, reverse=direction > 0)
            for source in positions:
                target = source + direction
                if 0 <= target < len(order) and target not in selected:
                    order[source], order[target] = order[target], order[source]
                    selected.remove(source)
                    selected.add(target)
        self._reorder_batch_rows(order)

    def _reorder_batch_rows(self, order: Sequence[int]):
        """Permute existing items once, retaining row selection and its current cell."""
        table = self._batch_table
        changed = [target for target, source in enumerate(order) if source != target]
        if not changed:
            return
        selected = set(self._selected_batch_rows())
        destinations = {source: target for target, source in enumerate(order)}
        current_row = table.currentRow()
        current_column = max(0, table.currentColumn())
        scroll_value = table.verticalScrollBar().value()
        horizontal_scroll_value = table.horizontalScrollBar().value()
        selection_model = table.selectionModel()
        signals_were_blocked = table.blockSignals(True)
        updates_were_enabled = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            # Batch cells are item delegates (including both checkbox columns).
            # Taking only changed rows preserves item roles and avoids rebuilding
            # unchanged rows or refitting the table's columns on every move.
            items = {
                row: [table.takeItem(row, column) for column in range(table.columnCount())]
                for row in changed
            }
            for target in changed:
                for column, item in enumerate(items[order[target]]):
                    if item is not None:
                        table.setItem(target, column, item)
            if current_row >= 0:
                table.setCurrentCell(
                    destinations[current_row], current_column,
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )
            selection = QItemSelection()
            for row in sorted(destinations[source] for source in selected):
                selection.select(
                    table.model().index(row, 0),
                    table.model().index(row, table.columnCount() - 1),
                )
            selection_model.select(
                selection, QItemSelectionModel.SelectionFlag.ClearAndSelect,
            )
            table.verticalScrollBar().setValue(scroll_value)
            table.horizontalScrollBar().setValue(horizontal_scroll_value)
        finally:
            table.setUpdatesEnabled(updates_were_enabled)
            table.blockSignals(signals_were_blocked)
        if updates_were_enabled:
            table.viewport().update()
        self._update_batch_row_buttons()
        self._commit_batch_change()

    @Slot()
    def _move_batch_row_up(self):
        self._move_batch_row(-1)

    @Slot()
    def _move_batch_row_down(self):
        self._move_batch_row(1)

    @Slot(QTableWidgetItem)
    def _on_batch_item_changed(self, item: Optional[QTableWidgetItem]):
        if item is None:
            self._commit_batch_change()
            return

        col_name = BATCH_SCHEMA[item.column()]
        if col_name in _BATCH_BOOL_COLUMNS and not _is_checkable_batch_item(item):
            normalized_item = _make_batch_table_item(col_name, item.text())
            self._batch_table.blockSignals(True)
            self._batch_table.setItem(item.row(), item.column(), normalized_item)
            self._batch_table.blockSignals(False)
            item = normalized_item

        # QTableWidget.itemChanged also fires for font, alignment, help and
        # background roles. Only changed source values belong in undo/planning.
        if 0 <= self._batch_history_index < len(self._batch_history):
            previous = self._batch_history[self._batch_history_index]
            if item.row() < len(previous):
                value = (item.checkState() == Qt.CheckState.Checked
                         if col_name in _BATCH_BOOL_COLUMNS else item.text())
                if value == previous.iat[item.row(), item.column()]:
                    return

        self._commit_batch_change()
        if col_name == "bias2_mode":
            _configure_batch_table_columns(self._batch_table)

    @Slot(list)
    def _on_calculator_add_rows(self, rows: list):
        if not rows:
            return
        selected = self._selected_batch_rows()
        target = max(selected) + 1 if selected else self._batch_table.rowCount()
        self._insert_batch_rows(target, rows)
        first_position = target + 1
        last_position = target + len(rows)
        position_text = (
            str(first_position)
            if first_position == last_position
            else f"{first_position}-{last_position}"
        )
        self._log(
            f"Added {len(rows)} row(s) at position {position_text} "
            "from Sweep Line Calculator."
        )

    # ── apply / plan ──────────────────────────────────────────────────────────

    def _connect_plan_build_invalidation(self):
        # Snapshot comparison on delivery also covers dynamically added editors
        # and programmatic/signal-blocked changes.
        for table in (self._loop_table, self._batch_table):
            table.itemChanged.connect(self._invalidate_pending_apply)
        for widget in self.findChildren(QLineEdit):
            widget.textChanged.connect(self._invalidate_pending_apply)
        for widget in self.findChildren(QComboBox):
            widget.currentIndexChanged.connect(self._invalidate_pending_apply)
        for widget in self.findChildren(QDoubleSpinBox) + self.findChildren(QSpinBox):
            widget.valueChanged.connect(self._invalidate_pending_apply)
        for widget in self.findChildren(QCheckBox):
            widget.toggled.connect(self._invalidate_pending_apply)
        self._discard_btn.clicked.connect(self._invalidate_pending_apply)

    def _apply_input_key(self):
        return (
            tuple(widget.text() for widget in (
                self._sample_edit, self._point_edit, self._tag_edit, self._temp_edit,
                self._laser_edit, self._power_edit, self._power_coeff_edit, self._subfolder_edit,
            )), self._mode_combo_name.currentText(),
            tuple(sorted(self._manual_filename_parts)),
            float(self._safe_jump_spin.value()),
            float(self._initial_voltage_settle_spin.value()), float(self._voltage_settle_spin.value()),
        )

    def _apply_snapshot_matches(self, snapshot):
        loop, batch = self._draft_frames()
        return (
            loop.equals(snapshot["loop"]) and batch.equals(snapshot["batch"])
            and repr(loop.attrs) == repr(snapshot["loop"].attrs)
            and self._apply_input_key() == snapshot["input_key"]
            and self._mode_combo.currentText() == snapshot["mode"]
            and self._current_acquisition_grouping() == snapshot["grouping"]
            and self._nested_schedule_enabled == snapshot["nested"]
            and self._execution_order == snapshot["execution_order"]
            and self._legacy_loop_order == snapshot["legacy_order"]
            and self._loop_run_selections.export() == snapshot["selections"]
            and _active_stage_profile() == snapshot["stage_profile"]
        )

    def plan_build_running(self):
        return any(thread.isRunning() for thread in self._plan_build_threads)

    def _prepared_sequence_index_for(self, schedule):
        cached = getattr(self, "_plan_sequence_index_cache", None)
        return cached[1] if cached is not None and cached[0] is schedule else None

    def cancel_plan_builds(self):
        self._plan_apply_generation += 1
        self._plan_apply_snapshot = None
        for thread in self._plan_build_threads:
            thread.cancelled.set()
        if self._plan_apply_pending:
            self._summary_lbl.setText("Cancelling sequence build…")
            self._summary_lbl.show()
            self._run_btn.setEnabled(False)

    def _invalidate_pending_apply(self, *_args):
        if self._plan_apply_pending and self._plan_apply_snapshot is not None:
            self.cancel_plan_builds()

    @Slot()
    def _plan_build_finished(self):
        thread = self.sender()
        self._plan_build_threads.discard(thread)
        thread.deleteLater()
        if not self._plan_build_threads:
            was_pending = self._plan_apply_pending
            self._plan_apply_pending = False
            self._plan_apply_snapshot = None
            if was_pending:
                self._summary_lbl.setText("Sequence build discarded; review the draft and Apply again.")
                self._summary_lbl.show()
                self._status_lbl.setText("Idle")
                set_style_role(self._status_lbl, 'text', tone='muted')
                self._refresh_draft_state()
            self.plan_build_idle.emit()

    @Slot(int, object, object)
    def _plan_build_ready(self, generation, prepared, error):
        snapshot = self._plan_apply_snapshot
        if generation != self._plan_apply_generation or snapshot is None:
            return
        if not self._apply_snapshot_matches(snapshot):
            self.cancel_plan_builds()
            return
        self._plan_apply_pending = False
        self._plan_apply_snapshot = None
        if error:
            self._summary_lbl.setText(f"Cannot apply: {error}")
            set_style_role(self._summary_lbl, 'text', tone='danger')
            self._summary_lbl.show()
            self._refresh_readiness()
            QMessageBox.warning(self, "Invalid sweep plan", error)
            return
        self._install_apply_snapshot(snapshot, prepared)

    def _install_apply_snapshot(self, snapshot, prepared):
        self._loop_src = snapshot["loop"]
        self._batch_src = snapshot["batch"]
        self._applied_loop_run_selections = snapshot["selections"]
        self._applied_mode = snapshot["mode"]
        self._applied_acquisition_grouping = snapshot["grouping"]
        self._applied_legacy_loop_order = snapshot["legacy_order"]
        self._execution_order = prepared["order"]
        self._applied_execution_order = deepcopy(prepared["order"])
        cfg.filename.enabled_parts = [key for key, _label in PART_SPECS if key in self._manual_filename_parts]
        cfg.filename.temperature = self._temp_edit.text().strip() or cfg.filename.temperature
        cfg.filename.measurement_mode = self._mode_combo_name.currentText()
        coeff = _safe_float(self._power_coeff_edit.text())
        cfg.filename.power_coefficient = coeff if coeff is not None else 1.0
        self._update_plan(resolved_plan=prepared["resolved"], prepared_stats=prepared)
        jump_issues = prepared["jumps"]
        if jump_issues:
            for issue in jump_issues[:20]:
                self._log(issue)
            if len(jump_issues) > 20:
                self._log(f"{len(jump_issues) - 20:,} further unsafe jumps; correct the plan before running.")
            QMessageBox.warning(self, "Unsafe Dual Gate sweep", jump_issues[0])
        self._refresh_draft_state()
        self._refresh_filename_preview()

    @Slot()
    def _on_apply(self):
        if self._run_thread and self._run_thread.isRunning():
            return
        if self._plan_apply_pending:
            return
        self._refresh_draft_state(refresh_readiness=False)
        if self._draft_issues:
            self._refresh_readiness()
            return
        loop_draft, batch_draft = self._draft_frames()
        when_errors = self._validate_when_rows(
            loop_draft, batch_draft, mark_cells=True
        )
        if when_errors:
            row, error = when_errors[0]
            self._summary_lbl.setText(
                f"Cannot apply: batch row {row + 1} has an invalid When condition."
            )
            set_style_role(self._summary_lbl, 'text', tone='danger')
            self._summary_lbl.show()
            self._refresh_draft_state()
            QMessageBox.warning(
                self,
                "Invalid When condition",
                f"Batch row {row + 1}: {error}",
            )
            return
        mode = self._mode_combo.currentText()
        acquisition_grouping = self._current_acquisition_grouping()
        snapshot = {
            "loop": deepcopy(loop_draft), "batch": deepcopy(batch_draft), "mode": mode,
            "grouping": acquisition_grouping, "nested": self._nested_schedule_enabled,
            "execution_order": deepcopy(self._execution_order), "legacy_order": list(self._legacy_loop_order),
            "selections": deepcopy(self._loop_run_selections.export()),
            "input_key": self._apply_input_key(), "stage_profile": _active_stage_profile(),
            "safe_jump": float(self._safe_jump_spin.value()),
        }
        try:
            groups = self._draft_loop_groups(loop_draft)
            budget = _validate_plan_budget(_plan_context_count(groups), batch_draft, nested=snapshot["nested"])
            if max(budget["potential_spectra"], budget["candidate_steps"]) > _ASYNC_PLAN_THRESHOLD:
                self._plan_apply_generation += 1
                self._plan_apply_snapshot = snapshot
                self._plan_apply_pending = True
                self._summary_lbl.setText("Building sequence and checking safe voltage jumps…")
                set_style_role(self._summary_lbl, 'text', tone='muted')
                self._summary_lbl.show()
                self._status_lbl.setText("Building sequence…")
                set_style_role(self._status_lbl, 'text', tone='muted')
                self._run_btn.setEnabled(False)
                self._apply_btn.setEnabled(False)
                self._refresh_readiness()
                thread = PlanBuildThread(self._plan_apply_generation, snapshot, _compile_apply_snapshot, self)
                self._plan_build_threads.add(thread)
                thread.ready.connect(self._plan_build_ready)
                thread.finished.connect(self._plan_build_finished)
                thread.start()
                return
            prepared = _compile_apply_snapshot(snapshot, threading.Event())
        except ValueError as exc:
            self._summary_lbl.setText(f"Cannot apply: {exc}")
            set_style_role(self._summary_lbl, 'text', tone='danger')
            self._summary_lbl.show()
            QMessageBox.warning(self, "Invalid sweep plan", str(exc))
            return
        self._install_apply_snapshot(snapshot, prepared)

    def _update_plan(self, resolved_plan=None, prepared_stats=None):
        if self._run_thread and self._run_thread.isRunning():
            return
        self._draft_preview_key = None
        self._run_outcome = "idle"
        self._run_time_timer.stop()
        self._run_time_estimate.reset()
        self._run_time_finalizing = False
        self._refresh_run_time()
        self._status_lbl.setText("Idle")
        set_style_role(self._status_lbl, 'text', tone='muted')
        mode = self._applied_mode
        grouping = self._applied_acquisition_grouping
        try:
            if resolved_plan is None:
                resolved_plan = _resolve_execution_plan(
                    self._loop_src,
                    self._batch_src,
                    mode=mode,
                    acquisition_grouping=grouping,
                    parameter_order=self._applied_legacy_loop_order if not self._applied_execution_order else None,
                    execution_order=self._applied_execution_order,
                )
            seq, batch, total, schedule = resolved_plan
        except ValueError as exc:
            self._summary_lbl.setText(f"Plan error: {exc}")
            set_style_role(self._summary_lbl, 'text', tone='danger')
            self._summary_lbl.show()
            self._applied_plan_details = ""
            self._full_sequence_btn.setToolTip("")
            self._final_seq = []
            self._df_batch = _normalize_batch(pd.DataFrame())
            self._acquisition_schedule = []
            self._total_acq = 0
            self._total_points = 0
            self._progress.setMaximum(1)
            self._progress.setValue(0)
            self._refresh_readiness()
            return
        set_style_role(self._summary_lbl, '')
        self._summary_lbl.hide()
        self._final_seq    = seq
        self._df_batch     = batch
        self._acquisition_schedule = schedule
        self._total_acq    = total
        total_points = (prepared_stats["points"] if prepared_stats is not None
                        else _count_total_points(seq, batch, schedule))
        self._total_points = total_points
        self._done_acq = 0
        self._done_frames = 0
        self._current_seq_i = -1
        self._current_label = ""
        self._current_rep_i = 0
        self._current_frame_i = 0
        self._current_frame_total = 0
        self._progress.setMaximum(max(total_points, 1))
        self._progress.setValue(0)
        initial_point_count = min(total, total_points)
        later_point_count = max(total_points - initial_point_count, 0)
        if prepared_stats is not None:
            initial_point_count, later_point_count = prepared_stats["settle_counts"]
            self._plan_readiness_cache = prepared_stats["requirements"]
            self._readiness_jump_cache = (schedule, prepared_stats["safe_jump"], prepared_stats["jumps"])
            self._plan_wavelength_contexts_cache = (schedule, prepared_stats["wavelength_contexts"])
            self._plan_filename_contexts_cache = (seq, prepared_stats["filename_contexts"])
            self._plan_sequence_index_cache = (schedule, prepared_stats["sequence_index"])
        elif self._applied_execution_order:
            initial_point_count = later_point_count = 0
            previous_state = None
            for task in schedule:
                state, transition = _nested_gate_transition(task, previous_state)
                initial_point_count += transition == "initial"
                later_point_count += transition == "direct"
                previous_state = state
        self._settle_transition_counts = (initial_point_count, later_point_count)
        self._refresh_plan_timing()
        self._tree.update_plan(
            seq,
            batch,
            done=0,
            total_acq=total,
            param_order=self._tree_param_order(),
            acquisition_schedule=schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(schedule),
            acquisition_grouping=grouping,
            loop_definition=self._loop_src,
            loop_mode=mode,
            run_outcome=self._run_outcome,
            preview_state="Applied sequence",
        )
        self._update_filename_preview()
        self._refresh_readiness()

        # Apply/restore refresh draft state after installing this result. Doing
        # it here would rebuild the just-applied draft while its dirty flag is
        # still set, discarding the benefit of reusing the validated plan.

    def _refresh_plan_timing(self, *_args):
        """Timing edits change the estimate, not the resolved task order."""
        if self._run_thread and self._run_thread.isRunning():
            return
        initial_point_count, later_point_count = getattr(self, "_settle_transition_counts", (0, 0))
        mode = self._applied_mode
        order_label = ("custom nested order" if self._applied_execution_order else
                       "batch row → loop settings" if self._applied_acquisition_grouping == "batch_first" else
                       "loop setting → batch rows")
        initial_settle_s = float(self._initial_voltage_settle_spin.value())
        point_settle_s = float(self._voltage_settle_spin.value())
        settle_overhead = _format_duration(
            initial_point_count * initial_settle_s
            + later_point_count * point_settle_s
        )
        self._applied_plan_details = (
            f"Applied plan: {len(self._acquisition_schedule)} ordered step(s)\n"
            f"Mode: {mode}\nExecution order: {order_label}\n"
            f"Total voltage settling time: {settle_overhead}"
            + self._exit_switch_details()
        )
        self._full_sequence_btn.setToolTip(self._applied_plan_details)
        self._execution_order_group.setToolTip(
            f"Applied mode: {mode}. Execution order: {order_label}."
        )
        self._voltage_timing_bar.setToolTip(
            f"Estimated total voltage settling time for the applied plan: {settle_overhead}."
        )

    def _exit_switch_details(self) -> str:
        switches = _count_setup_switches(self._acquisition_schedule) if cfg.lf6.station_id == ATTO1000_STATION_ID else 0
        if not switches:
            return ""
        return (f"\nDetector exit switches: {switches} "
                f"(about {_format_duration(switches * _EXIT_SWITCH_ALLOWANCE_S)} in total)")

    def _tree_param_order(self) -> List[str]:
        if hasattr(self, "_loop_src") and not self._loop_src.empty:
            # Progress calls this twice per spectrum. Read the two small columns
            # directly rather than allocate/filter a DataFrame on every callback.
            deduped: List[str] = []
            seen = set()
            for enabled, value in zip(self._loop_src["Enable"], self._loop_src["Parameter"]):
                if not enabled:
                    continue
                param = str(value)
                if param.strip() and param not in seen:
                    seen.add(param)
                    deduped.append(param)
            if deduped:
                return deduped
        return [
            "Center Wavelength (nm)",
            "Exposure Time (ms)",
            "Accumulations (EPF)",
            "Rotation1 Angle (deg)",
            "Rotation2 Angle (deg)",
            "Stage Position",
        ]

    # ── run / stop ────────────────────────────────────────────────────────────

    @Slot()
    def _on_run(self):
        if getattr(self, "_sensor_preflight_pending", False):
            return
        if self._run_thread and self._run_thread.isRunning():
            return
        if self._plan_apply_pending:
            self._log("Sequence is still building; wait before starting the run.")
            return
        if not self._final_seq:
            self._log("No plan — click Apply first.")
            return

        run_meta, err = self._validate_before_run(defer_plan_checks=True)
        if err:
            QMessageBox.warning(self, "Cannot start run", err)
            self._log(err)
            return
        schedule = self._acquisition_schedule
        requirements = getattr(self, "_plan_readiness_cache", None)
        requested_setups = (requirements[3]
                            if requirements is not None and requirements[0] is schedule
                            else _requested_setups(schedule))
        station_issue = _scan_station_issue(requested_setups, active_backend=getattr(self._lf6, "backend", ""))
        if station_issue:
            QMessageBox.warning(self, "Cannot start run", station_issue)
            self._log(station_issue)
            return
        if requested_setups.intersection(_PAIRED_SETUPS):
            run_meta["paired_station_required"] = PAIRED_STATION_ID
        out_dir = self._current_output_dir(run_meta)
        from ui.detector_wavelength_advice import confirm_sequence_wavelength
        wavelength_cache = getattr(self, "_plan_wavelength_contexts_cache", None)
        wavelength_contexts = (wavelength_cache[1]
                               if wavelength_cache is not None and wavelength_cache[0] is schedule
                               else (task['ctx'] for task in schedule))
        if not confirm_sequence_wavelength(
                self, _detector_wavelength_contexts(wavelength_contexts),
                getattr(self._lf6, 'identity', {}),
                run_meta.get('spectrometer_defaults', {}).get('Center Wavelength (nm)', cfg.lf6.center_nm)):
            self._log('Run cancelled at detector wavelength reminder.')
            return
        checked_backends = requested_setups or {getattr(self._lf6, "backend", None)}
        readout_options = {}
        if "winspec_ingaas" in checked_backends and local_detector_identity(self._lf6, "winspec_ingaas") is not None:
            accumulations = run_meta["spectrometer_defaults"]["Accumulations (EPF)"]
            readout_options["local_winusb_frame_count"] = lambda stop: _local_winusb_scan_frames(
                schedule, accumulations, bool(requested_setups), stop)
        sensor_mode = "1d" if requested_setups.intersection(_PAIRED_SETUPS) else "auto"
        if not ensure_sensor_readout(self, self._lf6, mode=sensor_mode,
                                     backends=sorted(_physical_setups(requested_setups)) or None,
                                     **readout_options):
            self._log("Run cancelled at sensor readout preflight.")
            return
        if schedule is not self._acquisition_schedule:
            self._log("The applied plan changed during preflight. Start Run again.")
            return
        run_meta["sensor_readout_intents"] = deepcopy(getattr(self._lf6, "sensor_readout_intents", {}))
        # Capture only small cached identities and widget values on the GUI
        # thread. The applied plan remains read-only while its run thread owns it.
        startup_metadata = {
            "instruments": instrument_inventory(lightfield=self._lf6, smu=self._smu,
                                                rotation=self._rot, stage=self._stage, power_meter=self._pm),
            "safe_jump_V": float(self._safe_jump_spin.value()),
            "nested": bool(self._applied_execution_order),
        }
        self._experiment_run = None

        self._stop_event = threading.Event()
        self._done_acq = 0
        self._done_frames = 0
        self._current_seq_i = -1
        self._current_label = ""
        self._current_rep_i = 0
        self._current_frame_i = 0
        self._current_frame_total = 0
        self._run_outcome = "running"
        self._hardware_incident_active = False
        self._run_thread = QThread(self)
        self._run_worker = _RunWorker(
            self._final_seq, self._df_batch,
            lf6_ctrl=self._lf6, smu_ctrl=self._smu,
            rotation_ctrl=self._rot, stage_ctrl=self._stage, pm_ctrl=self._pm,
            out_dir=out_dir,
            run_meta=run_meta,
            filename_parts=self._selected_filename_parts(),
            stop_event=self._stop_event,
            preview_event=self._preview_event,
            acquisition_schedule=schedule,
            startup_metadata=startup_metadata,
        )
        self._run_worker.moveToThread(self._run_thread)
        self._run_thread.started.connect(self._run_worker.run)
        self._run_thread.started.connect(self._refresh_readiness)
        self._run_thread.finished.connect(self._refresh_readiness)
        self._run_worker.log.connect(self._log)
        self._run_worker.progress.connect(self._on_progress)
        self._run_worker.frame_progress.connect(self._on_frame_progress)
        self._run_worker.active_frame.connect(self._on_active_frame)
        self._run_worker.tree_update.connect(self._on_tree_update)
        self._run_worker.incident.connect(self._on_hardware_incident)
        self._run_worker.acquisition_ready.connect(self._on_acquisition_ready)
        self._run_worker.error.connect(lambda e: self._log(f"ERROR: {e}"))
        self._run_worker.finalizing.connect(self._on_finalizing)
        self._run_worker.startup_phase.connect(self._on_startup_phase)
        self._run_worker.metadata_ready.connect(self._on_metadata_ready)
        self._run_worker.finished.connect(self._on_finished)
        self._run_worker.finished.connect(self._run_thread.quit)

        self._run_btn.setEnabled(False)
        self._apply_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._initial_voltage_settle_spin.setEnabled(False)
        self._voltage_settle_spin.setEnabled(False)
        self._status_lbl.setText("Preparing run...")
        set_style_role(self._status_lbl, 'text', tone='warning')
        self._progress.setRange(0, max(self._total_points, 1))
        self._progress.setValue(0)
        self._log("Preparing run; validating and saving the plan before instrument commands.")
        pause = getattr(self._lf6, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("presets", True)
        self._run_time_finalizing = False
        self._run_time_estimate.start(0, self._total_points)
        if cfg.lf6.station_id == ATTO1000_STATION_ID:
            boundaries = _exit_switch_boundaries(self._acquisition_schedule)
            if boundaries:
                self._run_time_estimate.set_extra_seconds(
                    lambda done: _exit_switch_allowance_s(boundaries, done))
        self._run_time_timer.start()
        self._refresh_run_time()
        self._run_thread.start()

    @Slot(str)
    def _on_startup_phase(self, phase):
        if not self._stop_event.is_set():
            self._status_lbl.setText(phase)

    @Slot(object)
    def _on_metadata_ready(self, run):
        self._experiment_run = run

    @Slot(bool)
    def _toggle_spectrum_viewer(self, checked: bool):
        if not checked:
            if self._spectrum_viewer is not None:
                self._spectrum_viewer.hide()
            return
        if self._spectrum_viewer is None:
            self._spectrum_viewer = DualGateSpectrumViewer(self)
            self._viewer_connections.connect(self._spectrum_viewer.visibility_changed,
                self._on_spectrum_viewer_visibility_changed
            )
        self._preview_event.set()
        self._spectrum_viewer.show()
        self._spectrum_viewer.raise_()
        self._spectrum_viewer.activateWindow()
        if self._last_acquisition_ref:
            try:
                loaded = load_last_dual_gate_acquisition(
                    self._last_acquisition_ref["csv_path"]
                )
                loaded.update(self._last_acquisition_ref)
                self._spectrum_viewer.set_acquisition(loaded)
            except Exception as exc:
                self._spectrum_viewer.show_message(
                    f"Could not load the last completed acquisition: {exc}"
                )

    @Slot(bool)
    def _on_spectrum_viewer_visibility_changed(self, visible: bool):
        if visible:
            self._preview_event.set()
        else:
            self._preview_event.clear()
        self._spectrum_btn.setText("Hide Spectrum" if visible else "Show Spectrum")
        # The Quick button observes this state change when the viewer is closed independently.
        self._spectrum_btn.setProperty("spectrumViewerVisible", visible)

    @Slot(object)
    def _on_acquisition_ready(self, payload: dict):
        # Retain only lightweight information while hidden.  The complete
        # acquisition remains recoverable from the flushed CSV on demand.
        self._last_acquisition_ref = {
            key: value
            for key, value in payload.items()
            if key not in ("wavelengths", "data", "y_pixels")
        }
        if (
            self._spectrum_viewer is not None
            and self._spectrum_viewer.isVisible()
            and "data" in payload
        ):
            self._spectrum_viewer.set_acquisition(payload)

    @Slot()
    def _on_stop(self):
        if getattr(self, "_sensor_preflight_pending", False):
            self._sensor_preflight_cancelled = True
            abort = getattr(self._lf6, "abort_acquisition", None)
            if getattr(self._lf6, "sensor_preflight_pending", False) and callable(abort):
                abort()
            return
        self._stop_event.set()
        self._stop_btn.setEnabled(False)
        self._status_lbl.setText("Stopping...")
        set_style_role(self._status_lbl, 'text', tone='warning')
        self._refresh_run_time()
        self._log("Stop requested.")
        if getattr(self._run_worker, "preparing_run", False):
            self._log("Waiting for the current plan validation/save to finish; instruments have not started.")
            return
        status = getattr(self._lf6, "capture_status", {})
        if isinstance(status, dict) and status:
            self._on_capture_status_changed(status)
            self._log("Waiting for the LightField call to return; Stop cannot confirm SDK cancellation. "
                      "A stalled acquisition preserves the last SMU state and requires recovery.")
            return
        timeout_s = max(0.25, float(getattr(cfg.smu, "visa_timeout_ms", 5000)) / 1000.0)
        self._log(
            f"Waiting for the current hardware call (up to ~{timeout_s:g} s per SMU I/O). "
            "A normal stop ramps to zero after the call returns; a hardware failure preserves the last SMU state."
        )

    @Slot(object)
    def _on_capture_status_changed(self, status):
        running = bool(self._run_thread and self._run_thread.isRunning())
        if not running:
            state = (bool(status.get("active")), bool(status.get("recovery_required")))
            if state != getattr(self, "_capture_readiness_state", None):
                self._capture_readiness_state = state
                self._refresh_readiness()
            return
        if not status:
            return
        if status.get("recovery_required"):
            phase = status.get("stalled_phase") or status.get("phase", "acquisition")
            metadata_stalled = status.get("timeout_domain") == "metadata"
            label = "Metadata persistence stalled" if metadata_stalled else "LightField stalled"
            elapsed = status.get("wait_elapsed_s", status.get("elapsed_s", 0))
            self._status_lbl.setText(
                f"{label} · {phase} · {elapsed:.0f} s · "
                f"saved {self._done_frames}/{self._total_points} · recovery required")
            set_style_role(self._status_lbl, 'text', tone='danger')
            self._readiness_lbl.setText(
                ("Local metadata write has not finished; device ownership retained." if metadata_stalled else
                 "Hardware call has not finished; device ownership retained.") if status.get("active") else
                "Operation returned; finishing failed run. Reconnect LightField before running again.")
            incident = status.get("incident_id")
            if incident != getattr(self, "_capture_incident_id", None):
                self._capture_incident_id = incident
                self._log(f"{label}. No automatic retry or zero-ramp. "
                          f"Diagnostics: {status.get('diagnostic_path') or status.get('diagnostic_error') or 'pending'}")
        elif status.get("active") and status.get("active_domain") == "metadata":
            self._status_lbl.setText(
                f"Saving metadata · {status.get('wait_elapsed_s', 0):.0f} s · "
                f"saved {self._done_frames}/{self._total_points}")
            set_style_role(self._status_lbl, 'text', tone='warning')
        elif self._stop_event.is_set() and status.get("active"):
            self._status_lbl.setText(
                f"Stopping · waiting for LightField {status.get('phase', 'acquisition')} "
                f"· {status.get('elapsed_s', 0):.0f} s")
            set_style_role(self._status_lbl, 'text', tone='warning')
        elif status.get("active") and self._status_lbl.text().startswith("Saving metadata"):
            self._status_lbl.setText(
                f"Acquiring · {status.get('phase', 'acquisition')} · "
                f"saved {self._done_frames}/{self._total_points}")
            set_style_role(self._status_lbl, 'text', tone='warning')

    @Slot(list)
    def _on_smu_reconnected(self, _addresses: list):
        if not self._hardware_incident_active:
            return
        self._hardware_incident_active = False
        self._status_lbl.setText("SMUs reconnected - ready")
        set_style_role(self._status_lbl, 'text', tone='success')
        self._log("SMUs reconnected and reinitialized; the hardware fault lock is cleared.")

    @Slot(int, int)
    def _on_progress(self, done: int, total: int):
        # Updates the tree only (file-level granularity).
        self._done_acq = int(done)
        self._total_acq = int(total)
        self._tree.update_plan(
            self._final_seq, self._df_batch,
            done=done, total_acq=total,
            current_seq_i=self._current_seq_i,
            current_label=self._current_label,
            current_rep_i=self._current_rep_i,
            current_frame_i=self._current_frame_i,
            current_frame_total=self._current_frame_total,
            param_order=self._tree_param_order(),
            acquisition_schedule=self._acquisition_schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(self._acquisition_schedule),
            completed_points=self._done_frames,
            acquisition_grouping=self._applied_acquisition_grouping,
            loop_definition=self._loop_src,
            loop_mode=self._applied_mode,
            run_outcome=self._run_outcome,
        )

    @Slot(int, int)
    def _on_frame_progress(self, done_frames: int, total_frames: int):
        # Updates the progress bar at frame (sweep-point) granularity.
        self._done_frames = int(done_frames)
        self._total_points = int(total_frames)
        self._progress.setMaximum(max(total_frames, 1))
        self._progress.setValue(done_frames)
        self._run_time_estimate.observe(done_frames, total_frames)
        self._refresh_run_time()
        self._on_progress(self._done_acq, self._total_acq)

    def _refresh_run_time(self):
        """Read a constant-size timing snapshot; never inspect the plan or device."""
        timing = self._run_time_estimate.snapshot()
        remaining = "—"
        if timing.running:
            if self._run_time_finalizing:
                remaining = "Saving…"
            elif self._stop_event.is_set():
                remaining = "Stopping…"
            elif timing.total > 0 and timing.done >= timing.total:
                remaining = "Finalizing…"
            elif timing.remaining_seconds is None:
                remaining = "Estimating…"
            else:
                # Round up so a pending fraction of a second never reads zero.
                remaining = "≈ " + _run_clock(max(1, math.ceil(timing.remaining_seconds)))
        self._run_time_lbl.setText(
            f"Elapsed {_run_clock(timing.elapsed_seconds)} · Remaining {remaining}"
        )

    @Slot(int, str, int, int, int)
    def _on_active_frame(self, seq_i: int, label: str, rep_i: int, frame_i: int, frame_total: int):
        self._current_seq_i = int(seq_i)
        self._current_label = str(label)
        self._current_rep_i = int(rep_i)
        self._current_frame_i = int(frame_i)
        self._current_frame_total = int(frame_total)
        self._tree.update_plan(
            self._final_seq, self._df_batch,
            done=self._done_acq,
            total_acq=self._total_acq,
            current_seq_i=self._current_seq_i,
            current_label=self._current_label,
            current_rep_i=self._current_rep_i,
            current_frame_i=self._current_frame_i,
            current_frame_total=self._current_frame_total,
            param_order=self._tree_param_order(),
            acquisition_schedule=self._acquisition_schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(self._acquisition_schedule),
            completed_points=self._done_frames,
            acquisition_grouping=self._applied_acquisition_grouping,
            loop_definition=self._loop_src,
            loop_mode=self._applied_mode,
            run_outcome=self._run_outcome,
        )

    @Slot(int, str, int)
    def _on_tree_update(self, seq_i: int, label: str, rep_i: int):
        self._current_seq_i = int(seq_i)
        self._current_label = str(label)
        self._current_rep_i = int(rep_i)
        self._current_frame_i = 0
        self._current_frame_total = 0
        self._tree.update_plan(
            self._final_seq, self._df_batch,
            done=self._done_acq, total_acq=self._total_acq,
            current_seq_i=self._current_seq_i,
            current_label=self._current_label,
            current_rep_i=self._current_rep_i,
            current_frame_i=self._current_frame_i,
            current_frame_total=self._current_frame_total,
            param_order=self._tree_param_order(),
            acquisition_schedule=self._acquisition_schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(self._acquisition_schedule),
            completed_points=self._done_frames,
            acquisition_grouping=self._applied_acquisition_grouping,
            loop_definition=self._loop_src,
            loop_mode=self._applied_mode,
            run_outcome=self._run_outcome,
        )

    @property
    def metadata_finalizing(self) -> bool:
        worker = getattr(self, "_run_worker", None)
        return bool(worker and worker.metadata_finalizing)

    @Slot()
    def _on_finalizing(self):
        self._run_time_finalizing = True
        self._refresh_run_time()
        self._stop_btn.setEnabled(False)
        self._status_lbl.setText("Saving experiment metadata...")
        set_style_role(self._status_lbl, 'text', tone='warning')

    @Slot(bool, str)
    def _on_finished(self, success: bool, message: str):
        self._run_time_estimate.finish()
        self._run_time_timer.stop()
        self._run_time_finalizing = False
        self._refresh_run_time()
        pause = getattr(self._lf6, "set_temperature_monitor_paused", None)
        if callable(pause):
            pause("presets", False)
        self._stop_btn.setEnabled(False)
        self._initial_voltage_settle_spin.setEnabled(True)
        self._voltage_settle_spin.setEnabled(True)
        capture = getattr(self._lf6, "capture_status", {})
        if isinstance(capture, dict) and capture.get("recovery_required"):
            self._run_outcome = "failed"
            label = ("Metadata persistence stalled" if capture.get("timeout_domain") == "metadata"
                     else "LightField stalled")
            self._status_lbl.setText(f"{label} - disconnect and reconnect before running again")
            set_style_role(self._status_lbl, 'text', tone='danger')
        elif self._hardware_incident_active:
            self._run_outcome = "failed"
            self._status_lbl.setText("Hardware fault - reconnect SMUs")
            set_style_role(self._status_lbl, 'text', tone='danger')
        elif getattr(self._run_worker, "cleanup_failed", False):
            self._run_outcome = "failed"
            self._status_lbl.setText("Return to zero failed")
            set_style_role(self._status_lbl, 'text', tone='danger')
        elif getattr(self._run_worker, "metadata_failed", False):
            self._run_outcome = "failed"
            self._status_lbl.setText("Metadata error")
            set_style_role(self._status_lbl, 'text', tone='danger')
        elif success:
            self._run_outcome = "completed"
            self._done_acq = self._total_acq
            self._done_frames = self._total_points
            self._progress.setMaximum(max(self._total_points, 1))
            self._progress.setValue(self._total_points)
            self._status_lbl.setText("Completed")
            set_style_role(self._status_lbl, 'text', tone='success')
        elif self._stop_event.is_set():
            self._run_outcome = "stopped"
            self._status_lbl.setText("Stopped")
            set_style_role(self._status_lbl, 'text', tone='muted')
        else:
            self._run_outcome = "failed"
            reason = message.strip().removeprefix("Acquisition failed: ").removeprefix("Acquire error: ")
            lines = reason.splitlines()
            self._status_lbl.setText(f"Failed · {lines[0]}" if lines else "Failed")
            set_style_role(self._status_lbl, 'text', tone='danger')
        self._tree.update_plan(
            self._final_seq,
            self._df_batch,
            done=self._done_acq,
            total_acq=self._total_acq,
            current_seq_i=self._current_seq_i,
            current_label=self._current_label,
            current_rep_i=self._current_rep_i,
            current_frame_i=self._current_frame_i,
            current_frame_total=self._current_frame_total,
            param_order=self._tree_param_order(),
            acquisition_schedule=self._acquisition_schedule,
            prepared_sequence_index=self._prepared_sequence_index_for(self._acquisition_schedule),
            completed_points=self._done_frames,
            acquisition_grouping=self._applied_acquisition_grouping,
            loop_definition=self._loop_src,
            loop_mode=self._applied_mode,
            run_outcome=self._run_outcome,
        )
        QTimer.singleShot(50, self, self._refresh_readiness)

    @Slot(object)
    def _on_hardware_incident(self, incident: object):
        if not isinstance(incident, dict):
            return
        self._hardware_incident_active = True
        summary = incident_display_text(incident)
        report_path = incident.get("report_path")
        self._status_lbl.setText("Hardware fault - reconnect SMUs")
        set_style_role(self._status_lbl, 'text', tone='danger')

        text = (
            f"{summary}\n\n"
            "The run has been stopped and will not resume automatically. "
            "Other reachable SMUs were ramped toward 0 V; inspect the cleanup "
            "results below. Disconnect and reconnect the SMUs before running again."
        )
        if report_path:
            text += f"\n\nIncident report:\n{report_path}"

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Critical)
        dialog.setWindowTitle("SMU hardware incident")
        dialog.setText(text)
        dialog.setDetailedText(json.dumps(incident, indent=2, ensure_ascii=False))
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.exec()

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_text.append(f"[{ts}] {msg}")
