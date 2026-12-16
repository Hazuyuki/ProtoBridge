# SPDX-License-Identifier: GPL-2.0-only
"""Checks on accuracy reporting, separate from the live packet parity tests."""

import csv
import json
import random
import subprocess
from pathlib import Path

import pytest

from surrogate import StripedLayout


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "examples/gpu-cluster"))
    import calibrate_striped_pcie
    import validate_surrogate

    return validate_surrogate, calibrate_striped_pcie


def test_redraw_keeps_unrelated_inputs_and_size_intervals(scripts, monkeypatch):
    validate, _ = scripts

    def pairs(rng, i, samples, chain_delays_ns):
        # A small domain makes a collision likely even with different seeds.
        yield "small", dict(index=i, size=rng.randrange(4))
        yield "large", dict(index=i, size=rng.randrange(1 << 30))

    monkeypatch.setattr(validate, "stratum", pairs)
    previous = list(validate.cases(712, 24))
    original = list(validate.cases(228, 24))
    fresh = list(validate.cases(228, 24, exclude_seeds=[712]))
    assert fresh == list(validate.cases(228, 24, exclude_seeds=[712]))
    assert original != fresh
    assert len(fresh) == 48
    for before, after in zip(original, fresh, strict=True):
        assert after not in previous
        assert before[0] == after[0] and before[1]["index"] == after[1]["index"]
        assert (before != after) == (before in previous)


def test_redraw_rejects_exhausted_intervals(scripts, monkeypatch):
    validate, _ = scripts
    monkeypatch.setattr(validate, "stratum", lambda *args: [("fixed", {"size": 1})])
    with pytest.raises(ValueError, match="No disjoint input"):
        list(validate.cases(2, 1, exclude_seeds=[1]))


def test_chain_delays_preserve_draws_and_size_intervals(scripts):
    validate, _ = scripts
    delays = (15, 40, 100, 170)
    remap = dict(zip(validate.CHAIN_DELAYS_NS, delays, strict=True))
    # Replacing the delay grid changes neither the other domains nor the
    # byte counts and link widths, even when a sample has to be redrawn.
    for excluded in ((), (13, 21)):
        original = validate.cases(69, 4, exclude_seeds=excluded)
        modified = validate.cases(69, 4, exclude_seeds=excluded, chain_delays_ns=delays)
        changed = 0
        for (domain, before), (other, after) in zip(original, modified, strict=True):
            assert domain == other
            if domain == validate.CHAIN:
                before = dict(before, switchNs=remap[before["switchNs"]])
                changed += 1
            assert before == after
        assert changed == 4 * 4 * 4


def test_validation_matrix_is_reproducible(scripts):
    validate, _ = scripts
    runs = list(validate.cases(328, 2))
    assert runs == list(validate.cases(328, 2))
    assert runs != list(validate.cases(329, 2))
    domains = {key for key, _ in runs}
    assert domains == {
        "scaleup",
        "scaleout",
        "multi-host-ring",
        "hierarchical",
        "large-hierarchical",
        "rdma-bandwidth",
        "rdma-tlp",
        "hierarchical-rdma",
        "profiles",
        "pcie-chain",
        "pcie-mesh",
    }
    # Every input can be predicted with only the data present before the packet run.
    routes = set()
    for domain, flags in runs:
        assert "simTimeNs" not in flags and "completedNs" not in flags
        assert validate.predict(domain, flags)[0] > 0
        if domain == "hierarchical-rdma":
            routes.add((flags["interNodeTopology"], flags["rdmaDataPath"], flags["collective"]))
    assert routes == {
        (fabric, memory, op)
        for fabric in validate.FABRICS
        for memory in validate.MEMORIES
        for op in validate.COLLECTIVES
    }


