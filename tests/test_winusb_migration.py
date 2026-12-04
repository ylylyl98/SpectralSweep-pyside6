"""A transfer ZIP cannot replace an existing runtime or escape its private directory."""
import hashlib
import importlib
import json
from pathlib import Path
import uuid
import zipfile

import pytest


def migration_fixture(tmp_path, monkeypatch):
    from app.devices import winusb_binding as binding
    module = importlib.import_module('tools.winspec.migrate_winusb')
    monkeypatch.setattr(module, 'MUTEX', 'Local\\SpectralSweep-test-' + uuid.uuid4().hex)
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'helper.exe').write_bytes(b'fixture helper')
    (source / 'support').mkdir()
    (source / 'support/library.dll').write_bytes(b'fixture library')
    pins = {str(p.relative_to(source)).replace('\\', '/'): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in source.rglob('*') if p.is_file()}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'binding_protocol': 1, 'runtime_directory': 'runtime-v6-portable',
                                   'runtime_files': pins, 'release': 'fixture'}))
    monkeypatch.setattr(binding, 'PORTABLE_MANIFEST', manifest)
    monkeypatch.setattr(module, 'inspect_device', lambda **kw: pytest.fail('copying runtime touched PnP/device'))
    return module, source, tmp_path / 'transfer.zip', tmp_path / 'state'


def test_bundle_round_trip_is_verified_and_preserves_older_installation(tmp_path, monkeypatch):
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    old = state / 'runtime-v5'
    old.mkdir(parents=True)
    (old / 'original').write_bytes(b'keep')
    module.create_bundle(source, archive)
    installed = module.install_bundle(archive, state)
    assert installed == state / 'runtime-v6-portable'
    assert (installed / 'helper.exe').read_bytes() == b'fixture helper'
    assert (installed / 'support/library.dll').read_bytes() == b'fixture library'
    assert (old / 'original').read_bytes() == b'keep'
    assert not (state / 'device-binding.json').exists()
    assert module.install_bundle(archive, state) == installed
    (installed / 'helper.exe').write_bytes(b'changed')
    with pytest.raises(RuntimeError):
        module.install_bundle(archive, state)
    assert (installed / 'helper.exe').read_bytes() == b'changed'


@pytest.mark.parametrize('version', ['v7', 'v8', 'v9', 'v10'])
def test_temperature_candidate_installs_separately_and_switching_keeps_same_detector(tmp_path, monkeypatch, version):
    from app.devices import winusb_binding as binding
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    instance = r'USB\VID_0BD7&PID_A010\9&NEWPC&0&3'
    module.create_bundle(source, archive)
    stable = module.install_bundle(archive, state)
    binding.save_binding(state, instance)
    (source / 'helper.exe').write_bytes(b'temperature helper')
    temperature_release = binding.portable_release()
    temperature_release['runtime_files']['helper.exe'] = hashlib.sha256(b'temperature helper').hexdigest()
    temperature_release.update(runtime_directory='runtime-v7-temperature', temperature_protocol=1, release='temperature fixture')
    if version == 'v8':
        temperature_release.update(runtime_directory='runtime-v8-long-exposure', recipe_protocol=1,
                                   long_exposure_protocol=1, exposure_min_ms=10, exposure_max_ms=5000)
    if version in ('v9', 'v10'):
        temperature_release.update(runtime_directory='runtime-v9-microseconds', recipe_protocol=1,
                                   long_exposure_protocol=2, exposure_min_us=20,
                                   exposure_max_us=2**32-1, exposure_step_us=1, gain_protocol=1)
        malformed_older_manifest = tmp_path / 'unselected-v8.json'
        malformed_older_manifest.write_text('not a JSON document')
        monkeypatch.setattr(binding, 'LONG_EXPOSURE_MANIFEST', malformed_older_manifest)
    if version == 'v10':
        temperature_release.update(runtime_directory='runtime-v10-setpoint', setpoint_protocol=1, setpoint_c=-100.0)
    manifest = tmp_path / 'temperature-release.json'
    manifest.write_text(json.dumps(temperature_release))
    manifest_attribute = {'v7': 'TEMPERATURE_MANIFEST', 'v8': 'LONG_EXPOSURE_MANIFEST', 'v9': 'MICROSECOND_MANIFEST',
                          'v10': 'SETPOINT_MANIFEST'}
    monkeypatch.setattr(binding, manifest_attribute[version], manifest)
    transfer = tmp_path / 'temperature.zip'
    module.create_bundle(source, transfer, version)
    with pytest.raises(RuntimeError, match='manifest'):
        module.install_bundle(transfer, state)
    candidate = module.install_bundle(transfer, state, version)
    assert candidate != stable
    from app.devices.winusb_persistent import PersistentCaptureBridge
    previous = PersistentCaptureBridge(state_dir=state)
    assert previous.runtime_dir == stable and not previous.supports_temperature_readout
    with pytest.raises(RuntimeError, match='does not support'):
        previous.read_temperature(start_session=True)
    assert binding.select_release(state, {})['runtime_directory'] == stable.name
    claim = state / 'active.json'
    claim.write_text('{}')
    with pytest.raises(RuntimeError, match='owner'):
        module.use_runtime(state, version)
    claim.unlink()
    assert module.use_runtime(state, version)['device_instance'] == instance
    assert binding.select_release(state, {})['runtime_directory'] == candidate.name
    current = PersistentCaptureBridge(state_dir=state)
    assert current.runtime_dir == candidate and current.supports_temperature_readout
    assert current._release['device_instance'] == instance
    if version == 'v8':
        assert current.recipe_capabilities['exposure_max_ms'] == 5000
    assert current.temperature_setpoint_c is None  # known only after a session reports the write
    if version in ('v9', 'v10'):
        assert current.recipe_capabilities['exposure_min_ms'] == .020
        assert current.recipe_capabilities['exposure_max_ms'] == 4294967.295
        assert current.recipe_capabilities['exposure_step_ms'] == .001
        assert current.recipe_capabilities['integer_exposure'] is False
    module.use_runtime(state, 'v6')
    assert binding.select_release(state, {})['runtime_directory'] == stable.name
    (candidate / 'helper.exe').write_bytes(b'other')
    with pytest.raises(RuntimeError):
        module.use_runtime(state, version)
    assert binding.select_release(state, {})['runtime_directory'] == stable.name


