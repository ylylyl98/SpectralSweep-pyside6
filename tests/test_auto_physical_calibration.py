"""Automatic SP-500i geometry calibration and any-center application; offline, physically consistent data."""
import json
from pathlib import Path

import numpy as np
import pytest

from app.auto_physical_calibration import assign_frame, build_physical, _Reference
from app.calibration_range import center_supported
from app.physical_wavelength_calibration import (
    GLOBAL_SCHEME, fit_sp500i_global, geometry_axis, sp500i_axis,
)
from app.wavelength_calibration import (
    calibrated_axis, extended_reference_lines, reference_lines, resolve_calibration,
    validate_imported_calibration,
)

REFERENCE = Path(__file__).resolve().parents[1] / 'calibrations/ingaas-2026-09-26/LightField-SourceSpectra.xml'
FIXTURE = Path(__file__).with_name('fixtures') / 'sp500i_records_2026-12-02.json'
CONTEXT = {'profile': 'bench', 'grating': '[1.2 um,300][0][0]', 'center_nm': 1000., 'output_port': 'SideExit',
           'spectrometer': [{'type': 'Spectrometer', 'model': 'SP-500i', 'serial': '5570345'}],
           'detector': {'acquisition_backend': 'winusb_local', 'device_instance': 'USB\\VID_0BD7&PID_A010\\6&23BD7F6&1&4',
                        'model': 'ST133 / OMA V 512 (experimental)'},
           'geometry': [512, 1]}
# The 300 g/mm instrument measured on 2026-12-04 (tmp/20261204-cal-new-grating).
TRUE = [9895.3, 197.0, .16665, -.01486, .00037]
PIXELS = np.arange(1, 513, dtype=float)


@pytest.fixture(scope='module')
def references():
    return reference_lines(REFERENCE), extended_reference_lines(REFERENCE)


def pixel_of(center, wavelength, parameters=TRUE, grooves=300):
    axis = geometry_axis(center, PIXELS, parameters, grooves)  # decreasing with pixel
    return float(np.interp(wavelength, axis[::-1], PIXELS[::-1]))


def make_frame(center, lines, unlisted=(), parameters=TRUE, requested=None):
    """Frame whose peaks sit where the physical model puts the given (wavelength) lines."""
    y = np.full(512, 300.)
    x = PIXELS
    low, high = geometry_axis(center, 512., parameters, 300), geometry_axis(center, 1., parameters, 300)
    placed = []
    for n, wavelength in enumerate(list(lines) + list(unlisted)):
        if not low + .5 < wavelength < high - .5:
            continue
        pixel = pixel_of(center, wavelength, parameters)
        if any(abs(pixel - q) < 8 for q in placed):
            continue
        placed.append(pixel)
        y += (3000 + 400 * (n % 5)) * np.exp(-.5 * ((x - pixel) / 1.2) ** 2)
    return {'counts': y.tolist(), 'context': dict(CONTEXT, center_nm=float(center)),
            'requested_center_nm': float(center if requested is None else requested)}


def lines_in_view(extended, center, parameters=TRUE, first_only=False, rng=None, limit=14):
    low, high = geometry_axis(center, 512., parameters, 300), geometry_axis(center, 1., parameters, 300)
    use = [l for l in extended if low + 2 < l[0] < high - 2 and (l[3] == 1 or not first_only)]
    rng = rng or np.random.default_rng(int(center))
    chosen = sorted(rng.choice(len(use), size=min(limit, len(use)), replace=False))
    return [use[i][0] for i in chosen]


STRICT_SEEDS = {1000: 0, 1100: 3}  # random 14-line subsets of the NIR list that the strict matcher accepts


def sweep(strict, extended, parameters=TRUE, centers=range(900, 1701, 50)):
    frames = []
    for center in centers:
        if center in STRICT_SEEDS:  # unambiguous first-order NIR frames bootstrap the geometry
            lines = lines_in_view([l + (1,) for l in strict], center, parameters, rng=np.random.default_rng(STRICT_SEEDS[center]))
            frames.append(make_frame(center, lines, (), parameters))
            continue
        lines = lines_in_view(extended, center, parameters)
        # Real lamps also show peaks that no list explains; they must stay unassigned.
        unlisted = [geometry_axis(center, p, parameters, 300) + .43 for p in (45., 190., 330.)]
        frames.append(make_frame(center, lines, unlisted, parameters))
    return frames


def test_extended_reference_adds_visible_edge_and_second_order_lines(references):
    strict, extended = references
    second = {round(l[0], 3) for l in extended if l[3] == 2}
    assert {1170.498, 1228.612}.issubset(second)  # 2 x 585.2488 and 2 x 614.306 Ne I
    assert min(l[0] for l in extended) < 700 and max(l[0] for l in extended) <= 1800
    assert len(strict) < len(extended)


