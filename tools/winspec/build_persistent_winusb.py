"""Build a separate pinned persistent candidate and run fake-transport tests only."""
import argparse
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
from types import ModuleType
import uuid

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SOURCE = HERE/'persistent'
TEMPERATURE_INPUT_PINS = {
    'temperature_read.c': '9a426a6416d9ed650f7294e8303c8b4426293bf3ded7f79201de7886487ead6e',
    'temperature_read.h': '34e456dd192270f49abd56306920d9f73076855c7d13c58835180a4af67038a3',
    'tests/temperature_read_test.c': '411729c1668a9b0120d3213902b56024c221198906ae68aaad2e357bf933ed5e',
}


def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_hash(path, expected):
    actual = sha(path)
    if actual != expected:
        raise ValueError(f'SHA-256 mismatch: {path} (expected {expected}, got {actual})')


def remap_baseline_source(recorded, baseline_root):
    """Resolve recorded usb_compat paths against the provided copy of that tree."""
    path = PureWindowsPath(recorded)
    for position, part in enumerate(path.parts):
        if part.casefold() != 'usb_compat':
            continue
        relative = path.parts[position + 1:]
        if not relative or '..' in relative:
            raise ValueError(f'Invalid baseline source path: {recorded}')
        remapped = baseline_root.joinpath(*relative).resolve()
        if not remapped.is_relative_to(baseline_root):
            raise ValueError(f'Baseline source escapes its root: {recorded}')
        return remapped
    return Path(recorded)


def load_export_table(usb):
    path = usb/'winusb_legacy/export_table.py'
    module = ModuleType('_persistent_usb_export_table')
    module.__file__ = str(path)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


def replace_once(source, marker, replacement):
    if source.count(marker) != 1:
        raise ValueError(f'Frozen source marker expected exactly once: {marker}')
    return source.replace(marker, replacement)


def temperature_fake_source(fake):
    fake = replace_once(fake, 'static BYTE detector_[268];', r'''
static BYTE detector_[268];
static DWORD temperature_step_,temperature_reads_,temperature_samples_;
static BOOL temperature_armed_;
__declspec(dllexport) BOOL WINAPI WsOfflineTemperatureArmV1(void){
 CHECK(mode_>=25&&mode_<=29&&!temperature_armed_);
 temperature_step_=0;temperature_armed_=TRUE;return TRUE;
}
''')
    fake = replace_once(fake, 'mode<=24&&', 'mode<=29&&')
    fake = replace_once(fake, 'if(reg==0x54){CHECK(eeprom_query_<295);', r'''
  if(temperature_armed_){
   DWORD step=temperature_step_++;
   CHECK(step<=12&&reg==((step==0||step==12)?0x42:0x46));
   temperature_reads_++;
   if(reg==0x42)value=((mode_==26&&step==0)||(mode_==27&&step==12))?0x8786:0x8787;
   else {temperature_samples_++;value=mode_==28?0:0x0096;}
   f->buf[1][0]=(BYTE)value;f->buf[1][1]=(BYTE)(value>>8);
   if(step==12||mode_==26||(mode_==29&&step==1))temperature_armed_=FALSE;
   terminal(f,1,(mode_==29&&step==1)?1:2,0);
   terminal(f,2,length,0);return TRUE;
  }
  if(reg==0x54){CHECK(eeprom_query_<295);''')
    fake = replace_once(fake, 'CHECK(reg!=0x46);', 'CHECK(!temperature_armed_&&reg!=0x46);')
    return replace_once(fake, 'printf("{\\"suite\\":\\"persistent_native_fake\\",',
        'if(mode_>=25)printf("{\\"suite\\":\\"temperature_fake\\",\\"reads\\":%lu,\\"samples\\":%lu}\\n",temperature_reads_,temperature_samples_);\n '
        'printf("{\\"suite\\":\\"persistent_native_fake\\",')


def check_temperature(run, runtime, output, locked_samples=False):
    for mode, state, number, before, after, samples, reads in (
        (25, 'unlocked', -100, 0x8787, 0x8787, 11, 13),
        (26, 'locked', -100, 0x8786, 0x8786, 11, 13) if locked_samples else (26, 'locked', None, 0x8786, None, 0, 1),
        (27, 'locked', None, 0x8787, 0x8786, 11, 13),
        (28, 'range_endpoint', None, 0x8787, 0x8787, 11, 13),
        (29, None, None, None, None, 1, 2),
    ):
        session, request = str(uuid.uuid4()), str(uuid.uuid4())
        path = output/f'test-temperature-{mode}'
        if mode == 25:
            # Exercise idle temperature queries before and between drained frames.
            next_request, frame_one, frame_two = (str(uuid.uuid4()) for _ in range(3))
            commands = f'T {request}\nC 1 {frame_one}\nT {next_request}\nC 2 {frame_two}\nQ\n'
        else:
            commands = f'T {request}\nQ\n'
        result = run(f'temperature-integration-{mode}',
            [runtime/'persistent_ingaas.exe', '--offline-session', runtime, path, session, mode],
            input_text=commands, expected_exit=int(state is None))
        ready = json.loads((path/'ready.json').read_text())
        closed = json.loads((path/'closed.json').read_text())
        total = 2 if mode == 25 else 1
        assert ready['temperature_protocol'] == 1 and ready['session_id'] == session and ready['initialized']
        assert closed['session_id'] == session
        assert closed['cleanup_verified'] and closed['completed_frames'] == (2 if mode == 25 else 0)
        counters = next(json.loads(line) for line in result.stdout.splitlines() if '"temperature_fake"' in line)
        assert counters['reads'] == reads*total and counters['samples'] == samples*total
        receipts = sorted(path.glob('temperature-*.json'))
        if state is None:
            assert closed['error'] and not receipts and not list(path.glob('temperature-*.partial'))
            continue
        assert not closed['error'] and len(receipts) == total
        expected_requests = {request, next_request} if mode == 25 else {request}
        for receipt in receipts:
            row = json.loads(receipt.read_text())
            assert row['temperature_protocol'] == 1 and row['session_id'] == session
            assert row['request_id'] in expected_requests and receipt.name == f"temperature-{row['request_id']}.json"
            assert (row['state'], row['temperature_c'], row['status_before'], row['status_after']) == (state, number, before, after)
            assert row['raw_words'] == ([0 if mode == 28 else 0x0096]*samples)


