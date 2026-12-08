"""Local InGaAs acquisition using the existing LightField optics."""
import copy
from datetime import datetime, timezone
import hashlib
import logging
import math
import threading
import time
import uuid
from contextlib import contextmanager

import numpy as np

from app.devices.lightfield_optics import (
    LIGHTFIELD_CENTER_TOLERANCE_NM, ensure_output_route, read_optics,
)
from app.devices.winusb_persistent import (
    NativeSessionFault, PersistentCaptureBridge, TemperatureGateBlocked,
)
from app.devices.winusb_recipe import (
    DEFAULT_CONTROLLER_GAIN, microsecond_recipe, recipe, saved_members, validate_controller_gain,
)
from app.wavelength_calibration import local_calibration_context_matches
from utils.config import ATTO1000_STATION_ID, cfg

log = logging.getLogger(__name__)

LOCAL_TEMPERATURE_NOTICE = 'Local WinUSB experimental capture: temperature unverified; cooling is not controlled.'
LOCAL_TEMPERATURE_GATE_NOTICE = ('Local WinUSB programs the cooling target at session start and '
                                 'requires the detector at that target before each exposure.')
LOCAL_TEMPERATURE_MONITOR_NOTICE = ('Local WinUSB programs the cooling target at session start; temperature '
                                    'is recorded with each frame but not enforced (monitor_only).')
TEMPERATURE_POLICIES = ('locked_at_setpoint', 'monitor_only')
# A lock is relative to whatever target the controller holds, so also require the
# sampled value to sit at the programmed one. The scale resolves 0.5 C.
TEMPERATURE_LOCK_TOLERANCE_C = 2.0
# One readback covers consecutive exposures of the same native session for this long.
TEMPERATURE_GATE_REUSE_S = 20.0
# Pauses before repeating an acquisition whose frame a self-stopped native session lost.
# The bridge absorbs the same number of consecutive faults before it latches.
SESSION_FAULT_BACKOFF_S = (1.0, 5.0, 15.0)


_temperature_alert_sink = None


def set_temperature_alert_sink(sink):
    """Route detector-warming notices to sink(title, message, key); None disables them."""
    global _temperature_alert_sink
    _temperature_alert_sink = sink


class LocalWinUSBScanCancelled(RuntimeError):
    """A local scan was stopped before its pending frame could be published."""


class _CaptureCancellation:
    def __init__(self, abort, stop):
        self.abort = abort
        self.stop = stop

    def is_set(self):
        return self.abort.is_set() or (self.stop is not None and self.stop.is_set())


