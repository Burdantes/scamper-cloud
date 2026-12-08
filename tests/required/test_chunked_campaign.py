from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "experiments/common"))
import run_campaign as rc


def write_targets(path: Path, count: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"10.0.0.{i}\n" for i in range(count)), encoding="utf-8")
    return path


def test_chunking_splits_targets_and_keeps_every_one(tmp_path: Path) -> None:
    source = write_targets(tmp_path / "t.txt", 250)
    chunks = rc.chunk_target_file(source, 100, tmp_path / "out", "trace")
    assert [c.name for c in chunks] == [
        "out.trace.part-00001.targets.txt",
        "out.trace.part-00002.targets.txt",
        "out.trace.part-00003.targets.txt",
    ]
    named = rc.chunk_target_file(source, 100, tmp_path / "out", "trace", ".plan-abc123def456")
    assert named[0].name == "out.trace.plan-abc123def456.part-00001.targets.txt"
    counts = [len(c.read_text().strip().splitlines()) for c in chunks]
    assert counts == [100, 100, 50]
    # No target may be dropped or duplicated by the split.
    seen = [line for c in chunks for line in c.read_text().splitlines()]
    assert seen == source.read_text().splitlines()


def test_chunking_disabled_returns_the_original_file(tmp_path: Path) -> None:
    source = write_targets(tmp_path / "t.txt", 10)
    assert rc.chunk_target_file(source, 0, tmp_path / "out", "trace") == [source]


def test_only_a_committed_chunk_counts_as_done(tmp_path: Path) -> None:
    """Metadata uploads last, so it is the commit marker.

    A lone .jsonl.gz means the upload was cut short; that chunk must be redone
    or its tail would be silently missing from the results.
    """
    listing = tmp_path / "done.txt"
    listing.write_text(
        "gs://b/x/node.trace.plan-aaaaaaaaaaaa.part-00001.jsonl.gz\n"
        "gs://b/x/node.trace.plan-aaaaaaaaaaaa.part-00001.metadata.json\n"
        "gs://b/x/node.trace.plan-aaaaaaaaaaaa.part-00002.jsonl.gz\n"
        "gs://b/x/node.trace.plan-aaaaaaaaaaaa.part-00005.metadata.json\n",
        encoding="utf-8",
    )
    assert rc.completed_chunk_indices(listing, "aaaaaaaaaaaa") == {1, 5}


def test_chunks_from_a_different_plan_are_never_skipped(tmp_path: Path) -> None:
    """A different target file or chunk size reorders everything.

    Chunk 3 of another plan covers different addresses, so trusting its index
    would leave real gaps. Nothing is skipped unless the plan matches.
    """
    listing = tmp_path / "done.txt"
    listing.write_text(
        "gs://b/x/node.trace.plan-bbbbbbbbbbbb.part-00003.metadata.json\n", encoding="utf-8"
    )
    assert rc.completed_chunk_indices(listing, "aaaaaaaaaaaa") == set()
    assert rc.completed_chunk_indices(listing, "bbbbbbbbbbbb") == {3}


def test_missing_completed_file_means_start_from_scratch(tmp_path: Path) -> None:
    assert rc.completed_chunk_indices(None) == set()
    assert rc.completed_chunk_indices(tmp_path / "absent.txt") == set()


def test_each_chunk_is_uploaded_as_it_completes(tmp_path: Path, monkeypatch) -> None:
    """The point of chunking: value lands in the bucket during the run."""
    shuffled = write_targets(tmp_path / "s.txt", 5)
    uploads: list[str] = []
    order: list[str] = []

    def fake_run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
            order.append("upload")
        else:
            order.append("measure")
            Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    def fake_convert(warts_path, jsonl_path, measurement, stderr_path):
        with gzip.open(jsonl_path, "wt", encoding="utf-8") as handle:
            handle.write('{"type":"trace"}\n')
        return 0, "", _summary_for(warts_path, measurement)

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", fake_convert)

    result = rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=["upload", "{artifact}"],
    )
    assert result["chunk_count"] == 3
    # Three chunks, each uploading its raw warts (what mapping reads) and then
    # its metadata, the commit marker, as it finishes. JSONL stays local: it is
    # only the validation step, and uploading it would double the egress.
    assert uploads == [
        "out.trace.part-00001.warts", "out.trace.part-00001.metadata.json",
        "out.trace.part-00002.warts", "out.trace.part-00002.metadata.json",
        "out.trace.part-00003.warts", "out.trace.part-00003.metadata.json",
    ]
    # Uploads are interleaved with measurement, not batched at the end.
    assert order[:3] == ["measure", "upload", "upload"]


def test_a_resumed_run_skips_chunks_already_in_the_bucket(tmp_path: Path, monkeypatch) -> None:
    shuffled = write_targets(tmp_path / "s.txt", 6)
    measured: list[str] = []

    def fake_run(command, check=False, **kwargs):
        if command and command[0] != "upload":
            measured.append(Path(command[command.index("-f") + 1]).name)
            Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl",
                        lambda w, j, m, s: (gzip.open(j, "wt").close(), (0, "", None))[1])

    result = rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed={1, 3}, checkpoint_command=None,
    )
    # Only chunk 2 is re-measured; 1 and 3 were already uploaded.
    assert measured == ["out.trace.part-00002.targets.txt"]
    assert [c.get("skipped") for c in result["chunks"]] == [True, None, True]


def test_chunk_metadata_records_what_the_chunk_covered(tmp_path: Path, monkeypatch) -> None:
    shuffled = write_targets(tmp_path / "s.txt", 3)

    def fake_run(command, check=False, **kwargs):
        Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=None,
    )
    record = json.loads((tmp_path / "out.trace.part-00001.metadata.json").read_text())
    assert record["chunk"] == 1 and record["chunk_count"] == 2
    assert record["targets"] == 2
    assert record["jsonl_sha256"]