def test_assignment_keeps_unlisted_peaks_unassigned_and_drops_ambiguous_ones():
    reference = _Reference([(1000., 'a', 1., 1), (1000.1, 'b', 1., 1), (1010., 'c', 1., 1), (1500., 'd', 1., 2)])
    center = 1000.
    pixels = np.array([pixel_of(center, w) for w in (1000.05, 1010.02, 1030.)])
    chosen = assign_frame(pixels, center, TRUE, 300, reference, .2)
    assert [reference.label[i] for _, i in chosen] == ['c']  # 1000.05 is ambiguous; 1030 has no line


def test_pipeline_assigns_second_order_lines_and_validates_on_held_out_centers(references):
    strict, extended = references
    frames = sweep(strict, extended)
    record, report = build_physical(frames, strict, extended, .2)
    assert record['validation_scheme'] == GLOBAL_SCHEME and record['applicability'] == 'any_reachable_center'
    assert any(row['order'] == 2 for row in record['training'])
    assert {row['center_nm'] for row in record['training']}.isdisjoint({row['center_nm'] for row in record['checks']})
    assert all(c % 100 == 50 for c in record['checked_centers_nm'])
    assert len(record['checked_centers_nm']) >= 4 and record['rms_nm'] <= .2 and record['max_check_error_nm'] <= .2
    assert set(report['bootstrap_centers']) >= {1000.}
    # Unlisted peaks (3 per non-strict frame) were never forced onto a line: no row carries their +.43 nm offset.
    for row in record['training'] + record['checks']:
        truth = geometry_axis(row['center_nm'], row['pixel'], TRUE, 300)
        assert abs(truth - row['wavelength_nm']) < .2
    # The model predicts the instrument's true axis at any reachable center, including outside the sweep.
    for center in (800., 850., 1000., 1250., 1750., 1800.):
        result = sp500i_axis(record, dict(CONTEXT, center_nm=center))
        assert result is not None
        assert np.max(np.abs(result[0] - geometry_axis(center, PIXELS, TRUE, 300))) < .6


def test_every_reachable_center_gets_the_same_axis_with_all_pixels_labeled(references):
    strict, extended = references
    record, _ = build_physical(sweep(strict, extended), strict, extended, .2)
    for center in (800., 850., 1000., 1750., 1800.):  # inside and outside the validated span alike
        axis, mask = sp500i_axis(record, dict(CONTEXT, center_nm=center))
        assert mask.all() and axis.size == 512 and np.all(np.diff(axis) < 0)
        assert calibrated_axis(record, dict(CONTEXT, center_nm=center))[0].tolist() == axis.tolist()
    # Pixels whose wavelength lies outside 900-1700 nm stay labeled.
    assert sp500i_axis(record, dict(CONTEXT, center_nm=850.))[0].min() < 800
    assert sp500i_axis(record, dict(CONTEXT, center_nm=1750.))[0].max() > 1800
    assert sp500i_axis(record, dict(CONTEXT, center_nm=0.)) is None  # zero order stays pixels
    assert sp500i_axis(record, dict(CONTEXT, center_nm=1000., grating='[1.2 um,600][0][0]')) is None
    # No user-visible extrapolation vocabulary anywhere in the record.
    assert 'extrapolat' not in json.dumps(record).lower()


def test_wrong_geometry_at_held_out_centers_saves_nothing(references):
    strict, extended = references
    frames = sweep(strict, extended)
    skewed = list(TRUE)
    skewed[4] += .004  # a 26 nm shift of the true axis at the checked centers only
    for n, frame in enumerate(frames):
        if frame['requested_center_nm'] % 100 == 50:
            lines = lines_in_view(extended, frame['requested_center_nm'])
            frames[n] = make_frame(frame['requested_center_nm'], lines, (), skewed)
    with pytest.raises(ValueError) as info:
        build_physical(frames, strict, extended, .2)
    assert hasattr(info.value, 'report')


def test_pipeline_fails_closed_when_no_frame_bootstraps(references):
    strict, extended = references
    frames = [make_frame(c, [], [geometry_axis(c, p, TRUE, 300) + .37 for p in (30., 90., 150., 210., 270., 330., 390., 450.)])
              for c in range(900, 1701, 100)]
    with pytest.raises(ValueError, match='strict'):
        build_physical(frames, strict, extended, .2)


