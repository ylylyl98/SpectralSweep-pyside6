"""ROI capture and wavelength alignment without the LightField SDK."""
import copy
from types import SimpleNamespace

import numpy as np
import pytest

from app.devices.lightfield_sensor import sensor_fingerprint
from tests.lightfield_sdk_stub import lightfield_test_module


@pytest.fixture
def adapter_class():
    lightfield_test_module()
    from app.devices.lf6_adapter import SpectrometerLF6

    return SpectrometerLF6


def snapshot(*, x=3, width=6, xbin=1, orientations=True):
    result = dict(selection='CustomRegions', sensor_width=30, sensor_height=100,
                  provider='Hardware', experiment='Custom spectrum', row_binning=100,
                  full_regions=[dict(x=0, y=0, width=30, height=100, x_binning=1, y_binning=1)],
                  regions=[dict(x=x, y=45, width=width, height=10, x_binning=xbin, y_binning=10)])
    if orientations:
        result.update(acquisition_orientation='Normal', calibration_orientation='Normal')
    result['fingerprint'] = sensor_fingerprint(result)
    return result


class Setup:
    def __init__(self, observed, frame, wavelengths, *, bound=True):
        self.observed = copy.deepcopy(observed)
        self.frame = np.asarray(frame)
        self.wavelengths = np.asarray(wavelengths)
        self.capture_calls = 0
        self.after_capture = self.after_axis = lambda: None
        if bound:
            self._sensor_intent = dict(mode='custom', snapshot=copy.deepcopy(observed),
                                       _verified_fingerprint=observed['fingerprint'])

    def read_sensor_snapshot(self):
        self.observed['fingerprint'] = sensor_fingerprint(self.observed)
        return copy.deepcopy(self.observed)

    def acquire_2d(self):
        self.capture_calls += 1
        self.after_capture()
        return self.frame.copy()

    def get_wavelength_calibration(self):
        self.after_axis()
        return self.wavelengths.copy()


def test_full_sensor_axis_is_cropped_at_custom_x_not_trimmed_from_zero(adapter_class):
    setup = Setup(snapshot(x=4), np.arange(6)[None, :], 100. + np.arange(30))
    wavelengths, counts = adapter_class(setup).acquire()
    np.testing.assert_array_equal(wavelengths, np.arange(104., 110.))
    np.testing.assert_array_equal(counts, np.arange(6))


def test_roi_coordinates_are_relative_to_the_verified_full_sensor_reference(adapter_class):
    observed = snapshot(x=9)
    observed['full_regions'][0]['x'] = 5
    observed['fingerprint'] = sensor_fingerprint(observed)
    setup = Setup(observed, np.zeros((1, 6)), 100. + np.arange(30))
    wavelengths, _ = adapter_class(setup).acquire()
    np.testing.assert_array_equal(wavelengths, np.arange(104., 110.))


