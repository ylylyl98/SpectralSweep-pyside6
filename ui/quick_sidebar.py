"""Quick sidebar controls and viewport-based instrument display refresh."""
from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QSplitter, QWidget
from shiboken6 import isValid

from ui.quick_parameter_forms import install_parameter_forms


SIDEBAR_SOURCES = ("_sample_summary", "_sample_settings_panel", "_sample_selector", "_sample_filter",
                   "_sample_new_btn", "_sample_duplicate_btn", "_sample_save_btn", "_sample_save_status",
                   "_run_history_btn", "_sidebar_hide", "_history_toggle")


def _park_sample_controls(window, sidebar):
    """Retain transaction sources without a second sample-management surface."""
    if not window.property("quickGlobalSample"):
        return
    parking = QWidget(sidebar)
    parking.setObjectName("QuickGlobalSampleStateHost")
    parking.hide()
    selector = getattr(window, "_sample_selector", None)
    sample_filter = getattr(window, "_sample_filter", None)
    if selector is not None and sample_filter is not None and sample_filter.text():
        draft = selector.currentText()
        sample_filter.clear()
        selector.setEditText(draft)
    # Detaching a splitter child also releases its reserved height. Leave the
    # source objects, ownership, enabled states and callbacks intact.
    for name in ("_sample_summary", "_history_container", "_sample_settings_panel", "_history_toggle"):
        source = getattr(window, name, None)
        if isinstance(source, QWidget) and not parking.isAncestorOf(source):
            source.setParent(parking)
            source.hide()
    window._quick_sample_state_host = parking


class InstrumentViewport(QObject):
    """Limit periodic UI reconciliation to the exposed instrument forms."""

    _geometry_events = frozenset((QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show))

    def __init__(self, panel):
        super().__init__(panel)
        self._forms = []
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        # Track a continuous scroll at most once per frame. Do not restart on
        # every wheel event, which would starve updates during a long drag.
        self._timer.setInterval(16)
        self._timer.timeout.connect(self.sync)
        # A collapsed splitter moves its child out of view without hiding it.
        # Follow both the scroll content and the enclosing clipping widgets.
        self._content = panel._scroll_area.widget()
        host = self._content
        while host is not None:
            host.installEventFilter(self)
            host = host.parentWidget()

    def attach(self, forms):
        self._forms = forms
        for form in forms:
            form._instrument_viewport = self
        self.schedule()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in self._geometry_events or (watched is self._content and kind == QEvent.Type.LayoutRequest):
            self.schedule()
        return False

    def schedule(self):
        if not self._timer.isActive():
            self._timer.start()

    def sync(self):
        for form in self._forms:
            if isValid(form) and form.isVisible():
                form.set_polling(not form.visibleRegion().isEmpty())


class SidebarForms(QObject):
    def __init__(self, window):
        super().__init__(window)
        self._closed = False
        self.coverage = dict(forms=[], migrated_fields=0, boundaries=[])
        splitter = getattr(window, "_sidebar_splitter", None)
        if not isinstance(splitter, QSplitter) or not splitter.count():
            return
        sidebar = splitter.widget(0)
        if sidebar is getattr(window, "_inst_panel", None):
            return
        if not any(isinstance(getattr(window, name, None), QWidget) for name in SIDEBAR_SOURCES):
            return
        _park_sample_controls(window, sidebar)
        # Keep stable source/automation names without copying instrument fields.
        for name in SIDEBAR_SOURCES:
            source = getattr(window, name, None)
            if isinstance(source, QWidget):
                setattr(sidebar, name, source)
        self.sidebar = sidebar
        # The instrument panel already owns its complete migration. Revisiting
        # it here walks hundreds of parked controls and can duplicate editors.
        instruments = getattr(window, "_inst_panel", None)
        if not hasattr(instruments, "_quick_parameter_forms"):
            instruments = None
        self.coverage = install_parameter_forms(sidebar, "instruments", refresh=True, exclude=instruments)
        window.destroyed.connect(self.shutdown)

    @property
    def forms(self):
        return self.coverage["forms"]

    def shutdown(self, *_):
        if self._closed:
            return
        self._closed = True
        for form in self.forms:
            if isValid(form):
                form.shutdown()


def install_sidebar_forms(window):
    manager = getattr(window, "_quick_sidebar_forms", None)
    if manager is None:
        manager = SidebarForms(window)
        window._quick_sidebar_forms = manager
    return manager
