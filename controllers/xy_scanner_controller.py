"""Qt controller for the XY scanner owned by the DAQ XY Control app.

The scanner outputs stay with DAQ XY Control; this controller only holds the
loopback client (``app.devices.daq_xy_client``).  Connecting is a local TCP
ping with a short timeout, so it runs on the caller's thread.  Workers use
``adapter`` directly; the client serialises its own requests.

Signals:
  connected(dict)     server info from ping
  disconnected()
  error(str)
"""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from app.devices.daq_xy_client import DaqXYClient, MockXYScanner, XYScannerError


class XYScannerController(QObject):
    connected = Signal(object)
    disconnected = Signal()
    error = Signal(str)

    def __init__(self, parent=None, *, client_factory=DaqXYClient):
        super().__init__(parent)
        self._client_factory = client_factory
        self._adapter = None

    @property
    def adapter(self):
        return self._adapter

    @property
    def is_connected(self) -> bool:
        return bool(self._adapter is not None and getattr(self._adapter, "is_open", False))

    def identity(self) -> dict:
        adapter = self._adapter
        if adapter is None:
            return {}
        return {"model": "DAQ XY Control", "host": adapter.host, "port": adapter.port,
                **{f"server_{k}": v for k, v in dict(getattr(adapter, "server_info", {})).items()}}

    def connect_scanner(self, host: str, port: int, *, use_mock: bool = False):
        """Open the client; returns it, or None after emitting ``error``."""
        self.disconnect_scanner()
        adapter = MockXYScanner() if use_mock else self._client_factory(host, int(port))
        try:
            info = adapter.connect()
        except (XYScannerError, OSError, ValueError) as exc:
            self.error.emit(str(exc))
            return None
        self._adapter = adapter
        self.connected.emit(info)
        return adapter

    def disconnect_scanner(self) -> None:
        adapter, self._adapter = self._adapter, None
        if adapter is not None:
            try:
                adapter.close()
            finally:
                self.disconnected.emit()

    def shutdown(self) -> None:
        self.disconnect_scanner()
