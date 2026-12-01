from __future__ import annotations

import threading
import types
import unittest
from unittest import mock

import numpy as np

from app.devices.andor_adapter import (
    AndorConnectionOptions,
    AndorSDK2Setup,
    SpectrometerAndor,
)


class _FakeCamera:
    def __init__(self, module, index):
        self.module = module
        self.index = index
        self.snap_count = 0
        self.closed = False

    def _record(self, name):
        self.module.calls.append((name, threading.get_ident(), self.index))

    def get_device_info(self):
        self._record("get_device_info")
        return ("controller", self.module.models[self.index], self.module.serials[self.index])

    def get_detector_size(self):
        self._record("get_detector_size")
        return (4, 2)

    def get_pixel_size(self):
        self._record("get_pixel_size")
        return (25e-6, 25e-6)

    def set_temperature(self, value, enable_cooler=True):
        self._record("set_temperature")
        self.temperature = float(value)
        self.cooler = bool(enable_cooler)

    def get_temperature(self):
        self._record("get_temperature")
        return getattr(self, "temperature", -20.0)

    def get_temperature_status(self):
        return "stabilized" if getattr(self, "cooler", False) else "off"

    def get_temperature_setpoint(self):
        return getattr(self, "temperature", -20.0)

    def get_temperature_range(self):
        return (-100, 20)

    def is_cooler_on(self):
        return getattr(self, "cooler", False)

    def set_fan_mode(self, value):
        self._record("set_fan_mode")
        self.fan_mode = value
        return value

    def get_fan_mode(self):
        return getattr(self, "fan_mode", "full")

    def setup_shutter(self, value):
        self._record("setup_shutter")

    def set_cooler(self, on):
        self._record("set_cooler")
        self.cooler = bool(on)

    def set_exposure(self, value):
        self._record("set_exposure")
        self.exposure = float(value)

    def get_exposure(self):
        return getattr(self, "exposure", 1.0)

    def set_read_mode(self, value):
        self._record("set_read_mode")
        self.read_mode = value

    def get_read_mode(self):
        return getattr(self, "read_mode", "fvb")

    def get_roi(self):
        return getattr(self, "roi", (0, 4, 0, 2, 1, 1))

    def set_roi(self, hstart=0, hend=4, vstart=0, vend=2, hbin=1, vbin=1):
        self._record("set_roi")
        self.roi = (hstart, hend, vstart, vend, hbin, vbin)

    def snap(self, timeout):
        self._record("snap")
        self.snap_count += 1
        base = np.arange(8, dtype=float).reshape(2, 4)
        return base + (self.snap_count - 1) * 2.0

    def stop_acquisition(self):
        self._record("stop_acquisition")

    def clear_acquisition(self):
        self._record("clear_acquisition")

    def close(self):
        self._record("camera_close")
        self.closed = True


class _FakeSpectrograph:
    def __init__(self, module, index):
        self.module = module
        self.index = index

    def _record(self, name):
        self.module.calls.append((name, threading.get_ident(), self.index))

    def set_grating(self, value):
        self._record("set_grating")
        self.grating = int(value)
        return self.grating

    def get_grating(self):
        self._record("get_grating")
        return getattr(self, "grating", 1)

    def set_slit_width(self, side, width):
        self._record("set_slit_width")
        self.slit = (side, float(width))
        return float(width)

    def is_slit_present(self, side):
        return side == "input_side"

    def get_slit_width(self, side):
        return getattr(self, "slit", (side, 50e-6))[1]

    def set_wavelength(self, value):
        self._record("set_wavelength")
        self.wavelength = float(value)
        return self.wavelength

    def get_wavelength(self):
        self._record("get_wavelength")
        return getattr(self, "wavelength", 860e-9)

    def setup_pixels_from_camera(self, camera):
        self._record("setup_pixels_from_camera")

    def get_calibration(self):
        self._record("get_calibration")
        return np.array([1.0, 2.0, 3.0, 4.0]) * 1e-9

    def get_device_info(self):
        return ("SR-TEST",)

    def get_optical_parameters(self):
        return (0.5, 0.0, 0.0)

    def get_gratings_number(self):
        return 1

    def get_grating_info(self, grating):
        return (150.0, "1200", 0, 0)

    def get_wavelength_limits(self, grating):
        return (0.0, 2.5e-6)

    def is_shutter_present(self):
        return True

    def get_shutter(self):
        return getattr(self, "shutter", "closed")

    def set_shutter(self, value):
        self.shutter = value
        return value

    def is_flipper_present(self, flipper):
        return flipper == "output"

    def get_flipper_port(self, flipper):
        return getattr(self, "output_port", "direct")

    def set_flipper_port(self, flipper, port):
        self._record("set_flipper_port")
        self.output_port = port
        return port

    def close(self):
        self._record("spectrograph_close")


