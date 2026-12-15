#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Build an optional ordered PCIe write curve and check disjoint message sizes."""

import argparse
import json
import math
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import validate_surrogate as validation  # noqa: E402

from surrogate import StripedLayout, StripedWrites  # noqa: E402


def layouts():
    """Single and multi-switch layouts for the reproducible validation run."""
    for n, g in ((1, 8), (2, 4), (2, 8), (3, 8), (4, 8)):
        yield StripedLayout(switches=n, ranksPerSwitch=g)
    for n in (2, 4):
        for gen, edge, trunk, stripe, delay in (
            (3, 4, 16, 512, 20),
            (4, 8, 8, 256, 10),
            (4, 16, 16, 512, 20),
            (5, 16, 8, 1024, 40),
        ):
            yield StripedLayout(n, 4, gen, edge, trunk, delay, stripe)


def holdout(layout, samples, rng):
    """Never reuse an anchor, even as the tail of a longer message."""
    step = layout.stripeBytes
    stripes = layout.roundBytes // step
    # Sample from the complement of the anchor indices without materializing
    # a list proportional to roundBytes.
    excluded = [a // step for a in layout.anchors]
    available = stripes - len(excluded)
    if available < samples:
        raise ValueError(f"Only {available} unseen tails. Decrease samples or enlarge the round")
    for i, index in enumerate(rng.sample(range(1, available + 1), samples)):
        for boundary in excluded:
            if index >= boundary:
                index += 1
        yield index * step + (layout.roundBytes if i % 4 == 3 else 0)


def measure(mesh, timeout, layout, size, curve=None):
    flags = dict(asdict(layout), operation="write", pattern="striped", bytes=size)

    def predict(domain, flags):
        if curve is None:
            rounds, writes, hops = layout.counts(size)
            duration = None
        else:
            out = curve.estimate(size)
            rounds, writes, hops = out.rounds, out.write_tlps, out.tlp_hops
            duration = out.duration_ns
        return duration, dict(
            rounds=rounds, writeTlps=writes, tlpHops=hops, readRequests=0, completionTlps=0
        )

    return validation.run_case(
        (validation.MESH, flags), None, None, timeout, mesh, predictor=predict
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--matrix", action="store_true", help="Use all validation layouts")
    parser.add_argument("--mesh", help="Path to the pcie-exchange example")
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--seed", type=int, default=34007)
    parser.add_argument("--samples", type=int, default=16, help="Unseen tails per layout")
    group = parser.add_argument_group("single layout, same flags as pcie-exchange")
    defaults = asdict(StripedLayout())
    for name, value in defaults.items():
        group.add_argument("--" + name, type=int, help=f"Default {value}")
    opts = parser.parse_args(argv)
    flags = {k: v for k, v in vars(opts).items() if k in defaults and v is not None}
    if opts.matrix and flags:
        parser.error("Choose a single layout or --matrix")
    if min(opts.jobs, opts.samples, opts.timeout) <= 0 or not math.isfinite(opts.timeout):
        parser.error("Use positive jobs, samples and timeout")
    mesh = validation.executable(opts.mesh, "build/src/gpu-cluster/examples", "pcie-exchange")
    rng = random.Random(opts.seed)
    try:
        work = list(layouts()) if opts.matrix else [StripedLayout(**flags)]
        sizes = [list(holdout(layout, opts.samples, rng)) for layout in work]
    except ValueError as exc:
        parser.error(str(exc))
    output = opts.output_dir
    output.mkdir(parents=True, exist_ok=True)
    summary = dict(
        seed=opts.seed,
        revision=validation.revision(),
        jobs=opts.jobs,
        script_sha256=validation.digest(Path(__file__)),
        mesh_sha256=validation.digest(mesh),
        samples=opts.samples,
        timeout_s=opts.timeout,
        layouts={},
        mean_limit_pct=5,
        p95_limit_pct=10,
    )
    training, tests = [], []
    with ThreadPoolExecutor(max_workers=opts.jobs) as pool:
        for index, layout in enumerate(work):
            unseen = sizes[index]
            name = f"curve-{index:02d}" if opts.matrix else "curve"
            run = partial(measure, mesh, opts.timeout, layout)
            anchors = list(pool.map(run, layout.anchors))
            training.extend(anchors)
            if any(row["status"] != "complete" for row in anchors):
                summary["layouts"][name] = dict(passed=False, reason="Incomplete calibration")
                continue
            curve = StripedWrites(layout, tuple(row["ns3_ns"] for row in anchors))
            (output / (name + ".json")).write_text(json.dumps(curve.as_dict(), indent=2) + "\n")
            rows = list(pool.map(partial(run, curve=curve), unseen))
            tests.extend(rows)
            stats = validation.summarize(rows, 5, 10)
            summary["layouts"][name] = dict(stats, layout=asdict(layout))
            print(name, asdict(layout), stats, flush=True)
    validation.write_points(output / "anchors.csv", training)
    validation.write_points(output / "points.csv", tests)
    summary["anchor_count"] = len(training)
    summary["holdout"] = validation.summarize(tests, 5, 10)
    summary["passed"] = summary["holdout"]["passed"] and all(
        row["passed"] for row in summary["layouts"].values()
    )
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("Holdout", summary["holdout"])
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
