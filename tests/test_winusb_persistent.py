"""Real pipe/process transport; only the external native helper is substituted."""
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.winusb_synthetic import write_capture, EEPROM_PINS
HELPER = r'''
import json,sys,shutil
from pathlib import Path
root,session,fixture,damage=Path(sys.argv[1]),sys.argv[2],Path(sys.argv[3]),sys.argv[4]
temperature_protocol=int(sys.argv[5])
root.mkdir()
for name in ('eeprom.bin','detector-eeprom.bin'): shutil.copyfile(fixture/name,root/name)
ready=dict(protocol=1,session_id=session,initialized=True,exposure_ms=100)
if temperature_protocol and damage!='temp-ready':ready['temperature_protocol']=temperature_protocol
(root/'ready.json').write_text(json.dumps(ready))
completed=0
for line in sys.stdin:
 if line.strip()=='Q': break
 if line.startswith('T '):
  _,request=line.split()
  value=dict(temperature_protocol=1,session_id=session,request_id=request,state='unlocked',
             temperature_c=-100.,raw_words=[150]*11,status_before=5,status_after=5)
  if damage=='temp-locked':value.update(state='locked',temperature_c=None,raw_words=[],status_before=4,status_after=None)
  if damage=='temp-final-lock':value.update(state='locked',temperature_c=None,status_after=4)
  if damage=='temp-endpoint':value.update(state='range_endpoint',temperature_c=None,raw_words=[9]+[0]*10)
  if damage=='temp-low-endpoint':value.update(state='range_endpoint',temperature_c=None,raw_words=[254]*11)
  if damage=='temp-wrong-id':value['request_id']='wrong'
  if damage=='temp-wrong-session':value['session_id']='wrong'
  if damage=='temp-invalid-word':value['raw_words'][-1]=65536
  if damage=='temp-invalid-status':value['status_after']=1
  if damage=='temp-numeric-endpoint':value.update(temperature_c=-25,raw_words=[0]*11)
  if damage=='temp-mismatched-estimate':value.update(temperature_c=-90)
  output=root/f'temperature-{request}.json'
  temporary=output.with_suffix('.partial')
  temporary.write_text(json.dumps(value));temporary.rename(output)
  continue
 _,sequence,request=line.split();sequence=int(sequence)
 frame=root/f'frame-{sequence:06d}';frame.mkdir()
 for name in ('frame-1024.bin','data82-transport.bin'):shutil.copyfile(fixture/name,frame/name)
 value=dict(protocol=1,session_id=session,request_id=request,sequence=sequence,exposure_ms=100,
 native_frame_count=1,bytes=1024,data_reads=1,copies=1,matched_results=1,drained=True,
 request_worker_joined=True,delivery_worker_joined=True,stop_reply_valid=True,
 stop_write_completed=True,transport_equal=True,error=0,session_elapsed_ms=10*sequence)
 if damage=='id':value['request_id']='previous'
 if damage=='sequence':value['sequence']=sequence+1
 if damage=='short':(frame/'frame-1024.bin').write_bytes(b'short')
 if damage=='worker':value['request_worker_joined']=False
 (frame/'frame.json').write_text(json.dumps(value));completed+=1
if damage!='close':
 (root/'closed.json').write_text(json.dumps(dict(protocol=1,session_id=session,cleanup_verified=True,completed_frames=completed,error=0)))
'''


def module():
    assert importlib.util.find_spec('app.devices.winusb_persistent'), 'Persistent app bridge missing'
    return importlib.import_module('app.devices.winusb_persistent')


def test_locked_receipt_reads_factory_default_from_verified_controller_image(tmp_path, monkeypatch):
    import hashlib
    import struct

    owner, _ = bridge(tmp_path, monkeypatch, 'temp-locked', temperature_protocol=1)
    image = bytearray(281)
    struct.pack_into('>Hhh', image, 211, 0x2038, -175, 2)
    pin = hashlib.sha256(image).hexdigest()
    (tmp_path / 'synthetic' / 'eeprom.bin').write_bytes(image)
    owner._release['eeprom_files'] = {**EEPROM_PINS, 'eeprom.bin': pin}
    monkeypatch.setattr(module(), 'TYPE10_CONTROLLER_EEPROM_SHA256', pin)
    try:
        receipt = owner.read_temperature(start_session=True)
        assert receipt['factory_default_c'] == -87.5
        assert receipt['state'] == 'locked' and receipt['temperature_c'] is None
    finally:
        owner.close()


