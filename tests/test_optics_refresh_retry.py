"""The on-connect read-only optics refresh waits for the connection lock instead of raising an error."""
from types import SimpleNamespace

from ui import spectrum_panel
from ui.spectrum_panel import SpectrumPanel


class Controller:
    def __init__(self, locked):
        self.switching_locked = locked
        self.calls = 0

    def lightfield_optics(self, requested=None):
        assert requested is None  # a read-only refresh, never an apply
        if self.switching_locked:
            raise AssertionError('refresh must not be sent while the connection change is locked')
        self.calls += 1


def run(monkeypatch, controller, connected=True, attempts=0):
    scheduled = []
    monkeypatch.setattr(spectrum_panel.QTimer, 'singleShot', lambda delay, context, callback: scheduled.append((delay, callback)))
    panel = SimpleNamespace(_ctrl=controller, _connected=connected)
    panel._refresh_optics_when_unlocked = lambda attempts=0: SpectrumPanel._refresh_optics_when_unlocked(panel, attempts)
    SpectrumPanel._refresh_optics_when_unlocked(panel, attempts)
    return scheduled


def test_refresh_is_sent_immediately_when_unlocked(monkeypatch):
    controller = Controller(locked=False)
    assert run(monkeypatch, controller) == [] and controller.calls == 1


def test_refresh_retries_until_the_connection_lock_clears(monkeypatch):
    controller = Controller(locked=True)
    scheduled = run(monkeypatch, controller)
    assert controller.calls == 0 and len(scheduled) == 1 and scheduled[0][0] == 100
    controller.switching_locked = False
    scheduled[0][1]()  # the retry fires after the lock cleared
    assert controller.calls == 1


def test_refresh_gives_up_quietly_when_disconnected_or_locked_for_too_long(monkeypatch):
    assert run(monkeypatch, Controller(locked=False), connected=False) == []
    assert run(monkeypatch, Controller(locked=True), attempts=100) == []
