"""Automatic SP-500i geometry calibration from a Ne/Ar center sweep; no hardware I/O.

One grating is calibrated once from the frames of the sweep, then
``sp500i_axis`` gives an axis at any reachable center (like LightField
IntelliCal). The pipeline never forces an assignment:

1. Bootstrap: frames that pass the strict blind matcher (``match_frame``)
   give an initial geometry. Which frames bootstrapped is reported; only the
   starting point can depend on them, never the final fit or the checks.
2. Fit/assign loop on the training centers (center % 100 == 0): predict every
   detected peak with the current geometry and assign it to an extended
   reference line (first-order NIR Ne/Ar, first-order visible-edge lines, and
   second-order images of visible lines). A peak with no line within the
   tolerance stays unassigned and a peak with two candidate lines is dropped.
   The assignment window shrinks to the final tolerance while the geometry is
   refit globally, until the assignments stop changing.
3. Held-out check (center % 100 == 50): those centers never enter the fit.
   Their peaks are assigned with the final training-only geometry and the
   result is validated by ``fit_sp500i_global`` (per-center RMS and max within
   the tolerance, minimum lines and spread of centers). A failed validation
   saves nothing.
"""
import re
import numpy as np

from app.auto_wavelength_calibration import match_frame, peaks
from app.physical_wavelength_calibration import (
    GLOBAL_SCHEME, _SP500I_OPTICS, _fit_geometry, fit_sp500i_global, geometry_axis, sp500i_grating_density,
)
from app.wavelength_calibration import valid_context

TOLERANCE_SCHEDULE = (.8, .5, .35)  # assignment windows before the final tolerance
MAX_ITERATIONS = 12
MIN_ASSIGNED_PER_CENTER = 3
# A frame whose detected peaks are mostly unexplained (lines missing from the reference, or a
# wrong geometry there) contributes nothing, instead of a few chance matches being used as evidence.
MIN_HIT_RATE = .5


# Sparse acquisition plans (requested centers, nm). The model has 5 parameters, so a handful of
# centers where Ne/Ar lines are plentiful fit it and whole centers held out validate it. Chosen
# offline from the real 2026-12-04 frames (tmp/20261204-cal-new-grating/design_search.py):
#   300 g/mm  - validated on all three real 300 g/mm sweeps; 900-950 nm lacks reference lines,
#               >=1650 nm is weak (up to 16 s exposures), so the span is 1000-1600 nm.
#   600 g/mm  - lines are plentiful at 950-1400 nm; later centers need 16-256 s exposures.
#   1200 g/mm - not measured today; stays within the 1400 nm limit and the 0.06 nm/px window
#               (the stored 2026-12-02 records used 945-1300 nm).
SWEEP_PLANS = {
    300: {'training': (1000., 1150., 1300., 1450., 1600.), 'check': (1100., 1250., 1400.)},
    600: {'training': (950., 1150., 1300., 1400.), 'check': (1050., 1200., 1350.)},
    1200: {'training': (950., 1100., 1200., 1300.), 'check': (1000., 1150., 1250.)},
}


def grooves_from_grating(grating):
    match = re.search(r',\s*(\d+)\s*\]', str(grating)) or re.fullmatch(r'\s*(\d+)\s*', str(grating))
    return int(match.group(1)) if match else None


def sweep_plan(grating):
    """{'centers': ascending, 'training': ..., 'check': ...} for a grating string, or None if it has no plan."""
    plan = SWEEP_PLANS.get(grooves_from_grating(grating))
    if plan is None:
        return None
    return {'centers': sorted(plan['training'] + plan['check']), 'training': tuple(plan['training']),
            'check': tuple(plan['check'])}


class _Reference:
    def __init__(self, lines):
        lines = sorted(lines)
        self.wavelength = np.array([l[0] for l in lines], dtype=float)
        self.label = [l[1] for l in lines]
        self.order = np.array([l[3] if len(l) > 3 else 1 for l in lines], dtype=int)

    def assign(self, predicted, tolerance):
        """Index of the unique line within tolerance of each prediction, else -1 (none or ambiguous)."""
        low = np.searchsorted(self.wavelength, predicted - tolerance, side='left')
        high = np.searchsorted(self.wavelength, predicted + tolerance, side='right')
        count = high - low
        return np.where(count == 1, low, -1), count


