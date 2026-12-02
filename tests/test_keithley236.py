from __future__ import annotations

import sys
import types

import pytest

if "nidaqmx" not in sys.modules:
    try:
        import nidaqmx  # noqa: F401
    except ModuleNotFoundError:
        sys.modules["nidaqmx"] = types.SimpleNamespace(Task=object)

from iv_automation import Keith236Control, KeithControl, create_keithley_smu

ADDR = "GPIB0::17::INSTR"

_236_REPLIES = {
    "*IDN?": "NSDCV+00.000E+00,B0000\r",
    "U0X": "236A10  \r",
    "U1X": "ERS00000000000000000000000000\r",
    "U3X": "MSTG01,0,0K0M000,0N1R1T4,0,0,0V0Y0\r",
    "U4X": "IMPL,05F0,0O0P0S0W1Z0\r",
    "U5X": "ICP002.000E-06\r",
    "H0X": "+01.000E+00,+1.2345E-07\r",
}
_2400_REPLIES = {
    "*IDN?": "KEITHLEY INSTRUMENTS INC.,MODEL 2400,0824046,C21",
    ":SYST:ERR?": '0,"No error"',
    ":SENS:CURR:PROT?": "6e-07",
    ":SENS:CURR:RANG:AUTO?": "0",
    ":SENS:CURR:RANG?": "1e-06",
    ":SOUR:VOLT:RANG?": "20",
    ":TRIG:SOUR?": "IMM",
    "READ?": "0.0,0.0",
}


class _Resource:
    read_termination = None
    write_termination = None
    timeout = 5000

    def __init__(self, replies):
        self.replies = replies
        self.log = []  # ("w"|"q", command), in order
        self.clears = 0

    def write(self, command, *args, **kwargs):
        self.log.append(("w", command))

    def query(self, command, *args, **kwargs):
        self.log.append(("q", command))
        return self.replies[command]

    def clear(self):
        self.clears += 1

    def close(self):
        pass


class _Manager:
    def __init__(self, resource):
        self.resource = resource

    def open_resource(self, address, **kwargs):
        return self.resource


def _commands(res, kind=None):
    return [c for k, c in res.log if kind in (None, k)]


def _open236():
    res = _Resource(_236_REPLIES)
    inst = create_keithley_smu(
        address=ADDR,
        rm=_Manager(res),
        name="Vbg_SMU",
        variable_name="Vbg",
        configure_on_connect=False,
    )
    return res, inst


def test_factory_picks_driver_by_model():
    res, inst = _open236()
    assert isinstance(inst, Keith236Control)
    assert res.clears == 0
    assert _commands(res, "w")[0] == "X"
    assert _commands(res).index("U0X") > _commands(res).index("X")
    assert inst.model == "MODEL 236" and inst.firmware == "A10"

    old = _Resource(_2400_REPLIES)
    inst2 = create_keithley_smu(
        address=ADDR,
        rm=_Manager(old),
        name="Vbg_SMU",
        variable_name="Vbg",
        configure_on_connect=False,
    )
    assert type(inst2) is KeithControl


def test_connect_sequence_is_not_scpi():
    res, inst = _open236()
    start = len(res.log)
    inst.ensure_trigger_immediate(verify=False)
    inst.apply_compliance_settings(2e-6, None, 20.0)
    inst.set_volt_step(curr_compliance=2e-6, volt_compliance=20.0, output_on=False)
    settings = inst.read_compliance_settings()
    inst.ensure_trigger_immediate(verify=True)
    sent = _commands(res)[start:]
    assert sent and not [c for c in sent if c[0] in ":*"]
    assert "N1X" not in sent
    assert settings["curr"] == pytest.approx(2e-6)
    assert settings["volt"] == 20.0 and settings["volt_range_actual"] == 110.0
    assert inst.mode == "unconfigured"
    assert "S2X" in sent  # line-cycle integration
    # 110 V range steps in 10 mV; the setpoint check widens to match.
    assert inst.setpoint_resolution_V == pytest.approx(0.01)


def test_setpoint_check_allows_range_rounding():
    from app.devices.iv_adapter import IVDevice, SetpointVerificationError
    from iv_automation import IVSetup

    _res, inst = _open236()
    inst.apply_compliance_settings(2e-6, None, 20.0)
    device = IVDevice(IVSetup([inst]), role_map={"Vbg": ADDR})
    device.check_setpoint_readings({"Vbg": 0.125}, {"Vbg": (0.13, 0.0)})
    with pytest.raises(SetpointVerificationError):
        device.check_setpoint_readings({"Vbg": 0.125}, {"Vbg": (0.14, 0.0)})


def test_volt_step_and_read():
    res, inst = _open236()
    inst.apply_compliance_settings(2e-6, None, 20.0)
    start = len(res.log)
    inst.volt_step(1.0)
    writes = _commands(res, "w")
    assert "B1.00000E+00,3,100XH0X" in writes
    assert writes.index("N1X") < writes.index("B1.00000E+00,3,100XH0X")
    assert inst.read_float() == (1.0, 1.2345e-07)
    with pytest.raises(ValueError):
        inst.volt_step(111.0)
    assert start <= len(res.log)