def test_manifest_selects_new_runtime_without_replacing_previous_release(tmp_path, monkeypatch):
    target=module();release=target.manifest();release['runtime_directory']='runtime-v3'
    monkeypatch.setattr(target,'manifest',lambda:release)
    old=tmp_path/'runtime-v2';old.mkdir();(old/'preserved').write_text('p007')
    owner=target.PersistentCaptureBridge(state_dir=tmp_path)
    assert owner.runtime_dir==tmp_path/'runtime-v3'
    assert (old/'preserved').read_text()=='p007'


def bridge(tmp_path, monkeypatch, damage='none', temperature_protocol=0):
    target = module()
    fixture = write_capture(tmp_path / 'synthetic')
    release = target.manifest(); release.update(log_protocol=0, recipe_protocol=0, eeprom_files=EEPROM_PINS)
    if temperature_protocol:
        release['temperature_protocol'] = temperature_protocol
    monkeypatch.setattr(target, 'manifest', lambda: release)
    script = tmp_path/'helper.py'; script.write_text(HELPER)
    processes = []; real_popen = subprocess.Popen
    def launch(command, **kwargs):
        if Path(command[0]).name != 'persistent_ingaas.exe':
            return real_popen(command, **kwargs)
        proc = real_popen([sys.executable, str(script), command[3], command[4], str(fixture.resolve()),
                          damage, str(temperature_protocol)], **kwargs)
        processes.append(proc); return proc
    monkeypatch.setattr(target.subprocess, 'Popen', launch)
    monkeypatch.setattr(target, 'verify_runtime', lambda path, **kwargs: Path(path).resolve())
    monkeypatch.setattr(target, 'inspect_device', lambda: {'service': 'WINUSB', 'present': True})
    return target.PersistentCaptureBridge(runtime_dir=tmp_path, state_dir=tmp_path/'state'), processes


@pytest.mark.parametrize('damage,state,expected', [('none', 'unlocked', -100.),
    ('temp-locked', 'locked', None), ('temp-final-lock', 'locked', None),
    ('temp-endpoint', 'range_endpoint', None), ('temp-low-endpoint', 'range_endpoint', None)])
def test_temperature_reuses_current_owner_and_leaves_no_receipts(tmp_path, monkeypatch, damage, state, expected):
    owner, processes = bridge(tmp_path, monkeypatch, damage, temperature_protocol=1)
    try:
        assert owner.supports_temperature_readout
        assert owner.read_temperature() is None and not processes
        frame, _ = owner.capture(threading.Event())
        with owner._lock:
            assert owner.read_temperature() is None
        first = owner.read_temperature()
        second = owner.read_temperature()
        assert 'factory_default_c' not in first  # No known default layout for this fixture identity.
        assert first['state'] == second['state'] == state
        assert first['temperature_c'] == second['temperature_c'] == expected
        limit = {'temp-endpoint': -25., 'temp-low-endpoint': -152.}.get(damage)
        assert first.get('temperature_range_limit_c') == second.get('temperature_range_limit_c') == limit
        assert first['request_id'] != second['request_id']
        assert first['session_id'] == second['session_id'] == frame['bridge_session_id']
        assert not list((owner._output/'native').glob('temperature-*'))
        assert owner.is_ready and owner._sequence == 1 and len(processes) == 1
        next_frame, _ = owner.capture(threading.Event())
        assert next_frame['process_pid'] == frame['process_pid']
    finally:
        owner.close()


def test_temperature_v6_without_opt_in_sends_no_requests(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch)
    try:
        assert not owner.supports_temperature_readout
        assert owner.read_temperature() is None and not processes
        with pytest.raises(RuntimeError, match='does not support'):
            owner.read_temperature(start_session=True)
        owner.capture(threading.Event())
        assert owner.read_temperature() is None and owner.is_ready
        assert not list((owner._output/'native').glob('temperature-*'))
    finally:
        owner.close()


@pytest.mark.parametrize('damage', ['temp-wrong-id', 'temp-wrong-session', 'temp-invalid-word',
                                    'temp-invalid-status', 'temp-numeric-endpoint', 'temp-mismatched-estimate'])
