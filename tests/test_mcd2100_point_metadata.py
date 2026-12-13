"""Point-pair checkpoints retain every field reading without copying history."""
import csv
import gc
import json
import os
from pathlib import Path

import pytest

from app.engine.mcd2100_worker import MCD2100Worker
from app.experiment_metadata import ExperimentMetadataService
from tests.test_mcd2100_workflow import (
    _ContinuousClock, _ContinuousFakeController, _ContinuousFakeOptical, _safe_snapshot,
)


def make_worker(folder, *, shared=True, start=0., end=.05, angles=(0., 90.), **kwargs):
    folder.mkdir(exist_ok=True)
    run = None
    if shared:
        service = ExperimentMetadataService(folder, folder / "history.sqlite")
        run = service.begin("mcd2100", "test-sample")
    controller = _ContinuousFakeController([_safe_snapshot(start)])
    optical = _ContinuousFakeOptical()
    clock = _ContinuousClock()

    def read():
        snapshot = _safe_snapshot(controller.target)
        snapshot.status.backend_details["h_state"] = "IDLE"
        return controller._handle("read", snapshot)

    controller.read_snapshot_async = read
    optical.position = angles[0]
    optical.move_to = lambda angle: setattr(optical, "position", angle)
    optical.get_position = lambda: optical.position
    optical.acquire = lambda angle, label, stop_event: ([700., 701.], [1., 2.], angle)
    return MCD2100Worker(controller, optical, start, end, angles, folder,
                         point_pairing=True, point_step_t=.05, clock=clock, sleep=clock.sleep,
                         metadata_run=run, **kwargs)


def test_alternation_crosses_turnaround_with_full_holds_and_stable_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    worker = make_worker(tmp_path, end=.1, angles=(135., 45.), bidirectional=True,
                         alternate_ab_order=True, point_stable_s=1., poll_interval_s=.2)
    moves, captures, events, positions = [], [], [], []
    optical = worker.optical
    optical.position = -225.  # Already at A, expressed one revolution lower.

    def move(angle):
        moves.append(angle)
        optical.position = angle

    def position():
        positions.append(worker.clock())
        return optical.position

    def acquire(angle, label, stop_event):
        assert worker.clock() - positions[-1] >= 1.
        captures.append((angle, label))
        return [700., 701.], [1., 2.], optical.position

    optical.move_to, optical.get_position, optical.acquire = move, position, acquire
    worker.set_callbacks(spectrum_event=events.append)
    result = worker.run()
    assert result["status"] == "COMPLETED", result
    assert moves == [45., 135.] * 3
    assert len(positions) == 12
    expected = [(135., "A"), (45., "B"), (45., "B"), (135., "A")] * 3
    assert captures == expected
    assert [(e["requested_angle_deg"], e["label"]) for e in events] == expected
    path = Path(result["metadata_path"])
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["alternate_ab_order"]
    pairs = final["point_pairs"]
    assert [p["target_t"] for p in pairs] == [0., .05, .1, .1, .05, 0.]
    assert [p["planned_order"] for p in pairs] == ["AB", "BA"] * 3
    assert len({p["pair_id"] for p in pairs}) == 6
    assert [(s["angle"], s["label"]) for p in pairs for s in p["spectra"]] == expected
    run = worker.metadata_run
    assert run.reconstruct_compatibility_state(path.name) == final
    observations = [e["observations"] for e in run.read_events(limit=1000) if e["event"] == "observation"]
    assert [(o["requested_angle_deg"], o["label"]) for o in observations] == expected
    with Path(result["csv_path"]).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [float(row["rotation_angle_deg"]) for row in rows] == [e["measured_angle_deg"] for e in events]
    assert [row["pair_id"] for row in rows] == [e["pair_id"] for e in events]


def test_interrupted_ba_pair_keeps_first_spectrum_as_b(tmp_path):
    worker = make_worker(tmp_path, alternate_ab_order=True, point_stable_s=0.)
    capture = worker.optical.acquire

    def acquire(angle, label, stop_event):
        if worker.controller.target == .05:
            stop_event.set()
        return capture(angle, label, stop_event)

    worker.optical.acquire = acquire
    result = worker.run()
    assert result["status"] == "CANCELLED"
    assert result["spectra_written"] == 3
    path = Path(result["metadata_path"])
    final = json.loads(path.read_text(encoding="utf-8"))
    partial = final["point_pairs"][-1]
    assert partial["planned_order"] == "BA" and partial["status"] == "incomplete"
    assert [(s["label"], s["angle"]) for s in partial["spectra"]] == [("B", 90.)]
    assert worker.metadata_run.reconstruct_compatibility_state(path.name) == final


@pytest.mark.parametrize("drift", ["correctable", "stuck", "nonfinite", "cancel"])
def test_repeated_angle_requires_a_fresh_readback(tmp_path, drift):
    worker = make_worker(tmp_path, shared=False, alternate_ab_order=True, point_stable_s=0.)
    optical = worker.optical
    moves, captures = [], []

    def move(angle):
        moves.append(angle)
        if drift != "stuck" or len(moves) == 1:
            optical.position = angle

    def acquire(angle, label, stop_event):
        captures.append(label)
        if len(captures) == 2:
            optical.position = float("nan") if drift == "nonfinite" else angle + .5
        return [700., 701.], [1., 2.], angle

    def position():
        if drift == "cancel" and len(captures) == 2:
            worker.stop_event.set()
        return optical.position

    optical.move_to, optical.get_position, optical.acquire = move, position, acquire
    result = worker.run()
    if drift == "correctable":
        assert result["status"] == "COMPLETED"
        assert moves == [90., 90., 0.]
        assert captures == list("ABBA")
    else:
        assert result["status"] == ("CANCELLED" if drift == "cancel" else "FAILED")
        assert moves == ([90., 90.] if drift == "stuck" else [90.])
        assert captures == list("AB")
        assert result["spectra_written"] == 2


