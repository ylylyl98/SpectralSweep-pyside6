"""Application-only grating/camera geometry fit; never writes instrument settings.

This is our empirical geometry calibration, not Princeton's proprietary IntelliCal.
The measured check error is not a guarantee for unmeasured/extrapolated locations.
"""
import copy
import json
import math
import re
import uuid
from datetime import datetime,timezone
from functools import lru_cache
import numpy as np
from app.full_detector_calibration import _rows
from app.calibration_range import center_supported

SP500I_MODEL = 'sp500i_physical_grating_model'
_SP500I_OPTICS = {'focal_length_mm': 500., 'pixel_pitch_um': 50., 'included_angle_deg': 17.2}
_PARAMETER_NAMES = ['effective_focal_length_pixels', 'reference_pixel', 'half_inclusion_rad',
                    'detector_tilt_rad', 'rotation_offset_rad']
_SP500I_EVIDENCE_KEYS = ('training', 'checks', 'context', 'tolerance_nm', 'optics')
# Records made by fit_sp500i_global carry this marker; older records never have it.
GLOBAL_SCHEME = 'heldout_centers_v1'
MIN_CHECK_LINES = 6
MIN_CHECK_CENTERS = 2
MIN_CHECK_CENTER_SPAN_NM = 100.
MAX_VALIDATED_GAP_NM = 150.


def geometry_axis(center, pixel, parameters, grooves):
    focal_pixels,p0,half_angle,tilt,zero=parameters
    spacing=1e6/grooves
    ratio=np.asarray(center)/(2*spacing*np.cos(half_angle))
    if np.any(abs(ratio)>=1):raise ValueError('Center exceeds grating geometry limit')
    theta=np.arcsin(ratio)+zero
    u=-(np.asarray(pixel)-p0)
    phi=np.arctan2(u*np.cos(tilt),focal_pixels+u*np.sin(tilt))
    return spacing*(np.sin(theta-half_angle)+np.sin(theta+half_angle+phi))


def fit_physical_calibration(training,checks,context,tolerance_nm=.2):
    from app.wavelength_calibration import valid_context
    if not valid_context(context) or context['geometry']!=[512,1]:
        raise ValueError('Complete 512 x 1 detector context required')
    s=str(context['grating']);match=re.search(r',\s*(\d+)\s*\]',s)
    grooves=float(match.group(1)) if match else float(s) if s.isdigit() else 0
    if grooves<=0 or 2e6/grooves<=1700:raise ValueError('Grating cannot cover center range 900-1700 nm')
    a,b=_rows(training),_rows(checks)
    if set(a[:,0])&set(b[:,0]):raise ValueError('Independent check centers required')
    if len(set(a[:,0]))<4 or np.ptp(a[:,0])<400 or np.ptp(a[:,1])<300:
        raise ValueError('Need four distributed training centers and detector-spanning peaks')
    if len(set(b[:,0]))<2 or len(b)<6:raise ValueError('Need at least two independent check centers and six peaks')
    if not np.isfinite(tolerance_nm) or tolerance_nm<=0:raise ValueError('Positive RMS tolerance required')
    # Opening the calibration workspace only displays its current state. Load
    # the numerical optimizer when a physical fit is actually requested.
    from scipy.optimize import least_squares
    fit=least_squares(lambda t:geometry_axis(a[:,0],a[:,1],t,grooves)-a[:,2],
                      [6000.,256.5,.2,0.,0.],bounds=([4000.,1.,-.6,-.5,-.02],[10000.,512.,.6,.5,.02]),
                      loss='soft_l1',f_scale=.1,x_scale='jac',max_nfev=3000)
    if not fit.success or not np.all(np.isfinite(fit.x)):
        raise ValueError('Physical fit did not converge')
    train_error=geometry_axis(a[:,0],a[:,1],fit.x,grooves)-a[:,2]
    error=geometry_axis(b[:,0],b[:,1],fit.x,grooves)-b[:,2]
    rms=float(np.sqrt(np.mean(error**2)))
    if rms>tolerance_nm or np.sqrt(np.mean(train_error**2))>tolerance_nm:
        raise ValueError('Physical fit/check RMS exceeds tolerance: %.4f nm'%rms)
    centers=np.repeat(np.linspace(900,1700,321),512);pixels=np.tile(np.arange(1,513),321)
    axes=geometry_axis(centers,pixels,fit.x,grooves).reshape(321,512)
    if not np.all(np.isfinite(axes)) or np.any(axes<=0) or not np.all(np.diff(axes,axis=1)<0):
        raise ValueError('Invalid physical wavelength mapping')
    return dict(kind='physical_grating_model',id=str(uuid.uuid4()),created_utc=datetime.now(timezone.utc).isoformat(),
                context=copy.deepcopy(context),parameters=fit.x.tolist(),grooves_per_mm=grooves,
                parameter_names=['effective_focal_length_pixels','reference_pixel','half_inclusion_rad','detector_tilt_rad','rotation_offset_rad'],
                training=copy.deepcopy(training),checks=copy.deepcopy(checks),center_range=[900.,1700.],pixel_range=[1,512],
                measured_training_center_range=[float(a[:,0].min()),float(a[:,0].max())],
                checked_centers_nm=sorted(set(b[:,0].tolist())),rms_nm=rms,max_check_error_nm=float(max(abs(error))),
                check_residual_nm=error.tolist(),fit_rms_nm=float(np.sqrt(np.mean(train_error**2))),
                tolerance_nm=float(tolerance_nm),source='Application-only physical grating model; independent checks',
                accuracy_scope='RMS describes check peaks only; other centers/pixels use physical-model prediction')


