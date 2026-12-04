"""Real helper pipes validate exposure handshakes and orderly session renewal."""
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from app.devices import winusb_persistent as target
from tests.test_winusb_persistent import HELPER
from tests.winusb_synthetic import write_capture, EEPROM_PINS


def bridge(tmp_path,monkeypatch,damage='none'):
    fixture=write_capture(tmp_path/'synthetic')
    release=target.manifest();release.update(recipe_protocol=1,log_protocol=0,eeprom_files=EEPROM_PINS,
        exposure_min_ms=10,exposure_max_ms=1000,max_accumulations=100)
    monkeypatch.setattr(target,'manifest',lambda:release)
    helper=HELPER.replace('root.mkdir()', 'exposure=int(sys.argv[5])\nroot.mkdir()')
    helper=helper.replace('exposure_ms=100','exposure_ms=exposure,recipe_protocol=1,exposure_readback_verified=True')
    script=tmp_path/'helper.py';script.write_text(helper)
    original=subprocess.Popen; processes=[]
    def launch(command,**kwargs):
        if Path(command[0]).name != 'persistent_ingaas.exe':
            return original(command, **kwargs)
        exposure=command[6] if command[1]=='--recipe-session' else '100'
        process=original([sys.executable,str(script),command[3],command[4],str(fixture.resolve()),damage,exposure],**kwargs)
        processes.append(process);return process
    monkeypatch.setattr(target.subprocess,'Popen',launch)
    monkeypatch.setattr(target,'verify_runtime',lambda path,**kwargs:Path(path).resolve())
    monkeypatch.setattr(target,'inspect_device',lambda:{'present':True,'service':'WINUSB'})
    return target.PersistentCaptureBridge(runtime_dir=tmp_path,state_dir=tmp_path/'state'),processes


@pytest.mark.parametrize('milliseconds,early', [(2000, False), (5000, False), (5000, True)])
def test_long_recipe_requires_readback_and_elapsed_time(tmp_path, monkeypatch, milliseconds, early):
    owner, processes = bridge(tmp_path, monkeypatch)
    owner._release['exposure_max_ms'] = 5000
    owner._long_exposure_protocol = 1
    read = owner._wait_receipt

    def simulated_readback(path, *args, **kwargs):
        result = read(path, *args, **kwargs)
        result.update(long_exposure_protocol=1, exposure_readback_us=milliseconds * 1000)
        if path.name == 'ready.json':
            result.update(exposure_min_ms=10, exposure_max_ms=5000)
        if path.name == 'frame.json':
            result['start_to_publication_ms'] = 500 if early else milliseconds + 10
        return result

    monkeypatch.setattr(owner, '_wait_receipt', simulated_readback)
    try:
        if early:
            with pytest.raises(RuntimeError, match='invalid timing'):
                owner.capture(threading.Event(), exposure_ms=milliseconds)
        else:
            meta, data = owner.capture(threading.Event(), exposure_ms=milliseconds)
            assert len(data) == 1024 and meta['native_receipt']['native_frame_count'] == 1
            assert meta['native_receipt']['exposure_readback_us'] == milliseconds * 1000
    finally:
        owner.close()
    assert len(processes) == 1 and not owner._claim.exists()


def test_exposure_change_closes_old_session_and_same_exposure_reuses_process(tmp_path,monkeypatch):
    owner,processes=bridge(tmp_path,monkeypatch)
    frames=[]
    try:
        for exposure in (10,10,300,300):
            frames.append(owner.capture(threading.Event(),exposure_ms=exposure)[0])
        assert len(processes)==2 and processes[0].poll()==0 and processes[1].poll() is None
        assert [r['request_sequence'] for r in frames]==[1,2,1,2]
        assert [r['exposure_ms'] for r in frames]==[10,10,300,300]
        assert frames[0]['bridge_session_id']!=frames[2]['bridge_session_id']
        for frame in frames:
            assert frame['native_receipt']['exposure_readback_verified'] is True
    finally: owner.close()
    assert not owner._claim.exists()


@pytest.mark.parametrize('damage',[{'recipe_protocol':True},{'recipe_protocol':0},
    {'exposure_ms':100},{'exposure_readback_verified':False}])
