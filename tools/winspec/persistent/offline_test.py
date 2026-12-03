"""Exercise the real persistent native helper against its fake transport only."""
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid


def check(runtime, output, mode=13, frames=3, eof=False):
    runtime, output = Path(runtime).resolve(), Path(output).resolve()
    executable = runtime/'persistent_ingaas.exe'
    assert executable.exists(), 'Persistent native helper missing'
    session = str(uuid.uuid4())
    requests = [str(uuid.uuid4()) for _ in range(frames)]
    commands = ''.join(f'C {i+1} {value}\n' for i, value in enumerate(requests))
    if not eof: commands += 'Q\n'
    result = subprocess.run([str(executable), '--offline-session', str(runtime), str(output), session, str(mode)],
                            input=commands, capture_output=True, text=True)
    (output.parent/(output.name+'-stdout.txt')).write_text(result.stdout+result.stderr)
    closed = json.loads((output/'closed.json').read_text())
    assert closed['session_id'] == session and closed['cleanup_verified'] is True
    assert result.returncode == (0 if mode == 13 else 1), result.stdout[-2500:]+result.stderr
    if mode != 13:
        assert not list(output.glob('frame-*/frame.json'))
        if mode == 24:
            assert (output/'ready.json').exists()
            resource = next(json.loads(line) for line in result.stdout.splitlines() if 'persistent_native_fake' in line)
            assert resource['starts'] == resource['reads'] == 0
            assert resource['handles_before'] == resource['handles_after']
        return
    rows = [json.loads(line) for line in (output/'session.jsonl').read_text().splitlines()]
    assert sum(row['stage'] == 'identity' for row in rows) == 1
    assert sum(row['stage'] == 'configure' for row in rows) == 1
    for i, request in enumerate(requests):
        directory = output/f'frame-{i+1:06d}'
        receipt = json.loads((directory/'frame.json').read_text())
        assert receipt['session_id'] == session and receipt['request_id'] == request and receipt['sequence'] == i+1
        assert receipt['drained'] and receipt['request_worker_joined'] and receipt['delivery_worker_joined']
        assert receipt['stop_reply_valid'] and receipt['native_frame_count'] == 1
        frame = (directory/'frame-1024.bin').read_bytes()
        assert frame == (directory/'data82-transport.bin').read_bytes()
        assert frame == bytes((7*j+32+i)&255 for j in range(1024))
    assert closed['completed_frames'] == frames
    print(json.dumps({'mode': mode, 'frames': frames, 'eof': eof, 'passed': True, 'hardware_calls': 0}), flush=True)


