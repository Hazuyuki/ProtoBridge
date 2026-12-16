#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Replay saved ns-3 timings without a build, or capture fresh reference runs.

The reference stores only measured times and provenance. Ordered simulator
inputs are regenerated from the live validator and checked before prediction.
"""

import argparse
import configparser
import csv
import hashlib
import json
import math
import statistics
import sys
import textwrap
from collections import defaultdict
from pathlib import Path

import validate_surrogate as live

REFERENCE = live.ROOT / "surrogate/calibration/schedule_ns3.json"
SUITES = ("standard", live.INTEGRATED, "rdma-ring", "pcie-pressure", "staging-pressure")
LOSS_FIELDS = ("switchDroppedPackets", "switchVoqDrops", "retransmittedPackets")


def cases(name, meta):
    if name not in SUITES:
        raise ValueError(f"Unknown reference suite {name!r}")
    seed, samples = meta["seed"], meta["samples"]
    if name == "standard":
        return live.cases(
            seed,
            samples,
            exclude_seeds=meta.get("exclude_seeds", ()),
            chain_delays_ns=meta.get("chain_delays_ns", live.CHAIN_DELAYS_NS),
        )
    if name == live.INTEGRATED:
        return live.integrated_cases(live.composed_cases(seed, samples))
    return {
        "rdma-ring": live.rdma_ring_cases,
        "pcie-pressure": live.pressure_cases,
        "staging-pressure": live.staging_cases,
    }[name](seed, samples)


def paired_digest(matrix, times):
    """Bind each reference to its position, parameters and any bundled profile."""
    h = hashlib.sha256()
    profiles = {}
    if not times or len(matrix) != len(times):
        raise ValueError(f"Expected {len(matrix)} packet durations, got {len(times)}")
    for (tag, flags), duration in zip(matrix, times, strict=True):
        if type(duration) is not int or duration <= 0:
            raise ValueError(f"Invalid packet duration {duration!r}")
        path = flags.get("protocolConfig")
        if path and path not in profiles:
            # Live validation uses bundled stack files and repository-relative profiles.
            config = live.ROOT / path
            stack = configparser.ConfigParser(interpolation=None)
            stack.read(config, encoding="utf-8")
            profile = live.ROOT / stack["stack"]["profile"]
            profiles[path] = (live.digest(config), live.digest(profile))
        pair = [tag, flags, profiles.get(path), duration]
        h.update(json.dumps(pair, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    return h.hexdigest()


def read_run(folder):
    info = json.loads((folder / "summary.json").read_text())
    name = info["suite"]
    matrix = list(cases(name, info))
    times = []
    with (folder / "points.csv").open(newline="") as stream:
        for i, (expected, row) in enumerate(zip(matrix, csv.DictReader(stream), strict=True), 1):
            if (row["domain"], json.loads(row["flags"])) != expected:
                raise ValueError(f"{name} row {i} does not match generated input")
            if row["status"] != "complete" or any(int(row.get(k) or 0) for k in LOSS_FIELDS):
                raise ValueError(f"{name} row {i} is incomplete or has loss")
            times.append(int(row["ns3_ns"]))
    keys = (
        "revision",
        "seed",
        "samples",
        "exclude_seeds",
        "chain_delays_ns",
        "script_sha256",
        "sim_sha256",
        "mesh_sha256",
        "chain_sha256",
    )
    record = {k: info[k] for k in keys if info.get(k) is not None}
    record["pairs_sha256"] = paired_digest(matrix, times)
    record["ns3_ns"] = times
    return name, record


def capture(folders, dest):
    records = {}
    for folder in folders:
        name, record = read_run(folder)
        if name in records:
            raise ValueError(f"Duplicate reference suite {name}")
        records[name] = record
    # Keep numeric arrays compact and readable without changing JSON types.
    body = json.dumps(records, indent=2)
    for rec in records.values():
        times = rec["ns3_ns"]
        original = textwrap.indent(json.dumps(times, indent=2), "    ").lstrip()
        compact = textwrap.fill(json.dumps(times), width=95, subsequent_indent="      ")
        body = body.replace(original, compact)
    with dest.open("x") as out:
        out.write(body + "\n")


def replay(name, record):
    matrix = list(cases(name, record))
    times = record["ns3_ns"]
    if paired_digest(matrix, times) != record["pairs_sha256"]:
        raise ValueError(
            f"Changed inputs, profile or packet times for {name}. Run the live validator."
        )
    for (tag, flags), ns in zip(matrix, times, strict=True):
        inputs = flags
        if "protocolConfig" in flags:
            inputs = dict(flags, protocolConfig=str(live.ROOT / flags["protocolConfig"]))
        prediction, _ = live.predict(tag, inputs)
        if prediction <= 0:
            raise ValueError(f"Invalid prediction for {tag}: {prediction}")
        yield dict(
            suite=name,
            domain=tag,
            flags=json.dumps(flags, sort_keys=True),
            ns3_ns=ns,
            prediction_ns=prediction,
            error_pct=100 * (prediction - ns) / ns,
            abs_error_pct=100 * abs(prediction - ns) / ns,
        )


def report(label, values):
    errors = sorted(values)
    mean = statistics.mean(errors)
    p95 = errors[math.ceil(0.95 * len(errors)) - 1]
    p99 = errors[math.ceil(0.99 * len(errors)) - 1]
    above = sum(e > 10 for e in errors)
    ok = mean <= 5 and p95 <= 10
    print(
        f"{label:33} {len(errors):6} {mean:8.3f} {p95:8.3f} {p99:8.3f}"
        f" {errors[-1]:8.3f} {above:6}  {ok}",
        flush=True,
    )
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, help="JSON reference (default: bundled timings)")
    parser.add_argument(
        "--capture",
        type=Path,
        nargs="+",
        metavar="RUN",
        help="Read validation output directories into a new --reference",
    )
    parser.add_argument("--suite", choices=SUITES, help="Only replay one suite")
    parser.add_argument("--csv", type=Path, help="Save each comparison in a new file")
    args = parser.parse_args(argv)
    if args.capture:
        if not args.reference or args.suite or args.csv:
            parser.error("Capture requires --reference and cannot use --suite or --csv")
        capture(args.capture, args.reference)
        return 0
    data = json.loads((args.reference or REFERENCE).read_text())
    if not data or (args.suite and args.suite not in data):
        parser.error("Reference has no matching suites")
    print(f"{'Suite/domain':33}  Cases    MAPE%     P95%     P99%     Max%   >10%  Pass")
    rows = []
    passed = True
    for name in [args.suite] if args.suite else data:
        groups = defaultdict(list)
        for row in replay(name, data[name]):
            rows.append(row)
            groups[row["domain"]].append(row["abs_error_pct"])
        for tag, errors in groups.items():
            label = name if name == tag else f"{name}/{tag}"
            passed &= report(label, errors)
        if len(groups) > 1:
            passed &= report(name, (e for group in groups.values() for e in group))
    passed &= report("Overall", (row["abs_error_pct"] for row in rows))
    if args.csv:
        with args.csv.open("x", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
