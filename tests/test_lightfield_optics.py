import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from app.devices.lightfield_optics import read_optics, apply_optics, ensure_output_route

class Experiment:
    def __init__(self):
        self.values = {'grating': 'G1', 'exit': 'FrontExit', 'center': 600.0}
    def Exists(self, key): return key in self.values
    def IsReadOnly(self, key): return False
    def GetValue(self, key): return self.values[key]
    def GetCurrentCapabilities(self, key): return {'grating': ['G1', 'G2'], 'exit': ['FrontExit', 'SideExit']}[key]
    def SetValue(self, key, value): self.values[key] = value

class LightFieldOpticsTests(unittest.TestCase):
    def setup_optics(self):
        exp = Experiment()
        exp.writes = []
        original = exp.SetValue
        def write(key, value):
            exp.writes.append((key, value))
            original(key, value)
        exp.SetValue = write
        return SimpleNamespace(experiment=exp, spectrometer_settings=SimpleNamespace(
            GratingSelected='grating', OpticalPortExitSelected='exit', GratingCenterWavelength='center'),
            wait_until_setting_writable=lambda key, **kwargs: None,
            wait_until_optics_stable=lambda **kwargs: None)

    def test_detector_switch_restores_front(self):
        setup = self.setup_optics()
        ensure_output_route(setup, 'side')
        ensure_output_route(setup, 'front')
        self.assertEqual(setup.experiment.values['exit'], 'FrontExit')
        self.assertEqual(len(setup.experiment.writes), 2)
        ensure_output_route(setup, 'front')
        self.assertEqual(len(setup.experiment.writes), 2)

    def test_per_frame_route_check_reads_values_without_capability_discovery(self):
        setup = self.setup_optics()
        setup.experiment.values['exit'] = 'SideExit'
        setup.experiment.GetCurrentCapabilities = lambda key: self.fail('capability discovery during acquisition')
        setup.experiment.IsReadOnly = Mock(side_effect=AssertionError('read-only query during acquisition'))
        result = ensure_output_route(setup, 'side', apply=False)
        self.assertEqual(result['wavelength_nm'], 600.)
        self.assertEqual(result['output_port'], 'SideExit')
        self.assertFalse(setup.experiment.writes)
        setup.experiment.values['exit'] = 'FrontExit'
        with self.assertRaisesRegex(RuntimeError, 'not selected'):
            ensure_output_route(setup, 'side', apply=False)
        setup.experiment.IsReadOnly.assert_not_called()

    def test_fixed_exit_requires_explicit_profile_and_never_writes(self):
        setup = self.setup_optics()
        del setup.experiment.values['exit']
        with self.assertRaisesRegex(RuntimeError, 'fixed'):
            ensure_output_route(setup, 'front')
        ensure_output_route(setup, 'fixed_front')
        self.assertFalse(setup.experiment.writes)

    def test_fixed_front_cannot_fulfil_side_route(self):
        setup = self.setup_optics()
        original = setup.experiment.GetCurrentCapabilities
        setup.experiment.GetCurrentCapabilities = lambda key: ['FrontExit'] if key == 'exit' else original(key)
        with self.assertRaisesRegex(RuntimeError, 'side'):
            ensure_output_route(setup, 'side')
        ensure_output_route(setup, 'fixed_front')
        self.assertFalse(setup.experiment.writes)

    def test_sdk_failure_is_not_a_fixed_exit(self):
        setup = self.setup_optics()
        setup.experiment.GetCurrentCapabilities = lambda key: (_ for _ in ()).throw(RuntimeError('offline'))
        with self.assertRaisesRegex(RuntimeError, 'read'):
            ensure_output_route(setup, 'fixed_front')
        self.assertFalse(setup.experiment.writes)

    def test_read_only_exit_never_queries_capabilities_or_writes(self):
        setup = self.setup_optics()
        setup.experiment.IsReadOnly = lambda key: key == 'exit'
        original = setup.experiment.GetCurrentCapabilities
        def capabilities(key):
            if key == 'exit':
                raise AssertionError('Read-only capability query would crash AddInProcess.exe')
            return original(key)
        setup.experiment.GetCurrentCapabilities = Mock(side_effect=capabilities)

        result = read_optics(setup)
        self.assertEqual(result['output_ports'], ['FrontExit'])
        self.assertEqual(result['output_port_capability'], 'single')
        self.assertFalse(result['output_flipper_present'])
        self.assertEqual(len(result['grating_infos']), 2)
        self.assertEqual(result['readback_errors'], {})
        ensure_output_route(setup, 'front')
        ensure_output_route(setup, 'fixed_front')
        apply_optics(setup, {'output_port': 'FrontExit'})
        with self.assertRaisesRegex(RuntimeError, 'side'):
            ensure_output_route(setup, 'side')
        with self.assertRaisesRegex(RuntimeError, 'conflicts'):
            ensure_output_route(setup, 'fixed_side')
        # Validate the whole request before moving even a writable grating.
        with self.assertRaises(ValueError):
            apply_optics(setup, {'grating': 'G2', 'output_port': 'SideExit'})
        self.assertFalse(setup.experiment.writes)
        self.assertTrue(all(call.args == ('grating',)
                            for call in setup.experiment.GetCurrentCapabilities.call_args_list))

    def test_read_only_grating_uses_current_value_without_capability_query(self):
        setup = self.setup_optics()
        setup.experiment.IsReadOnly = lambda key: True
        setup.experiment.GetCurrentCapabilities = Mock(side_effect=AssertionError('read-only capabilities'))
        result = apply_optics(setup, {'grating': 'G1'})
        self.assertEqual(result['grating_infos'], [{'index': 'G1', 'label': 'G1'}])
        self.assertFalse(setup.experiment.writes)
        with self.assertRaises(ValueError):
            apply_optics(setup, {'grating': 'G2'})
        setup.experiment.GetCurrentCapabilities.assert_not_called()

    def test_unknown_read_only_state_does_not_attempt_unsafe_query(self):
        for probe in (None, Mock(side_effect=RuntimeError('read-only status unavailable'))):
            with self.subTest(probe=probe):
                setup = self.setup_optics()
                setup.experiment.IsReadOnly = probe
                setup.experiment.GetCurrentCapabilities = Mock(side_effect=AssertionError('unchecked capabilities'))
                result = read_optics(setup)
                self.assertEqual(result['output_port'], 'FrontExit')
                self.assertEqual(result['output_port_capability'], 'unknown')
                self.assertIn('output_port', result['readback_errors'])
                with self.assertRaisesRegex(RuntimeError, 'Cannot read LightField output port'):
                    ensure_output_route(setup, 'fixed_front')
                with self.assertRaises((RuntimeError, TypeError)):
                    apply_optics(setup, {'output_port': 'FrontExit'})
                self.assertFalse(setup.experiment.writes)
                setup.experiment.GetCurrentCapabilities.assert_not_called()

    def test_discovers_and_applies_choices_with_readback(self):
        exp = Experiment()
        setup = SimpleNamespace(experiment=exp, spectrometer_settings=SimpleNamespace(
            GratingSelected='grating', OpticalPortExitSelected='exit', GratingCenterWavelength='center'),
            wait_until_setting_writable=lambda key, **kwargs: None,
            wait_until_optics_stable=lambda **kwargs: None,
            set_center_wavelength_when_ready=lambda value, **kwargs: exp.SetValue('center', value))
        self.assertEqual(read_optics(setup)['output_ports'], ['FrontExit', 'SideExit'])
        result = apply_optics(setup, {'grating': 'G2', 'output_port': 'SideExit', 'wavelength_nm': 750})
        self.assertEqual(result['grating'], 'G2')
        self.assertEqual(result['wavelength_nm'], 750)
        with self.assertRaises(ValueError):
            apply_optics(setup, {'grating': 'bad'})

    def _budget_probe(self, requested):
        setup = self.setup_optics()
        budgets = []
        setup.wait_until_setting_writable = lambda key, **kwargs: budgets.append(kwargs['timeout_s'])
        apply_optics(setup, requested)
        return budgets

    def test_grating_change_gets_turret_budget_other_changes_keep_15s(self):
        grating = self._budget_probe({'grating': 'G2'})
        self.assertGreater(grating[0], 85.)
        self.assertLessEqual(grating[0], 90.)
        self.assertLessEqual(self._budget_probe({'output_port': 'SideExit'})[0], 15.)

    def test_unchanged_grating_keeps_short_budget_and_explicit_timeout_wins(self):
        setup = self.setup_optics()
        seen = []
        setup.wait_until_setting_writable = lambda key, **kwargs: seen.append(kwargs['timeout_s'])
        apply_optics(setup, {'grating': 'G1', 'output_port': 'SideExit'})
        self.assertLessEqual(seen[0], 15.)
        seen.clear()
        apply_optics(setup, {'grating': 'G2'}, timeout_s=5.)
        self.assertLessEqual(seen[0], 5.)

    def test_slow_grating_move_beyond_15s_does_not_block_capture_guard(self):
        from unittest.mock import patch
        import app.devices.lightfield_optics as optics
        from app.lightfield_capture_guard import get_capture_guard
        setup = self.setup_optics()
        clock = [1000.]
        def stable(**kwargs):
            clock[0] += 40.  # a 40 s turret rotation, longer than the 15 s budget
        setup.wait_until_optics_stable = stable
        with patch.object(optics.time, 'monotonic', lambda: clock[0]):
            result = apply_optics(setup, {'grating': 'G2'})
            self.assertEqual(result['grating'], 'G2')
            clock[0] = 1000.
            setup.experiment.values['grating'] = 'G1'
            with self.assertRaisesRegex(TimeoutError, 'exceeded 15s'):
                apply_optics(setup, {'output_port': 'SideExit'}, timeout_s=15.)
        get_capture_guard(setup).check_available()  # A slow move never quarantines the guard.
