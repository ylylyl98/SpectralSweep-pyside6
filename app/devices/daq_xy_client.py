"""Client for the DAQ XY Control app's loopback command server.

SpectralSweep never opens the NI-DAQ analog outputs itself.  The DAQ XY
Control app keeps sole ownership of them and applies its own ramp, limits,
"Enable output" gate and readback verification; this module only asks it to
move and waits for its verified reply.

Protocol: newline-delimited JSON over TCP on 127.0.0.1.
  request  {"id": n, "method": "...", "params": {...}}
  reply    {"id": n, "ok": true, "result": {...}}
           {"id": n, "ok": false, "error": {"code": "...", "message": "..."}}
"""
from __future__ import annotations

import itertools
import json
import socket
import threading
import time

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

_ERROR_HINTS = {
    "not_connected": "DAQ XY Control is not connected to the DAQ. Click Connect in that app.",
    "output_disabled": "Output is disabled in DAQ XY Control. Turn on Enable output in that app.",
    "out_of_range": "The requested position is outside the scanner range.",
    "busy": "DAQ XY Control is already executing a remote move.",
    "superseded": "The scanner target was changed in DAQ XY Control during the move.",
    "failed": "DAQ XY Control could not verify the move.",
    "cancelled": "The move was cancelled.",
}


class XYScannerError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        self.code = str(code or "error")
        hint = _ERROR_HINTS.get(self.code, "")
        detail = str(message or "").strip()
        # The DAQ app's own wording only adds information when a move failed.
        text = f"{hint} ({detail})" if hint and detail and self.code == "failed" else (hint or detail)
        super().__init__(text or self.code)


class XYScannerCancelled(XYScannerError):
    def __init__(self, message: str = ""):
        super().__init__("cancelled", message)


class DaqXYClient:
    """Blocking client; safe to share between the GUI and one worker thread."""

    position_unit = "V"

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
                 connect_timeout_s: float = 2.0, reply_timeout_s: float = 5.0,
                 move_timeout_s: float = 180.0):
        self.host = str(host or DEFAULT_HOST)
        self.port = int(port)
        self._connect_timeout_s = float(connect_timeout_s)
        self._reply_timeout_s = float(reply_timeout_s)
        self._move_timeout_s = float(move_timeout_s)
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self.server_info: dict = {}

    # ── connection ────────────────────────────────────────────────────────────
    def connect(self) -> dict:
        with self._lock:
            self.close()
            try:
                self._sock = socket.create_connection((self.host, self.port), timeout=self._connect_timeout_s)
            except OSError as exc:
                raise XYScannerError(
                    "unreachable",
                    f"Cannot reach DAQ XY Control at {self.host}:{self.port}. Start that app "
                    f"(version with remote control) and check the port. ({exc})") from exc
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._buffer = b""
            self.server_info = self._call("ping")
            return dict(self.server_info)

    def close(self) -> None:
        with self._lock:
            sock, self._sock = self._sock, None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    # ── transport ─────────────────────────────────────────────────────────────
    def _send(self, method: str, params: dict | None = None) -> int:
        if self._sock is None:
            raise XYScannerError("unreachable", "Not connected to DAQ XY Control.")
        request_id = next(self._ids)
        line = json.dumps({"id": request_id, "method": method, "params": params or {}}) + "\n"
        try:
            self._sock.sendall(line.encode("utf-8"))
        except OSError as exc:
            self.close()
            raise XYScannerError("unreachable", f"Lost the connection to DAQ XY Control. ({exc})") from exc
        return request_id

    def _read_reply(self, request_id: int, timeout_s: float, stop_event=None) -> dict | None:
        """Return the reply for ``request_id``; None when ``stop_event`` fires first."""
        deadline = time.monotonic() + timeout_s
        while True:
            while b"\n" in self._buffer:
                raw, self._buffer = self._buffer.split(b"\n", 1)
                if not raw.strip():
                    continue
                try:
                    reply = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(reply, dict) and reply.get("id") == request_id:
                    return reply
            if stop_event is not None and stop_event.is_set():
                return None
            if time.monotonic() >= deadline:
                raise XYScannerError("timeout", "DAQ XY Control did not answer in time.")
            try:
                self._sock.settimeout(0.05)
                chunk = self._sock.recv(65536)
            except socket.timeout:
                continue
            except (OSError, AttributeError) as exc:
                self.close()
                raise XYScannerError("unreachable", f"Lost the connection to DAQ XY Control. ({exc})") from exc
            if not chunk:
                self.close()
                raise XYScannerError("unreachable", "DAQ XY Control closed the connection.")
            self._buffer += chunk

    @staticmethod
    def _result(reply: dict) -> dict:
        if reply.get("ok"):
            result = reply.get("result")
            return result if isinstance(result, dict) else {}
        error = reply.get("error") if isinstance(reply.get("error"), dict) else {}
        code = str(error.get("code") or "error")
        if code == "cancelled":
            raise XYScannerCancelled(str(error.get("message") or ""))
        raise XYScannerError(code, str(error.get("message") or ""))

    def _call(self, method: str, params: dict | None = None, *, timeout_s: float | None = None) -> dict:
        with self._lock:
            request_id = self._send(method, params)
            return self._result(self._read_reply(request_id, timeout_s or self._reply_timeout_s))

    # ── commands ──────────────────────────────────────────────────────────────
    def ping(self) -> dict:
        return self._call("ping")

    def get_state(self) -> dict:
        return self._call("get_state")

    def get_position(self) -> tuple[float, float]:
        measured = self.get_state().get("measured_real")
        if not measured or len(measured) != 2:
            raise XYScannerError("not_connected", "")
        return float(measured[0]), float(measured[1])

    def stop(self) -> bool:
        return bool(self._call("stop").get("stopped"))

    def recover(self, x: float, y: float) -> tuple[float, float]:
        """After a failed verification: have the DAQ app read the hardware again.

        It switches output control back on only when the fresh readback is at
        (x, y); otherwise it raises and leaves output off.  Returns the readback.
        """
        measured = self._call("recover", {"x": float(x), "y": float(y)}).get("measured_real") or (x, y)
        return float(measured[0]), float(measured[1])

    def move_to(self, x: float, y: float, stop_event=None) -> tuple[float, float]:
        """Move and block until the DAQ app has verified the position.

        Returns the measured (x, y).  Raises XYScannerCancelled when
        ``stop_event`` is set while the move is in progress.
        """
        with self._lock:
            request_id = self._send("move_real", {"x": float(x), "y": float(y)})
            reply = self._read_reply(request_id, self._move_timeout_s, stop_event)
            if reply is None:
                # Ask the DAQ app to hold where it is.  Its "cancelled" reply to
                # the move arrives first and is skipped by id while waiting.
                try:
                    stop_id = self._send("stop")
                    self._read_reply(stop_id, self._reply_timeout_s)
                except XYScannerError:
                    self.close()
                raise XYScannerCancelled("Stopped before the scanner reached the point.")
            result = self._result(reply)
        measured = result.get("measured_real") or result.get("target_real") or (x, y)
        return float(measured[0]), float(measured[1])


