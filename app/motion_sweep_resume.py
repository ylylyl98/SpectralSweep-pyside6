"""Recover the first unsaved point of a single-detector Motion Sweep."""
import csv
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from app.experiment_metadata import ExperimentMetadataService, _from_jsonable


def motion_sweep_uses_full_sensor(params):
    intent = (params.get("sensor_readout_intents") or {}).get("lightfield") or {}
    return not params.get("station_pair_backend") and intent.get("mode") == "full_sensor"


@dataclass
class InterruptedMotionSweep:
    metadata_path: Path
    manifest_path: Path
    csv_path: Path
    params: dict
    manifest: dict
    completed: int
    detector: str

    @property
    def full_sensor(self):
        return "frame_shape" in self.manifest

    @classmethod
    def load(cls, metadata_path):
        path = Path(metadata_path).resolve()
        metadata = ExperimentMetadataService.load_metadata(path)
        if metadata.get("experiment_type") != "motion_sweep" or metadata.get("status") not in {"failed", "cancelled"}:
            raise ValueError("Choose a failed or stopped Motion Sweep experiment.")
        params = _from_jsonable(metadata["settings"]["requested"])
        if params.get("station_pair_backend") or not params.get("motion_axes") or params.get("plan_schema") == "legacy":
            raise ValueError("Continuing a saved experiment requires a single-detector motion-axis plan.")
        files = {item["path"] for item in metadata["files"]}
        manifests = [name for name in files if Path(name).name == name and name.endswith("_manifest.json")]
        if len(manifests) != 1:
            raise ValueError("The experiment does not identify a unique saved motion plan.")
        manifest_path = path.parent / manifests[0]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        csv_name = Path(manifest["file"]).name
        if csv_name not in files or manifest.get("status") not in {"failed", "stopped"}:
            raise ValueError("The saved motion plan does not match this interrupted experiment.")
        entries = manifest["entries"]
        completed = next((i for i, entry in enumerate(entries) if entry["status"] != "complete"), len(entries))
        if completed == len(entries):
            raise ValueError("All points have already been acquired.")
        if any(entry["status"] == "complete" for entry in entries[completed:]):
            raise ValueError("Completed points are out of order in the saved motion plan.")
        params["out_path"] = str(path.parent)
        params.pop("external_gate_filename_base", None)
        detector = next((item.get("identity", {}).get("backend", "") for item in metadata["instruments"]
                         if item["role"] == "lightfield"), "")
        return cls(path, manifest_path, path.parent / csv_name, params, manifest, completed, detector)

    def verify_output(self, plan, headers, *, frame_shape=None):
        saved = self.manifest["entries"]
        if (plan["axis_order"] != self.manifest["axis_order"] or plan["axes"] != self.manifest["axes"]):
            raise ValueError("The saved motion axes differ from the requested scan.")
        if len(saved) != len(plan["entries"]) or any(
            old["sequence"] != new["sequence"] or old["targets"] != new["targets"]
            or old["repeat"] != new["repeat"] or old["condition_index"] != new["condition_index"] + 1
            for old, new in zip(saved, plan["entries"])
        ):
            raise ValueError("The recorded settings and motion plan disagree.")
        if self.full_sensor != (frame_shape is not None):
            raise ValueError("Restore the original LightField ROI before continuing.")
        if frame_shape is not None:
            if list(frame_shape) != self.manifest["frame_shape"]:
                raise ValueError("Restore the original LightField Full Sensor dimensions before continuing.")
            # A block has its own wavelength axis and power. Verify the
            # previously flushed bytes before appending a new block.
            with self.csv_path.open("rb") as stream:
                for point, entry in enumerate(saved[:self.completed], 1):
                    record = entry["frame"]
                    size = int(record["byte_count"])
                    if size <= 0 or record["point_number"] != point:
                        raise ValueError(f"Invalid frame metadata for point {point}.")
                    digest = hashlib.sha256()
                    while size:
                        chunk = stream.read(min(size, 1024 * 1024))
                        if not chunk:
                            raise ValueError(f"Full-sensor frame for point {point} is incomplete.")
                        digest.update(chunk)
                        size -= len(chunk)
                    if digest.hexdigest() != record["sha256"]:
                        raise ValueError(f"Full-sensor frame for point {point} has changed.")
                if stream.read(1):
                    raise ValueError("The CSV contains data beyond the last completed full-sensor frame.")
            return
        with self.csv_path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if next(reader, None) != headers:
                raise ValueError("CSV columns or spectral calibration have changed. Restore the original setup.")
            sequence = headers.index("sequence")
            count = 0
            for count, row in enumerate(reader, 1):
                if len(row) != len(headers) or row[sequence] != str(count):
                    raise ValueError(f"CSV row {count} is incomplete or out of sequence.")
            if count != self.completed:
                raise ValueError("The CSV row count and the saved motion plan disagree.")
        with self.csv_path.open("rb") as stream:
            stream.seek(-1, 2)
            if stream.read(1) not in (b"\n", b"\r"):
                raise ValueError("The CSV ends in an unfinished row.")
