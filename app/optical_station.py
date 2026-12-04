"""Station-specific optical routing restrictions for measurement plans."""

from utils.config import ATTO1000_BACKENDS, ATTO1000_STATION_ID

# Estimate of the time to move the spectrograph exit between PIXIS and InGaAs.
# To be tuned after the first live run.
EXIT_SWITCH_ALLOWANCE_S = 20.0


def validate_atto1000_scan_backends(station_id, active_backend, requested_backends):
    """Restrict an attoDRY1000 measurement plan to the station's two detectors.

    A plan may use PIXIS (front exit), InGaAs (side exit), or both in sequence;
    the scan switches the exit between detector blocks. A blank entry means the
    detector selected in Instruments. Pass ``None`` as ``active_backend`` to
    validate a draft independently of the current selection.
    """
    if station_id != ATTO1000_STATION_ID:
        return
    requested = {backend or active_backend for backend in requested_backends if backend or active_backend is not None}
    if not requested.issubset(ATTO1000_BACKENDS):
        raise ValueError("attoDRY 1000 supports only PIXIS or WinSpec InGaAs for a measurement.")
    if active_backend is not None and active_backend not in ATTO1000_BACKENDS:
        raise ValueError("Select PIXIS or InGaAs in Instruments before starting an attoDRY 1000 measurement.")
