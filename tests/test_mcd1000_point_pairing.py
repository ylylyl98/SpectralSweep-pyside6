import csv
import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ui.mcd_panel import _ContinuousMCDWorker


class Magnet:
    def __init__(self):
        self.field = 0.0
        self.offsets = []
        self.moves = []

    def move_to_field(self, target, **kwargs):
        self.field = target
        self.moves.append(target)

    def pause(self):
        pass

    def read_snapshot(self):
        offset = self.offsets.pop(0) if self.offsets else 0
        return SimpleNamespace(field_t=self.field + offset, sweep_state="paused",
                               status=SimpleNamespace(sweep_active=False))


def setup_worker():
    magnet = Magnet()
    worker = _ContinuousMCDWorker({}, SimpleNamespace(adapter=magnet), None, None, None)
    worker._total_legs = 1
    worker._emit_progress = lambda _: None
    worker._validate_magnet_snapshot = lambda s: s.field_t
    worker._sleep_stop_aware = lambda _: None
    worker._acquire_spectrum = lambda _: (np.array([1., 2.]), np.array([3., 4.]))
    get_position = Mock(return_value=0.)

    def move_to(angle):
        get_position.return_value = angle

    rotator = SimpleNamespace(move_to=Mock(side_effect=move_to), get_position=get_position)
    params = dict(start_t=0., move_timeout_s=10, field_poll_s=.01, rotation_settle_s=0,
                  point_step_t=.05, point_tolerance_t=.01, point_hold_s=0,
                  angle_a_deg=0., angle_b_deg=90., vtg_v=0., vbg_v=0., vbias_v=0.)
    return worker, magnet, rotator, params


def run(worker, magnet, rotator, params, tmp_path):
    path = tmp_path / "raw.csv"
    worker._csv_path = path
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        result = worker._run_point_pairs(params, [.1], 1, magnet, rotator, None,
                                         np.array([1., 2.]), writer, handle, 0., 0.)
    return result, list(csv.reader(path.open()))


