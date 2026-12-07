from __future__ import annotations

import json
import sys
from pathlib import Path

from controller import repair_chunks

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "experiments/common"))
import run_campaign as rc

PLAN = "aaaaaaaaaaaa"
STEM = f"runs/m/gcp/nodes/r/n1/n1-ip.rr.plan-{PLAN}.part-00007"


def rejected(**overrides) -> dict:
    record = {
        "measurement": "rr", "chunk": 7, "plan_fingerprint": PLAN, "targets": 1000,
        "target_count": 1000, "scamper_return_code": 0, "converter_return_code": 0,
        "return_code": rc.UNPARSEABLE_OUTPUT, "parsed_summary": None,
        "validation_problems": ["decoded output could not be parsed"],
    }
    return {**record, **overrides}


def summary(invalid: int = 1, targets: int = 1000) -> dict:
    decoded = targets - invalid
    return {"destination_count": decoded, "destination_address_families": {"ipv4": decoded},
            "record_route_requested_records": decoded, "invalid_json_lines": invalid}


class FakeBucket:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)
        self.writes: list[str] = []

    def names(self, prefix: str) -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    def read_text(self, name: str) -> str:
        return self.objects[name].decode()

    def download(self, name: str, path: Path) -> None:
        path.write_bytes(self.objects[name])

    def create(self, name: str, text: str) -> None:
        assert name not in self.objects, "repair must never overwrite"
        self.objects[name] = text.encode()
        self.writes.append(name)


def run(bucket, tmp_path, *, apply, decoded=None):
    return repair_chunks.repair(
        bucket, "runs/m/gcp/", workdir=tmp_path, apply=apply,
        decode=lambda warts, measurement: decoded or summary(),
        now=lambda: "2026-12-08T00:00:00+00:00",
    )


def test_dry_run_reports_but_writes_nothing(tmp_path: Path) -> None:
    bucket = FakeBucket({f"{STEM}.failed.json": json.dumps(rejected()).encode(),
                         f"{STEM}.warts": b"warts"})
    report = run(bucket, tmp_path, apply=False)
    assert report["repairable"] == [f"{STEM}.metadata.json"]
    assert bucket.writes == []


def test_apply_writes_a_marker_that_resume_accepts(tmp_path: Path) -> None:
    bucket = FakeBucket({f"{STEM}.failed.json": json.dumps(rejected()).encode(),
                         f"{STEM}.warts": b"warts"})
    run(bucket, tmp_path, apply=True)
    assert bucket.writes == [f"{STEM}.metadata.json"]
    sizes = {name: len(data) for name, data in bucket.objects.items()}
    assert rc.validated_completed_chunks(
        sizes, lambda name: json.loads(bucket.objects[name]), PLAN, "rr") == {7}


def test_skips_chunks_that_already_have_a_marker(tmp_path: Path) -> None:
    bucket = FakeBucket({f"{STEM}.failed.json": json.dumps(rejected()).encode(),
                         f"{STEM}.warts": b"warts", f"{STEM}.metadata.json": b"{}"})
    report = run(bucket, tmp_path, apply=True)
    assert bucket.writes == [] and report["already_committed"] == [f"{STEM}.failed.json"]


def test_leaves_genuine_failures_and_missing_data_alone(tmp_path: Path) -> None:
    other = STEM.replace("part-00007", "part-00003")
    bucket = FakeBucket({
        f"{STEM}.failed.json": json.dumps(rejected(scamper_return_code=1)).encode(),
        f"{STEM}.warts": b"warts",
        f"{other}.failed.json": json.dumps(rejected(chunk=3)).encode(),  # no warts
    })
    report = run(bucket, tmp_path, apply=True)
    assert bucket.writes == []
    assert set(report["not_repairable"]) == {f"{STEM}.failed.json", f"{other}.failed.json"}
