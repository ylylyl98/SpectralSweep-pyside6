import ast
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from controllers.lf6_controller import _LF6Worker


def test_empty_experiment_connects_once_without_acquisition_readiness(monkeypatch):
    setup = SimpleNamespace(is_ready=False, is_busy=False,
                            get_saved_experiments=lambda: ['saved'], close=Mock())
    factory = Mock(return_value=setup)
    monkeypatch.setitem(sys.modules, 'lf6_automation', SimpleNamespace(LF6Setup=factory))
    monkeypatch.setitem(sys.modules, 'app.devices.lf6_adapter', SimpleNamespace(SpectrometerLF6=Mock()))
    worker = _LF6Worker()
    worker.wait_until_ready = Mock(side_effect=TimeoutError('no loaded experiment'))
    worker._route_selected_detector = Mock(return_value=None)
    connected, errors = [], []
    worker.connected.connect(connected.append)
    worker.error.connect(errors.append)
    worker.connect_instrument(False, 'lightfield')
    worker.connect_instrument(False, 'lightfield')
    assert factory.call_count == 1
    assert not errors
    assert connected == [['saved'], ['saved']]
    assert worker._setup is setup
    assert not worker.is_ready
    worker.wait_until_ready.assert_not_called()


def load_setup_class(automation):
    tree = ast.parse(Path('lf6_automation.py').read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'LF6Setup')
    cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in ('__init__', 'close', 'check_connection')]
    ns = dict(Automation=automation, List={str: list}, String=str,
              ExperimentSettings=object(), SpectrometerSettings=object())
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<LF6 lifetime>', 'exec'), ns)
    return ns['LF6Setup']


def test_owned_automation_disposed_once_on_disconnect():
    auto = SimpleNamespace(LightFieldApplication=SimpleNamespace(Experiment=object()), Dispose=Mock())
    setup = load_setup_class(lambda *a: auto)()
    setup.close()
    setup.close()
    auto.Dispose.assert_called_once()


def test_constructor_failure_disposes_created_automation():
    class Broken:
        Dispose = Mock()
        @property
        def LightFieldApplication(self):
            raise RuntimeError('SDK initialization failed')
    auto = Broken()
    import pytest
    with pytest.raises(RuntimeError, match='initialization'):
        load_setup_class(lambda *a: auto)()
    auto.Dispose.assert_called_once()


IPC_ERROR = ('Failed to connect to an IPC Port: The system cannot find the file specified.\n'
             '   at PrincetonInstruments.LightField.AddIns.Contracts.IExperimentContract.Exists(String setting)')


def test_close_tolerates_dispose_on_dead_channel():
    auto = SimpleNamespace(LightFieldApplication=SimpleNamespace(Experiment=object()),
                           Dispose=Mock(side_effect=RuntimeError(IPC_ERROR)))
    setup = load_setup_class(lambda *a: auto)()
    setup.close()
    assert setup.auto is None
    auto.Dispose.side_effect = RuntimeError('other failure')
    setup = load_setup_class(lambda *a: auto)()
    import pytest
    with pytest.raises(RuntimeError, match='other failure'):
        setup.close()
    assert setup.auto is auto


def test_optics_read_raises_connection_lost_on_ipc_error():
    import pytest
    from app.devices.lightfield_optics import ensure_output_route, read_optics
    from app.lightfield_connection import LightFieldConnectionLost

    def make(error):
        def exists(key):
            raise error
        return SimpleNamespace(experiment=SimpleNamespace(Exists=exists),
                               spectrometer_settings=SimpleNamespace(
                                   GratingSelected='g', OpticalPortExitSelected='e', GratingCenterWavelength='c'))
    with pytest.raises(LightFieldConnectionLost, match='no longer running'):
        read_optics(make(RuntimeError(IPC_ERROR)))
    with pytest.raises(LightFieldConnectionLost):
        ensure_output_route(make(RuntimeError(IPC_ERROR)), 'front')
    wrapped = RuntimeError('wrapper')
    wrapped.__cause__ = RuntimeError(IPC_ERROR)
    with pytest.raises(LightFieldConnectionLost):
        read_optics(make(wrapped))
    with pytest.raises(RuntimeError, match='Cannot read LightField output port: boom'):
        ensure_output_route(make(RuntimeError('boom')), 'front')


def _lost_worker(monkeypatch, factory):
    monkeypatch.setitem(sys.modules, 'lf6_automation', SimpleNamespace(LF6Setup=factory))
    monkeypatch.setitem(sys.modules, 'app.devices.lf6_adapter', SimpleNamespace(SpectrometerLF6=Mock()))
    worker = _LF6Worker()
    worker.wait_until_ready = Mock()
    errors = []
    worker.error.connect(errors.append)
    return worker, errors


def _dead_setup(**extra):
    from app.lightfield_connection import LightFieldConnectionLost
    return SimpleNamespace(get_saved_experiments=lambda: ['old'], close=Mock(),
                           check_connection=Mock(side_effect=LightFieldConnectionLost('dead')), **extra)


def _mock_peer(worker):
    peer = SimpleNamespace(close=Mock())
    worker._parked['andor_si'] = (peer, None, {'backend': 'mock_andor_si'}, [])
    worker._backend = 'andor_si'
    worker._setup = peer
    return peer


def test_switch_to_dead_lightfield_reconnects_once(monkeypatch):
    fresh = SimpleNamespace(get_saved_experiments=lambda: ['new'], close=Mock())
    factory = Mock(return_value=fresh)
    worker, errors = _lost_worker(monkeypatch, factory)
    worker._route_selected_detector = Mock(return_value=None)
    dead = _dead_setup()
    winspec = SimpleNamespace(lightfield=dead, close=Mock())
    worker._parked['lightfield'] = (dead, None, {'backend': 'lightfield'}, ['old'])
    worker._parked['winspec_ingaas'] = (winspec, None, {'backend': 'winspec_ingaas'}, [])
    _mock_peer(worker)
    worker.connect_instrument(False, 'lightfield')
    assert not errors
    assert factory.call_count == 1
    dead.close.assert_called_once()
    assert worker._setup is fresh
    assert worker._experiments == ['new']
    assert winspec.lightfield is fresh


def test_failed_reconnect_reports_clear_error_and_disconnect_works(monkeypatch):
    factory = Mock(side_effect=RuntimeError('cannot start LightField\n   at System.Stack.Trace()'))
    worker, errors = _lost_worker(monkeypatch, factory)
    worker._route_selected_detector = Mock(return_value=None)
    dead = _dead_setup()
    worker._parked['lightfield'] = (dead, None, {'backend': 'lightfield'}, [])
    peer = _mock_peer(worker)
    worker.connect_instrument(False, 'lightfield')
    assert factory.call_count == 1
    assert len(errors) == 1
    assert 'no longer running' in errors[0] and 'Stack.Trace' not in errors[0] and 'IPC' not in errors[0]
    assert worker._setup is peer and worker._backend == 'andor_si'
    assert 'lightfield' in worker._parked
    assert worker.disconnect_instrument() is True
    worker.disconnect_all()
    assert not worker._parked and worker._setup is None
    assert dead.close.call_count == 2  # heal attempt, then disconnect (idempotent in the real setup)
