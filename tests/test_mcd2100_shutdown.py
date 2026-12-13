import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QStatusBar

from app.engine.mcd2100_worker import MCD2100Cancelled
from tests.test_mcd2100_panel import FakeController
from ui import mcd2100_panel
from ui.main_window import MainWindow
from ui.mcd2100_panel import MCD2100Panel, _LightFieldRotationService


def until(predicate, timeout=2000):
    deadline = time.monotonic() + timeout / 1000
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(5)
    assert predicate()


class BlockedDetector:
    def __init__(self):
        self.adapter = self
        self.capturing = threading.Event()
        self.aborted = threading.Event()
        self.release = threading.Event()
        self.shutdown = Mock()
        self.abort_calls = 0

    @property
    def capture_status(self):
        return {"active": self.capturing.is_set()}

    def acquire(self):
        self.capturing.set()
        try:
            assert self.release.wait(4)
            return [500.0], [42.0]
        finally:
            self.capturing.clear()

    def abort_acquisition(self):
        self.abort_calls += 1
        self.aborted.set()
        return True


class CaptureWorker:
    def __init__(self, detector):
        self.service = _LightFieldRotationService(detector, None)
        self.stop = threading.Event()
        self.cancel_calls = 0

    def request_cancel(self):
        self.cancel_calls += 1
        self.stop.set()

    def run(self):
        try:
            self.service.acquire(0.0, "A", self.stop)
        except MCD2100Cancelled:
            return {"status": "CANCELLED"}
        return {"status": "CANCELLED" if self.stop.is_set() else "COMPLETED"}


@pytest.fixture
def closing_window():
    app = QApplication.instance() or QApplication([])
    window = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(window)
    detector = BlockedDetector()
    magnet = FakeController()
    magnet.shutdown = Mock(return_value=True)
    window._lf6 = detector
    window._magnet2100 = magnet
    window._mcd2100 = MCD2100Panel(magnet, lf6_ctrl=detector)
    window.setCentralWidget(window._mcd2100)
    window._status = QStatusBar(window)
    window.setStatusBar(window._status)
    for name in (
        "_spatial_map", "_power_sweep", "_mcd", "_imaging_stg", "_mff101",
        "_magnet", "_smu", "_rot", "_stg", "_pm", "_xy_scanner",
    ):
        setattr(window, name, SimpleNamespace(shutdown=Mock(return_value=True)))
    for name in ("_session_observe_timer", "_session_poll_timer", "_session_save_timer"):
        setattr(window, name, QTimer(window))
    window._ntfy_notifier = SimpleNamespace(shutdown=Mock(), notify_warning=Mock())
    window._persist_session = Mock()
    window._save_geometry = Mock()
    window.show()
    try:
        yield window, detector, magnet
    finally:
        detector.release.set()
        magnet.mode_recovery_required = False
        magnet.has_pending_work = False
        window._mcd2100._field_stop_offer = None
        until(lambda: window._mcd2100.thread is None)
        if window.isVisible():
            window.close()
        app.processEvents()
        window.deleteLater()


def test_close_keeps_gui_responsive_and_waits_for_capture_and_owner(
        closing_window, monkeypatch):
    window, detector, magnet = closing_window
    # Shorten the old timeout so this also catches abandoning the capture thread.
    monkeypatch.setattr(_LightFieldRotationService, "_ACQUISITION_ABORT_TIMEOUT_S", 0.01,
                        raising=False)
    panel = window._mcd2100
    worker = CaptureWorker(detector)
    panel._launch_worker(worker)
    until(detector.capturing.is_set)
    magnet.has_pending_work = True
    heartbeat = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))

    assert not window.close()
    assert not window.close()
    until(detector.aborted.is_set)
    QTest.qWait(100)
    assert heartbeat
    assert detector.abort_calls == worker.cancel_calls == 1
    assert panel.worker is worker and panel.thread.isRunning()
    assert panel._interlock_held
    assert window.isVisible()
    magnet.shutdown.assert_not_called()
    detector.shutdown.assert_not_called()

    detector.release.set()
    until(lambda: panel.thread is None)
    assert panel._interlock_held
    assert window.isVisible()
    magnet.shutdown.assert_not_called()

    magnet.has_pending_work = False
    magnet.state_changed.emit(magnet.state)
    until(lambda: not window.isVisible())
    assert panel._terminal_status == "CANCELLED"
    assert not panel._interlock_held
    magnet.shutdown.assert_called_once()
    detector.shutdown.assert_called_once()


