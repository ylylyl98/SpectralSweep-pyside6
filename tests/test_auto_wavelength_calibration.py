import numpy as np
import pytest
from app.auto_wavelength_calibration import match_frame


SLOPE=.3174


def frame():
    pixels=np.array([35.,83.,147.,214.,283.,359.,421.,476.])
    wavelengths=1050-SLOPE*(pixels-256.5)  # 300 g/mm SP-500i dispersion at 1050 nm
    x=np.arange(1,513)
    y=np.ones(512)*300
    for i,p in enumerate(pixels): y+= (2000+i*150)*np.exp(-.5*((x-p)/1.1)**2)
    context=dict(profile='bench',grating='[750nm,300][1][0]',center_nm=1050.,
                 output_port='SideExit',detector='test',geometry=[512,1],spectrometer='sp')
    return {'counts':y.tolist(),'context':context}, [(w,'Ne I',100.) for w in wavelengths]


def test_blind_matching_negative_dispersion_with_independent_peaks():
    f,refs=frame(); r=match_frame(f,refs)
    assert r['degree']==1
    assert r['coefficients'][0]==pytest.approx(-SLOPE,abs=.001)
    assert len(r['check_pixels'])>=2
    assert not set(r['fit_pixels'])&set(r['check_pixels'])
    assert max(abs(x) for x in r['check_residual_nm'])<.02


def test_noise_and_ambiguous_reference_fail_closed():
    f,refs=frame()
    with pytest.raises(ValueError,match='ambiguous'):
        match_frame(f,refs+[(w+10,s,i) for w,s,i in refs])
    f['counts']=[300.]*512
    with pytest.raises(ValueError,match='peaks'):
        match_frame(f,refs)


def test_failed_check_cannot_be_removed_to_enable_its_interval(monkeypatch):
    from app.auto_wavelength_calibration import build_broad
    from app.wavelength_calibration import fit_calibration
    def local(center, shift=0):
        ctx=frame()[0]['context'].copy(); ctx['center_nm']=center
        p=np.array([20,200,490]); cp=np.array([300])
        return fit_calibration(p,center+.1*(p-256)+shift,cp,center+.1*(cp-256)+shift,ctx,1,.1)
    records=[local(c,2 if c==950 else 0) for c in [900,950,1050,1100,1300]]
    monkeypatch.setattr('app.auto_wavelength_calibration.match_frame',lambda f,r,t:f)
    with pytest.raises(ValueError,match='Independent center error'):
        build_broad(records,[])


def test_exposure_retries_are_bounded_and_clipping_reduces_exposure():
    from app.auto_wavelength_calibration import exposure_retry
    f={'counts':[0.]*512}
    assert exposure_retry(f,1000,0)==4000
    assert exposure_retry(f,4000,1)==10000
    assert exposure_retry(f,10000,2) is None
    assert exposure_retry(f,1000,4) is None
    f={'counts':[65000.]*512,'winspec_datatype':3}
    assert exposure_retry(f,1000,0)==250


def test_positive_dispersion_is_supported():
    f,refs=frame(); f['counts']=f['counts'][::-1]
    result=match_frame(f,refs)
    assert result['coefficients'][0]==pytest.approx(SLOPE,abs=.001)


@pytest.mark.parametrize('grating', ['300 grooves/mm', '300 lines/mm', '[750nm,300][1][0]'])
def test_lightfield_grating_readback_provides_search_density(grating):
    f, refs = frame()
    f['context']['grating'] = grating
    assert match_frame(f, refs)['matching_search']['nominal_nm_per_pixel'] == pytest.approx(.3174, abs=.002)


def test_local_retries_follow_current_and_fixed_recipes():
    from app.auto_wavelength_calibration import exposure_retry

    dark = {'acquisition_backend': 'winusb_local', 'exposure_range_ms': [10, 1000],
            'counts': [0] * 512}
    assert exposure_retry(dark, 300, 0) == 1000
    assert exposure_retry(dark, 1000, 1) is None
    clipped = dict(dark, counts=[65000] * 512, winspec_datatype=3)
    assert exposure_retry(clipped, 250, 1) == 62
    assert exposure_retry(clipped, 25, 2) == 10
    assert exposure_retry(clipped, 10, 3) is None
    assert exposure_retry(clipped, 250, 4) is None
    assert exposure_retry(dict(clipped, exposure_range_ms=[100, 100]), 100, 0) is None
    high_but_not_adc = dict(clipped, winspec_datatype=None)
    assert exposure_retry(high_but_not_adc, 250, 0) == 1000
    with pytest.raises(ValueError, match='outside the Local WinUSB recipe'):
        exposure_retry(clipped, 62.5, 0)


@pytest.mark.parametrize('grooves, center, measured', [
    (300, 900, .3197), (300, 1000, .3200), (300, 1700, .308),   # stored/validated records and today's frames
    (600, 950, .150), (600, 1500, .135),
    (1200, 950, .061), (1200, 1150, .0505),
])
def test_nominal_dispersion_follows_grating_equation_and_contains_measurements(grooves, center, measured):
    from app.auto_wavelength_calibration import nominal_nm_per_pixel, SEED_SLOPE_WINDOW
    nominal = nominal_nm_per_pixel(center, grooves)
    assert nominal == pytest.approx(measured, rel=.05)
    assert nominal * SEED_SLOPE_WINDOW[0] < measured < nominal * SEED_SLOPE_WINDOW[1]


def test_nominal_dispersion_falls_back_beyond_geometry_limit():
    from app.auto_wavelength_calibration import nominal_nm_per_pixel
    assert nominal_nm_per_pixel(5000, 1200) == pytest.approx(.315 * 300 / 1200)


@pytest.mark.parametrize('grating, grooves, center, slope', [
    ('[1.2 um,300][0][0]', 300, 1000., .3200),
    ('[750 nm,600][1][0]', 600, 1000., .1495),
    ('[1.2 um,1200][0][0]', 1200, 1000., .0579),
])
def test_matches_each_groove_density_with_offset_grating(grating, grooves, center, slope):
    f, _ = frame()
    pixels = np.array([35., 83., 147., 214., 283., 359., 421., 476.])
    wavelengths = center - 11 - slope * (pixels - 256.5)  # about -11 nm center offset, reversed pixel axis
    x = np.arange(1, 513); y = np.ones(512) * 300
    for i, p in enumerate(pixels): y += (2000 + i * 150) * np.exp(-.5 * ((x - p) / 1.1) ** 2)
    f['counts'] = y.tolist(); f['context'].update(grating=grating, center_nm=center)
    r = match_frame(f, [(w, 'Ne I', 100.) for w in wavelengths])
    assert r['coefficients'][0] == pytest.approx(-slope, abs=.001)
    assert r['matching_search']['nominal_nm_per_pixel'] == pytest.approx(slope, rel=.06)
