"""Point planning for spatial maps (pure Python, no Qt, no hardware)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class ScanPoint:
    index: int   # acquisition order, starting at 1
    ix: int      # column in the map (fast axis, X)
    iy: int      # row in the map (slow axis, Y)
    x: float
    y: float


def axis_values(start: float, stop: float, count: int) -> np.ndarray:
    """Evenly spaced positions including both ends; one point uses ``start``."""
    count = int(count)
    start, stop = float(start), float(stop)
    if count < 1:
        raise ValueError("A scan axis needs at least one point")
    if not (np.isfinite(start) and np.isfinite(stop)):
        raise ValueError("Scan limits must be finite numbers")
    if count == 1:
        return np.array([start], dtype=float)
    if start == stop:
        raise ValueError("Start and stop must differ when an axis has more than one point")
    return np.linspace(start, stop, count)


def build_grid(x_values, y_values, *, snake: bool = True) -> list[ScanPoint]:
    """Raster over Y rows with X as the fast axis.

    With ``snake`` every other row is traversed backwards, so consecutive
    points are always one step apart and the scanner never flies back.
    """
    xs = np.asarray(x_values, dtype=float).ravel()
    ys = np.asarray(y_values, dtype=float).ravel()
    if xs.size == 0 or ys.size == 0:
        raise ValueError("The scan grid is empty")
    points: list[ScanPoint] = []
    for iy, y in enumerate(ys):
        columns = range(xs.size)
        if snake and iy % 2:
            columns = reversed(columns)
        for ix in columns:
            points.append(ScanPoint(len(points) + 1, int(ix), int(iy), float(xs[ix]), float(y)))
    return points


def axis_edges(values) -> tuple[float, float]:
    """Outer edges of the pixels centred on ``values`` (origin, span > 0)."""
    values = np.asarray(values, dtype=float).ravel()
    if values.size > 1:
        step = float(values[1] - values[0])
    else:
        step = 1.0
    lo = float(values[0]) - step / 2.0
    hi = float(values[-1]) + step / 2.0
    origin, span = min(lo, hi), abs(hi - lo)
    return origin, span if span > 0 else 1.0


def pixel_index(values, coordinate: float) -> int | None:
    """Index of the pixel whose area contains ``coordinate``; None outside the map."""
    values = np.asarray(values, dtype=float).ravel()
    origin, span = axis_edges(values)
    fraction = (float(coordinate) - origin) / span
    if not 0.0 <= fraction < 1.0:
        return None
    index = min(int(fraction * values.size), values.size - 1)
    return values.size - 1 - index if values.size > 1 and values[0] > values[-1] else index


def _number(value: float, decimals: int) -> str:
    text = f"{float(value):.{decimals}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def map_file_stem(sample: str, x_values, y_values, *, center_nm: float, exposure_ms: float,
                  frames: int = 1, tag: str = "") -> str:
    """``Sample_tag_map_X4-4.5V_Y5-5.3V_step100mV_860nm_150ms`` (scan range, step, spectrometer)."""
    axes, steps = [], []
    for name, values in (("X", x_values), ("Y", y_values)):
        values = np.asarray(values, dtype=float).ravel()
        if values.size > 1:
            axes.append(f"{name}{_number(values[0], 3)}-{_number(values[-1], 3)}V")
            steps.append(_number(abs(values[1] - values[0]) * 1000.0, 1))
        else:
            axes.append(f"{name}{_number(values[0], 3)}V")
    parts = [str(sample or "").strip(), str(tag or "").strip(), "map", *axes]
    if steps:
        parts.append("step" + (steps[0] if len(set(steps)) == 1 else "x".join(steps)) + "mV")
    exposure = _number(exposure_ms, 1) + "ms" + (f"x{int(frames)}" if int(frames) > 1 else "")
    parts += [_number(center_nm, 1) + "nm", exposure]
    return "_".join(part for part in parts if part)


def gate_tokens(readings) -> str:
    """``Vbg1.5V_Vtg-2V_Vbias0.1V`` for the gate voltages that are known."""
    parts = []
    for name in ("Vbg", "Vtg", "Vbias"):
        value = (readings or {}).get(name)
        if value is not None and np.isfinite(value):
            parts.append(f"{name}{_number(value, 2)}V")
    return "_".join(parts)
