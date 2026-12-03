"""Apply Local WinUSB exposure capabilities to existing measurement editors."""
import math

from PySide6.QtCore import QObject, QSignalBlocker, Signal, Slot

from utils.config import cfg
from utils.local_exposure import local_exposure


def local_detector_identity(controller, backend=None):
    """Return the connected local detector's advertised capability, if selected."""
    if controller is None:
        return None
    selected = backend or getattr(controller, 'backend', None)
    if selected != 'winspec_ingaas':
        return None
    getter = getattr(controller, 'measurement_backend_identity', None)
    if callable(getter):
        identity = getter(selected)
    elif selected == getattr(controller, 'backend', None):
        identity = getattr(controller, 'identity', None)
    else:
        identity = None
    return identity if identity and identity.get('acquisition_backend') == 'winusb_local' else None


class ExposureEditor(QObject):
    adjusted = Signal()

    def __init__(self, editor, controller=None, *, follow=True, local_default=None):
        super().__init__(editor)
        self.editor = editor
        self.controller = controller
        self.normal_range = (editor.decimals(), editor.minimum(), editor.maximum(), editor.singleStep())
        self.normal_tooltip = editor.toolTip()
        self.local_default = local_default
        self.capability = None
        self.local_values = {}
        self.last_local_ms = None
        self.normal_value = None
        if follow and controller is not None:
            for name in ('connected', 'disconnected'):
                signal = getattr(controller, name, None)
                if signal is not None:
                    signal.connect(self.refresh)
            self.refresh()

    @Slot()
    def refresh(self):
        self.select(local_detector_identity(self.controller))

    def select(self, identity):
        editor = self.editor
        spec = local_exposure(identity) if identity is not None else None
        key = (identity.get('device_instance'), spec) if spec is not None else None
        if key == self.capability:
            return
        previous = editor.value()
        if self.capability is None:
            self.normal_value = previous
        else:
            self.local_values[self.capability] = previous
            self.last_local_ms = previous
        self.capability = key
        with QSignalBlocker(editor):
            if spec is None:
                places, minimum, maximum, step = self.normal_range
                editor.setDecimals(places)
                editor.setRange(minimum, maximum)
                editor.setSingleStep(step)
                editor.setValue(self.normal_value)
            else:
                preferred = getattr(cfg.lf6, 'local_winusb_exposure_ms', None)
                if preferred is None:
                    preferred = previous if self.local_default is None else self.local_default
                if spec.accepts(self.last_local_ms):
                    preferred = self.last_local_ms
                value = spec.default(self.local_values.get(key, preferred))
                editor.setDecimals(spec.decimals)
                editor.setRange(spec.minimum_ms, spec.maximum_ms)
                editor.setSingleStep(spec.step_ms)
                editor.setValue(value)
        self.restore_tooltip()
        self.adjusted.emit()

    def capture_session_fields(self, key='exposure_ms'):
        """Keep the displayed recipe readable by older sessions and preserve both detector drafts."""
        current = self.editor.value()
        local = current if self.capability is not None else self.last_local_ms
        if local is None:
            return {key: current, 'normal_exposure_ms': current}
        normal = self.normal_value if self.capability is not None else current
        return {key: current, 'local_winusb_exposure_ms': local, 'normal_exposure_ms': normal}

    def restore_session_fields(self, state, key='exposure_ms'):
        if not any(field in state for field in (key, 'normal_exposure_ms', 'local_winusb_exposure_ms')):
            return

        def positive_ms(field):
            value = state.get(field)
            if value is None or isinstance(value, bool):
                return None
            try:
                value = float(value)
            except (ValueError, TypeError, OverflowError):
                return None
            return value if math.isfinite(value) and value > 0 else None

        local = positive_ms('local_winusb_exposure_ms')
        normal = positive_ms('normal_exposure_ms')
        if local is None and normal is None:
            value = positive_ms(key)
            if value is None:
                return
            # Older workflows stored only one number. A local-only precision or
            # range is enough to recover its destination before the camera connects.
            decimals, minimum, maximum, _ = self.normal_range
            fits_normal = minimum <= value <= maximum and round(value, decimals) == value
            local_selected_offline = (cfg.lf6.backend == 'winspec_ingaas'
                                      and not getattr(self.controller, 'is_connected', False))
            if self.capability is not None or (cfg.lf6.effective_winspec_acquisition_backend == 'winusb_local'
                                               and (not fits_normal or local_selected_offline)):
                local = value
            else:
                normal = value
        if local is not None:
            self.local_values.clear()
            self.last_local_ms = local
        if normal is not None:
            self.normal_value = normal
        if self.capability is None:
            if normal is not None:
                self.editor.setValue(normal)
        elif local is not None:
            self.editor.setValue(self.capability[1].default(local))

    def restore_tooltip(self):
        if self.capability is None:
            self.editor.setToolTip(self.normal_tooltip)
        else:
            spec = self.capability[1]
            self.editor.setToolTip(f'Local WinUSB exposure: {spec.minimum_ms:g}–{spec.maximum_ms:g} ms, '
                                   f'{spec.step_ms:g} ms steps.')
