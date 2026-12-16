"""Helpers for keeping spectrometer axes and intensity samples aligned."""

from __future__ import annotations

from typing import Any

import numpy as np


def validate_local_pixel_axis(pixels: Any) -> np.ndarray:
    """Return the full one-based detector axis for the local ST133."""
    axis = np.asarray(pixels, dtype=float)
    if not np.array_equal(axis, np.arange(1, 513, dtype=float)):
        raise ValueError("Local InGaAs requires detector pixels 1 through 512 in order.")
    return axis


def align_wavelengths_to_intensities(
    wavelengths: Any,
    intensities: Any,
) -> tuple[np.ndarray, np.ndarray]:
    """Return one wavelength label for every acquired intensity sample.

    LightField can report trailing calibration entries beyond the active
    acquisition buffer. The active spectrum width is defined by the captured
    intensity array, so surplus calibration values are removed from its tail.
    A short calibration is rejected because its missing labels cannot be
    reconstructed safely.
    """
    wl = np.asarray(wavelengths, dtype=float).ravel()
    counts = np.asarray(intensities, dtype=float).ravel()

    if counts.size == 0:
        raise ValueError("Spectrometer returned no intensity samples.")
    if wl.size == 0:
        raise ValueError("Spectrometer returned no wavelength calibration values.")
    if wl.size < counts.size:
        raise ValueError(
            "Wavelength calibration has "
            f"{wl.size} values, but the acquired spectrum has {counts.size} samples."
        )

    return wl[:counts.size], counts


def align_wavelengths_to_image(
    wavelengths: Any,
    image: Any,
    *,
    sensor_shape: tuple[int, int] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Return a ``(y, wavelength)`` image with one label per column.

    LightField normally returns full-sensor data as ``(y, x)``, but some
    driver paths expose the transpose.  Calibration arrays may also contain
    unused trailing detector columns.  Select the image dimension closest to
    (without exceeding) the calibration width, transpose when needed, and
    trim only the surplus calibration tail. When the detector dimensions are
    verified, use those dimensions even if the SDK only returned a flat buffer.
    """
    wl = np.asarray(wavelengths, dtype=float).ravel()
    frame = np.asarray(image, dtype=float)

    if sensor_shape is not None:
        height, width = sensor_shape
        if frame.ndim == 1 and frame.size == height * width:
            frame = frame.reshape(height, width)
        elif frame.shape != sensor_shape and frame.shape == (width, height):
            frame = frame.T
        if frame.shape != sensor_shape or min(height, width) < 1:
            raise ValueError(f"Full-sensor frame shape {frame.shape} differs from the verified {sensor_shape}.")
        if wl.size < width or not np.isfinite(wl[:width]).all():
            raise ValueError(f"Full-sensor frame requires {width} finite wavelength labels, received {wl.size}.")
        return wl[:width], frame

    if frame.ndim != 2 or 0 in frame.shape:
        raise ValueError(
            f"Full-sensor acquisition must be a non-empty 2D array; received shape {frame.shape}."
        )
    if wl.size == 0:
        raise ValueError("Spectrometer returned no wavelength calibration values.")

    candidates = [axis for axis, size in enumerate(frame.shape) if size <= wl.size]
    if not candidates:
        raise ValueError(
            "Wavelength calibration has "
            f"{wl.size} values, but full-sensor image shape is {frame.shape}."
        )

    # The spectral dimension is normally the dimension nearest the detector's
    # calibration width.  Prefer columns in the truly ambiguous square case.
    spectral_axis = min(candidates, key=lambda axis: (wl.size - frame.shape[axis], axis != 1))
    if spectral_axis == 0:
        frame = frame.T

    return wl[: frame.shape[1]], frame