def test_recipe_handshake_mismatch_sends_no_capture(tmp_path,monkeypatch,damage):
    owner,processes=bridge(tmp_path,monkeypatch)
    original=owner._wait_receipt
    def read(path,*args,**kwargs):
        value=original(path,*args,**kwargs)
        if path.name=='ready.json': value.update(damage)
        return value
    monkeypatch.setattr(owner,'_wait_receipt',read)
    with pytest.raises(RuntimeError):owner.capture(threading.Event(),exposure_ms=300)
    assert owner._sequence==0 and processes[0].poll()==0
    assert not owner._claim.exists()


def test_failed_close_during_recipe_change_retains_cleanup_owner(tmp_path,monkeypatch):
    owner,processes=bridge(tmp_path,monkeypatch,'close')
    owner.capture(threading.Event(),exposure_ms=10)
    session=owner._session_id
    with pytest.raises(RuntimeError,match='cleanup|ownership'):
        owner.capture(threading.Event(),exposure_ms=300)
    assert len(processes)==1 and owner._session_id==session and owner._claim.exists()
    with pytest.raises(RuntimeError,match='cleanup|ownership'): owner.close()


def test_returned_timing_accounts_for_cache_registration(tmp_path,monkeypatch):
    import time
    owner,processes=bridge(tmp_path,monkeypatch)
    original=owner._cache.record_frame
    def record(meta,**kwargs):
        time.sleep(.03);return original(meta,**kwargs)
    monkeypatch.setattr(owner._cache,'record_frame',record)
    try:
        meta,_=owner.capture(threading.Event(),exposure_ms=10)
        timing=meta['bridge_timing_s']
        assert timing['cache_record']>=.03
        assert timing['total']>=timing['cache_record']+timing['receipt_wait']
        assert all(timing[k]>=0 for k in ('preflight','cache_cleanup_gate','initialization','evidence_validation'))
    finally:owner.close()


def test_error_close_during_exposure_change_never_launches_next_helper(tmp_path,monkeypatch):
    owner,processes=bridge(tmp_path,monkeypatch)
    script=tmp_path/'helper.py'
    source=script.read_text().replace('completed_frames=completed,error=0','completed_frames=completed,error=5')
    script.write_text(source+'\nsys.exit(1)\n')
    owner.capture(threading.Event(),exposure_ms=10)
    with pytest.raises(RuntimeError,match='error|fault|failure'):
        owner.capture(threading.Event(),exposure_ms=300)
    assert len(processes)==1 and processes[0].poll()==1
    assert not owner.is_ready and not owner._claim.exists()


