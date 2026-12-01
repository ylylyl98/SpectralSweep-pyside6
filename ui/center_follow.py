"""Keep a center-wavelength input on the spectrograph's verified readback."""
from PySide6.QtCore import QObject, Slot

_WARNING = " ⚠"


def clear_center_warning(box):
    original = box.property("centerFollowOriginal")
    if original is not None:
        box.setSuffix(original[0])
        box.setToolTip(original[1])
        box.setProperty("centerFollowOriginal", None)


def apply_actual_center(box, center_nm, notify=None):
    """Show the real center in ``box``; flag it when the box cannot hold it."""
    center_nm = float(center_nm)
    if not box.minimum() <= center_nm <= box.maximum():
        # Never show a clamped false value: keep the request and mark the box.
        if box.property("centerFollowOriginal") is None:
            box.setProperty("centerFollowOriginal", [box.suffix(), box.toolTip()])
            box.setSuffix(box.suffix() + _WARNING)
        where = "0 nm (zero order)" if center_nm == 0 else f"{center_nm:g} nm"
        box.setToolTip(f"The spectrograph is actually at {where}, outside this box's "
                       f"{box.minimum():g}–{box.maximum():g} nm range. "
                       "This box shows the center this panel will request.")
        return
    clear_center_warning(box)
    if box.hasFocus():  # leave a value the user is typing
        return
    previous = box.value()
    if abs(previous - center_nm) < 10 ** -box.decimals() / 2:
        return
    box.setValue(center_nm)
    if notify is not None:
        notify(previous, center_nm)


class _CenterFollower(QObject):
    def __init__(self, spinbox, notify=None):
        super().__init__(spinbox)  # dies with the spinbox, dropping the connection
        self._spinbox = spinbox
        self._notify = notify

    @Slot(float)
    def apply(self, center_nm):
        apply_actual_center(self._spinbox, center_nm, self._notify)


def follow_actual_center(controller, spinbox, notify=None):
    """Make ``spinbox`` follow ``controller.center_wavelength_actual``.

    ``notify(previous_nm, actual_nm)`` runs when the shown value was changed.
    Controllers without the signal (mocks, absent hardware) are ignored.
    """
    signal = getattr(controller, "center_wavelength_actual", None)
    if signal is None:
        return None
    follower = _CenterFollower(spinbox, notify)
    signal.connect(follower.apply)
    return follower
