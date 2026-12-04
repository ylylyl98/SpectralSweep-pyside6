"""Detect a dead LightField Automation connection without importing pythonnet."""

_LOST_MARKERS = (
    'failed to connect to an ipc port',
    'ipc port',
    'remotingexception',
    'has been disconnected',
    'disconnected from the server',
)

LIGHTFIELD_CONNECTION_LOST_MESSAGE = (
    'LightField is no longer running (closed or crashed). Restart LightField / reconnect the '
    'spectrometer, reload the experiment, then verify the physical output before acquiring.')


class LightFieldConnectionLost(RuntimeError):
    """The LightField process behind the cached Automation proxy is gone."""


def is_lightfield_connection_lost(error) -> bool:
    """True when an exception (or text) shows a dead .NET remoting channel."""
    seen = set()
    pending = [error]
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, LightFieldConnectionLost):
            return True
        if isinstance(item, str):
            text = item.lower()
        else:
            text = (type(item).__name__ + ' ' + str(item)).lower()
            pending += [getattr(item, '__cause__', None), getattr(item, '__context__', None),
                        getattr(item, 'InnerException', None)]
        if any(marker in text for marker in _LOST_MARKERS):
            return True
    return False