@pytest.mark.parametrize('failure', [None, 'bad receipt', 'native shutdown error'])
@pytest.mark.parametrize('recipe_protocol', [None, 2])
def test_explicit_temperature_command_uses_no_capture_and_always_closes(tmp_path, monkeypatch, failure, recipe_protocol):
    from unittest.mock import Mock
    from app.devices import winusb_persistent
    from tools.winspec import migrate_winusb
    from utils.config import cfg
    result = {'session_id': 'test-session', 'request_id': 'test-request',
              'state': 'range_endpoint', 'temperature_c': None}
    bridge = Mock(spec=['read_temperature', 'close', '_fault', 'recipe_capabilities'])
    bridge.recipe_capabilities = {'long_exposure_protocol': 2} if recipe_protocol else None
    monkeypatch.setattr(cfg.lf6, 'local_winusb_controller_gain', 1)
    bridge._fault = 'native shutdown error' if failure == 'native shutdown error' else None
    bridge.read_temperature.return_value = result
    if failure == 'bad receipt':
        bridge.read_temperature.side_effect = RuntimeError(failure)
    monkeypatch.setattr(migrate_winusb, 'check', lambda state_dir: {})
    constructor = Mock(return_value=bridge)
    monkeypatch.setattr(winusb_persistent, 'PersistentCaptureBridge', constructor)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            migrate_winusb.read_temperature(tmp_path)
    else:
        data = migrate_winusb.read_temperature(tmp_path)
        assert data['state'] == 'range_endpoint' and data['controller_estimate_c'] is None
        assert data['physical_temperature_verified'] is False
    options = {'controller_gain': 1} if recipe_protocol else {}
    bridge.read_temperature.assert_called_once_with(start_session=True, **options)
    bridge.close.assert_called_once()
    constructor.assert_called_once_with(state_dir=tmp_path)


@pytest.mark.parametrize('name,content', [
    ('../escaped.txt', b'escape'), ('runtime/helper.exe', b'tampered duplicate'),
    ('runtime/unexpected.dll', b'extra'), ('manifest.json', b'changed manifest'),
])
def test_unknown_duplicate_or_traversing_zip_member_is_rejected_before_extraction(tmp_path, monkeypatch, name, content):
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    module.create_bundle(source, archive)
    with zipfile.ZipFile(archive, 'a') as stream:
        stream.writestr(name, content)
    with pytest.raises((ValueError, RuntimeError)):
        module.install_bundle(archive, state)
    assert not state.exists()
    assert not (tmp_path / 'escaped.txt').exists()


def test_corrupt_payload_cannot_publish_runtime_or_binding(tmp_path, monkeypatch):
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    module.create_bundle(source, archive)
    damaged = tmp_path / 'damaged.zip'
    with zipfile.ZipFile(archive) as original, zipfile.ZipFile(damaged, 'w') as output:
        for name in original.namelist():
            output.writestr(name, b'changed' if name == 'runtime/helper.exe' else original.read(name))
    with pytest.raises(RuntimeError, match='changed'):
        module.install_bundle(damaged, state)
    assert not (state / 'runtime-v6-portable').exists()
    assert not (state / 'device-binding.json').exists()