def test_validator_rejects_a_failing_or_too_sparse_held_out_set(references):
    strict, extended = references
    record, _ = build_physical(sweep(strict, extended), strict, extended, .2)
    bad = [dict(row, wavelength_nm=row['wavelength_nm'] + (.4 if row['center_nm'] == 1250. and i % 2 else 0.))
           for i, row in enumerate(record['checks'])]
    with pytest.raises(ValueError, match='Held-out center 1250'):
        fit_sp500i_global(record['training'], bad, record['context'], record['tolerance_nm'], optics=record['optics'])
    sparse = [row for row in record['checks'] if row['center_nm'] == 1050.]
    with pytest.raises(ValueError, match='held-out centers'):
        fit_sp500i_global(record['training'], sparse, record['context'], record['tolerance_nm'], optics=record['optics'])


def test_tampered_global_record_is_not_trusted(references):
    strict, extended = references
    record, _ = build_physical(sweep(strict, extended), strict, extended, .2)
    validate_imported_calibration(record)  # re-validates from evidence
    record['parameters'][4] += .01  # coefficients in the file are ignored; evidence decides
    assert validate_imported_calibration(record)['parameters'] != record['parameters']
    record['checks'] = [dict(row, wavelength_nm=row['wavelength_nm'] + .5) for row in record['checks']]
    with pytest.raises(ValueError):
        validate_imported_calibration(record)


def test_center_supported_generalizes_the_1200_line_limit():
    assert center_supported(800, 300) and center_supported(1800, 300) and center_supported(1800, 600)
    assert center_supported(1400, 1200) and not center_supported(1450, 1200)
    assert not center_supported(0, 300) and not center_supported(float('nan'), 300)


# --- stored 2026-12-02 records keep working -----------------------------------------------------------

def stored():
    return json.loads(FIXTURE.read_text())


@pytest.mark.parametrize('index', [0, 1, 2])
def test_stored_records_revalidate_and_keep_results_inside_their_intervals(index):
    record = stored()[index]
    verified = validate_imported_calibration(record)
    assert 'validation_scheme' not in verified  # old evidence is judged by the old validator
    assert verified['parameters'] == pytest.approx(record['parameters'], rel=1e-6, abs=1e-9)
    assert verified['center_intervals_nm'] == record['center_intervals_nm']
    low, high = record['center_intervals_nm'][-1]
    context = dict(record['context'], center_nm=(low + high) / 2)
    axis, mask = sp500i_axis(record, context)
    assert mask.all()
    assert np.allclose(axis, geometry_axis(context['center_nm'], PIXELS, record['parameters'], record['grooves_per_mm']),
                       atol=1e-6)
    same = calibrated_axis(record, context)
    assert same is not None and np.array_equal(same[0], axis)


def test_stored_records_also_give_an_axis_at_every_reachable_center_but_respect_grating_limits():
    r1200, r300, r600 = stored()
    assert sp500i_axis(r300, dict(r300['context'], center_nm=1700.))[1].all()
    assert sp500i_axis(r600, dict(r600['context'], center_nm=800.))[1].all()
    assert sp500i_axis(r300, dict(r300['context'], center_nm=0.)) is None
    assert sp500i_axis(r1200, dict(r1200['context'], center_nm=1300.)) is not None
    assert sp500i_axis(r1200, dict(r1200['context'], center_nm=1500.)) is None  # 1200 lines/mm ends at 1400 nm


# --- precedence ---------------------------------------------------------------------------------------

def _fake_records(monkeypatch, answers):
    axis, mask = np.arange(512.), np.ones(512, bool)

    def fake(record, context):
        value = answers.get(record['id'])
        if isinstance(value, Exception):
            raise value
        return (axis, mask) if value else None
    monkeypatch.setattr('app.wavelength_calibration.calibrated_axis', fake)


def test_precedence_physical_model_beats_fixed_and_broad_records(monkeypatch):
    # Final rule: for a grating identity the newest physical model that gives an axis wins at every
    # reachable center, even over a newer fixed/broad record; those apply only when no physical model does.
    records = [{'id': 'fixed', 'kind': None}, {'id': 'physical-old', 'kind': 'sp500i_physical_grating_model'},
               {'id': 'physical-new', 'kind': 'sp500i_physical_grating_model'}, {'id': 'broad-newest', 'kind': 'broad_piecewise'}]
    _fake_records(monkeypatch, {r['id']: True for r in records})
    assert resolve_calibration(records, {})[0]['id'] == 'physical-new'
    _fake_records(monkeypatch, {'fixed': True, 'physical-old': True, 'physical-new': False, 'broad-newest': True})
    assert resolve_calibration(records, {})[0]['id'] == 'physical-old'
    _fake_records(monkeypatch, {'fixed': True, 'physical-old': False, 'physical-new': False, 'broad-newest': True})
    assert resolve_calibration(records, {})[0]['id'] == 'broad-newest'  # no physical model applies: newest other record
    _fake_records(monkeypatch, {r['id']: False for r in records})
    assert resolve_calibration(records, {}) is None


