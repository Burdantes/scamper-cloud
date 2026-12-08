#!/usr/bin/env python3
"""Run IPv4/IPv6 traceroute and IPv4 Record Route on one probe node."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import random
import re
import secrets
import shlex
import socket
import gzip
import subprocess
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator


MEASUREMENT_COMMANDS = {
    "trace": "trace -m 20 -g 8 -w 3 -q 2 -P ICMP{payload_option}",
    "trace6": "trace -m 20 -g 8 -w 3 -q 2 -P ICMP{payload_option}",
    "rr": "ping -P icmp-echo -R -c 1 -W {timeout}{payload_option}",
}
MEASUREMENT_FAMILIES = {"trace": 4, "trace6": 6, "rr": 4}
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


def artifact_path(output_prefix: Path, suffix: str) -> Path:
    return Path(f"{output_prefix}.{suffix}")


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def sha256_hex(value: str) -> str:
    if SHA256_PATTERN.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(
            "SHA-256 must contain 64 lowercase hexadecimal digits"
        )
    return value


def probe_payload_text(value: str) -> str:
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError as error:
        raise argparse.ArgumentTypeError(
            "probe payload must contain ASCII text"
        ) from error
    if not encoded:
        raise argparse.ArgumentTypeError("probe payload must not be empty")
    if len(encoded) > 128:
        raise argparse.ArgumentTypeError("probe payload must be at most 128 bytes")
    return value


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_and_count_targets(path: Path, *, expected_family: int = 4) -> int:
    target_count = 0
    with path.open("r", encoding="utf-8") as source:
        for line_number, raw_line in enumerate(source, start=1):
            value = raw_line.strip()
            if not value:
                raise ValueError(f"blank target on line {line_number}")
            try:
                address = ipaddress.ip_address(value)
            except ValueError as error:
                raise ValueError(
                    f"invalid IP target on line {line_number}: {value!r}"
                ) from error
            if address.version != expected_family:
                raise ValueError(
                    f"non-IPv{expected_family} target on line {line_number}: {value!r}"
                )
            if value != str(address):
                raise ValueError(
                    f"non-canonical IPv{expected_family} target on line "
                    f"{line_number}: {value!r}"
                )
            target_count += 1
    if target_count == 0:
        raise ValueError(f"target file is empty: {path}")
    return target_count


def verify_target_contract(
    path: Path,
    *,
    expected_count: int | None,
    expected_sha256: str | None,
    expected_family: int = 4,
) -> tuple[int, str, str]:
    if (expected_count is None) != (expected_sha256 is None):
        raise ValueError(
            "registered target count and SHA-256 must be provided together"
        )
    if expected_count is None or expected_sha256 is None:
        target_count = validate_and_count_targets(
            path, expected_family=expected_family
        )
        return target_count, sha256_file(path), f"strict-ipv{expected_family}-parse"

    actual_sha256 = sha256_file(path)
    if actual_sha256 != expected_sha256:
        raise ValueError(
            f"registered target SHA-256 mismatch for {path}: "
            f"{actual_sha256} != {expected_sha256}"
        )
    return expected_count, actual_sha256, "registered-sha256"


def shuffle_targets(
    source: Path,
    destination: Path,
    *,
    memory_limit: str = "128M",
    seed: int | None = None,
) -> tuple[int, list[str]]:
    # A caller that intends to resume must pin the seed: a random one reorders
    # the targets, and chunk N would then cover different addresses than the
    # chunk N already in the bucket.
    seed = secrets.randbits(64) if seed is None else seed
    random_source = artifact_path(destination, "random-source.tmp")
    random_source.write_bytes(random.Random(seed).randbytes(1024 * 1024))
    command = [
        "sort",
        "--random-sort",
        f"--random-source={random_source}",
        f"--buffer-size={memory_limit}",
        f"--temporary-directory={destination.parent}",
        f"--output={destination}",
        str(source),
    ]
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    try:
        completed = subprocess.run(command, check=False, env=environment)
    finally:
        random_source.unlink(missing_ok=True)
    if completed.returncode != 0:
        raise RuntimeError(
            f"external target shuffle failed with return code {completed.returncode}"
        )
    return seed, command


def flags_for(record: dict[str, Any]) -> set[str]:
    flags = record.get("flags", [])
    if isinstance(flags, str):
        return {
            part.strip() for part in flags.replace(",", " ").split() if part.strip()
        }
    if isinstance(flags, list):
        return {str(flag) for flag in flags}
    return set()


# The sc_warts2json record type each measurement produces.
MEASUREMENT_RECORD_TYPES = {"trace": "trace", "trace6": "trace", "rr": "ping"}


def recover_malformed_record(raw_line: str, measurement: str) -> dict[str, Any] | None:
    """Destination and flags of a malformed line that is the one known converter defect.

    sc_warts2json writes invalid JSON for an RR ping answered by ICMP
    parameter-problem quoting a garbled RR option: the reply's RR address list
    is cut off mid-string. Everything before "responses" is the record's own
    top-level fields and is intact. Only that defect is recovered: an RR
    measurement's ping record, carrying an RR list, whose top-level (not
    nested) dst is an IPv4 address. Any other malformed line is unaccounted for.
    """
    if measurement != "rr" or '"RR":[' not in raw_line:
        return None
    # Everything before the "responses" key is the record's own top-level
    # fields (nested "start" included); closing it makes it parseable, which
    # reads the true top-level dst and never one nested inside a reply.
    head, separator, _rest = raw_line.partition('"responses"')
    if not separator:
        return None
    try:
        fields = json.loads(head.rstrip().rstrip(",") + "}")
    except json.JSONDecodeError:
        return None
    if not isinstance(fields, dict) or fields.get("type") != MEASUREMENT_RECORD_TYPES["rr"]:
        return None
    destination = fields.get("dst")
    try:
        version = ipaddress.ip_address(destination).version
    except (TypeError, ValueError):
        return None
    if version != MEASUREMENT_FAMILIES["rr"]:
        return None
    flags = fields.get("flags")
    flags = [str(flag) for flag in flags] if isinstance(flags, list) else []
    return {"type": fields["type"], "dst": destination, "flags": flags}


def record_destination(raw_line: str, measurement: str) -> str | None:
    """The destination of one decoded line, recovering it from a malformed record."""
    try:
        record = json.loads(raw_line)
    except json.JSONDecodeError:
        recovered = recover_malformed_record(raw_line, measurement)
        return recovered["dst"] if recovered else None
    return record.get("dst") if isinstance(record, dict) else None


def summarize_json_lines(lines: Iterable[str], measurement: str) -> dict[str, Any]:
    record_types: Counter[str] = Counter()
    destination_count = 0
    rr_requested_records = 0
    rr_responses_with_data = 0
    destination_families: Counter[str] = Counter()
    first_record: dict[str, Any] | None = None
    sample: dict[str, Any] | None = None
    invalid_lines = 0
    recovered_records = 0

    for line_number, raw_line in enumerate(lines, start=1):
        if not raw_line.strip():
            continue
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError:
            recovered = recover_malformed_record(raw_line, measurement)
            if recovered is None:
                invalid_lines += 1
                continue
            # Counted like a decoded record; the raw warts is intact.
            recovered_records += 1
            record = recovered
        if first_record is None:
            first_record = record
        if sample is None and record.get("dst"):
            sample = record
        record_type = str(record.get("type", "unknown"))
        record_types[record_type] += 1
        destination = record.get("dst")
        if destination:
            destination_count += 1
            try:
                destination_families[f"ipv{ipaddress.ip_address(destination).version}"] += 1
            except ValueError:
                destination_families["invalid"] += 1
        if record_type == "ping" and "v4rr" in flags_for(record):
            rr_requested_records += 1
        for response in record.get("responses", []) or []:
            if isinstance(response, dict) and response.get("RR"):
                rr_responses_with_data += 1

    return {
        "measurement": measurement,
        "record_count": sum(record_types.values()),
        "destination_count": destination_count,
        "record_types": dict(sorted(record_types.items())),
        "destination_address_families": dict(sorted(destination_families.items())),
        "record_route_requested_records": rr_requested_records,
        "record_route_responses_with_data": rr_responses_with_data,
        "invalid_json_lines": invalid_lines,
        "recovered_records": recovered_records,
        "sample": sample or first_record,
    }


# Return codes for decoded output that is unusable although every process
# exited 0. Shared by single-shot and chunked measurements so a chunk is held to
# the same standard as a whole-measurement file.
UNPARSEABLE_OUTPUT = 64
MISSING_RR_FLAG = 65
DESTINATION_COUNT_MISMATCH = 66
UNEXPECTED_ADDRESS_FAMILY = 67
TOO_MANY_UNDECODABLE_LINES = 68
# Largest share of a result's records that may fail to decode. One line in
# 184,885 was seen on 2026-12-06; anything near this bound is a different fault.
MAX_UNDECODABLE_FRACTION = 0.001


def decoded_result_problems(
    measurement: str, summary: dict[str, Any] | None, target_count: int
) -> tuple[int, list[str]]:
    """The first failing return code and every problem with a decoded result."""
    if summary is None:
        return UNPARSEABLE_OUTPUT, ["decoded output could not be parsed"]
    problems: list[tuple[int, str]] = []
    if measurement == "rr" and not summary.get("record_route_requested_records"):
        problems.append((MISSING_RR_FLAG, "decoded RR results do not contain the v4rr flag"))
    # Counters persisted in older or hand-edited metadata are not trusted:
    # anything but a non-negative int is grounds to measure again.
    counters = {key: summary.get(key, 0) for key in ("invalid_json_lines", "recovered_records")}
    for key, value in counters.items():
        if type(value) is not int or value < 0:
            problems.append((UNPARSEABLE_OUTPUT, f"{key} is not a non-negative integer: {value!r}"))
    if type(target_count) is not int or target_count <= 0:
        problems.append((DESTINATION_COUNT_MISMATCH, f"target count is not a positive integer: {target_count!r}"))
    if problems:
        return problems[0][0], [message for _code, message in problems]
    invalid, recovered = counters["invalid_json_lines"], counters["recovered_records"]
    if invalid:
        problems.append((UNPARSEABLE_OUTPUT,
                         f"{invalid} malformed lines are not recognisable "
                         f"{MEASUREMENT_RECORD_TYPES.get(measurement)} records"))
    # Recovered records are already included in destination_count.
    decoded_destinations = summary.get("destination_count")
    if decoded_destinations != target_count:
        problems.append((DESTINATION_COUNT_MISMATCH,
                         "decoded destination count does not match target count: "
                         f"{decoded_destinations} != {target_count}"))
    expected_family = f"ipv{MEASUREMENT_FAMILIES[measurement]}"
    unexpected = set(summary.get("destination_address_families", {})) - {expected_family}
    if unexpected:
        problems.append((UNEXPECTED_ADDRESS_FAMILY,
                         "decoded destinations contain unexpected address families: "
                         + ", ".join(sorted(unexpected))))
    if recovered > target_count * MAX_UNDECODABLE_FRACTION:
        problems.append((TOO_MANY_UNDECODABLE_LINES,
                         f"{recovered} undecodable records exceed {MAX_UNDECODABLE_FRACTION:.1%} "
                         f"of {target_count} targets"))
    if not problems:
        return 0, []
    return problems[0][0], [message for _code, message in problems]


def repaired_marker(
    record: dict[str, Any], summary: dict[str, Any] | None, repaired_at: str
) -> tuple[dict[str, Any] | None, list[str]]:
    """A commit marker for a chunk rejected only because its output did not parse.

    Before undecodable lines were tolerated, one bad sc_warts2json line made a
    chunk fail with UNPARSEABLE_OUTPUT although scamper and the converter both
    succeeded and the raw warts was uploaded. Given the summary of that warts
    decoded again, return the marker the chunk should have had, or None and the
    reasons it still does not qualify. Only that one kind of rejection is
    repairable; a chunk that failed for any other reason stays failed.
    """
    reasons = []
    if record.get("scamper_return_code") != 0:
        reasons.append(f"scamper_return_code={record.get('scamper_return_code')}")
    if record.get("converter_return_code") != 0:
        reasons.append(f"converter_return_code={record.get('converter_return_code')}")
    if record.get("return_code") != UNPARSEABLE_OUTPUT:
        reasons.append(f"rejected for return_code={record.get('return_code')}, not unparseable output")
    target_count = record.get("target_count")
    _code, problems = decoded_result_problems(record.get("measurement", ""), summary, target_count)
    reasons.extend(problems)
    if reasons:
        return None, reasons
    marker = {
        **record,
        "parsed_summary": summary,
        "return_code": 0,
        "validation_problems": [],
        "repaired_at": repaired_at,
        "repair_reason": "rejected for unparseable output; re-decoded under the undecodable-line rule",
    }
    return marker, []


def convert_and_summarize(
    warts_path: Path, measurement: str, stderr_path: Path
) -> tuple[int, str, dict[str, Any] | None]:
    converter_command = ["sc_warts2json", str(warts_path)]
    try:
        with stderr_path.open("w+", encoding="utf-8") as converter_stderr:
            process = subprocess.Popen(
                converter_command,
                stdout=subprocess.PIPE,
                stderr=converter_stderr,
                text=True,
            )
            if process.stdout is None:
                raise RuntimeError("converter stdout pipe was not created")
            summary = summarize_json_lines(process.stdout, measurement)
            process.stdout.close()
            return_code = process.wait()
            converter_stderr.seek(0)
            stderr = converter_stderr.read().strip()
    except FileNotFoundError:
        return 127, "sc_warts2json was not found", None
    finally:
        stderr_path.unlink(missing_ok=True)
    return return_code, stderr, summary if return_code == 0 else None



def chunk_plan(target_sha256: str, chunk_size: int, measurement: str) -> tuple[str, int]:
    """Fingerprint and shuffle seed for a chunking plan.

    Resuming by chunk index is only sound if the resumed run reproduces the
    exact same ordering, so the seed is derived from the inputs rather than
    drawn at random. The fingerprint travels in each chunk's file name, which
    lets a resumed run prove from a bucket listing alone that the uploaded
    chunks belong to the same plan. Anything different - another target file,
    another chunk size - yields a different fingerprint and nothing is skipped.
    """
    material = f"{target_sha256}:{measurement}:{chunk_size}".encode()
    digest = hashlib.sha256(material).hexdigest()
    return digest[:12], int(digest[:16], 16)


def chunk_target_file(
    source: Path, chunk_size: int, output_prefix: Path, measurement: str,
    name_suffix: str = "",
) -> list[Path]:
    """Split a shuffled target list into fixed-size chunk files.

    Chunking is what makes a broken campaign resumable: each chunk is measured,
    converted and uploaded on its own, so an interrupted run loses at most one
    chunk instead of everything since it started.
    """
    if chunk_size <= 0:
        return [source]
    chunks: list[Path] = []
    handle = None
    written = 0
    try:
        with source.open("r", encoding="utf-8") as targets:
            for line in targets:
                if not line.strip():
                    continue
                if handle is None or written == chunk_size:
                    if handle is not None:
                        handle.close()
                    path = artifact_path(
                        output_prefix,
                        f"{measurement}{name_suffix}.part-{len(chunks) + 1:05d}.targets.txt",
                    )
                    chunks.append(path)
                    handle = path.open("w", encoding="utf-8")
                    written = 0
                handle.write(line if line.endswith("\n") else line + "\n")
                written += 1
    finally:
        if handle is not None:
            handle.close()
    return chunks


def rebuild_chunk_targets(
    target_file: Path, normalized_sha256: str, chunk_size: int, measurement: str,
    workdir: Path,
) -> tuple[str, list[Path]]:
    """Reproduce a worker's chunk files: same plan seed, same shuffle, same split.

    Returns the plan fingerprint and the chunk files. Callers must still check
    a chunk against the shuffled_target_sha256 its record carries; a different
    sort or Python build would change the order, and that check catches it.
    """
    fingerprint, seed = chunk_plan(normalized_sha256, chunk_size, measurement)
    shuffled = workdir / f"{measurement}.plan-{fingerprint}.shuffled.txt"
    shuffle_targets(target_file, shuffled, seed=seed)
    chunks = chunk_target_file(shuffled, chunk_size, workdir / "rebuilt", measurement,
                               f".plan-{fingerprint}")
    shuffled.unlink(missing_ok=True)
    return fingerprint, chunks


def convert_chunk_to_jsonl(
    warts_path: Path, jsonl_path: Path, measurement: str, stderr_path: Path
) -> tuple[int, str, dict[str, Any] | None]:
    """Stream sc_warts2json into a gzipped JSONL chunk and summarise it."""
    converter_command = ["sc_warts2json", str(warts_path)]
    try:
        with stderr_path.open("w+", encoding="utf-8") as converter_stderr:
            process = subprocess.Popen(
                converter_command,
                stdout=subprocess.PIPE,
                stderr=converter_stderr,
                text=True,
            )
            if process.stdout is None:
                raise RuntimeError("converter stdout pipe was not created")
            # Summarise while streaming: a 200k-traceroute chunk held in a list
            # was hundreds of MB and OOM-killed 1 GiB workers (2026-10-12).
            with gzip.open(jsonl_path, "wt", encoding="utf-8") as jsonl:

                def written_lines() -> Iterator[str]:
                    for line in process.stdout:
                        jsonl.write(line)
                        yield line

                # Undecodable lines are counted in the summary, never dropped
                # from the JSONL; the raw warts stays the source of truth.
                summary = summarize_json_lines(written_lines(), measurement)
            process.stdout.close()
            return_code = process.wait()
            converter_stderr.seek(0)
            stderr = converter_stderr.read().strip()
    except FileNotFoundError:
        return 127, "sc_warts2json was not found", None
    finally:
        stderr_path.unlink(missing_ok=True)
    return return_code, stderr, summary if return_code == 0 else None


CHUNK_MARKER = re.compile(r"plan-(?P<plan>[0-9a-f]{12})\.part-(?P<index>\d{5})\.metadata\.json$")


def completed_chunk_indices_from_names(names: Iterable[str], fingerprint: str) -> set[int]:
    """Chunk numbers of this plan whose commit marker is among the given object names."""
    done = set()
    for name in names:
        match = CHUNK_MARKER.search(name.strip())
        if match and match.group("plan") == fingerprint:
            done.add(int(match.group("index")))
    return done


def list_chunk_objects(prefix_uri: str) -> list[Any]:
    """Every object below gs://bucket/prefix, recursively, with its size.

    Uses the worker's upload.py credentials, the same ones its uploads use.
    """
    from upload import storage_client  # shipped next to this script on every worker

    bucket, _, prefix = prefix_uri.removeprefix("gs://").partition("/")
    return list(storage_client().list_blobs(bucket, prefix=prefix))


def validated_completed_chunks(
    object_sizes: dict[str, int],
    read_marker: Callable[[str], dict[str, Any]],
    fingerprint: str,
    measurement: str,
    object_generations: dict[str, int] | None = None,
) -> set[int]:
    """Chunks of this plan with a commit marker that checks out.

    A marker's name is not proof. Before 2026-12 a failed chunk's metadata could
    reach the bucket under the marker name through the worker's final upload,
    and a chunk could commit with rc 0 and unusable output (2026-10-12 Azure
    trace6 committed empty chunks). So a marker counts only if it records
    success for this measurement, plan and chunk, its stored decoded summary
    passes the same checks a new chunk must pass, and its raw warts sits beside
    it, non-empty. Missing evidence means the chunk is measured again.
    """
    done: set[int] = set()
    for name in sorted(object_sizes):
        match = CHUNK_MARKER.search(name)
        if not match or match.group("plan") != fingerprint:
            continue
        index = int(match.group("index"))
        if index in done:
            continue
        warts = name.removesuffix(".metadata.json") + ".warts"
        if object_sizes.get(warts, 0) <= 0:
            print(f"CHUNK_MARKER_REJECTED {name}: no data object {warts}", flush=True)
            continue
        try:
            marker = read_marker(name)
            identity_ok = (
                marker.get("return_code") == 0
                and marker.get("measurement") == measurement
                and marker.get("plan_fingerprint") == fingerprint
                and marker.get("chunk") == index
            )
            # A repaired marker vouches for one exact warts version; a
            # replacement written later is not covered by it.
            pinned = marker.get("warts_object")
            if pinned and object_generations is not None:
                if pinned.get("name") != warts or object_generations.get(warts) != pinned.get("generation"):
                    identity_ok = False
            target_count = marker.get("target_count")
            _code, problems = decoded_result_problems(
                measurement, marker.get("parsed_summary"), target_count
            )
            if not isinstance(target_count, int) or target_count <= 0:
                problems.append(f"no positive target_count: {target_count!r}")
        except Exception as error:  # unreadable, not JSON, or malformed fields
            print(f"CHUNK_MARKER_REJECTED {name}: {type(error).__name__}: {error}", flush=True)
            continue
        if not identity_ok or problems:
            print(
                f"CHUNK_MARKER_REJECTED {name}: return_code={marker.get('return_code')} "
                f"measurement={marker.get('measurement')} problems={problems}",
                flush=True,
            )
            continue
        done.add(index)
    return done


def bucket_completed_chunks(prefix_uri: str, fingerprint: str, measurement: str) -> set[int]:
    """Chunks of this plan already committed under prefix_uri; empty if unreadable.

    A listing failure must cost time, never data: measuring everything again is
    safe, skipping a chunk that is not really in the bucket is not.
    """
    try:
        blobs = {blob.name: blob for blob in list_chunk_objects(prefix_uri)}
    except Exception as error:  # credentials, network, library
        print(f"CHUNK_RESUME_UNAVAILABLE {prefix_uri}: {type(error).__name__}: {error}", flush=True)
        return set()
    done = validated_completed_chunks(
        {name: blob.size or 0 for name, blob in blobs.items()},
        lambda name: json.loads(blobs[name].download_as_text()),
        fingerprint,
        measurement,
        {name: blob.generation for name, blob in blobs.items()},
    )
    print(f"CHUNK_RESUME {prefix_uri} plan={fingerprint} committed={sorted(done)}", flush=True)
    return done


def completed_chunk_indices(path: Path | None, fingerprint: str | None = None) -> set[int]:
    """Chunk numbers that are provably complete in the bucket.

    Each chunk uploads its JSONL first and its metadata second, so the metadata
    object is the commit marker: seeing it proves the data that precedes it
    landed. A bare .jsonl.gz means the upload was interrupted and that chunk
    must be measured again. When a fingerprint is given, only chunks carrying
    it are eligible - chunks from a different plan are not interchangeable.
    """
    if path is None or not path.is_file():
        return set()
    pattern = re.compile(
        r"plan-(?P<plan>[0-9a-f]{12})\.part-(?P<index>\d{5})\.metadata\.json$"
    )
    done: set[int] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.search(line.strip())
        if not match:
            continue
        if fingerprint is not None and match.group("plan") != fingerprint:
            continue
        done.add(int(match.group("index")))
    return done


# Return code recorded for a measurement whose preflight check failed. It is
# distinct from scamper's own codes so a status.json reader can tell "never ran"
# from "ran and failed".
PREFLIGHT_FAILED = 3
PREFLIGHT_TIMEOUT_SECONDS = 1800


def run_preflight(command: str | None, measurement: str) -> dict[str, Any] | None:
    """Run the worker's pre-measurement check; return a failure record, or None.

    A worker can lose a usable source address hours into a campaign: on the
    2026-10-12 Azure run, 38 of 39 IPv6 workers passed the launch smoke test,
    then ~18 h later every trace6 probe failed with "scamper_icmp6_open: could
    not bind" and committed empty chunks with rc=0. Checking right before the
    measurement keeps that from being recorded as a measured region. Its output
    is not captured, so the network state it logs lands in the worker log.
    """
    if not command:
        return None
    argv = [part.format(measurement=measurement) for part in shlex.split(command)]
    started = utc_now()
    try:
        returncode = subprocess.run(argv, check=False, timeout=PREFLIGHT_TIMEOUT_SECONDS).returncode
    except subprocess.TimeoutExpired:
        returncode = None
    except OSError as err:
        print(f"PREFLIGHT_ERROR[{measurement}] {err}", flush=True)
        returncode = None
    if returncode == 0:
        print(f"PREFLIGHT_OK[{measurement}]", flush=True)
        return None
    print(f"PREFLIGHT_FAILED[{measurement}] return_code={returncode}; not measuring", flush=True)
    return {
        "preflight_failed": True,
        "preflight_command": argv,
        "preflight_return_code": returncode,
        "preflight_started_at": started.isoformat(),
        "preflight_finished_at": utc_now().isoformat(),
    }


def chunked_measurement_status(result: dict[str, Any]) -> int:
    """0 only when every chunk is in the bucket; a gap means the run is incomplete."""
    return 0 if result.get("committed") == result.get("chunk_count") else 1


def write_chunked_measurement_metadata(
    output_prefix: Path, measurement: str, result: dict[str, Any],
    common_metadata: dict[str, Any], *, target_count: int, plan_fingerprint: str,
    **extra: Any,
) -> Path:
    """The per-measurement summary a single-shot run writes, for a chunked run.

    Drivers expect <prefix>.<measurement>.metadata.json, and status.json lists it.
    """
    path = artifact_path(output_prefix, f"{measurement}.metadata.json")
    summary = {
        **common_metadata,
        **result,
        **extra,
        # Last, so the chunk loop's own "return_code" (the highest scamper exit
        # code) cannot mask a chunk that never committed.
        "measurement": measurement,
        "address_family": MEASUREMENT_FAMILIES[measurement],
        "target_count": target_count,
        "return_code": chunked_measurement_status(result),
        "plan_fingerprint": plan_fingerprint,
    }
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return path


def measurement_command(
    measurement: str,
    *,
    target_file: Path,
    warts_file: Path,
    rate_pps: int,
    rr_timeout_seconds: float,
    payload_text: str | None,
) -> list[str]:
    inner = MEASUREMENT_COMMANDS[measurement]
    payload_hex = payload_text.encode("ascii").hex() if payload_text else None
    payload_flag = "-B" if measurement == "rr" else "-p"
    payload_option = f" {payload_flag} {payload_hex}" if payload_hex else ""
    inner = inner.format(
        timeout=f"{rr_timeout_seconds:g}",
        payload_option=payload_option,
    )
    return [
        "scamper",
        "-c",
        inner,
        "-p",
        str(rate_pps),
        "-f",
        str(target_file),
        "-o",
        str(warts_file),
        "-O",
        "warts",
    ]


def run_measurement_in_chunks(
    measurement: str,
    *,
    shuffled_path: Path,
    output_prefix: Path,
    rate_pps: int,
    rr_timeout_seconds: float,
    payload_text: str | None,
    chunk_size: int,
    completed: set[int],
    checkpoint_command: list[str] | None,
    fingerprint: str = "",
    record_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure, convert and upload one chunk at a time.

    Each chunk is uploaded the moment it is converted, so the campaign's value
    accumulates in the bucket instead of existing only on a worker's disk until
    the very end. Chunks already present are skipped, which is what makes a
    rerun cheap.
    """
    plan = f".plan-{fingerprint}" if fingerprint else ""
    chunks = chunk_target_file(shuffled_path, chunk_size, output_prefix, measurement, plan)
    results: list[dict[str, Any]] = []
    for index, chunk_targets in enumerate(chunks, start=1):
        if index in completed:
            print(f"CHUNK_SKIPPED[{measurement}]={index}/{len(chunks)} already uploaded", flush=True)
            results.append({"chunk": index, "skipped": True})
            if checkpoint_command:
                # Already in the bucket: not pending, so the progress prober's
                # count of remaining chunk files stays honest on a resumed run.
                chunk_targets.unlink(missing_ok=True)
            continue
        stem = f"{measurement}{plan}.part-{index:05d}"
        warts_path = artifact_path(output_prefix, f"{stem}.warts")
        jsonl_path = artifact_path(output_prefix, f"{stem}.jsonl.gz")
        # The commit marker. Only a chunk that succeeded is ever written under
        # this name; a failure's record goes to failed_path instead, so neither
        # the checkpoint nor the worker's final "upload every <prefix>.* file"
        # step can publish it as a marker.
        metadata_path = artifact_path(output_prefix, f"{stem}.metadata.json")
        failed_path = artifact_path(output_prefix, f"{stem}.failed.json")
        stderr_path = artifact_path(output_prefix, f"{stem}.converter-stderr.tmp")

        command = measurement_command(
            measurement,
            target_file=chunk_targets,
            warts_file=warts_path,
            rate_pps=rate_pps,
            rr_timeout_seconds=rr_timeout_seconds,
            payload_text=payload_text,
        )
        print(f"CHUNK_COMMAND[{measurement}]={index}/{len(chunks)} {shlex.join(command)}", flush=True)
        started_at = utc_now()
        completed_run = subprocess.run(command, check=False)
        converter_code, converter_stderr, summary = convert_chunk_to_jsonl(
            warts_path, jsonl_path, measurement, stderr_path
        )
        finished_at = utc_now()
        record = {
            # The worker's identity (provider, region, node, probe IP), as in a
            # single-shot measurement's metadata; the chunk's own fields follow.
            **(record_extra or {}),
            "measurement": measurement,
            "chunk": index,
            "chunk_count": len(chunks),
            "targets": sum(1 for _ in chunk_targets.open(encoding="utf-8")),
            "scamper_return_code": completed_run.returncode,
            "converter_return_code": converter_code,
            "converter_stderr": converter_stderr,
            "parsed_summary": summary,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "jsonl_file": str(jsonl_path),
            "jsonl_sha256": sha256_file(jsonl_path) if jsonl_path.is_file() else None,
            "plan_fingerprint": fingerprint,
            "chunk_size": chunk_size,
            # What this chunk actually probed; scamper-analysis requires it.
            "shuffled_target_sha256": sha256_file(chunk_targets),
        }
        validation_code, problems = 0, []
        if completed_run.returncode == 0 and converter_code == 0:
            validation_code, problems = decoded_result_problems(
                measurement, summary, record["targets"]
            )
        chunk_succeeded = (
            completed_run.returncode == 0 and converter_code == 0 and validation_code == 0
        )
        # The fields scamper-analysis validates on every traceroute input, so a
        # chunk is checked exactly like a single-shot measurement file.
        record.update(
            measurement=measurement,
            address_family=MEASUREMENT_FAMILIES[measurement],
            target_count=record["targets"],
            return_code=completed_run.returncode or converter_code or validation_code,
            validation_problems=problems,
        )
        results.append(record)
        record_path = metadata_path if chunk_succeeded else failed_path

        def checkpoint(artifact: Path) -> None:
            values = {
                "artifact": str(artifact),
                "artifact_name": artifact.name,
                "measurement": measurement,
                "output_prefix": str(output_prefix),
            }
            subprocess.run([a.format_map(values) for a in checkpoint_command], check=True)

        if not checkpoint_command:
            record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        elif chunk_succeeded:
            # Raw warts first (what mapping reads), then the marker. The marker
            # is written only once its data is in the bucket, so an interrupted
            # upload leaves no marker on disk for anything to publish. JSONL is
            # only this worker's validation step and is not uploaded, which
            # would double the egress for no reader.
            if not warts_path.is_file() or warts_path.stat().st_size == 0:
                raise RuntimeError(f"cannot upload missing chunk artifact: {warts_path}")
            checkpoint(warts_path)
            record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            checkpoint(record_path)
        else:
            # Kept for inspection under non-marker names; the chunk stays
            # eligible for re-measurement.
            print(
                f"CHUNK_INCOMPLETE[{measurement}]={index} scamper={completed_run.returncode} "
                f"converter={converter_code} validation={validation_code}; "
                "not committing, it will be retried",
                flush=True,
            )
            record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
            for artifact in (warts_path, record_path):
                if artifact.is_file() and artifact.stat().st_size > 0:
                    checkpoint(artifact)
        if checkpoint_command:
            # Uploaded (and, if it succeeded, committed): drop the local copies so
            # the worker's final "upload every <prefix>.* file" step does not send
            # them again and the disk does not fill over a multi-day run.
            warts_path.unlink(missing_ok=True)
            jsonl_path.unlink(missing_ok=True)
            record_path.unlink(missing_ok=True)
            if chunk_succeeded:
                chunk_targets.unlink(missing_ok=True)
        print(
            f"CHUNK_COMPLETE[{measurement}]={index}/{len(chunks)} "
            f"targets={record['targets']} rc={completed_run.returncode}",
            flush=True,
        )
    committed = sum(
        1 for r in results
        if r.get("skipped") or r.get("return_code") == 0
    )
    return {
        "chunked": True,
        "chunk_size": chunk_size,
        "chunk_count": len(chunks),
        "committed": committed,
        "chunks": results,
        "return_code": max(
            (r.get("scamper_return_code", 0) or 0) for r in results if not r.get("skipped")
        ) if any(not r.get("skipped") for r in results) else 0,
    }