def physical_axis(record,context):
    from app.wavelength_calibration import valid_context,_fixed_identity
    if not valid_context(context) or _fixed_identity(record['context'])!=_fixed_identity(context):return None
    c=float(context['center_nm'])
    if not 900<=c<=1700:return None
    r=fit_physical_calibration(record['training'],record['checks'],record['context'],record['tolerance_nm'])
    axis=geometry_axis(c,np.arange(1,513),r['parameters'],r['grooves_per_mm'])
    if np.any(axis<=0) or not np.all(np.isfinite(axis)) or not np.all(np.diff(axis)<0):
        raise ValueError('Requested physical axis is invalid')
    return axis,np.ones(512,dtype=bool)


def sp500i_grating_density(context):
    from app.devices.winusb_binding import normalize_instance
    from app.wavelength_calibration import valid_context

    if not valid_context(context) or context['geometry'] != [512, 1]:
        raise ValueError('A complete 512 × 1 detector identity is required')
    detector = context['detector']
    spectrometers = context['spectrometer']
    if not isinstance(detector, dict) or detector.get('acquisition_backend') != 'winusb_local':
        raise ValueError('An exact local WinUSB detector is required for the SP-500i model')
    normalize_instance(detector.get('device_instance'))
    if (not isinstance(spectrometers, list) or len(spectrometers) != 1
            or not isinstance(spectrometers[0], dict)):
        raise ValueError('One identified SP-500i spectrometer is required')
    spectrometer = spectrometers[0]
    if (re.sub(r'[^a-z0-9]', '', str(spectrometer.get('model', '')).casefold()) != 'sp500i'
            or not isinstance(spectrometer.get('serial'), str) or not spectrometer['serial'].strip()
            or spectrometer['serial'].strip().casefold() in {'none', 'unknown'}):
        raise ValueError('An SP-500i model and actual spectrometer serial are required')
    grating = str(context['grating']).strip()
    match = re.fullmatch(r'\[[^,\[\]]+,\s*(\d+)\s*\](?:\[\d+\])*', grating) or re.fullmatch(r'(\d+)', grating)
    if not match or int(match[1]) not in (300, 600, 1200):
        raise ValueError('The exact installed 300, 600, or 1200 lines/mm grating is required')
    return int(match[1])


