# SPDX-License-Identifier: GPL-2.0-only
"""Offline reference integrity, failure paths and a quick real replay."""

import csv
import json
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "examples/gpu-cluster"))
    import replay_surrogate

    return replay_surrogate


def test_reference_suite_and_live_inputs(runner):
    records = json.loads(runner.REFERENCE.read_text())
    assert set(records) == set(runner.SUITES)
    assert sum(len(r["ns3_ns"]) for r in records.values()) == 17024
    for name, record in records.items():
        matrix = list(runner.cases(name, record))
        assert record["pairs_sha256"] == runner.paired_digest(matrix, record["ns3_ns"])
        if name == "standard":
            assert {d["switchNs"] for tag, d in matrix if tag == "pcie-chain"} == set(
                record["chain_delays_ns"]
            )
        first = next(runner.replay(name, record))
        assert first["ns3_ns"] == record["ns3_ns"][0]
        assert first["prediction_ns"] > 0


def test_reject_changed_profiles_and_inputs(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner.live, "ROOT", tmp_path)
    profile = tmp_path / "link.profile"
    cfg = tmp_path / "link.cfg"
    cfg.write_text("[stack]\nprofile = link.profile\n")
    profile.write_text("v1")
    pairs = [("local", dict(protocolConfig=cfg.name)), ("local", dict(dataSize=3))]
    before = runner.paired_digest(pairs, [21, 42])
    assert before != runner.paired_digest(pairs[::-1], [21, 42])
    assert before != runner.paired_digest(pairs, [42, 21])
    profile.write_text("v2")
    assert before != runner.paired_digest(pairs, [21, 42])
    for times in ([], [2], [0, 1], [1.5, 5], [1, -2]):
        with pytest.raises(ValueError):
            runner.paired_digest(pairs, times)


def test_replay_thresholds(runner):
    # Equality at either limit passes. One more large error fails P95.
    assert runner.report("mean", [5] * 20)
    assert not runner.report("mean", [5.01] * 20)
    assert runner.report("tail", [0] * 18 + [10, 11])
    assert not runner.report("tail", [0] * 18 + [10.01, 11])


def test_capture_and_replay(runner, tmp_path, monkeypatch):
    samples = [("local", dict(dataSize=i)) for i in (1, 2, 3)]
    monkeypatch.setattr(runner, "cases", lambda *_: iter(samples))
    (tmp_path / "summary.json").write_text(json.dumps(dict(suite="standard", seed=1, samples=3)))
    rows = [
        dict(
            domain=tag,
            flags=json.dumps(f),
            status="complete",
            ns3_ns=f["dataSize"] * 125,
            switchVoqDrops=0,
            prediction_ns=9999,
        )
        for tag, f in samples
    ]

    def save():
        with (tmp_path / "points.csv").open("w", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)

    save()
    ref = tmp_path / "timings.json"
    target = tmp_path / "report.csv"
    opts = ["--reference", str(ref)]
    assert runner.main([*opts, "--capture", str(tmp_path)]) == 0
    assert json.loads(ref.read_text())["standard"]["ns3_ns"] == [125, 250, 375]
    with pytest.raises(FileExistsError):
        runner.capture([tmp_path], ref)
    with pytest.raises(ValueError, match="Duplicate"):
        runner.capture([tmp_path, tmp_path], tmp_path / "other.json")
    monkeypatch.setattr(runner.live, "predict", lambda tag, f: (125 * f["dataSize"], {}))
    assert runner.main([*opts, "--csv", str(target)]) == 0
    with target.open() as fp:
        assert [float(row["abs_error_pct"]) for row in csv.DictReader(fp)] == [0, 0, 0]
    monkeypatch.setattr(runner.live, "predict", lambda *_: (1, {}))
    assert runner.main(opts) == 1
    corrupted = json.loads(ref.read_text())
    corrupted["standard"]["ns3_ns"][0] += 1
    ref.write_text(json.dumps(corrupted))
    with pytest.raises(ValueError, match="Changed inputs"):
        runner.main(opts)
    rows[0]["switchVoqDrops"] = 1
    save()
    with pytest.raises(ValueError, match="loss"):
        runner.read_run(tmp_path)
    rows.reverse()
    save()
    with pytest.raises(ValueError, match="generated input"):
        runner.read_run(tmp_path)