def microsecond_bridge(tmp_path, monkeypatch, damage='none', temperature_protocol=0):
    fixture = write_capture(tmp_path/'synthetic')
    release = target.manifest()
    release.update(recipe_protocol=1, log_protocol=0, eeprom_files=EEPROM_PINS, long_exposure_protocol=2,
                   exposure_min_us=20, exposure_max_us=2**32-1, exposure_step_us=1,
                   temperature_protocol=temperature_protocol)
    monkeypatch.setattr(target, 'manifest', lambda: release)
    helper = HELPER.replace("root.mkdir()", """import time
us, gain = map(int, sys.argv[5:7])
getter = us if us < 100_000 else ((us+500)//1000)*1000
unit = 1 if getter < 100_000 else 10_000
nominal = getter*10//unit
exponent = max(0, nominal.bit_length()-8)
mantissa = nominal>>exponent
ticks = mantissa*(1<<exponent)*unit
timing=dict(long_exposure_protocol=2, exposure_us=us, exposure_readback_us=getter,
            exposure_timer_mode='100ns' if unit==1 else '1ms',
            exposure_timer_mantissa=mantissa, exposure_timer_exponent=exponent,
            exposure_timer_ticks_100ns=ticks, gain_protocol=1,
            controller_gain=gain, controller_gain_readback=gain, controller_gain_verified=True,
            analog_gain_readback=gain,
            smart_head_gain_word={1:8, 3:136}[gain])
temperature_protocol=int(sys.argv[7])
root.mkdir()""")
    helper = helper.replace('exposure_ms=100', 'exposure_ms=us/1000, recipe_protocol=1, exposure_readback_verified=True, **timing')
    helper = helper.replace("(root/'ready.json').write_text(json.dumps(ready))",
                            "ready.update(exposure_min_us=20, exposure_max_us=2**32-1, exposure_step_us=1)\n"
                            "(root/'ready.json').write_text(json.dumps(ready))")
    helper = helper.replace(" for name in ('frame-1024.bin'", """ if damage.startswith('cancel'):
  marker=root/f'cancel-{request}.request'
  deadline=time.monotonic()+3
  while not marker.exists() and time.monotonic()<deadline:time.sleep(.01)
  if marker.exists():
   value=dict(long_exposure_protocol=2,session_id=session,request_id=request,sequence=sequence,error=995,drained=True,
              stop_write_completed=True,stop_reply_valid=damage!='cancel-bad-stop',
              request_worker_joined=True,delivery_worker_joined=True)
   (frame/'cancelled.json').write_text(json.dumps(value))
   if damage!='cancel-no-close':
    (root/'closed.json').write_text(json.dumps(dict(protocol=1,session_id=session,
      cleanup_verified=True,completed_frames=completed,error=995)))
   sys.exit(1)
 for name in ('frame-1024.bin'""")
    helper = helper.replace(" if damage=='id':", """ value['start_to_publication_ms']=ticks/10000+10
 if damage=='premature':value['start_to_publication_ms']=1
 if damage=='getter':value['exposure_readback_us']+=1
 if damage=='ticks':value['exposure_timer_ticks_100ns']+=1
 if damage=='gain':value['controller_gain_readback']=2
 if damage=='analog-gain':value['analog_gain_readback']=3 if gain==1 else 1
 if damage=='missing-analog':del value['analog_gain_readback']
 if damage=='gain-word':value['smart_head_gain_word']^=128
 if damage=='id':""")
    script = tmp_path/'microsecond-helper.py'
    script.write_text(helper)
    original = subprocess.Popen
    processes, commands = [], []

    def launch(command, **kwargs):
        if Path(command[0]).name != 'persistent_ingaas.exe':
            return original(command, **kwargs)
        assert command[1] == '--recipe-us-session'
        kind = damage if not processes else 'none'
        proc = original([sys.executable, str(script), command[3], command[4], str(fixture),
                         kind, command[6], command[7], str(temperature_protocol)], **kwargs)
        processes.append(proc)
        commands.append(command)
        return proc

    monkeypatch.setattr(target.subprocess, 'Popen', launch)
    monkeypatch.setattr(target, 'verify_runtime', lambda p, **kw: Path(p).resolve())
    monkeypatch.setattr(target, 'inspect_device', lambda: {'present': True, 'service': 'WINUSB'})
    return target.PersistentCaptureBridge(runtime_dir=tmp_path, state_dir=tmp_path/'state'), processes, commands


def test_v9_temperature_cold_start_uses_preferred_gain_and_never_reconfigures_idle_session(tmp_path, monkeypatch):
    owner, processes, commands = microsecond_bridge(tmp_path, monkeypatch, temperature_protocol=1)
    try:
        assert owner.read_temperature(controller_gain=3) is None and not processes
        cold = owner.read_temperature(start_session=True, controller_gain=1)
        later = owner.read_temperature(start_session=True, controller_gain=3)
        polling = owner.read_temperature()
        assert len(processes) == 1 and commands[0][7] == '1'
        assert cold['session_id'] == later['session_id'] == polling['session_id']
        assert owner._sequence == 0 and owner._controller_gain == 1
    finally:
        owner.close()


