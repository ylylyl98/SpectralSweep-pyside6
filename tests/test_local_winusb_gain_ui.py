from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from ui.settings_panel import SettingsPanel
from utils.config import AppConfig, cfg


class GainController(QObject):
    connected = Signal(list)
    disconnected = Signal()
    settings_applied = Signal()
    error = Signal(str)
    is_connected = True
    backend = 'winspec_ingaas'
    identity = {}


def test_gain_selector_follows_detector_and_keeps_saved_gain(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg.lf6, 'local_winusb_controller_gain', 3)
    ctrl = GainController()
    page = SettingsPanel(ctrl)
    try:
        selector = page._local_gain
        assert selector.isHidden()
        ctrl.identity = {'backend': ctrl.backend, 'acquisition_backend': 'winusb_local',
                         'exposure_min_ms': 0.02, 'exposure_max_ms': 10000,
                         'exposure_decimals': 3, 'exposure_step_ms': .001, 'max_accumulations': 100,
                         'controller_gain_options': {1: 'Low', 3: 'High'}}
        ctrl.connected.emit([])
        assert not selector.isHidden() and selector.currentData() == 3
        selector.setCurrentIndex(selector.findData(1))
        assert cfg.lf6.local_winusb_controller_gain == 1
        state = page.capture_session_state()
        ctrl.backend = 'lightfield'
        ctrl.connected.emit([])
        assert selector.isHidden() and cfg.lf6.local_winusb_controller_gain == 1
        cfg.save(tmp_path / 'config.json')
        reloaded = AppConfig()
        reloaded.load(tmp_path / 'config.json')
        assert reloaded.lf6.local_winusb_controller_gain == 1
        cfg.lf6.local_winusb_controller_gain = 3
        page.restore_session_state(state)
        ctrl.backend = 'winspec_ingaas'
        ctrl.connected.emit([])
        assert selector.currentData() == 1
        page.restore_session_state({'lf6': {'local_winusb_controller_gain': True}})
        assert cfg.lf6.local_winusb_controller_gain == 1
    finally:
        page.close()
        app.processEvents()