def test_drivers_keep_campaign_sessions_alive() -> None:
    root = Path(__file__).resolve().parents[2]
    from providers import settings
    assert "-oServerAliveInterval=60" in settings.SSH_KEEPALIVE_OPTIONS
    for provider in ("aws", "gcp", "azure"):
        text = (root / f"providers/{provider}/driver.py").read_text(encoding="utf-8")
        assert "SSH_KEEPALIVE_OPTIONS" in text, provider


def test_aws_driver_waits_while_workers_still_measure() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "providers/aws/driver.py").read_text(encoding="utf-8")
    assert "def workers_still_measuring" in text
    # Losing every control channel must not be treated as campaign failure.
    assert "waiting for their own uploads rather than" in text
    assert "still connected" in text


def test_the_same_inputs_always_produce_the_same_plan() -> None:
    """Resume by index is only sound if the ordering is reproducible."""
    a = rc.chunk_plan("abc123", 200_000, "trace")
    b = rc.chunk_plan("abc123", 200_000, "trace")
    assert a == b
    # Any change to the inputs must produce a different plan, so stale chunks
    # are not mistaken for current ones.
    assert rc.chunk_plan("abc123", 100_000, "trace") != a
    assert rc.chunk_plan("def456", 200_000, "trace") != a
    assert rc.chunk_plan("abc123", 200_000, "rr") != a


def test_a_pinned_seed_reproduces_the_shuffle(tmp_path: Path, monkeypatch) -> None:
    source = write_targets(tmp_path / "t.txt", 5)
    seeds = []

    def fake_run(command, check=False, env=None, **kwargs):
        seeds.append(Path(command[2].split("=", 1)[1]).read_bytes()[:8])
        Path(command[5].split("=", 1)[1]).write_text(source.read_text(), encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    first, _ = rc.shuffle_targets(source, tmp_path / "a.txt", seed=12345)
    second, _ = rc.shuffle_targets(source, tmp_path / "b.txt", seed=12345)
    assert first == second == 12345
    # Same seed must mean the same random source, hence the same ordering.
    assert seeds[0] == seeds[1]
    third, _ = rc.shuffle_targets(source, tmp_path / "c.txt", seed=99999)
    assert seeds[2] != seeds[0]


def test_a_failed_chunk_is_not_committed(tmp_path: Path, monkeypatch) -> None:
    """A chunk whose scamper failed must stay eligible for re-measurement."""
    shuffled = write_targets(tmp_path / "s.txt", 2)
    uploads: list[str] = []

    def fake_run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
            class Ok:
                returncode = 0
            return Ok()
        Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Failed:
            returncode = 1
        return Failed()

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl",
                        lambda w, j, m, s: (gzip.open(j, "wt").close(), (0, "", None))[1])
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=["upload", "{artifact}"],
        fingerprint="aaaaaaaaaaaa",
    )
    # The raw warts is uploaded for inspection, but no metadata means not committed.
    assert any(name.endswith(".warts") for name in uploads)
    assert not any(name.endswith(".metadata.json") for name in uploads)



def _ok_run(command, check=False, **kwargs):
    if command and command[0] != "upload":
        Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
    class Result:
        returncode = 0
    return Result()


def _ok_convert(warts_path, jsonl_path, measurement, stderr_path):
    with gzip.open(jsonl_path, "wt", encoding="utf-8") as handle:
        handle.write('{"type":"trace"}\n')
    return 0, "", _summary_for(warts_path, measurement)


def test_committed_chunks_leave_nothing_behind_to_reupload(tmp_path: Path, monkeypatch) -> None:
    """The worker's final step uploads every <prefix>.* file; committed chunks must not be among them."""
    shuffled = write_targets(tmp_path / "s.txt", 5)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=["upload", "{artifact}"],
    )
    assert sorted(p.name for p in tmp_path.glob("out.trace.part-*")) == []


def test_chunk_metadata_carries_the_fields_mapping_validates(tmp_path: Path, monkeypatch) -> None:
    """scamper-analysis checks measurement, address_family, return_code and target_count."""
    shuffled = write_targets(tmp_path / "s.txt", 3)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=None,
    )
    record = json.loads((tmp_path / "out.trace.part-00001.metadata.json").read_text())
    assert record["measurement"] == "trace"
    assert record["address_family"] == 4
    assert record["return_code"] == 0
    assert record["target_count"] == 2


def test_a_chunk_whose_conversion_failed_records_a_failing_return_code(tmp_path: Path, monkeypatch) -> None:
    shuffled = write_targets(tmp_path / "s.txt", 2)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl",
                        lambda w, j, m, s: (gzip.open(j, "wt").close(), (2, "truncated", None))[1])
    result = rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=None,
    )
    assert result["chunks"][0]["return_code"] != 0
    assert result["committed"] == 0 and result["chunk_count"] == 1


def test_a_measurement_is_complete_only_when_every_chunk_is_committed() -> None:
    done = {"chunk_count": 3, "committed": 2, "chunks": [{"skipped": True}, {"chunk": 2}, {"chunk": 3}]}
    assert rc.chunked_measurement_status({**done, "committed": 3}) == 0
    assert rc.chunked_measurement_status(done) != 0


def test_chunk_mode_writes_the_measurement_summary_drivers_expect(tmp_path: Path) -> None:
    # A real loop result also carries "return_code" (highest scamper exit code).
    result = {"chunked": True, "chunk_size": 2, "chunk_count": 2, "committed": 2, "return_code": 0,
              "chunks": [{"chunk": 1, "return_code": 0}, {"chunk": 2, "return_code": 0}]}
    path = rc.write_chunked_measurement_metadata(
        tmp_path / "out", "trace6", result, {"node": "n1"}, target_count=3,
        plan_fingerprint="aaaaaaaaaaaa",
    )
    assert path.name == "out.trace6.metadata.json"
    summary = json.loads(path.read_text())
    assert summary["chunked"] is True and summary["plan_fingerprint"] == "aaaaaaaaaaaa"
    assert summary["measurement"] == "trace6" and summary["address_family"] == 6
    assert summary["target_count"] == 3 and summary["return_code"] == 0 and summary["node"] == "n1"