@pytest.mark.parametrize('reported, accepted', [
    ({'setpoint_protocol': 1, 'setpoint_count': 150, 'setpoint_c': -100.0}, True),
    ({}, False), ({'setpoint_protocol': 1, 'setpoint_count': 149, 'setpoint_c': -100.0}, False),
    ({'setpoint_protocol': 1, 'setpoint_count': 150, 'setpoint_c': -99.5}, False),
    ({'setpoint_protocol': 2, 'setpoint_count': 150, 'setpoint_c': -100.0}, False),
])
def test_v10_requires_the_session_to_report_its_setpoint_write(tmp_path, monkeypatch, reported, accepted):
    owner, processes, _ = microsecond_bridge(tmp_path, monkeypatch, temperature_protocol=1)
    owner._setpoint_protocol = 1
    owner._release.update(setpoint_protocol=1, setpoint_c=-100.0)
    original = owner._wait_receipt

    def read(path, *args, **kwargs):
        value = original(path, *args, **kwargs)
        if path.name == 'ready.json':
            value.update(reported)
        return value

    monkeypatch.setattr(owner, '_wait_receipt', read)
    log = tmp_path/'state'/'temperature-log'
    try:
        assert owner.temperature_setpoint_c is None
        if not accepted:
            with pytest.raises(RuntimeError, match='setpoint handshake'):
                owner.read_temperature(start_session=True, controller_gain=3)
            assert owner.temperature_setpoint_c is None and not log.exists()
            return
        reading = owner.read_temperature(start_session=True, controller_gain=3)
        assert reading['temperature_setpoint_c'] == owner.temperature_setpoint_c == -100.0
        rows = [json.loads(line) for file in log.glob('*.jsonl') for line in file.read_text().splitlines()]
        assert len(rows) == 1 and rows[0]['request_id'] == reading['request_id']
        assert rows[0]['temperature_setpoint_c'] == -100.0 and 'status_before' in rows[0]
    finally:
        owner.close()


def _fault_at_frame(tmp_path, frame_number, times=1):
    """Make the fake helper stop itself with transport error 13 instead of delivering one frame."""
    script = tmp_path/'helper.py'
    source = script.read_text().replace(
        " frame=root/f'frame-{sequence:06d}';frame.mkdir()",
        " marker=root.parent.parent/'faulted'\n"
        " count=len(marker.read_text()) if marker.exists() else 0\n"
        f" if sequence=={frame_number} and count<{times}:\n"
        "  marker.write_text('x'*(count+1))\n"
        "  (root/'closed.json').write_text(json.dumps(dict(protocol=1,session_id=session,cleanup_verified=True,"
        "completed_frames=completed,error=13)))\n"
        "  sys.exit(1)\n"
        " frame=root/f'frame-{sequence:06d}';frame.mkdir()")
    assert source != script.read_text()
    script.write_text(source)


def test_transport_fault_after_delivered_frames_loses_one_frame_and_recovers_without_reconnect(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch)
    _fault_at_frame(tmp_path, 3)
    try:
        for _ in range(2):
            owner.capture(threading.Event(), exposure_ms=10)
        with pytest.raises(target.NativeSessionFault, match='transport error 13 after 2 frame'):
            owner.capture(threading.Event(), exposure_ms=10)
        assert owner.is_ready and not owner._claim.exists() and processes[0].poll() == 1
        native, payload = owner.capture(threading.Event(), exposure_ms=10)
        assert len(processes) == 2 and native['request_sequence'] == 1 and len(payload) == 1024
        assert native['cold_start'] is True
    finally:
        owner.close()


def test_a_run_of_transport_faults_with_nothing_delivered_latches_after_the_limit(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch)
    _fault_at_frame(tmp_path, 1, times=99)
    for _ in range(target.MAX_CONSECUTIVE_SESSION_FAULTS):
        with pytest.raises(target.NativeSessionFault):
            owner.capture(threading.Event(), exposure_ms=10)
        assert owner.is_ready and not owner._claim.exists()
    with pytest.raises(RuntimeError) as failure:
        owner.capture(threading.Event(), exposure_ms=10)
    assert not isinstance(failure.value, target.NativeSessionFault)
    assert not owner.is_ready and not owner._claim.exists()
    assert len(processes) == target.MAX_CONSECUTIVE_SESSION_FAULTS + 1


def test_a_delivered_frame_resets_the_run_of_transport_faults(tmp_path, monkeypatch):
    owner, processes = bridge(tmp_path, monkeypatch)
    _fault_at_frame(tmp_path, 2, times=99)   # every session delivers one frame, then faults
    try:
        for _ in range(target.MAX_CONSECUTIVE_SESSION_FAULTS + 2):
            owner.capture(threading.Event(), exposure_ms=10)
            with pytest.raises(target.NativeSessionFault):
                owner.capture(threading.Event(), exposure_ms=10)
            assert owner.is_ready
    finally:
        owner.close()


