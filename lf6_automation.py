# Import the .NET class library
import clr, ctypes
import builtins
import time
from functools import wraps
from app.devices.lightfield_optics import LIGHTFIELD_CENTER_TOLERANCE_NM
from app.lightfield_metadata import LightFieldRecorder, managed_capture_dataset, read_snapshot
from app.lightfield_diagnostics import center_context, diagnostic_path, trace_center_write
from app.lightfield_capture_guard import LightFieldAcquisitionStalled, capture_operation, get_capture_guard

# Import python sys module
import sys, os

# numpy import
import numpy as np, matplotlib.pyplot as plt

# Import c compatible List and String
from System import *
from System.IO import *
from System.Collections.Generic import List
from System.Runtime.InteropServices import Marshal
from System.Runtime.InteropServices import GCHandle, GCHandleType


# Add needed dll references
sys.path.append(os.environ['LIGHTFIELD_ROOT'])
sys.path.append(os.environ['LIGHTFIELD_ROOT']+"\\AddInViews")
clr.AddReference('PrincetonInstruments.LightFieldViewV5')
clr.AddReference('PrincetonInstruments.LightField.AutomationV5')
clr.AddReference('PrincetonInstruments.LightFieldAddInSupportServices')

# PI imports
from PrincetonInstruments.LightField.Automation import *
from PrincetonInstruments.LightField.AddIns import *
from PrincetonInstruments.LightField.AddIns import SpectrometerSettings
from PrincetonInstruments.LightField.AddIns import ExperimentSettings
from PrincetonInstruments.LightField.AddIns import CameraSettings



# Create the LightField Application (true for visible)
# The 2nd parameter forces LF to load with no experiment

LIGHTFIELD_SETTING_TIMEOUT_S = 15.0
LIGHTFIELD_POLL_INTERVAL_S = 0.05
LIGHTFIELD_ACQUISITION_ABORT_TIMEOUT_S = 5.0
LIGHTFIELD_OPTICS_STABLE_S = 0.3
LIGHTFIELD_CENTER_MAX_REWRITES = 2


class LightFieldSettingTimeoutError(TimeoutError):
    """A LightField setting could not be written and verified within the bounded wait."""