def test_invalid_temperature_receipt_stops_session_without_publishing(tmp_path, monkeypatch, damage):
    owner, processes = bridge(tmp_path, monkeypatch, damage, temperature_protocol=1)
    try:
        owner.capture(threading.Event())
        with pytest.raises(RuntimeError, match='Native temperature receipt'):
            owner.read_temperature()
        assert not owner.is_ready and owner.read_temperature() is None
        assert len(processes) == 1
    finally:
        owner.close()
    assert not owner._claim.exists()


def test_temperature_manifest_requires_matching_native_handshake(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch, 'temp-ready', temperature_protocol=1)
    with pytest.raises(RuntimeError, match='temperature handshake'):
        owner.capture(threading.Event())
    assert len(processes) == 1 and processes[0].poll() == 0 and owner._sequence == 0


def test_temperature_receipt_cleanup_block_does_not_accumulate_files_or_fault_session(tmp_path, monkeypatch):
    owner, _ = bridge(tmp_path, monkeypatch, temperature_protocol=1)
    real_unlink = Path.unlink
    blocked = True

    def unlink(path, *args, **kwargs):
        if blocked and path.name.startswith('temperature-'):
            raise PermissionError('simulated reader contention')
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', unlink)
    try:
        owner.capture(threading.Event())
        assert owner.read_temperature()['state'] == 'unlocked'
        receipts = list((owner._output/'native').glob('temperature-*'))
        assert len(receipts) == 1
        assert owner.read_temperature() is None and owner.is_ready
        assert list((owner._output/'native').glob('temperature-*')) == receipts
        blocked = False
        assert owner.read_temperature()['state'] == 'unlocked'
        assert not list((owner._output/'native').glob('temperature-*'))
    finally:
        owner.close()


def test_explicit_temperature_diagnostic_opens_idle_session_without_capture(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch, temperature_protocol=1)
    try:
        with owner._lock:
            with pytest.raises(RuntimeError, match='busy'):
                owner.read_temperature(start_session=True)
        assert owner.read_temperature(start_session=True)['state'] == 'unlocked'
        assert owner._sequence == 0 and owner._exposure_ms == 100 and len(processes) == 1
        assert not list((owner._output/'native').glob('frame-*'))
        assert not list((owner._output/'native').glob('temperature-*'))
        other = module().PersistentCaptureBridge(runtime_dir=tmp_path, state_dir=owner.state_dir)
        with pytest.raises(RuntimeError, match='ownership unresolved'):
            other.read_temperature(start_session=True)
        other.close()
        assert owner.is_ready and len(processes) == 1
    finally:
        owner.close()
    assert processes[0].poll() == 0 and not owner._claim.exists()


def test_explicit_temperature_handshake_failure_keeps_ownership_until_close(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch, 'temp-ready', temperature_protocol=1)
    try:
        with pytest.raises(RuntimeError, match='temperature handshake'):
            owner.read_temperature(start_session=True)
        assert len(processes) == 1 and owner._sequence == 0 and owner._claim.exists()
    finally:
        owner.close()
    assert processes[0].poll() == 0 and not owner._claim.exists()


@pytest.mark.parametrize('ready_fields', [{}, {'log_protocol': True, 'rotation_bytes': 67108864},
                                        {'log_protocol': 1, 'rotation_bytes': 4096}])