def run_measurement(
    measurement: str,
    *,
    target_file: Path,
    target_count: int,
    output_prefix: Path,
    rate_pps: int,
    rr_timeout_seconds: float,
    payload_text: str | None,
    target_source: str,
    target_version: str,
    normalized_target_file: Path,
    normalized_target_sha256: str,
    target_validation: str,
    common_metadata: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    shuffled_path = artifact_path(output_prefix, f"{measurement}.targets.txt")
    warts_path = artifact_path(output_prefix, f"{measurement}.warts")
    metadata_path = artifact_path(output_prefix, f"{measurement}.metadata.json")
    converter_stderr_path = artifact_path(
        output_prefix, f"{measurement}.converter-stderr.tmp"
    )
    seed, shuffle_command = shuffle_targets(target_file, shuffled_path)

    command = measurement_command(
        measurement,
        target_file=shuffled_path,
        warts_file=warts_path,
        rate_pps=rate_pps,
        rr_timeout_seconds=rr_timeout_seconds,
        payload_text=payload_text,
    )
    print(f"SCAMPER_COMMAND[{measurement}]={shlex.join(command)}", flush=True)

    started_at = utc_now()
    completed = subprocess.run(command, check=False)
    finished_at = utc_now()

    converter_command = ["sc_warts2json", str(warts_path)]
    converter_return_code: int | None = None
    converter_stderr = ""
    parsed_summary: dict[str, Any] | None = None
    if warts_path.is_file() and warts_path.stat().st_size > 0:
        (
            converter_return_code,
            converter_stderr,
            parsed_summary,
        ) = convert_and_summarize(warts_path, measurement, converter_stderr_path)

    return_code = completed.returncode or converter_return_code or 0
    if parsed_summary is not None:
        validation_code, problems = decoded_result_problems(
            measurement, parsed_summary, target_count
        )
        return_code = return_code or validation_code
        if problems:
            converter_stderr = "; ".join(filter(None, [converter_stderr, *problems]))

    metadata = {
        **common_metadata,
        "measurement": measurement,
        "address_family": MEASUREMENT_FAMILIES[measurement],
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_seconds": (finished_at - started_at).total_seconds(),
        "target_source": target_source,
        "target_version": target_version,
        "normalized_target_file": str(normalized_target_file),
        "normalized_target_sha256": normalized_target_sha256,
        "target_count": target_count,
        "target_validation": target_validation,
        "shuffle_seed": seed,
        "shuffle_method": "gnu-sort-random-external",
        "shuffle_memory_limit": "128M",
        "shuffle_command": shuffle_command,
        "shuffled_target_file": str(shuffled_path),
        "shuffled_target_sha256": sha256_file(shuffled_path),
        "rate_pps": rate_pps,
        "timeout_seconds": rr_timeout_seconds if measurement == "rr" else 3,
        "probe_count_per_destination": 1 if measurement == "rr" else None,
        "retry_behavior": "none configured",
        "probe_payload_text": payload_text,
        "probe_payload_hex": payload_text.encode("ascii").hex()
        if payload_text
        else None,
        "record_route_requested": measurement == "rr" and "-R" in command[2].split(),
        "command": command,
        "command_shell": shlex.join(command),
        "warts_file": str(warts_path),
        "decoded_file": None,
        "decoded_output_retained": False,
        "scamper_return_code": completed.returncode,
        "converter_command": converter_command,
        "converter_return_code": converter_return_code,
        "converter_stderr": converter_stderr,
        "parsed_summary": parsed_summary,
        "return_code": return_code,
    }
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return int(return_code), metadata


def checkpoint_measurement_artifacts(
    command_template: list[str],
    *,
    measurement: str,
    output_prefix: Path,
    include_warts: bool = True,
) -> None:
    # A chunked measurement has no single warts: its chunks already carry the data.
    artifacts = (
        *((artifact_path(output_prefix, f"{measurement}.warts"),) if include_warts else ()),
        artifact_path(output_prefix, f"{measurement}.metadata.json"),
        artifact_path(output_prefix, f"{measurement}.targets.txt"),
    )
    for artifact in artifacts:
        if not artifact.is_file() or artifact.stat().st_size == 0:
            raise RuntimeError(
                f"cannot checkpoint missing or empty {measurement} artifact: {artifact}"
            )
        values = {
            "artifact": str(artifact),
            "artifact_name": artifact.name,
            "measurement": measurement,
            "output_prefix": str(output_prefix),
        }
        command = [argument.format_map(values) for argument in command_template]
        print(
            f"CHECKPOINT_COMMAND[{measurement}]={shlex.join(command)}",
            flush=True,
        )
        subprocess.run(command, check=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path)
    parser.add_argument("--trace-targets", type=Path)
    parser.add_argument("--rr-targets", type=Path)
    parser.add_argument("--trace6-targets", type=Path)
    parser.add_argument("--trace-target-count", type=positive_int)
    parser.add_argument("--rr-target-count", type=positive_int)
    parser.add_argument("--trace6-target-count", type=positive_int)
    parser.add_argument("--trace-target-sha256", type=sha256_hex)
    parser.add_argument("--rr-target-sha256", type=sha256_hex)
    parser.add_argument("--trace6-target-sha256", type=sha256_hex)
    parser.add_argument("--output-prefix", type=Path, required=True)
    parser.add_argument(
        "--chunk-targets", type=int, default=0,
        help="measure this many targets per chunk, uploading each chunk's JSONL as "
             "it completes; 0 keeps the single-shot behaviour",
    )
    parser.add_argument(
        "--completed-chunks-prefix",
        help="gs:// prefix searched (recursively) for chunks already committed by "
             "an earlier worker of this region; those chunks are skipped",
    )
    parser.add_argument(
        "--completed-chunks-file", type=Path,
        help="file listing chunk artifacts already in the bucket; those chunks are "
             "skipped so a resumed run re-measures only what is missing",
    )
    parser.add_argument("--provider", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--target-source")
    parser.add_argument("--target-version")
    parser.add_argument("--trace-target-source")
    parser.add_argument("--trace-target-version")
    parser.add_argument("--rr-target-source")
    parser.add_argument("--rr-target-version")
    parser.add_argument("--trace6-target-source")
    parser.add_argument("--trace6-target-version")
    parser.add_argument("--trace-rate", type=positive_int, default=100)
    parser.add_argument("--rr-rate", type=positive_int, default=10)
    parser.add_argument("--trace6-rate", type=positive_int, default=100)
    parser.add_argument("--rr-timeout", type=positive_float, default=2.0)
    parser.add_argument("--probe-payload", type=probe_payload_text)
    parser.add_argument("--measurement-contact")
    parser.add_argument("--do-not-probe-version")
    parser.add_argument("--measurements", default="trace,rr")
    parser.add_argument(
        "--preflight-command",
        help=(
            "command run immediately before each measurement ({measurement} is "
            "substituted); if it fails, that measurement is not run and is "
            f"recorded with return code {PREFLIGHT_FAILED}"
        ),
    )
    parser.add_argument(
        "--checkpoint-command",
        nargs=argparse.REMAINDER,
        help=(
            "command run once per completed measurement artifact; supports "
            "{artifact}, {artifact_name}, {measurement}, and {output_prefix}"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    measurements = tuple(part.strip() for part in args.measurements.split(","))
    if not all(measurements) or len(set(measurements)) != len(measurements):
        parser.error("--measurements must be a non-empty comma-separated unique list")
    unsupported = set(measurements) - set(MEASUREMENT_COMMANDS)
    if unsupported:
        parser.error("unsupported measurements: " + ", ".join(sorted(unsupported)))
    args.output_prefix.parent.mkdir(parents=True, exist_ok=True)
    campaign_started = utc_now()
    common_metadata = {
        "provider": args.provider,
        "region": args.region,
        "node": args.node,
        "hostname": socket.gethostname(),
        "campaign_started_at": campaign_started.isoformat(),
        "measurement_contact": args.measurement_contact,
        "do_not_probe_version": args.do_not_probe_version,
    }

    statuses: dict[str, int] = {}
    metadata: dict[str, Any] = {}
    target_sets: dict[str, dict[str, Any]] = {}
    for measurement in measurements:
        target_path = getattr(args, f"{measurement}_targets") or args.targets
        target_source = (
            getattr(args, f"{measurement}_target_source") or args.target_source
        )
        target_version = (
            getattr(args, f"{measurement}_target_version") or args.target_version
        )
        if target_path is None:
            parser.error(
                f"--{measurement}-targets or the legacy --targets option is required"
            )
        if not target_source:
            parser.error(
                f"--{measurement}-target-source or the legacy --target-source option is required"
            )
        if not target_version:
            parser.error(
                f"--{measurement}-target-version or the legacy --target-version option is required"
            )
        expected_count = getattr(args, f"{measurement}_target_count")
        expected_sha256 = getattr(args, f"{measurement}_target_sha256")
        target_count, normalized_sha256, target_validation = verify_target_contract(
            target_path,
            expected_count=expected_count,
            expected_sha256=expected_sha256,
            expected_family=MEASUREMENT_FAMILIES[measurement],
        )
        preflight_failure = run_preflight(args.preflight_command, measurement)
        if preflight_failure is not None:
            # Nothing is measured, so no chunk is committed and a resume into the
            # same prefix measures this one again. The record says why.
            statuses[measurement] = PREFLIGHT_FAILED
            metadata[measurement] = preflight_failure
            failure_path = artifact_path(args.output_prefix, f"{measurement}.metadata.json")
            failure_path.write_text(
                json.dumps(
                    {
                        **common_metadata,
                        **preflight_failure,
                        "measurement": measurement,
                        "address_family": MEASUREMENT_FAMILIES[measurement],
                        "target_count": target_count,
                        "return_code": PREFLIGHT_FAILED,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            if args.checkpoint_command:
                # Only the failure record exists: no targets were shuffled or measured.
                values = {
                    "artifact": str(failure_path),
                    "artifact_name": failure_path.name,
                    "measurement": measurement,
                    "output_prefix": str(args.output_prefix),
                }
                subprocess.run(
                    [argument.format_map(values) for argument in args.checkpoint_command],
                    check=True,
                )
            continue
        rate = {
            "trace": args.trace_rate,
            "trace6": args.trace6_rate,
            "rr": args.rr_rate,
        }[measurement]
        if args.chunk_targets and args.chunk_targets > 0:
            fingerprint, plan_seed = chunk_plan(
                normalized_sha256, args.chunk_targets, measurement
            )
            shuffled_path = artifact_path(args.output_prefix, f"{measurement}.targets.txt")
            seed, shuffle_command = shuffle_targets(
                target_path, shuffled_path, seed=plan_seed
            )
            chunk_result = run_measurement_in_chunks(
                measurement,
                shuffled_path=shuffled_path,
                output_prefix=args.output_prefix,
                rate_pps=rate,
                rr_timeout_seconds=args.rr_timeout,
                payload_text=args.probe_payload,
                chunk_size=args.chunk_targets,
                completed=completed_chunk_indices(args.completed_chunks_file, fingerprint) | (
                    bucket_completed_chunks(args.completed_chunks_prefix, fingerprint, measurement)
                    if args.completed_chunks_prefix else set()
                ),
                checkpoint_command=args.checkpoint_command,
                fingerprint=fingerprint,
                # The measurement's target provenance travels with every chunk:
                # scamper-analysis refuses an input without it.
                record_extra={
                    **common_metadata,
                    "target_source": target_source,
                    "target_version": target_version,
                    "normalized_target_sha256": normalized_sha256,
                },
            )
            statuses[measurement] = chunked_measurement_status(chunk_result)
            metadata[measurement] = {
                **chunk_result,
                "shuffle_seed": seed,
                "shuffle_command": shuffle_command,
                "plan_fingerprint": fingerprint,
            }
            write_chunked_measurement_metadata(
                args.output_prefix, measurement, chunk_result, common_metadata,
                target_count=target_count, plan_fingerprint=fingerprint,
                shuffle_seed=seed, shuffle_command=shuffle_command,
                target_source=target_source, target_version=target_version,
                normalized_target_sha256=normalized_sha256,
            )
            if args.checkpoint_command:
                # GCP's worker uploads only status.json at the end and relies on
                # this checkpoint for the rest, exactly as in single-shot mode.
                checkpoint_measurement_artifacts(
                    args.checkpoint_command, measurement=measurement,
                    output_prefix=args.output_prefix, include_warts=False,
                )
            target_sets[measurement] = {
                "source": target_source,
                "version": target_version,
                "normalized_file": str(target_path),
                "normalized_sha256": normalized_sha256,
                "target_count": target_count,
                "address_family": MEASUREMENT_FAMILIES[measurement],
            }
            continue
        status, result_metadata = run_measurement(
            measurement,
            target_file=target_path,
            target_count=target_count,
            output_prefix=args.output_prefix,
            rate_pps=rate,
            rr_timeout_seconds=args.rr_timeout,
            payload_text=args.probe_payload,
            target_source=target_source,
            target_version=target_version,
            normalized_target_file=target_path,
            normalized_target_sha256=normalized_sha256,
            target_validation=target_validation,
            common_metadata=common_metadata,
        )
        statuses[measurement] = status
        metadata[measurement] = result_metadata
        target_sets[measurement] = {
            "source": target_source,
            "version": target_version,
            "normalized_file": str(target_path),
            "normalized_sha256": normalized_sha256,
            "target_count": target_count,
            "address_family": MEASUREMENT_FAMILIES[measurement],
        }
        if args.checkpoint_command:
            checkpoint_measurement_artifacts(
                args.checkpoint_command,
                measurement=measurement,
                output_prefix=args.output_prefix,
            )

    campaign_status = {
        **common_metadata,
        "campaign_finished_at": utc_now().isoformat(),
        "measurements": list(statuses),
        "measurement_return_codes": statuses,
        "complete": all(status == 0 for status in statuses.values()),
        "target_sets": target_sets,
        "metadata_files": {
            name: str(artifact_path(args.output_prefix, f"{name}.metadata.json"))
            for name in statuses
        },
    }
    status_path = artifact_path(args.output_prefix, "status.json")
    status_path.write_text(
        json.dumps(campaign_status, indent=2) + "\n", encoding="utf-8"
    )
    return max(statuses.values(), default=0)


if __name__ == "__main__":
    raise SystemExit(main())