def _guard_setup_call(method):
    """Keep direct settings/readback calls out of a quarantined capture owner."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        guard = get_capture_guard(self)
        guard.check_available()
        result = method(self, *args, **kwargs)
        guard.check_available()
        return result
    return guarded


class LF6Setup:
    def bind_metadata_run(self, run):
        self._metadata_recorder = LightFieldRecorder(run)

    @_guard_setup_call
    def read_metadata_snapshot(self):
        return read_snapshot(self, camera=CameraSettings,
                             spectrometer=SpectrometerSettings, experiment=ExperimentSettings)

    def __init__(self):
        self.auto = Automation(True, List[String]())
        try:
            self.application = self.auto.LightFieldApplication
            self.experiment = self.application.Experiment
            self.exp_settings = ExperimentSettings
            self.spectrometer_settings = SpectrometerSettings
            self._center_wavelength_write_stats = None
        except Exception:
            self.close()
            raise

    def close(self):
        """Dispose only this setup's owned Automation instance, once."""
        from app.lightfield_capture_guard import get_capture_guard
        get_capture_guard(self).check_close()
        auto = getattr(self, 'auto', None)
        if auto is not None:
            from app.lightfield_connection import is_lightfield_connection_lost
            try:
                auto.Dispose()
            except Exception as exc:
                # A dead LightField channel is already closed; anything else is a real failure.
                if not is_lightfield_connection_lost(exc):
                    raise
            self.auto = None

    def check_connection(self):
        """Cheap liveness probe of the cached Automation proxy."""
        from app.lightfield_connection import (
            LIGHTFIELD_CONNECTION_LOST_MESSAGE, LightFieldConnectionLost, is_lightfield_connection_lost)
        try:
            self.experiment.Exists(self.spectrometer_settings.GratingSelected)
        except Exception as exc:
            if is_lightfield_connection_lost(exc):
                raise LightFieldConnectionLost(LIGHTFIELD_CONNECTION_LOST_MESSAGE) from exc
            raise

    @_guard_setup_call
    def print_saved_experiments(self):
        # Print a list (of type string) of saved experiments
        print("My Saved Experiments:")
        for saved_experiment in self.experiment.GetSavedExperiments():
            print("\t" + saved_experiment)

    @_guard_setup_call
    def load_experiment(self, exp_name: str):
        load_success = self.experiment.Load(exp_name)
        if load_success:
            print('loading experiment successful')
        else:
            print('loading experiment failed')

    def acquire(self, *, purpose="measurement"):
        with managed_capture_dataset(self, 1, purpose=purpose) as (dataset, operation):
            array, _ = self._copy_capture_frame(dataset, 0, operation)
        return array

    def _copy_capture_frame(self, dataset, index, operation):
        operation.stage("get_frame")
        frame = dataset.GetFrame(0, index)
        operation.stage("read_frame_data")
        image_data = frame.GetData()
        operation.stage("read_frame_format")
        image_format = frame.Format
        operation.stage("copy_frame_data")
        array = self.convert_buffer(image_data, image_format)
        operation.check()
        return array, frame

    def abort_acquisition(self) -> bool:
        """Request cancellation of an active LightField acquisition.

        LightField versions expose this operation on different automation
        objects. Try the supported-looking surfaces without assuming one
        particular SDK version; the caller still enforces its own timeout.
        """
        get_capture_guard(self).check_close()
        get_capture_guard(self).check_available()
        for owner in (self.experiment, self.application):
            for name in ("Stop", "Abort", "Cancel"):
                method = getattr(owner, name, None)
                if not callable(method):
                    continue
                try:
                    method()
                    return True
                except Exception:
                    continue
        return False

    def _frame_dims(self, frame):
        """Try common LightField frame width/height attributes (property or method)."""
        with capture_operation(self) as operation:
            def _get(names):
                for name in names:
                    operation.stage("frame_dimensions")
                    try:
                        v = getattr(frame, name)
                    except AttributeError:
                        operation.check()
                        continue
                    operation.check()
                    try:
                        v = v() if callable(v) else v
                        operation.check()
                        v = int(v)
                        if v > 0:
                            return v
                    except LightFieldAcquisitionStalled:
                        raise
                    except Exception:
                        operation.check()
                return None

            w = _get(["Width", "GetWidth", "SizeX", "GetSizeX", "XSize", "GetXSize"])
            h = _get(["Height", "GetHeight", "SizeY", "GetSizeY", "YSize", "GetYSize"])
        return w, h

    def acquire_2d(self, *, purpose="measurement"):
        """
        Capture one frame and return a 2D array (H, W) if frame dimensions are available.
        If dimension detection fails, returns the raw 1D array (same as acquire()).
        """
        with managed_capture_dataset(self, 1, purpose=purpose) as (dataset, operation):
            arr, frame = self._copy_capture_frame(dataset, 0, operation)
            operation.stage("frame_dimensions")
            w, h = self._frame_dims(frame)
            operation.check()
            if w and h and arr.ndim == 1 and arr.size == w * h:
                arr = arr.reshape(h, w)  # (H, W)
        return arr

    @_guard_setup_call
    def change_exp_setting(self, setting, value):
        # Check for existence before setting
        # gain, adc rate, or adc quality
        if self.exp_settings.Exists(setting):
            self.exp_settings.SetValue(setting, value)

    @_guard_setup_call
    def change_spec_setting(self, setting, value):
        # Check for existence before setting
        # gain, adc rate, or adc quality
        if self.spectrometer_settings.Exists(setting):
            self.spectrometer_settings.SetValue(setting, value)

    # Creates a numpy array from our acquired buffer
    def convert_buffer(self, net_array, image_format):
        guard = get_capture_guard(self)
        guard.check_available()
        src_hndl = GCHandle.Alloc(net_array, GCHandleType.Pinned)
        try:
            guard.check_available()
            src_ptr = src_hndl.AddrOfPinnedObject().ToInt64()
            guard.check_available()

            # Possible data types returned from acquisition
            if (image_format == ImageDataFormat.MonochromeUnsigned16):
                buf_type = ctypes.c_ushort * len(net_array)
            elif (image_format == ImageDataFormat.MonochromeUnsigned32):
                buf_type = ctypes.c_uint * len(net_array)
            elif (image_format == ImageDataFormat.MonochromeFloating32):
                buf_type = ctypes.c_float * len(net_array)
            else:
                raise RuntimeError(f"Unsupported LightField image format: {image_format}")

            cbuf = buf_type.from_address(src_ptr)
            resultArray = np.frombuffer(cbuf, dtype=cbuf._type_)
            # The view refers to pinned .NET storage; copy before unpinning it.
            return np.copy(resultArray)
        # Free the handle
        finally:
            if src_hndl.IsAllocated: src_hndl.Free()

    def change_center_wavelength(self, wavelength):
        """Legacy alias; all center writes use the guarded shared setter."""
        return self.set_center_wavelength_when_ready(wavelength)

    @_guard_setup_call
    def get_wavelength_calibration(self):
        guard = get_capture_guard(self)
        net_array = self.experiment.SystemColumnCalibration
        guard.check_available()
        src_hndl = GCHandle.Alloc(net_array, GCHandleType.Pinned)
        try:
            guard.check_available()
            src_ptr = src_hndl.AddrOfPinnedObject().ToInt64()
            guard.check_available()
            buf_type = ctypes.c_double * len(net_array)
            cbuf = buf_type.from_address(src_ptr)
            resultArray = np.frombuffer(cbuf, dtype=cbuf._type_)
            return np.copy(resultArray)
        # Free the handle
        finally:
            if src_hndl.IsAllocated: src_hndl.Free()

    def take_one_look(self):
        plt.plot(self.get_wavelength_calibration(), self.acquire())

    def create_spectra_sweep(self, sample_name, exp_name):
        return SpectraSweep(sample_name, exp_name, self)
    # added by Lei
    @_guard_setup_call
    def change_expose_time(self, value):
        value = float(value)
        resume = self._begin_recipe_change('exposure_ms', value)
        setting = CameraSettings.ShutterTimingExposureTime
        if not self.experiment.Exists(setting):
            raise RuntimeError('LightField exposure setting is unavailable')
        self.experiment.SetValue(setting, value)
        self._finish_recipe_change(resume)

    def change_spectra_center(self, value):
        """Legacy center setter routed through the guarded shared path."""
        return self.set_center_wavelength_when_ready(value)

    @_guard_setup_call
    def _set_center_wavelength_raw(self, value, *, deadline=None, before_write=None):
        """Perform exactly one authoritative CenterWavelength SetValue attempt."""
        setting = SpectrometerSettings.GratingCenterWavelength
        if not bool(self.experiment.Exists(setting)):
            raise RuntimeError("LightField setting GratingCenterWavelength is unavailable")
        # Exists is itself a synchronous SDK query. Check its completion before
        # counting or dispatching a motor command.
        if deadline is not None and time.monotonic() >= deadline:
            raise LightFieldSettingTimeoutError('LightField center write deadline expired; acquisition blocked')
        if before_write is not None and before_write() is False:
            return self._read_center_wavelength(setting)
        self.experiment.SetValue(setting, value)
        return self._read_center_wavelength(setting)

    def _read_center_wavelength(self, setting):
        getter = getattr(self.experiment, "GetValue", None)
        if not callable(getter):
            return None
        try:
            return getter(setting)
        except BaseException:
            return None

    @property
    def center_wavelength_write_stats(self):
        """Last guarded write outcome, including actual SetValue attempt count."""
        return dict(self._center_wavelength_write_stats or {})

    @staticmethod
    def _exception_chain(exc):
        current = exc
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            yield current
            inner = None
            for name in ("InnerException", "inner_exception", "inner"):
                try:
                    inner = getattr(current, name)
                except BaseException:
                    inner = None
                if inner is not None:
                    break
            current = inner

    @classmethod
    def _frozen_exception(cls, exc):
        """Return the exact InvalidOperationException frozen-setting cause, if present."""
        for item in cls._exception_chain(exc):
            try:
                get_type = getattr(item, "GetType", None)
                type_name = str(get_type().FullName if callable(get_type) else type(item).__name__)
            except BaseException:
                type_name = type(item).__name__
            type_name = type_name.rsplit(".", 1)[-1]
            try:
                message = getattr(item, "Message")
            except BaseException:
                message = str(item)
            normalized = str(message).strip().rstrip(".")
            frozen_messages = {
                "Cannot modify a frozen setting",
                "Cannot modify a frozen setting (Spectrometer.Grating.CenterWavelength)",
                "Cannot modify a frozen setting. (Spectrometer.Grating.CenterWavelength)",
            }
            if type_name == "InvalidOperationException" and normalized in frozen_messages:
                return item
        return None

    @staticmethod
    def _exception_description(exc) -> str:
        if exc is None:
            return ""
        try:
            get_type = getattr(exc, "GetType", None)
            type_name = str(get_type().FullName if callable(get_type) else type(exc).__name__)
        except BaseException:
            type_name = type(exc).__name__
        try:
            message = getattr(exc, "Message")
        except BaseException:
            message = str(exc)
        return f"{type_name}: {message}"

    @staticmethod
    def _flag(obj, names, *args):
        """Read an optional LightField readiness flag without assuming one API."""
        for name in names:
            try:
                value = getattr(obj, name)
                value = value(*args) if callable(value) else value
                if isinstance(value, (bool, np.bool_)):
                    return bool(value)
            except BaseException:
                continue
        return None

    @property
    def is_ready(self):
        """Return readiness from explicit state or a usable experiment handshake."""
        return bool(self.readiness_snapshot["ready"])

    @property
    @_guard_setup_call
    def sensor_readout_ready(self):
        """Gate ROI preparation on sensor access without probing other controls."""
        experiment = getattr(self, "experiment", None)
        if getattr(self, "application", None) is None or experiment is None:
            return False
        if self.readiness_evidence is False or self.is_busy:
            return False
        setting = getattr(CameraSettings, "ReadoutControlRegionsOfInterestSelection", None)
        if setting is None:
            return False
        try:
            return bool(experiment.Exists(setting))
        except builtins.Exception:
            return False

    @property
    @_guard_setup_call
    def readiness_evidence(self):
        """Return True/False when LightField exposes explicit readiness evidence."""
        values = [
            self._flag(self.application, ("IsReady", "Ready", "IsInitialized", "Initialized")),
            self._flag(self.experiment, ("IsReady", "Ready", "IsLoaded", "Loaded")),
        ]
        explicit = [value for value in values if value is not None]
        if not explicit:
            return None
        return False if any(value is False for value in explicit) else True

    @property
    @_guard_setup_call
    def readiness_snapshot(self):
        """Describe the strongest readiness evidence exposed by this LF version."""
        explicit = self.readiness_evidence
        application_present = getattr(self, "application", None) is not None
        experiment = getattr(self, "experiment", None)
        experiment_present = experiment is not None
        busy = self.is_busy if experiment_present else False
        required = {
            "center_wavelength": SpectrometerSettings.GratingCenterWavelength,
            "exposure": CameraSettings.ShutterTimingExposureTime,
            "frame_combination": ExperimentSettings.OnlineProcessingFrameCombinationFramesCombined,
        }
        settings = {}
        if experiment_present:
            for label, setting in required.items():
                try:
                    settings[label] = bool(experiment.Exists(setting))
                except BaseException:
                    settings[label] = False
        else:
            settings = {label: False for label in required}

        query_ok = experiment_present
        saved_experiments = getattr(experiment, "GetSavedExperiments", None) if experiment_present else None
        if callable(saved_experiments):
            try:
                saved_experiments()
            except BaseException:
                query_ok = False

        capability_ready = (
            application_present
            and experiment_present
            and query_ok
            and all(settings.values())
        )
        if explicit is False:
            ready = False
            reason = "explicit LightField readiness is false"
        elif busy:
            ready = False
            reason = "LightField is busy/loading/acquiring"
        elif explicit is True:
            ready = capability_ready
            reason = "ready" if ready else "required experiment capabilities are unavailable"
        else:
            ready = capability_ready
            reason = "ready via experiment capability handshake" if ready else "readiness capability handshake incomplete"
        return {
            "ready": ready,
            "reason": reason,
            "explicit_ready": explicit,
            "busy": busy,
            "application_present": application_present,
            "experiment_present": experiment_present,
            "query_ok": query_ok,
            "settings": settings,
        }

    @property
    @_guard_setup_call
    def is_busy(self):
        """Read SDK acquisition/update state as well as legacy wrapper flags."""
        for obj in (self.application, self.experiment):
            for name in ("IsRunning", "IsUpdating", "IsBusy", "Busy",
                         "IsAcquiring", "Acquiring", "IsLoading", "Loading"):
                # These flags describe independent states. A false IsRunning
                # must not hide IsUpdating during an exit/grating transition.
                if self._flag(obj, (name,)) is True:
                    return True
        return False

    def setting_is_available(self, setting) -> bool:
        """Return whether a setting exists and any explicit availability API allows it."""
        try:
            if not bool(self.experiment.Exists(setting)):
                return False
        except BaseException:
            return False
        value = self._flag(
            self.experiment,
            ("IsAvailable", "Available", "SettingAvailable"),
            setting,
        )
        return True if value is None else value

    def setting_is_writable(self, setting):
        """Return explicit writability, or ``None`` when LightField has no such API."""
        for name in ("IsWritable", "Writable", "CanSetValue", "CanWrite"):
            try:
                value = getattr(self.experiment, name)
                value = value(setting) if callable(value) else value
                if isinstance(value, (bool, np.bool_)):
                    return bool(value)
            except BaseException:
                continue
        value = self._flag(self.experiment, ("IsReadOnly", "ReadOnly"), setting)
        return None if value is None else not value

    def wait_until_setting_writable(
        self,
        setting,
        *,
        timeout_s: float = LIGHTFIELD_SETTING_TIMEOUT_S,
        poll_interval_s: float = LIGHTFIELD_POLL_INTERVAL_S,
    ) -> None:
        """Wait for readiness/availability before attempting a setting write."""
        timeout_s = float(timeout_s)
        poll_interval_s = float(poll_interval_s)
        if timeout_s <= 0 or poll_interval_s <= 0:
            raise ValueError("LightField readiness timings must be positive")
        deadline = time.monotonic() + timeout_s
        reason = "not ready"
        label = "GratingCenterWavelength" if "CenterWavelength" in str(setting) else str(setting)
        while True:
            if not self.is_ready:
                reason = "LightField is still starting or loading"
            elif self.is_busy:
                reason = "LightField experiment is busy"
            elif not self.setting_is_available(setting):
                reason = "setting is unavailable"
            elif self.setting_is_writable(setting) is False:
                reason = "setting is read-only/frozen"
            else:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LightFieldSettingTimeoutError(
                    f"LightField setting {label} remained {reason} for {timeout_s:g}s"
                )
            time.sleep(min(poll_interval_s, remaining))

    def _read_optical_state(self, *, include_center=True):
        """Read optical identity and, optionally, the finite SDK center."""
        result = {}
        fields = [('output_port', 'OpticalPortExitSelected'), ('grating', 'GratingSelected')]
        if include_center:
            fields.append(('wavelength_nm', 'GratingCenterWavelength'))
        for field, name in fields:
            key = getattr(SpectrometerSettings, name, None)
            if key is None or not self.experiment.Exists(key):
                continue
            value = self.experiment.GetValue(key)
            if value is None:
                raise RuntimeError(f'LightField {field} readback unavailable')
            if field == 'wavelength_nm':
                if isinstance(value, (bool, np.bool_)) or not np.isfinite(float(value)):
                    raise RuntimeError('LightField center readback is not finite')
                result[field] = float(value)
            else:
                result[field] = str(value)
        if include_center and 'wavelength_nm' not in result:
            raise RuntimeError('LightField center readback unavailable')
        return result

    def wait_until_optics_stable(self, *, expected=None, reject_changes=False,
                                timeout_s=LIGHTFIELD_SETTING_TIMEOUT_S,
                                poll_interval_s=LIGHTFIELD_POLL_INTERVAL_S):
        """Require 300 ms of unchanged optical readbacks while idle and writable."""
        timeout_s, poll_interval_s = float(timeout_s), float(poll_interval_s)
        if (not np.isfinite(timeout_s) or timeout_s <= 0
                or not np.isfinite(poll_interval_s) or poll_interval_s <= 0):
            raise ValueError('LightField optics timings must be finite and positive')
        started = time.monotonic()
        deadline = started + timeout_s
        stable_since = None
        baseline = None
        last_error = None
        last_snapshot = None
        expected = expected or {}
        setting = SpectrometerSettings.GratingCenterWavelength
        while True:
            try:
                snapshot = self._read_optical_state()
                last_snapshot = snapshot
                last_error = None
            except builtins.Exception as exc:
                snapshot = None
                last_error = str(exc)
            state = self._center_wavelength_state(setting)
            matches = snapshot is not None and all(
                snapshot.get(key) == str(value) for key, value in expected.items())
            if snapshot is not None and reject_changes and not matches:
                raise RuntimeError('LightField optical configuration changed; acquisition blocked')
            idle = (state['ready'] and not state['busy'] and state['available']
                    and state['writable'] is not False)
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise LightFieldSettingTimeoutError(
                    f'LightField optical readbacks did not settle within {timeout_s:g}s; '
                    f'readback={last_snapshot}; state={state}; last error={last_error}')
            if idle and matches:
                unchanged = (baseline is not None
                             and snapshot.keys() == baseline.keys()
                             and all(snapshot[key] == baseline[key]
                                     for key in snapshot if key != 'wavelength_nm')
                             and self._numeric_readback_matches(
                                 snapshot['wavelength_nm'], baseline['wavelength_nm'],
                                 LIGHTFIELD_CENTER_TOLERANCE_NM))
                if not unchanged:
                    stable_since, baseline = now, snapshot
                elif now - stable_since + 1e-12 >= LIGHTFIELD_OPTICS_STABLE_S:
                    self._optics_stability_stats = {
                        'elapsed_s': now - started, 'stable_s': now - stable_since,
                        'readback': snapshot,
                    }
                    return snapshot
            else:
                stable_since = baseline = None
            time.sleep(min(poll_interval_s, remaining))

    @_guard_setup_call
    @trace_center_write
    def set_center_wavelength_when_ready(
        self,
        value,
        *,
        timeout_s: float = LIGHTFIELD_SETTING_TIMEOUT_S,
        poll_interval_s: float = LIGHTFIELD_POLL_INTERVAL_S,
        update_acquisition_recipe: bool = True,
        stop_event=None,
        record_diagnostics: bool = True,
        _deadline=None,
    ) -> None:
        """Verify a write, with bounded recovery only after a matching read reverts."""
        value = float(value)
        setting = SpectrometerSettings.GratingCenterWavelength
        timeout_s = float(timeout_s)
        poll_interval_s = float(poll_interval_s)
        if (not np.isfinite(value) or not np.isfinite(timeout_s) or timeout_s <= 0
                or not np.isfinite(poll_interval_s) or poll_interval_s <= 0):
            raise ValueError("LightField center must be finite and readiness timings must be positive")
        # WinSpec borrows this spectrograph but must not replace PIXIS's recipe.
        resume = self._begin_recipe_change('center_nm', value) if update_acquisition_recipe else False
        started = time.monotonic()
        deadline = started + timeout_s
        if _deadline is not None:
            deadline = min(deadline, float(_deadline))
            started = min(started, deadline - timeout_s)
        last_error = None
        attempts = 0
        optical_identity = None
        stats = {
            "setting": "GratingCenterWavelength",
            "requested_value": value,
            "attempts": 0,
            "result": "pending",
            "elapsed_s": 0.0,
            "last_exception": None,
            "readback": None,
            "state": {},
            "readback_changes": [],
            "write_attempts": [],
            "rewrites": [],
        }
        self._center_wavelength_write_stats = stats
        while True:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("LightField center change stopped.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stats.update({
                    "result": "timeout",
                    "elapsed_s": time.monotonic() - started,
                    "last_exception": self._exception_description(last_error) if last_error is not None else None,
                    "state": self._center_wavelength_state(setting),
                })
                detail = (
                    f"; last exception: {self._exception_description(last_error)}"
                    if last_error is not None else ""
                )
                raise LightFieldSettingTimeoutError(
                    f"LightField setting GratingCenterWavelength requested={value!r} "
                    f"remained frozen/unavailable for {stats['elapsed_s']:.3f}s; "
                    f"SetValue attempts={attempts}; state={stats['state']}{detail}"
                ) from last_error
            try:
                self.wait_until_setting_writable(
                    setting, timeout_s=remaining, poll_interval_s=poll_interval_s
                )
                if attempts == 0:
                    try:
                        optical_identity = self._read_optical_state(include_center=False)
                        if set(optical_identity) != {'output_port', 'grating'}:
                            optical_identity = None
                    except builtins.Exception:
                        # Missing identity evidence disables automatic recovery.
                        optical_identity = None
                context = None
                try:
                    if record_diagnostics and diagnostic_path(self) is not None:
                        context = center_context(self, value)
                        stats.setdefault('before_write', context)
                except builtins.Exception as exc:
                    stats['diagnostic_error'] = str(exc)
                def record_write():
                    nonlocal attempts
                    if stop_event is not None and stop_event.is_set():
                        raise RuntimeError("LightField center change stopped.")
                    if stats['rewrites']:
                        current = self._read_optical_state()
                        identity = {key: item for key, item in current.items() if key != 'wavelength_nm'}
                        if identity != optical_identity:
                            raise RuntimeError('LightField optical configuration changed; acquisition blocked')
                        if self._numeric_readback_matches(
                                current['wavelength_nm'], value, LIGHTFIELD_CENTER_TOLERANCE_NM):
                            return False  # The center recovered before dispatch.
                    if time.monotonic() >= deadline:
                        raise LightFieldSettingTimeoutError('LightField center write deadline expired; acquisition blocked')
                    if context is not None and len(stats['write_attempts']) < 32:
                        stats['write_attempts'].append({
                            'attempt': attempts + 1, 'elapsed_s': time.monotonic() - started,
                            'before': context,
                        })
                    attempts += 1
                    stats['attempts'] = attempts
                    return True

                readback = self._set_center_wavelength_raw(
                    value, deadline=deadline, before_write=record_write)
                stable = 0
                seen_matching = False
                while True:
                    state = self._center_wavelength_state(setting)
                    stats.update(readback=readback, state=state,
                                 elapsed_s=time.monotonic() - started)
                    changes = stats['readback_changes']
                    if len(changes) < 32 and (not changes or str(changes[-1]['value']) != str(readback)):
                        changes.append({'elapsed_s': stats['elapsed_s'], 'value': readback})
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LightFieldSettingTimeoutError(
                            f"Center wavelength readback did not settle: requested={value:g} nm, "
                            f"readback={readback!r} nm (tolerance={LIGHTFIELD_CENTER_TOLERANCE_NM:g} nm). "
                            "Acquisition blocked; check LightField and apply settings again."
                        )
                    matching = self._numeric_readback_matches(readback, value, LIGHTFIELD_CENTER_TOLERANCE_NM)
                    seen_matching = seen_matching or matching
                    if state['ready'] and not state['busy'] and matching:
                        stable += 1
                        if stable >= 3:
                            self._finish_recipe_change(resume)
                            if time.monotonic() >= deadline:
                                raise LightFieldSettingTimeoutError('LightField verification deadline expired; acquisition blocked')
                            stats['result'] = 'succeeded'
                            return
                    else:
                        stable = 0
                    try:
                        finite = (readback is not None and not isinstance(readback, (bool, np.bool_))
                                  and np.isfinite(float(readback)))
                    except (TypeError, ValueError, OverflowError):
                        finite = False
                    if (seen_matching and not matching and finite and optical_identity is not None
                            and len(stats['rewrites']) < LIGHTFIELD_CENTER_MAX_REWRITES):
                        settled = self.wait_until_optics_stable(
                            expected=optical_identity, reject_changes=True,
                            timeout_s=remaining, poll_interval_s=poll_interval_s)
                        if self._numeric_readback_matches(
                                settled['wavelength_nm'], value, LIGHTFIELD_CENTER_TOLERANCE_NM):
                            readback = settled['wavelength_nm']
                            continue  # A late successful read needs no new motor command.
                        stats['rewrites'].append({
                            'reason': 'matching_center_reverted', 'readback_nm': float(readback),
                            'settled_nm': settled['wavelength_nm'], 'next_attempt': attempts + 1,
                            'elapsed_s': time.monotonic() - started,
                            'stability': dict(self._optics_stability_stats),
                        })
                        break
                    time.sleep(min(poll_interval_s, remaining))
                    readback = self._read_center_wavelength(setting)
            except LightFieldSettingTimeoutError as exc:
                # Preserve the bounded state/attempt diagnostics from the wait.
                if update_acquisition_recipe:
                    self._acquisition_prepared = False
                stats.update({
                    "result": "timeout",
                    "elapsed_s": time.monotonic() - started,
                    "last_exception": self._exception_description(exc),
                    "state": self._center_wavelength_state(setting),
                })
                raise LightFieldSettingTimeoutError(
                    f"LightField setting GratingCenterWavelength requested={value!r} "
                    f"could not be verified within {stats['elapsed_s']:.3f}s; "
                    f"readback={stats['readback']!r}; "
                    f"SetValue attempts={attempts}; state={stats['state']}; "
                    f"last exception: {self._exception_description(exc)}"
                ) from exc
            except BaseException as exc:
                frozen = self._frozen_exception(exc)
                if frozen is None:
                    stats.update(result='failed', elapsed_s=time.monotonic() - started,
                                 last_exception=self._exception_description(exc))
                    raise
                last_error = frozen
                stats["last_exception"] = self._exception_description(frozen)
                time.sleep(min(float(poll_interval_s), max(0.0, deadline - time.monotonic())))

    @_guard_setup_call
    def apply_center_wavelength(self, center_nm, *, stop_event=None):
        """Verify the selected exit and change only the grating center."""
        center_nm = float(center_nm)
        self._ensure_detector_output(apply=False)
        setting = SpectrometerSettings.GratingCenterWavelength
        if not np.isfinite(center_nm) or center_nm < 0 or not self.experiment.IsValid(setting, center_nm):
            raise ValueError(f"LightField center {center_nm:g} nm is invalid for the selected grating.")
        try:
            self.set_center_wavelength_when_ready(
                center_nm, update_acquisition_recipe=False, stop_event=stop_event, record_diagnostics=False)
            self._ensure_detector_output(apply=False)
            actual = self._read_center_wavelength(setting)
            if not self._numeric_readback_matches(actual, center_nm, LIGHTFIELD_CENTER_TOLERANCE_NM):
                raise RuntimeError(f"LightField center readback {actual!r} nm does not match {center_nm:g} nm.")
        except builtins.Exception:
            self._acquisition_prepared = False
            raise
        # Update only this field. A later acquisition still verifies any
        # previously configured exposure, frame count and other settings.
        self._acquisition_recipe = dict(getattr(self, "_acquisition_recipe", {}), center_nm=center_nm)
        return float(actual)

    @_guard_setup_call
    def configure_for_acquisition(self, *, center_nm, exposure_ms, frames,
                                  timeout_s=LIGHTFIELD_SETTING_TIMEOUT_S, verify_output_only=False):
        """Apply the complete mutable run recipe immediately before acquisition."""
        self._acquisition_prepared = False
        # A new run owns its next explicit ROI preparation. Do not carry a
        # Spectrum policy into a later BFP/scan recipe.
        self._sensor_intent = None
        self._sensor_prepared = True
        timeout_s = float(timeout_s)
        if not np.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError('LightField optics timeout must be finite and positive')
        deadline = time.monotonic() + timeout_s
        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise LightFieldSettingTimeoutError('LightField optical preparation timed out; acquisition blocked')
            return value

        self._acquisition_recipe = dict(center_nm=float(center_nm), exposure_ms=float(exposure_ms), frames=int(frames))
        self._configuring_acquisition = True
        try:
            self._ensure_detector_output(apply=not verify_output_only, timeout_s=remaining())
            grating = getattr(SpectrometerSettings, 'GratingSelected', None)
            if grating is not None and self.experiment.Exists(grating):
                value = self.experiment.GetValue(grating)
                if value is None:
                    raise RuntimeError('LightField grating readback unavailable; acquisition blocked.')
                self._acquisition_recipe['grating'] = str(value)
            self.set_center_wavelength_when_ready(float(center_nm), timeout_s=remaining())
            remaining()
            self.change_expose_time(float(exposure_ms))
            remaining()
            self.change_frame_to_combine(int(frames))
            remaining()
            actual = self._verify_acquisition_recipe()
            remaining()
            self._acquisition_prepared = True
        finally:
            self._configuring_acquisition = False
        return {
            "center_wavelength": self.center_wavelength_write_stats,
            "exposure_ms": actual['exposure_ms'],
            "frames": int(actual['frames']),
            "output_route": getattr(self, 'last_output_route', {}),
        }

    @staticmethod
    def _numeric_readback_matches(actual, expected, tolerance):
        try:
            return (actual is not None and not isinstance(actual, (bool, np.bool_))
                    and np.isfinite(float(actual)) and abs(float(actual) - expected) <= tolerance)
        except (TypeError, ValueError, OverflowError):
            return False

    def _begin_recipe_change(self, name, value):
        """Track explicit PIXIS setters as well as complete acquisition recipes."""
        get_capture_guard(self).check_available()
        resume = not getattr(self, '_configuring_acquisition', False)
        self._acquisition_prepared = False
        recipe = dict(getattr(self, '_acquisition_recipe', {}))
        recipe[name] = value
        self._acquisition_recipe = recipe
        return resume

    def _finish_recipe_change(self, resume):
        if resume:
            self._verify_acquisition_recipe()
            self._acquisition_prepared = True

    def _verify_acquisition_recipe(self):
        actual = {}
        guard = get_capture_guard(self)
        for name, setting, tolerance in (
            ('center_nm', SpectrometerSettings.GratingCenterWavelength, LIGHTFIELD_CENTER_TOLERANCE_NM),
            ('exposure_ms', CameraSettings.ShutterTimingExposureTime, max(.001, abs(self._acquisition_recipe.get('exposure_ms', 0.)) * 1e-6)),
            ('frames', ExperimentSettings.OnlineProcessingFrameCombinationFramesCombined, 0.),
        ):
            if name not in self._acquisition_recipe:
                continue
            expected = self._acquisition_recipe[name]
            try:
                guard.check_available()
                value = self.experiment.GetValue(setting)
                guard.check_available()
            except LightFieldAcquisitionStalled:
                raise
            except builtins.Exception as exc:
                raise RuntimeError(f'LightField {name} readback unavailable; requested={expected:g}. Acquisition blocked.') from exc
            if not self._numeric_readback_matches(value, expected, tolerance):
                raise RuntimeError(
                    f'LightField {name} readback mismatch: requested={expected:g}, readback={value}. '
                    'Acquisition blocked; apply settings again.'
                )
            actual[name] = float(value)
        if 'grating' in self._acquisition_recipe:
            expected = self._acquisition_recipe['grating']
            try:
                guard.check_available()
                value = self.experiment.GetValue(SpectrometerSettings.GratingSelected)
                guard.check_available()
            except LightFieldAcquisitionStalled:
                raise
            except builtins.Exception as exc:
                raise RuntimeError('LightField grating readback unavailable; acquisition blocked.') from exc
            if value is None or str(value) != expected:
                raise RuntimeError(
                    f'LightField grating readback mismatch: prepared={expected}, readback={value}. '
                    'Acquisition blocked; apply settings again.'
                )
        return actual

    @_guard_setup_call
    def verify_acquisition_settings(self):
        """Read-only checks before/after Capture; never move optics mid-measurement."""
        try:
            if not getattr(self, '_acquisition_prepared', True):
                raise RuntimeError('LightField acquisition setup was not verified; apply settings again.')
            self._ensure_detector_output(apply=False)
            get_capture_guard(self).check_available()
            if getattr(self, '_acquisition_recipe', None) is not None:
                self._verify_acquisition_recipe()
            if not getattr(self, '_sensor_prepared', True):
                raise RuntimeError('LightField sensor preparation failed; prepare sensor settings again. Acquisition blocked.')
            sensor_intent = getattr(self, '_sensor_intent', None)
            if sensor_intent is not None:
                from app.devices.lightfield_sensor import verify_sensor_readout
                verify_sensor_readout(self.read_sensor_snapshot(), sensor_intent)
        except builtins.Exception:
            self._acquisition_prepared = False
            raise

    def _ensure_detector_output(self, *, apply=True, timeout_s=LIGHTFIELD_SETTING_TIMEOUT_S):
        route = getattr(self, 'detector_output_route', None)
        if route is not None:
            from app.devices.lightfield_optics import ensure_output_route
            self.last_output_route = ensure_output_route(self, route, apply=apply, timeout_s=timeout_s)

    def _center_wavelength_state(self, setting) -> dict:
        return {
            "ready": self.is_ready,
            "busy": self.is_busy,
            "IsRunning": self._flag(self.experiment, ("IsRunning",)),
            "IsUpdating": self._flag(self.experiment, ("IsUpdating",)),
            # Acquisition readiness is diagnostic only: WinSpec borrows the
            # spectrograph without acquiring through LightField's camera.
            "IsReadyToRun": self._flag(self.experiment, ("IsReadyToRun",)),
            "available": self.setting_is_available(setting),
            "writable": self.setting_is_writable(setting),
        }

    @_guard_setup_call
    def read_sensor_snapshot(self):
        """Read the selected physical ROI and binning without changing them."""
        from app.devices.lightfield_sensor import read_sensor_snapshot
        return read_sensor_snapshot(
            self, CameraSettings, experiment_settings=ExperimentSettings,
            check_access=lambda: get_capture_guard(self).check_available())

    @_guard_setup_call
    def prepare_sensor_readout(self, intent, stop_event=None, apply=True, *,
                               timeout_s=LIGHTFIELD_SETTING_TIMEOUT_S,
                               poll_interval_s=LIGHTFIELD_POLL_INTERVAL_S):
        """Prepare one shared ROI intent; bind verified geometry to each capture."""
        import copy
        from app.devices.lightfield_sensor import prepare_sensor_readout
        self._sensor_prepared = False
        try:
            result = prepare_sensor_readout(
                self, intent, CameraSettings, RegionsOfInterestSelection,
                stop_event=stop_event, apply=apply, timeout_s=timeout_s,
                poll_interval_s=poll_interval_s, clock=time,
                integer_type=Int32,
                experiment_settings=ExperimentSettings,
                check_access=lambda: get_capture_guard(self).check_available())
            if apply:
                self._sensor_intent = {
                    'mode': result['mode'], 'snapshot': copy.deepcopy(result),
                    '_verified_fingerprint': result['fingerprint'],
                }
            self._sensor_prepared = True
            return result
        except builtins.Exception:
            self._sensor_prepared = False
            raise

    @_guard_setup_call
    def ensure_spectrum_sensor_mode(
        self, mode, *, stop_event=None, apply=True,
        timeout_s=LIGHTFIELD_SETTING_TIMEOUT_S,
        poll_interval_s=LIGHTFIELD_POLL_INTERVAL_S,
    ) -> dict:
        """Apply and verify Spectrum's ROI without changing scan/BFP defaults.

        ``apply=False`` checks the captured frame's mode without repairing drift.
        A successful SDK write is attempted only once; ignored writes must fail
        readback verification instead of repeatedly mutating the experiment.
        """
        if mode not in {"1d", "2d"}:
            raise ValueError("Spectrum sensor mode must be '1d' or '2d'")
        requested = "LineSensor" if mode == "1d" else "FullSensor"
        desired = getattr(RegionsOfInterestSelection, requested)
        setting = CameraSettings.ReadoutControlRegionsOfInterestSelection
        timeout_s, poll_interval_s = float(timeout_s), float(poll_interval_s)
        if (not np.isfinite(timeout_s) or not np.isfinite(poll_interval_s)
                or timeout_s <= 0 or poll_interval_s <= 0):
            raise ValueError("Spectrum sensor mode timeout and polling interval must be finite and positive")
        deadline = time.monotonic() + timeout_s
        changed = False
        last_evidence = "not checked"
        advice = "Check LightField's ROI selection and experiment; acquisition is blocked."

        def check_cancelled():
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError(f"Spectrum {requested} preparation cancelled; acquisition is blocked.")

        def timeout_error():
            return LightFieldSettingTimeoutError(
                f"Spectrum {requested} was not verified within {timeout_s:g}s "
                f"({last_evidence}). {advice}"
            )

        while True:
            check_cancelled()
            get_capture_guard(self).check_available()
            available = self.setting_is_available(setting)
            if available:
                try:
                    actual = self.experiment.GetValue(setting)
                except builtins.Exception as exc:
                    last_evidence = f"ROI readback failed: {exc}"
                else:
                    check_cancelled()
                    ready, busy = self.is_ready, self.is_busy
                    last_evidence = f"actual={actual}, ready={ready}, busy={busy}"
                    if actual == desired and ready and not busy:
                        check_cancelled()
                        return {"requested": requested, "actual": requested, "changed": changed}
                    if actual != desired and not apply:
                        raise RuntimeError(
                            f"Spectrum {requested} readback mismatch (actual={actual}). {advice}"
                        )
                    if (actual != desired and not changed and ready and not busy
                            and time.monotonic() < deadline
                            and self.setting_is_writable(setting) is not False):
                        check_cancelled()
                        # Capabilities can be transiently empty while LightField
                        # updates. Query only when an idle mode change is needed;
                        # a verified current mode also works when read-only.
                        capabilities = getattr(self.experiment, "GetCurrentCapabilities", None)
                        if callable(capabilities):
                            try:
                                supported = capabilities(setting)
                                supported = None if supported is None else list(supported)
                            except builtins.Exception as exc:
                                raise RuntimeError(
                                    f"Cannot verify Spectrum {requested} capabilities: {exc}. {advice}"
                                ) from exc
                            if supported is not None and desired not in supported:
                                raise RuntimeError(f"Spectrum {requested} is unsupported by this experiment. {advice}")
                        check_cancelled()
                        get_capture_guard(self).check_available()
                        # Synchronous SDK probes above may have consumed the
                        # budget. Do not start a mutation after its deadline.
                        if time.monotonic() >= deadline:
                            raise timeout_error()
                        try:
                            self.experiment.SetValue(setting, desired)
                        except builtins.Exception as exc:
                            raise RuntimeError(f"Cannot select Spectrum {requested}: {exc}. {advice}") from exc
                        changed = True
                        # Read back after the SDK has had a chance to report its
                        # updating state. Never assume SetValue applied the ROI.
                        continue
            else:
                last_evidence = "ROI selection is unavailable"
                if not apply:
                    raise RuntimeError(f"Cannot verify Spectrum {requested}: {last_evidence}. {advice}")
            check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timeout_error()
            time.sleep(min(poll_interval_s, remaining))

    @_guard_setup_call
    def change_roi_FullSensor(self):
        self._sensor_intent = None
        self._sensor_prepared = True
        if self.experiment.Exists(CameraSettings.ReadoutControlRegionsOfInterestSelection):
            self.experiment.SetValue(CameraSettings.ReadoutControlRegionsOfInterestSelection,
                                     RegionsOfInterestSelection.FullSensor)
            print('roi sets to FullSensor')

    @_guard_setup_call
    def change_roi_LineSensor(self):
        self._sensor_intent = None
        self._sensor_prepared = True
        if self.experiment.Exists(CameraSettings.ReadoutControlRegionsOfInterestSelection):
            self.experiment.SetValue(CameraSettings.ReadoutControlRegionsOfInterestSelection,
                                     RegionsOfInterestSelection.LineSensor)
            print('roi sets to LineSensor')

    @_guard_setup_call
    def change_to_side_exit_port(self):
        # 4 front exit 5 Side exit
        if self.experiment.Exists(SpectrometerSettings.OpticalPortExitSelected):
            self.experiment.SetValue(SpectrometerSettings.OpticalPortExitSelected,
                                     OpticalPortLocation.SideExit)
            print('exit port : Side')
    @_guard_setup_call
    def change_to_front_exit_port(self):
        # 4 front exit 5 Side exit
        if self.experiment.Exists(SpectrometerSettings.OpticalPortExitSelected):
            self.experiment.SetValue(SpectrometerSettings.OpticalPortExitSelected,
                                     OpticalPortLocation.FrontExit)
            print('exit port : Front')
            
    @_guard_setup_call
    def change_frame_to_combine(self, frames: int):
        """
        Sets Online Processes -> Exposures per Frame.
        Crucial: Must use .NET Int64 (Long) for LightField integer settings.
        """
        frames = int(frames)
        resume = self._begin_recipe_change('frames', frames)
        setting = ExperimentSettings.OnlineProcessingFrameCombinationFramesCombined
        if not self.experiment.Exists(setting):
            raise RuntimeError('LightField exposures-per-frame setting is unavailable')
        self.experiment.SetValue(setting, Int64(frames))
        self._average_combined_frames()
        self._finish_recipe_change(resume)

    def _average_combined_frames(self):
        """Combine exposures by Average: Sum overflows the 16-bit range (bias alone adds up)."""
        setting = getattr(ExperimentSettings, 'OnlineProcessingFrameCombinationMethod', None)
        average = getattr(globals().get('FrameCombinationMethod'), 'Average', None)
        if setting is None or average is None or not self.experiment.Exists(setting):
            return
        self.experiment.SetValue(setting, average)
        value = self.experiment.GetValue(setting)
        if value != average and str(value) != 'Average':
            raise RuntimeError(
                f'LightField frame combination readback mismatch: requested=Average, readback={value}. '
                'Acquisition blocked; apply settings again.')

    @_guard_setup_call
    def readback_online_process(self) -> dict:
        def _get(key):
            try:
                if self.experiment.Exists(key):
                    return self.experiment.GetValue(key)
            except Exception:
                pass
            return None

        # Safe attribute lookup
        combine_mode_key = getattr(ExperimentSettings, "OnlineProcessingFrameCombinationMethod", None)
        
        return {
            "exposures_per_frame": _get(ExperimentSettings.OnlineProcessingFrameCombinationFramesCombined),
            "combine_mode":        _get(combine_mode_key) if combine_mode_key else "Unknown"
        }


    @_guard_setup_call
    def set_frames_to_save(self,frames):
        if self.experiment.Exists(ExperimentSettings.AcquisitionFramesToStore):
            self.experiment.SetValue(
                                ExperimentSettings.AcquisitionFramesToStore,frames)
            print('Frame:', String.Format(str(frames)))

    def multi_frame_acquire(self,image_mode:bool=False , x_pixels_num = 512 ,y_pixels_num = 512):
        with capture_operation(self) as operation:
            operation.stage("read_capture_frames")
            exists = self.experiment.Exists(ExperimentSettings.AcquisitionFramesToStore)
            operation.check()
            if not exists:
                return
            frames = int(self.experiment.GetValue(ExperimentSettings.AcquisitionFramesToStore))
            operation.check()
            operation.set_frames(frames)
            print('Frame:', String.Format(str(frames)))
            with managed_capture_dataset(self, frames) as (dataset, operation):
                width = x_pixels_num * y_pixels_num if image_mode else x_pixels_num
                bufferdata = np.zeros((frames, width))
                for i in range(frames):
                    array, _ = self._copy_capture_frame(dataset, i, operation)
                    bufferdata[i,:] = array
            return bufferdata