def test_points_paused_and_paired(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    result, rows = run(worker, magnet, rotator, params, tmp_path)
    assert result == 3
    assert magnet.moves == [.05, .1]
    events = [json.loads(line) for line in (tmp_path / "raw.pairs.jsonl").read_text().splitlines()]
    assert [event["order"] for event in events if event["status"] == "accepted"] == ["AB", "BA", "AB"]
    assert [row[18] for row in rows] == list("ABBAAB")
    assert [float(row[4]) for row in rows] == [0., 90., 90., 0., 0., 90.]
    assert [call.args[0] for call in rotator.move_to.call_args_list] == [0., 90., 0., 90.]
    assert rotator.get_position.call_count == len(rows)
    assert [float(rows[i][16]) for i in (0, 2, 4)] == [0., .05, .1]
    assert [rows[i][17] for i in (0, 2, 4)] == ["1", "2", "3"]


def test_disabled_alternation_keeps_ab_order(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    params["alternate_ab_order"] = False
    _, rows = run(worker, magnet, rotator, params, tmp_path)
    assert [row[18] for row in rows] == list("ABABAB")
    assert [call.args[0] for call in rotator.move_to.call_args_list] == [0., 90.] * 3
    events = [json.loads(line) for line in (tmp_path / "raw.pairs.jsonl").read_text().splitlines()]
    assert {event["order"] for event in events} == {"AB"}


@pytest.mark.parametrize("readback, corrects", [(450.125, False), (90.5, True)])
def test_repeated_angle_requires_a_fresh_in_tolerance_position(tmp_path, monkeypatch, readback, corrects):
    worker, magnet, rotator, params = setup_worker()
    now = 0.
    exposure_times = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr("ui.mcd_panel.time", SimpleNamespace(monotonic=lambda: now))
    worker._sleep_stop_aware = Mock(side_effect=sleep)
    capture = worker._acquire_spectrum

    def record_capture(spec):
        exposure_times.append(now)
        if len(exposure_times) == 2:
            rotator.get_position.return_value = readback
        return capture(spec)

    worker._acquire_spectrum = record_capture
    params.update(point_hold_s=.125, field_poll_s=.03125, rotation_settle_s=.5)
    _, rows = run(worker, magnet, rotator, params, tmp_path)
    assert [row[18] for row in rows] == list("ABBAAB")
    assert float(rows[2][4]) == (90. if corrects else readback)
    expected_moves = [0., 90., 90., 0., 90.] if corrects else [0., 90., 0., 90.]
    assert [call.args[0] for call in rotator.move_to.call_args_list] == expected_moves
    assert sum(call.args[0] == .5 for call in worker._sleep_stop_aware.call_args_list) == len(expected_moves)
    assert exposure_times[2] - exposure_times[1] == (.625 if corrects else .125)


def test_dual_detector_rows_follow_each_field_and_angle(tmp_path):
    from app.engine.mcd_paired_spectra import MCDPairedSpectra

    worker, magnet, rotator, params = setup_worker()
    del worker._acquire_spectrum
    records = {"lightfield": {"wavelengths": [700, 701], "counts": [1, 2]},
               "andor_si": {"wavelengths": [800, 801, 802], "counts": [3, 4, 5]}}
    capture = Mock(return_value=records)
    metadata = Mock()
    worker._station_pair = MCDPairedSpectra(SimpleNamespace(acquire_station_pair=capture),
                                             "andor_si", {}, tmp_path, "dual", metadata_run=metadata)
    _, rows = run(worker, magnet, rotator, params, tmp_path)
    ids = [row[-1] for row in rows]
    assert len(set(ids)) == capture.call_count == 6
    for detector in ("PIXIS", "Andor_Si"):
        with (tmp_path / f"dual_{detector}.csv").open(newline="") as handle:
            results = list(csv.DictReader(handle))
        assert [row["point_id"] for row in results] == ids
        assert [row["polarization"] for row in results] == list("ABBAAB")
    assert {call.args[0].name for call in metadata.register_file.call_args_list} == {
        "dual_pairs.jsonl", "dual_PIXIS.csv", "dual_Andor_Si.csv"}


def test_drift_keeps_acquired_raw_row_and_stops(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    magnet.offsets = [0, 0, .011]
    with pytest.raises(RuntimeError, match="raw spectra retained"):
        run(worker, magnet, rotator, params, tmp_path)
    rows = list(csv.reader((tmp_path / "raw.csv").open()))
    assert '"status": "rejected"' in (tmp_path / "raw.pairs.jsonl").read_text()
    assert len(rows) == 1
    assert float(rows[0][6]) == pytest.approx(.011)
    assert magnet.moves == []


def test_round_trip_repeats_turning_point_as_distinct_pairs(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    path = tmp_path / "raw.csv"
    worker._csv_path = path
    with path.open("w", newline="") as handle:
        result = worker._run_point_pairs(params, [.1, 0.], 1, magnet, rotator, None,
                                         np.array([1., 2.]), csv.writer(handle), handle, 0., 0.)
    rows = list(csv.reader(path.open()))
    assert result == 6
    assert magnet.moves == [.05, .1, .05, 0.]
    assert rows[4][16:19] == ["0.1", "3", "A"]
    assert rows[6][16:19] == ["0.1", "4", "B"]
    assert [row[18] for row in rows] == list("ABBA" * 3)
    assert [call.args[0] for call in rotator.move_to.call_args_list] == [0., 90., 0., 90., 0., 90., 0.]
    assert rows[4][3] == "increasing" and rows[6][3] == "decreasing"


def test_unconfirmed_pause_prevents_exposure(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    snapshot = magnet.read_snapshot
    def active():
        value = snapshot()
        value.sweep_state = "sweeping up"
        value.status.sweep_active = True
        return value
    magnet.read_snapshot = active
    worker._acquire_spectrum = Mock()
    with pytest.raises(RuntimeError, match="paused holding state"):
        run(worker, magnet, rotator, params, tmp_path)
    worker._acquire_spectrum.assert_not_called()


def test_stop_after_first_spectrum_prevents_next(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    def capture(_):
        worker._stop.set()
        return np.array([1., 2.]), np.array([3., 4.])
    worker._acquire_spectrum = Mock(side_effect=capture)
    with pytest.raises(RuntimeError, match="stop requested"):
        run(worker, magnet, rotator, params, tmp_path)
    assert worker._acquire_spectrum.call_count == 1
    assert len(list(csv.reader((tmp_path / "raw.csv").open()))) == 1
    assert '"status": "incomplete"' in (tmp_path / "raw.pairs.jsonl").read_text()


def test_journal_registered_as_metadata(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    worker._metadata_run = Mock()
    run(worker, magnet, rotator, params, tmp_path)
    worker._metadata_run.register_file.assert_called_once()
    args, kwargs = worker._metadata_run.register_file.call_args
    assert args[0] == tmp_path / "raw.pairs.jsonl"
    assert kwargs["role"] == "metadata"
    assert kwargs["kind"] == "mcd_point_pair_journal"


def test_nonfinite_angle_prevents_exposure(tmp_path):
    worker, magnet, rotator, params = setup_worker()
    rotator.get_position = Mock(return_value=float("nan"))
    worker._acquire_spectrum = Mock()
    with pytest.raises(RuntimeError, match="Rotation readback"):
        run(worker, magnet, rotator, params, tmp_path)
    worker._acquire_spectrum.assert_not_called()


@pytest.mark.parametrize("readback", [float("nan"), float("inf")])
def test_nonfinite_repeated_angle_prevents_movement_and_exposure(tmp_path, readback):
    worker, magnet, rotator, params = setup_worker()
    rotator.get_position.side_effect = [0., 90., readback]
    worker._acquire_spectrum = Mock(wraps=worker._acquire_spectrum)
    with pytest.raises(RuntimeError, match="Invalid rotation readback"):
        run(worker, magnet, rotator, params, tmp_path)
    assert worker._acquire_spectrum.call_count == 2
    assert [call.args[0] for call in rotator.move_to.call_args_list] == [0., 90.]


@pytest.mark.parametrize("field", [-.001, .001])
def test_stable_offset_is_recorded_without_correction(field, tmp_path):
    worker, magnet, rotator, params = setup_worker()
    magnet.field = field
    _, rows = run(worker, magnet, rotator, params, tmp_path)
    assert magnet.moves == [.05, .1]
    assert [float(rows[0][i]) for i in (5, 6, 7)] == pytest.approx([field] * 3)
    assert float(rows[0][16]) == 0.


@pytest.mark.parametrize("field", [-.011, .011])
def test_offset_outside_tolerance_moves_to_target(field, tmp_path):
    worker, magnet, rotator, params = setup_worker()
    magnet.field = field
    run(worker, magnet, rotator, params, tmp_path)
    assert magnet.moves == [0., .05, .1]


@pytest.mark.parametrize("target, field", [(-2., -2.001), (2., 2.001)])
def test_initial_position_inside_tolerance_does_not_move(target, field):
    worker, magnet, _, _ = setup_worker()
    magnet.field = field
    assert worker._move_to_mcd_field(magnet, target, .002, 10) == field
    assert magnet.moves == []


@pytest.mark.parametrize("direction", [1, -1])
def test_paired_reverse_readbacks_are_recorded_and_pair_is_accepted(direction, tmp_path):
    worker, magnet, rotator, params = setup_worker()
    magnet.offsets = [0, 0, -.001 * direction, -.0015 * direction, -.0018 * direction]
    path = tmp_path / "raw.csv"
    worker._csv_path = path
    with path.open("w", newline="") as handle:
        result = worker._run_point_pairs(params, [.1 * direction], 1, magnet, rotator, None,
                                         np.array([1., 2.]), csv.writer(handle), handle, 0., 0.)
    rows = list(csv.reader(path.open()))
    assert result == 3
    assert rows[0][19] == rows[1][19] == "reverse_readback"
    assert float(rows[0][6]) == pytest.approx(-.001 * direction)
    journal = (tmp_path / "raw.pairs.jsonl").read_text()
    assert journal.count('"status": "accepted"') == 3
    assert '"status": "readback_fluctuation"' in journal


def test_stability_hold_survives_small_reverse_readback():
    from app.engine.mcd_point_pairing import FieldStability
    stability = FieldStability(.01, 1.)
    assert not stability.observe(.001, 0., 0.)
    assert not stability.observe(.0005, 0., .5)
    assert stability.observe(.0007, 0., 1.)
