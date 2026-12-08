"""Commit chunks that were rejected only because sc_warts2json wrote a bad line.

Until undecodable lines were tolerated, a single invalid JSON line from
sc_warts2json (an RR ping answered by ICMP parameter-problem quoting a garbled
RR option) failed the whole chunk with UNPARSEABLE_OUTPUT, although scamper and
the converter both exited 0 and the raw warts was uploaded beside a
``.failed.json``. On 2026-12-06 that rejected 21 GCP premium and 23 GCP
standard RR chunks.

For every ``.failed.json`` under a run prefix this decodes the uploaded warts
again (exactly the listed version) with the worker's own converter. It writes
the commit marker the chunk should have had only if ``run_campaign.repaired_marker``
accepts the result and the decoded destinations are exactly the chunk's number
of distinct targets, all from the registered target list (verified against the
record's normalized_target_sha256). The marker records the warts generation it
vouches for. Nothing is re-measured, a chunk that failed for any other reason
is left alone, and an existing object is never overwritten. Dry run unless
--apply.

Run on the controller, which has sc_warts2json and the bucket credentials:

  cd /opt/scamper-cloud/current && sudo scamper-controller-run \\
      .venv/bin/python -m controller.repair_chunks runs/monthly/20261206/gcp/
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "experiments/common"))
import run_campaign as rc  # noqa: E402

DEFAULT_BUCKET = "nsf-2148275-66720-scamper-measurements"
FAILED_SUFFIX = ".failed.json"


class Bucket(Protocol):
    def objects(self, prefix: str) -> dict[str, dict[str, Any]]: ...
    def read_text(self, name: str, generation: int) -> str: ...
    def download(self, name: str, path: Path, generation: int) -> None: ...
    def generation(self, name: str) -> int | None: ...
    def create(self, name: str, text: str) -> None: ...


class GcsBucket:
    def __init__(self, bucket_name: str) -> None:
        from google.cloud import storage

        self._bucket = storage.Client().bucket(bucket_name)
        self._client = self._bucket.client

    def objects(self, prefix: str) -> dict[str, dict[str, Any]]:
        return {
            blob.name: {"generation": blob.generation, "size": blob.size, "crc32c": blob.crc32c}
            for blob in self._client.list_blobs(self._bucket, prefix=prefix)
        }

    def read_text(self, name: str, generation: int) -> str:
        return self._bucket.blob(name, generation=generation).download_as_text()

    def download(self, name: str, path: Path, generation: int) -> None:
        # Exactly the listed version: a replacement written meanwhile is not read.
        self._bucket.blob(name, generation=generation).download_to_filename(str(path))

    def generation(self, name: str) -> int | None:
        blob = self._bucket.get_blob(name)
        return blob.generation if blob is not None else None

    def create(self, name: str, text: str) -> None:
        # if_generation_match=0: fail rather than replace an existing object.
        self._bucket.blob(name).upload_from_string(
            text, content_type="application/json", if_generation_match=0
        )


def decode_with_worker_converter(warts: Path, measurement: str) -> tuple[dict[str, Any] | None, list[str]]:
    """The worker's summary of a warts and every destination it decodes to."""
    stem = warts.with_suffix("")
    jsonl = Path(f"{stem}.jsonl.gz")
    code, _stderr, summary = rc.convert_chunk_to_jsonl(
        warts, jsonl, measurement, Path(f"{stem}.stderr")
    )
    destinations: list[str] = []
    if code == 0:
        with gzip.open(jsonl, "rt", encoding="utf-8") as lines:
            for line in lines:
                destination = rc.record_destination(line, measurement)
                if destination:
                    destinations.append(destination)
    jsonl.unlink(missing_ok=True)
    return (summary if code == 0 else None), destinations


class RegisteredTargets:
    """The normalized target list a chunk was cut from, verified by its digest."""

    def __init__(self) -> None:
        self._cache: dict[str, set[str]] = {}

    def __call__(self, record: dict[str, Any]) -> set[str]:
        path, digest = record.get("target_source"), record.get("normalized_target_sha256")
        if not path or not digest:
            raise ValueError("record names no target_source / normalized_target_sha256")
        if path not in self._cache:
            data = Path(path).read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"{path} does not match normalized_target_sha256 {digest}")
            self._cache[path] = set(data.decode().split())
        return self._cache[path]


def coverage_problems(destinations: list[str], targets: set[str], target_count: int) -> list[str]:
    """Why the decoded destinations are not exactly target_count distinct registered targets."""
    problems = []
    distinct = set(destinations)
    if len(destinations) != target_count:
        problems.append(f"{len(destinations)} decoded destinations != {target_count} targets")
    if len(distinct) != len(destinations):
        problems.append(f"{len(destinations) - len(distinct)} duplicate destinations")
    unregistered = distinct - targets
    if unregistered:
        problems.append(f"{len(unregistered)} destinations are not registered targets, "
                        f"e.g. {sorted(unregistered)[:3]}")
    return problems


def repair(
    bucket: Bucket,
    prefix: str,
    *,
    workdir: Path,
    apply: bool,
    decode: Callable[[Path, str], tuple[dict[str, Any] | None, list[str]]] = decode_with_worker_converter,
    targets_for: Callable[[dict[str, Any]], set[str]] | None = None,
    now: Callable[[], str] = lambda: datetime.now(timezone.utc).isoformat(),
) -> dict[str, Any]:
    targets_for = targets_for or RegisteredTargets()
    objects = bucket.objects(prefix)
    report: dict[str, Any] = {
        "prefix": prefix, "applied": apply, "repairable": [],
        "already_committed": [], "not_repairable": {},
    }
    for failed in sorted(n for n in objects if n.endswith(FAILED_SUFFIX)):
        stem = failed.removesuffix(FAILED_SUFFIX)
        marker_name, warts_name = f"{stem}.metadata.json", f"{stem}.warts"
        if marker_name in objects:
            report["already_committed"].append(failed)
            continue
        warts = objects.get(warts_name)
        if not warts or not warts.get("size"):
            report["not_repairable"][failed] = ["no uploaded warts"]
            continue
        record = json.loads(bucket.read_text(failed, objects[failed]["generation"]))
        local = workdir / Path(warts_name).name
        bucket.download(warts_name, local, warts["generation"])
        try:
            summary, destinations = decode(local, record.get("measurement", ""))
        finally:
            local.unlink(missing_ok=True)
        marker, reasons = rc.repaired_marker(record, summary, now())
        if marker is not None:
            try:
                reasons = coverage_problems(destinations, targets_for(record), record["target_count"])
            except (OSError, ValueError) as error:
                reasons = [f"target list unavailable: {error}"]
        if reasons:
            report["not_repairable"][failed] = reasons
            continue
        # Bind the marker to the exact data object that was checked.
        marker["warts_object"] = {"name": warts_name, "generation": warts["generation"],
                                  "crc32c": warts.get("crc32c")}
        if apply:
            if bucket.generation(warts_name) != warts["generation"]:
                report["not_repairable"][failed] = ["warts changed while it was being checked"]
                continue
            bucket.create(marker_name, json.dumps(marker, indent=2) + "\n")
        report["repairable"].append(marker_name)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("prefix", help="run object prefix, e.g. runs/monthly/20261206/gcp/")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--apply", action="store_true", help="write the markers")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="repair-chunks-") as workdir:
        report = repair(GcsBucket(args.bucket), args.prefix, workdir=Path(workdir), apply=args.apply)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