class SpectraSweep:

    def __init__(self, sample_name: str, exp_name: str,  lf6_setup: LF6Setup):
        self.sample_name = sample_name
        self.exp_name = exp_name
        self.frames = None
        self.lf6_setup = lf6_setup
        self.wavelengths = None
        self.calibrate_wavelength()
        self.total_triggers = None
        self.current_trigger = None
        self.plot = True
        self.data_plot=None

    def set_sweep(self, frames: int, plot=True):
        if plot:
            self.data_plot = plt.subplot(1, 1, 1)
        self.plot = plot
        self.calibrate_wavelength()
        self.total_triggers = frames
        self.current_trigger = 0
        '''self.storage = data_collection.OneDSweepData(self.sample_name, self.exp_name, frames, self.wavelengths, None,
                                                     None, False, True)'''

    def calibrate_wavelength(self):
        self.wavelengths = list(self.lf6_setup.get_wavelength_calibration())
        return self.wavelengths

    def trigger(self):
        if self.current_trigger >= self.total_triggers:
            return

        if self.current_trigger == 0:
            for i in range(2):
                self.lf6_setup.acquire()

        spectrum_data = self.lf6_setup.acquire()

        if self.plot:
            plt.cla()
            self.data_plot.plot(self.wavelengths, spectrum_data)
            plt.pause(0.001)

        self.current_trigger += 1
        return spectrum_data