def _sp500i_optics(optics):
    optical = _SP500I_OPTICS if optics is None else optics
    if not isinstance(optical, dict) or optical.keys() != _SP500I_OPTICS.keys():
        raise ValueError('Supply focal length, pixel pitch and full inclusion angle together')
    values = [optical[key] for key in _SP500I_OPTICS]
    if (any(type(value) not in (int, float) or not math.isfinite(value) for value in values)
            or not all(low <= value <= high for value, (low, high) in zip(values,
                       ((475., 525.), (45., 55.), (15., 20.))))):
        raise ValueError('Optics must describe the nominal 500 mm, 50 µm, 17.2° SP-500i installation')
    return dict(zip(_SP500I_OPTICS, map(float, values)))


def _sp500i_rows(records, name):
    try:
        if not isinstance(records, (list, tuple)) or any(
                isinstance(row[key], (bool, np.bool_)) for row in records
                for key in ('center_nm', 'pixel', 'wavelength_nm')):
            raise ValueError('Invalid peak evidence')
        rows = _rows(records)
    except (TypeError, KeyError, ValueError, OverflowError) as exc:
        raise ValueError(f'{name} requires finite assigned peak evidence') from exc
    centers = np.unique(rows[:, 0])
    if np.any(np.diff(centers) <= .01):
        raise ValueError(f'{name} contains multiple labels for effectively the same center setting')
    complete = []
    for center in centers:
        peaks = rows[rows[:, 0] == center]
        wavelengths = peaks[np.argsort(peaks[:, 1]), 2]
        if len(np.unique(peaks[:, 1])) != len(peaks) or not np.all(np.diff(wavelengths) < 0):
            raise ValueError(f'{name} at {center:g} nm requires distinct assigned lines in native wavelength order')
        if len(peaks) >= 3:
            complete.append(center)
    deltas = np.asarray([_order_delta(row) for row in records])
    return rows, centers, np.array(complete), deltas


def _order_delta(row):
    delta = row.get('order_delta_nm', [0., 0.])
    if (not isinstance(delta, (list, tuple)) or len(delta) != 2
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in delta)
            or not delta[0] <= 0 <= delta[1] or float(row['wavelength_nm']) + delta[0] <= 0):
        raise ValueError('Alternative diffraction orders need finite wavelength offsets bracketing zero')
    return delta


def _sp500i_intervals(held, centers, complete_centers, train_centers, errors, tolerance_nm, grooves):
    # Admissible intervals join neighboring independently measured settings.
    # Cap the untested travel more tightly on the high-dispersion gratings.
    max_gap_nm = min(100., 45000. / grooves)
    accepted = []
    group = []
    for center, report in zip(centers, errors):
        eligible = (center in complete_centers and train_centers[0] < center < train_centers[-1]
                    and report['order_bounded_rms_nm'] <= tolerance_nm)
        if not eligible or (group and center - group[-1] > max_gap_nm):
            accepted.append(group)
            group = []
        if eligible:
            group.append(center)
    accepted.append(group)
    return [[float(group[0]), float(group[-1])] for group in accepted
            if len(group) >= 2 and np.ptp(held[np.isin(held[:, 0], group), 1]) >= 128]


def _sp500i_measure_errors(rows, deltas, params, grooves):
    residuals = geometry_axis(rows[:, 0], rows[:, 1], params, grooves) - rows[:, 2]
    order_bounded_errors = np.max(np.abs(residuals[:, None] - deltas), axis=1)

    def metrics(nominal, order_bounded):
        return {'rms_nm': float(np.sqrt(np.mean(nominal**2))), 'max_abs_error_nm': float(np.max(np.abs(nominal))),
                'order_bounded_rms_nm': float(np.sqrt(np.mean(order_bounded**2))),
                'order_bounded_max_error_nm': float(np.max(order_bounded))}

    centers = []
    for center in np.unique(rows[:, 0]):
        use = rows[:, 0] == center
        pixels = rows[use, 1]
        peaks = [{'pixel': float(pixel), 'wavelength_nm': float(wavelength), 'residual_nm': float(residual),
                  'order_bounded_abs_error_nm': float(bound)} for pixel, wavelength, residual, bound in
                 zip(pixels, rows[use, 2], residuals[use], order_bounded_errors[use])]
        centers.append(dict(center_nm=float(center), pixel_range=[float(pixels.min()), float(pixels.max())],
                            peaks=peaks, **metrics(residuals[use], order_bounded_errors[use])))
    return dict(residual_nm=residuals.tolist(), centers=centers, **metrics(residuals, order_bounded_errors))


