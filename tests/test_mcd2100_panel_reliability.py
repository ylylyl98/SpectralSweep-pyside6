import concurrent.futures
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtWidgets import QMessageBox, QWidget
import pytest

from controllers.attodry2100_controller import (
    AttoDRY2100Controller, DisplayTelemetryUpdate, RequestState,
)
from tests.quick_helpers import drain_qt_deletions, quick_application
from tests.test_mcd2100_panel import FakeController, FakeHandle
from ui.mcd2100_panel import MCD2100Panel
from ui.quick_controls import PanelCommandAdapter
from utils.mcd_common import MODE_DIRECT


@pytest.fixture
def panel():
    quick_application()
    parent = QWidget()
    panel = MCD2100Panel(FakeController(), parent=parent)
    panel.temperature_control_enabled.setChecked(False)
    yield panel
    panel.shutdown(timeout_ms=0)
    parent.deleteLater()
    drain_qt_deletions()


def temperature(sample, setpoint):
    return SimpleNamespace(
        sample_temperature_k=sample, sample_setpoint_k=setpoint,
        sample_control_active=True, vti_temperature_k=2.0,
    )


@pytest.mark.parametrize("attribute, poll", [
    ("_connect_handle", "_poll_connect"),
    ("_disconnect_handle", "_poll_disconnect"),
    ("_temperature_apply_handle", "_poll_apply_temperature"),
    ("_temperature_monitor_handle", "_poll_applied_temperature"),
    ("_field_stop_handle", "_poll_field_stop"),
])
def test_terminal_state_does_not_release_an_undrained_operation(panel, attribute, poll):
    handle = FakeHandle(state="SUCCEEDED")
    handle.drained_done = False
    handle.result = Mock()
    handle.wait_drained = Mock()
    setattr(panel, attribute, handle)
    getattr(panel, poll)()
    assert getattr(panel, attribute) is handle
    handle.result.assert_not_called()
    handle.wait_drained.assert_not_called()
    setattr(panel, attribute, None)


def test_disconnect_clears_temperature_until_current_connection_refreshes(panel):
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(4.25, 17.0), 1.0, 1))
    assert panel._filename_temperature() == (4.25, "live_sample_readback")
    assert panel._last_sample_setpoint_k == 17.0

    panel.controller.disconnected.emit()
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(5.25, 18.0), 2.0, 1))
    assert panel.sample_temperature_value.text() == "N/A"
    assert panel.sample_temperature_setpoint_value.text() == "N/A"
    assert panel._last_sample_setpoint_k is None
    assert "filename temperature unavailable" in panel._condition_summary.text()

    panel.controller.generation = 2
    panel.controller.connected.emit(None)
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(5.25, 18.0), 2.0, 1))
    with pytest.raises(ValueError, match="Connect temperature telemetry"):
        panel._filename_temperature()
    assert panel._last_sample_setpoint_k is None

    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(6.5, 19.0), 3.0, 2))
    assert panel._filename_temperature() == (6.5, "live_sample_readback")
    assert panel._last_sample_setpoint_k == 19.0


def test_invalid_temperature_clears_old_filename_and_setpoint(panel, monkeypatch):
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(4.25, 17.0), 1.0, 1))
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(float("nan"), None), 2.0, 1))
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(4.25, 17.0), 1.0, 1))
    assert panel.sample_temperature_value.text() == "N/A"
    assert panel.sample_temperature_setpoint_value.text() == "N/A"
    assert panel._last_sample_setpoint_k is None
    assert panel._last_temperature_success_at == 1.0
    assert "filename temperature unavailable" in panel._condition_summary.text()

    panel.temperature_control_enabled.setChecked(True)
    panel.sample_target.setValue(55.0)
    assert panel._filename_temperature() == (55.0, "controlled_target")
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", confirm)
    panel.apply_temperature_btn.click()
    confirm.assert_not_called()
    assert panel.controller.temperature_configure_calls[0][0] == 55.0
    panel._poll_apply_temperature()