def test_enrollment_rejects_non_winusb_device_without_binding(tmp_path, monkeypatch):
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    module.create_bundle(source, archive)
    module.install_bundle(archive, state)
    def unavailable(**kwargs):
        raise RuntimeError('Driver is not WinUSB')
    monkeypatch.setattr(module, 'inspect_device', unavailable)
    with pytest.raises(RuntimeError, match='WinUSB'):
        module.enroll(state, r'USB\VID_0BD7&PID_A010\9&NEWPC&0&3')
    assert not (state / 'device-binding.json').exists()


def test_transfer_manifest_survives_git_checkout_line_endings(tmp_path, monkeypatch):
    from app.devices import winusb_binding as binding
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    module.create_bundle(source, archive)
    content = json.loads(binding.PORTABLE_MANIFEST.read_text())
    binding.PORTABLE_MANIFEST.write_bytes((json.dumps(content, indent=4) + '\n').replace('\n', '\r\n').encode())
    assert module.install_bundle(archive, state).is_dir()


@pytest.mark.parametrize('close_error', [False, True])
def test_detector_test_exports_and_distinguishes_cleanup_from_success(tmp_path, monkeypatch, close_error):
    from tests.test_winusb_persistent import bridge
    from app.devices import winusb_persistent as persistent
    module = importlib.import_module('tools.winspec.migrate_winusb')
    owner, processes = bridge(tmp_path, monkeypatch)
    if close_error:
        script = tmp_path / 'helper.py'
        script.write_text(script.read_text().replace('completed_frames=completed,error=0',
            'completed_frames=completed,error=29') + '\nsys.exit(1)\n')
    monkeypatch.setattr(persistent, 'PersistentCaptureBridge', lambda **kw: owner)
    monkeypatch.setattr(module, 'check', lambda state: {'owner_record_present': False})
    monkeypatch.setenv('SPECTRALSWEEP_HISTORY_PATH', str(tmp_path / 'history.sqlite'))
    output = tmp_path / 'exports'
    if close_error:
        with pytest.raises(RuntimeError, match='closed with error'):
            module.capture(owner.state_dir, output, frames=2)
        assert not (output / 'result.json').exists()
    else:
        result = module.capture(owner.state_dir, output, frames=2)
        assert len(result['frames']) == 2 and result['normal_close_verified']
        assert (output / 'result.json').is_file()
    assert len(list(output.glob('*.csv'))) == 2
    assert all(p.poll() is not None for p in processes)
    assert not owner._claim.exists()


def test_active_owner_blocks_enrollment_even_when_runtime_and_pnp_are_valid(tmp_path, monkeypatch):
    module, source, archive, state = migration_fixture(tmp_path, monkeypatch)
    module.create_bundle(source, archive)
    module.install_bundle(archive, state)
    monkeypatch.setattr(module, 'inspect_device', lambda **kw: {'service': 'WINUSB'})
    (state / 'active.json').write_text('{}')
    with pytest.raises(RuntimeError, match='owner'):
        module.enroll(state, r'USB\VID_0BD7&PID_A010\9&NEWPC&0&3')
    assert not (state / 'device-binding.json').exists()


def test_v10_manifest_requires_the_fixed_setpoint_and_older_releases_reject_one(tmp_path, monkeypatch):
    from app.devices import winusb_binding as binding
    release = binding.portable_release('v10')
    assert (release['setpoint_protocol'], release['setpoint_c'], release['runtime_directory']) == (1, -100.0, 'runtime-v10-setpoint')
    assert release['runtime_files'] != binding.portable_release('v9')['runtime_files']
    for damage in ({'setpoint_c': -80.0}, {'setpoint_c': -100}, {'setpoint_protocol': 2}, {'setpoint_protocol': None}):
        changed = tmp_path / 'changed.json'
        changed.write_text(json.dumps({**release, **damage}))
        monkeypatch.setattr(binding, 'SETPOINT_MANIFEST', changed)
        with pytest.raises(RuntimeError, match='cooling setpoint'):
            binding.portable_release('v10')
    older = tmp_path / 'older.json'
    older.write_text(json.dumps({**binding.portable_release('v9'), 'setpoint_protocol': 1, 'setpoint_c': -100.0}))
    monkeypatch.setattr(binding, 'MICROSECOND_MANIFEST', older)
    with pytest.raises(RuntimeError, match='Unexpected cooling setpoint'):
        binding.portable_release('v9')
