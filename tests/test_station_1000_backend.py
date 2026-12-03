"""Verify the attoDRY 1000 optical policy without connecting to hardware."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from controllers.lf6_controller import LF6Controller, _LF6Worker
from tests.quick_helpers import drain_qt_deletions, quick_application
from utils import config


@pytest.fixture
def settings(monkeypatch):
    lf6 = config.AppConfig().lf6
    monkeypatch.setattr(config.cfg, "lf6", lf6)
    monkeypatch.setattr(config.cfg, "save", Mock())
    return lf6


def test_station_1000_effective_policy_preserves_config_and_equivalent_profile(settings):
    standard = "PIXIS front + WinSpec side"
    conventional = {"lightfield": "front", "winspec_ingaas": "side"}
    customized = {"lightfield": "fixed_front", "winspec_ingaas": "disabled"}
    settings.optical_profiles.update({"Legacy custom": customized, "Existing calibration profile": conventional})
    settings.optical_profile = "Legacy custom"
    settings.winspec_acquisition_backend = "pvcam"

    for station in ("default", "attodry2100"):
        settings.station_id = station
        assert settings.effective_optical_profile == "Legacy custom"
        assert settings.effective_output_route("lightfield") == "fixed_front"
        assert settings.effective_output_route("winspec_ingaas") == "disabled"
        assert settings.effective_winspec_acquisition_backend == "pvcam"

    settings.station_id = config.ATTO1000_STATION_ID
    assert set(config.ATTO1000_BACKENDS) == set(conventional)
    assert settings.effective_optical_profile == standard
    for backend, route in conventional.items():
        assert settings.effective_output_route(backend) == route
    assert settings.effective_winspec_acquisition_backend == "winusb_local"
    assert settings.optical_profile == "Legacy custom"
    assert settings.optical_profiles["Legacy custom"] == customized
    assert settings.winspec_acquisition_backend == "pvcam"

    settings.optical_profile = "Existing calibration profile"
    assert settings.effective_optical_profile == "Existing calibration profile"


def test_worker_1000_switches_between_front_and_side_using_local_usb(settings, monkeypatch):
    settings.station_id = config.ATTO1000_STATION_ID
    settings.winspec_acquisition_backend = "winspec"
    lightfield = Mock(is_ready=True, is_busy=False)
    lightfield.get_saved_experiments.return_value = []
    fake_lf_sdk = SimpleNamespace(LF6Setup=Mock(return_value=lightfield))
    monkeypatch.setitem(sys.modules, "lf6_automation", fake_lf_sdk)
    monkeypatch.setattr("app.devices.lf6_adapter.SpectrometerLF6", Mock())
    local = Mock(lightfield=lightfield, is_ready=True, is_busy=False,
                 identity={"backend": "winspec_ingaas", "acquisition_backend": "winusb_local"})
    local.get_saved_experiments.return_value = []
    local_factory = Mock(return_value=local)
    xp_factory = Mock(side_effect=AssertionError("1000 must not open the XP transport"))
    monkeypatch.setattr("app.devices.winusb_ingaas.LocalWinUSBSetup", local_factory)
    monkeypatch.setattr("app.devices.winspec_adapter.WinSpecSetup", xp_factory)

    def read_verified_route(setup, route, **_):
        assert setup is lightfield
        return {"output_port": {"front": "FrontExit", "side": "SideExit"}[route]}

    route = Mock(side_effect=read_verified_route)
    monkeypatch.setattr("app.devices.lightfield_optics.ensure_output_route", route)
    worker = _LF6Worker()
    monkeypatch.setattr(worker, "wait_until_ready", Mock())
    errors = []
    worker.error.connect(errors.append)
    worker.connect_instrument(False, "lightfield")
    assert worker.setup is lightfield
    assert lightfield.detector_output_route == "front"
    # LightField can start empty. After loading an experiment, Use setup on
    # the same PIXIS session applies its exit without connecting a second time.
    worker.connect_instrument(False, "lightfield")
    assert route.call_args.args == (lightfield, "front")
    worker.connect_instrument(False, "winspec_ingaas")
    assert worker.setup is local and worker.identity["output_route"] == "side"
    assert local_factory.call_args.args == (lightfield,)
    assert local_factory.call_args.kwargs["output_route"] == "side"
    assert route.call_args.args == (lightfield, "side")
    worker.connect_instrument(False, "lightfield")
    assert worker.setup is lightfield and worker.identity["output_route"] == "front"
    assert route.call_args.args == (lightfield, "front")
    assert not errors
    xp_factory.assert_not_called()
    assert fake_lf_sdk.LF6Setup.call_count == 1
    lightfield.close.assert_not_called()
    local.close.assert_not_called()


@pytest.fixture
def controller():
    quick_application()
    owner = LF6Controller()
    try:
        yield owner
    finally:
        owner.shutdown()
        owner.deleteLater()
        drain_qt_deletions()


@pytest.mark.parametrize("parked", [False, True], ids=["active", "parked"])
@pytest.mark.parametrize("entering", [False, True], ids=["leaving-1000", "entering-1000"])
def test_station_transition_requires_no_detector_connections(settings, controller, parked, entering):
    station = config.ATTO1000_STATION_ID
    original, target = ("default", station) if entering else (station, "default")
    settings.station_id = original
    worker = controller._worker
    setup = Mock(is_ready=True, is_busy=False)
    identity = {"backend": "lightfield", "output_route": "front"}
    if parked:
        worker._parked["lightfield"] = (setup, Mock(), identity, [])
    else:
        worker._backend, worker._setup, worker._adapter, worker._identity = "lightfield", setup, Mock(), identity
    changed, errors = [], []
    controller.station_changed.connect(changed.append)
    controller.error.connect(errors.append)
    try:
        assert not controller.set_station(target)
        assert settings.station_id == original
        assert not changed and errors
        config.cfg.save.assert_not_called()
    finally:
        worker._parked.clear()
        worker._setup = worker._adapter = None


def test_station_change_rolls_back_if_saving_fails(settings, controller):
    settings.backend = "andor_si"
    config.cfg.save.side_effect = OSError("test configuration unavailable")
    changed, errors = [], []
    controller.station_changed.connect(changed.append)
    controller.error.connect(errors.append)
    assert not controller.set_station(config.ATTO1000_STATION_ID)
    assert settings.station_id == "default"
    assert settings.backend == "andor_si"
    assert not changed
    assert any("test configuration unavailable" in message for message in errors)


def test_station_change_saves_offline_transition(settings, controller):
    settings.backend = "winspec_ingaas"
    changed = []
    controller.station_changed.connect(changed.append)
    station = config.ATTO1000_STATION_ID
    assert controller.set_station(station)
    assert settings.station_id == station
    assert settings.backend == "winspec_ingaas"
    assert changed == [station]
    config.cfg.save.assert_called_once_with()


@pytest.mark.parametrize(("backend", "use_mock"), [
    ("andor_si", False), ("andor_ingaas", False), ("lightfield", True), ("winspec_ingaas", True),
])
def test_worker_1000_rejects_unsupported_connection_before_light_path(settings, monkeypatch, backend, use_mock):
    settings.station_id = config.ATTO1000_STATION_ID
    worker = _LF6Worker()
    route = Mock()
    monkeypatch.setattr(worker, "ensure_light_path", route)
    errors = []
    worker.error.connect(errors.append)
    worker.connect_instrument(use_mock, backend)
    assert not worker.connected_backends
    assert any("1000" in message for message in errors)
    route.assert_not_called()


@pytest.mark.parametrize(("backend", "use_mock"), [("andor_ingaas", False), ("lightfield", True)])
def test_public_1000_connection_rejection_does_not_change_selected_backend(settings, controller, backend, use_mock):
    settings.station_id = config.ATTO1000_STATION_ID
    settings.backend = "winspec_ingaas"
    rejected, dispatched = [], []
    controller.error.connect(rejected.append)
    controller._connect_requested.connect(lambda *args: dispatched.append(args))
    controller.connect_instrument(use_mock=use_mock, backend=backend)
    assert not dispatched and rejected
    assert settings.backend == "winspec_ingaas"


@pytest.mark.parametrize(("backend", "selected", "mismatch"), [
    ("lightfield", "front", "SideExit"),
    ("winspec_ingaas", "side", "FrontExit"),
])
def test_worker_1000_refuses_manual_mismatched_port_before_other_writes(
    settings, monkeypatch, backend, selected, mismatch
):
    settings.station_id = config.ATTO1000_STATION_ID
    worker = _LF6Worker()
    lightfield = SimpleNamespace()
    worker._backend = backend
    worker._setup = lightfield if backend == "lightfield" else SimpleNamespace(lightfield=lightfield)
    worker._identity = {"backend": backend, "output_route": selected}
    write = Mock()
    monkeypatch.setattr("app.devices.lightfield_optics.apply_optics", write)
    errors = []
    worker.error.connect(errors.append)
    worker.lightfield_optics({"output_port": mismatch, "wavelength_nm": 1200.})
    assert errors
    write.assert_not_called()
    errors.clear()
    compatible = {"front": "FrontExit", "side": "SideExit"}[selected]
    write.return_value = {"output_port": compatible, "wavelength_nm": 1200.}
    worker.lightfield_optics({"output_port": compatible, "wavelength_nm": 1200.})
    write.assert_called_once()
    assert write.call_args.args[0] is lightfield
    assert write.call_args.args[1]["wavelength_nm"] == 1200.
    assert not errors