def _check_sp500i_domain(center_range, params, grooves):
    focal, reference, half, tilt, zero = params
    spacing = 1e6 / grooves
    theta = np.arcsin(np.asarray(center_range) / (2 * spacing * np.cos(half))) + zero
    u = reference - np.array([512., 1.])
    phi = np.arctan2(u * np.cos(tilt), focal + u * np.sin(tilt))
    # Theta increases with center and phi decreases with pixel. These endpoint
    # extrema keep both terms on their positive-cosine branches, so wavelength
    # increases with center and decreases with pixel throughout the rectangle.
    if (not np.all(np.isfinite(theta)) or np.any(np.abs(theta - half) >= np.pi / 2)
            or np.any(np.abs(theta + half + phi) >= np.pi / 2)
            or geometry_axis(center_range[0], 512., params, grooves) <= 0):
        raise ValueError('The physical rectangle must be positive with decreasing wavelength across native pixels')


def fit_sp500i_calibration(training, checks, context, tolerance_nm=.2, *, optics=None):
    """Fit one SP-500i grating from assigned lines, with independent centers.

    Only interpolate between independently measured check centers bracketed
    by training. The entire 512-pixel axis is a model prediction, and the
    held-out statistics describe only the measured line pixels.
    """
    grooves = sp500i_grating_density(context)
    optical = _sp500i_optics(optics)
    if type(tolerance_nm) not in (int, float) or not math.isfinite(tolerance_nm) or not 0 < tolerance_nm <= .2:
        raise ValueError('SP-500i RMS tolerance must be positive and at most 0.2 nm')
    train, all_train_centers, train_centers, train_deltas = _sp500i_rows(training, 'Training')
    held, check_centers, complete_checks, held_deltas = _sp500i_rows(checks, 'Independent checks')
    use_training = np.isin(train[:, 0], train_centers)
    train, train_deltas = train[use_training], train_deltas[use_training]
    if len(train_centers) < 3 or len(train) < 12 or np.ptp(train_centers) < 100 or np.ptp(train[:, 1]) < 256:
        raise ValueError('Use at least 12 training lines over 3 complete settings spanning 100 nm and 256 pixels')
    if np.any(np.abs(all_train_centers[:, None] - check_centers) <= .01):
        raise ValueError('Independent check centers must differ from all training centers')

    half = math.radians(optical['included_angle_deg'] / 2.)
    half_margin = math.radians(2.5)
    centers = np.concatenate((all_train_centers, check_centers))
    if (np.any(centers <= 0) or np.any(centers >= 2e6 / grooves * np.cos(half + half_margin))
            or not all(center_supported(c, grooves) for c in centers)):
        raise ValueError('Peak centers exceed the SP-500i grating range (1200 lines/mm ends at 1400 nm)')
    focal = optical['focal_length_mm'] * 1000. / optical['pixel_pitch_um']
    from scipy.optimize import least_squares

    fit = least_squares(lambda parameters: geometry_axis(train[:, 0], train[:, 1], parameters, grooves) - train[:, 2],
                        [focal, 256.5, half, 0., 0.],
                        bounds=([.8*focal, 1., half-half_margin, -.25, -.01],
                                [1.2*focal, 512., half+half_margin, .25, .01]),
                        loss='soft_l1', f_scale=.1, x_scale='jac', max_nfev=2000)
    if not fit.success or not np.all(np.isfinite(fit.x)):
        raise ValueError('SP-500i physical fit did not converge')
    params = fit.x.tolist()
    train_errors = _sp500i_measure_errors(train, train_deltas, params, grooves)
    all_checks = _sp500i_measure_errors(held, held_deltas, params, grooves)
    intervals = _sp500i_intervals(held, check_centers, complete_checks, train_centers,
                                  all_checks['centers'], tolerance_nm, grooves)
    if train_errors['rms_nm'] > tolerance_nm or not intervals:
        raise ValueError(f"No independently supported SP-500i interval within the {tolerance_nm:g} nm RMS tolerance "
                         f"(fit RMS {train_errors['rms_nm']:.4f} nm; "
                         f"all-check RMS {all_checks['rms_nm']:.4f} nm)")
    in_scope = np.zeros(len(held), dtype=bool)
    interval_errors = []
    for interval in intervals:
        _check_sp500i_domain(interval, params, grooves)
        low, high = interval
        use = (held[:, 0] >= low) & (held[:, 0] <= high)
        in_scope |= use
        measured = _sp500i_measure_errors(held[use], held_deltas[use], params, grooves)
        interval_errors.append({'center_range': interval, 'measured_pixel_range': [float(held[use, 1].min()),
                                                                                   float(held[use, 1].max())],
                                **{key: value for key, value in measured.items() if key not in ('centers', 'residual_nm')}})
    scoped = held[in_scope]
    scoped_checks = _sp500i_measure_errors(scoped, held_deltas[in_scope], params, grooves)
    return {'kind': SP500I_MODEL, 'id': str(uuid.uuid4()), 'created_utc': datetime.now(timezone.utc).isoformat(),
            'context': copy.deepcopy(context), 'optics': optical, 'parameters': params,
            'parameter_names': list(_PARAMETER_NAMES), 'grooves_per_mm': grooves,
            'training': copy.deepcopy(training), 'checks': copy.deepcopy(checks),
            'center_intervals_nm': intervals, 'pixel_range': [1, 512], 'tolerance_nm': float(tolerance_nm),
            'measured_training_center_range': [float(train_centers[0]), float(train_centers[-1])],
            'checked_centers_nm': np.unique(scoped[:, 0]).tolist(),
            'independent_check_pixel_range': [float(scoped[:, 1].min()), float(scoped[:, 1].max())],
            'fit_rms_nm': train_errors['rms_nm'], 'max_fit_error_nm': train_errors['max_abs_error_nm'],
            'rms_nm': scoped_checks['rms_nm'], 'max_check_error_nm': scoped_checks['max_abs_error_nm'],
            'order_bounded_check_rms_nm': scoped_checks['order_bounded_rms_nm'],
            'order_bounded_max_check_error_nm': scoped_checks['order_bounded_max_error_nm'],
            'check_residual_nm': scoped_checks['residual_nm'],
            'training_center_errors': train_errors['centers'], 'independent_center_errors': scoped_checks['centers'],
            'interval_errors': interval_errors,
            'outside_scope_center_errors': [center for center in all_checks['centers']
                                            if center['center_nm'] not in scoped[:, 0]],
            'sparse_training_centers_nm': np.setdiff1d(all_train_centers, train_centers).tolist(),
            'source': 'SP-500i grating geometry with assigned lamp lines at independent centers',
            'accuracy_scope': 'Independent errors apply only to measured lines. All 512 output wavelengths are '
                              'predictions, including pixels between and beyond the measured lines. The center '
                              'domain is restricted to independently checked intervals. Order-bounded errors '
                              'include supplied alternative line wavelengths against the nominal fit.'}


