"""Restore detector-specific exposure through the measurement pages' session hooks."""
from dataclasses import fields
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from ui.bfp_panel_integrated import BFPPanel
from ui.main_window import MainWindow
from ui.mcd2100_panel import MCD2100Panel
from ui.mcd_panel import MCDPanel
from ui.power_sweep_panel import PowerSweepPanel
from ui.quick_workspaces_preview import DisconnectedPreviewMagnet
from utils.config import AppConfig, cfg


LOCAL = {
    "backend": "winspec_ingaas",
    "acquisition_backend": "winusb_local",
    "device_instance": "restore-test-st133",
    "exposure_min_ms": .020,
    "exposure_max_ms": 4294967.295,
    "exposure_step_ms": .001,
    "exposure_decimals": 3,
    "max_accumulations": 100,
}
PIXIS = {"backend": "lightfield", "camera_role": "silicon"}


class Detector(QObject):
    connected = Signal(list)
    disconnected = Signal()

    def __init__(self):
        super().__init__()
        self.backend = None
        self.identity = {}
        self.is_connected = False

    def measurement_backend_identity(self, backend):
        if self.is_connected and backend == self.backend:
            return self.identity
        return None

    def connect_detector(self, identity):
        self.backend = identity["backend"]
        self.identity = identity
        self.is_connected = True
        self.connected.emit([])

    def disconnect_detector(self):
        self.backend = None
        self.identity = {}
        self.is_connected = False
        self.disconnected.emit()


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr("utils.config._CONFIG_FILE", tmp_path / "isolated-config.json")
    defaults = AppConfig()
    for field in fields(cfg):
        monkeypatch.setattr(cfg, field.name, getattr(defaults, field.name))
    cfg.lf6.winspec_acquisition_backend = "winusb_local"
    cfg.lf6.local_winusb_exposure_ms = .631
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=["mcd1000", "mcd2100", "motion", "bfp"])
def measurement_page(request, app):
    name = request.param
    created = []

    def make(detector):
        if name == "mcd1000":
            page = MCDPanel(DisconnectedPreviewMagnet(), detector, None, None)
            editor, key = page._exposure, "exposure_ms"
        elif name == "mcd2100":
            controller = SimpleNamespace(state=SimpleNamespace(name="DISCONNECTED"), generation=0)
            page = MCD2100Panel(controller, lf6_ctrl=detector)
            editor, key = page.lf_exposure, "lf_exposure_ms"
        elif name == "motion":
            page = PowerSweepPanel(lf6_ctrl=detector)
            editor, key = page._exp_spin, "exposure_ms"
        else:
            page = BFPPanel(lf6_ctrl=detector)
            editor, key = page._exp_spin, "exposure_ms"
        created.append(page)
        return page, editor, key

    def exposure_state(state):
        return state["acquisition"] if name == "bfp" else state

    yield name, make, exposure_state
    for page in reversed(created):
        page.close()
        page.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("connected_first", [False, True], ids=["offline-restore", "online-restore"])
def test_page_restores_legacy_fractional_local_exposure_without_overwriting_pixis(
    measurement_page, connected_first
):
    _, make, exposure_state = measurement_page
    detector = Detector()
    page, editor, key = make(detector)
    editor.setValue(241.4)
    old_state = page.capture_session_state()
    exposure_state(old_state)[key] = .127
    for tag in ("local_winusb_exposure_ms", "normal_exposure_ms"):
        exposure_state(old_state).pop(tag, None)
    if connected_first:
        detector.connect_detector(LOCAL)
    page.restore_session_state(old_state)
    if not connected_first:
        detector.connect_detector(LOCAL)
    assert editor.value() == .127
    assert editor.decimals() == 3
    detector.connect_detector(PIXIS)
    assert editor.value() == 241.4
    detector.connect_detector(LOCAL)
    assert editor.value() == .127


def test_page_autosave_after_disconnect_preserves_both_recipes_on_reopen(measurement_page, tmp_path):
    name, make, exposure_state = measurement_page
    detector = Detector()
    page, editor, key = make(detector)
    editor.setValue(241.4)
    detector.connect_detector(LOCAL)
    editor.setValue(.127)
    detector.disconnect_detector()
    assert editor.value() == 241.4

    def unexpected_status(message, _delay):
        pytest.fail(message)

    # Exercise the real timer callback without constructing unrelated controllers.
    window = SimpleNamespace(_session_panels={name: page}, _active_tab_id=lambda: name,
                             _status=SimpleNamespace(showMessage=unexpected_status))
    window._capture_session = lambda: MainWindow._capture_session(window)
    MainWindow._persist_session(window)
    reloaded = AppConfig()
    reloaded.load(tmp_path / "isolated-config.json")
    saved = reloaded.session.panels[name]
    assert exposure_state(saved)[key] == 241.4
    assert exposure_state(saved)["local_winusb_exposure_ms"] == .127
    assert exposure_state(saved)["normal_exposure_ms"] == 241.4
    page.close()

    cfg.lf6.local_winusb_exposure_ms = .953
    new_detector = Detector()
    reopened, new_editor, _ = make(new_detector)
    window._session_panels = {name: reopened}
    MainWindow._restore_panels(window, reloaded.session.panels)
    assert new_editor.value() == 241.4
    new_detector.connect_detector(LOCAL)
    assert new_editor.value() == .127
    new_detector.connect_detector(PIXIS)
    assert new_editor.value() == 241.4


def test_saved_pixis_only_recipe_loaded_while_local_is_active(measurement_page):
    _, make, _ = measurement_page
    detector = Detector()
    detector.connect_detector(PIXIS)
    page, editor, _ = make(detector)
    editor.setValue(241.4)
    pixis_session = page.capture_session_state()
    detector.connect_detector(LOCAL)
    editor.setValue(.127)
    page.restore_session_state(pixis_session)
    assert editor.value() == .127
    detector.connect_detector(PIXIS)
    assert editor.value() == 241.4