def _frame_center(frame):
    return float(frame['context']['center_nm'])


def _role(frame, training_centers=None, check_centers=None):
    requested = float(frame.get('requested_center_nm', round(_frame_center(frame))))
    if training_centers is not None or check_centers is not None:
        return ('training' if requested in (training_centers or ()) else
                'check' if requested in (check_centers or ()) else None)
    return {0: 'training', 50: 'check'}.get(requested % 100)


def assign_frame(pixels, center, parameters, grooves, reference, tolerance):
    """Assign detected peaks of one frame; returns rows (pixel, line index) in native order."""
    predicted = geometry_axis(center, pixels, parameters, grooves)
    index, _ = reference.assign(predicted, tolerance)
    chosen = [(float(p), int(i)) for p, i in zip(pixels, index) if i >= 0]
    # One line cannot explain two peaks.
    seen = {}
    for _, i in chosen:
        seen[i] = seen.get(i, 0) + 1
    chosen = [(p, i) for p, i in chosen if seen[i] == 1]
    # The assigned wavelengths must strictly decrease with pixel; drop the worst offenders.
    chosen.sort()
    while len(chosen) > 1:
        wave = np.array([reference.wavelength[i] for _, i in chosen])
        bad = np.flatnonzero(np.diff(wave) >= 0)
        if not len(bad):
            break
        pix = np.array([p for p, _ in chosen])
        error = np.abs(geometry_axis(center, pix, parameters, grooves) - wave)
        chosen.pop(int(max((bad[0], bad[0] + 1), key=lambda k: error[k])))
    return chosen


def _rows(frames_peaks, assignments, reference, order_filter=None):
    rows = []
    for key, chosen in assignments.items():
        center = frames_peaks[key]['center']
        for pixel, i in chosen:
            rows.append({'center_nm': center, 'pixel': pixel, 'wavelength_nm': float(reference.wavelength[i]),
                         'order': int(reference.order[i]), 'order_delta_nm': [0., 0.],
                         'source': 'ref:%s %.5g' % (reference.label[i], reference.wavelength[i])})
    return rows


def _array(rows):
    return np.array([[r['center_nm'], r['pixel'], r['wavelength_nm']] for r in rows], dtype=float)