def _fit_geometry(rows, grooves, optical, start=None):
    """Bounded robust fit of the five SP-500i geometry parameters to (center, pixel, wavelength) rows."""
    from scipy.optimize import least_squares
    half = math.radians(optical['included_angle_deg'] / 2.)
    half_margin = math.radians(2.5)
    focal = optical['focal_length_mm'] * 1000. / optical['pixel_pitch_um']
    lower = [.8*focal, 1., half-half_margin, -.25, -.01]
    upper = [1.2*focal, 512., half+half_margin, .25, .01]
    x0 = [focal, 256.5, half, 0., 0.] if start is None else np.clip(start, lower, upper)
    fit = least_squares(lambda parameters: geometry_axis(rows[:, 0], rows[:, 1], parameters, grooves) - rows[:, 2],
                        x0, bounds=(lower, upper), loss='soft_l1', f_scale=.1, x_scale='jac', max_nfev=2000)
    if not fit.success or not np.all(np.isfinite(fit.x)):
        raise ValueError('SP-500i physical fit did not converge')
    return fit.x.tolist()


def _validated_intervals(centers, max_gap_nm=MAX_VALIDATED_GAP_NM):
    groups, group = [], []
    for center in sorted(centers):
        if group and center - group[-1] > max_gap_nm:
            groups.append(group)
            group = []
        group.append(float(center))
    if group:
        groups.append(group)
    return [[g[0], g[-1]] for g in groups]


