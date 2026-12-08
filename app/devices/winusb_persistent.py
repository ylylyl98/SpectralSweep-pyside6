"""Own one pinned native camera session; serialize explicit single-frame requests."""
from datetime import datetime, timezone
import hashlib
import json
import logging
from math import floor, isfinite
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import uuid

from app.devices.winusb_runtime import default_state_dir, inspect_device, verify_runtime
from app.devices.winusb_evidence import read_receipt
from app.devices.winusb_retention import CaptureCache, CacheCapacityError
from app.devices.winusb_recipe import (
    CONTROLLER_GAIN_OPTIONS, DEFAULT_CONTROLLER_GAIN, controller_gain_proof, exposure_microseconds, microsecond_recipe,
    microsecond_timing, recipe, validate_controller_gain,
)
from app.devices.winusb_binding import select_release, INSTANCE_ENV

MANIFEST = Path(__file__).with_name('winusb_persistent_runtime.json')
TYPE10_CONTROLLER_EEPROM_SHA256 = '1bdd9b473953bd893891dd81607cc61b5eac6e5757f1eaaf994b8467a1bd8376'
_NATIVE_CANCELLED = 995
_NATIVE_MAX_SEQUENCE = 999999
# Transport faults in a row, with no delivered frame between them, that the bridge
# absorbs by opening a new session. One more latches the fault until reconnection.
MAX_CONSECUTIVE_SESSION_FAULTS = 3


class NativeCaptureCancelled(RuntimeError):
    def __init__(self, phase, *, close_error=0):
        super().__init__(f'Local acquisition cancelled {phase}')
        self.close_error = close_error


def manifest():
    return json.loads(MANIFEST.read_text(encoding='utf-8'))


def _read(path):
    try:
        return read_receipt(path)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'Native evidence missing or invalid: {path}') from exc


def _save(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False), encoding='utf-8')


def _process_exited(pid):
    """Require definite absence or a signaled process handle for this PID."""
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if sys.platform != 'win32':
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OSError, OverflowError):
            pass
        return False

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER: PID absent
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
    finally:
        kernel.CloseHandle(handle)


class NativeSessionFault(RuntimeError):
    """The helper ended its session on a transport fault and proved a clean release.

    The pending frame is lost. The bridge is ready again: the next request
    starts a new native session, with no automatic resend of the lost one.
    """


class TemperatureGateBlocked(RuntimeError):
    """The pre-exposure temperature check refused a capture; nothing was started."""


