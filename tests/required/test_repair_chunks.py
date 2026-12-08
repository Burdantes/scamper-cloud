from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from controller import repair_chunks

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "experiments/common"))
import run_campaign as rc

PLAN = "aaaaaaaaaaaa"
STEM = f"runs/m/gcp/nodes/r/n1/n1-ip.rr.plan-{PLAN}.part-00007"
TARGETS = [f"192.0.2.{i}" for i in range(1, 11)]


def rejected(**overrides) -> dict:
    record = {
        "measurement": "rr", "chunk": 7, "plan_fingerprint": PLAN, "targets": len(TARGETS),
        "target_count": len(TARGETS), "scamper_return_code": 0, "converter_return_code": 0,
        "return_code": rc.UNPARSEABLE_OUTPUT, "parsed_summary": None,
        "validation_problems": ["decoded output could not be parsed"],
    }
    return {**record, **overrides}


def summary(targets: int = len(TARGETS), recovered: int = 0) -> dict:
    return {"destination_count": targets, "destination_address_families": {"ipv4": targets},
            "record_route_requested_records": targets, "recovered_records": recovered,
            "invalid_json_lines": 0}


class FakeBucket:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.data = dict(objects)
        self.generations = {name: 1 for name in objects}
        self.writes: list[str] = []
        self.on_download = None

    def objects(self, prefix: str) -> dict[str, dict]:
        return {n: {"generation": self.generations[n], "size": len(d), "crc32c": "x"}
                for n, d in self.data.items() if n.startswith(prefix)}

    def read_text(self, name: str, generation: int) -> str:
        assert generation == self.generations[name]
        return self.data[name].decode()

    def download(self, name: str, path: Path, generation: int) -> None:
        assert generation == self.generations[name]
        path.write_bytes(self.data[name])
        if self.on_download:
            self.on_download(name)

    def generation(self, name: str) -> int | None:
        return self.generations.get(name)

    def create(self, name: str, text: str) -> None:
        assert name not in self.data, "repair must never overwrite"
        self.data[name] = text.encode()
        self.generations[name] = 1
        self.writes.append(name)


def bucket_with(record: dict | None = None, **extra: bytes) -> FakeBucket:
    return FakeBucket({f"{STEM}.failed.json": json.dumps(record or rejected()).encode(),
                       f"{STEM}.warts": b"warts", **extra})


def run(bucket, tmp_path, *, apply, destinations=None):
    return repair_chunks.repair(
        bucket, "runs/m/gcp/", workdir=tmp_path, apply=apply,
        decode=lambda warts, measurement: (summary(), TARGETS if destinations is None else destinations),
        targets_for=lambda record: set(TARGETS),
        now=lambda: "2026-12-08T00:00:00+00:00",
    )


def test_dry_run_reports_but_writes_nothing(tmp_path: Path) -> None:
    bucket = bucket_with()
    report = run(bucket, tmp_path, apply=False)
    assert report["repairable"] == [f"{STEM}.metadata.json"]
    assert bucket.writes == []


def test_apply_writes_a_marker_that_resume_accepts_and_pins_the_warts(tmp_path: Path) -> None:
    bucket = bucket_with()
    run(bucket, tmp_path, apply=True)
    assert bucket.writes == [f"{STEM}.metadata.json"]
    marker = json.loads(bucket.data[f"{STEM}.metadata.json"])
    assert marker["warts_object"]["generation"] == 1
    sizes = {name: len(data) for name, data in bucket.data.items()}
    assert rc.validated_completed_chunks(
        sizes, lambda name: json.loads(bucket.data[name]), PLAN, "rr") == {7}


def test_skips_chunks_that_already_have_a_marker(tmp_path: Path) -> None:
    bucket = bucket_with(**{f"{STEM}.metadata.json": b"{}"})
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


def test_refuses_if_the_warts_is_replaced_while_being_checked(tmp_path: Path) -> None:
    """Codex P18-2: the marker must vouch for the object that was validated."""
    bucket = bucket_with()

    def replace(name):
        if name.endswith(".warts"):
            bucket.data[name] = b"incomplete"
            bucket.generations[name] = 2

    bucket.on_download = replace
    report = run(bucket, tmp_path, apply=True)
    assert bucket.writes == []
    assert report["not_repairable"][f"{STEM}.failed.json"] == ["warts changed while it was being checked"]


@pytest.mark.parametrize("destinations, why", [
    (TARGETS[:1] * len(TARGETS), "duplicate"),                      # Codex P18-3
    (TARGETS[:-1] + ["203.0.113.9"], "not registered"),
    (TARGETS[:-1], "decoded destinations"),
])
def test_refuses_when_destinations_are_not_exactly_the_registered_targets(tmp_path, destinations, why) -> None:
    bucket = bucket_with()
    report = run(bucket, tmp_path, apply=True, destinations=destinations)
    assert bucket.writes == []
    assert any(why in reason for reason in report["not_repairable"][f"{STEM}.failed.json"])


def test_registered_targets_are_verified_by_digest(tmp_path: Path) -> None:
    targets = tmp_path / "targets.txt"
    targets.write_text("\n".join(TARGETS) + "\n")
    digest = hashlib.sha256(targets.read_bytes()).hexdigest()
    load = repair_chunks.RegisteredTargets()
    assert load({"target_source": str(targets), "normalized_target_sha256": digest}) == set(TARGETS)
    with pytest.raises(ValueError, match="does not match"):
        repair_chunks.RegisteredTargets()({"target_source": str(targets), "normalized_target_sha256": "0" * 64})
