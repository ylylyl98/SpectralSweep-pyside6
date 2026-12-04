import copy

import numpy as np
import pytest
from app import wavelength_calibration as wc
from app import physical_wavelength_calibration as physical
from app.physical_wavelength_calibration import SP500I_MODEL, fit_sp500i_calibration, geometry_axis


def fixture():
    ctx=dict(profile='bench',grating='300',center_nm=1200.,output_port='SideExit',
             detector='ingaas',geometry=[512,1],spectrometer='sp')
    def rows(centers):
        result=[]
        for c in centers:
            for p in [10,80,150,230,310,390,460,505]:
                theta=np.arcsin(c/(2*(1e6/300)*np.cos(.25)))+.002
                u=-(p-200)
                phi=np.arctan2(u*np.cos(.03),6000+u*np.sin(.03))
                w=(1e6/300)*(np.sin(theta-.25)+np.sin(theta+.25+phi))
                result.append(dict(center_nm=c,pixel=p,wavelength_nm=w))
        return result
    return ctx,rows([1000,1200,1400,1600]),rows([1100,1500])


def test_physical_model_extends_to_all_pixels_and_operating_centers():
    assert hasattr(wc,'fit_physical_calibration'), 'Physical grating model is missing'
    ctx,train,checks=fixture()
    r=wc.fit_physical_calibration(train,checks,ctx)
    for c in [900.,1234.5,1700.]:
        axis,mask=wc.calibrated_axis(r,{**ctx,'center_nm':c})
        assert len(axis)==512 and mask.all() and np.all(np.diff(axis)<0)
    axis,_=wc.calibrated_axis(r,{**ctx,'center_nm':1100.})
    assert axis[9]==pytest.approx(checks[0]['wavelength_nm'],abs=1e-5)
    assert r['rms_nm']<1e-5
    r['parameters']=[1]*5
    r['provenance']={'assignment':'mixed order','reference_sha256':'test-hash'}
    assert wc.validate_imported_calibration(r)['provenance']==r['provenance']
    assert wc.validate_imported_calibration(r)['parameters'] != r['parameters']
    assert wc.calibrated_axis(r,{**ctx,'output_port':'FrontExit'}) is None


def test_physical_model_rejects_failed_checks():
    assert hasattr(wc,'fit_physical_calibration')
    ctx,train,checks=fixture()
    checks[0]['wavelength_nm']+=5
    with pytest.raises(ValueError,match='RMS'):
        wc.fit_physical_calibration(train,checks,ctx)


def sp500i_fixture(grooves=1200):
    context = {'profile': 'bench', 'grating': f'[500 nm,{grooves}][2][0]', 'center_nm': 899.039,
               'output_port': 'SideExit', 'detector': {'acquisition_backend': 'winusb_local',
                                                        'device_instance': r'USB\VID_0BD7&PID_A010\PORT2'},
               'geometry': [512, 1], 'spectrometer': [{'model': 'SP-500i', 'serial': '5570345'}]}
    params = [9840., 230., np.radians(8.6), -.04, .00012]

    def evidence(centers):
        return [dict(center_nm=c, pixel=p, wavelength_nm=float(geometry_axis(c, p, params, grooves)))
                for c in centers for p in (45., 149., 293., 468.)]

    return context, evidence([895., 905., 1050., 1140., 1210.]), evidence([897., 901., 1145., 1150., 1155.])