def fit_sp500i_global(training, checks, context, tolerance_nm=.2, *, optics=None):
    """Fit one grating from lines assigned at many centers; validate on whole held-out centers.

    The fit sees only ``training``. Every held-out center with enough lines
    must independently give RMS and max residuals within the tolerance; a
    failing center fails the whole record. Centers with too little evidence
    are listed but never used. The record applies at every reachable center;
    ``center_intervals_nm`` is the span actually validated by held-out
    centers; the model applies at every reachable center.
    """
    grooves = sp500i_grating_density(context)
    optical = _sp500i_optics(optics)
    if type(tolerance_nm) not in (int, float) or not math.isfinite(tolerance_nm) or not 0 < tolerance_nm <= .2:
        raise ValueError('SP-500i RMS tolerance must be positive and at most 0.2 nm')
    train, all_train_centers, train_centers, train_deltas = _sp500i_rows(training, 'Training')
    held, check_centers, _, held_deltas = _sp500i_rows(checks, 'Held-out centers')
    use_training = np.isin(train[:, 0], train_centers)
    train, train_deltas = train[use_training], train_deltas[use_training]
    if len(train_centers) < 4 or len(train) < 24 or np.ptp(train_centers) < 200 or np.ptp(train[:, 1]) < 300:
        raise ValueError('Use at least 24 training lines at 4 centers spanning 200 nm and 300 pixels')
    if np.any(np.abs(all_train_centers[:, None] - check_centers) <= .01):
        raise ValueError('Held-out centers must differ from all training centers')
    for center in np.concatenate((all_train_centers, check_centers)):
        if not center_supported(center, grooves):
            raise ValueError('Peak centers exceed the SP-500i grating range (1200 lines/mm ends at 1400 nm)')
    params = _fit_geometry(train, grooves, optical)
    train_errors = _sp500i_measure_errors(train, train_deltas, params, grooves)
    if train_errors['rms_nm'] > tolerance_nm:
        raise ValueError(f"SP-500i fit RMS {train_errors['rms_nm']:.4f} nm exceeds the {tolerance_nm:g} nm tolerance")
    all_checks = _sp500i_measure_errors(held, held_deltas, params, grooves)
    counted, insufficient = [], []
    for report in all_checks['centers']:
        low, high = report['pixel_range']
        if len(report['peaks']) >= MIN_CHECK_LINES and high - low >= 128:
            if report['rms_nm'] > tolerance_nm or report['max_abs_error_nm'] > tolerance_nm:
                raise ValueError(f"Held-out center {report['center_nm']:g} nm fails: RMS {report['rms_nm']:.4f}, "
                                 f"max {report['max_abs_error_nm']:.4f} nm (tolerance {tolerance_nm:g} nm)")
            counted.append(report)
        else:
            insufficient.append(report['center_nm'])
    counted_centers = [report['center_nm'] for report in counted]
    use_held = np.isin(held[:, 0], counted_centers)
    counted_rows = held[use_held]
    if (len(counted) < MIN_CHECK_CENTERS or np.ptp(counted_centers) < MIN_CHECK_CENTER_SPAN_NM
            or np.ptp(counted_rows[:, 1]) < 256):
        raise ValueError(f'Need at least {MIN_CHECK_CENTERS} held-out centers with {MIN_CHECK_LINES}+ lines each, '
                         f'spanning {MIN_CHECK_CENTER_SPAN_NM:g} nm and 256 pixels (have {len(counted)})')
    intervals = _validated_intervals(counted_centers)
    for low, high in intervals:
        _check_sp500i_domain([low, high], params, grooves)
    scoped = _sp500i_measure_errors(counted_rows, held_deltas[use_held], params, grooves)
    return {'kind': SP500I_MODEL, 'id': str(uuid.uuid4()), 'created_utc': datetime.now(timezone.utc).isoformat(),
            'validation_scheme': GLOBAL_SCHEME, 'applicability': 'any_reachable_center',
            'context': copy.deepcopy(context), 'optics': optical, 'parameters': params,
            'parameter_names': list(_PARAMETER_NAMES), 'grooves_per_mm': grooves,
            'training': copy.deepcopy(training), 'checks': copy.deepcopy(checks),
            'center_intervals_nm': intervals, 'pixel_range': [1, 512], 'tolerance_nm': float(tolerance_nm),
            'measured_training_center_range': [float(train_centers[0]), float(train_centers[-1])],
            'checked_centers_nm': counted_centers, 'insufficient_check_centers_nm': insufficient,
            'independent_check_pixel_range': [float(counted_rows[:, 1].min()), float(counted_rows[:, 1].max())],
            'fit_rms_nm': train_errors['rms_nm'], 'max_fit_error_nm': train_errors['max_abs_error_nm'],
            'rms_nm': scoped['rms_nm'], 'max_check_error_nm': scoped['max_abs_error_nm'],
            'order_bounded_check_rms_nm': scoped['order_bounded_rms_nm'],
            'order_bounded_max_check_error_nm': scoped['order_bounded_max_error_nm'],
            'check_residual_nm': scoped['residual_nm'],
            'training_center_errors': train_errors['centers'], 'independent_center_errors': scoped['centers'],
            'source': 'SP-500i grating geometry fitted globally; whole held-out centers validate it',
            'accuracy_scope': 'Held-out errors apply only to measured lines at the checked centers. All 512 '
                              'wavelengths at any reachable center are model predictions; center_intervals_nm '
                              'records the held-out centers that validated the model.'}