class _FakeAndorModule:
    serials = ("INGAAS-001", "SI-002")
    models = ("InGaAs", "Si CCD")

    def __init__(self):
        self.calls = []
        self.camera_opens = []

    def get_cameras_number_SDK2(self):
        self.calls.append(("camera_count", threading.get_ident(), None))
        return len(self.serials)

    def AndorSDK2Camera(self, idx, **kwargs):
        self.camera_opens.append((idx, dict(kwargs)))
        return _FakeCamera(self, idx)

    def ShamrockSpectrograph(self, idx):
        return _FakeSpectrograph(self, idx)


class AndorAdapterTests(unittest.TestCase):
    def test_every_shamrock_connection_sets_the_connect_slit_width(self):
        module = _FakeAndorModule()
        setup = AndorSDK2Setup(AndorConnectionOptions(camera_role="si", camera_serial="SI-002",
                                                      operation_timeout_s=2), andor_module=module)
        try:
            self.assertAlmostEqual(setup._spectrograph.get_slit_width("input_side"), 1000e-6)
            setup.disconnect_spectrograph()
            setup.reconnect_spectrograph()  # a fresh Shamrock starts at its own default
            self.assertAlmostEqual(setup._spectrograph.get_slit_width("input_side"), 1000e-6)
        finally:
            setup.close()

    def test_center_move_that_does_not_land_is_repeated(self):
        module = _FakeAndorModule()
        setup = AndorSDK2Setup(AndorConnectionOptions(camera_role="si", camera_serial="SI-002",
                                                      operation_timeout_s=2), andor_module=module)
        try:
            spec, moves = setup._spectrograph, []

            def flaky(value):  # the first command is accepted but the grating stays put
                moves.append(value)
                if len(moves) > 1:
                    spec.wavelength = float(value)

            spec.set_wavelength = flaky
            self.assertAlmostEqual(setup.apply_center_wavelength(720), 720)
            self.assertEqual(len(moves), 2)
        finally:
            setup.close()

    def test_center_only_checks_readback_on_owner_and_leaves_camera_and_output_unchanged(self):
        module = _FakeAndorModule()
        setup = AndorSDK2Setup(
            AndorConnectionOptions(camera_role="si", output_port="direct"), andor_module=module)
        self.addCleanup(setup.close)
        module.calls.clear()
        self.assertAlmostEqual(setup.apply_center_wavelength(720), 720)
        self.assertTrue(all(thread_id == setup._owner.ident for _, thread_id, _ in module.calls))
        names = [name for name, _, _ in module.calls]
        self.assertEqual([name for name in names if name.startswith("set_")], ["set_wavelength"])
        self.assertIn("get_wavelength", names)
        self.assertNotIn("snap", names)
        module.calls.clear()
        with self.assertRaisesRegex(ValueError, "outside its grating range"):
            setup.apply_center_wavelength(2600)
        self.assertNotIn("set_wavelength", [name for name, *_ in module.calls])
        setup._owner.call(lambda: setattr(setup._spectrograph, "output_port", "side"), timeout_s=2)
        module.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "direct output is not selected"):
            setup.apply_center_wavelength(730)
        self.assertFalse(any(name.startswith("set_") for name, *_ in module.calls))

    def test_single_camera_is_selected_by_model_despite_stale_index(self):
        for role, model in (("si", "DU420A-BEX2-DD"), ("ingaas", "DU490_17")):
            with self.subTest(role=role):
                module = _FakeAndorModule()
                module.models, module.serials = (model,), ("17029",)
                setup = AndorSDK2Setup(AndorConnectionOptions(
                    camera_role=role, camera_index=1, operation_timeout_s=2), andor_module=module)
                try:
                    self.assertEqual(setup.identity["camera_index"], 0)
                    self.assertEqual(setup.identity["camera_model"], model)
                finally:
                    setup.close()

    def test_camera_selection_does_not_depend_on_usb_order(self):
        for models in (("DU490_17", "DU420A"), ("DU420A", "DU490_17")):
            for role, expected_model in (("si", "DU420A"), ("ingaas", "DU490_17")):
                with self.subTest(models=models, role=role):
                    module = _FakeAndorModule()
                    module.models = models
                    setup = AndorSDK2Setup(AndorConnectionOptions(
                        camera_role=role, camera_index=0, operation_timeout_s=2), andor_module=module)
                    try:
                        self.assertEqual(setup.identity["camera_index"], models.index(expected_model))
                    finally:
                        setup.close()

    def test_wrong_type_unknown_model_and_ambiguous_models_require_correction(self):
        for models, serial, message in (
            (("DU490_17",), "", "No Si camera"),
            (("DU490_17",), "CAM-0", "InGaAs"),
            (("unrecognized",), "", "serial"),
            (("DU420A", "DU401A"), "", "Multiple Si"),
            (("DU4200",), "", "serial"),
        ):
            with self.subTest(models=models, serial=serial):
                module = _FakeAndorModule()
                module.models = models
                module.serials = tuple(f"CAM-{i}" for i in range(len(models)))
                with self.assertRaisesRegex(RuntimeError, message):
                    AndorSDK2Setup(AndorConnectionOptions(camera_role="si", camera_serial=serial,
                        operation_timeout_s=2), andor_module=module)
                self.assertFalse(any(name == "set_temperature" for name, *_ in module.calls))

    def test_serial_binding_can_select_unknown_model_and_disambiguate_same_type(self):
        for models in (("DU420A", "unrecognized"), ("DU420A", "DU401A")):
            with self.subTest(models=models):
                module = _FakeAndorModule()
                module.models = models
                setup = AndorSDK2Setup(AndorConnectionOptions(camera_role="si",
                    camera_serial="SI-002", camera_index=0, operation_timeout_s=2), andor_module=module)
                try:
                    self.assertEqual(setup.identity["camera_index"], 1)
                finally:
                    setup.close()

    def test_lab_serial_bindings_work_with_either_camera_alone(self):
        for role, model, serial in (("si", "unknown Si head", 19275),
                                    ("ingaas", "DU490_17", 17029)):
            with self.subTest(role=role):
                module = _FakeAndorModule()
                module.models, module.serials = (model,), (serial,)
                setup = AndorSDK2Setup(AndorConnectionOptions(camera_role=role,
                    camera_serial=str(serial), camera_index=1, operation_timeout_s=2), andor_module=module)
                try:
                    self.assertEqual(setup.identity["camera_serial"], str(serial))
                    self.assertEqual(setup.identity["camera_index"], 0)
                finally:
                    setup.close()

    def test_temperature_snapshot_is_read_only_and_skips_busy_camera(self):
        module, setup = self.make_setup()
        try:
            module.calls.clear()
            snapshot = setup.get_temperature_snapshot()
            self.assertEqual(snapshot, dict(temperature_c=-70.0, temperature_setpoint_c=-70.0,
                                            temperature_status="stabilized", cooler_on=True))
            self.assertTrue(all(name.startswith("get_") for name, *_ in module.calls))
            self.assertEqual({thread_id for _, thread_id, _ in module.calls},
                             {setup.identity["owner_thread_id"]})
            setup._busy.set()
            module.calls.clear()
            self.assertIsNone(setup.get_temperature_snapshot())
            self.assertEqual(module.calls, [])
        finally:
            setup._busy.clear()
            setup.close()

    def test_timed_out_temperature_job_does_not_queue_more_reads(self):
        _, setup = self.make_setup(operation_timeout_s=.1)
        release = threading.Event()
        original = setup._camera.get_temperature
        setup._camera.get_temperature = lambda: (release.wait(2), -70.0)[1]
        try:
            with self.assertRaises(TimeoutError):
                setup.get_temperature_snapshot()
            self.assertIsNone(setup.get_temperature_snapshot())
            self.assertEqual(setup._owner._jobs.qsize(), 0)
        finally:
            release.set()
            setup._camera.get_temperature = original
            setup.close()

    def make_setup(self, **changes):
        module = _FakeAndorModule()
        values = {
            "camera_role": "si",
            "camera_index": 0,
            "camera_serial": "SI-002",
            "spectrograph_index": 0,
            "temperature_c": -70.0,
            "cooler_on_connect": True,
            "grating": 1,
            "slit_width_um": 50.0,
            "invert_wavelength_axis": True,
            "operation_timeout_s": 2.0,
        }
        values.update(changes)
        return module, AndorSDK2Setup(
            AndorConnectionOptions(**values), andor_module=module
        )

    def test_spectrograph_disconnect_preserves_cold_camera_and_can_reconnect(self):
        module, setup = self.make_setup()
        try:
            camera = setup._camera
            module.calls.clear()
            setup.disconnect_spectrograph()
            self.assertIn("spectrograph_close", [name for name, *_ in module.calls])
            self.assertIsNone(setup._spectrograph)
            self.assertIs(setup._camera, camera)
            self.assertFalse(camera.closed)
            self.assertTrue(camera.cooler)
            self.assertEqual(setup.get_temperature(), -70.0)
            setup.disconnect_spectrograph()  # idempotent
            setup.reconnect_spectrograph()
            self.assertIsNotNone(setup._spectrograph)
            self.assertIs(setup._camera, camera)
            self.assertTrue(camera.cooler)
            names = [name for name, *_ in module.calls]
            self.assertNotIn("set_cooler", names)
            self.assertNotIn("set_temperature", names)
            self.assertNotIn("camera_close", names)
            self.assertEqual({tid for _, tid, _ in module.calls},
                             {setup.identity["owner_thread_id"]})
        finally:
            setup.close()

    def test_spectrograph_reconnect_failure_preserves_camera(self):
        _, setup = self.make_setup()
        try:
            setup.disconnect_spectrograph()
            with mock.patch.object(setup, "_open_shamrock", side_effect=RuntimeError("USB unavailable")):
                with self.assertRaisesRegex(RuntimeError, "USB unavailable"):
                    setup.reconnect_spectrograph()
            self.assertIsNone(setup._spectrograph)
            self.assertFalse(setup._camera.closed)
            self.assertTrue(setup._camera.cooler)
            self.assertEqual(setup.get_temperature(), -70.0)
        finally:
            setup.close()

    def test_serial_selection_configuration_and_identity(self):
        module, setup = self.make_setup()
        try:
            self.assertEqual(setup.identity["camera_index"], 1)
            self.assertEqual(setup.identity["camera_serial"], "SI-002")
            self.assertEqual(setup.identity["camera_role"], "si")
            # Identification probes must not switch a cooler off ("off") or on
            # (None); pylablib leaves the cooler alone for a numeric setpoint.
            for probe in module.camera_opens[:2]:
                self.assertEqual(probe[1]["temperature"], -70.0)
                self.assertEqual(probe[1]["fan_mode"], "full")
            self.assertEqual(module.camera_opens[-1][1]["temperature"], -70.0)
            setup.configure_for_acquisition(
                center_nm=1210.0, exposure_ms=250.0, frames=2
            )
            self.assertEqual(setup.get_temperature(), -70.0)
            owner_ids = {thread_id for _, thread_id, _ in module.calls}
            self.assertEqual(owner_ids, {setup.identity["owner_thread_id"]})
            self.assertNotIn(threading.get_ident(), owner_ids)
        finally:
            setup.close()

    def test_acquire_averages_frames_and_spatial_rows(self):
        _, setup = self.make_setup()
        adapter = SpectrometerAndor(setup)
        try:
            adapter.configure_for_acquisition(
                center_nm=1210.0, exposure_ms=100.0, frames=2
            )
            wavelengths, counts = adapter.acquire()
            np.testing.assert_allclose(wavelengths, [4.0, 3.0, 2.0, 1.0])
            # Frame mean adds 1; spatial mean of rows [0..3] and [4..7] adds 2.
            np.testing.assert_allclose(counts, [3.0, 4.0, 5.0, 6.0])
        finally:
            setup.close()

    def test_full_sensor_acquisition_preserves_two_dimensions(self):
        _, setup = self.make_setup(invert_wavelength_axis=False)
        try:
            setup.configure_for_acquisition(
                center_nm=800.0, exposure_ms=50.0, frames=1
            )
            setup.change_roi_FullSensor()
            frame = setup.acquire_2d()
            self.assertEqual(frame.shape, (2, 4))
            np.testing.assert_allclose(setup.get_wavelength_calibration(), [1, 2, 3, 4])
        finally:
            setup.close()

    def test_missing_configured_serial_fails_closed(self):
        module = _FakeAndorModule()
        with self.assertRaisesRegex(RuntimeError, "was not found"):
            AndorSDK2Setup(
                AndorConnectionOptions(
                    camera_role="si",
                    camera_serial="MISSING",
                    operation_timeout_s=2.0,
                ),
                andor_module=module,
            )

    def test_stored_calibration_is_cached_until_optics_change(self):
        module, setup = self.make_setup()
        try:
            setup.configure_for_acquisition(
                center_nm=1210.0, exposure_ms=100.0, frames=1
            )
            reads_after_configure = sum(
                name == "get_calibration" for name, *_ in module.calls
            )
            setup.get_wavelength_calibration()
            setup.get_wavelength_calibration()
            self.assertEqual(
                sum(name == "get_calibration" for name, *_ in module.calls),
                reads_after_configure,
            )

            setup.apply_controls({"wavelength_nm": 1220.0})
            self.assertEqual(
                sum(name == "get_calibration" for name, *_ in module.calls),
                reads_after_configure + 1,
            )
        finally:
            setup.close()

    def test_control_snapshot_reports_verified_hardware_and_stored_calibration(self):
        _, setup = self.make_setup()
        try:
            snapshot = setup.apply_controls(
                {
                    "wavelength_nm": 1220.0,
                    "grating": 1,
                    "input_slit_width_um": 75.0,
                    "shutter_mode": "opened",
                    "output_port": "side",
                    "temperature_setpoint_c": -65.0,
                    "cooler_on": True,
                    "fan_mode": "low",
                }
            )
            self.assertAlmostEqual(snapshot["wavelength_nm"], 1220.0)
            self.assertEqual(snapshot["grating"], 1)
            self.assertAlmostEqual(snapshot["input_slit_width_um"], 75.0)
            self.assertEqual(snapshot["shutter_mode"], "opened")
            self.assertEqual(snapshot["output_port"], "side")
            self.assertTrue(snapshot["cooler_on"])
            self.assertEqual(snapshot["fan_mode"], "low")
            self.assertEqual(snapshot["calibration_pixel_count"], 4)
            self.assertEqual(
                snapshot["calibration_source"], "Shamrock stored coefficients"
            )
        finally:
            setup.close()

    def test_si_image_roi_and_binning_survive_acquisition_mode_transition(self):
        _, setup = self.make_setup()
        try:
            snapshot = setup.apply_controls(
                {
                    "read_mode": "image",
                    "roi_hstart": 0,
                    "roi_hend": 4,
                    "roi_vstart": 0,
                    "roi_vend": 2,
                    "horizontal_binning": 2,
                    "vertical_binning": 1,
                }
            )
            self.assertEqual(snapshot["roi"], (0, 4, 0, 2, 2, 1))

            setup.configure_for_acquisition(
                center_nm=1210.0, exposure_ms=100.0, frames=1
            )
            setup.change_roi_FullSensor()
            self.assertEqual(
                setup.get_control_snapshot(include_calibration=False)["roi"],
                (0, 4, 0, 2, 2, 1),
            )
        finally:
            setup.close()

    def test_cold_camera_closes_and_reopens_with_its_connection_profile(self):
        module, setup = self.make_setup()
        try:
            self.assertEqual(setup.get_temperature(), -70.0)
            module.calls.clear()
            setup.close()
            calls = [name for name, *_ in module.calls]
            self.assertIn("spectrograph_close", calls)
            self.assertIn("camera_close", calls)
            self.assertNotIn("get_temperature", calls)
            self.assertNotIn("set_temperature", calls)
            self.assertNotIn("set_cooler", calls)
        finally:
            setup.close()
        reopened = AndorSDK2Setup(setup.options, andor_module=module)
        try:
            snapshot = reopened.get_temperature_snapshot()
            self.assertTrue(snapshot["cooler_on"])
            self.assertEqual(snapshot["temperature_c"], -70.0)
        finally:
            reopened.close()

    def test_shamrock_decode_failure_retries_with_raw_device_count(self):
        module = _FakeAndorModule()
        real_constructor = module.ShamrockSpectrograph
        attempts = 0

        def flaky_constructor(idx):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise UnicodeDecodeError("charmap", b"\x90", 0, 1, "invalid")
            return real_constructor(idx)

        module.ShamrockSpectrograph = flaky_constructor
        module.ShamrockSpectrograph.__module__ = "fake_shamrock_implementation"

        class _TempOpen:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        implementation = types.SimpleNamespace(
            get_spectrographs_number=lambda: 0,
            libctl=types.SimpleNamespace(temp_open=lambda: _TempOpen()),
            lib=types.SimpleNamespace(ShamrockGetNumberDevices=lambda: 7),
        )
        with mock.patch(
            "app.devices.andor_adapter.importlib.import_module",
            return_value=implementation,
        ):
            setup = AndorSDK2Setup(
                AndorConnectionOptions(operation_timeout_s=2.0),
                andor_module=module,
            )
        try:
            self.assertEqual(attempts, 2)
            self.assertIn(
                "opened configured spectrograph index 0 directly",
                setup.identity["connection_warnings"][0],
            )
        finally:
            setup.close()


if __name__ == "__main__":
    unittest.main()
