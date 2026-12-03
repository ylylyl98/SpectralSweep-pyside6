"""Column names and alignment rules for spectra stored at measurement points."""
import numpy as np


def spectrum_column_headers(axis, axis_unit="nm"):
    if axis_unit == "nm":
        return [f"{value:.4f}" for value in axis]
    if axis_unit != "pixel":
        raise ValueError(f"Unknown spectral axis unit: {axis_unit}")
    pixels = np.asarray(axis, dtype=float)
    if (pixels.ndim != 1 or not pixels.size or not np.isfinite(pixels).all()
            or not np.equal(pixels, np.floor(pixels)).all()):
        raise ValueError("Expected integer detector pixel positions")
    return [f"pixel_{int(pixel)}" for pixel in pixels]


def validate_pixel_spectrum(expected, axis, counts):
    """Pixel bins identify detector elements and cannot be interpolated."""
    pixels = np.asarray(axis, dtype=float)
    intensity = np.asarray(counts, dtype=float)
    if (pixels.ndim != 1 or not pixels.size or intensity.shape != pixels.shape
            or not np.isfinite(pixels).all() or not np.isfinite(intensity).all()
            or not np.array_equal(pixels, expected)):
        raise RuntimeError("Spectrum does not match the expected detector pixel axis")