def build_physical(frames, strict_reference, extended_reference, tolerance=.2,
                   cancelled=lambda: False, progress=lambda text: None, *, training_centers=None, check_centers=None):
    """Return (record, report). Raises ValueError (with ``.report``) when nothing validates.

    ``training_centers`` / ``check_centers`` name the requested centers that fit and that are held out
    (see ``sweep_plan``); without them the dense rule applies (center % 100 == 0 fits, == 50 is held out).
    """
    report = {'frames': {}, 'bootstrap_centers': [], 'iterations': [], 'tolerance_nm': tolerance}

    def fail(message):
        error = ValueError(message)
        error.report = report
        raise error

    usable = [f for f in frames if valid_context(f.get('context')) and _role(f, training_centers, check_centers)]
    if not usable:
        fail('No sweep frames at 50 nm anchor/check centers')
    context = usable[0]['context']
    try:
        grooves = sp500i_grating_density(context)
    except ValueError as exc:
        fail(str(exc))
    reference = _Reference(extended_reference)
    detected = {}
    for n, frame in enumerate(usable):
        try:
            found = peaks(frame['counts'])
        except ValueError:
            continue
        detected[n] = {'center': _frame_center(frame), 'role': _role(frame, training_centers, check_centers), 'pixels': found}
        report['frames'][_frame_center(frame)] = {'role': _role(frame, training_centers, check_centers), 'peaks': len(found)}
    # --- 1. bootstrap from strictly matched frames (any role; only seeds the geometry) -------------
    seed_rows = []
    for n, frame in enumerate(usable):
        if cancelled():
            fail('Calibration cancelled')
        if n not in detected:
            continue
        progress('Bootstrapping geometry at %g nm' % detected[n]['center'])
        try:
            record = match_frame(frame, strict_reference, tolerance)
        except ValueError as exc:
            report['frames'][detected[n]['center']]['strict_match'] = str(exc)
            continue
        report['bootstrap_centers'].append(detected[n]['center'])
        for pixel, wavelength in zip(record['fit_pixels'] + record['check_pixels'], record['fit_nm'] + record['check_nm']):
            seed_rows.append({'center_nm': detected[n]['center'], 'pixel': pixel, 'wavelength_nm': wavelength})
    if not seed_rows:
        fail('No frame passes the strict Ne/Ar matcher, so the geometry cannot be bootstrapped; '
             'add frames with more first-order lines (longer exposure) or better centered patterns')
    optical = dict(_SP500I_OPTICS)
    try:
        parameters = _fit_geometry(_array(seed_rows), grooves, optical)
    except ValueError as exc:
        fail('Bootstrap fit failed: ' + str(exc))
    # --- 2. fit/assign loop on training centers only ------------------------------------------------
    training_keys = [n for n, d in detected.items() if d['role'] == 'training']
    check_keys = [n for n, d in detected.items() if d['role'] == 'check']
    schedule = list(TOLERANCE_SCHEDULE) + [tolerance] * (MAX_ITERATIONS - len(TOLERANCE_SCHEDULE))
    previous = None
    assignments = {}
    for iteration, window in enumerate(schedule):
        if cancelled():
            fail('Calibration cancelled')
        window = max(window, tolerance)
        progress('Assigning lines, iteration %d (%.2f nm window)' % (iteration + 1, window))
        assignments = {n: assign_frame(detected[n]['pixels'], detected[n]['center'], parameters, grooves, reference, window)
                       for n in training_keys}
        usable_keys = [n for n in training_keys if len(assignments[n]) >= MIN_ASSIGNED_PER_CENTER]
        rows = _rows(detected, {n: assignments[n] for n in usable_keys}, reference)
        report['iterations'].append({'window_nm': window, 'lines': len(rows), 'centers': len(usable_keys)})
        if len(rows) < 12 or len(usable_keys) < 2:
            fail('Too few model-assigned lines at the training centers (%d lines at %d centers); '
                 'the geometry cannot be refined' % (len(rows), len(usable_keys)))
        parameters = _fit_geometry(_array(rows), grooves, optical, start=parameters)
        key = (window, tuple(sorted((n, tuple(i for _, i in assignments[n])) for n in usable_keys)))
        if previous is not None and window == tolerance and key == previous:
            break
        previous = key
    # Final training set at the final tolerance with the converged geometry.
    assignments = {n: assign_frame(detected[n]['pixels'], detected[n]['center'], parameters, grooves, reference, tolerance)
                   for n in training_keys}
    def enough(n, chosen):
        return len(chosen) >= MIN_ASSIGNED_PER_CENTER and len(chosen) >= MIN_HIT_RATE * len(detected[n]['pixels'])

    training_rows = _rows(detected, {n: a for n, a in assignments.items() if enough(n, a)}, reference)
    # The exact fit the validator will repeat from this evidence (training rows only, default start).
    try:
        parameters = _fit_geometry(_array(training_rows), grooves, optical)
    except ValueError as exc:
        fail('Final fit failed: ' + str(exc))
    # --- 3. held-out centers: never part of the fit ---------------------------------------------------
    check_assign = {n: assign_frame(detected[n]['pixels'], detected[n]['center'], parameters, grooves, reference, tolerance)
                    for n in check_keys}
    check_rows = _rows(detected, {n: a for n, a in check_assign.items() if enough(n, a)}, reference)
    for n, d in detected.items():
        chosen = assignments.get(n, check_assign.get(n, []))
        orders = [int(reference.order[i]) for _, i in chosen]
        report['frames'][d['center']].update(assigned=len(chosen), first_order=orders.count(1), second_order=orders.count(2),
                                             used=enough(n, chosen))
    report['parameters_before_validation'] = parameters
    if not training_rows or not check_rows:
        fail('No held-out center has any model-assigned line; cannot validate')
    try:
        record = fit_sp500i_global(training_rows, check_rows, context, tolerance)
    except ValueError as exc:
        fail(str(exc))
    record['provenance'] = {
        'method': 'automatic bootstrap + model-assisted assignment; held-out centers',
        'scheme': GLOBAL_SCHEME, 'bootstrap_centers_nm': report['bootstrap_centers'],
        'frames': {str(k): v for k, v in report['frames'].items()},
        'reference': 'LightField NIR PI Neon 850-1800 nm + PI Neon first-order 650-850 nm + second-order (2 x lambda) PI Neon lines',
    }
    return record, report