def ready_write_failure(runtime, output):
    runtime, output = Path(runtime).resolve(), Path(output).resolve()
    process = subprocess.Popen([str(runtime/'persistent_ingaas.exe'), '--offline-session', str(runtime),
                               str(output), str(uuid.uuid4()), '13'], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic()+5
    while not output.exists():
        assert process.poll() is None and time.monotonic()<deadline
        time.sleep(.001)
    (output/'ready.json').mkdir()  # Force CREATE_NEW to fail without changing hardware behavior.
    stdout, stderr = process.communicate('Q\n')
    (output.parent/(output.name+'-stdout.txt')).write_text(stdout+stderr)
    closed = json.loads((output/'closed.json').read_text())
    assert closed['cleanup_verified'] and closed['error'] and process.returncode == 1


def partial_command_eof(runtime, output):
    runtime, output = Path(runtime).resolve(), Path(output).resolve()
    result = subprocess.run([str(runtime/'persistent_ingaas.exe'), '--offline-session', str(runtime),
                             str(output), str(uuid.uuid4()), '13'], input='C 1 ',
                            capture_output=True, text=True)
    closed = json.loads((output/'closed.json').read_text())
    assert closed['cleanup_verified'] and closed['completed_frames'] == 0
    assert closed['error'] and result.returncode == 1, 'Truncated command accepted as normal EOF'
    assert not list(output.glob('frame-*'))


def check_long_exposures(run, runtime, output):
    for milliseconds, mode in ((1250, 30), (1500, 30), (2000, 30), (5000, 30),
                               (2000, 31), (5000, 32)):
        session, request = str(uuid.uuid4()), str(uuid.uuid4())
        name = f'test-long-{milliseconds}-mode-{mode}'
        path = output/name
        result = run(name, [runtime/'persistent_ingaas.exe', '--offline-recipe-session',
            runtime, path, session, 67108864, milliseconds, mode],
            input_text=f'C 1 {request}\nQ\n', expected_exit=int(mode != 30))
        ready = json.loads((path/'ready.json').read_text())
        assert ready['session_id'] == session and ready['initialized']
        assert ready['recipe_protocol'] == ready['long_exposure_protocol'] == ready['temperature_protocol'] == 1
        assert ready['exposure_min_ms'] == 10 and ready['exposure_max_ms'] == 5000
        assert ready['exposure_ms'] == milliseconds and ready['exposure_readback_us'] == milliseconds*1000
        assert ready['exposure_readback_verified']
        closed = json.loads((path/'closed.json').read_text())
        assert closed['session_id'] == session and closed['cleanup_verified']
        native = next(json.loads(line) for line in result.stdout.splitlines() if 'persistent_native_fake' in line)
        assert native['starts'] == native['reads'] == 1 and native['hardware_calls'] == 0
        assert native['handles_before'] == native['handles_after']
        stages = [json.loads(line) for line in (path/'session.jsonl').read_text().splitlines()]
        for stage in ('exposure_readback_before_init_us', 'exposure_readback_after_init_us'):
            assert [r['value'] for r in stages if r['stage'] == stage] == [milliseconds*1000]
        if mode != 30:
            assert closed['completed_frames'] == 0 and closed['error'] == (13 if mode == 31 else 1460)
            assert not list(path.glob('frame-*/frame.json'))
            assert not list(path.glob('frame-*/frame-1024.bin'))
            if mode == 31:
                assert len([r for r in stages if r['stage'] == 'premature_publication_ms']) == 1
            continue
        assert closed['completed_frames'] == 1 and closed['error'] == 0
        frame = path/'frame-000001'
        receipt = json.loads((frame/'frame.json').read_text())
        assert (receipt['session_id'], receipt['request_id'], receipt['sequence']) == (session, request, 1)
        assert receipt['long_exposure_protocol'] == 1 and receipt['exposure_readback_us'] == milliseconds*1000
        assert milliseconds - 20 <= receipt['start_to_publication_ms'] < milliseconds + 10000
        assert receipt['native_frame_count'] == receipt['data_reads'] == receipt['matched_results'] == 1
        assert all(receipt[k] for k in ('drained','request_worker_joined','delivery_worker_joined',
                                       'stop_reply_valid','stop_write_completed','transport_equal'))
        payload = (frame/'frame-1024.bin').read_bytes()
        assert payload == (frame/'data82-transport.bin').read_bytes() == bytes((7*j+32)&255 for j in range(1024))
    for value in (9, 5001, '2000.0'):
        name = f'test-long-invalid-{value}'
        path = output/name
        run(name, [runtime/'persistent_ingaas.exe', '--offline-recipe-session',
            runtime, path, uuid.uuid4(), 67108864, value, 30], expected_exit=64)
        assert not path.exists()


def microsecond_command(runtime, path, session, value, mode, gain=3):
    return [runtime/'persistent_ingaas.exe', '--offline-recipe-us-session',
            runtime, path, session, 67108864, value, gain, mode]


def check_microsecond_receipt(row, session, value, expected):
    nominal, mode, mantissa, exponent, ticks = expected
    assert row['session_id'] == session and row['long_exposure_protocol'] == 2
    assert row['exposure_us'] == value and row['exposure_ms'] == value/1000
    assert row['exposure_readback_verified'] and row['exposure_readback_us'] == nominal
    assert (row['exposure_timer_mode'], row['exposure_timer_mantissa'],
            row['exposure_timer_exponent'], row['exposure_timer_ticks_100ns']) == (mode, mantissa, exponent, ticks)


def check_microsecond_exposures(run, runtime, output):
    cases = (
        (20, 30, (20, '100ns', 200, 0, 200)),
        (500, 30, (500, '100ns', 156, 5, 4992)),
        (1234, 30, (1234, '100ns', 192, 6, 12288)),
        (100500, 30, (101000, '1ms', 101, 0, 1010000)),
        (5000500, 30, (5001000, '1ms', 156, 5, 49920000)),
        (6500000, 30, (6500000, '1ms', 203, 5, 64960000)),
        (4294967295, 30, (4294967000, '1ms', 131, 15, 42926080000)),
        (2000000, 31, (2000000, '1ms', 250, 3, 20000000)),
        (1250000, 32, (1250000, '1ms', 156, 3, 12480000)),
    )
    for value, mode, expected in cases:
        session, request = str(uuid.uuid4()), str(uuid.uuid4())
        name = f'test-microsecond-{value}-mode-{mode}'
        path = output/name
        capture = value != 4294967295  # Verify the maximum without a 71-minute offline frame.
        result = run(name, microsecond_command(runtime, path, session, value, mode),
                     input_text=(f'C 1 {request}\n' if capture else '')+'Q\n',
                     expected_exit=int(mode != 30))
        ready = json.loads((path/'ready.json').read_text())
        check_microsecond_receipt(ready,session,value,expected)
        assert ready['initialized'] and (ready['exposure_min_us'],ready['exposure_max_us'],
            ready['exposure_step_us']) == (20,4294967295,1)
        closed = json.loads((path/'closed.json').read_text())
        assert closed['cleanup_verified'] and closed['session_id'] == session
        native = next(json.loads(line) for line in result.stdout.splitlines() if 'persistent_native_fake' in line)
        assert native['hardware_calls']==0 and native['starts']==native['reads']==int(capture)
        assert native['handles_before']==native['handles_after']
        frame = path/'frame-000001'
        if not capture or mode!=30:
            assert closed['completed_frames']==0 and closed['error']=={30:0,31:13,32:1460}[mode]
            assert not (frame/'frame.json').exists() and not (frame/'cancelled.json').exists()
            continue
        assert not closed['error'] and closed['completed_frames']==1
        row=json.loads((frame/'frame.json').read_text())
        check_microsecond_receipt(row,session,value,expected)
        assert (row['request_id'],row['sequence'],row['native_frame_count'])==(request,1,1)
        assert all(row[k] for k in ('drained','request_worker_joined','delivery_worker_joined',
                                   'stop_reply_valid','stop_write_completed','transport_equal'))
        if expected[4]>10000000:
            assert expected[4]/10000-20 <= row['start_to_publication_ms'] < expected[4]/10000+10000
        assert (frame/'frame-1024.bin').read_bytes()==(frame/'data82-transport.bin').read_bytes()
    for index,value in enumerate((0,19,4294967296,'99999999999999999999','20.0','020','+20','-20','20x')):
        name = f'test-microsecond-invalid-{index}'
        path = output/name
        run(name,microsecond_command(runtime,path,uuid.uuid4(),value,30),expected_exit=64)
        assert not path.exists()
    check_microsecond_cancellation(runtime, output)


def check_microsecond_cancellation(runtime, output):
    session, request = str(uuid.uuid4()), str(uuid.uuid4())
    path = output/'test-microsecond-cancel'
    command = list(map(str,microsecond_command(runtime,path,session,2000000,33)))
    with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as process:
        process.stdin.write(f'C 1 {request}\n')
        process.stdin.flush()
        log=path/'session.jsonl'
        deadline=time.monotonic()+5
        while not log.exists() or '"stage":"capture"' not in log.read_text():
            assert process.poll() is None and time.monotonic()<deadline
            time.sleep(.005)
        (path/f'cancel-{request}.request').touch(exist_ok=False)
        assert process.wait(timeout=5)==1
        stdout,stderr=process.communicate()
    (output/'test-microsecond-cancel.txt').write_text(stdout+stderr)
    native=next(json.loads(row) for row in stdout.splitlines() if 'persistent_native_fake' in row)
    assert native['hardware_calls']==0 and native['starts']==native['reads']==1
    assert native['handles_before']==native['handles_after']
    frame=path/'frame-000001'
    cancelled=json.loads((frame/'cancelled.json').read_text())
    assert (cancelled['session_id'],cancelled['request_id'],cancelled['sequence'])==(session,request,1)
    assert cancelled['long_exposure_protocol']==2 and cancelled['error']==995
    assert all(cancelled[k] for k in ('drained','request_worker_joined','delivery_worker_joined',
                                     'stop_reply_valid','stop_write_completed'))
    assert not (frame/'frame.json').exists() and not (frame/'frame-1024.bin').exists()
    closed=json.loads((path/'closed.json').read_text())
    assert closed['error']==995 and closed['completed_frames']==0 and closed['cleanup_verified']


if __name__ == '__main__':
    check(*sys.argv[1:3], mode=int(sys.argv[3]) if len(sys.argv)>3 else 13)