def test_an_uncommitted_chunk_fails_the_summary_even_if_scamper_exited_cleanly(tmp_path: Path) -> None:
    result = {"chunked": True, "chunk_size": 2, "chunk_count": 2, "committed": 1, "return_code": 0,
              "chunks": [{"chunk": 1, "return_code": 0}, {"chunk": 2, "return_code": 2}]}
    path = rc.write_chunked_measurement_metadata(
        tmp_path / "out", "trace", result, {}, target_count=3, plan_fingerprint="aaaaaaaaaaaa",
    )
    assert json.loads(path.read_text())["return_code"] != 0


def test_a_chunked_run_checkpoints_its_measurement_summary_and_target_list(tmp_path: Path, monkeypatch) -> None:
    """GCP uploads only status.json at the end, relying on the per-measurement
    checkpoint. In chunk mode that checkpoint must still send the summary and
    the shuffled target list, or the driver waits for them forever."""
    targets = write_targets(tmp_path / "in.txt", 5)
    uploads: list[str] = []

    def fake_run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
        else:
            Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    def fake_shuffle(source, destination, seed=None):
        Path(destination).write_text(Path(source).read_text(encoding="utf-8"), encoding="utf-8")
        return seed or 1, ["shuf"]

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    monkeypatch.setattr(rc, "shuffle_targets", fake_shuffle)
    code = rc.main([
        "--trace-targets", str(targets), "--rr-targets", str(targets),
        "--output-prefix", str(tmp_path / "out"), "--provider", "gcp", "--region", "r", "--node", "n",
        "--trace-target-source", "test", "--trace-target-version", "v1",
        "--rr-target-source", "test", "--rr-target-version", "v1",
        "--measurements", "trace", "--chunk-targets", "2",
        "--checkpoint-command", "upload", "{artifact}",
    ])
    assert code == 0
    assert "out.trace.metadata.json" in uploads and "out.trace.targets.txt" in uploads
    assert "out.trace.warts" not in uploads  # the chunks carry the raw data
    assert sum(name.endswith(".metadata.json") and ".part-" in name for name in uploads) == 3
    status = json.loads((tmp_path / "out.status.json").read_text())
    assert status["complete"] is True


def test_committed_chunks_are_recognised_from_bucket_object_names() -> None:
    names = [
        "runs/x/nodes/r/old-node/old.trace.plan-aaaaaaaaaaaa.part-00001.metadata.json",
        "runs/x/nodes/r/old-node/old.trace.plan-aaaaaaaaaaaa.part-00002.warts",  # no marker
        "runs/x/nodes/r/new-node/new.trace.plan-aaaaaaaaaaaa.part-00004.metadata.json",
        "runs/x/nodes/r/old-node/old.trace.plan-bbbbbbbbbbbb.part-00003.metadata.json",  # other plan
    ]
    assert rc.completed_chunk_indices_from_names(names, "aaaaaaaaaaaa") == {1, 4}


def test_a_chunked_run_asks_the_bucket_which_chunks_are_done(tmp_path: Path, monkeypatch) -> None:
    """Resume: chunks committed by an earlier worker in this region are skipped."""
    targets = write_targets(tmp_path / "in.txt", 6)
    asked: list[str] = []
    measured: list[str] = []

    def fake_run(command, check=False, **kwargs):
        if command and command[0] != "upload":
            measured.append(Path(command[command.index("-f") + 1]).name)
            Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
        class Result:
            returncode = 0
        return Result()

    def fake_shuffle(source, destination, seed=None):
        Path(destination).write_text(Path(source).read_text(encoding="utf-8"), encoding="utf-8")
        return seed or 1, ["shuf"]

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    monkeypatch.setattr(rc, "shuffle_targets", fake_shuffle)
    plan: dict[str, str] = {}
    real_plan = rc.chunk_plan

    def spy_plan(sha, size, measurement):
        fingerprint, seed = real_plan(sha, size, measurement)
        plan["fingerprint"] = fingerprint
        return fingerprint, seed

    monkeypatch.setattr(rc, "chunk_plan", spy_plan)
    # Chunk 2 of this exact plan is already committed in the bucket.
    def listing(uri):
        asked.append(uri)
        stem = f"runs/x/nodes/r/old/old.trace.plan-{plan['fingerprint']}.part-00002"
        marker = {"return_code": 0, "plan_fingerprint": plan["fingerprint"], "chunk": 2,
                  "measurement": "trace", "target_count": 2,
                  "parsed_summary": {"destination_count": 2,
                                     "destination_address_families": {"ipv4": 2}}}
        return [_Blob(f"{stem}.warts", 5, ""), _Blob(f"{stem}.metadata.json", 9, json.dumps(marker))]

    monkeypatch.setattr(rc, "list_chunk_objects", listing)
    rc.main([
        "--trace-targets", str(targets), "--rr-targets", str(targets),
        "--trace-target-source", "test", "--trace-target-version", "v1",
        "--rr-target-source", "test", "--rr-target-version", "v1",
        "--output-prefix", str(tmp_path / "out"), "--provider", "gcp", "--region", "r", "--node", "n",
        "--measurements", "trace", "--chunk-targets", "2",
        "--completed-chunks-prefix", "gs://b/runs/x/nodes/r/",
        "--checkpoint-command", "upload", "{artifact}",
    ])
    assert asked == ["gs://b/runs/x/nodes/r/"]
    assert [name for name in measured if ".part-" in name] == [
        f"out.trace.plan-{plan['fingerprint']}.part-00001.targets.txt",
        f"out.trace.plan-{plan['fingerprint']}.part-00003.targets.txt",
    ]


class _Blob:
    def __init__(self, name: str, size: int, text: str, generation: int = 1) -> None:
        self.name, self.size, self._text, self.generation = name, size, text, generation

    def download_as_text(self) -> str:
        return self._text


def test_an_unreadable_bucket_means_measuring_everything(monkeypatch) -> None:
    def broken(prefix_uri: str):
        raise PermissionError("403")
    monkeypatch.setattr(rc, "list_chunk_objects", broken)
    assert rc.bucket_completed_chunks("gs://b/p/", "aaaaaaaaaaaa", "trace") == set()


