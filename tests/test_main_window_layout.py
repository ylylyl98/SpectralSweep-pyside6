from __future__ import annotations

import inspect
import os
import copy
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QAction, QKeyEvent
from PySide6.QtWidgets import QApplication, QMainWindow, QPushButton, QSplitter, QWidget, QLineEdit, QTabWidget

from app.sample_settings import SampleSettingsStore
from ui.main_window import MainWindow, _SessionChangeWatcher
from ui.main_window import _SharedSampleIdBinder
from ui.presets_panel import PresetsPanel
from utils.config import cfg


class MainWindowLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _layout_stub(self):
        window = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(window)
        window._sidebar_splitter = QSplitter(Qt.Orientation.Horizontal)
        window._sidebar_splitter.addWidget(QWidget())
        window._sidebar_splitter.addWidget(QWidget())
        window._sidebar_splitter.resize(1000, 600)
        window._sidebar_splitter.setSizes([320, 680])
        window._sidebar_width = 320
        window._sidebar_hide = QPushButton()
        window._sidebar_toggle_action = QAction(window)
        self.addCleanup(window.deleteLater)
        return window

    def test_session_change_watcher_only_tracks_input_inside_its_window(self):
        owner = QMainWindow()
        child = QWidget(owner)
        outsider = QWidget()
        changes = []
        watcher = _SessionChangeWatcher(owner, lambda: changes.append(True), owner)
        event = QKeyEvent(
            QEvent.Type.KeyRelease,
            Qt.Key.Key_A,
            Qt.KeyboardModifier.NoModifier,
        )

        watcher.eventFilter(outsider, event)
        self.assertEqual(changes, [])
        watcher.eventFilter(child, event)
        self.assertEqual(changes, [True])

        outsider.deleteLater()
        owner.deleteLater()

    def test_sidebar_collapses_and_restores_prior_width(self):
        window = self._layout_stub()
        MainWindow._toggle_sidebar(window)
        self.assertEqual(window._sidebar_splitter.sizes()[0], 0)
        self.assertEqual(window._sidebar_toggle_action.text(), "Show sidebar")
        MainWindow._toggle_sidebar(window)
        self.assertGreaterEqual(window._sidebar_splitter.sizes()[0], 240)
        self.assertEqual(window._sidebar_toggle_action.text(), "Hide sidebar")

    def test_sidebar_and_history_use_shared_splitter_backend(self):
        source = inspect.getsource(MainWindow)
        self.assertIn("MainSidebarSplitter", source)
        self.assertIn("ExperimentHistory()", source)
        self.assertIn("self._sample_id_binder.value", source)
        self.assertIn("self._history_panel", source)

    def test_sample_profile_filter_keeps_sample_settings_and_removes_globals(self):
        state = {
            "panels": {
                "settings": {"lf6": {"exposure_ms": 12}, "output": {"base_out": "global", "temperature": "3.6"}},
                "instruments": {"smu": {"vbg_resource": "GPIB::1", "termination": "\\n"}, "stage": {"address": "COM1", "jog": 0.2}},
            }
        }
        filtered = MainWindow._sample_scoped_state(state)
        self.assertEqual(filtered["panels"]["settings"]["lf6"]["exposure_ms"], 12)
        self.assertNotIn("base_out", filtered["panels"]["settings"]["output"])
        self.assertNotIn("vbg_resource", filtered["panels"]["instruments"]["smu"])
        self.assertNotIn("termination", filtered["panels"]["instruments"]["smu"])
        self.assertEqual(filtered["panels"]["instruments"]["stage"]["jog"], 0.2)
        self.assertIn("base_out", state["panels"]["settings"]["output"])

    def test_startup_prefers_saved_sample_over_legacy_panel_defaults(self):
        from types import SimpleNamespace
        session = SimpleNamespace(schema_version=1, sample_id='BO146', sample_profiles={},
                                  panels={'dual_gate': {'metadata': {'sample_id': 'YZ365'}}})
        self.assertEqual(MainWindow._saved_sample_id(session), 'BO146')
        session.sample_id = ''
        session.sample_profiles = {
            'YZ365': {'updated_at': '2026-09-20', 'state': {}},
            'BO146': {'updated_at': '2026-09-26', 'state': {}},
        }
        self.assertEqual(MainWindow._saved_sample_id(session), 'BO146')

    def test_save_now_commits_typed_selector_before_saving(self):
        from types import SimpleNamespace
        calls = []
        host = SimpleNamespace(
            _sample_selector=SimpleNamespace(currentText=lambda: 'BO146'),
            _commit_sample_selection=lambda value: calls.append(('select', value)) or True,
            _persist_session=lambda: calls.append(('save',)),
        )
        MainWindow._save_current_sample(host)
        self.assertEqual(calls, [('select', 'BO146'), ('save',)])

    def test_restart_restores_last_sample_profile_not_yz365(self):
        from types import SimpleNamespace
        from utils.config import AppConfig
        from pathlib import Path
        import tempfile
        config = AppConfig()
        config.session.sample_id = 'BO146'
        config.session.panels = {'dual_gate': {'value': 'old-yz365'}}
        store = SampleSettingsStore({'sample_profiles': config.session.sample_profiles})
        store.save('YZ365', {'panels': {'dual_gate': {'value': 'old-yz365'}}})
        store.save('BO146', {'panels': {'dual_gate': {'value': 'last-bo146'}}})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'config.json'
            config.save(path)
            restored = AppConfig(); restored.load(path)
        states = []
        host = SimpleNamespace(
            _sample_id_binder=SimpleNamespace(value=MainWindow._saved_sample_id(restored.session), commit=lambda value: None),
            _sample_store=SampleSettingsStore({'sample_profiles': restored.session.sample_profiles}),
            _restore_panels=lambda panels: None,
            _restore_state=states.append,
            _sample_scoped_state=MainWindow._sample_scoped_state,
            _refresh_sample_selector=lambda: None,
        )
        with patch.object(cfg, 'session', restored.session):
            MainWindow._restore_session(host)
        self.assertEqual(states[-1]['panels']['dual_gate']['value'], 'last-bo146')

    def test_restart_without_sample_profile_keeps_last_session_settings(self):
        from types import SimpleNamespace
        from utils.config import AppConfig
        config = AppConfig()
        config.session.sample_id = 'new-sample'
        config.session.active_tab = 'spectrum'
        config.session.panels = {'dual_gate': {'value': 'last-used-draft'}}
        states = []
        commits = []
        host = SimpleNamespace(
            _sample_id_binder=SimpleNamespace(value='new-sample', commit=commits.append),
            _sample_store=SampleSettingsStore(),
            _default_profile_state={'active_tab': 'dual_gate', 'panels': {'dual_gate': {'value': 'defaults'}}},
            _restore_panels=lambda panels: None,
            _restore_state=states.append,
            _sample_scoped_state=MainWindow._sample_scoped_state,
            _refresh_sample_selector=lambda: None,
        )
        with patch.object(cfg, 'session', config.session):
            MainWindow._restore_session(host)
        self.assertEqual(states[-1]['panels']['dual_gate']['value'], 'last-used-draft')
        self.assertEqual(states[-1]['active_tab'], 'spectrum')
        self.assertEqual(commits, ['new-sample'])

    def test_startup_restores_matching_recipes_once_and_keeps_global_defaults(self):
        from types import SimpleNamespace
        from utils.config import AppConfig

        host = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(host)
        self.addCleanup(host.deleteLater)
        host._tabs = QTabWidget(host)
        host._tab_ids = {}
        host._sample_id_binder = _SharedSampleIdBinder([], "A", host)
        host._sample_store = SampleSettingsStore()
        host._refresh_sample_selector = lambda: None
        session = AppConfig().session
        session.panels = {"dual_gate": {"rows": [1, 2]}, "bfp": {"point": "A"},
                          "settings": {"output": {"base_out": "global", "mode": "one"}}}
        restores = {key: [] for key in session.panels}
        host._session_panels = {key: SimpleNamespace(restore_session_state=values.append)
                                for key, values in restores.items()}
        with patch.object(cfg, "session", session):
            host._restore_session()
            self.assertEqual(restores, {key: [value] for key, value in session.panels.items()})
            for values in restores.values():
                values.clear()
            host._sample_store.save("A", {"panels": {
                "dual_gate": {"rows": [1, 2]}, "settings": {"output": {"mode": "two"}}}})
            host._restore_session()
        self.assertEqual(restores["dual_gate"], [session.panels["dual_gate"]])
        self.assertEqual(restores["bfp"], [session.panels["bfp"]])
        self.assertEqual(restores["settings"], [session.panels["settings"], {"output": {"mode": "two"}}])

    def test_new_sample_keeps_current_draft_and_saves_independent_profiles(self):
        host = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(host)
        edits = [QLineEdit("YZ365")]
        host._sample_id_binder = _SharedSampleIdBinder(edits, initial="YZ365", commit_on_edit=True)
        host._sample_store = SampleSettingsStore()
        host._current_value = "draft-365"
        host._default_profile_state = {"panels": {"dual_gate": {"value": "defaults"}}}
        host._sample_restore_in_progress = False
        host._status = type("Status", (), {"showMessage": lambda *_args: None})()
        host._acquisition_active = lambda: False
        host._refresh_sample_selector = lambda: None
        host._restore_state = lambda state: setattr(
            host, "_current_value", state.get("panels", {}).get("dual_gate", {}).get("value")
        )
        host._persist_session = lambda: host._sample_store.save(
            host._sample_id_binder.value,
            {"panels": {"dual_gate": {"value": host._current_value}}},
        )
        self.addCleanup(host.deleteLater)

        self.assertTrue(MainWindow._commit_sample_selection(host, "YZ366"))
        self.assertEqual(host._sample_store.load("YZ365")["panels"]["dual_gate"]["value"], "draft-365")
        self.assertEqual(host._sample_store.load("YZ366")["panels"]["dual_gate"]["value"], "draft-365")
        self.assertEqual(host._current_value, "draft-365")
        host._current_value = "draft-366"
        self.assertTrue(MainWindow._commit_sample_selection(host, "YZ365"))
        self.assertEqual(host._current_value, "draft-365")
        self.assertEqual(host._sample_store.load("YZ366")["panels"]["dual_gate"]["value"], "draft-366")
        self.assertTrue(MainWindow._commit_sample_selection(host, "YZ366"))
        self.assertEqual(host._current_value, "draft-366")

    def test_real_main_window_round_trips_two_sample_drafts_without_hardware(self):
        original_cfg = copy.deepcopy(cfg.__dict__)
        window = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(window)
        panel = None
        try:
            with patch.object(cfg, "save") as save:
                panel = PresetsPanel()
                tabs = QTabWidget(window)
                tabs.addTab(panel, "Dual Gate")
                window._tabs = tabs
                window._tab_ids = {panel: "dual_gate"}
                window._session_panels = {"dual_gate": panel}
                window._sample_store = SampleSettingsStore()
                window._sample_id_binder = _SharedSampleIdBinder(
                    [panel._sample_edit], initial="", commit_on_edit=True
                )
                window._sample_restore_in_progress = False
                window._default_profile_state = {"panels": {"dual_gate": panel.capture_session_state()}}
                window._status = type("Status", (), {"showMessage": lambda *_args: None})()
                window._refresh_sample_selector = lambda: None
                window._active_tab_id = lambda: "dual_gate"

                self.assertTrue(window._commit_sample_selection("__ui-test-a__"))
                panel._point_edit.setText("point-a")
                panel._loop_table.item(0, 2).setText("861")
                panel._on_apply()
                panel._loop_table.item(0, 2).setText("899")
                window._persist_session()
                self.assertTrue(window._commit_sample_selection("__ui-test-b__"))
                self.assertEqual(panel._point_edit.text(), "point-a")
                self.assertEqual(panel._loop_table.item(0, 2).text(), "899")
                self.assertEqual(str(panel._loop_src.iloc[0]["Values"]), "861")
                self.assertEqual(panel._sample_edit.text(), "__ui-test-b__")
                panel._point_edit.setText("point-b")
                window._persist_session()
                self.assertTrue(window._commit_sample_selection("__ui-test-a__"))

                self.assertEqual(panel._point_edit.text(), "point-a")
                self.assertEqual(window._sample_id_binder.value, "__ui-test-a__")
                self.assertGreaterEqual(save.call_count, 1)
        finally:
            if panel is not None:
                panel.deleteLater()
            window.deleteLater()
            self.app.processEvents()
            cfg.__dict__.clear()
            cfg.__dict__.update(original_cfg)

    def test_sample_switch_guard_covers_pending_spectrum_acquisition(self):
        host = MainWindow.__new__(MainWindow)
        host._power_sweep_running = False
        host._active_mcd_panel = None
        host._presets = host._mega = host._bfp = None
        host._spectrum = type("Spectrum", (), {
            "_pending_acquisition": "1d",
            "_continuous_mode": None,
            "_abort_btn": QPushButton(),
        })()
        self.assertTrue(MainWindow._acquisition_active(host))

    def test_experiment_history_collapses_independently_and_persists(self):
        window = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(window)
        window._history_panel = QWidget()
        window._history_toggle = QPushButton()
        window._history_container = QWidget()
        window._sidebar_content_splitter = QSplitter(Qt.Orientation.Vertical)
        window._sidebar_content_splitter.addWidget(QWidget())
        window._sidebar_content_splitter.addWidget(window._history_container)
        window._sidebar_content_splitter.resize(320, 600)
        window._sidebar_content_splitter.setSizes([340, 260])
        window._history_height = 260
        self.addCleanup(window.deleteLater)

        with patch("ui.main_window.QSettings") as settings:
            MainWindow._set_history_collapsed(window, True)
            self.assertTrue(window._history_panel.isHidden())
            self.assertIn("▶", window._history_toggle.text())
            settings.return_value.setValue.assert_called_with("historyCollapsed", True)

        MainWindow._set_history_collapsed(window, False, persist=False)
        self.assertFalse(window._history_panel.isHidden())
        self.assertIn("▼", window._history_toggle.text())
        self.assertGreater(window._history_container.maximumHeight(), 1000)


if __name__ == "__main__":
    unittest.main()