def test_resolve_skips_records_that_fail_revalidation_and_honors_accept(monkeypatch):
    records = [{'id': 'ok', 'kind': 'sp500i_physical_grating_model'}, {'id': 'broken', 'kind': 'sp500i_physical_grating_model'}]
    _fake_records(monkeypatch, {'ok': True, 'broken': ValueError('evidence no longer validates')})
    assert resolve_calibration(records, {})[0]['id'] == 'ok'
    assert resolve_calibration(records, {}, accept=lambda record, axis, mask: False) is None


# --- every consumer uses that resolver ----------------------------------------------------------------

def test_scan_adapter_and_spectrum_panel_use_the_physical_model_at_any_center(monkeypatch):
    from types import SimpleNamespace
    from app.devices.winspec_scan_adapter import WinSpecScanAdapter
    from ui.spectrum_panel import SpectrumPanel
    from utils.config import cfg
    r300 = stored()[1]
    monkeypatch.setattr(cfg.lf6, 'winspec_wavelength_calibrations', [r300])
    context = dict(r300['context'], center_nm=1700.)  # outside the validated 1100-1300 nm span
    record, axis, mask = WinSpecScanAdapter._resolve(context)
    assert record['kind'] == 'sp500i_physical_grating_model' and axis.size == 512 and mask.all()
    _, scan_axis, scan_selection = WinSpecScanAdapter._resolve(context, required=False)
    assert np.all(np.diff(scan_axis) > 0) and scan_selection.size == 512  # scans use ascending axes
    with pytest.raises(RuntimeError):
        WinSpecScanAdapter._resolve(dict(context, grating='[500 nm,600][2][0]'))
    panel = SimpleNamespace(_last_acquisition_snapshot={'instrument_identity': {}, 'center_nm': 1700.},
                            _use_winspec_nm=SimpleNamespace(isChecked=lambda: True))
    counts = np.arange(512.)
    wl, cts = SpectrumPanel._apply_winspec_calibration(panel, {'context': context}, np.arange(512.), counts)
    identity = panel._last_acquisition_snapshot['instrument_identity']
    assert identity['axis_unit'] == 'nm' and identity['calibration_status'] == 'sp500i_physical_grating_model'
    assert wl[0] > wl[-1] and np.array_equal(cts, counts)
    assert set(identity) == {'axis_unit', 'calibration_status'}  # no extra caveat metadata
    panel._last_acquisition_snapshot['center_nm'] = 0.
    wl0, _ = SpectrumPanel._apply_winspec_calibration(panel, {'context': dict(context, center_nm=0.)}, np.arange(512.), counts)
    assert identity['axis_unit'] == 'pixel' and np.array_equal(wl0, np.arange(512.))


# --- sparse sweep plans --------------------------------------------------------------------------------

def test_sweep_plans_are_sparse_disjoint_ascending_and_respect_grating_limits():
    from app.auto_physical_calibration import SWEEP_PLANS, sweep_plan, grooves_from_grating
    assert grooves_from_grating('[1.2 um,300][0][0]') == 300 and grooves_from_grating('1200') == 1200
    assert sweep_plan('[1 um,150][0][0]') is None and sweep_plan('unreadable') is None
    for grooves, plan in SWEEP_PLANS.items():
        full = sweep_plan('[x,%d][0][0]' % grooves)
        assert full['centers'] == sorted(full['centers']) and len(full['centers']) <= 8
        assert not set(full['training']) & set(full['check'])
        assert len(full['training']) >= 4 and len(full['check']) >= 3
        assert all(center_supported(c, grooves) for c in full['centers'])
        assert max(full['check']) - min(full['check']) >= 100  # the validator's held-out span
    assert max(sweep_plan('[x,1200][0][0]')['centers']) <= 1400


def test_sparse_plan_with_explicit_roles_validates_on_whole_held_out_centers(references):
    from app.auto_physical_calibration import sweep_plan
    strict, extended = references
    plan = sweep_plan(CONTEXT['grating'])
    frames = [dict(f) for f in sweep(strict, extended, centers=[int(c) for c in plan['centers']])]
    record, report = build_physical(frames, strict, extended, .2, training_centers=plan['training'], check_centers=plan['check'])
    assert {row['center_nm'] for row in record['checks']} <= set(plan['check'])
    assert {row['center_nm'] for row in record['training']} <= set(plan['training'])
    assert len(record['checked_centers_nm']) >= 3 and record['max_check_error_nm'] <= .2
    # Frames outside the plan are ignored, never silently used as evidence.
    extra = frames + [make_frame(1750, lines_in_view(extended, 1750))]
    again, _ = build_physical(extra, strict, extended, .2, training_centers=plan['training'], check_centers=plan['check'])
    assert 1750. not in {row['center_nm'] for row in again['training'] + again['checks']}