def setpoint_fake_source(fake):
    """Admit exactly one register-0x46 output carrying the pinned -100 C count."""
    fake = replace_once(fake, 'static BYTE detector_[268];',
                        'static BYTE detector_[268];\nstatic DWORD setpoint_writes_;')
    fake = replace_once(fake, 'CHECK(!temperature_armed_&&reg!=0x46);',
        'CHECK(!temperature_armed_);'
        'if(reg==0x46){CHECK(length==6&&!bytes[2]&&bytes[4]==150&&!bytes[5]&&!setpoint_writes_);setpoint_writes_++;'
        'if(mode_==34){terminal(f,2,0,ERROR_CRC);return TRUE;}}')
    fake = replace_once(fake, 'mode<=33&&', 'mode<=36&&')
    # This build samples the ADC behind a locked first status as well.
    fake = replace_once(fake, 'if(reg==0x42)value=((mode_==26&&step==0)||(mode_==27&&step==12))?0x8786:0x8787;',
                        'if(reg==0x42)value=(mode_==26||(mode_==27&&step==12))?0x8786:0x8787;')
    fake = replace_once(fake, 'if(step==12||mode_==26||(mode_==29&&step==1))temperature_armed_=FALSE;',
                        'if(step==12||(mode_==29&&step==1))temperature_armed_=FALSE;')
    return replace_once(fake, 'printf("{\\"suite\\":\\"persistent_native_fake\\",',
        'printf("{\\"suite\\":\\"setpoint_fake\\",\\"writes\\":%lu}\\n",setpoint_writes_);\n '
        'printf("{\\"suite\\":\\"persistent_native_fake\\",')


def check_setpoint(run, runtime, output):
    """A clean session programs the cooling target once, before it reports ready."""
    session = str(uuid.uuid4())
    path = output/'test-setpoint'
    result = run('setpoint-integration', [runtime/'persistent_ingaas.exe', '--offline-session', runtime, path, session, 13],
                 input_text='Q\n')
    ready = json.loads((path/'ready.json').read_text())
    closed = json.loads((path/'closed.json').read_text())
    assert (ready['setpoint_protocol'], ready['setpoint_count'], ready['setpoint_c']) == (1, 150, -100.0)
    assert closed['session_id'] == session and closed['cleanup_verified'] and not closed['error']
    counters = next(json.loads(line) for line in result.stdout.splitlines() if '"setpoint_fake"' in line)
    assert counters['writes'] == 1
    log = ''.join(item.read_text(errors='replace') for item in path.rglob('*') if item.is_file())
    assert log.count('"setpoint_written_count"') == 1 and 'setpoint_write_failed' not in log

    # A wrong count and a missing status buffer are refused before the wire; the
    # session then programs the target normally.
    session, path = str(uuid.uuid4()), output/'test-setpoint-rejections'
    result = run('setpoint-rejections', [runtime/'persistent_ingaas.exe', '--offline-session', runtime, path, session, 35],
                 input_text='Q\n')
    counters = next(json.loads(line) for line in result.stdout.splitlines() if '"setpoint_fake"' in line)
    log = ''.join(item.read_text(errors='replace') for item in path.rglob('*') if item.is_file())
    assert counters['writes'] == 1 and log.count('"setpoint_rejections_verified"') == 1
    assert json.loads((path/'ready.json').read_text())['setpoint_count'] == 150

    # Ordinary register output of 0x46 is denied, and that denial latches: the
    # session ends without ever writing the register or reporting ready.
    session, path = str(uuid.uuid4()), output/'test-setpoint-plain-output'
    result = run('setpoint-plain-output', [runtime/'persistent_ingaas.exe', '--offline-session', runtime, path, session, 36],
                 input_text='Q\n', expected_exit=1)
    counters = next(json.loads(line) for line in result.stdout.splitlines() if '"setpoint_fake"' in line)
    closed = json.loads((path/'closed.json').read_text())
    log = ''.join(item.read_text(errors='replace') for item in path.rglob('*') if item.is_file())
    assert counters['writes'] == 0 and not (path/'ready.json').exists()
    assert closed['cleanup_verified'] and closed['error'] and '"setpoint_plain_output_denied"' in log
    assert '"setpoint_written_count"' not in log

    # A failed write must end the session before it reports ready, with cleanup proven.
    session, path = str(uuid.uuid4()), output/'test-setpoint-write-failure'
    run('setpoint-write-failure', [runtime/'persistent_ingaas.exe', '--offline-session', runtime, path, session, 34],
        input_text='Q\n', expected_exit=1)
    closed = json.loads((path/'closed.json').read_text())
    log = ''.join(item.read_text(errors='replace') for item in path.rglob('*') if item.is_file())
    assert not (path/'ready.json').exists() and closed['session_id'] == session
    assert closed['cleanup_verified'] and closed['error'] and 'setpoint_write_failed' in log
    assert '"setpoint_written_count"' not in log