class MockXYScanner:
    """In-memory stand-in with the DaqXYClient interface (tests and --mock)."""

    position_unit = "V"

    def __init__(self, *, v_min: float = 0.0, v_max: float = 10.0, move_delay_s: float = 0.0):
        self.host, self.port = "mock", 0
        self.v_min, self.v_max = float(v_min), float(v_max)
        self.move_delay_s = float(move_delay_s)
        self.position = (5.0, 5.0)
        self.moves: list[tuple[float, float]] = []
        self.is_open = False
        self.server_info = {"app": "Mock XY scanner", "version": "mock", "protocol": 1}

    def connect(self) -> dict:
        self.is_open = True
        return dict(self.server_info)

    def close(self) -> None:
        self.is_open = False

    def ping(self) -> dict:
        return dict(self.server_info)

    def get_state(self) -> dict:
        return {"connected": True, "output_enabled": True, "moving": False,
                "target_real": list(self.position), "measured_real": list(self.position),
                "readback_uncertain": False, "v_min": self.v_min, "v_max": self.v_max, "unit": "V"}

    def get_position(self) -> tuple[float, float]:
        return self.position

    def stop(self) -> bool:
        return False

    def recover(self, x: float, y: float) -> tuple[float, float]:
        if abs(self.position[0] - x) > 0.01 or abs(self.position[1] - y) > 0.01:
            raise XYScannerError("failed", "Outputs are not at the expected position.")
        return self.position

    def move_to(self, x: float, y: float, stop_event=None) -> tuple[float, float]:
        x, y = float(x), float(y)
        if not (self.v_min <= x <= self.v_max and self.v_min <= y <= self.v_max):
            raise XYScannerError("out_of_range", "")
        if self.move_delay_s > 0:
            if stop_event is not None and stop_event.wait(self.move_delay_s):
                raise XYScannerCancelled("Stopped before the scanner reached the point.")
            elif stop_event is None:
                time.sleep(self.move_delay_s)
        self.position = (x, y)
        self.moves.append(self.position)
        return self.position
