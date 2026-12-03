"""One-dimensional scan surface over the raw InGaAs detector acquisition."""
import copy
import logging
import math
import time

import numpy as np

from app.devices import winspec_adapter
from app.wavelength_calibration import calibrated_axis, local_calibration_context_matches
from utils.config import cfg
from utils.spectral_axis import validate_pixel_spectrum

log = logging.getLogger(__name__)
_KEEP_STOP_EVENT = object()


class WinSpecScanAdapter:
    def __init__(self, setup):
        self.setup = setup
        self._prepared = None
        self._local = setup.identity.get('acquisition_backend') == 'winusb_local'
        self._stop_event = None

    @property
    def axis_unit(self):
        return 'pixel' if self._local and (self._prepared is None or self._prepared[1] is None) else 'nm'

    def _context(self):
        return self.setup._calibration_context(winspec_adapter.read_optics(self.setup.lightfield))

    @staticmethod
    def _resolve(context, *, required=True):
        for record in reversed(cfg.lf6.winspec_wavelength_calibrations):
            try:
                result = calibrated_axis(record, context)
                if result is not None:
                    axis, mask = result
                    axis, mask = np.asarray(axis), np.asarray(mask)
                    if not required:
                        if (mask.shape != (512,) or mask.dtype.kind != 'b' or axis.ndim != 1 or axis.size < 2
                                or axis.size != mask.sum() or not np.isfinite(axis).all() or np.any(axis <= 0)):
                            continue
                        order = np.argsort(axis)
                        axis, mask = axis[order], np.flatnonzero(mask)[order]
                        if np.any(np.diff(axis) <= 0):
                            continue
                    return copy.deepcopy(record), axis, mask
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        if not required:
            return None
        context = context or {}
        raise RuntimeError(
            f"WinSpec scan requires a matching wavelength calibration: "
            f"center={context.get('center_nm', 'unknown')} nm, "
            f"grating={context.get('grating', 'unknown')}, "
            f"output={context.get('output_port', 'unknown')}. "
            "Save/import a validated WinSpec calibration covering this center, "
            "grating and detector setup in the calibration page. "
            "Missing live optics/detector readbacks must also be resolved."
        )

    def validate_scan_centers(self, centers):
        if self._local:
            if any(not math.isfinite(float(center)) or float(center) < 0 for center in centers):
                raise ValueError('Center wavelength must be finite and nonnegative')
            return
        context = self._context()
        if context is None:
            self._resolve(None)
        for center in dict.fromkeys(float(value) for value in centers):
            self._resolve({**context, 'center_nm': center})

    def invalidate_preparation(self):
        self._prepared = None

    def configure_for_acquisition(self, *, center_nm, exposure_ms, frames, timeout_s=15.0, stop_event=_KEEP_STOP_EVENT):
        self.invalidate_preparation()
        if self._local:
            if stop_event is not _KEEP_STOP_EVENT:
                self._stop_event = stop_event
            owner = object()
            readback = self.setup.configure_for_scan(
                center_nm=center_nm, exposure_ms=exposure_ms, frames=frames, timeout_s=timeout_s,
                stop_event=self._stop_event, scan_owner=owner)
            context = readback.get('calibration_context')
            resolved = self._resolve(context, required=False) if context is not None and float(center_nm) > 0 else None
            record, axis, mask = resolved or (None, self.setup.calibration_wavelengths(), None)
            self._prepared = (context, record, axis, mask, owner)
            return readback if record is None else self._calibrated_readback(readback, record)
        timeout_s = float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError('WinSpec optics timeout must be finite and positive')
        deadline = time.monotonic() + timeout_s
        # Calibration is specific to the exit. Routing belongs to this complete
        # preflight, so the requested exit must precede calibration validation.
        winspec_adapter.ensure_output_route(
            self.setup.lightfield, self.setup.output_route, timeout_s=timeout_s)
        self.validate_scan_centers([center_nm])
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('WinSpec scan optical preparation timed out; acquisition blocked')
        readback = self.setup.configure_for_acquisition(
            center_nm=center_nm, exposure_ms=exposure_ms, frames=frames, timeout_s=remaining)
        context = self._context()
        if context is None or not np.isclose(context['center_nm'], float(center_nm), rtol=0, atol=1e-6):
            raise RuntimeError('WinSpec scan center wavelength readback differs from request')
        record, axis, mask = self._resolve(context)
        if time.monotonic() >= deadline:
            raise TimeoutError('WinSpec scan optical preparation timed out; acquisition blocked')
        self._prepared = (copy.deepcopy(context), record, axis, mask, None)
        return self._calibrated_readback(readback, record)

    @staticmethod
    def _calibrated_readback(readback, record):
        return {**readback, 'axis_unit': 'nm',
                'calibration_status': record.get('kind', 'fixed_position_calibration'),
                'wavelength_calibration': copy.deepcopy(record)}

    def _check_prepared(self):
        if self._prepared is None:
            if self._local:
                raise RuntimeError('Prepare local WinUSB scan settings before acquisition')
            raise RuntimeError('Prepare WinSpec scan settings and wavelength calibration before acquisition')
        if not self._local and self._context() != self._prepared[0]:
            raise RuntimeError('WinSpec scan calibration context changed; apply scan settings again')
        return self._prepared

    def calibration_wavelengths(self, force=False):
        return self._check_prepared()[2].copy()

    get_wavelength_calibration = calibration_wavelengths

    def acquire(self):
        context, record, axis, mask, owner = self._check_prepared()
        recorder = getattr(self.setup, '_metadata_recorder', None)
        if recorder is not None and not getattr(recorder, 'records_captures', True):
            recorder = None
        capture_record = None
        if recorder is not None and recorder.active:
            try:
                capture_record = recorder.begin(self.read_metadata_snapshot(include_last_frame=False), 1, 'measurement')
            except Exception as exc:
                self._metadata_failure(recorder, exc)
        try:
            if self._local:
                pixels, counts = self.setup.acquire_scan_point(self._stop_event, scan_owner=owner)
                validate_pixel_spectrum(self.setup.calibration_wavelengths(), pixels, counts)
                if record is not None and not local_calibration_context_matches(context, self.setup.last_calibration_context):
                    raise RuntimeError('Local WinUSB calibration context changed during acquisition; frame discarded')
            else:
                _, counts = self.setup.acquire()
                if self.setup.last_calibration_context != context:
                    raise RuntimeError('WinSpec scan calibration context changed during acquisition; frame discarded')
        except Exception as exc:
            if self._local:
                self.invalidate_preparation()
            if recorder is not None:
                self._finish_metadata(recorder, capture_record, error=str(exc))
            raise
        if recorder is not None:
            self._finish_metadata(recorder, capture_record, dimensions={'width': len(axis), 'height': 1},
                                  frame_observation=self.setup.read_metadata_snapshot()['observed']['last_frame'])
        counts = np.asarray(counts)
        return axis.copy(), counts if mask is None else counts[mask]

    def bind_metadata_run(self, run):
        from app.lightfield_metadata import LightFieldRecorder
        # The common context setter addresses the raw setup.
        self.setup._metadata_recorder = LightFieldRecorder(run)

    @staticmethod
    def _metadata_failure(recorder, exc):
        run = recorder._run()
        if run is not None:
            run.mark_metadata_failure(exc, event='winspec_capture')
        log.warning('WinSpec scan metadata could not be recorded: %s', exc)

    def _finish_metadata(self, recorder, record, **kwargs):
        try:
            recorder.finish(record, **kwargs)
        except Exception as exc:
            self._metadata_failure(recorder, exc)

    def read_metadata_snapshot(self, *, include_last_frame=True):
        from app.lightfield_metadata import timestamp
        snapshot = (self.setup.read_metadata_snapshot(include_last_frame=include_last_frame)
                    if self._local else self.setup.read_metadata_snapshot())
        snapshot['captured_utc'] = timestamp()
        if self._prepared is not None:
            context, record, axis, selection, _ = self._prepared
            if record is not None:
                snapshot['identity'] = {**snapshot['identity'], 'axis_unit': 'nm',
                                        'calibration_status': record.get('kind', 'fixed_position_calibration')}
                snapshot['calibration'] = {'axis_unit': 'nm', 'wavelength_axis_nm': axis.tolist(),
                                           'context': copy.deepcopy(context), 'record': copy.deepcopy(record)}
                if self._local:
                    snapshot['calibration']['detector_pixels'] = (selection + 1).tolist()
            elif context is not None:
                snapshot['calibration']['context'] = copy.deepcopy(context)
        return snapshot

    def __getattr__(self, name):
        return getattr(self.setup, name)