def long_exposure_fake_source(fake, protocol=1):
    fake = replace_once(fake, 'mode<=29&&', f'mode<={32 if protocol == 1 else 33}&&')
    fake = replace_once(fake, 'return finish(h,WS_DATA_IN,ov,n);', '''if(mode_>=30){
  /* The older test fixture caps finish() at 5 s. The real provider calls
   * WinUsb_GetOverlappedResult with wait=TRUE. Leave DATA cancellation to
   * the helper deadline and preserve finish()'s terminal accounting. */
  CHECK(WaitForSingleObject(ov->hEvent,INFINITE)==WAIT_OBJECT_0);
 }
 return finish(h,WS_DATA_IN,ov,n);''')
    marker = '__declspec(dllexport) DWORD WINAPI WsOfflineVerifyV1(void)'
    fake = replace_once(fake, marker, r'''
static DWORD WINAPI delayed_publication(void *v){
 DWORD i,delay=(DWORD)v;
 Sleep(delay);
 for(i=0;i<1024;i++)nf.buf[0][i]=(BYTE)(7*i+31+nf.starts);
 terminal(&nf,0,1024,0);
 return 0;
}
__declspec(dllexport) DWORD WINAPI WsOfflinePublishLongExposureV1(DWORD ms){
 CHECK(mode_>=30&&mode_<=32&&ms>1000&&ms<=5000);
 CHECK(nf.starts==nf.begun[0]&&nf.starts>=1&&nf.ov[0]);
 if(delayed_){
  CHECK(WaitForSingleObject(delayed_,INFINITE)==WAIT_OBJECT_0&&CloseHandle(delayed_));
  delayed_=NULL;
 }
 if(mode_==32)return 1; /* Never publish. Exercise the capture timeout and drain. */
 delayed_=CreateThread(NULL,0,delayed_publication,(void*)(mode_==31?150:ms),0,NULL);
 CHECK(delayed_);
 return 1;
}
'''+marker)
    if protocol == 2:
        fake = replace_once(fake, 'mode_<=32&&ms>1000&&ms<=5000', 'mode_<=33&&ms<=4294968')
        fake = replace_once(fake, 'if(mode_==32)return 1;', 'if(mode_>=32)return 1;')
    return fake


def long_exposure_native_source(native):
    native = replace_once(native, 'DWORD event_count,event_closed,event_live,native_fault;',
        '''DWORD event_count,event_closed,event_live,native_fault;
 DWORD exposure_readback_us;
 double frame_start_ms,start_to_publication_ms;''')
    native = replace_once(native, 'log_line(p,"exposure_readback_after_init_us",(DWORD)(observed*1000000.0+0.5),0);',
        '''p->exposure_readback_us=(DWORD)(observed*1000000.0+0.5);
   log_line(p,"exposure_readback_after_init_us",p->exposure_readback_us,0);''')
    native = replace_once(native, 'p->started=TRUE;\n  result=((One)FIELD(p->object,8))',
        'p->started=TRUE;p->frame_start_ms=milliseconds(p);\n  result=((One)FIELD(p->object,8))')
    native = replace_once(native, 'if(!((NoArg)GetProcAddress(p->usb,"WsOfflinePublishV1"))())return FALSE;',
        '''if(injected_mode>=30){
   DWORD(WINAPI*publish)(DWORD)=(void*)GetProcAddress(p->usb,"WsOfflinePublishLongExposureV1");
   if(!publish||!publish(ws_exposure_ms))return FALSE;
  }else if(!((NoArg)GetProcAddress(p->usb,"WsOfflinePublishV1"))())return FALSE;''')
    native = replace_once(native, 'if(GetTickCount()-j>=(WS_INJECTED_TRANSPORT?100:10000))',
        '''if((!WS_INJECTED_TRANSPORT||injected_mode>=30)
      ? milliseconds(p)-p->frame_start_ms>=ws_exposure_ms+WS_PUBLICATION_OVERHEAD_MS
      : GetTickCount()-j>=100)''')
    return replace_once(native, '}log_line(p,"publication_observed",p->info.data.bytes,0);',
        '''}
  p->start_to_publication_ms=milliseconds(p)-p->frame_start_ms;
  if(ws_exposure_ms>WS_SHORT_EXPOSURE_MAX_MS&&
     p->start_to_publication_ms+WS_PUBLICATION_EARLY_TOLERANCE_MS<ws_exposure_ms){
   log_line(p,"premature_publication_ms",(DWORD)p->start_to_publication_ms,ERROR_INVALID_DATA);
   return failure(ERROR_INVALID_DATA);
  }
  log_line(p,"publication_observed",p->info.data.bytes,0);''')