class PersistentCaptureBridge:
    def __init__(self, runtime_dir=None, state_dir=None):
        self.state_dir = Path(state_dir or default_state_dir())
        # Freeze one reviewed release and exact local binding for this lifetime.
        # A later config edit cannot relabel frames from an already-open helper.
        self._release = select_release(self.state_dir, manifest())
        self.runtime_dir = Path(runtime_dir or self.state_dir/self._release.get('runtime_directory','runtime-v2'))
        self._lock = threading.Lock()
        self._process = None
        self._session_id = str(uuid.uuid4())
        self._sequence = 0
        self._request_ids = set()
        self._output = None
        self._closed = False
        self._fault = None
        self._claimed = False
        self._closing = False
        self._close_error = None
        self._session_faults = 0
        self._receipt_read_contentions = 0
        self._cache = CaptureCache(self.state_dir)
        self._log_protocol = self._release.get('log_protocol', 0)
        self._recipe_protocol = self._release.get('recipe_protocol', 0)
        self._binding_protocol = self._release.get('binding_protocol', 0)
        self._temperature_protocol = self._release.get('temperature_protocol', 0)
        self._long_exposure_protocol = self._release.get('long_exposure_protocol', 0)
        self._setpoint_protocol = self._release.get('setpoint_protocol', 0)
        self._setpoint_c = None
        self._temperature_receipt = None
        self._factory_default_c = None
        self._exposure_timer = None
        self._gain_proof = None
        self._controller_gain = DEFAULT_CONTROLLER_GAIN
        if type(self._binding_protocol) is not int or self._binding_protocol not in (0, 1):
            raise RuntimeError('Unsupported native binding protocol')
        self._exposure_ms = 100
        if type(self._recipe_protocol) is not int or self._recipe_protocol not in (0,1):
            raise RuntimeError('Unsupported native recipe protocol')
        if type(self._log_protocol) is not int or self._log_protocol not in (0, 1):
            raise RuntimeError('Unsupported native log protocol')
        if type(self._temperature_protocol) is not int or self._temperature_protocol not in (0, 1):
            raise RuntimeError('Unsupported native temperature protocol')
        if type(self._setpoint_protocol) is not int or self._setpoint_protocol not in (0, 1):
            raise RuntimeError('Unsupported native cooling setpoint protocol')
        if type(self._long_exposure_protocol) is not int or self._long_exposure_protocol not in (0, 1, 2):
            raise RuntimeError('Unsupported native long-exposure protocol')
        if self._long_exposure_protocol == 2:
            step = self._release.get('exposure_step_us')
            if self._recipe_protocol != 1 or type(step) is not int or step != 1:
                raise RuntimeError('Unsupported native microsecond exposure recipe')
            self._microsecond_recipe(100, 1)

    @property
    def is_ready(self):
        return not self._closed and self._fault is None

    @property
    def recipe_capabilities(self):
        if not self._recipe_protocol: return None
        if self._long_exposure_protocol == 2:
            return {'exposure_min_ms': self._release['exposure_min_us'] / 1000,
                    'exposure_max_ms': self._release['exposure_max_us'] / 1000,
                    'exposure_min_us': self._release['exposure_min_us'],
                    'exposure_max_us': self._release['exposure_max_us'],
                    'exposure_step_us': 1, 'exposure_step_ms': .001, 'exposure_decimals': 3,
                    'max_accumulations': 100, 'integer_exposure': False,
                    'long_exposure_protocol': 2, 'controller_gain_options': dict(CONTROLLER_GAIN_OPTIONS),
                    'controller_gain_default': DEFAULT_CONTROLLER_GAIN}
        return {'exposure_min_ms':10, 'exposure_max_ms':self._release['exposure_max_ms'],
                'exposure_step_ms': 1, 'exposure_decimals': 0,
                'max_accumulations':100, 'integer_exposure':True}

    def _microsecond_recipe(self, exposure_ms, accumulations):
        return microsecond_recipe(exposure_ms, accumulations,
                                  minimum_us=self._release['exposure_min_us'],
                                  maximum_us=self._release['exposure_max_us'])

    def _matches_exposure_receipt(self, receipt, exposure_ms):
        reported_ms = receipt.get('exposure_ms')
        if self._long_exposure_protocol != 2:
            return type(reported_ms) is int and reported_ms == exposure_ms
        exposure_us = exposure_microseconds(exposure_ms)
        return (type(reported_ms) in (int, float) and reported_ms == exposure_ms
                and type(receipt.get('exposure_us')) is int and receipt['exposure_us'] == exposure_us)

    @property
    def supports_temperature_readout(self):
        return self._temperature_protocol == 1

    @property
    def programs_temperature_setpoint(self):
        """True for releases that write the cooling target at every session start."""
        return self._setpoint_protocol == 1

    @property
    def temperature_setpoint_c(self):
        """Cooling target the current native session wrote to the controller, if any."""
        return self._setpoint_c

    @property
    def is_busy(self):
        return self._lock.locked() or bool(self._fault and self._process and self._process.poll() is None)

    @property
    def _claim(self): return self.state_dir/'active.json'

    def _check_claim(self):
        if not self._claimed or _read(self._claim).get('session_id') != self._session_id:
            raise RuntimeError('Native session ownership changed; no acquisition allowed')

    def require_scan_capacity(self, raw_frames):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError('Local WinUSB is busy; wait for the current operation before starting the scan.')
        try:
            self._cache.require_scan_capacity(
                raw_frames, session_id=self._session_id if self._claimed else None)
        finally:
            self._lock.release()

    def recover_closed_claim(self):
        """On explicit connection, archive a previous owner's proven clean claim."""
        if not self._claim.exists():
            return False
        try:
            claim_path = self._cache._safe(self._claim)
            claim = _read(claim_path)
            session_id = claim.get('session_id')
            host_pid = claim.get('host_pid')
            if (not isinstance(session_id, str) or str(uuid.UUID(session_id)) != session_id
                    or claim.get('state') != 'starting' or claim.get('automatic_retry') is not False
                    or not _process_exited(host_pid)):
                return False
            output = Path(claim['output'])
            if not output.is_absolute() or not self._cache._session_path(output).is_dir():
                return False
            process = _read(self._cache._safe(output/'process.json'))
            closed = _read(self._cache._safe(output/'native/closed.json'))
            if (process.get('session_id') != session_id or type(process.get('host_pid')) is not int
                    or process['host_pid'] != host_pid
                    or process.get('pid') == host_pid or not _process_exited(process.get('pid'))
                    or closed.get('session_id') != session_id or type(closed.get('protocol')) is not int
                    or closed['protocol'] != 1 or closed.get('cleanup_verified') is not True
                    or type(closed.get('error')) is not int or closed['error'] != 0
                    or type(closed.get('completed_frames')) is not int
                    or not 0 <= closed['completed_frames'] <= _NATIVE_MAX_SEQUENCE):
                return False
            # Other recovery attempts must validate the current claim after this
            # lock. Normal startup uses exclusive creation and cannot replace it.
            with self._cache._db() as db:
                db.execute('BEGIN IMMEDIATE')
                archive = self._cache._safe(self.state_dir/f'active-recovered-{session_id}.json')
                if archive.exists() or _read(self._cache._safe(claim_path)) != claim:
                    return False
                # Keep the original claim byte-for-byte. The session stays in its
                # original retention state, with all interrupted captures protected.
                claim_path.rename(archive)
        except (KeyError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError):
            return False
        return True

    def preflight(self):
        if self._closed or self._fault:
            raise RuntimeError('Local native session ended or failed; disconnect and reconnect explicitly')
        if self._process is not None:
            if self._process.poll() is not None:
                self._finish_close()
                raise RuntimeError('Local native session ended; disconnect and reconnect explicitly')
            self._check_claim()
        else:
            if self._claim.exists():
                raise RuntimeError(f'Native ownership unresolved: {self._claim}')
            verify_runtime(self.runtime_dir, pins=self._release['runtime_files'])
        device = (inspect_device(instance=self._release['device_instance'])
                  if self._binding_protocol else inspect_device())
        return {'runtime_verified': True, 'device': device}

    def _wait_receipt(self, path, timeout=30, *, cancellation=None):
        deadline = time.monotonic()+timeout
        read_error = None
        marker_published = False
        while True:
            if cancellation is not None:
                event, marker, cancelled_receipt = cancellation
                if not marker_published and event.is_set():
                    with marker.open('xb'):
                        pass
                    marker_published = True
                    deadline = min(deadline, time.monotonic() + 30)
            candidates = (cancelled_receipt, path) if marker_published else (path,)
            for candidate in candidates:
                if not candidate.exists():
                    continue
                try:
                    receipt = _read(candidate)
                    if cancellation is None:
                        return receipt
                    return receipt, candidate == cancelled_receipt
                except RuntimeError as exc:
                    # Rename sharing is handled by the reader. Other transient
                    # locks still wait for this receipt; never resend capture.
                    if not isinstance(exc.__cause__, PermissionError):
                        raise
                    self._receipt_read_contentions += 1
                    read_error = exc.__cause__
            if self._process.poll() is not None:
                raise RuntimeError(f'Native helper exited before readable {path.name}; inspect {self._output}') from read_error
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Native ownership unresolved (PID {self._process.pid}); helper retained. {self._output}') from read_error
            time.sleep(.005)

    def _start(self):
        if self._process is not None: return False
        log_limit = self._cache.policy.max_session_log_bytes
        if self._log_protocol and not 4096 <= log_limit <= 536870912:
            raise RuntimeError('Native log rotation threshold must be 4096 to 536870912 bytes')
        self._output = self.state_dir/'sessions'/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S-')+uuid.uuid4().hex[:8])
        native = self._output/'native'
        directory = verify_runtime(self.runtime_dir, pins=self._release['runtime_files'])
        for path in (directory, native.resolve()):
            if len(str(path)) > 155: raise RuntimeError('Persistent native path is too long')
            str(path).encode('mbcs' if sys.platform == 'win32' else 'ascii')
        self._output.mkdir(parents=True)
        with self._claim.open('x', encoding='utf-8') as stream:
            json.dump({'session_id': self._session_id, 'output': str(self._output),
                       'host_pid': os.getpid(), 'automatic_retry': False, 'state': 'starting'}, stream)
        self._claimed = True
        command = [str(directory/'persistent_ingaas.exe'), '--session', str(directory), str(native.resolve()), self._session_id]
        if self._recipe_protocol:
            if self._long_exposure_protocol == 2:
                command[1] = '--recipe-us-session'
                command.extend((str(log_limit), str(exposure_microseconds(self._exposure_ms)),
                                str(self._controller_gain)))
            else:
                command[1] = '--recipe-session'
                command.extend((str(log_limit), str(self._exposure_ms)))
        elif self._log_protocol:
            command.append(str(log_limit))
        launch_options = {}
        if self._binding_protocol:
            launch_options['env'] = dict(os.environ, **{INSTANCE_ENV: self._release['device_instance']})
        with (self._output/'stdout.txt').open('xb') as stdout, (self._output/'stderr.txt').open('xb') as stderr:
            self._process = subprocess.Popen(command, cwd=directory, stdin=subprocess.PIPE,
                stdout=stdout, stderr=stderr, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                **launch_options)
        _save(self._output/'process.json', {'pid': self._process.pid, 'command': command,
              'session_id': self._session_id, 'host_pid': os.getpid(),
              'started_utc': datetime.now(timezone.utc).isoformat(),
              'timeout_kill': False, 'automatic_retry': False})
        ready = self._wait_receipt(native/'ready.json')
        if (ready.get('protocol') != 1 or ready.get('session_id') != self._session_id
                or ready.get('initialized') is not True or not self._matches_exposure_receipt(ready, self._exposure_ms)):
            raise RuntimeError('Native session initialization evidence does not match')
        if self._recipe_protocol and (type(ready.get('recipe_protocol')) is not int
                or ready['recipe_protocol'] != self._recipe_protocol
                or ready.get('exposure_readback_verified') is not True):
            raise RuntimeError('Native exposure recipe handshake does not match')
        if self._long_exposure_protocol == 1:
            expected = {'long_exposure_protocol': 1, 'exposure_min_ms': 10,
                        'exposure_max_ms': self._release['exposure_max_ms'],
                        'exposure_readback_us': self._exposure_ms * 1000}
            if any(type(ready.get(key)) is not int or ready[key] != value for key, value in expected.items()):
                raise RuntimeError('Native long-exposure handshake does not match the installed release')
        if self._long_exposure_protocol == 2:
            expected = {'long_exposure_protocol': 2, **{key: self._release[key] for key in
                        ('exposure_min_us', 'exposure_max_us', 'exposure_step_us')}}
            if any(type(ready.get(key)) is not int or ready[key] != value for key, value in expected.items()):
                raise RuntimeError('Native microsecond handshake does not match the installed release')
            try:
                self._exposure_timer = microsecond_timing(ready, exposure_microseconds(self._exposure_ms))
                self._gain_proof = controller_gain_proof(ready, self._controller_gain)
            except ValueError as exc:
                raise RuntimeError(f'Native microsecond handshake invalid: {exc}') from exc
        if self._log_protocol and (type(ready.get('log_protocol')) is not int
                or ready['log_protocol'] != self._log_protocol
                or type(ready.get('rotation_bytes')) is not int or ready['rotation_bytes'] != log_limit):
            raise RuntimeError('Native log rotation handshake does not match')
        if self._binding_protocol and (type(ready.get('binding_protocol')) is not int
                or ready['binding_protocol'] != self._binding_protocol
                or ready.get('device_instance') != self._release['device_instance']):
            raise RuntimeError('Native device binding handshake does not match')
        if self.supports_temperature_readout and (type(ready.get('temperature_protocol')) is not int
                or ready['temperature_protocol'] != self._temperature_protocol):
            raise RuntimeError('Native temperature handshake does not match')
        self._setpoint_c = None
        if self._setpoint_protocol:
            # The controller offers no setpoint readback. The helper reports the one
            # fixed count it wrote, after checking the thermal mode on both sides.
            target = self._release.get('setpoint_c')
            if (type(ready.get('setpoint_protocol')) is not int or ready['setpoint_protocol'] != 1
                    or type(ready.get('setpoint_count')) is not int or type(target) is not float
                    or type(ready.get('setpoint_c')) is not float or ready['setpoint_c'] != target
                    or ready['setpoint_count'] != round((-25.0 - target) / 0.5)):
                raise RuntimeError('Native cooling setpoint handshake does not match')
            self._setpoint_c = target
        self._factory_default_c = None
        for name, expected in self._release['eeprom_files'].items():
            image = (native/name).read_bytes()
            if hashlib.sha256(image).hexdigest() != expected:
                raise RuntimeError('Native detector/controller identity changed')
            if name == 'eeprom.bin' and expected == TYPE10_CONTROLLER_EEPROM_SHA256:
                # Entry 0x2038 in this controller image stores the factory target as a signed ratio.
                tag, numerator, denominator = struct.unpack_from('>Hhh', image, 211)
                if tag == 0x2038 and denominator:
                    self._factory_default_c = numerator / denominator
        self._cache.begin_session(self._output, self._session_id, log_protocol=self._log_protocol)
        return True

    def _request_close(self):
        if self._process and not self._closing:
            self._closing = True
            try:
                if self._process.poll() is None:
                    self._process.stdin.write(b'Q\n'); self._process.stdin.flush()
            except (OSError, ValueError):
                pass  # EOF still requests orderly close; process/receipt decides ownership.
            finally:
                try: self._process.stdin.close()
                except OSError: pass

    def _finish_close(self, *, expected_error=None):
        failed = bool(self._fault)
        if self._process is not None:
            try: self._process.wait(timeout=30)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f'Native ownership retained (PID {self._process.pid}); no force kill. {self._output}') from exc
            try: closed = _read(self._output/'native/closed.json')
            except RuntimeError as exc:
                raise RuntimeError('Native cleanup proof missing; ownership retained') from exc
            if (type(closed.get('protocol')) is not int or closed['protocol'] != 1
                    or closed.get('session_id') != self._session_id or closed.get('cleanup_verified') is not True
                    or type(closed.get('error')) is not int or closed['error'] < 0
                    or type(closed.get('completed_frames')) is not int
                    or not 0 <= closed['completed_frames'] <= self._sequence
                    or self._process.returncode != (1 if closed['error'] else 0)):
                raise RuntimeError('Native cleanup proof invalid; ownership retained')
            if expected_error is not None and closed['error'] != expected_error:
                raise RuntimeError('Native terminal state does not match cancellation evidence; ownership retained')
            failed = failed or bool(closed['error'])
            self._close_error = closed['error']
            if closed['error'] and expected_error is None and not self._fault:
                self._fault = f"Native session closed with error {closed['error']}; reconnect explicitly"
            self._discard_temperature_receipt()
            try:
                self._cache.finish_session(self._session_id, failed=failed)
                self._cache.cleanup(self._session_id)
            except Exception as exc:
                # Cache housekeeping cannot invalidate verified native cleanup.
                logging.getLogger(__name__).warning('Native session closed; cache retained: %s', exc)
        if self._claimed:
            self._check_claim(); self._claim.unlink(); self._claimed = False
        self._closed = True

    def _renew_session(self):
        self._process = None
        self._session_id = str(uuid.uuid4())
        self._sequence = 0
        self._output = None
        self._closing = self._closed = False
        self._receipt_read_contentions = 0
        self._exposure_timer = None
        self._gain_proof = None

    def _change_recipe(self, exposure_ms, controller_gain):
        if (exposure_ms, controller_gain) == (self._exposure_ms, self._controller_gain): return
        if self._closed or self._fault:
            raise RuntimeError('Disconnect and reconnect explicitly after native session failure')
        if self._process is not None:
            # Keep this exact owner until old cleanup is proven. This is a user
            # recipe change, never recovery/retry of a failed capture.
            self._request_close()
            self._finish_close()
            if self._fault:
                raise RuntimeError(self._fault)
            self._renew_session()
        self._exposure_ms = exposure_ms
        self._controller_gain = controller_gain

    def _discard_temperature_receipt(self):
        if self._temperature_receipt is None:
            return True
        try:
            self._temperature_receipt.unlink(missing_ok=True)
        except OSError:
            return False
        self._temperature_receipt = None
        return True

    def _log_temperature(self, receipt):
        """Keep every validated readback with its raw status words for later diagnosis.

        One file per UTC day beside the sessions, newest 30 kept. Session
        folders stay untouched so their retention sweep still recognises them.
        """
        try:
            now = datetime.now(timezone.utc)
            folder = self.state_dir/'temperature-log'
            path = folder/f'{now:%Y%m%d}.jsonl'
            if not path.exists():
                folder.mkdir(exist_ok=True)
                for stale in sorted(folder.glob('????????.jsonl'))[:-29]:
                    stale.unlink(missing_ok=True)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'time_utc': now.isoformat(), **receipt}) + '\n')
        except OSError:
            pass  # The log is diagnostic; a full disk must not fault the detector session.

    def _validated_temperature_receipt(self, receipt, request_id):
        def word(value):
            return type(value) is int and 0 <= value <= 0xffff

        state = receipt.get('state')
        before, after = receipt.get('status_before'), receipt.get('status_after')
        estimate = receipt.get('temperature_c')
        raw = receipt.get('raw_words', [] if state == 'locked' else None)
        if (type(receipt.get('temperature_protocol')) is not int
                or receipt['temperature_protocol'] != self._temperature_protocol
                or receipt.get('session_id') != self._session_id or receipt.get('request_id') != request_id
                or not word(before) or not (before & 4)
                or (after is not None and (not word(after) or not (after & 4)))
                or 'temperature_c' not in receipt or not isinstance(raw, list) or not all(word(v) for v in raw)):
            raise RuntimeError('Native temperature receipt is invalid or belongs to another request')
        if state == 'locked':
            initially_locked = not (before & 1) and not raw and (after is None or not (after & 1))
            finally_locked = before & 1 and after is not None and not (after & 1) and len(raw) == 11
            if estimate is None and (initially_locked or finally_locked):
                return receipt
            # A build that programs the target also samples the ADC behind a locked
            # first status, with the same conversion as an unlocked reading.
            if (self._setpoint_protocol and not (before & 1) and after is not None and len(raw) == 11
                    and type(estimate) in (int, float)
                    and estimate == floor((-25 - sum(v & 0xff for v in raw[1:]) / 20) * 2 + .5) / 2):
                return receipt
        elif len(raw) == 11 and before & 1 and after is not None and after & 1:
            # Mode 1 uses 0.5 °C per ADC count. Round to half degrees
            # with ties upward, discarding the first (priming) read.
            value = -25 - sum(v & 0xff for v in raw[1:]) / 20
            rounded = floor(value * 2 + .5) / 2
            endpoint = rounded <= -152 or rounded >= -25
            if state == 'range_endpoint' and endpoint and estimate is None:
                return {**receipt, 'temperature_range_limit_c': -25.0 if rounded >= -25 else -152.0}
            if state == 'unlocked' and not endpoint and type(estimate) in (int, float) and estimate == rounded:
                return receipt
        raise RuntimeError('Native temperature receipt has inconsistent detector evidence')

    def read_temperature(self, *, start_session=False, controller_gain=None):
        """Poll the idle owner, or initialize one at the supplied gain when cold."""
        if not self.supports_temperature_readout:
            if start_session:
                raise RuntimeError('The installed runtime does not support controller temperature readback')
            return None
        if not self._lock.acquire(blocking=False):
            if start_session:
                raise RuntimeError('Local WinUSB is busy')
            return None
        try:
            if not self.is_ready or self._closing:
                if start_session:
                    raise RuntimeError('Local native session failed or is closing')
                return None
            if not self._discard_temperature_receipt():
                if start_session:
                    raise RuntimeError('Previous native temperature receipt could not be removed')
                return None
            if self._process is None:
                if not start_session:
                    return None
                self.preflight()
                if self._long_exposure_protocol == 2 and controller_gain is not None:
                    self._controller_gain = validate_controller_gain(controller_gain)
                try:
                    self._start()
                except Exception as exc:
                    if self._claimed:
                        self._fault = str(exc)
                        self._request_close()
                    raise
            return self._temperature_transaction()
        finally:
            self._lock.release()

    def _temperature_transaction(self):
        """One readback on the open idle session. The caller holds the bridge lock."""
        self._check_claim()
        request_id = str(uuid.uuid4())
        path = self._output / 'native' / f'temperature-{request_id}.json'
        if path.exists() or self._process.poll() is not None:
            raise RuntimeError('Native temperature request cannot use the current session')
        self._temperature_receipt = path
        try:
            self._process.stdin.write(f'T {request_id}\n'.encode('ascii'))
            self._process.stdin.flush()
            receipt = self._wait_receipt(path)
            self._check_claim()
            if self._process.poll() is not None:
                raise RuntimeError('Native session ended during temperature read')
            receipt = self._validated_temperature_receipt(receipt, request_id)
        except Exception as exc:
            # An unproven dispatched transaction cannot share the next capture.
            self._fault = str(exc)
            self._request_close()
            raise
        finally:
            if path.exists():
                self._discard_temperature_receipt()
        if self._setpoint_c is not None:
            receipt = {**receipt, 'temperature_setpoint_c': self._setpoint_c}
        self._log_temperature(receipt)
        if receipt['state'] == 'locked' and self._factory_default_c is not None:
            return {**receipt, 'factory_default_c': self._factory_default_c}
        return receipt

    def capture(self, cancelled, *, request_id=None, context=None, exposure_ms=100, controller_gain=None,
                temperature_check=None):
        """Acquire one frame.

        temperature_check, when given, receives a fresh controller readback from
        this same session before the exposure is requested. It raises
        TemperatureGateBlocked to refuse the exposure; the idle session stays usable.
        """
        if self._long_exposure_protocol == 2:
            exposure_us, _ = self._microsecond_recipe(exposure_ms, 1)
            exposure_ms = exposure_us / 1000
            controller_gain = validate_controller_gain(DEFAULT_CONTROLLER_GAIN if controller_gain is None else controller_gain)
        else:
            if controller_gain is not None:
                raise ValueError('This installed helper does not support configurable controller gain')
            exposure_ms, _ = recipe(exposure_ms, 1, maximum_ms=self._release.get('exposure_max_ms',100))
            exposure_us = None
            controller_gain = DEFAULT_CONTROLLER_GAIN
        if not self._recipe_protocol and exposure_ms != 100:
            raise ValueError('This installed helper supports only 100 ms')
        if not self._lock.acquire(blocking=False): raise RuntimeError('Local WinUSB is busy')
        started = time.perf_counter()
        timing = {}

        def check_cancelled(phase):
            if cancelled.is_set():
                if exposure_us is not None:
                    raise NativeCaptureCancelled(phase)
                raise RuntimeError(f'Local acquisition cancelled {phase}')

        awaiting_frame = False
        try:
            self.preflight()
            timing['preflight'] = time.perf_counter()-started
            check_cancelled('before start')
            phase = time.perf_counter()
            self._change_recipe(exposure_ms, controller_gain)
            timing['recipe_change_close'] = time.perf_counter()-phase
            phase = time.perf_counter()
            try:
                self._cache.before_capture(self._session_id if self._claimed else None, defer_cleanup=True)
            except CacheCapacityError:
                raise
            except Exception as exc:
                raise CacheCapacityError(f'Capture cache could not be checked; no new frame started: {exc}') from exc
            timing['cache_cleanup_gate'] = time.perf_counter()-phase
            check_cancelled('before initialization')
            request_id = str(uuid.UUID(request_id)) if request_id is not None else str(uuid.uuid4())
            if request_id in self._request_ids: raise RuntimeError('Capture request ID already used')
            context = json.loads(json.dumps(context or {}, allow_nan=False))
            self._request_ids.add(request_id)
            phase = time.perf_counter()
            cold = self._start()
            timing['initialization'] = time.perf_counter()-phase
            check_cancelled('during initialization')
            temperature = None
            if temperature_check is not None:
                phase = time.perf_counter()
                if not self.supports_temperature_readout:
                    raise TemperatureGateBlocked('The installed runtime cannot read the controller temperature')
                if not self._discard_temperature_receipt():
                    raise RuntimeError('Previous native temperature receipt could not be removed')
                temperature = self._temperature_transaction()
                temperature_check(temperature)
                timing['temperature_gate'] = time.perf_counter()-phase
                check_cancelled('after temperature check')
            self._sequence += 1
            requested = time.perf_counter()
            request = {'session_id': self._session_id, 'request_id': request_id,
                       'sequence': self._sequence, 'context': context, 'exposure_ms': exposure_ms,
                       'requested_utc': datetime.now(timezone.utc).isoformat()}
            if exposure_us is not None:
                request.update(long_exposure_protocol=2, exposure_us=exposure_us, controller_gain=controller_gain)
            _save(self._output/f'request-{self._sequence:06d}.json', request)
            self._process.stdin.write(f'C {self._sequence} {request_id}\n'.encode('ascii'))
            self._process.stdin.flush()
            timing['request_publication'] = time.perf_counter()-requested
            frame = self._output/'native'/f'frame-{self._sequence:06d}'
            phase = time.perf_counter()
            awaiting_frame = True
            if exposure_us is None:
                proof = self._wait_receipt(frame/'frame.json', timeout=30 + exposure_ms / 1000.)
            else:
                actual_s = self._exposure_timer['exposure_timer_ticks_100ns'] / 10_000_000
                marker = frame.parent/f'cancel-{request_id}.request'
                proof, stopped = self._wait_receipt(
                    frame/'frame.json', timeout=30 + max(actual_s, exposure_us / 1_000_000),
                    cancellation=(cancelled, marker, frame/'cancelled.json'))
                if stopped:
                    self._check_claim()
                    flags = ('drained', 'stop_write_completed', 'stop_reply_valid',
                             'request_worker_joined', 'delivery_worker_joined')
                    if (type(proof.get('long_exposure_protocol')) is not int or proof['long_exposure_protocol'] != 2
                            or proof.get('session_id') != self._session_id or proof.get('request_id') != request_id
                            or type(proof.get('sequence')) is not int or proof['sequence'] != self._sequence
                            or type(proof.get('error')) is not int or proof['error'] != _NATIVE_CANCELLED
                            or any(proof.get(flag) is not True for flag in flags)):
                        raise RuntimeError('Native cancellation proof has wrong request identity or STOP/drain status')
                    raise NativeCaptureCancelled('after native STOP and drain', close_error=_NATIVE_CANCELLED)
            awaiting_frame = False
            timing['receipt_wait'] = time.perf_counter()-phase
            phase = time.perf_counter()
            self._check_claim()
            expected = {'protocol': 1, 'sequence': self._sequence,
                        'native_frame_count': 1, 'bytes': 1024, 'data_reads': 1, 'copies': 1,
                        'matched_results': 1, 'error': 0}
            if (any(type(proof.get(k)) is not int or proof[k] != v for k,v in expected.items())
                    or not self._matches_exposure_receipt(proof, exposure_ms)):
                raise RuntimeError('Native frame receipt has wrong sequence, length or error state')
            if proof.get('session_id') != self._session_id or proof.get('request_id') != request_id:
                raise RuntimeError('Native frame belongs to a different request/session')
            if self._recipe_protocol and (type(proof.get('recipe_protocol')) is not int
                    or proof['recipe_protocol'] != self._recipe_protocol
                    or proof.get('exposure_readback_verified') is not True):
                raise RuntimeError('Native frame exposure recipe proof does not match')
            if self._long_exposure_protocol == 1:
                elapsed = proof.get('start_to_publication_ms')
                if (type(proof.get('long_exposure_protocol')) is not int or proof['long_exposure_protocol'] != 1
                        or type(proof.get('exposure_readback_us')) is not int or proof['exposure_readback_us'] != exposure_ms * 1000
                        or type(elapsed) not in (int, float) or not isfinite(elapsed) or elapsed < 0
                        or (exposure_ms > 1000 and elapsed + 20 < exposure_ms)):
                    raise RuntimeError('Native long-exposure frame has invalid timing or exposure readback')
            if self._long_exposure_protocol == 2:
                elapsed = proof.get('start_to_publication_ms')
                try:
                    native_timing = microsecond_timing(proof, exposure_us)
                    native_gain = controller_gain_proof(proof, controller_gain)
                except ValueError as exc:
                    raise RuntimeError(f'Native microsecond frame has invalid exposure readback: {exc}') from exc
                if (native_timing != self._exposure_timer or native_gain != self._gain_proof
                        or type(elapsed) not in (int, float) or not isfinite(elapsed) or elapsed < 0
                        or (actual_s > 1 and elapsed + 20 < actual_s * 1000)):
                    raise RuntimeError('Native microsecond frame has invalid timing or exposure readback')
            if self._log_protocol and (type(proof.get('log_segment')) is not int
                    or not 0 <= proof['log_segment'] <= 999999):
                raise RuntimeError('Native frame log segment is missing or invalid')
            if any(proof.get(k) is not True for k in ('drained', 'request_worker_joined',
                    'delivery_worker_joined', 'stop_reply_valid', 'stop_write_completed', 'transport_equal')):
                raise RuntimeError('Native frame cleanup or transport proof failed')
            payload = (frame/'frame-1024.bin').read_bytes()
            if len(payload) != 1024 or payload != (frame/'data82-transport.bin').read_bytes():
                raise RuntimeError('Native frame payload is incomplete or differs from transport')
            if exposure_us is None and cancelled.is_set():
                raise RuntimeError('Local acquisition cancelled; frame discarded')
            check_cancelled('after capture; frame discarded')
            metadata = {'acquisition_backend': 'winusb_local', 'connection_mode': 'persistent',
                'exposure_ms': float(exposure_ms),
                'recipe_verification': 'native_setter_and_readback' if self._recipe_protocol else 'fixed_reviewed_native_recipe',
                'frame_cleanup_verified': True, 'session_cleanup_verified': False,
                'hardware_frame_freshness_verified': False, 'temperature_verified': False,
                'request_id': request_id, 'bridge_session_id': self._session_id,
                'request_sequence': self._sequence, 'request_context': context,
                'process_pid': self._process.pid, 'evidence_directory': str(frame.resolve()),
                'session_receipt_read_contentions': self._receipt_read_contentions,
                'session_evidence_directory': str((self._output/'native').resolve()),
                'payload_sha256': hashlib.sha256(payload).hexdigest(),
                'zero_count': struct.unpack('<512H', payload).count(0),
                'helper_sha256': self._release['runtime_files']['persistent_ingaas.exe'],
                'device_instance': self._release['device_instance'], 'cold_start': cold,
                'bridge_timing_s': {'total': time.perf_counter()-started,
                                    'request_to_frame': time.perf_counter()-requested},
                'native_receipt': proof}
            if temperature is not None:
                metadata['temperature_readback'] = temperature
            if exposure_us is not None:
                metadata.update(long_exposure_protocol=2, exposure_us=exposure_us, **native_timing, **native_gain)
                metadata['exposure_programmed_ms'] = native_timing['exposure_timer_ticks_100ns'] / 10_000
            timing['evidence_validation'] = time.perf_counter()-phase
            phase = time.perf_counter()
            _save(self._output/f'validated-frame-{self._sequence:06d}.json', metadata)
            timing['validation_record'] = time.perf_counter()-phase
            phase = time.perf_counter()
            self._cache.record_frame(metadata, cleanup=True)
            timing['cache_record'] = time.perf_counter()-phase
            timing['request_to_frame'] = metadata['bridge_timing_s']['request_to_frame']
            timing['total'] = time.perf_counter()-started
            # Total includes cache registration, excludes this final timing flush.
            metadata['bridge_timing_s'] = timing
            _save(self._output/f'validated-frame-{self._sequence:06d}.json', metadata)
            self._cache._measure(self._output/f'validated-frame-{self._sequence:06d}.json')
            self._session_faults = 0
            return metadata, payload
        except (CacheCapacityError, TemperatureGateBlocked):
            # Capacity backpressure and a refused temperature both happen before
            # C/START; the existing helper remains idle and can be closed normally
            # or used once space clears or the detector is cold.
            raise
        except NativeCaptureCancelled as exc:
            self._request_close()
            try:
                self._finish_close(expected_error=exc.close_error)
            except (RuntimeError, OSError) as cleanup:
                self._fault = str(cleanup)
                raise RuntimeError(f'{exc}; cleanup/ownership unresolved: {cleanup}') from exc
            self._renew_session()
            raise
        except Exception as exc:
            delivered = self._sequence - 1
            self._fault = str(exc)
            self._close_error = None
            self._request_close()
            try: self._finish_close()
            except (RuntimeError, OSError) as cleanup:
                raise RuntimeError(f'{exc}; cleanup/ownership unresolved: {cleanup}') from exc
            # A session that stopped itself on a transport error while a frame was
            # pending, with its release proven, is a lost frame and no more. Evidence
            # that does not add up, an unproven release, or a run of such faults with
            # nothing delivered in between stays latched until reconnection.
            if (awaiting_frame and not self._claimed
                    and type(self._close_error) is int and self._close_error > 0
                    and self._close_error != _NATIVE_CANCELLED):
                self._session_faults += 1
                if self._session_faults <= MAX_CONSECUTIVE_SESSION_FAULTS:
                    code = self._close_error
                    self._renew_session()
                    self._fault = None
                    raise NativeSessionFault(
                        f'Native session stopped with transport error {code} after {delivered} frame(s); '
                        'this frame was lost and the detector was released cleanly. '
                        'The next acquisition starts a new session.') from exc
            raise
        finally: self._lock.release()

    def close(self):
        if not self._lock.acquire(blocking=False): raise RuntimeError('Native acquisition is still busy')
        try:
            if self._closed and not self._claimed: return
            self._request_close(); self._finish_close()
        except Exception as exc:
            self._fault = str(exc)
            raise
        finally: self._lock.release()
