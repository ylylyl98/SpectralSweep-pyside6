"""Which first-order centers an SP-500i grating can physically reach; no hardware I/O."""
import math

# Empirical SP-500i limit: the 1200 lines/mm grating is not used above this center.
GRATING_1200_MAX_CENTER_NM = 1400.
_HALF_INCLUDED_ANGLE_DEG = 8.6
_HALF_ANGLE_MARGIN_DEG = 2.5


def center_supported(center_nm, grooves):
    """True when a first-order center is mechanically/physically meaningful for this density.

    Center 0 (zero order) and non-finite values are not supported, so they stay in pixels.
    """
    center = float(center_nm)
    if not math.isfinite(center) or center <= 0:
        return False
    if grooves:
        grooves = float(grooves)
        limit = 2e6 / grooves * math.cos(math.radians(_HALF_INCLUDED_ANGLE_DEG + _HALF_ANGLE_MARGIN_DEG))
        if center >= limit or (grooves == 1200 and center > GRATING_1200_MAX_CENTER_NM):
            return False
    return True