def test_log_handshake_mismatch_closes_before_sending_any_capture(tmp_path, monkeypatch, ready_fields):
    owner, processes = bridge(tmp_path, monkeypatch)
    owner._log_protocol = 1
    original = owner._wait_receipt
    def read(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if path.name == 'ready.json': value.update(ready_fields)
        return value
    monkeypatch.setattr(owner, '_wait_receipt', read)
    with pytest.raises(RuntimeError, match='log rotation handshake'):
        owner.capture(threading.Event())
    assert owner._sequence == 0 and len(processes) == 1 and processes[0].poll() == 0
    assert not owner._claim.exists()


def test_invalid_native_rotation_threshold_starts_no_helper(tmp_path, monkeypatch):
    from app.devices.winusb_retention import CachePolicy
    owner, processes = bridge(tmp_path, monkeypatch)
    owner._log_protocol = 1
    owner._cache.policy = CachePolicy(max_session_log_bytes=4095)
    with pytest.raises(RuntimeError, match='rotation threshold'):
        owner.capture(threading.Event())
    assert not processes and not owner._claim.exists()


def test_two_frames_share_process_but_keep_distinct_requests_and_close_receipt(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch)
    frames=[]
    try:
        for i in range(2):
            request = str(uuid.uuid4())
            meta, payload = owner.capture(threading.Event(), request_id=request, context={'requested_center_nm':1300})
            assert meta['request_id']==request and meta['request_sequence']==i+1
            assert len(payload)==1024 and meta['frame_cleanup_verified'] is True
            assert meta['session_cleanup_verified'] is False
            assert meta['hardware_frame_freshness_verified'] is False
            assert not owner.is_busy and (owner.state_dir/'active.json').exists()
            frames.append(meta)
        assert len(processes)==1 and processes[0].poll() is None
        assert frames[0]['evidence_directory']!=frames[1]['evidence_directory']
    finally: owner.close()
    assert processes[0].poll()==0 and not (owner.state_dir/'active.json').exists()


@pytest.mark.parametrize('damage',['id','sequence','short','worker'])
def test_invalid_response_is_never_published_or_retried(tmp_path, monkeypatch, damage):
    owner, processes=bridge(tmp_path, monkeypatch,damage)
    with pytest.raises(RuntimeError): owner.capture(threading.Event())
    with pytest.raises(RuntimeError): owner.capture(threading.Event())
    owner.close()
    assert len(processes)==1


def test_missing_close_proof_retains_shared_owner_receipt(tmp_path, monkeypatch):
    owner, processes=bridge(tmp_path,monkeypatch,'close')
    owner.capture(threading.Event())
    with pytest.raises(RuntimeError,match='ownership|cleanup'): owner.close()
    assert processes[0].poll()==0 and (owner.state_dir/'active.json').exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows PID query semantics')
@pytest.mark.parametrize('handle,error,wait,exited', [(0, 87, None, True), (0, 5, None, False),
    (0, 6, None, False), (1, None, 0, True), (1, None, 258, False), (1, None, 0xFFFFFFFF, False)])
def test_process_exit_query_requires_conclusive_evidence(monkeypatch, handle, error, wait, exited):
    import ctypes

    target = module()
    kernel = SimpleNamespace(OpenProcess=Mock(return_value=handle),
                             WaitForSingleObject=Mock(return_value=wait), CloseHandle=Mock())
    monkeypatch.setattr(ctypes, 'WinDLL', lambda *args, **kwargs: kernel)
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: error)
    assert target._process_exited(123) is exited
    if handle:
        kernel.CloseHandle.assert_called_once_with(handle)
    else:
        kernel.WaitForSingleObject.assert_not_called()


def test_explicit_local_connection_archives_clean_claim_after_crash(tmp_path, monkeypatch):
    from app.devices.winusb_ingaas import LocalWinUSBSetup

    owner, processes = bridge(tmp_path, monkeypatch)
    owner.capture(threading.Event())
    claim = owner._claim.read_bytes()
    assert json.loads(claim)['host_pid'] == os.getpid()
    assert module()._read(owner._output/'process.json')['host_pid'] == os.getpid()
    original_process_exited = module()._process_exited
    monkeypatch.setattr(module(), '_process_exited', lambda pid: pid == os.getpid() or original_process_exited(pid))
    replacement = module().PersistentCaptureBridge(runtime_dir=tmp_path, state_dir=owner.state_dir)
    assert not replacement.recover_closed_claim()
    processes[0].stdin.close()  # The helper sees EOF when the Python host exits.
    assert processes[0].wait(10) == 0
    with pytest.raises(RuntimeError, match='ownership unresolved'):
        replacement.preflight()
    assert owner._claim.read_bytes() == claim
    setup = LocalWinUSBSetup(object(), bridge=replacement)
    assert setup.bridge is replacement and replacement._process is None
    assert not owner._claim.exists()
    assert (owner.state_dir/f'active-recovered-{owner._session_id}.json').read_bytes() == claim
    assert (owner._output/'validated-frame-000001.json').exists()
    with owner._cache._db() as db:
        assert db.execute('SELECT state FROM sessions WHERE session_id=?', (owner._session_id,)).fetchone()['state'] == 'open'


def stale_claim(tmp_path):
    owner = module().PersistentCaptureBridge(state_dir=tmp_path)
    session = tmp_path/'sessions'/'20261207T150000-a0123456'
    (session/'native').mkdir(parents=True)
    claim = dict(session_id=owner._session_id, host_pid=123, state='starting',
                 automatic_retry=False, output=str(session))
    process = dict(session_id=owner._session_id, host_pid=123, pid=456)
    proof = dict(protocol=1, session_id=owner._session_id, cleanup_verified=True, error=0, completed_frames=1)
    return owner, [(owner._claim, claim), (session/'process.json', process), (session/'native'/'closed.json', proof)]