@pytest.mark.parametrize("pcie,count", [(False, 32), (True, 16)])
def test_fixed_sweeps_keep_inputs_constant_across_sizes(scripts, pcie, count):
    validate, _ = scripts
    sizes = (1024, 7 << 20, 8 << 20, 9 << 20)
    runs = list(validate.fixed_cases(sizes, pcie=pcie))
    assert len(runs) == count * len(sizes)
    for i, (domain, flags) in enumerate(runs):
        template = runs[i % count][1]
        assert flags == dict(template, dataSize=sizes[i // count])
        assert validate.predict(domain, flags)[0] > 0
        if pcie:
            assert domain == validate.COMPOSED
            assert flags["pcieHierarchy"] in ("read", "write")
        else:
            assert domain in ("scaleup", "scaleout", "hierarchical")


def test_integrated_and_composed_inputs_match(scripts):
    validate, _ = scripts
    source = list(validate.composed_cases(45, 1))
    for (_, full), (tag, flags) in zip(source, validate.integrated_cases(source), strict=True):
        assert tag == validate.INTEGRATED
        assert dict(flags, **validate.local_preset(flags["startupDelay"])) == full
        p, counts = validate.predict(tag, flags)
        assert p == validate.predict(validate.COMPOSED, full)[0]
        assert counts["rounds"] >= 1 and counts["tlpHops"] > 0
    source[0][1]["forceProtocol"] = 1
    with pytest.raises(ValueError, match="MCCL SIMPLE"):
        list(validate.integrated_cases(source))


@pytest.mark.parametrize(
    "local,pcie,tx,valid", [(4, 6, 1, True), (4, 5, 1, False), (4, 6, 0, False)]
)
def test_integrated_validation_requires_both_phases(monkeypatch, scripts, local, pcie, tx, valid):
    validate, _ = scripts

    def run(args, **kwargs):
        output = (
            f"status=complete\nsimTimeNs=10\nlocalNs={local}\npcieNs={pcie}\nendpointTxPackets={tx}"
        )
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    row = validate.run_case(
        (validate.INTEGRATED, {}), "sim", None, 1, predictor=lambda *args: (10, {})
    )
    assert (row["status"] == "complete") is valid


def test_rdma_ring_cases_match_the_application_shards(scripts):
    validate, _ = scripts
    cases = list(validate.rdma_ring_cases(9812, 3))
    assert cases == list(validate.rdma_ring_cases(9812, 3))
    assert len(cases) == 3 * 5 * 2 * 2 * 3
    combos = set()
    for domain, flags in cases:
        channel_count = flags.get("ringChannels", 1)
        assert flags["dataSize"] % (flags["numNodes"] * flags["gpusPerNode"] * channel_count) == 0
        assert domain == "ring-rdma-" + flags["rdmaDataPath"]
        assert flags["rdmaSubmission"] == "detailed"
        assert validate.predict(domain, flags)[0] > 0
        combos.add(
            tuple(flags[k] for k in ("interNodeTopology", "algorithm", "pcieModel", "rdmaDataPath"))
        )
    assert len(combos) == 60


def test_pressure_cases_use_aligned_reads_on_narrow_access_links(scripts):
    validate, _ = scripts
    cases = list(validate.pressure_cases(948622, 64))
    assert len(cases) == 64
    assert cases == list(validate.pressure_cases(948622, 64))
    assert {f["accessLanes"] for _, f in cases} == {2, 4, 8}
    for domain, flags in cases:
        assert domain == validate.MESH and flags["operation"] == "read"
        assert flags["trunkLanes"] > flags["accessLanes"]
        assert flags["pattern"] == "aligned"
        assert validate.predict(domain, flags)[0] > 0


def test_staging_sweep_changes_only_queue_and_credit_windows(scripts):
    validate, _ = scripts
    cases = list(validate.staging_cases(941741, 4))
    assert cases == list(validate.staging_cases(941741, 4))
    assert len(cases) == 20
    for start in range(0, len(cases), 5):
        settings = set()
        workloads = set()
        for domain, flags in cases[start : start + 5]:
            assert domain == "hierarchical-rdma"
            assert flags["rdmaDataPath"] == "staged"
            assert validate.predict(domain, flags)[0] > 0
            q = flags.pop("pcieQueuePackets")
            credits = flags.pop("pciePostedHeaderCredits")
            assert flags.pop("pciePostedDataCredits") == 16 * credits
            settings.add((q, credits))
            workloads.add(json.dumps(flags, sort_keys=True))
        assert settings == {(32, 32), (64, 32), (128, 32), (64, 16), (64, 64)}
        assert len(workloads) == 1


@pytest.mark.parametrize(
    "options",
    [
        ["--suite", "fixed", "--seed", "1"],
        ["--suite", "pcie-pressure", "--exclude-seeds", "1"],
        ["--suite", "rdma-ring", "--chain-delays-ns", "1", "2", "3", "4"],
        ["--chain-delays-ns", "10", "20", "10", "40"],
        ["--chain-delays-ns", "-1", "2", "3", "4"],
        ["--chain-delays-ns", "10", "20", "30", "1000000001"],
        ["--suite", "fixed", "--sizes", "128", "128"],
        ["--suite", "fixed-pcie", "--sizes", "17"],
        ["--suite", "fixed-pcie", "--sizes", str(256 << 20)],
        ["--suite", "fixed-collective", "--sizes", str(256 << 20)],
        ["--suite", "pcie-pressure", "--sizes", "1024"],
        ["--suite", "staging-pressure", "--sizes", "1024"],
        ["--suite", "rdma-ring", "--sizes", "1024"],
    ],
)
def test_incompatible_matrix_arguments(scripts, tmp_path, options):
    validate, _ = scripts
    with pytest.raises(SystemExit) as exc:
        validate.main(["--output-dir", str(tmp_path), *options])
    assert exc.value.code == 2


def test_summary_uses_nearest_rank_and_rejects_missing_rows(scripts):
    validate, _ = scripts
    rows = [
        dict(status="complete", abs_error_pct=v, prediction_wall_ns=2400, ns3_wall_ns=13000000)
        for v in [0] * 18 + [10, 30]
    ]
    stats = validate.summarize(rows, 2, 10)
    assert stats["passed"]
    assert (stats["mape_pct"], stats["p95_pct"], stats["max_pct"]) == (2, 10, 30)
    assert stats["above_10_percent_count"] == 1
    assert stats["median_prediction_wall_us"] == 2.4
    assert stats["median_ns3_wall_ms"] == 13
    assert stats["median_pair_speedup"] == pytest.approx(13000000 / 2400)
    assert not validate.summarize(rows, 2, 9)["passed"]
    assert not validate.summarize(rows, 1, 10)["passed"]
    assert not validate.summarize([], 5, 10)["passed"]
    rows.append(dict(status="failed"))
    stats = validate.summarize(rows, 5, 10)
    assert not stats["passed"] and stats["failures"] == 1 and stats["measured"] == 20


def test_speedups_use_matched_pairs(scripts):
    validate, _ = scripts
    rows = [
        dict(status="complete", abs_error_pct=0, prediction_wall_ns=p, ns3_wall_ns=t)
        for p, t in [(100, 200), (1, 20), (5, 10)]
    ]
    assert validate.summarize(rows, 5, 10)["median_pair_speedup"] == 2


@pytest.mark.parametrize(
    "output,reason",
    [
        ("status=incomplete\nsimTimeNs=1", "status=incomplete"),
        ("status=complete\nsimTimeNs=0", "Invalid duration"),
        ("status=complete\nsimTimeNs=20\nswitchVoqDrops=1", "Packet loss"),
        ("status=complete\nsimTimeNs=20\nswitchDroppedPackets=2", "Packet loss"),
        ("status=complete\nsimTimeNs=20\nretransmittedPackets=3", "retransmission"),
        (None, "timed out"),
    ],
)
def test_bad_references_remain_in_report(monkeypatch, scripts, output, reason, tmp_path):
    validate, _ = scripts

    def run(args, **kwargs):
        if output is None:
            raise subprocess.TimeoutExpired(args, 1)
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    row = validate.run_case(("scaleup", {"numGpus": 8}), "sim", None, 1)
    assert row["status"] == "failed" and reason in row["failure"]
    assert not validate.summarize([row], 100, 100)["passed"]
    validate.write_points(tmp_path / "points.csv", [row])
    with (tmp_path / "points.csv").open() as stream:
        point = next(csv.DictReader(stream))
    assert point["failure"] == row["failure"]
    assert json.loads(point["flags"]) == {"numGpus": 8}


def test_wrong_packet_count_fails_even_with_zero_error(monkeypatch, scripts):
    validate, _ = scripts

    def run(args, **kwargs):
        assert args[0] == "example"
        return subprocess.CompletedProcess(
            args, 0, stdout="status=complete\ncompletedNs=50\ntlpHops=5"
        )

    monkeypatch.setattr(subprocess, "run", run)
    row = validate.run_case(
        (validate.MESH, {}), None, None, 1, "example", predictor=lambda *args: (50, {"tlpHops": 8})
    )
    assert row["abs_error_pct"] == 0
    assert row["status"] == "failed" and "tlpHops mismatch" in row["failure"]
    assert not validate.summarize([row], 5, 10)["passed"]


def test_unseen_sizes_and_tails_exclude_calibration_points(scripts):
    _, striped = scripts
    for layout in [*striped.layouts(), StripedLayout(roundBytes=512 * 39)]:
        sizes = list(striped.holdout(layout, 16, random.Random(17)))
        tails = {size % layout.roundBytes for size in sizes}
        assert len(tails) == 16 and 0 not in tails and tails.isdisjoint(layout.anchors)
        assert sum(size > layout.roundBytes for size in sizes) == 4
        assert all(size % layout.stripeBytes == 0 for size in sizes)
    with pytest.raises(ValueError, match="unseen tails"):
        list(striped.holdout(StripedLayout(roundBytes=2048), 2, random.Random(17)))


@pytest.mark.parametrize("drop", [False, True])
def test_pcie_composition_uses_only_completed_packet_phases(monkeypatch, scripts, drop):
    validate, _ = scripts
    case = next(validate.composed_cases(15, 1))
    phases = list(validate.packet_phases(case[1]))
    assert [domain for domain, _ in phases] == ["local", validate.MESH, validate.MESH, "local"]
    count = 0

    def run(args, **kwargs):
        nonlocal count
        domain, flags = phases[count]
        count += 1
        if domain == validate.MESH:
            assert args[0] == "mesh"
            _, counts = validate.predict(validate.MESH, flags)
            output = "completedNs=900\n" + "\n".join(f"{k}={v}" for k, v in counts.items())
        else:
            assert args[0] == "sim"
            output = "simTimeNs=350\nswitchVoqDrops=" + str(int(drop and count == 4))
        return subprocess.CompletedProcess(args, 0, stdout="status=complete\n" + output)

    monkeypatch.setattr(subprocess, "run", run)
    row = validate.run_case(case, "sim", None, 30, "mesh")
    assert len(json.loads(row["components"])) == count == 4
    if drop:
        assert row["status"] == "failed" and "ns3_ns" not in row
    else:
        assert row["status"] == "complete" and row["ns3_ns"] == 2500
