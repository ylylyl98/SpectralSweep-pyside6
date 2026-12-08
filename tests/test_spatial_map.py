"""Spatial map: snake-ordered moves, one CSV row per point, and the DAQ XY client protocol."""
import csv
import json
import socket
import threading

import numpy as np
import pytest

from app.devices.daq_xy_client import DaqXYClient, MockXYScanner, XYScannerError
from utils.spatial_scan import axis_values, build_grid, gate_tokens, map_file_stem, pixel_index


class _FakeSpectrum:
    axis = np.linspace(700.0, 800.0, 5)

    def __init__(self):
        self.count = 0

    def calibration_wavelengths(self, force=False):
        return self.axis

    def acquire(self):
        self.count += 1
        return self.axis, np.full(self.axis.size, float(self.count))


class _FakeLF6:
    scan_axis_unit = "nm"
    setup = None
    is_connected = True

    def __init__(self):
        self.adapter = _FakeSpectrum()
        self.configured = None

    def configure_for_acquisition(self, **settings):
        self.configured = settings


class _FakeSMU:
    is_connected = True

    def __init__(self, log):
        self.device, self._log = self, log

    def set_gates(self, Vtg, Vbg, **_):
        self._log.append(("gates", Vbg, Vtg))

    def read_current_gates(self):
        return 1.5, -2.0

    def ramp_all_to_zero(self, **_):
        self._log.append("zero")


class _UnverifiedOnce(MockXYScanner):
    """The third move arrives, but the DAQ app reports it could not verify it."""

    def move_to(self, x, y, stop_event=None):
        position = super().move_to(x, y, stop_event)
        if len(self.moves) == 4:                    # gates entry + three moves
            raise XYScannerError("failed", "readback did not settle")
        return position


class _FakeScannerController:
    def __init__(self):
        self.adapter = _UnverifiedOnce()
        self.adapter.position = (1.0, 2.0)


def test_map_moves_in_snake_order_and_writes_one_row_per_point(tmp_path):
    from ui.spatial_map_panel import _SpatialMapWorker

    xs, ys = axis_values(4.0, 4.2, 3), axis_values(5.0, 5.1, 2)
    scanner, lf6 = _FakeScannerController(), _FakeLF6()
    params = {"points": build_grid(xs, ys), "x_values": list(xs), "y_values": list(ys),
              "settle_s": 0.0, "return_to_start": True, "center_nm": 750.0, "exp_ms": 10.0,
              "frames": 1, "out_path": str(tmp_path), "base_name": "map",
              "um_per_volt_x": 3.0, "um_per_volt_y": 3.0, "apply_gates": True,
              "gate_targets": {"Vbg": 1.5, "Vtg": -2.0}, "return_gates_to_zero": True,
              "ramp_step_V": 0.5, "step_delay_s": 0.0, "gate_settle_s": 0.0}
    scanner.adapter.moves = order = []
    worker = _SpatialMapWorker(params, scanner, lf6, smu_ctrl=_FakeSMU(order))
    seen = []
    worker.point.connect(lambda data: seen.append((data["ix"], data["iy"])))

    logged = []
    worker.log.connect(logged.append)
    path = worker._run_map(worker._p)
    assert sum("fresh readback is at the point" in line for line in logged) == 1

    assert order == [("gates", 1.5, -2.0), (4.0, 5.0), (4.1, 5.0), (4.2, 5.0),
                     (4.2, 5.1), (4.1, 5.1), (4.0, 5.1), "zero", (1.0, 2.0)]
    assert seen == [(0, 0), (1, 0), (2, 0), (2, 1), (1, 1), (0, 1)]
    rows = list(csv.reader(open(path, encoding="utf-8")))
    assert rows[0][:7] == ["point", "ix", "iy", "x_set_V", "y_set_V", "x_read_V", "y_read_V"]
    assert rows[0][7:9] == ["x_um", "y_um"] and float(rows[1][7]) == pytest.approx(12.0)
    assert rows[0][-5:] == [f"{w:.4f}" for w in _FakeSpectrum.axis] and len(rows) == 7
    assert [float(r[-1]) for r in rows[1:]] == [1, 2, 3, 4, 5, 6]
    assert [pixel_index(xs, v) for v in (3.9, 4.04, 4.06, 4.24, 4.3)] == [None, 0, 1, 2, None]
    assert gate_tokens({"Vbg": 1.5, "Vtg": -2.0, "Vbias": float("nan")}) == "Vbg1.5V_Vtg-2V"
    assert (map_file_stem("S1", xs, ys, center_nm=860.0, exposure_ms=150.0, tag="4K")
            == "S1_4K_map_X4-4.2V_Y5-5.1V_step100mV_860nm_150ms")
    assert lf6.configured == {"center_nm": 750.0, "exposure_ms": 10.0, "frames": 1}


def test_client_waits_for_the_move_reply_and_reports_server_errors():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn, conn.makefile("rwb") as stream:
            for line in stream:
                request = json.loads(line)
                if request["method"] == "ping":
                    reply = {"ok": True, "result": {"app": "DAQ XY Control", "protocol": 1}}
                elif request["params"]["x"] > 10:
                    reply = {"ok": False, "error": {"code": "out_of_range", "message": ""}}
                else:
                    stream.write(b'{"id": -1, "ok": true, "result": {}}\n')   # unrelated line is skipped
                    reply = {"ok": True, "result": {"measured_real": [request["params"]["x"] + 0.001, 2.0]}}
                stream.write((json.dumps({"id": request["id"], **reply}) + "\n").encode())
                stream.flush()

    threading.Thread(target=serve, daemon=True).start()
    client = DaqXYClient("127.0.0.1", listener.getsockname()[1])
    try:
        assert client.connect()["protocol"] == 1
        assert client.move_to(1.0, 2.0) == pytest.approx((1.001, 2.0))
        with pytest.raises(XYScannerError) as error:
            client.move_to(50.0, 2.0)
        assert error.value.code == "out_of_range"
    finally:
        client.close()
        listener.close()