@pytest.mark.parametrize('xbin,width,expected', [(3, 9, [16., 49., 100.]), (4, 8, [20.5, 72.5])])
def test_binned_custom_axis_uses_each_bins_sensor_column_center(adapter_class, xbin, width, expected):
    setup = Setup(snapshot(x=3, width=width, xbin=xbin), np.zeros((1, width // xbin)), np.arange(30.) ** 2)
    wavelengths, counts = adapter_class(setup).acquire()
    np.testing.assert_allclose(wavelengths, expected)
    assert counts.shape == (width // xbin,)


def test_roi_sized_sdk_axis_is_not_cropped_or_binned_twice(adapter_class):
    setup = Setup(snapshot(x=4, width=12, xbin=2, orientations=False), np.zeros((1, 6)), np.arange(800., 806.))
    wavelengths, _ = adapter_class(setup).acquire()
    np.testing.assert_array_equal(wavelengths, np.arange(800., 806.))


def test_common_full_width_custom_center_rows_needs_no_horizontal_mapping(adapter_class):
    setup = Setup(snapshot(x=0, width=30, orientations=False), np.ones((1, 30)), np.arange(30.))
    wavelengths, counts = adapter_class(setup).acquire()
    np.testing.assert_array_equal(wavelengths, np.arange(30.))
    assert counts.shape == (30,)


@pytest.mark.parametrize('shape', [(2, 6), (6, 1), (1, 7), (0,)])
def test_custom_frame_must_match_the_verified_single_output_row(adapter_class, shape):
    setup = Setup(snapshot(), np.zeros(shape), np.arange(30.))
    with pytest.raises(RuntimeError, match='expected one row.*no silent flattening'):
        adapter_class(setup).acquire()


@pytest.mark.parametrize('orientation', [None, 'FlippedHorizontally', 'RotatedClockwise'])
def test_unverified_horizontal_coordinates_cannot_publish_wavelength_labels(adapter_class, orientation):
    observed = snapshot()
    observed['acquisition_orientation'] = orientation
    observed['fingerprint'] = sensor_fingerprint(observed)
    setup = Setup(observed, np.zeros((1, 6)), np.arange(30.))
    with pytest.raises(RuntimeError, match='coordinates cannot be verified.*orientation'):
        adapter_class(setup).acquire()


@pytest.mark.parametrize('axis', [np.arange(29.), np.arange(31.), [1., 2.], [], [1., 2., np.nan, 4., 5., 6.]])
def test_unknown_or_nonfinite_axis_is_rejected_instead_of_tail_trimmed(adapter_class, axis):
    setup = Setup(snapshot(), np.zeros((1, 6)), axis)
    with pytest.raises(RuntimeError, match='unverified size/reference|unavailable/non-finite'):
        adapter_class(setup).acquire()


def test_custom_roi_outside_full_axis_reference_cannot_be_clipped_or_extrapolated(adapter_class):
    setup = Setup(snapshot(x=27), np.zeros((1, 6)), np.arange(30.))
    with pytest.raises(RuntimeError, match='outside the verified wavelength reference'):
        adapter_class(setup).acquire()


@pytest.mark.parametrize('when', ['before', 'capture', 'axis'])
def test_roi_or_orientation_drift_cannot_relabel_a_custom_capture(adapter_class, when):
    setup = Setup(snapshot(), np.zeros((1, 6)), np.arange(30.))

    def drift():
        setup.observed['calibration_orientation'] = 'FlippedHorizontally'

    if when == 'before': drift()
    elif when == 'capture': setup.after_capture = drift
    else: setup.after_axis = drift
    with pytest.raises(RuntimeError, match='fingerprint changed|changed during acquisition'):
        adapter_class(setup).acquire()
    assert setup.capture_calls == (0 if when == 'before' else 1)


def test_unbound_legacy_spectrum_retains_existing_trailing_axis_alignment(adapter_class):
    setup = Setup(snapshot(), np.arange(6)[None, :], np.arange(30.), bound=False)
    wavelengths, counts = adapter_class(setup).acquire()
    np.testing.assert_array_equal(wavelengths, np.arange(6.))
    np.testing.assert_array_equal(counts, np.arange(6))


def test_unbound_legacy_image_preserves_existing_image_alignment(adapter_class):
    setup = Setup(snapshot(), np.zeros((2, 6)), np.arange(30.), bound=False)
    wavelengths, image = adapter_class(setup).acquire()
    assert wavelengths.shape == (6,) and image.shape == (2, 6)


class FullSensorExperiment:
    Name = 'Full sensor spectrum'
    IsRunning = False
    IsUpdating = False

    def __init__(self):
        region = dict(x=0, y=0, width=1024, height=256, x_binning=1, y_binning=1)
        self.values = {
            'ReadoutControlRegionsOfInterestSelection': 'FullSensor',
            'ReadoutControlRegionsOfInterestResult': [region.copy()],
            'ReadoutControlRegionsOfInterestFullSensor': [region.copy()],
            'ReadoutControlRegionsOfInterestBinningProvider': 'Hardware',
            'ReadoutControlRegionsOfInterestLineSensorRowBinning': 256,
            'SensorInformationActiveAreaWidth': 1024,
            'SensorInformationActiveAreaHeight': 256,
            'AcquisitionOrientationResult': 'Normal',
            'WavelengthCalibrationOrientation': 'Normal',
        }
        self.axis = 550. + np.arange(1024) * .125
        self.image = np.arange(256. * 1024).reshape(256, 1024)
        self.report_frame_dimensions = True
        self.writes = []
        self.capture_calls = 0
        self.after_capture = self.after_axis = lambda: None

    def Exists(self, key):
        return key in self.values

    def GetValue(self, key):
        return self.values[key]

    def SetValue(self, key, value):
        self.writes.append((key, value))
        self.values[key] = value

    @property
    def SystemColumnCalibration(self):
        self.after_axis()
        return self.axis

    def Capture(self, frames):
        assert frames == 1
        self.capture_calls += 1
        self.after_capture()
        frame = SimpleNamespace(Format=None, GetData=self.image.ravel)
        if self.report_frame_dimensions:
            frame.Height, frame.Width = self.image.shape
        return SimpleNamespace(GetFrame=lambda *_: frame)


@pytest.fixture
def sdk_full_sensor(monkeypatch, adapter_class):
    lf6 = lightfield_test_module()
    setup = object.__new__(lf6.LF6Setup)
    setup.experiment = FullSensorExperiment()
    setup.application = SimpleNamespace(IsReady=True)
    # The common offline SDK stub exposes only a subset of settings. Let
    # the production wrapper read the rest from the simulated experiment.
    for key in setup.experiment.values:
        namespace = lf6.ExperimentSettings if 'Orientation' in key else lf6.CameraSettings
        monkeypatch.setattr(namespace, key, key, raising=False)
    setup.convert_buffer = lambda data, _format: np.asarray(data)
    sensor = setup.prepare_sensor_readout({'mode': 'full_sensor'})
    assert not sensor['changed']
    return setup.experiment, adapter_class(setup)


@pytest.mark.parametrize('sdk_shape', ['normal', 'transpose', 'no frame dimensions'])
def test_verified_full_sensor_preserves_every_pixel_and_uses_fresh_calibration(sdk_full_sensor, sdk_shape):
    experiment, adapter = sdk_full_sensor
    expected = experiment.image.copy()
    if sdk_shape == 'transpose':
        experiment.image = experiment.image.T
    elif sdk_shape == 'no frame dimensions':
        experiment.report_frame_dimensions = False
    adapter.calibration_wavelengths()  # Cache the old calibration.
    expected_axis = experiment.axis + 1.
    experiment.axis = np.append(expected_axis, [680., 681.])

    axis, image = adapter.acquire()

    assert axis.shape == (1024,) and image.shape == (256, 1024)
    np.testing.assert_array_equal(axis, expected_axis)
    np.testing.assert_array_equal(image, expected)
    assert experiment.writes == []


@pytest.mark.parametrize('bad_shape', [(1, 1024), (256, 1023), (512, 512)])
def test_verified_full_sensor_rejects_invalid_sdk_shape(sdk_full_sensor, bad_shape):
    experiment, adapter = sdk_full_sensor
    experiment.image = np.zeros(bad_shape)
    with pytest.raises(ValueError, match='Full-sensor frame shape.*verified'):
        adapter.acquire()
    assert experiment.writes == []


@pytest.mark.parametrize('missing_label', [None, np.nan, np.inf])
def test_verified_full_sensor_rejects_missing_or_nonfinite_wavelength_labels(sdk_full_sensor, missing_label):
    experiment, adapter = sdk_full_sensor
    if missing_label is None:
        experiment.axis = experiment.axis[:-1]
    else:
        experiment.axis[12] = missing_label
    with pytest.raises(ValueError, match='requires 1024 finite wavelength labels'):
        adapter.acquire()
    assert experiment.writes == []


@pytest.mark.parametrize('stage', ['before capture', 'during capture', 'during calibration'])
def test_verified_full_sensor_discards_capture_on_readout_drift(sdk_full_sensor, stage):
    experiment, adapter = sdk_full_sensor

    def drift():
        experiment.values['WavelengthCalibrationOrientation'] = 'FlippedHorizontally'

    if stage == 'before capture':
        drift()
    elif stage == 'during capture':
        experiment.after_capture = drift
    else:
        experiment.after_axis = drift
    with pytest.raises(RuntimeError, match='sensor settings changed during acquisition'):
        adapter.acquire()
    assert experiment.capture_calls == (0 if stage == 'before capture' else 1)
    assert experiment.writes == []


def test_verified_full_sensor_cannot_publish_frame_when_hardware_switches_to_bin_all(sdk_full_sensor):
    experiment, adapter = sdk_full_sensor

    def switch_to_bin_all():
        experiment.values['ReadoutControlRegionsOfInterestSelection'] = 'LineSensor'
        experiment.values['ReadoutControlRegionsOfInterestResult'][0]['y_binning'] = 256
        experiment.image = experiment.image.sum(axis=0, keepdims=True)

    experiment.after_capture = switch_to_bin_all
    with pytest.raises(RuntimeError, match='requires FullSensor readback'):
        adapter.acquire()
    assert experiment.capture_calls == 1
    assert experiment.writes == []


@pytest.mark.parametrize('key, drifted_value, error', [
    ('GratingCenterWavelength', 655., 'center_nm readback mismatch'),
    ('GratingSelected', '600', 'grating readback mismatch'),
])
def test_verified_full_sensor_discards_frame_on_optics_drift_during_calibration(
        sdk_full_sensor, key, drifted_value, error):
    experiment, adapter = sdk_full_sensor
    # Seed a verified recipe as it would stand immediately before capture.
    adapter.setup._acquisition_recipe = {'center_nm': 650., 'grating': '300'}
    experiment.values.update(GratingCenterWavelength=650., GratingSelected='300')

    def drift():
        experiment.values[key] = drifted_value
        experiment.axis += 5.

    experiment.after_axis = drift
    with pytest.raises(RuntimeError, match=error):
        adapter.acquire()
    assert experiment.capture_calls == 1
    assert experiment.writes == []