def test_chunk_metadata_carries_the_worker_identity(tmp_path: Path, monkeypatch) -> None:
    """The mapper names the vantage point from metadata (probe, node, probe_ip)."""
    shuffled = write_targets(tmp_path / "s.txt", 2)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=None,
        record_extra={"provider": "gcp", "region": "us-west1", "node": "n1", "probe_ip": "34.1.2.3"},
    )
    record = json.loads((tmp_path / "out.trace.part-00001.metadata.json").read_text())
    assert (record["provider"], record["node"], record["probe_ip"]) == ("gcp", "n1", "34.1.2.3")
    assert record["measurement"] == "trace"  # the chunk's own fields still win


def test_chunk_metadata_carries_the_target_provenance_mapping_requires(tmp_path: Path, monkeypatch) -> None:
    """scamper-analysis refuses a warts input whose metadata lacks target_version,
    normalized_target_sha256 or shuffled_target_sha256 (found on real chunks
    from canary-chunk-gcp-20261012a). For a chunk, the shuffled hash is that of
    the targets this chunk actually probed."""
    import hashlib

    shuffled = write_targets(tmp_path / "s.txt", 3)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    rc.run_measurement_in_chunks(
        "trace", shuffled_path=shuffled, output_prefix=tmp_path / "out",
        rate_pps=1000, rr_timeout_seconds=2.0, payload_text=None,
        chunk_size=2, completed=set(), checkpoint_command=None,
        record_extra={"target_source": "src", "target_version": "v@sha256:" + "a" * 64,
                      "normalized_target_sha256": "a" * 64},
    )
    record = json.loads((tmp_path / "out.trace.part-00001.metadata.json").read_text())
    chunk_targets = (tmp_path / "out.trace.part-00001.targets.txt").read_bytes()
    assert record["target_version"] == "v@sha256:" + "a" * 64
    assert record["normalized_target_sha256"] == "a" * 64
    assert record["shuffled_target_sha256"] == hashlib.sha256(chunk_targets).hexdigest()


def test_a_chunked_run_passes_the_measurement_provenance_to_every_chunk(tmp_path: Path, monkeypatch) -> None:
    targets = write_targets(tmp_path / "in.txt", 3)
    seen: dict = {}
    real = rc.run_measurement_in_chunks

    def spy(*args, **kwargs):
        seen.update(kwargs.get("record_extra") or {})
        return real(*args, **kwargs)

    def fake_shuffle(source, destination, seed=None):
        Path(destination).write_text(Path(source).read_text(encoding="utf-8"), encoding="utf-8")
        return seed or 1, ["shuf"]

    monkeypatch.setattr(rc, "run_measurement_in_chunks", spy)
    monkeypatch.setattr(rc.subprocess, "run", _ok_run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _ok_convert)
    monkeypatch.setattr(rc, "shuffle_targets", fake_shuffle)
    rc.main([
        "--trace-targets", str(targets), "--rr-targets", str(targets),
        "--trace-target-source", "src", "--trace-target-version", "v1",
        "--rr-target-source", "src", "--rr-target-version", "v1",
        "--output-prefix", str(tmp_path / "out"), "--provider", "gcp", "--region", "r", "--node", "n",
        "--measurements", "trace", "--chunk-targets", "2",
    ])
    assert seen["target_version"] == "v1" and seen["target_source"] == "src"
    assert len(seen["normalized_target_sha256"]) == 64


def _fake_converter(tmp_path: Path, monkeypatch, lines: int, bad_line_at: int | None = None) -> Path:
    """A stand-in sc_warts2json on PATH that prints `lines` trace records (~1 KB each)."""
    import os
    import stat
    import sys as _sys

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "sc_warts2json"
    bad = "" if bad_line_at is None else f"\n    if i == {bad_line_at}: print('{{not json')"
    script.write_text(
        f"#!{_sys.executable}\n"
        "pad = 'x' * 1000\n"
        f"for i in range({lines}):{bad}\n"
        "    print('{\"type\": \"trace\", \"dst\": \"10.0.%d.%d\", \"pad\": \"%s\"}' % (i // 250 % 250, i % 250, pad))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    warts = tmp_path / "c.warts"
    warts.write_text("warts", encoding="utf-8")
    return warts


def test_chunk_conversion_streams_instead_of_holding_every_line(tmp_path: Path, monkeypatch) -> None:
    """Holding a 200k-traceroute chunk's JSON in memory OOM-killed every 1 GiB
    Azure worker and AWS workers on 2026-10-12. Peak memory must not grow with
    the chunk: 60k lines of ~1 KB would be ~60 MB if retained."""
    import tracemalloc

    warts = _fake_converter(tmp_path, monkeypatch, lines=60000)
    tracemalloc.start()
    code, _stderr, summary = rc.convert_chunk_to_jsonl(
        warts, tmp_path / "c.jsonl.gz", "trace", tmp_path / "c.err")
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert code == 0
    assert summary is not None
    assert peak < 15_000_000, f"peak {peak / 1e6:.1f} MB: conversion is holding the chunk in memory"
    with gzip.open(tmp_path / "c.jsonl.gz", "rt", encoding="utf-8") as handle:
        assert sum(1 for _ in handle) == 60000


def test_a_bad_line_still_writes_the_whole_jsonl_and_is_counted_not_fatal(tmp_path: Path, monkeypatch) -> None:
    warts = _fake_converter(tmp_path, monkeypatch, lines=100, bad_line_at=50)
    code, _stderr, summary = rc.convert_chunk_to_jsonl(
        warts, tmp_path / "c.jsonl.gz", "trace", tmp_path / "c.err")
    assert code == 0
    assert summary is not None and summary["invalid_json_lines"] == 1
    with gzip.open(tmp_path / "c.jsonl.gz", "rt", encoding="utf-8") as handle:
        assert sum(1 for _ in handle) == 101


# --- Commit-marker integrity --------------------------------------------------
# A chunk's <stem>.metadata.json is its commit marker: a resuming worker skips
# any chunk whose marker it finds. Nothing that failed may ever be published
# under that name, and a resume must check the marker before trusting it.


def _summary_for(warts_path, measurement, *, count=None, family=None, rr_flag=True):
    """A decoded summary matching the chunk's own targets, as the real converter gives."""
    targets = Path(str(warts_path).removesuffix(".warts") + ".targets.txt")
    n = sum(1 for _ in targets.open()) if count is None else count
    fam = family or f"ipv{rc.MEASUREMENT_FAMILIES[measurement]}"
    return {
        "measurement": measurement, "record_count": n, "destination_count": n,
        "destination_address_families": {fam: n} if n else {},
        "record_route_requested_records": n if (measurement == "rr" and rr_flag) else 0,
    }


def _valid_convert(warts_path, jsonl_path, measurement, stderr_path):
    gzip.open(jsonl_path, "wt").close()
    return 0, "", _summary_for(warts_path, measurement)


def _run_chunks(tmp_path, *, measurement="trace", count=2, checkpoint=None, completed=None,
                fingerprint="aaaaaaaaaaaa"):
    return rc.run_measurement_in_chunks(
        measurement, shuffled_path=write_targets(tmp_path / "s.txt", count),
        output_prefix=tmp_path / "out", rate_pps=1000, rr_timeout_seconds=2.0,
        payload_text=None, chunk_size=2, completed=completed or set(),
        checkpoint_command=checkpoint, fingerprint=fingerprint,
    )


def _markers(paths):
    return sorted(p.name for p in paths if rc.CHUNK_MARKER.search(p.name))


def _failing_scamper(command, check=False, **kwargs):
    if command and command[0] != "upload":
        Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
    class Result:
        returncode = 7 if command and command[0] != "upload" else 0
    return Result()


def test_a_failed_chunk_leaves_no_marker_for_the_final_upload(tmp_path: Path, monkeypatch) -> None:
    """The worker's final step uploads every <prefix>.* file left on disk.

    A failed chunk used to leave its metadata.json behind; that upload turned it
    into a commit marker and the next worker skipped the chunk unmeasured.
    """
    monkeypatch.setattr(rc.subprocess, "run", _failing_scamper)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)

    _run_chunks(tmp_path, checkpoint=["upload", "{artifact}"])

    assert _markers(tmp_path.iterdir()) == []