@pytest.mark.parametrize('reason', ['live-host', 'live-helper', 'legacy', 'foreign-session', 'invalid-proof',
                                    'native-error', 'missing-proof', 'wrong-host', 'invalid-host-type',
                                    'out-of-range-sequence', 'unmanaged-path'])
def test_uncertain_claim_is_retained(tmp_path, monkeypatch, reason):
    owner, records = stale_claim(tmp_path)
    _, claim = records[0]
    _, process = records[1]
    _, proof = records[2]
    blocked_pid = {'live-host': 123, 'live-helper': 456}.get(reason)
    monkeypatch.setattr(module(), '_process_exited', lambda pid: pid in (123, 456) and pid != blocked_pid)
    if reason == 'legacy':
        claim.pop('host_pid')
    elif reason == 'foreign-session':
        proof['session_id'] = str(uuid.uuid4())
    elif reason == 'invalid-proof':
        proof['cleanup_verified'] = 1
    elif reason == 'native-error':
        proof['error'] = 5
    elif reason == 'missing-proof':
        records.pop()
    elif reason == 'wrong-host':
        process['host_pid'] = 789
    elif reason == 'invalid-host-type':
        process['host_pid'] = 123.0
    elif reason == 'out-of-range-sequence':
        proof['completed_frames'] = 1000000
    elif reason == 'unmanaged-path':
        claim['output'] = str(tmp_path)
    for path, value in records:
        path.write_text(json.dumps(value), encoding='utf-8')
    assert not owner.recover_closed_claim()
    assert json.loads(owner._claim.read_bytes()) == claim
    assert not list(tmp_path.glob('active-recovered-*'))


def test_second_recovery_cannot_archive_new_claim(tmp_path, monkeypatch):
    owner, records = stale_claim(tmp_path)
    for path, value in records:
        path.write_text(json.dumps(value), encoding='utf-8')
    awaiting_lock, new_claim_written = threading.Event(), threading.Event()
    competing_recovery = []

    def process_exited(pid):
        if pid == 123 and threading.current_thread() is contender:
            awaiting_lock.set()
            assert new_claim_written.wait(3)
        return pid in (123, 456)

    monkeypatch.setattr(module(), '_process_exited', process_exited)
    competitor = module().PersistentCaptureBridge(state_dir=tmp_path)
    contender = threading.Thread(target=lambda: competing_recovery.append(competitor.recover_closed_claim()))
    contender.start()
    try:
        assert awaiting_lock.wait(3)
        assert owner.recover_closed_claim()
        new_claim = {**records[0][1], 'session_id': str(uuid.uuid4()), 'host_pid': os.getpid()}
        with owner._claim.open('x', encoding='utf-8') as handle:
            json.dump(new_claim, handle)
    finally:
        new_claim_written.set()
        contender.join(3)
    assert competing_recovery == [False]
    assert json.loads(owner._claim.read_bytes()) == new_claim
    assert len(list(tmp_path.glob('active-recovered-*'))) == 1


def test_cancel_before_start_opens_no_camera_process(tmp_path, monkeypatch):
    owner, processes=bridge(tmp_path,monkeypatch)
    cancel=threading.Event();cancel.set()
    with pytest.raises(RuntimeError,match='cancel'):owner.capture(cancel)
    owner.close();assert not processes


def test_cache_limit_sends_no_additional_request_and_keeps_session_usable(tmp_path, monkeypatch):
    from app.devices.winusb_retention import CachePolicy, CacheCapacityError
    owner, processes = bridge(tmp_path, monkeypatch)
    assert hasattr(owner, '_cache'), 'Capture bridge does not enforce cache budget'
    owner._cache.policy = CachePolicy(keep_frames=1, max_frames=2, min_free_bytes=0)
    try:
        owner.capture(threading.Event()); owner.capture(threading.Event())
        with pytest.raises(CacheCapacityError): owner.capture(threading.Event())
        assert owner._sequence == 2 and owner.is_ready
        assert len(processes) == 1 and processes[0].poll() is None
    finally:
        owner.close()
    assert not (owner.state_dir/'active.json').exists()