def microsecond_exposure_native_source(native):
    native = long_exposure_native_source(native)
    native = replace_once(native, 'DWORD exposure_readback_us;',
        '''DWORD exposure_readback_us;
 ws_exposure_timer exposure_timer;
 unsigned long long exposure_ticks_100ns;''')
    for phase, readback in [('before', '''{
   if(!p->dispatch(p->port,WS_PIPP_EXPOSURE_ARM,0,0,0))return FALSE;
   if(((DoubleSetter)FIELD(p->object,0x20))(p->object,0x7f,ws_exposure_us/1000000.0)!=1||
      !info_ok(p,"exposure_configured"))return FALSE;
   if(!read_exposure(p,"exposure_readback_before_init_us"))return FALSE;
  }'''), ('after', '''{
   unsigned long long unit,nominal_ticks;
   if(!read_exposure(p,"exposure_readback_after_init_us")||
      !p->dispatch(p->port,WS_PIPP_EXPOSURE_READ,(DWORD)&p->exposure_timer,sizeof(p->exposure_timer),0))return FALSE;
   unit=ws_timer_quantum_100ns(&p->exposure_timer);
   nominal_ticks=(unsigned long long)p->exposure_readback_us*10;
   p->exposure_ticks_100ns=unit*p->exposure_timer.mantissa;
   if(!unit||p->exposure_ticks_100ns>nominal_ticks||nominal_ticks-p->exposure_ticks_100ns>unit)
    return failure(ERROR_INVALID_DATA);
  }''')]:
        end_marker = 'log_line(p,"exposure_readback_'+phase+'_init_us",'
        end= native.index('}', native.index(end_marker))+1
        begin= native.rindex('{\n   double expected=',0,end)
        native=native[:begin]+readback+native[end:]
    native = replace_once(native, 'static BOOL native_step(', r'''
static BOOL read_exposure(physical*p,const char*stage){
 double observed=-1.0,us;
 DWORD expected=ws_exposure_us<100000?ws_exposure_us:
    (DWORD)(((unsigned long long)ws_exposure_us+500)/1000*1000);
 if(((Three)FIELD(p->object,0x30))(p->object,0x7f,(DWORD)&observed)!=1)return failure(ERROR_INVALID_DATA);
 us=observed*1000000.0;
 if(!(us>expected-0.5&&us<expected+0.5))return failure(ERROR_INVALID_DATA);
 p->exposure_readback_us=(DWORD)(us+0.5);
 log_line(p,stage,p->exposure_readback_us,0);
 return TRUE;
}

static void exposure_receipt(char*text,physical*p){
 sprintf(text+strlen(text)-2,",\"long_exposure_protocol\":2,\"exposure_us\":%lu,\"exposure_readback_us\":%lu,"
    "\"exposure_timer_mantissa\":%lu,\"exposure_timer_exponent\":%lu,\"exposure_timer_mode\":\"%s\","
    "\"exposure_timer_ticks_100ns\":%I64u}\n",ws_exposure_us,p->exposure_readback_us,
    p->exposure_timer.mantissa,p->exposure_timer.selector&15UL,
    p->exposure_timer.selector&0x80?"100ns":"1ms",p->exposure_ticks_100ns);
}

static BOOL native_step(''')
    native = replace_once(native, 'publish(ws_exposure_ms)',
        'publish((DWORD)((p->exposure_ticks_100ns+9999)/10000))')
    native = replace_once(native, 'if(p->info.published&&p->info.data.callback_succeeded)break;',
        'result=ws_capture_cancellation();if(result)return failure(result);\n   '
        'if(p->info.published&&p->info.data.callback_succeeded)break;')
    native = replace_once(native, 'ws_exposure_ms+WS_PUBLICATION_OVERHEAD_MS',
        'p->exposure_ticks_100ns/10000.0+WS_PUBLICATION_OVERHEAD_MS')
    native = replace_once(native, 'if(ws_exposure_ms>WS_SHORT_EXPOSURE_MAX_MS&&',
        'if(p->exposure_ticks_100ns>WS_SHORT_EXPOSURE_MAX_MS*10000ULL&&')
    return replace_once(native, 'WS_PUBLICATION_EARLY_TOLERANCE_MS<ws_exposure_ms)',
        'WS_PUBLICATION_EARLY_TOLERANCE_MS<p->exposure_ticks_100ns/10000.0)')


def portable_device_source(source):
    marker = '#include <wchar.h>'
    assert source.count(marker) == 1
    source = source.replace(marker, marker+'\n#include "portable_binding.h"\n'
                            '#undef WS_A010_INSTANCE\n#define WS_A010_INSTANCE ws_bound_instance()')
    marker = 'SetLastError(0);list=a->devices(&dedicated_guid,NULL,NULL,0x12);'
    assert source.count(marker) == 2
    return source.replace(marker, 'if(!ws_bound_instance()[0])return fail(ERROR_INVALID_PARAMETER);'+marker)


def build(baseline_root, output, *, portable=False, temperature=False, long_exposure=False,
          microsecond_exposure=False, temperature_setpoint=False, compiler=None):
    if temperature_setpoint and not microsecond_exposure:
        raise ValueError('--temperature-setpoint requires --microsecond-exposure')
    if long_exposure and microsecond_exposure:
        raise ValueError('Choose one exposure protocol')
    if microsecond_exposure and not (portable and temperature):
        raise ValueError('--microsecond-exposure requires --portable and --temperature')
    if long_exposure and not (portable and temperature):
        raise ValueError('--long-exposure requires --portable and --temperature')
    if temperature and not portable:
        raise ValueError('--temperature requires --portable')
    usb, output = Path(baseline_root).resolve(), Path(output).resolve()
    if temperature and output.is_relative_to(usb):
        raise ValueError('Build output must be outside the private baseline')
    if compiler is not None:
        compiler = Path(compiler).resolve(strict=True)
        if not compiler.is_file():
            raise ValueError(f'Invalid compiler executable: {compiler}')

    # Import the pinned baseline helpers without writing __pycache__ into their source tree.
    previous_bytecode = sys.dont_write_bytecode
    previous_import_path = sys.path.copy()
    sys.dont_write_bytecode = True
    try:
        return _build(usb, output, portable=portable, temperature=temperature,
                      exposure_protocol=2 if microsecond_exposure else int(long_exposure),
                      setpoint=temperature_setpoint, compiler=compiler)
    finally:
        sys.dont_write_bytecode = previous_bytecode
        sys.path[:] = previous_import_path