def test_failed_background_temperature_request_publishes_unavailable_readback(panel):
    panel._on_temperature_snapshot(DisplayTelemetryUpdate(temperature(4.25, 17.0), 1.0, 1))
    cycle = object()
    controller = SimpleNamespace(
        _display_poll_cycle=cycle, _display_polling_enabled=False, _generation=1,
        display_temperature_updated=SimpleNamespace(emit=panel._on_temperature_snapshot),
        display_cycle_finished=Mock(),
    )
    handle = FakeHandle(error=ValueError("non-finite sample temperature"), state="FAILED")
    handle.state = RequestState.FAILED
    handle.completed_at = 2.0
    handle.generation = 1

    AttoDRY2100Controller._poll_display_temperature(controller, cycle, handle)

    assert panel._last_sample_temperature_k is None
    assert panel._last_sample_setpoint_k is None
    assert panel._last_temperature_success_at == 1.0
    assert panel.temperature_apply_status.text() == "Temperature telemetry unavailable"
    controller.display_cycle_finished.emit.assert_called_once_with(1)


def test_gate_row_edit_identifies_and_replaces_the_loaded_row(panel):
    panel._seed_condition_table([
        {"mode": MODE_DIRECT, "input_a": 1.0, "input_b": 1.0, "enabled": False},
        {"mode": MODE_DIRECT, "input_a": 2.0, "input_b": 2.0, "enabled": True},
    ])
    panel._condition_table.selectRow(0)
    panel._edit_condition_btn.click()
    panel._condition_table.selectRow(1)
    panel._gate_entry_a.setText("3.5")
    assert panel._gate_entry_add.text() == "Replace row 1 with 1 row"
    panel._gate_entry_add.click()

    first, second = panel._condition_rows_raw()
    assert float(first["input_a"]) == 3.5
    assert first["enabled"] is False
    assert float(second["input_a"]) == 2.0


def test_gate_row_edit_target_clears_when_table_is_replaced(panel):
    panel._condition_table.selectRow(0)
    panel._edit_condition_btn.click()
    panel._seed_condition_table([{"mode": MODE_DIRECT, "input_a": 1.0, "input_b": 1.0}])
    assert panel._gate_edit_row is None
    assert panel._gate_entry_add.text().startswith("Add ")


def test_endpoint_stop_uses_explicit_confirmation_and_drains_shared_owner(panel, monkeypatch):
    pending = SimpleNamespace(state=SimpleNamespace(name="TIMED_OUT_DRAINING"), drained_done=False)
    pending.wait_drained = Mock(side_effect=concurrent.futures.TimeoutError())
    stop = Mock(return_value=pending)
    monkeypatch.setattr(panel.controller, "request_stop", stop)
    confirm = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", confirm)
    interlock = Mock()
    panel.run_state_changed.connect(interlock)

    panel._on_terminal({"status": "FAILED", "field_control_left_active": True})
    assert "Field control may be active" in panel.status.text()
    adapter = PanelCommandAdapter("MCD 2100", {"stop": panel.stop_btn}, parent=panel)
    assert adapter.presenter.snapshot["actions"][0]["text"] == "Stop field"
    stop.assert_not_called()

    adapter.presenter.invoke("stop")
    confirm.assert_called_once()
    stop.assert_not_called()
    interlock.assert_not_called()

    confirm.return_value = QMessageBox.StandardButton.Yes
    adapter.presenter.invoke("stop")
    stop.assert_called_once()
    panel._poll_field_stop()
    assert not panel.start_btn.isEnabled()
    assert not panel.prepare_magnet_btn.isEnabled()
    assert not panel.stop_btn.isEnabled()
    interlock.assert_called_once_with(True)

    pending.drained_done = True
    pending.wait_drained.side_effect = None
    panel._poll_field_stop()
    assert interlock.call_args_list[-1].args == (False,)
    assert panel.status.text() == "Field control stopped after endpoint timeout"
    assert not panel.stop_btn.isEnabled()
    assert panel.start_btn.isEnabled()
    adapter.shutdown()


def test_endpoint_stop_rechecks_interlock_after_confirmation(panel, monkeypatch):
    panel._on_terminal({"status": "FAILED", "field_control_left_active": True})

    def confirm(*args):
        panel.set_externally_busy(True)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    panel.stop_btn.click()
    assert panel.controller.stop_calls == 0
    assert not panel.stop_btn.isEnabled()