def test_sp500i_normal_import_and_native_axis_recompute_evidence_and_keep_disjoint_domains():
    context, train, checks = sp500i_fixture()
    record = fit_sp500i_calibration(train, checks, context)
    assert record['kind'] == SP500I_MODEL
    assert record['center_intervals_nm'] == [[897., 901.], [1145., 1155.]]
    assert record['pixel_range'] == [1, 512]
    assert record['independent_check_pixel_range'] == [45., 468.]
    assert len(record['independent_center_errors']) == 5
    assert len(record['interval_errors']) == 2
    assert record['rms_nm'] < 1e-6
    assert record['max_check_error_nm'] < 1e-6
    record.update(parameters=[1] * 5, center_intervals_nm=[[850., 1700.]], max_check_error_nm=900.)
    verified = wc.validate_imported_calibration(record)
    assert verified['center_intervals_nm'] == [[897., 901.], [1145., 1155.]]
    assert verified['parameters'] != record['parameters'] and verified['max_check_error_nm'] < 1e-6
    for center in (897., 899.039, 901., 1145., 1155.):
        axis, mask = wc.calibrated_axis(record, {**context, 'center_nm': center})
        assert axis.shape == mask.shape == (512,) and mask.all() and np.all(axis > 0)
        assert np.all(np.diff(axis) < 0)
    for center in (896., 1100., 1160., 1400.):  # outside the checked intervals: the model still gives the axis
        axis, mask = wc.calibrated_axis(record, {**context, 'center_nm': center})
        assert mask.all() and np.all(np.diff(axis) < 0)
    for center in (0., 1401.):  # zero order and beyond the 1200 lines/mm limit stay in pixels
        assert wc.calibrated_axis(record, {**context, 'center_nm': center}) is None
    for key, other in {'grating': '[500 nm,1200][0][0]', 'output_port': 'FrontExit', 'profile': 'other',
                       'detector': {**context['detector'], 'device_instance': r'USB\VID_0BD7&PID_A010\PORT3'},
                       'spectrometer': [{'model': 'SP-500i', 'serial': '1234567'}]}.items():
        assert wc.calibrated_axis(record, {**context, key: other}) is None


def test_sp500i_keeps_max_error_separate_from_rms_and_reports_alternate_orders():
    context, train, checks = sp500i_fixture(600)
    checks[0]['wavelength_nm'] -= .22
    checks[0]['order_delta_nm'] = [-.10, 0.]
    checks[-1]['wavelength_nm'] += 1.
    record = fit_sp500i_calibration(train, checks, context)
    assert record['rms_nm'] < .2
    assert record['max_check_error_nm'] == pytest.approx(.22)
    assert record['order_bounded_max_check_error_nm'] == pytest.approx(.32)
    assert record['center_intervals_nm'] == [[897., 901.], [1145., 1150.]]
    assert record['outside_scope_center_errors'][0]['center_nm'] == 1155.


def test_sp500i_rejects_unsafe_or_insufficient_evidence():
    context, train, checks = sp500i_fixture()
    with pytest.raises(ValueError, match='at most 0.2'):
        fit_sp500i_calibration(train, checks, context, tolerance_nm=.21)
    with pytest.raises(ValueError, match='training lines'):
        fit_sp500i_calibration(train[:8], checks, context)
    with pytest.raises(ValueError, match='must differ'):
        fit_sp500i_calibration(train, checks + train[:4], context)
    with pytest.raises(ValueError, match='1400'):
        fit_sp500i_calibration(train, checks + [{**checks[-1], 'center_nm': 1400.01}], context)
    with pytest.raises(ValueError, match='No independently supported'):
        fit_sp500i_calibration(train, checks[::4], context)
    damaged = copy.deepcopy(checks)
    damaged[0]['order_delta_nm'] = [0., -1.]
    with pytest.raises(ValueError, match='bracketing zero'):
        fit_sp500i_calibration(train, damaged, context)


def test_sp500i_axis_cache_keys_on_measured_evidence_and_import_refits(monkeypatch):
    context, train, checks = sp500i_fixture()
    record = fit_sp500i_calibration(train, checks, context)
    physical._sp500i_axis_parameters.cache_clear()
    for center in (899.039, 899.04, 1100.):
        wc.calibrated_axis(record, {**context, 'center_nm': center})
    assert physical._sp500i_axis_parameters.cache_info().misses == 1
    assert physical._sp500i_axis_parameters.cache_info().hits == 2

    real_fit = physical.fit_sp500i_calibration
    import_calls = []

    def fit(*args, **kwargs):
        import_calls.append(args)
        return real_fit(*args, **kwargs)

    monkeypatch.setattr(physical, 'fit_sp500i_calibration', fit)
    wc.validate_imported_calibration(record)
    assert len(import_calls) == 1
    record['checks'][0]['wavelength_nm'] += 1.
    wc.calibrated_axis(record, context)  # changed evidence is re-fitted from scratch (any-center use; no stale cache)
    assert len(import_calls) == 2
    assert physical._sp500i_axis_parameters.cache_info().misses == 2