@pytest.mark.parametrize("recovery", ["mode", "endpoint"])
def test_close_retry_reopens_recovery_after_capture_drains(closing_window, recovery):
    window, detector, magnet = closing_window
    panel = window._mcd2100
    panel._launch_worker(CaptureWorker(detector))
    until(detector.capturing.is_set)
    assert not window.close()
    if recovery == "mode":
        magnet.mode_recovery_required = True
    else:
        panel._field_stop_offer = SimpleNamespace(generation=magnet.generation)
    detector.release.set()

    until(lambda: not window._mcd2100_close_retry_pending)
    assert window.isVisible()
    assert not panel._closing
    assert "recovery is required" in panel.error_display.toPlainText()
    if recovery == "mode":
        assert panel.prepare_magnet_btn.isEnabled()
    else:
        assert panel.stop_btn.isEnabled()
    magnet.shutdown.assert_not_called()
    detector.shutdown.assert_not_called()
    window._ntfy_notifier.notify_warning.assert_called_once()


def test_idle_window_closes_immediately(closing_window):
    window, detector, magnet = closing_window
    assert window.close()
    assert not window.isVisible()
    magnet.shutdown.assert_called_once()
    detector.shutdown.assert_called_once()


@pytest.mark.parametrize("installer", [False, True])
def test_cancelled_restart_handoff_does_not_later_close_the_window(closing_window, installer):
    window, detector, magnet = closing_window
    magnet.has_pending_work = True
    window._closing_for_restart = not installer
    window._software_updates = SimpleNamespace(_closing_for_update=installer, shutdown=Mock())
    assert not window.close()
    assert not window._mcd2100._closing
    magnet.has_pending_work = False
    window._closing_for_restart = window._software_updates._closing_for_update = False
    QTest.qWait(100)
    assert window.isVisible()
    detector.shutdown.assert_not_called()


def test_close_does_not_cancel_worker_with_terminal_endpoint_offer(closing_window):
    window, detector, magnet = closing_window
    panel = window._mcd2100
    worker = CaptureWorker(detector)
    panel._launch_worker(worker)
    until(detector.capturing.is_set)
    panel._field_stop_offer = SimpleNamespace(generation=magnet.generation)
    assert not window.close()
    assert worker.cancel_calls == 0
    magnet.shutdown.assert_not_called()
    panel._field_stop_offer = None
    worker.stop.set()
    detector.release.set()
    until(lambda: not window.isVisible())


def test_close_waits_for_metadata_without_stopping_finished_measurement(
        closing_window, monkeypatch):
    window, detector, magnet = closing_window
    panel = window._mcd2100
    worker = CaptureWorker(detector)
    worker.metadata_run = object()
    saving = threading.Event()
    release = threading.Event()

    def save(run, result):
        saving.set()
        assert release.wait(4)

    monkeypatch.setattr(mcd2100_panel, "finalize_mcd_metadata", save)
    detector.release.set()
    panel._launch_worker(worker)
    try:
        until(saving.is_set)
        assert not window.close()
        assert worker.cancel_calls == 0
        assert panel._interlock_held
        magnet.shutdown.assert_not_called()
    finally:
        release.set()

    until(lambda: not window.isVisible())
    assert panel._detached_after_completion


def test_close_cancels_sensor_preflight_and_waits_for_detector_owner(closing_window):
    window, detector, _ = closing_window
    panel = window._mcd2100
    panel._sensor_preflight_pending = detector.sensor_preflight_pending = True

    assert not window.close()
    assert panel._sensor_preflight_cancelled
    assert detector.abort_calls == 1

    panel._sensor_preflight_pending = False
    QTest.qWait(100)
    assert window.isVisible()
    detector.shutdown.assert_not_called()

    detector.sensor_preflight_pending = False
    until(lambda: not window.isVisible())
    detector.shutdown.assert_called_once()