def test_full_roundtrip_checkpoints_only_the_new_snapshot_and_current_pair(tmp_path, monkeypatch):
    # Count syncs instead of waiting for >12,000 physical disk flushes in CI.
    syncs = []
    monkeypatch.setattr(os, "fsync", syncs.append)
    worker = make_worker(tmp_path, start=-6., end=6., conditions=[{"vtg_v": 0.}],
                         point_stable_s=1., poll_interval_s=.08, filename_temperature_k=4.)
    result = worker.run()
    assert result["status"] == "COMPLETED", result
    path = Path(result["metadata_path"])
    final = json.loads(path.read_text(encoding="utf-8"))
    pairs = final["point_pairs"]
    assert len(pairs) == 482
    assert [p["target_t"] for p in pairs[240:242]] == [6., 6.]
    assert final["alternate_ab_order"] is True
    assert [[s["angle"] for s in p["spectra"]] for p in pairs] == [[0., 90.], [90., 0.]] * 241
    assert all(p["status"] == "accepted" for p in pairs)
    assert len(final["snapshots"]) >= 12000
    assert final["spectra_written"] == 964
    run = worker.metadata_run
    assert run.reconstruct_compatibility_state(path.name) == final
    snapshots = accepted = events = 0
    with run.event_path.open(encoding="utf-8") as stream:
        for line in stream:
            events += 1
            event = json.loads(line)
            if event["event"] != "compatibility_state":
                continue
            changes = event["changes"]
            assert not changes.get("snapshots")
            assert len(changes.get("point_pairs", [])) <= 1
            tail = event["list_tails"].get("snapshots", [])
            assert len(tail) <= 1
            snapshots += len(tail)
            pair = event.get("list_last", {}).get("point_pairs")
            if pair and pair["status"] == "accepted":
                accepted += 1
    assert snapshots == len(final["snapshots"])
    assert accepted == len(pairs)
    assert len(syncs) >= events + result["spectra_written"]


def test_progress_never_visits_committed_prefix_and_retries_failed_write(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)
    run = worker.metadata_run
    path = tmp_path / "check.meta.json"
    data = dict(point_pairing=True, snapshots=[{"field": 0.}], point_pairs=[{"status": "incomplete"}])
    worker._write_legacy_metadata(path, data)

    class AppendOnly(list):
        def __iter__(self):
            raise AssertionError("scanned history")

        def __getitem__(self, key):
            assert isinstance(key, slice) and key.start == 1
            return super().__getitem__(key)

    data["snapshots"] = AppendOnly(data["snapshots"])
    data["snapshots"].append({"field": .05})
    data["point_pairs"][0]["status"] = "accepted"
    data["point_pairs"].append({"status": "incomplete"})
    with monkeypatch.context() as patch:
        patch.setattr(run, "record_event", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="could not be recorded"):
            worker._write_legacy_metadata(path, data, materialize=False)
    worker._write_legacy_metadata(path, data, materialize=False)
    assert run.reconstruct_compatibility_state(path.name) == data
    # A torn journal tail must not lose the previous accepted pair or current draft.
    service, manifest = run.service, run.path
    with run.event_path.open("ab") as stream:
        stream.write(b'{"event":')
    del worker, run
    gc.collect()
    reopened = service.open_run(manifest)
    assert reopened.reconstruct_compatibility_state(path.name) == data
    data["point_pairs"][-1]["status"] = "accepted"
    assert reopened.record_compatibility_progress(path.name, data, append_only=("snapshots",),
                                                  mutable_last=("point_pairs",))
    assert reopened.reconstruct_compatibility_state(path.name) == data


@pytest.mark.parametrize("failure", [None, "cancel_after_a", "b_failed", "drift"])
def test_point_pair_shared_and_legacy_outputs_match(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    monkeypatch.setattr("app.engine.mcd2100_worker._utc_now", lambda: "2026-12-12T00:00:00Z")
    results = []
    for shared in (False, True):
        worker = make_worker(tmp_path / str(shared), shared=shared, point_stable_s=0.)
        capture = worker.optical.acquire

        def acquire(angle, label, stop_event):
            if failure == "cancel_after_a":
                stop_event.set()
            if failure == "b_failed" and angle == 90.:
                raise RuntimeError("camera failure")
            if failure == "drift":
                worker.controller.target += .02
            return capture(angle, label, stop_event)

        worker.optical.acquire = acquire
        result = worker.run()
        path = Path(result["metadata_path"])
        final = json.loads(path.read_text(encoding="utf-8"))
        if shared:
            assert worker.metadata_run.reconstruct_compatibility_state(path.name) == final
            final.pop("progress_events")
        with Path(result["csv_path"]).open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == (1 if failure else 4)
        assert result["status"] == {None: "COMPLETED", "cancel_after_a": "CANCELLED"}.get(failure, "FAILED")
        for index, pair in enumerate(final["point_pairs"]):
            pair_id = pair.pop("pair_id")
            for row in rows[2 * index:2 * index + 2]:
                assert row.pop("pair_id") == pair_id
            for spectrum in pair["spectra"]:
                assert spectrum.pop("acquisition_id")
        results.append((rows, final, worker.controller.events))
    assert results[0] == results[1]
