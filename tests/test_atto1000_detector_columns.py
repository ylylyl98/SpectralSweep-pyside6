"""attoDRY1000: PIXIS | InGaAs loop columns, measured one detector after the other."""
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pandas as pd
import pytest
from PySide6.QtWidgets import QApplication

from tests.test_atto1000_scan_station import _Fakes
from tests.test_winusb_ingaas import Bridge, Optics, backend
from ui import presets_panel as panel
from utils.config import ATTO1000_STATION_ID, cfg

COLUMN = panel._ANDOR_COLUMN
SETUP = 'Measurement setup'


@pytest.fixture(scope='module', autouse=True)
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def atto1000(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', ATTO1000_STATION_ID)


def frame(rows):
    return panel._normalize_loop(pd.DataFrame(
        [dict(Enable=True, Parameter=p, Values=v, Group=g) for p, v, g in rows]))


def batch():
    return panel._normalize_batch(panel._DEFAULT_BATCH)


def per_detector_loop(setup_group=3, setups='PIXIS, WinSpec', ingaas_center=True):
    rows = [
        ('Exposure Time (ms)', '50, 200', 1),
        ('InGaAs Exposure Time (ms)', '1000, 2000', 1),
        ('Stage Position', '0, 1', 1),
        ('Center Wavelength (nm)', '650', 2),
    ]
    if ingaas_center:
        rows.append(('InGaAs Center Wavelength (nm)', '1300', 2))
    rows.append((SETUP, setups, setup_group))
    return frame(rows)


def plan(loop, order=None):
    return panel._resolve_execution_plan(
        loop, batch(), mode='Customized', acquisition_grouping='loop_first', execution_order=order)[3]


def setups(schedule):
    return [panel._setup_backend(task['ctx'][SETUP]) for task in schedule]


# ── plan expansion ────────────────────────────────────────────────────────────

def test_each_detector_gets_its_own_column_values_zipped_with_the_stage():
    schedule = plan(per_detector_loop())
    seen = {(ctx[SETUP], ctx['Exposure Time (ms)'], ctx['Center Wavelength (nm)'], ctx['Stage Position'])
            for ctx in (task['ctx'] for task in schedule)}
    assert seen == {('lightfield', 50, 650, 0), ('lightfield', 200, 650, 1),
                    ('winspec_ingaas', 1000, 1300, 0), ('winspec_ingaas', 2000, 1300, 1)}
    assert not [key for task in schedule for key in task['ctx'] if key.startswith('InGaAs')]


def test_empty_ingaas_cell_uses_the_pixis_values():
    schedule = plan(per_detector_loop(ingaas_center=False))
    ingaas = [task['ctx'] for task in schedule if task['ctx'][SETUP] == 'winspec_ingaas']
    assert {(ctx['Center Wavelength (nm)'], ctx['Exposure Time (ms)']) for ctx in ingaas} == {(650, 1000), (650, 2000)}
    loop = frame([('Exposure Time (ms)', '50, 200', 1), (SETUP, 'PIXIS, WinSpec', 2)])
    contexts = [task['ctx'] for task in plan(loop)]
    assert [(c[SETUP], c['Exposure Time (ms)']) for c in contexts[:4:2]] == [('lightfield', 50), ('winspec_ingaas', 50)]


def test_resolver_leaves_other_contexts_untouched():
    ctx = {SETUP: 'lightfield', 'Exposure Time (ms)': 10}
    assert panel._resolve_sequential_detector_ctx(ctx) is ctx
    resolved = panel._resolve_sequential_detector_ctx(
        {SETUP: 'winspec_ingaas', 'Exposure Time (ms)': 10, 'InGaAs Exposure Time (ms)': 99})
    assert resolved == {SETUP: 'winspec_ingaas', 'Exposure Time (ms)': 99}


def test_legacy_plan_sequence_is_resolved_too():
    sequence, _, _ = panel._build_plan(per_detector_loop(), batch(), 'Customized')
    assert not [key for ctx in sequence for key in ctx if key.startswith('InGaAs')]
    assert {ctx['Exposure Time (ms)'] for ctx in sequence if ctx[SETUP] == 'winspec_ingaas'} == {1000, 2000}


# ── execution order and exit switches ─────────────────────────────────────────

@pytest.mark.parametrize('setup_group', [0, 3, 9])
def test_default_plan_runs_one_detector_then_the_other_with_one_switch(setup_group):
    schedule = plan(per_detector_loop(setup_group=setup_group))
    order = setups(schedule)
    half = len(order) // 2
    assert order == ['lightfield'] * half + ['winspec_ingaas'] * half and half
    assert panel._count_setup_switches(schedule) == 1


def test_explicit_order_gives_one_switch_per_outer_value():
    loop = frame([('Stage Position', '0, 1, 2', 1), (SETUP, 'PIXIS, WinSpec', 2)])
    outer_stage = [{'kind': 'group', 'id': 'group:1'}, {'kind': 'group', 'id': 'group:2'},
                   {'kind': 'conditions'}, {'kind': 'points'}]
    schedule = plan(loop, outer_stage)
    # P I | P I | P I: a change inside each of the 3 outer values plus 2 changes between them.
    assert panel._count_setup_switches(schedule) == 5
    assert [task['ctx']['Stage Position'] for task in schedule][::len(schedule) // 6] == [0, 0, 1, 1, 2, 2]
    setup_outer = [outer_stage[1], outer_stage[0], *outer_stage[2:]]
    assert panel._count_setup_switches(plan(loop, setup_outer)) == 1
    # The default needs no explicit order and also gives a single switch.
    assert panel._count_setup_switches(plan(loop)) == 1


def test_setup_inside_gate_points_is_rejected():
    loop = frame([('Stage Position', '0, 1', 1), (SETUP, 'PIXIS, WinSpec', 2)])
    inside = [{'kind': 'group', 'id': 'group:1'}, {'kind': 'conditions'}, {'kind': 'points'},
              {'kind': 'group', 'id': 'group:2'}]
    with pytest.raises(ValueError, match='cannot be placed inside Gate points'):
        plan(loop, inside)
    between = [{'kind': 'group', 'id': 'group:1'}, {'kind': 'conditions'},
               {'kind': 'group', 'id': 'group:2'}, {'kind': 'points'}]
    assert panel._count_setup_switches(plan(loop, between)) >= 1


def test_single_detector_setup_keeps_the_table_order():
    loop = frame([('Stage Position', '0, 1', 1), (SETUP, 'PIXIS', 2)])
    groups = panel._loop_group_combinations(loop, 'Customized')
    assert [group['group'] for group in groups] == [1, 2]
    both = panel._loop_group_combinations(frame([('Stage Position', '0, 1', 1), (SETUP, 'PIXIS, WinSpec', 2)]),
                                          'Customized')
    assert [group['group'] for group in both] == [2, 1]


# ── validation ────────────────────────────────────────────────────────────────

def test_ingaas_parameters_need_both_detectors_in_the_setup_row():
    message = 'InGaAs loop parameters require a Measurement setup row with both PIXIS and WinSpec.'
    for loop in (frame([('InGaAs Exposure Time (ms)', '10', 1)]),
                 frame([('InGaAs Exposure Time (ms)', '10', 1), (SETUP, 'PIXIS', 2)]),
                 frame([('InGaAs Exposure Time (ms)', '10', 1), (SETUP, 'WinSpec', 2)])):
        with pytest.raises(ValueError, match=message.replace('.', r'\.')):
            panel._loop_group_combinations(loop, 'Customized')


def test_ingaas_parameters_are_only_valid_on_attodry1000(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', 'default')
    with pytest.raises(ValueError, match='only available on the attoDRY1000 station'):
        panel._loop_group_combinations(per_detector_loop(), 'Customized')


def test_ingaas_parameters_cannot_join_a_pixis_andor_setup():
    loop = frame([('InGaAs Exposure Time (ms)', '10', 1), (SETUP, 'PIXIS + Andor InGaAs, WinSpec', 2)])
    with pytest.raises(ValueError, match='cannot be combined with a PIXIS \\+ Andor setup'):
        panel._loop_group_combinations(loop, 'Customized')


def test_ingaas_values_are_checked():
    for value in ('0', '-5', 'x'):
        with pytest.raises(ValueError):
            panel._loop_group_combinations(
                frame([('InGaAs Exposure Time (ms)', value, 1), (SETUP, 'PIXIS, WinSpec', 2)]), 'Customized')
    with pytest.raises(ValueError, match='positive integers'):
        panel._loop_group_combinations(
            frame([('InGaAs Accumulations (EPF)', '1.5', 1), (SETUP, 'PIXIS, WinSpec', 2)]), 'Customized')


# ── loop table ────────────────────────────────────────────────────────────────

def ingaas_records():
    # A saved recipe keeps the InGaAs records after all base records.
    return [dict(Enable=True, Parameter=p, Values=v, Group=g) for p, v, g in [
        (SETUP, 'PIXIS, WinSpec', 3),
        ('Exposure Time (ms)', '50, 200', 1),
        ('Stage Position', '0, 1', 1),
        ('Center Wavelength (nm)', '650', 2),
        ('InGaAs Exposure Time (ms)', '1000, 2000', 1),
        ('InGaAs Center Wavelength (nm)', '1300', 2),
    ]]


def make_panel(records=None):
    result = panel.PresetsPanel()
    state = result.capture_session_state()
    state.update(draft_loop=records if records is not None else ingaas_records(),
                 loop_mode='Customized', loop_run_selections=[])
    result.restore_session_state(state)
    return result


@pytest.fixture
def widget():
    result = make_panel()
    yield result
    result.close()


def parameters(table):
    return [table.cellWidget(row, 1).currentData() for row in range(table.rowCount())]


def test_both_detectors_show_pixis_and_ingaas_columns(widget):
    table = widget._loop_table
    assert parameters(table) == [SETUP, 'Exposure Time (ms)', 'Stage Position',
                                 'Center Wavelength (nm)']
    assert not table.isColumnHidden(COLUMN)
    assert table.horizontalHeaderItem(2).text() == 'PIXIS'
    assert table.horizontalHeaderItem(COLUMN).text() == 'InGaAs'
    assert table.item(1, COLUMN).text() == '1000, 2000' and table.item(3, COLUMN).text() == '1300'
    assert table.item(0, COLUMN).text() == '—'
    assert table.item(2, COLUMN).text() == panel._SHARED_VALUE_TEXT
    assert table.item(1, 2).text() == '50, 200'


def test_empty_ingaas_cell_explains_itself(widget):
    table = widget._loop_table
    table.item(1, COLUMN).setText('')
    assert 'InGaAs uses the PIXIS values' in table.item(1, COLUMN).toolTip()
    assert not [issue for issue in widget._draft_validation_issues() if 'enter the Andor value' in issue]
    stored = dict(zip(*[panel._read_loop_table(table)[name] for name in ('Parameter', 'Values')]))
    assert 'InGaAs Exposure Time (ms)' not in stored


def test_ingaas_records_round_trip_through_the_table(widget):
    table = widget._loop_table
    result = panel._normalize_loop(panel._read_loop_table(table)).reset_index(drop=True)
    expected = panel._canonical_loop_order(panel._normalize_loop(pd.DataFrame(ingaas_records())))
    assert result.equals(expected)
    stored = dict(zip(result.Parameter, result.Values))
    assert stored['InGaAs Exposure Time (ms)'] == '1000, 2000'
    assert stored['InGaAs Center Wavelength (nm)'] == '1300'
    panel._populate_loop_table(table, result)
    again = panel._normalize_loop(panel._read_loop_table(table)).reset_index(drop=True)
    assert again.equals(result)
    assert not any(name.startswith('Andor ') for name in again.Parameter)


@pytest.mark.parametrize('value', ['PIXIS', 'WinSpec'])
def test_one_detector_hides_the_extra_column(widget, value):
    table = widget._loop_table
    table.item(0, 2).setText(value)
    assert table.isColumnHidden(COLUMN)
    assert table.horizontalHeaderItem(2).text() == 'Values'
    assert not any(str(name).startswith('InGaAs ') for name in panel._read_loop_table(table).Parameter)
    table.item(0, 2).setText('PIXIS, WinSpec')
    assert not table.isColumnHidden(COLUMN)
    assert table.horizontalHeaderItem(2).text() == 'PIXIS'


def test_no_setup_row_hides_the_extra_column():
    result = make_panel([r for r in ingaas_records() if not r['Parameter'].startswith(('InGaAs', SETUP))])
    try:
        assert result._loop_table.isColumnHidden(COLUMN)
        assert result._loop_table.horizontalHeaderItem(2).text() == 'Values'
    finally:
        result.close()


def test_default_station_does_not_show_the_extra_column(monkeypatch):
    monkeypatch.setattr(cfg.lf6, 'station_id', 'default')
    result = make_panel([r for r in ingaas_records() if not r['Parameter'].startswith('InGaAs')])
    try:
        assert result._loop_table.isColumnHidden(COLUMN)
        assert result._loop_table.horizontalHeaderItem(2).text() == 'Values'
    finally:
        result.close()


# ── estimate ──────────────────────────────────────────────────────────────────

def test_estimate_includes_the_exit_switch_allowance():
    schedule = plan(per_detector_loop())
    boundaries = panel._exit_switch_boundaries(schedule)
    assert len(boundaries) == panel._count_setup_switches(schedule) == 1
    total = sum(max(int(t['row'].get('repeat', 1) or 1), 1) * panel._sweep_point_count(t['row']) for t in schedule)
    assert 0 < boundaries[0] < total
    allowance = panel._EXIT_SWITCH_ALLOWANCE_S
    assert allowance == 20.0
    assert panel._exit_switch_allowance_s(boundaries, 0) == allowance
    assert panel._exit_switch_allowance_s(boundaries, boundaries[0]) == allowance
    assert panel._exit_switch_allowance_s(boundaries, boundaries[0] + 1) == 0

    from app.run_time_estimate import RunTimeEstimate
    now = [0.0]
    estimate = RunTimeEstimate(clock=lambda: now[0])
    estimate.start(0, 10)
    now[0] = 10.0
    estimate.observe(2, 10)
    plain = estimate.snapshot().remaining_seconds
    estimate.set_extra_seconds(lambda done: allowance)
    assert estimate.snapshot().remaining_seconds == pytest.approx(plain + allowance)


def test_megasweep_estimate_counts_detector_changes_between_conditions():
    from app.optical_station import EXIT_SWITCH_ALLOWANCE_S
    from ui.megasweep_panel import MegaSweepPanel, OpticalCondition

    class Timing:
        ramp_step = staticmethod(lambda: 1.0)
        step_delay_s = staticmethod(lambda: 1.0)
        settle = staticmethod(lambda: 0.0)
        extra_overhead_s = staticmethod(lambda: 0.0)

    class Pair:
        andor_backend = None

    fake = type('Fake', (), {'_timing_widget': Timing, '_pair_controls': Pair})()
    conditions = [OpticalCondition(True, name, 900, 1000, 1, backend)
                  for name, backend in (('a', 'lightfield'), ('b', 'winspec_ingaas'), ('c', 'lightfield'))]
    estimate = MegaSweepPanel._estimate_duration_s
    base = estimate(fake, [{}], [OpticalCondition(True, 'x', 900, 1000, 1, 'lightfield')] * 3)
    assert estimate(fake, [{}], conditions) == pytest.approx(base + 2 * EXIT_SWITCH_ALLOWANCE_S)


# ── temperature before the plan ───────────────────────────────────────────────

class ReadBridge(Bridge):
    supports_temperature_readout = True
    programs_temperature_setpoint = True
    _session_id = 'session-1'

    def __init__(self, reading):
        super().__init__()
        self.reading, self.reads = reading, 0

    def read_temperature(self, **_kwargs):
        self.reads += 1
        if self.reading is None:
            return None
        return {'temperature_protocol': 1, 'temperature_setpoint_c': -100.0, **self.reading}


WARM = {'state': 'unlocked', 'temperature_c': -40.0}
COLD = {'state': 'locked', 'temperature_c': -100.0}


def local_setup(monkeypatch, reading, policy=None):
    module = backend()
    if policy is not None:
        monkeypatch.setattr(cfg.lf6, 'local_winusb_temperature_policy', policy, raising=False)
    route = lambda *_a, **_k: {'wavelength_nm': 1300, 'output_port': 'SideExit', 'grating': '300'}
    monkeypatch.setattr(module, 'ensure_output_route', route)
    monkeypatch.setattr(module, 'read_optics', route)
    bridge = ReadBridge(reading)
    return module, module.LocalWinUSBSetup(Optics(), bridge=bridge), bridge


def test_warm_detector_blocks_scan_start_under_locked_at_setpoint(monkeypatch):
    module, setup, bridge = local_setup(monkeypatch, WARM)
    assert setup.identity['temperature_policy'] == 'locked_at_setpoint'
    with pytest.raises(module.TemperatureGateBlocked, match='Detector is not cold: .*unlocked at -40.0 C'):
        setup.require_cold_for_scan()
    assert bridge.calls == 0 and bridge.reads == 1


def test_manual_warm_override_does_not_relax_the_scan_check(monkeypatch):
    module, setup, _ = local_setup(monkeypatch, WARM)
    assert setup.set_manual_temperature_override(True) is True
    with pytest.raises(module.TemperatureGateBlocked):
        setup.require_cold_for_scan()


def test_cold_detector_passes(monkeypatch):
    _, setup, _ = local_setup(monkeypatch, COLD)
    setup.require_cold_for_scan()


@pytest.mark.parametrize('policy, reading', [('monitor_only', WARM), ('locked_at_setpoint', None)])
def test_check_does_nothing_under_monitor_only_or_without_a_readback(monkeypatch, policy, reading):
    _, setup, bridge = local_setup(monkeypatch, reading, policy)
    setup.require_cold_for_scan()   # monitor_only, or the detector has no open native session
    if policy == 'monitor_only':
        assert bridge.reads == 0


def test_check_does_nothing_when_the_release_does_not_program_the_target(monkeypatch):
    module = backend()
    route = lambda *_a, **_k: {'wavelength_nm': 1300, 'output_port': 'SideExit', 'grating': '300'}
    monkeypatch.setattr(module, 'ensure_output_route', route)
    monkeypatch.setattr(module, 'read_optics', route)
    bridge = ReadBridge(WARM)
    bridge.programs_temperature_setpoint = False
    setup = module.LocalWinUSBSetup(Optics(), bridge=bridge)
    assert 'temperature_policy' not in setup.identity
    setup.require_cold_for_scan()
    assert bridge.reads == 0


def test_busy_detector_is_not_read(monkeypatch):
    _, setup, bridge = local_setup(monkeypatch, WARM)
    assert setup._operation.acquire(blocking=False)
    try:
        setup.require_cold_for_scan()
    finally:
        setup._operation.release()
    assert bridge.reads == 0


def test_worker_reports_a_warm_ingaas_as_a_failed_setup_preparation(monkeypatch):
    fakes = _Fakes(monkeypatch)

    class Warm(Exception):
        pass

    def warm():
        raise Warm('Detector is not cold: controller reports unlocked at -40.0 C; scan requires the detector at -100.0 C')

    fakes.local.require_cold_for_scan = warm
    request = fakes.prepare('winspec_ingaas')
    assert 'Setup preparation failed' in str(request['error']) and 'not cold' in str(request['error'])
    assert 'result' not in request
    # PIXIS has no such check.
    assert 'error' not in fakes.prepare('lightfield')


def test_worker_runs_the_cold_check_after_configuring_the_local_detector(monkeypatch):
    fakes = _Fakes(monkeypatch)
    fakes.local.require_cold_for_scan = lambda: fakes.log.append(('cold-check',))
    assert 'error' not in fakes.prepare('winspec_ingaas')
    events = [event[0] for event in fakes.log]
    assert events.index('cold-check') > events.index('configure')


# ── run: values that loop in their own group ──────────────────────────────────

@pytest.mark.parametrize('order', [
    ['group:1', 'group:2', 'conditions', 'points'],
    ['group:2', 'group:1', 'conditions', 'points'],
])
def test_run_uses_each_detectors_exposure_when_it_loops_apart_from_the_setup(tmp_path, monkeypatch, order):
    import threading
    from types import SimpleNamespace

    from tests import test_smu_resilience as fixtures
    from tests.test_dual_gate_multi_setup import Detector, Device, batch as run_batch

    loop = frame([('Exposure Time (ms)', '50, 200', 1), ('InGaAs Exposure Time (ms)', '1000, 2000', 1),
                  (SETUP, 'PIXIS, WinSpec', 2)])
    conditions = run_batch()
    sequence, rows, _ = panel._build_plan(loop, conditions, 'Customized')
    schedule = panel._build_nested_execution_schedule(loop, conditions, mode='Customized', execution_order=order)
    events = []
    device = Device(events)
    detector = Detector(events, device)
    metadata = fixtures.SMUResilienceTests._run_meta()
    metadata.update(initial_voltage_settle_s=0., voltage_settle_s=0.)
    worker = panel._RunWorker(
        sequence, rows, lf6_ctrl=detector, smu_ctrl=SimpleNamespace(is_connected=True, device=device),
        out_dir=tmp_path, run_meta=metadata, filename_parts=['center', 'exposure'],
        stop_event=threading.Event(), acquisition_schedule=schedule)
    result = []
    worker.finished.connect(lambda *args: result.append(args))
    monkeypatch.setattr(cfg.ramp, 'delay_s', 0.001)
    worker.run()
    assert result[-1][0], result
    captures = [(event[1], event[3]) for event in events if event[0] == 'acquire']
    assert set(captures) == {('lightfield', 50.), ('lightfield', 200.), ('winspec_ingaas', 1000.), ('winspec_ingaas', 2000.)}
    if order[0] == 'group:2':
        backends = [backend for backend, _ in captures]
        assert backends == sorted(backends, key=['lightfield', 'winspec_ingaas'].index)