def test_connected_bridge_uses_updated_capacity_before_next_exposure(tmp_path, monkeypatch):
    from app.devices.winusb_retention import CacheCapacityError
    owner, processes = bridge(tmp_path, monkeypatch)
    try:
        owner.capture(threading.Event())
        config = owner.state_dir/'retention-policy.json'
        config.write_text('{"keep_frames": 1, "max_frames": 2}')
        owner.capture(threading.Event())
        with pytest.raises(CacheCapacityError, match='limit 2 frames'):
            owner.capture(threading.Event())
        config.write_text('{')
        with pytest.raises(CacheCapacityError, match='no new frame started'):
            owner.capture(threading.Event())
        assert owner._sequence == 2
        config.write_text('{"keep_frames": 1, "max_frames": 4}')
        meta, _ = owner.capture(threading.Event())
        assert meta['request_sequence'] == 3 and len(processes) == 1
    finally:
        owner.close()


def test_unreadable_cache_index_sends_no_new_request_and_normal_close_still_works(tmp_path, monkeypatch):
    from app.devices.winusb_retention import CacheCapacityError
    owner, processes = bridge(tmp_path, monkeypatch)
    try:
        meta, data = owner.capture(threading.Event())
        (owner.state_dir/'retention.sqlite3').write_bytes(b'broken index')
        with pytest.raises(CacheCapacityError): owner.capture(threading.Event())
        assert owner._sequence == 1 and owner.is_ready and processes[0].poll() is None
        assert Path(meta['evidence_directory']).joinpath('frame-1024.bin').read_bytes() == data
    finally:
        owner.close()
    assert processes[0].poll() == 0 and not (owner.state_dir/'active.json').exists()


def test_cancel_during_request_discards_frame_and_closes_session(tmp_path, monkeypatch):
    owner, processes=bridge(tmp_path,monkeypatch)
    cancel=threading.Event()
    def cancel_on_send():
        deadline=time.monotonic()+5
        while owner._sequence<1 and time.monotonic()<deadline:time.sleep(.001)
        cancel.set()
    worker=threading.Thread(target=cancel_on_send);worker.start()
    try:
        with pytest.raises(RuntimeError,match='cancel'):owner.capture(cancel)
    finally:worker.join();owner.close()
    assert len(processes)==1 and processes[0].poll()==0
    assert not (owner.state_dir/'active.json').exists()


def test_timeout_retains_owner_and_never_launches_again_or_kills(tmp_path, monkeypatch):
    target=module();processes=[]
    class Process:
        pid=98765
        returncode=None
        def __init__(self,*args,**kwargs):self.stdin=io.BytesIO();processes.append(self)
        def poll(self):return None
        def wait(self,timeout=None):raise subprocess.TimeoutExpired('retained test owner',timeout)
        def kill(self):pytest.fail('must never kill native owner')
        def terminate(self):pytest.fail('must never terminate native owner')
    monkeypatch.setattr(target.subprocess,'Popen',Process)
    monkeypatch.setattr(target,'verify_runtime',lambda path,**kwargs:Path(path).resolve())
    monkeypatch.setattr(target,'inspect_device',lambda:{'present':True})
    owner=target.PersistentCaptureBridge(runtime_dir=tmp_path,state_dir=tmp_path/'state')
    def timeout(*args,**kwargs):raise TimeoutError('native timeout')
    monkeypatch.setattr(owner,'_wait_receipt',timeout)
    with pytest.raises(RuntimeError,match='ownership'):owner.capture(threading.Event())
    assert owner.is_busy and (owner.state_dir/'active.json').exists()
    with pytest.raises(RuntimeError):owner.capture(threading.Event())
    assert len(processes)==1