def _build(usb, output, *, portable, temperature, exposure_protocol, compiler, setpoint=False):
    acq = usb/'winusb_acquisition'
    frozen = acq/'build/physical_freerun_frozen'
    raw = acq/'build/rawdiag001'
    verify_hash(frozen/'evidence.json', 'b1c53163206e8e6d40d6f406c0e1cc735338c4cb403480caf7229f03ccdf611b')
    verify_hash(raw/'evidence.json', '66ddac044398630797eef650544f4dea99dd5a26cc5d16a75e2c0050565d22e1')
    baseline = json.loads((frozen/'evidence.json').read_text())
    raw_evidence = json.loads((raw/'evidence.json').read_text())
    verified_sources = {}
    for mapping in (baseline['sources'], raw_evidence['sources']):
        for recorded_path, digest in mapping.items():
            path = remap_baseline_source(recorded_path, usb)
            verify_hash(path, digest)
            verified_sources[str(path)] = digest
    for name, digest in raw_evidence['artifacts'].items():
        verify_hash(raw/name, digest)
    if temperature:
        for name, digest in TEMPERATURE_INPUT_PINS.items():
            verify_hash(usb/name, digest)
            verified_sources[str(usb/name)] = digest
    if compiler is None:
        sys.path.insert(0, str(acq))
        import build_physical_native as base
        compiler = base.CC
    export_table = load_export_table(usb)
    cc = [str(compiler), '-m32', '-Wall', '-Werror', '-I', str(acq), '-I', str(usb/'winusb_session'), '-I', str(SOURCE)]
    if temperature:
        cc.extend(['-DWS_TEMPERATURE_PROTOCOL=1', '-I', str(usb)])
    if setpoint:
        cc.append('-DWS_SETPOINT_PROTOCOL=1')
    if exposure_protocol:
        cc.append(f'-DWS_LONG_EXPOSURE_PROTOCOL={exposure_protocol}')
    core_includes = ['-I', output] if exposure_protocol == 2 else []
    if exposure_protocol == 2:
        sys.path.insert(0, str(SOURCE))
        import gain_build
    test_environment = os.environ.copy()
    if portable:
        cc.append('-DWS_PORTABLE_BINDING=1')
        # The physical helper is compiled but never executed by this builder.
        # Offline lifecycle tests still need an explicit process binding.
        test_environment['SPECTRALSWEEP_ST133_INSTANCE'] = r'USB\VID_0BD7&PID_A010\9&NEWPC&0&3'
    output.mkdir(parents=True, exist_ok=False)
    report = {'passed': False, 'hardware_calls': 0, 'physical_mode_executed': False, 'runs': [],
              'sources': {str(p): sha(p) for p in SOURCE.iterdir() if p.is_file()},
              'baseline_manifest_sha256': sha(frozen/'evidence.json')}
    if temperature:
        report.update(temperature_protocol=1, baseline_sources=verified_sources,
                      compiler={'path': str(compiler), 'sha256': sha(compiler)})
    if exposure_protocol:
        report['long_exposure_protocol'] = exposure_protocol
    if setpoint:
        report['setpoint_protocol'] = 1
    report['sources'][str(Path(__file__).resolve())] = sha(__file__)
    def run(name, command, *, input_text=None, expected_exit=0):
        result = subprocess.run(list(map(str, command)), input=input_text, capture_output=True,
                                text=True, env=test_environment, cwd=output, timeout=120)
        (output/(name+'.txt')).write_text(result.stdout+result.stderr, encoding='utf-8')
        report['runs'].append({'name': name, 'exit_code': result.returncode})
        if expected_exit:
            report['runs'][-1]['expected_exit_code'] = expected_exit
        print(name, result.returncode, result.stdout[-700:], result.stderr[-1600:], flush=True)
        assert result.returncode == expected_exit, name
        return result
    core = [SOURCE/'legacy.c', SOURCE/'frame.c', SOURCE/'session_reuse.c',
            acq/'frame.c', acq/'acquisition_control.c', usb/'control_eeprom.c', usb/'controller_image.c']
    try:
        if exposure_protocol == 2:
            (output/'gain_legacy_acquisition.c').write_text(
                gain_build.gain_legacy_source((acq/'legacy_acquisition.c').read_text()))
            (output/'gain_smart_head.c').write_text(
                gain_build.gain_smart_head_source((acq/'smart_head.c').read_text()))
        if temperature:
            temperature_source = usb/'temperature_read.c'
            core.append(temperature_source)
            run('temperature-unit-build', cc+['-o', output/'temperature-test.exe',
                usb/'tests/temperature_read_test.c', temperature_source])
            run('temperature-unit', [output/'temperature-test.exe'])
        device_source = usb/'winusb_session/device_open.c'
        if portable:
            device_source = output/'portable_device_open.c'
            device_source.write_text(portable_device_source((usb/'winusb_session/device_open.c').read_text()))
            run('portable-binding-build', cc+['-o', output/'binding-test.exe', SOURCE/'portable_binding_test.c'])
            for number, (value, expected) in enumerate([
                (r'usb\vid_0bd7&pid_a010\9&newpc&0&3', r'USB\VID_0BD7&PID_A010\9&NEWPC&0&3'),
                ('missing', 'reject'), (r'USB\VID_0BD7&PID_A026\OTHER', 'reject'),
                (r'USB\VID_0BD7&PID_A010\*', 'reject'), (r'USB\VID_0BD7&PID_A010\a\b', 'reject'),
                ('USB\\VID_0BD7&PID_A010\\'+'X'*201, 'reject'),
            ]):
                run(f'portable-binding-{number}', [output/'binding-test.exe', value, expected])
            fixture = (usb/'winusb_session/device_open_test.c').read_text().replace(
                '#include "device_open_api.h"', '#include "device_open_api.h"\n'
                '#undef WS_A010_INSTANCE\n#define WS_A010_INSTANCE "USB\\\\VID_0BD7&PID_A010\\\\9&NEWPC&0&3"')
            (output/'portable_opener_test.c').write_text(fixture)
            run('portable-opener-build', cc+['-o', output/'opener-test.exe', output/'portable_opener_test.c',
                device_source, usb/'winusb_session/winusb_provider.c', usb/'winusb_session/session.c'])
            run('portable-opener', [output/'opener-test.exe'])
        # Patch only this private generated copy. The frozen source stays intact.
        native = (acq/'physical_native.c').read_text()
        old = 'if(((DoubleSetter)FIELD(p->object,0x20))(p->object,0x7f,0.1)!=1||!info_ok(p,"exposure_100ms"))return FALSE;'
        assert native.count(old) == 1
        native = native.replace(old, '''{
   double expected=(double)ws_exposure_ms/1000.0,observed=-1.0;
   if(((DoubleSetter)FIELD(p->object,0x20))(p->object,0x7f,expected)!=1||!info_ok(p,"exposure_configured"))return FALSE;
   if(((Three)FIELD(p->object,0x30))(p->object,0x7f,(DWORD)&observed)!=1||observed!=expected)return failure(ERROR_INVALID_DATA);
   log_line(p,"exposure_readback_before_init_us",(DWORD)(observed*1000000.0+0.5),0);
  }''')
        old = 'if(result!=1||!p->info.initialized||FIELD(p->port,0x374)!=1024'
        assert native.count(old) == 1
        native = native.replace(old, '''{
   double expected=(double)ws_exposure_ms/1000.0,observed=-1.0;
   if(((Three)FIELD(p->object,0x30))(p->object,0x7f,(DWORD)&observed)!=1||observed!=expected)return failure(ERROR_INVALID_DATA);
   log_line(p,"exposure_readback_after_init_us",(DWORD)(observed*1000000.0+0.5),0);
  }
  '''+old)
        old = 'DWORD event_count,event_closed,native_fault;'
        assert native.count(old) == 1
        native = native.replace(old, 'DWORD event_count,event_closed,event_live,native_fault;')
        begin = native.index('static BOOL is_event(')
        end = native.index('static HANDLE WINAPI database_open', begin)
        native = native[:begin]+'#include "persistent_events.h"\n'+native[end:]
        old = 'if(p->event_count!=p->event_closed)'
        assert native.count(old) == 1
        native = native.replace(old, 'if(p->event_live||p->event_count!=p->event_closed)')
        old = 'static void log_line(physical*p,const char*stage,DWORD value,DWORD error){'
        assert native.count(old) == 1
        native = native.replace(old, '#include "persistent_log.h"\n'+old)
        old = 'char line[512];DWORD n,w,saved=GetLastError();'
        assert native.count(old) == 1
        native = native.replace(old, 'char line[512];DWORD n,saved=GetLastError();')
        old = 'fputs(line,stdout);fflush(stdout);n=(DWORD)length;if(p->log&&(!WriteFile(p->log,line,n,&w,NULL)||w!=n)&&!p->native_fault)p->native_fault=ERROR_WRITE_FAULT;'
        assert native.count(old) == 1
        native = native.replace(old, '''
#if WS_INJECTED_TRANSPORT
 if(injected_mode==24&&!strcmp(stage,"start_call_before"))persistent_log.fault=ERROR_DISK_FULL;
#endif
 n=(DWORD)length;if(p->log&&!pl_write(line,n)&&!p->native_fault)p->native_fault=ERROR_WRITE_FAULT;''')
        old = 'if(p->started)return failure(ERROR_ALREADY_EXISTS);p->started=TRUE;log_line(p,"start_call_before",0,0);'
        assert native.count(old) == 1
        native = native.replace(old, 'if(p->started)return failure(ERROR_ALREADY_EXISTS);log_line(p,"start_call_before",0,0);if(p->native_fault)return failure(p->native_fault);p->started=TRUE;')
        if exposure_protocol == 2:
            native = gain_build.gain_native_source(microsecond_exposure_native_source(native))
        elif exposure_protocol == 1:
            native = long_exposure_native_source(native)
        (output/'persistent_physical_native.c').write_text(native)
        run('events-build', cc+['-o', output/'events-test.exe', SOURCE/'events_test.c'])
        run('events-test', [output/'events-test.exe'])
        run('unit-object', cc+['-Dmemcpy=ws_pipp_test_copy', '-Dws_frame_destroy=ws_rearm_test_destroy',
            '-Dws_frame_status=ws_rearm_test_status', '-c', '-o', output/'rearm.o', SOURCE/'frame.c'])
        run('unit-build', cc+['-o', output/'unit.exe', SOURCE/'frame_test.c', output/'rearm.o',
            SOURCE/'session_reuse.c', acq/'frame.c', acq/'acquisition_control.c', usb/'control_eeprom.c'])
        run('unit', [output/'unit.exe'])
        runtime = output/'runtime'; shutil.copytree(raw/'runtime', runtime)
        # The old executables remain in v1; this new release carries one helper.
        for exe in runtime.glob('*.exe'): exe.unlink()
        run('physical-usb-build', cc+core_includes+['-DWL_BUILD_DLL', '-shared', '-o', output/'usbdrvd.raw.dll',
            *core, usb/'winusb_session/winusb_provider.c', device_source])
        export_table.EXPECTED += [{'name': 'WsPippFrameV1', 'ordinal': 105, 'stack_pop_bytes': 20},
                                      {'name': 'WsReadDetectorImageV1', 'ordinal': 106, 'stack_pop_bytes': 20}]
        export_table.finalize(output/'usbdrvd.raw.dll', runtime/'usbdrvd.dll')
        header = (frozen/'physical_build.h').read_text()
        old = sha(frozen/'runtime/usbdrvd.dll'); assert header.count(old) == 1
        (output/'physical_build.h').write_text(header.replace(old, sha(runtime/'usbdrvd.dll')))
        run('physical-helper-build-only', cc+['-I', output, '-o', runtime/'persistent_ingaas.exe',
            SOURCE/'helper.c', SOURCE/'observer.c', usb/'controller_image.c', '-ladvapi32'])
        offline = output/'offline-runtime'; shutil.copytree(runtime, offline)
        offline_build = output/'offline-build'; offline_build.mkdir()
        (offline_build/'persistent_physical_native.c').write_text(native)
        fake = (raw/'offline-build/offline_usb.c').read_text()
        fake = fake.replace('nf.starts==1&&nf.begun[0]==1', 'nf.starts==nf.begun[0]&&nf.starts>=1')
        fake = fake.replace('(BYTE)(7*i+31)', '(BYTE)(7*i+31+nf.starts)')
        fake = fake.replace('mode<=21&&', 'mode<=24&&')
        fake = fake.replace('(mode_==1||mode_==19)?ERROR_CRC:0', '(mode_==22?ERROR_DEVICE_NOT_CONNECTED:((mode_==1||mode_==19)?ERROR_CRC:0))')
        marker = '__declspec(dllexport) DWORD WINAPI WsOfflineVerifyV1(void)'
        fake = fake[:fake.index(marker)]+r'''
__declspec(dllexport) DWORD WINAPI WsOfflineVerifyV1(void){
 DWORD w,c,after;BOOL(WINAPI*count)(HANDLE,PDWORD)=(void*)GetProcAddress(GetModuleHandleA("kernel32.dll"),"GetProcessHandleCount");
 if(delayed_){CHECK(WaitForSingleObject(delayed_,INFINITE)==WAIT_OBJECT_0&&CloseHandle(delayed_));delayed_=NULL;}
 wl_test_live(&w,&c);CHECK(!w&&!c&&nf.freed==1&&eeprom_query_==295&&detector_query_==282&&patterns_==1);
 CHECK(count(GetCurrentProcess(),&after)&&live_before_==after);
 printf("{\"suite\":\"persistent_native_fake\",\"starts\":%lu,\"reads\":%ld,\"handles_before\":%lu,\"handles_after\":%lu,\"hardware_calls\":0}\n",nf.starts,nf.begun[0],live_before_,after);return 1;
}
'''
        if temperature:
            fake = temperature_fake_source(fake)
        if exposure_protocol:
            fake = long_exposure_fake_source(fake, exposure_protocol)
        if setpoint:
            fake = setpoint_fake_source(fake)
        (offline_build/'offline_usb.c').write_text(fake)
        offline_header = (raw/'offline-build/physical_build.h').read_text()
        (offline_build/'physical_build.h').write_text(offline_header)
        run('offline-usb-build', cc+['-DWL_BUILD_DLL', '-DWL_TEST', '-I', offline_build, *core_includes, '-shared',
            '-o', offline_build/'usbdrvd.raw.dll', offline_build/'offline_usb.c', *core])
        export_table.EXPECTED += [dict(name=name, ordinal=ordinal, stack_pop_bytes=pop) for name, ordinal, pop in [
            ('WsOfflineInstallV1', 206, 4), ('WsOfflinePublishV1', 207, 0), ('WsOfflineVerifyV1', 208, 0),
            ('WinUsb_ReadPipe', 209, 24), ('WinUsb_GetOverlappedResult', 210, 16)]]
        if temperature:
            export_table.EXPECTED.append(dict(name='WsOfflineTemperatureArmV1', ordinal=211, stack_pop_bytes=0))
        if exposure_protocol:
            export_table.EXPECTED.append(dict(name='WsOfflinePublishLongExposureV1', ordinal=212, stack_pop_bytes=4))
        export_table.finalize(offline_build/'usbdrvd.raw.dll', offline/'usbdrvd.dll')
        old_offline = sha(raw/'offline-runtime/usbdrvd.dll'); assert offline_header.count(old_offline) == 1
        (offline_build/'physical_build.h').write_text(offline_header.replace(old_offline, sha(offline/'usbdrvd.dll')))
        run('offline-helper-build', cc+['-I', offline_build, '-o', offline/'persistent_ingaas.exe',
            SOURCE/'helper.c', SOURCE/'observer.c', usb/'controller_image.c', '-ladvapi32'])
        if temperature:
            check_temperature(run, offline, output, locked_samples=setpoint)
        if setpoint:
            check_setpoint(run, offline, output)
        sys.path.insert(0, str(SOURCE)); import offline_test
        # Older fake providers may write relative traces. Keep tests inside the candidate tree.
        previous_binding = os.environ.get('SPECTRALSWEEP_ST133_INSTANCE')
        if portable:
            os.environ['SPECTRALSWEEP_ST133_INSTANCE'] = test_environment['SPECTRALSWEEP_ST133_INSTANCE']
        try:
            with chdir(output):
                for mode in (13, 16, 18, 19, 20, 21, 22, 23, 24):
                    offline_test.check(offline, output/f'test-{mode}', mode, 3 if mode == 13 else 1)
                offline_test.check(offline, output/'test-eof', 13, 2, eof=True)
                offline_test.check(offline, output/'test-no-frames', 13, 0)
                offline_test.ready_write_failure(offline, output/'test-ready-write-failure')
                offline_test.partial_command_eof(offline, output/'test-partial-eof')
                if exposure_protocol == 2:
                    offline_test.check_microsecond_exposures(run, offline, output)
                    gain_build.check_gain(run, offline, output)
                elif exposure_protocol == 1:
                    offline_test.check_long_exposures(run, offline, output)
                offline_test.check(offline, output/'test-long-1000', 13, 1000)
        finally:
            if portable and previous_binding is None:
                os.environ.pop('SPECTRALSWEEP_ST133_INSTANCE', None)
            elif portable:
                os.environ['SPECTRALSWEEP_ST133_INSTANCE'] = previous_binding
        pins = {p.relative_to(runtime).as_posix(): sha(p) for p in runtime.rglob('*') if p.is_file()}
        manifest = json.loads((REPO/'app/devices/winusb_ingaas_runtime.json').read_text())
        manifest.update(release='experimental-persistent-recipes-v5', runtime_files=pins, runtime_directory='runtime-v5', log_protocol=1,
                        recipe_protocol=1, exposure_min_ms=10, exposure_max_ms=1000, max_accumulations=100,
                        scope='Manual integer 10..1000 ms, 512 x 1, uint16, fixed exposure per persistent session; host accumulation; no cooling writes or automated scans.',
                        source_evidence_sha256=None, baseline_manifest_sha256=sha(frozen/'evidence.json'))
        if portable:
            manifest.update(release='experimental-persistent-portable-v6', runtime_directory='runtime-v6-portable',
                            binding_protocol=1, device_instance=None)
        if temperature:
            manifest.update(release='experimental-persistent-portable-v7-temperature',
                            runtime_directory='runtime-v7-temperature', temperature_protocol=1,
                            scope='Persistent 512 x 1 capture and read-only temperature sampling; no cooling writes.')
        if exposure_protocol == 1:
            manifest.update(release='experimental-persistent-portable-v8-long-exposure',
                            runtime_directory='runtime-v8-long-exposure',
                            long_exposure_protocol=1, exposure_max_ms=5000,
                            scope='Integer 10..5000 ms persistent 512 x 1 uint16 capture with native exposure verification and read-only temperature sampling.')
        if exposure_protocol == 2:
            manifest.pop('exposure_min_ms')
            manifest.pop('exposure_max_ms')
            manifest.update(release='experimental-persistent-portable-v9-microseconds',
                            runtime_directory='runtime-v9-microseconds',
                            long_exposure_protocol=2, exposure_min_us=20, exposure_max_us=4294967295,
                            exposure_step_us=1, gain_protocol=1,
                            scope='Persistent 512 x 1 uint16 capture with acknowledged controller timer programming and read-only temperature sampling.')
        if setpoint:
            manifest.update(release='experimental-persistent-portable-v10-setpoint',
                            runtime_directory='runtime-v10-setpoint', setpoint_protocol=1, setpoint_c=-100.0,
                            scope='Persistent 512 x 1 uint16 capture with acknowledged controller timer programming, '
                                  'temperature sampling (also while locked) and one fixed -100 C '
                                  'cooling-target write per session.')
        (output/'runtime-manifest.json').write_text(json.dumps(manifest, indent=2))
        report['passed'] = True
    finally:
        report['artifacts'] = {str(p.relative_to(output)): sha(p) for p in output.rglob('*') if p.is_file()}
        (output/'evidence.json').write_text(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--portable', action='store_true', help='Require an explicitly enrolled A010 instance per computer')
    parser.add_argument('--temperature', action='store_true', help='Build the portable v7 read-only temperature candidate')
    exposure = parser.add_mutually_exclusive_group()
    exposure.add_argument('--long-exposure', action='store_true', help='Build the portable v8 10..5000 ms candidate')
    exposure.add_argument('--microsecond-exposure', action='store_true', help='Build the portable v9 controller timer candidate')
    parser.add_argument('--temperature-setpoint', action='store_true',
                        help='Build the portable v10 candidate that programs the -100 C cooling target at session start')
    parser.add_argument('--cc', type=Path, help='Explicit path to the pinned baseline-compatible 32-bit compiler')
    args = parser.parse_args()
    if args.temperature and not args.portable:
        parser.error('--temperature requires --portable')
    if args.long_exposure and not (args.portable and args.temperature):
        parser.error('--long-exposure requires --portable and --temperature')
    if args.temperature_setpoint and not args.microsecond_exposure:
        parser.error('--temperature-setpoint requires --microsecond-exposure')
    if args.microsecond_exposure and not (args.portable and args.temperature):
        parser.error('--microsecond-exposure requires --portable and --temperature')
    build(args.baseline_root, args.output, portable=args.portable, temperature=args.temperature,
          long_exposure=args.long_exposure, microsecond_exposure=args.microsecond_exposure,
          temperature_setpoint=args.temperature_setpoint, compiler=args.cc)