def test_a_failed_chunk_without_checkpointing_writes_diagnostics_not_a_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rc.subprocess, "run", _failing_scamper)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)

    _run_chunks(tmp_path)

    assert _markers(tmp_path.iterdir()) == []
    failed = json.loads((tmp_path / "out.trace.plan-aaaaaaaaaaaa.part-00001.failed.json").read_text())
    assert failed["return_code"] == 7


def test_an_interrupted_data_upload_leaves_no_marker(tmp_path: Path, monkeypatch) -> None:
    """If the warts upload dies, the marker must not exist for anyone to publish."""
    def run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            raise rc.subprocess.CalledProcessError(1, command)
        return _ok_run(command)

    monkeypatch.setattr(rc.subprocess, "run", run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)

    try:
        _run_chunks(tmp_path, checkpoint=["upload", "{artifact}"])
    except rc.subprocess.CalledProcessError:
        pass
    assert _markers(tmp_path.iterdir()) == []


def _assert_not_committed(tmp_path, monkeypatch, convert, measurement="trace"):
    uploads: list[str] = []

    def run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
        return _ok_run(command)

    monkeypatch.setattr(rc.subprocess, "run", run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", convert)
    result = _run_chunks(tmp_path, measurement=measurement, checkpoint=["upload", "{artifact}"])
    assert result["committed"] == 0
    assert result["chunks"][0]["return_code"] != 0
    assert _markers(Path(name) for name in uploads) == []
    assert _markers(tmp_path.iterdir()) == []


def test_a_zero_exit_converter_with_unparseable_output_is_not_committed(tmp_path, monkeypatch) -> None:
    def convert(w, j, m, s):
        gzip.open(j, "wt").close()
        return 0, "", None  # what convert_chunk_to_jsonl returns on a JSON parse error
    _assert_not_committed(tmp_path, monkeypatch, convert)


def test_a_chunk_missing_destinations_is_not_committed(tmp_path, monkeypatch) -> None:
    """e.g. 2026-10-12 Azure trace6: every probe failed to bind, scamper exited 0."""
    def convert(w, j, m, s):
        gzip.open(j, "wt").close()
        return 0, "", _summary_for(w, m, count=0)
    _assert_not_committed(tmp_path, monkeypatch, convert)


def test_a_chunk_of_the_wrong_address_family_is_not_committed(tmp_path, monkeypatch) -> None:
    def convert(w, j, m, s):
        gzip.open(j, "wt").close()
        return 0, "", _summary_for(w, m, family="ipv6")
    _assert_not_committed(tmp_path, monkeypatch, convert)


def test_an_rr_chunk_without_the_record_route_flag_is_not_committed(tmp_path, monkeypatch) -> None:
    def convert(w, j, m, s):
        gzip.open(j, "wt").close()
        return 0, "", _summary_for(w, m, rr_flag=False)
    _assert_not_committed(tmp_path, monkeypatch, convert, measurement="rr")


def test_a_valid_chunk_is_still_committed(tmp_path: Path, monkeypatch) -> None:
    uploads: list[str] = []

    def run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
        return _ok_run(command)

    monkeypatch.setattr(rc.subprocess, "run", run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)
    result = _run_chunks(tmp_path, measurement="rr", count=3, checkpoint=["upload", "{artifact}"])
    assert result["committed"] == 2
    assert uploads[-1] == "out.rr.plan-aaaaaaaaaaaa.part-00002.metadata.json"


# --- Resume only trusts markers that check out --------------------------------

PLAN = "aaaaaaaaaaaa"


def _marker_name(index: int, node: str = "n1", plan: str = PLAN) -> str:
    return f"runs/x/aws/nodes/r/{node}/out.trace.plan-{plan}.part-{index:05d}.metadata.json"


def _warts_name(index: int, node: str = "n1", plan: str = PLAN) -> str:
    return _marker_name(index, node, plan).removesuffix(".metadata.json") + ".warts"


def _good(index: int, *, measurement: str = "trace", targets: int = 2, **overrides) -> dict:
    """A marker exactly as a successful chunk writes it."""
    family = f"ipv{rc.MEASUREMENT_FAMILIES[measurement]}"
    marker = {
        "measurement": measurement, "chunk": index, "plan_fingerprint": PLAN,
        "return_code": 0, "target_count": targets,
        "parsed_summary": {
            "destination_count": targets,
            "destination_address_families": {family: targets},
            "record_route_requested_records": targets if measurement == "rr" else 0,
        },
    }
    return {**marker, **overrides}


def test_resume_ignores_markers_that_record_a_failure() -> None:
    """Markers published by the old final-upload bug carry the failing return code."""
    objects = {_marker_name(1): 10, _warts_name(1): 5, _marker_name(2): 10, _warts_name(2): 5}
    markers = {_marker_name(1): _good(1), _marker_name(2): _good(2, return_code=7)}
    assert rc.validated_completed_chunks(objects, markers.__getitem__, PLAN, "trace") == {1}


def test_resume_ignores_markers_without_their_data() -> None:
    objects = {_marker_name(1): 10, _marker_name(2): 10, _warts_name(2): 0}
    markers = {_marker_name(1): _good(1), _marker_name(2): _good(2)}
    assert rc.validated_completed_chunks(objects, markers.__getitem__, PLAN, "trace") == set()


def test_resume_ignores_unreadable_markers_and_other_plans() -> None:
    objects = {_marker_name(1): 10, _warts_name(1): 5,
               _marker_name(2, plan="bbbbbbbbbbbb"): 10, _warts_name(2, plan="bbbbbbbbbbbb"): 5}

    def read(name):
        raise ValueError("not JSON")

    assert rc.validated_completed_chunks(objects, read, PLAN, "trace") == set()


def test_resume_accepts_one_good_marker_among_failed_attempts() -> None:
    objects = {_marker_name(1, "old"): 10, _warts_name(1, "old"): 5,
               _marker_name(1, "new"): 10, _warts_name(1, "new"): 5}
    markers = {_marker_name(1, "old"): _good(1, return_code=7),
               _marker_name(1, "new"): _good(1)}
    assert rc.validated_completed_chunks(objects, markers.__getitem__, PLAN, "trace") == {1}


def test_resume_rejects_a_legacy_marker_with_no_decoded_destinations() -> None:
    """2026-10-12 Azure trace6: probes failed to bind, chunks committed empty with rc 0."""
    objects = {_marker_name(1): 10, _warts_name(1): 5}
    legacy = _good(1, measurement="trace6")
    legacy["parsed_summary"] = {**legacy["parsed_summary"], "destination_count": 0,
                                "destination_address_families": {}}
    assert rc.validated_completed_chunks(objects, {_marker_name(1): legacy}.__getitem__,
                                         PLAN, "trace6") == set()


def test_resume_rejects_markers_without_validation_evidence() -> None:
    objects = {_marker_name(1): 10, _warts_name(1): 5, _marker_name(2): 10, _warts_name(2): 5,
               _marker_name(3): 10, _warts_name(3): 5}
    no_summary = {k: v for k, v in _good(1).items() if k != "parsed_summary"}
    no_count = {k: v for k, v in _good(2).items() if k != "target_count"}
    other_measurement = _good(3, measurement="rr")
    markers = {_marker_name(1): no_summary, _marker_name(2): no_count,
               _marker_name(3): other_measurement}
    assert rc.validated_completed_chunks(objects, markers.__getitem__, PLAN, "trace") == set()


def test_a_legacy_empty_trace6_chunk_is_measured_again_on_resume(tmp_path: Path, monkeypatch) -> None:
    stem = f"runs/x/azure/nodes/r/old/out.trace6.plan-{PLAN}.part-00001"
    legacy = _good(1, measurement="trace6")
    legacy["parsed_summary"]["destination_count"] = 0
    bucket = {f"{stem}.warts": b"warts", f"{stem}.metadata.json": json.dumps(legacy).encode()}
    measured: list[str] = []

    def run(command, check=False, **kwargs):
        if command and command[0] != "upload":
            measured.append(Path(command[command.index("-f") + 1]).name)
        return _ok_run(command)

    monkeypatch.setattr(rc.subprocess, "run", run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)
    completed = rc.validated_completed_chunks(
        {name: len(data) for name, data in bucket.items()},
        lambda name: json.loads(bucket[name]), PLAN, "trace6",
    )
    _run_chunks(tmp_path, measurement="trace6", count=2,
                checkpoint=["upload", "{artifact}"], completed=completed)

    assert measured == [f"out.trace6.plan-{PLAN}.part-00001.targets.txt"]


def test_a_failed_chunk_is_measured_again_after_final_upload_and_resume(tmp_path: Path, monkeypatch) -> None:
    """Codex's reproduction, end to end: fail, publish everything, resume elsewhere."""
    bucket: dict[str, bytes] = {}
    measured: list[str] = []

    def attempt(node: str, fail_chunk: int | None):
        workdir = tmp_path / node
        workdir.mkdir()
        prefix = f"runs/x/aws/nodes/r/{node}"

        def run(command, check=False, **kwargs):
            if command and command[0] == "upload":
                path = Path(command[1])
                bucket[f"{prefix}/{path.name}"] = path.read_bytes()
                class Ok:
                    returncode = 0
                return Ok()
            targets = Path(command[command.index("-f") + 1]).name
            measured.append(f"{node}:{targets}")
            Path(command[command.index("-o") + 1]).write_text("warts", encoding="utf-8")
            class Result:
                returncode = 7 if fail_chunk and f"part-{fail_chunk:05d}" in targets else 0
            return Result()

        monkeypatch.setattr(rc.subprocess, "run", run)
        monkeypatch.setattr(rc, "convert_chunk_to_jsonl", _valid_convert)
        completed = rc.validated_completed_chunks(
            {name: len(data) for name, data in bucket.items()},
            lambda name: json.loads(bucket[name]), PLAN, "trace",
        )
        _run_chunks(workdir, count=4, checkpoint=["upload", "{artifact}"], completed=completed)
        # The worker's final step: upload every <prefix>.* file still on disk.
        for leftover in workdir.glob("out.*"):
            bucket[f"{prefix}/{leftover.name}"] = leftover.read_bytes()

    attempt("first", fail_chunk=2)
    attempt("second", fail_chunk=None)

    assert measured == [
        "first:out.trace.plan-aaaaaaaaaaaa.part-00001.targets.txt",
        "first:out.trace.plan-aaaaaaaaaaaa.part-00002.targets.txt",
        "second:out.trace.plan-aaaaaaaaaaaa.part-00002.targets.txt",
    ]



# --- Undecodable lines --------------------------------------------------------
# sc_warts2json (Debian 20211212 and 20260105 alike) writes invalid JSON for an
# RR ping whose reply is ICMP parameter-problem quoting a garbled RR option. On
# 2026-12-06 one such line in 184,885 rejected whole GCP RR chunks although the
# raw warts was complete. The record's leading fields survive, so it can be
# recovered; a malformed line that is not recognisably a measurement record
# must never stand in for a missing target.

BROKEN_RR = ('{"type":"ping","version":"0.4","method":"icmp-echo","src":"10.160.0.18",'
             '"dst":"117.139.1.2","flags":["v4rr","payload"],"responses":[{"icmp_type":12,'
             '"RR":["107.162.208.0","115.51.55]}],"statistics":{"replies":0}}\n')


def _rr_summary(targets: int, recovered: int = 0, invalid: int = 0, decoded: int | None = None) -> dict:
    decoded = targets if decoded is None else decoded
    return {"destination_count": decoded, "destination_address_families": {"ipv4": decoded},
            "record_route_requested_records": decoded, "recovered_records": recovered,
            "invalid_json_lines": invalid}


# The same broken record as each converter build writes it on real data
# (2026-12-06, asia-south1 RR chunk 7): both carry a nested "start" object among
# the top-level fields; Debian's 20211212 build also spaces its separators.
REAL_BROKEN_RR = {
    "homebrew-20260105": (
        '{"type":"ping","version":"0.4","method":"icmp-echo","src":"10.160.0.18","dst":"117.139.1.2",'
        '"start":{"sec":1796519004,"usec":191232},"stop_reason":"done","ping_sent":1,'
        '"flags":["v4rr","payload"],"responses":[{"from":"117.139.1.2","icmp_type":12,"icmp_co'
        'de":0,"RR":["107.162.208.0","0.65.99.97","115.51.55],"no_responses":[],'
        '"statistics":{"replies":0,"loss":1,"nerrs":1}}\n'),
    "debian-20211212": (
        '{"type":"ping", "version":"0.4", "method":"icmp-echo", "src":"10.160.0.18", "dst":"117.139.1.2", '
        '"start":{"sec":1796519004,"usec":191232}, "ping_sent":1, "flags":["v4rr","payload"], '
        '"responses":[{"from":"117.139.1.2", "seq":0, "icmp_type":12, "icmp_code":0, '
        '"RR":["84.162.208.36","115.51.55.52","56.64.99.],"statistics":{"replies":1}}\n'),
}


@pytest.mark.parametrize("build", sorted(REAL_BROKEN_RR))
def test_the_real_broken_record_is_recovered_from_either_converter_build(build) -> None:
    recovered = rc.recover_malformed_record(REAL_BROKEN_RR[build], "rr")
    assert recovered == {"type": "ping", "dst": "117.139.1.2", "flags": ["v4rr", "payload"]}


def test_a_broken_rr_record_is_recovered_with_its_destination_and_flag() -> None:
    lines = ['{"type":"ping","dst":"192.0.2.1","flags":["v4rr"]}\n', BROKEN_RR]
    summary = rc.summarize_json_lines(lines, "rr")
    assert summary["recovered_records"] == 1 and summary["invalid_json_lines"] == 0
    assert summary["destination_count"] == 2
    assert summary["record_route_requested_records"] == 2


def test_a_malformed_line_of_another_type_is_not_recovered() -> None:
    """Codex P18-1: a broken cycle-stop must not cover for a missing ping."""
    lines = ['{"type":"ping","dst":"192.0.2.1","flags":["v4rr"]}\n', '{"type":"cycle-stop","stop":\n']
    summary = rc.summarize_json_lines(lines, "rr")
    assert summary["recovered_records"] == 0 and summary["invalid_json_lines"] == 1
    code, _problems = rc.decoded_result_problems("rr", summary, 2)
    assert code != 0


def test_a_malformed_record_of_the_wrong_family_or_type_is_not_recovered() -> None:
    assert rc.recover_malformed_record(BROKEN_RR, "trace") is None  # ping, not trace
    v6 = BROKEN_RR.replace('"dst":"117.139.1.2"', '"dst":"2001:db8::1"')
    assert rc.recover_malformed_record(v6, "rr") is None


def test_a_nested_dst_is_never_taken_as_the_records_destination() -> None:
    """Codex R2-1: the destination must be the record's own top-level field."""
    nested = '{"type":"ping","responses":[{"dst":"198.51.100.1","RR":["1.2.3]}],"broken":\n'
    assert rc.recover_malformed_record(nested, "rr") is None
    no_rr = BROKEN_RR.replace('"RR":[', '"XX":[')
    assert rc.recover_malformed_record(no_rr, "rr") is None


def test_one_recovered_record_among_many_is_accepted() -> None:
    assert rc.decoded_result_problems("rr", _rr_summary(184885, recovered=1), 184885) == (0, [])


def test_any_unrecognisable_malformed_line_fails() -> None:
    for summary in (_rr_summary(1000, invalid=1, decoded=999), _rr_summary(1000, invalid=1)):
        code, problems = rc.decoded_result_problems("rr", summary, 1000)
        assert code == rc.UNPARSEABLE_OUTPUT and problems


def test_recovered_records_must_still_cover_every_target() -> None:
    code, _problems = rc.decoded_result_problems("rr", _rr_summary(1000, recovered=1, decoded=999), 1000)
    assert code == rc.DESTINATION_COUNT_MISMATCH


def test_too_many_recovered_records_still_fail() -> None:
    code, problems = rc.decoded_result_problems("rr", _rr_summary(1000, recovered=5), 1000)
    assert code == rc.TOO_MANY_UNDECODABLE_LINES
    assert any("undecodable" in p for p in problems)


def test_persisted_counters_must_be_non_negative_integers() -> None:
    """Codex P18-4: a negative counter must not cancel an overcount."""
    for bad in ({"invalid_json_lines": -1}, {"recovered_records": True}, {"recovered_records": 1.0}):
        summary = {**_rr_summary(1000, decoded=1001), **bad}
        code, _problems = rc.decoded_result_problems("rr", summary, 1000)
        assert code != 0
    assert rc.decoded_result_problems("rr", _rr_summary(1000), True)[0] != 0


def test_a_legacy_summary_without_the_new_counters_still_validates() -> None:
    legacy = {k: v for k, v in _rr_summary(1000).items() if k not in ("recovered_records", "invalid_json_lines")}
    assert rc.decoded_result_problems("rr", legacy, 1000) == (0, [])


def test_a_chunk_with_one_recovered_record_commits_and_records_it(tmp_path: Path, monkeypatch) -> None:
    uploads: list[str] = []

    def run(command, check=False, **kwargs):
        if command and command[0] == "upload":
            uploads.append(Path(command[1]).name)
        return _ok_run(command)

    def convert(w, j, m, s):
        gzip.open(j, "wt").close()
        n = sum(1 for _ in Path(str(w).removesuffix(".warts") + ".targets.txt").open())
        return 0, "", _rr_summary(n, recovered=1)

    monkeypatch.setattr(rc, "MAX_UNDECODABLE_FRACTION", 0.5)  # 1 record in a 2-target test chunk
    monkeypatch.setattr(rc.subprocess, "run", run)
    monkeypatch.setattr(rc, "convert_chunk_to_jsonl", convert)
    result = _run_chunks(tmp_path, measurement="rr", count=2, checkpoint=["upload", "{artifact}"])

    assert result["committed"] == 1
    assert uploads[-1].endswith(".metadata.json")
    assert result["chunks"][0]["parsed_summary"]["recovered_records"] == 1


def test_single_shot_conversion_counts_a_bad_line_instead_of_raising(tmp_path: Path, monkeypatch) -> None:
    class FakeProcess:
        def __init__(self) -> None:
            import io
            self.stdout = io.StringIO('{"type":"ping","dst":"192.0.2.1","flags":["v4rr"]}\n{"bad":\n')

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(rc.subprocess, "Popen", lambda *a, **k: FakeProcess())
    code, _stderr, summary = rc.convert_and_summarize(tmp_path / "r.warts", "rr", tmp_path / "e")
    assert code == 0 and summary["invalid_json_lines"] == 1


def test_record_destination_recovers_from_a_broken_record() -> None:
    assert rc.record_destination(BROKEN_RR, "rr") == "117.139.1.2"
    assert rc.record_destination('{"type":"ping","dst":"192.0.2.9"}\n', "rr") == "192.0.2.9"
    assert rc.record_destination('{"type":"cycle-stop"}\n', "rr") is None


# --- Repairing chunks rejected under the old rule -----------------------------


def _rejected(targets: int = 184885, **overrides) -> dict:
    record = {
        "measurement": "rr", "chunk": 7, "plan_fingerprint": PLAN, "targets": targets,
        "target_count": targets, "scamper_return_code": 0, "converter_return_code": 0,
        "return_code": rc.UNPARSEABLE_OUTPUT, "parsed_summary": None,
        "validation_problems": ["decoded output could not be parsed"],
    }
    return {**record, **overrides}


def test_a_chunk_rejected_only_for_one_bad_line_is_repaired() -> None:
    marker, reasons = rc.repaired_marker(_rejected(), _rr_summary(184885, recovered=1), "2026-12-08T00:00:00+00:00")
    assert reasons == []
    assert marker["return_code"] == 0 and marker["validation_problems"] == []
    assert marker["parsed_summary"]["recovered_records"] == 1
    assert marker["repaired_at"] == "2026-12-08T00:00:00+00:00"
    # The repaired marker must pass the same check a resuming worker applies.
    objects = {_marker_name(7): 10, _warts_name(7): 5}
    assert rc.validated_completed_chunks(
        objects, {_marker_name(7): marker}.__getitem__, PLAN, "rr") == {7}


def test_repair_refuses_chunks_that_really_failed() -> None:
    summary = _rr_summary(184885, recovered=1)
    for bad in (_rejected(scamper_return_code=1), _rejected(converter_return_code=2),
                _rejected(return_code=rc.DESTINATION_COUNT_MISMATCH,
                          validation_problems=["decoded destination count does not match"])):
        marker, reasons = rc.repaired_marker(bad, summary, "t")
        assert marker is None and reasons


def test_repair_refuses_when_the_redecoded_output_still_fails() -> None:
    marker, reasons = rc.repaired_marker(_rejected(), _rr_summary(184885, recovered=500), "t")
    assert marker is None and reasons


def test_resume_rejects_a_repaired_marker_whose_warts_was_replaced() -> None:
    """Codex R2-2: a repaired marker vouches for one warts generation only."""
    marker, _ = rc.repaired_marker(_rejected(), _rr_summary(184885, recovered=1), "t")
    marker["warts_object"] = {"name": _warts_name(7), "generation": 1}
    objects = {_marker_name(7): 10, _warts_name(7): 5}
    read = {_marker_name(7): marker}.__getitem__
    assert rc.validated_completed_chunks(objects, read, PLAN, "rr", {_warts_name(7): 1}) == {7}
    assert rc.validated_completed_chunks(objects, read, PLAN, "rr", {_warts_name(7): 2}) == set()