def test_runtime_without_setpoint_write_reports_no_setpoint(tmp_path, monkeypatch):
    owner, _, _ = microsecond_bridge(tmp_path, monkeypatch, temperature_protocol=1)
    try:
        reading = owner.read_temperature(start_session=True, controller_gain=3)
        assert 'temperature_setpoint_c' not in reading and owner.temperature_setpoint_c is None
    finally:
        owner.close()


@pytest.mark.parametrize('ms, microseconds, getter, timer', [
    (.020, 20, 20, 200), (1.234, 1234, 1234, 12288),
    (5000.500, 5000500, 5001000, 49_920_000),
    (4294967.295, 4294967295, 4294967000, 42_926_080_000),
])
def test_v9_selected_release_preserves_request_getter_and_timer(tmp_path, monkeypatch, ms, microseconds, getter, timer):
    owner, _, commands = microsecond_bridge(tmp_path, monkeypatch)
    try:
        measured, data = owner.capture(threading.Event(), exposure_ms=ms)
        assert len(data) == 1024 and commands[0][6:] == [str(microseconds), '3']
        assert measured['exposure_ms'] == ms and measured['exposure_us'] == microseconds
        assert measured['exposure_readback_us'] == getter
        assert measured['exposure_timer_ticks_100ns'] == timer
    finally:
        owner.close()


@pytest.mark.parametrize('damage', ['premature', 'getter', 'ticks', 'gain', 'analog-gain',
                                    'missing-analog', 'gain-word'])
def test_v9_rejects_mismatched_timing_and_controller_proof(tmp_path, monkeypatch, damage):
    owner, _, _ = microsecond_bridge(tmp_path, monkeypatch, damage)
    with pytest.raises(RuntimeError):
        owner.capture(threading.Event(), exposure_ms=8888.123)
    assert not owner.is_ready and not owner._claim.exists()


def test_v9_rejects_wire_overflow_and_submicrosecond_exposure_before_launch(tmp_path, monkeypatch):
    owner, processes, _ = microsecond_bridge(tmp_path, monkeypatch)
    for value in (.019, 2.0001, 4294967.296, float('nan'), True):
        with pytest.raises(ValueError):
            owner.capture(threading.Event(), exposure_ms=value)
    assert not processes and not owner._claim.exists()


def test_v9_change_in_controller_gain_reopens_session_only_on_new_recipe(tmp_path, monkeypatch):
    owner, processes, commands = microsecond_bridge(tmp_path, monkeypatch)
    try:
        frames = [owner.capture(threading.Event(), exposure_ms=3000.001, controller_gain=gain)[0]
                  for gain in (1, 1, 3)]
        assert len(processes) == 2 and processes[0].poll() == 0
        assert [command[7] for command in commands] == ['1', '3']
        assert [f['controller_gain'] for f in frames] == [1, 1, 3]
        assert [f['request_sequence'] for f in frames] == [1, 2, 1]
        assert frames[0]['bridge_session_id'] != frames[2]['bridge_session_id']
    finally:
        owner.close()


@pytest.mark.parametrize('damage', ['cancel', 'cancel-bad-stop', 'cancel-no-close'])
def test_v9_cancel_uses_bound_marker_and_requires_terminal_proofs(tmp_path, monkeypatch, damage):
    owner, processes, _ = microsecond_bridge(tmp_path, monkeypatch, damage)
    stop = threading.Event()
    result = []

    def acquire():
        try:
            result.append(owner.capture(stop, exposure_ms=30_000.500))
        except RuntimeError as exc:
            result.append(exc)

    thread = threading.Thread(target=acquire)
    thread.start()
    deadline = time.monotonic()+2
    while time.monotonic()<deadline and not (owner._output and list(owner._output.glob('request-*.json'))):
        time.sleep(.005)
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive() and len(result) == 1
    if damage == 'cancel':
        assert isinstance(result[0], target.NativeCaptureCancelled)
        assert owner.is_ready and not owner._claim.exists()
        try:
            owner.capture(threading.Event(), exposure_ms=30_000.500)
            assert len(processes) == 2
        finally:
            owner.close()
    else:
        assert type(result[0]) is RuntimeError and not owner.is_ready
        assert owner._claim.exists() == (damage == 'cancel-no-close')
