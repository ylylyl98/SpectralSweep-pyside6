"""Station-specific optical routing restrictions for measurement plans."""

from utils.config import ATTO1000_BACKENDS, ATTO1000_STATION_ID


def validate_atto1000_scan_backends(station_id, active_backend, requested_backends):
    """Keep an attoDRY1000 measurement on its already selected detector.

    Pass ``None`` to validate a draft independently of the current selection.
    """
    if station_id != ATTO1000_STATION_ID:
        return
    requested = {backend or active_backend for backend in requested_backends if backend or active_backend is not None}
    if not requested.issubset(ATTO1000_BACKENDS):
        raise ValueError("attoDRY 1000 supports only PIXIS or WinSpec InGaAs for a measurement.")
    if len(requested) > 1:
        raise ValueError("attoDRY 1000 uses one detector per measurement. Remove the other detector from the scan plan.")
    if active_backend is not None and (
        active_backend not in ATTO1000_BACKENDS or (requested and active_backend not in requested)
    ):
        raise ValueError("Select the detector for this attoDRY 1000 measurement in Instruments before starting.")