class LocalWinUSBSetup:
    def __init__(self, lightfield, *, output_route='side', pixel_pitch_um=50.0, bridge=None):
        if output_route not in {'side', 'front', 'fixed_side', 'fixed_front'}:
            raise ValueError('Choose a valid InGaAs output route')
        self.lightfield = lightfield
        self.output_route = output_route
        self.optical_profile = cfg.lf6.effective_optical_profile
        self.bridge = bridge or PersistentCaptureBridge()
        recover_closed_claim = getattr(self.bridge, 'recover_closed_claim', None)
        if callable(recover_closed_claim):
            recover_closed_claim()
        device = (self.bridge.preflight() or {}).get('device', {})
        self._device_instance = str(device.get('instance') or '').strip().upper()
        self._closed = False
        self._busy = threading.Event()
        self._operation = threading.Lock()
        self._abort = threading.Event()
        self._prepared = False
        self._scan_preparation = None
        self._preview_preparation = None
        self._scan_gain_event = None
        self._scan_gain = None
        self._requested_center_nm = None
        self._last_frame = {}
        self._settings = {'exposure_ms': 100.0, 'accumulations': 1, 'sequential_frames': 1,
                          'timing_mode': 1, 'detector_width': 512, 'detector_height': 1,
                          'output_width': 512, 'output_height': 1, 'roi_enabled': False,
                          'verification': 'fixed_reviewed_native_recipe'}
        self._identity = {'backend': 'winspec_ingaas', 'acquisition_backend': 'winusb_local',
                          'camera_role': 'ingaas', 'camera_model': 'ST133 / OMA V 512 (experimental)',
                          'axis_unit': 'pixel', 'calibration_status': 'uncalibrated',
                          'supports_wavelength_calibration': bool(self._device_instance),
                          'device_instance': self._device_instance,
                          'detector_width': 512, 'detector_height': 1, 'pixel_pitch_um': float(pixel_pitch_um),
                          'pixel_pitch_verified': False, 'spectrograph_control': 'lightfield',
                          'required_output_port': output_route, 'supports_scans': True,
                          'fixed_exposure_ms': 100.0, 'fixed_accumulations': 1,
                          'connection_warnings': [LOCAL_TEMPERATURE_NOTICE,
                              '100 ms per frame; free-running acquisition is unavailable.']}
        self.last_calibration_context = None
        self._recipe_capabilities = getattr(self.bridge, 'recipe_capabilities', None)
        if self._recipe_capabilities:
            self._identity.pop('fixed_exposure_ms', None)
            self._identity.pop('fixed_accumulations', None)
            self._identity.update(self._recipe_capabilities)
            if self._recipe_capabilities.get('long_exposure_protocol') == 2:
                self._identity['controller_gain'] = getattr(
                    cfg.lf6, 'local_winusb_controller_gain', DEFAULT_CONTROLLER_GAIN)
            self._identity['connection_warnings'] = [LOCAL_TEMPERATURE_NOTICE,
                'Software accumulation; free-running acquisition is unavailable.']
        if getattr(self.bridge, 'supports_temperature_readout', False):
            self._identity['supports_temperature_readout'] = True
        self._temperature_gate = None
        self._temperature_policy = None
        # Operator's manual, session-only permission for warm Spectrum acquisitions.
        self._temperature_override = False
        self._temperature_alert = {'cold_seen': False, 'warm_streak': 0, 'alerted': False}
        if (self._identity.get('supports_temperature_readout')
                and getattr(self.bridge, 'programs_temperature_setpoint', False) is True):
            policy = getattr(cfg.lf6, 'local_winusb_temperature_policy', TEMPERATURE_POLICIES[0])
            if policy not in TEMPERATURE_POLICIES:
                raise ValueError(f'Unknown local temperature policy: {policy!r}')
            self._temperature_policy = policy
            self._identity['temperature_policy'] = policy
            warnings = self._identity.get('connection_warnings')
            if warnings and LOCAL_TEMPERATURE_NOTICE in warnings:
                warnings[warnings.index(LOCAL_TEMPERATURE_NOTICE)] = (
                    LOCAL_TEMPERATURE_GATE_NOTICE if policy == 'locked_at_setpoint'
                    else LOCAL_TEMPERATURE_MONITOR_NOTICE)
        if self._device_instance:
            self._identity['connection_warnings'].append(
                'A matching wavelength calibration enables nanometer output; otherwise data uses detector pixels.')

    @property
    def identity(self): return copy.deepcopy(self._identity)
    @property
    def is_ready(self): return not self._closed and bool(self.lightfield.is_ready) and getattr(self.bridge, 'is_ready', True)
    @property
    def is_busy(self): return self._busy.is_set() or self.bridge.is_busy or bool(self.lightfield.is_busy)
    @property
    def readiness_snapshot(self): return {'ready': self.is_ready, 'busy': self.is_busy}

    def require_scan_capacity(self, raw_frames):
        self.bridge.require_scan_capacity(raw_frames)

    def get_saved_experiments(self): return []
    def invalidate_wavelengths(self): pass
    def _calibration_context(self, optics):
        if not self._device_instance:
            return None
        try:
            if any(key in optics.get('readback_errors', {}) for key in ('grating', 'wavelength_nm', 'output_port')):
                return None
            spectrometers = [{'type': str(device.Type), 'model': str(device.Model), 'serial': str(device.SerialNumber)}
                             for device in self.lightfield.experiment.ExperimentDevices
                             if 'spectrom' in str(device.Type).lower()]
            if not spectrometers or any(item['serial'] in ('', 'None') for item in spectrometers):
                return None
            return {'profile': self.optical_profile, 'grating': str(optics['grating']),
                    'center_nm': float(optics['wavelength_nm']),
                    'output_port': optics.get('output_port') or self.output_route,
                    'spectrometer': spectrometers,
                    'detector': {'acquisition_backend': 'winusb_local', 'device_instance': self._device_instance,
                                 'model': self._identity['camera_model']},
                    'geometry': [512, 1]}
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
    def calibration_wavelengths(self, force=False): return np.arange(1, 513, dtype=float)
    get_wavelength_calibration = calibration_wavelengths

    def set_center_wavelength_when_ready(self, center_nm, **kwargs):
        return self.lightfield.set_center_wavelength_when_ready(
            float(center_nm), update_acquisition_recipe=False, **kwargs)

    @contextmanager
    def _reserve_operation(self):
        if not self._operation.acquire(blocking=False):
            raise RuntimeError('Local InGaAs/LightField is not ready or is busy')
        try:
            if not self.is_ready or self.is_busy:
                raise RuntimeError('Local InGaAs/LightField is not ready or is busy')
            self._busy.set()
            yield
        finally:
            self._busy.clear()
            self._operation.release()

    def configure_for_acquisition(self, *, center_nm, exposure_ms, frames, timeout_s=15.0, controller_gain=None):
        with self._reserve_operation():
            return self._configure(center_nm, exposure_ms, frames, timeout_s, controller_gain=controller_gain)

    def configure_for_scan(self, *, center_nm, exposure_ms, frames, timeout_s=15.0, stop_event=None, scan_owner=None,
                           controller_gain=None):
        with self._reserve_operation():
            return self._configure(center_nm, exposure_ms, frames, timeout_s, scan=True,
                                   stop_event=stop_event, scan_owner=scan_owner, controller_gain=controller_gain)

    def _configure(self, center_nm, exposure_ms, frames, timeout_s, *, scan=False, stop_event=None,
                   scan_owner=None, controller_gain=None):
        self._prepared = False
        self._scan_preparation = None
        self._preview_preparation = None
        microsecond_settings = {}
        if (self._recipe_capabilities or {}).get('long_exposure_protocol') == 2:
            if scan and stop_event is not None and stop_event is self._scan_gain_event:
                gain = self._scan_gain
                if controller_gain is not None and validate_controller_gain(controller_gain) != gain:
                    raise ValueError('Local WinUSB controller gain is frozen for the active scan')
            else:
                gain = validate_controller_gain(controller_gain if controller_gain is not None else
                    getattr(cfg.lf6, 'local_winusb_controller_gain', DEFAULT_CONTROLLER_GAIN))
                if scan and stop_event is not None:
                    self._scan_gain_event, self._scan_gain = stop_event, gain
            exposure_us, frames = microsecond_recipe(
                exposure_ms, frames, minimum_us=self._recipe_capabilities['exposure_min_us'],
                maximum_us=self._recipe_capabilities['exposure_max_us'])
            exposure_ms = exposure_us / 1000
            microsecond_settings = {'long_exposure_protocol': 2, 'exposure_us': exposure_us, 'controller_gain': gain}
        elif controller_gain is not None:
            raise ValueError('This installed helper does not support configurable controller gain')
        elif self._recipe_capabilities:
            exposure_ms, frames = recipe(exposure_ms, frames, maximum_ms=self._recipe_capabilities['exposure_max_ms'])
        elif (isinstance(exposure_ms, bool) or not math.isfinite(float(exposure_ms))
                or float(exposure_ms) != 100.0 or isinstance(frames, bool) or frames != 1):
            raise ValueError('Local WinUSB supports only 100 ms and one frame in this release')
        if not math.isfinite(float(center_nm)) or float(center_nm) < 0:
            raise ValueError('Center wavelength must be finite and nonnegative')
        if not math.isfinite(float(timeout_s)) or timeout_s <= 0:
            raise ValueError('Optics timeout must be finite and positive')
        self._abort.clear()
        cancelled = _CaptureCancellation(self._abort, stop_event)
        deadline = time.monotonic() + timeout_s
        def remaining():
            if cancelled.is_set():
                error = LocalWinUSBScanCancelled if scan else RuntimeError
                raise error('Local acquisition cancelled')
            duration = deadline-time.monotonic()
            if duration <= 0: raise TimeoutError('Local InGaAs optical preparation timed out')
            return duration
        remaining()
        self.bridge.preflight()
        route_options = {'apply': False} if scan and cfg.lf6.station_id == ATTO1000_STATION_ID else {}
        optics = ensure_output_route(self.lightfield, self.output_route, timeout_s=remaining(), **route_options)
        self.set_center_wavelength_when_ready(center_nm, timeout_s=remaining())
        if scan:
            optics = ensure_output_route(self.lightfield, self.output_route, apply=False)
            scan_optics = self._scan_context(optics, center_nm)
        remaining()
        self._requested_center_nm = float(center_nm)
        self._settings.update(exposure_ms=float(exposure_ms), accumulations=int(frames), **microsecond_settings,
                              verification='bounded_native_recipe' if self._recipe_capabilities else 'fixed_reviewed_native_recipe')
        if microsecond_settings:
            self._identity['controller_gain'] = microsecond_settings['controller_gain']
        if scan:
            self._scan_preparation = (scan_owner, scan_optics)
        else:
            self._prepared = True
        result = {'center_nm': float(center_nm), 'exposure_ms': float(exposure_ms), 'frames': int(frames),
                'axis_unit': 'pixel', 'calibration_status': 'uncalibrated',
                'winspec': dict(self._settings), 'optics': optics, **microsecond_settings}
        if scan:
            result['calibration_context'] = self._calibration_context(optics)
        return result

    def acquire(self):
        with self._reserve_operation():
            if not self._prepared or self._abort.is_set():
                raise RuntimeError('Apply acquisition settings before each local capture')
            return self._acquire(manual=True)

    def acquire_preview_frame(self, stop_event):
        """Repeat independently verified frames without issuing optical writes."""
        if stop_event is None:
            raise ValueError('Local WinUSB preview requires a dedicated Stop event')
        with self._reserve_operation():
            if self._abort.is_set() or stop_event.is_set():
                self._prepared = False
                self._preview_preparation = None
                raise LocalWinUSBScanCancelled('Local acquisition cancelled')
            try:
                preparation = self._preview_preparation
                if preparation is None or preparation[0] is not stop_event:
                    if not self._prepared:
                        raise RuntimeError('Apply acquisition settings before starting local preview')
                    optics = ensure_output_route(self.lightfield, self.output_route, apply=False)
                    preparation = (stop_event, self._scan_context(optics, self._requested_center_nm))
                    self._preview_preparation = preparation
                return self._acquire(scan_optics=preparation[1], stop_event=stop_event, manual=True)
            except Exception:
                self._prepared = False
                self._preview_preparation = None
                raise

    def acquire_scan_point(self, stop_event=None, *, scan_owner=None):
        with self._reserve_operation():
            preparation = self._scan_preparation
            if self._abort.is_set() or (stop_event is not None and stop_event.is_set()):
                if preparation is not None and preparation[0] is scan_owner:
                    self._scan_preparation = None
                raise LocalWinUSBScanCancelled('Local acquisition cancelled')
            if preparation is None or preparation[0] is not scan_owner:
                raise RuntimeError('Prepare local WinUSB scan settings before acquisition')
            return self._acquire(scan_optics=preparation[1], stop_event=stop_event)

    @staticmethod
    def _scan_context(optics, center_nm):
        grating = optics.get('grating')
        center = optics.get('wavelength_nm')
        if center is None or not math.isclose(
                center, float(center_nm), rel_tol=0, abs_tol=LIGHTFIELD_CENTER_TOLERANCE_NM):
            raise RuntimeError('Local WinUSB scan center wavelength readback differs from request')
        if grating is None or str(grating).strip() == '':
            raise RuntimeError('Local WinUSB scan grating readback is missing')
        return float(center), str(grating), optics.get('output_port'), optics.get('route_verification')

    def _require_scan_optics(self, actual, expected, message):
        center, *route = self._scan_context(actual, self._requested_center_nm)
        expected_center, *expected_route = expected
        if route != expected_route or not math.isclose(
                center, expected_center, rel_tol=0, abs_tol=LIGHTFIELD_CENTER_TOLERANCE_NM):
            raise RuntimeError(message)

    @staticmethod
    def temperature_satisfied(readback):
        """At the programmed target: locked there, or sampled at or below it.

        The lock flag alone is relative to whatever target the controller holds,
        so a sampled value must agree with it. The controller also drops the flag
        for minutes at a time while the detector sits a degree or so below target
        (seen under WinSpec at -101.0 and -101.5 C); that is still cold.
        """
        setpoint, state = readback.get('temperature_setpoint_c'), readback.get('state')
        if type(setpoint) not in (int, float) or not math.isfinite(setpoint):
            return False
        estimate = readback.get('temperature_c')
        if estimate is None:
            return state == 'locked'  # lock reached during sampling: the controller supplies no value
        if type(estimate) not in (int, float) or not math.isfinite(estimate):
            return False
        if state == 'locked':
            return abs(estimate - setpoint) <= TEMPERATURE_LOCK_TOLERANCE_C
        return state == 'unlocked' and estimate <= setpoint + TEMPERATURE_LOCK_TOLERANCE_C

    @property
    def manual_temperature_override(self):
        return self._temperature_override

    def set_manual_temperature_override(self, enabled):
        """Allow or stop warm MANUAL acquisitions; return the resulting state.

        Only a gated runtime under locked_at_setpoint can hold it. Scan-prepared
        acquisitions never see it (see _temperature_check), and it switches itself
        off at the first readback that satisfies the gate.
        """
        self._temperature_override = (bool(enabled) and not self._closed
                                      and self._temperature_policy == 'locked_at_setpoint')
        return self._temperature_override

    def _temperature_check(self, manual=False, used=None):
        """Return the bridge callback for the next exposure, or None to reuse a recent reading.

        manual is true only for the Spectrum tab's own acquisitions. Under the
        manual override those may run on an unsatisfied reading; ``used`` then
        receives True so the frame can say so.
        """
        if self._temperature_policy is None:
            return None
        recent = self._temperature_gate
        if (recent is not None and (recent['satisfied'] or (manual and self._temperature_override))
                and time.monotonic() - recent['monotonic'] <= TEMPERATURE_GATE_REUSE_S
                and recent['readback']['session_id'] == getattr(self.bridge, '_session_id', None)):
            if not recent['satisfied'] and used is not None:
                used.append(True)
            return None

        def check(readback):
            satisfied = self.temperature_satisfied(readback)
            overridden = manual and self._temperature_override
            self._note_temperature(readback)
            if satisfied:
                self._temperature_override = False  # cold: strict behaviour resumes by itself
            self._temperature_gate = {'readback': dict(readback), 'satisfied': satisfied,
                                      'monotonic': time.monotonic(),
                                      'utc': datetime.now(timezone.utc).isoformat()}
            if satisfied or self._temperature_policy == 'monitor_only':
                return
            if overridden:
                if used is not None:
                    used.append(True)
                return
            estimate, setpoint = readback.get('temperature_c'), readback.get('temperature_setpoint_c')
            seen = readback.get('state', 'unknown').replace('_', ' ')
            if type(estimate) in (int, float):
                seen += f' at {estimate:.1f} C'
            raise TemperatureGateBlocked(
                f'Detector is not cold: controller reports {seen}; '
                f'acquisition requires the detector at {setpoint:.1f} C')
        return check

    def require_cold_for_scan(self):
        """Refuse to start a scan on a warm detector (locked_at_setpoint only).

        Reads the idle controller once. The manual warm-acquisition override
        does not apply to scans. Does nothing when the detector is busy or no
        genuine readback is available; the per-frame gate still applies then.
        """
        if self._temperature_policy != 'locked_at_setpoint':
            return
        snapshot = self.get_temperature_snapshot()
        # Without an open native session the snapshot is the default
        # 'Unverified' record, which says nothing about the detector.
        if (snapshot is None or snapshot.get('temperature_status') == 'Unverified'
                or snapshot.get('temperature_satisfied')):
            return
        seen = str(snapshot.get('temperature_status', 'unknown')).lower()
        estimate = snapshot.get('temperature_estimate_c')
        if type(estimate) in (int, float):
            seen += f' at {estimate:.1f} C'
        setpoint = snapshot.get('temperature_setpoint_c')
        target = f' at {setpoint:.1f} C' if type(setpoint) in (int, float) else ''
        raise TemperatureGateBlocked(
            f'Detector is not cold: controller reports {seen}; scan requires the detector{target}')

    def _note_temperature(self, readback):
        """Tell the operator once when a detector that had been cold stops being cold.

        Cooldown after connection raises nothing. Two consecutive warm readbacks
        are required, so one odd sample does not page anyone; a later cold
        readback sends the all-clear. The caller holds the operation lock.
        """
        sink, alert = _temperature_alert_sink, self._temperature_alert
        if self._temperature_policy is None:
            return
        estimate, setpoint = readback.get('temperature_c'), readback.get('temperature_setpoint_c')
        seen = str(readback.get('state', 'unknown')).replace('_', ' ')
        if type(estimate) in (int, float):
            seen += f' at {estimate:.1f} C'
        if self.temperature_satisfied(readback):
            alert['warm_streak'] = 0
            alert['cold_seen'] = True
            if alert['alerted']:
                alert['alerted'] = False
                message = f'InGaAs detector is cold again: {seen} (target {setpoint:.1f} C).'
                title = 'InGaAs detector cold again'
            else:
                return
        elif alert['cold_seen'] and not alert['alerted']:
            alert['warm_streak'] += 1
            if alert['warm_streak'] < 2:
                return
            alert['alerted'] = True
            title = 'InGaAs detector WARMING'
            message = (f'InGaAs detector left its cooling target: {seen} (target {setpoint:.1f} C). '
                       + ('Acquisition is refused until it is cold again. Check the liquid nitrogen.'
                          if self._temperature_policy == 'locked_at_setpoint'
                          else 'Acquisition continues (monitor_only). Check the liquid nitrogen.'))
        else:
            return
        log.warning(message)
        if sink is not None:
            try:
                sink(title, message, ('ingaas-temperature', title, datetime.now(timezone.utc).isoformat()))
            except Exception:  # a notification must never disturb the detector session
                log.exception('InGaAs temperature notification failed')

    def _temperature_record(self, manual_override=False):
        """What the saved frame says about temperature."""
        gate = self._temperature_gate
        if self._temperature_policy is None or gate is None:
            return {'verified': False, 'policy': 'experimental_unverified', 'cooling_controlled': False}
        readback = gate['readback']
        return {'verified': gate['satisfied'], 'policy': self._temperature_policy,
                'cooling_controlled': False, 'setpoint_programmed': True,
                'setpoint_c': readback.get('temperature_setpoint_c'), 'state': readback.get('state'),
                'controller_estimate_c': readback.get('temperature_c'),
                'status_before': readback.get('status_before'), 'status_after': readback.get('status_after'),
                'readback_utc': gate['utc'], 'readback_age_s': time.monotonic() - gate['monotonic'],
                'readback_request_id': readback.get('request_id'),
                'absolute_accuracy_verified': False, 'manual_override': bool(manual_override)}

    def _acquire(self, *, scan_optics=None, stop_event=None, manual=False):
        # manual is the only way to the temperature override: acquire() and the Spectrum
        # preview pass it, acquire_scan_point() never does, so scans keep the strict gate.
        self._prepared = False
        override_used = []
        cancelled = self._abort if stop_event is None else _CaptureCancellation(self._abort, stop_event)
        def check_cancelled():
            if cancelled.is_set():
                error = RuntimeError if scan_optics is None else LocalWinUSBScanCancelled
                raise error('Local acquisition cancelled')
        self._last_frame = {}
        self.last_calibration_context = None
        started = time.monotonic()
        try:
            check_cancelled()
            before = ensure_output_route(self.lightfield, self.output_route, apply=False)
            calibration_before = self._calibration_context(before)
            if scan_optics is not None:
                self._require_scan_optics(before, scan_optics, 'Local WinUSB scan optics changed; apply scan settings again')
            exposure, n = self._settings['exposure_ms'], self._settings['accumulations']
            exposure_us = self._settings.get('exposure_us')
            microsecond_settings = ({'long_exposure_protocol': 2, 'exposure_us': exposure_us,
                                     'controller_gain': self._settings['controller_gain']}
                                    if exposure_us is not None else {})
            def collect():
                batch_id = str(uuid.uuid4()); members, raw_frames = [], []
                total = np.zeros(512, dtype=np.uint64)
                for index in range(1,n+1):
                    check_cancelled()
                    request_id = str(uuid.uuid4())
                    context = {'requested_center_nm': self._requested_center_nm,
                        'settings': dict(self._settings), 'optics_before': copy.deepcopy(before),
                        'batch_id':batch_id, 'accumulation_index':index, 'accumulations':n}
                    kwargs = {'exposure_ms':exposure} if self._recipe_capabilities else {}
                    if microsecond_settings:
                        kwargs['controller_gain'] = microsecond_settings['controller_gain']
                    check = self._temperature_check(manual, override_used)
                    if check is not None:
                        kwargs['temperature_check'] = check
                    try:
                        native, payload = self.bridge.capture(cancelled, request_id=request_id, context=context, **kwargs)
                    except RuntimeError as exc:
                        if (scan_optics is not None and cancelled.is_set()
                                and str(exc).startswith('Local acquisition cancelled')
                                and 'cleanup/ownership unresolved' not in str(exc)):
                            raise LocalWinUSBScanCancelled(str(exc)) from exc
                        raise
                    check_cancelled()
                    if native.get('request_id') != request_id:
                        raise RuntimeError('Local frame belongs to a different acquisition request')
                    if len(payload) != 1024: raise RuntimeError('Expected one 512 x 1 uint16 frame')
                    if native.get('payload_sha256') != hashlib.sha256(payload).hexdigest():
                        raise RuntimeError('Local frame payload differs from the validated request result')
                    if self._recipe_capabilities and (native.get('exposure_ms') != exposure or native.get('request_context') != context
                            or type(native.get('request_sequence')) is not int
                            or (members and (native['bridge_session_id'] != members[0]['bridge_session_id']
                                or native['request_sequence'] != members[-1]['request_sequence']+1))):
                        raise RuntimeError('Local subframe exposure, sequence, session or batch mismatch')
                    if microsecond_settings and any(
                            type(native.get(key)) is not int or native[key] != value
                            for key, value in microsecond_settings.items()):
                        raise RuntimeError('Local subframe native microsecond exposure mismatch')
                    raw = np.frombuffer(payload, dtype='<u2').astype(np.uint64)
                    total += raw; raw_frames.append(raw.tolist()); members.append(native)
                return batch_id, members, raw_frames, total, native
            fault_retries = 0
            while True:
                try:
                    batch_id, members, raw_frames, total, native = collect()
                    break
                except NativeSessionFault as exc:
                    # The helper stopped itself on a transport error and released the
                    # detector; nothing was delivered for this request. Optics and the
                    # sample have not moved, so take the whole batch again on a new
                    # native session, after a growing pause. The run of repeats is
                    # bounded: a detector that keeps faulting is a fault to report,
                    # not one to hide behind a scan that never advances.
                    if fault_retries >= len(SESSION_FAULT_BACKOFF_S):
                        raise
                    pause = SESSION_FAULT_BACKOFF_S[fault_retries]
                    fault_retries += 1
                    log.warning('Local WinUSB frame lost; repeat %d of %d in %.0f s: %s',
                                fault_retries, len(SESSION_FAULT_BACKOFF_S), pause, exc)
                    resume = time.monotonic() + pause
                    while time.monotonic() < resume:
                        check_cancelled()
                        time.sleep(min(.05, max(0., resume - time.monotonic())))
                    check_cancelled()
            counts = total.astype(float)/n
            actual_recipe = ({key: members[0][key] for key in
                              ('exposure_programmed_ms', 'exposure_readback_us', 'exposure_timer_ticks_100ns',
                               'controller_gain_readback', 'analog_gain_readback', 'smart_head_gain_word',
                               'controller_gain_verified')}
                             if microsecond_settings else {})
            if n > 1:
                native = {'acquisition_backend':'winusb_local', 'connection_mode':'persistent_accumulation',
                    'batch_protocol':1,'batch_id':batch_id,'exposure_ms':exposure,'accumulations':n,
                    'frames':members,'raw_frames':raw_frames, **microsecond_settings, **actual_recipe}
                saved_members({'native_capture':native,'raw_accumulated_counts':total.tolist()})
            after = read_optics(self.lightfield) if scan_optics is None else ensure_output_route(
                self.lightfield, self.output_route, apply=False)
            check_cancelled()
            if scan_optics is not None:
                self._require_scan_optics(after, scan_optics, 'Local WinUSB scan optics changed during acquisition; frame discarded')
            calibration_after = self._calibration_context(after)
            if local_calibration_context_matches(calibration_before, calibration_after):
                self.last_calibration_context = calibration_before
            self._last_frame = {'width': 512, 'height': 1, 'frame_count': 1, 'winspec_datatype': 3,
                'acquisition_backend': 'winusb_local', 'settings': dict(self._settings),
                'axis_unit': 'pixel', 'hardware_frame_freshness_verified': False,
                'calibration_context': copy.deepcopy(self.last_calibration_context),
                'raw_accumulated_counts': total.tolist(), 'native_capture': native,
                'temperature_verification': self._temperature_record(bool(override_used)),
                'session_fault_retries': fault_retries,
                'intensity_processing': {'input': 'raw_counts', 'output': 'mean_counts_per_exposure',
                    'accumulations': n, 'divisor': n, 'exposure_ms': exposure,
                    'method': 'host_sum_then_mean' if n > 1 else 'single_raw_frame', 'version': 1,
                    **microsecond_settings, **actual_recipe},
                'optics_before': before, 'optics_after': after,
                'host_timing_s': {'total': time.monotonic()-started}}
            return self.calibration_wavelengths(), counts
        except Exception:
            self._scan_preparation = None
            raise

    def abort_acquisition(self):
        self._abort.set()
        self._prepared = False
        self._scan_preparation = None
        return True  # Cancels publication; the frozen helper performs its own STOP/drain.

    def close(self):
        if not self._operation.acquire(blocking=False):
            raise RuntimeError('Local native acquisition ownership is still active; wait for cleanup')
        try:
            if self.is_busy:
                raise RuntimeError('Local native acquisition ownership is still active; wait for cleanup')
            self.bridge.close()
            self._closed = True
        finally:
            self._operation.release()

    def get_temperature_snapshot(self, *, start_session=False, **kwargs):
        snapshot = {'temperature_c': None, 'temperature_status': 'Unverified',
                    'temperature_verified': False, 'acquisition_backend': 'winusb_local',
                    'cooling_controlled': False, 'policy': 'experimental_unverified',
                    'temperature_override': False, 'temperature_satisfied': False}
        if self._closed or not self._identity.get('supports_temperature_readout'):
            if start_session:
                raise RuntimeError('Local controller temperature readback is unavailable')
            return snapshot
        if not self._operation.acquire(blocking=False):
            if start_session:
                raise RuntimeError('Local WinUSB is busy')
            return None  # Keep the last idle reading while another operation owns the detector.
        try:
            if start_session:
                options = {}
                if (self._recipe_capabilities or {}).get('long_exposure_protocol') == 2:
                    prepared = self._prepared or self._scan_preparation is not None or self._preview_preparation is not None
                    options['controller_gain'] = (
                        self._settings['controller_gain'] if prepared else
                        getattr(cfg.lf6, 'local_winusb_controller_gain', DEFAULT_CONTROLLER_GAIN))
                readback = self.bridge.read_temperature(start_session=True, **options)
            else:
                readback = self.bridge.read_temperature()
            if readback is None:
                return snapshot
            self._note_temperature(readback)
            satisfied = self.temperature_satisfied(readback)
            if satisfied:
                self._temperature_override = False
            snapshot['temperature_satisfied'] = satisfied
            snapshot['temperature_override'] = self._temperature_override
            state = readback['state']
            setpoint = readback.get('temperature_setpoint_c')
            if type(setpoint) in (int, float) and math.isfinite(setpoint):
                # Written by this native session; the controller has no setpoint readback.
                snapshot['temperature_setpoint_c'] = setpoint
            snapshot.update(temperature_protocol=readback['temperature_protocol'],
                            temperature_status={'locked': 'Locked', 'unlocked': 'Unlocked',
                                                'range_endpoint': 'Range endpoint'}[state])
            if state == 'unlocked':
                snapshot['temperature_estimate_c'] = readback['temperature_c']
            elif state == 'range_endpoint' and 'temperature_range_limit_c' in readback:
                snapshot['temperature_range_limit_c'] = readback['temperature_range_limit_c']
            elif state == 'locked':
                if type(readback.get('temperature_c')) in (int, float):
                    # Releases that program the target also sample while locked.
                    snapshot['temperature_estimate_c'] = readback['temperature_c']
                factory_default = readback.get('factory_default_c')
                if type(factory_default) in (int, float) and math.isfinite(factory_default):
                    snapshot['factory_default_c'] = factory_default
            return snapshot
        finally:
            self._operation.release()

    def read_metadata_snapshot(self, *, include_last_frame=True):
        observed = {'winspec': dict(self._settings)}
        if include_last_frame:
            observed['last_frame'] = copy.deepcopy(self._last_frame)
        return {'identity': self.identity, 'observed': observed,
                'calibration': {'axis_unit': 'pixel', 'status': 'uncalibrated'}}

    def acquire_2d(self):
        raise RuntimeError('Local InGaAs supports one-dimensional single-frame capture only')