@pytest.mark.skipif(not os.environ.get('SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME'), reason='Built native fake transport required')
def test_actual_native_helper_reuses_one_initialized_session(tmp_path, monkeypatch):
    target=module()
    runtime=Path(os.environ['SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME']).resolve()
    assert runtime.name=='offline-runtime', 'Never run this test against physical transport'
    actual_popen=subprocess.Popen
    def launch(command,**kwargs):
        if Path(command[0]).name != 'persistent_ingaas.exe':
            return actual_popen(command, **kwargs)
        mode = '--offline-recipe-session' if command[1] == '--recipe-session' else '--offline-session'
        command=[command[0],mode,*command[2:],'13']
        return actual_popen(command,**kwargs)
    monkeypatch.setattr(target.subprocess,'Popen',launch)
    monkeypatch.setattr(target,'inspect_device',lambda:{'present':True,'service':'WINUSB'})
    pins={str(p.relative_to(runtime)).replace('\\','/'):__import__('hashlib').sha256(p.read_bytes()).hexdigest()
          for p in runtime.rglob('*') if p.is_file()}
    release=target.manifest();release['runtime_files']=pins
    monkeypatch.setattr(target,'manifest',lambda:release)
    owner=target.PersistentCaptureBridge(runtime_dir=runtime,state_dir=tmp_path/'state')
    frames=[]
    try:
        for i in range(3):
            meta,data=owner.capture(threading.Event());frames.append(meta)
            assert data==bytes((7*j+32+i)&255 for j in range(1024))
        assert len({m['process_pid'] for m in frames})==1
        assert [m['cold_start'] for m in frames]==[True,False,False]
    finally:owner.close()
    rows=[json.loads(line) for line in (Path(frames[0]['session_evidence_directory'])/'session.jsonl').read_text().splitlines()]
    assert sum(r['stage']=='configure' for r in rows)==1
    assert not (owner.state_dir/'active.json').exists()


@pytest.mark.skipif(not os.environ.get('SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME'), reason='Built native fake transport required')
def test_actual_native_helper_keeps_acquiring_while_saved_cache_is_bounded(tmp_path, monkeypatch):
    import hashlib
    import struct
    from app.devices.winusb_retention import CachePolicy
    from app.experiment_integration import persist_output_snapshot
    target = module()
    runtime = Path(os.environ['SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME']).resolve()
    assert runtime.name == 'offline-runtime'
    monkeypatch.setenv('SPECTRALSWEEP_HISTORY_PATH', str(tmp_path/'history.sqlite'))
    actual_popen = subprocess.Popen
    def launch(command, **kwargs):
        if Path(command[0]).name != 'persistent_ingaas.exe':
            return actual_popen(command, **kwargs)
        mode = '--offline-recipe-session' if command[1] == '--recipe-session' else '--offline-session'
        return actual_popen([command[0], mode, *command[2:], '13'], **kwargs)
    monkeypatch.setattr(target.subprocess, 'Popen', launch)
    monkeypatch.setattr(target, 'inspect_device', lambda: {'present': True, 'service': 'WINUSB'})
    release = target.manifest()
    release['runtime_files'] = {str(p.relative_to(runtime)).replace('\\', '/'): hashlib.sha256(p.read_bytes()).hexdigest()
                                for p in runtime.rglob('*') if p.is_file()}
    monkeypatch.setattr(target, 'manifest', lambda: release)
    owner = target.PersistentCaptureBridge(runtime_dir=runtime, state_dir=tmp_path/'state')
    owner._cache.policy = CachePolicy(keep_frames=5, max_frames=20, batch_size=4, min_free_bytes=0)
    exports = tmp_path/'exports'; exports.mkdir()
    records = []
    try:
        for i in range(60):
            meta, payload = owner.capture(threading.Event())
            assert payload == bytes((7*j+32+i)&255 for j in range(1024))
            snapshot = dict(native_capture=meta, raw_accumulated_counts=list(struct.unpack('<512H', payload)))
            output = exports/f'frame-{i+1}.csv'
            output.write_text('pixel,intensity_counts\n'+''.join(f'{j+1},{x}\n' for j,x in enumerate(snapshot['raw_accumulated_counts'])))
            sidecar = persist_output_snapshot(output, experiment_type='spectrum_preview', device_id='test',
                                             settings={'acquisition_time_snapshot': snapshot})
            assert owner._cache.acknowledge_saved(snapshot, output, sidecar)
            assert len(list((owner._output/'native').glob('frame-*'))) <= 6
            records.append(meta)
    finally:
        owner.close()
    assert len({r['process_pid'] for r in records}) == 1
    assert [r['request_sequence'] for r in records] == list(range(1,61))
    assert len(list((owner._output/'native').glob('frame-*'))) == 5
    rows = [json.loads(line) for line in (owner._output/'native/session.jsonl').read_text().splitlines()]
    assert sum(r['stage'] == 'configure' for r in rows) == 1
    assert json.loads((owner._output/'native/closed.json').read_text())['completed_frames'] == 60
    assert not (owner.state_dir/'active.json').exists()
