"""Commit chunks that were rejected only because sc_warts2json wrote a bad line.

Until undecodable lines were tolerated, a single invalid JSON line from
sc_warts2json (an RR ping answered by ICMP parameter-problem quoting a garbled
RR option) failed the whole chunk with UNPARSEABLE_OUTPUT, although scamper and
the converter both exited 0 and the raw warts was uploaded beside a
``.failed.json``. On 2026-12-06 that rejected 21 GCP premium and 23 GCP
standard RR chunks.

For every ``.failed.json`` under a run prefix this decodes the uploaded warts
again with the worker's own converter and, when ``run_campaign.repaired_marker``
accepts it, writes the commit marker the chunk should have had. Nothing is
re-measured, a chunk that failed for any other reason is left alone, and an
existing object is never overwritten. Dry run unless --apply.

Run on the controller, which has sc_warts2json and the bucket credentials:

  cd /opt/scamper-cloud/current && sudo scamper-controller-run \\
      .venv/bin/python -m controller.repair_chunks runs/monthly/20261206/gcp/
"""
from __future__ import annotations

import argparse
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
    def names(self, prefix: str) -> list[str]: ...
    def read_text(self, name: str) -> str: ...
    def download(self, name: str, path: Path) -> None: ...
    def create(self, name: str, text: str) -> None: ...


class GcsBucket:
    def __init__(self, bucket_name: str) -> None:
        from google.cloud import storage

        self._bucket = storage.Client().bucket(bucket_name)
        self._client = self._bucket.client

    def names(self, prefix: str) -> list[str]:
        return [blob.name for blob in self._client.list_blobs(self._bucket, prefix=prefix)]

    def read_text(self, name: str) -> str:
        return self._bucket.blob(name).download_as_text()

    def download(self, name: str, path: Path) -> None:
        self._bucket.blob(name).download_to_filename(str(path))

    def create(self, name: str, text: str) -> None:
        # if_generation_match=0: fail rather than replace an existing object.
        self._bucket.blob(name).upload_from_string(
            text, content_type="application/json", if_generation_match=0
        )


def decode_with_worker_converter(warts: Path, measurement: str) -> dict[str, Any] | None:
    stem = warts.with_suffix("")
    code, _stderr, summary = rc.convert_chunk_to_jsonl(
        warts, Path(f"{stem}.jsonl.gz"), measurement, Path(f"{stem}.stderr")
    )
    return summary if code == 0 else None


def repair(
    bucket: Bucket,
    prefix: str,
    *,
    workdir: Path,
    apply: bool,
    decode: Callable[[Path, str], dict[str, Any] | None] = decode_with_worker_converter,
    now: Callable[[], str] = lambda: datetime.now(timezone.utc).isoformat(),
) -> dict[str, Any]:
    names = set(bucket.names(prefix))
    report: dict[str, Any] = {
        "prefix": prefix, "applied": apply, "repairable": [],
        "already_committed": [], "not_repairable": {},
    }
    for failed in sorted(n for n in names if n.endswith(FAILED_SUFFIX)):
        stem = failed.removesuffix(FAILED_SUFFIX)
        marker_name, warts_name = f"{stem}.metadata.json", f"{stem}.warts"
        if marker_name in names:
            report["already_committed"].append(failed)
            continue
        if warts_name not in names:
            report["not_repairable"][failed] = ["no uploaded warts"]
            continue
        record = json.loads(bucket.read_text(failed))
        local = workdir / Path(warts_name).name
        bucket.download(warts_name, local)
        try:
            summary = decode(local, record.get("measurement", ""))
        finally:
            local.unlink(missing_ok=True)
        marker, reasons = rc.repaired_marker(record, summary, now())
        if marker is None:
            report["not_repairable"][failed] = reasons
            continue
        if apply:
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