def refit_sp500i_calibration(record):
    try:
        fit = fit_sp500i_global if record.get('validation_scheme') == GLOBAL_SCHEME else fit_sp500i_calibration
        return fit(record['training'], record['checks'], record['context'],
                   record['tolerance_nm'], optics=record['optics'])
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError('Incomplete or malformed SP-500i calibration evidence') from exc


@lru_cache(maxsize=16)
def _sp500i_axis_parameters(evidence):
    verified = refit_sp500i_calibration(json.loads(evidence))
    return (tuple(map(tuple, verified['center_intervals_nm'])), tuple(verified['parameters']),
            verified['grooves_per_mm'])


def sp500i_axis(record, context):
    """(axis, mask) for a re-validated SP-500i model at any center the grating can reach, else None.

    None means zero order or an unreachable center (stays in pixels); a record
    whose evidence no longer validates raises ValueError. The validated center
    span stays in the record as evidence only; it does not limit use.
    """
    from app.wavelength_calibration import _fixed_identity, valid_context

    recorded = record.get('context')
    if not valid_context(context) or not valid_context(recorded) or _fixed_identity(recorded) != _fixed_identity(context):
        return None
    # The first use checks the original evidence. Later live spectra reuse its
    # fit. A changed observation or optical input produces a distinct cache entry.
    keys = _SP500I_EVIDENCE_KEYS + (('validation_scheme',) if 'validation_scheme' in record else ())
    try:
        evidence = json.dumps({key: record[key] for key in keys}, sort_keys=True, allow_nan=False)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('Incomplete or malformed SP-500i calibration evidence') from exc
    _, parameters, grooves = _sp500i_axis_parameters(evidence)
    center = float(context['center_nm'])
    if not center_supported(center, grooves):
        return None  # Zero order, or not reachable by this grating.
    try:
        _check_sp500i_domain([center, center], parameters, grooves)
    except ValueError:
        return None
    axis = geometry_axis(center, np.arange(1, 513), parameters, grooves)
    if not np.all(np.isfinite(axis)) or np.any(axis <= 0) or not np.all(np.diff(axis) < 0):
        return None
    return axis, np.ones(512, dtype=bool)
