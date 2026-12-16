# SPDX-License-Identifier: GPL-2.0-only
"""Deterministic model contracts. No simulator or optional Python packages."""

import json
from dataclasses import FrozenInstanceError, replace
from io import StringIO
from pathlib import Path

import pytest

from surrogate import (
    Scenario,
    StripedLayout,
    StripedWrites,
    Surrogate,
    estimate,
    pcie_exchange,
    pcie_hierarchy,
    pcie_transfer,
)
from surrogate.__main__ import main
from surrogate.fabric import ns, wire_bytes

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "configs" / "protocol_configs"
HOSTS = dict(numNodes=2, gpusPerNode=4, interNodeTopology="host", interNodeLatency=1000)
HIER = dict(HOSTS, algorithm="hierarchical")
RDMA = dict(HOSTS, collective="rdma", algorithm="p2p", rdmaSubmission="detailed", pcieModel="tlp")


def test_no_simulator_no_files(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Unexpected file or subprocess access during prediction")

    monkeypatch.setattr("subprocess.Popen", fail)
    monkeypatch.setattr("builtins.open", fail)
    monkeypatch.setattr(Path, "open", fail)
    assert Surrogate(**HIER).predict(1 << 20) > 0
    assert Surrogate(**RDMA).predict(1 << 20, rdmaDataPath="staged") > 0


def test_immutable_scenario_overrides_and_units():
    model = Surrogate(numGpus="8", topology="switched", algorithm="ring")
    baseline = model.estimate()
    with pytest.raises(FrozenInstanceError):
        model.scenario.dataSize = 1
    other = model.estimate(67108864, algorithm="tree", forceProtocol="3")
    assert other == estimate(
        replace(model.scenario, dataSize=67108864, algorithm="tree", forceProtocol=3)
    )
    assert other.total_ns == sum(s.duration_ns for s in other.stages)
    assert other.total_us == other.total_ns / 1000 == other.as_dict()["total_us"]
    assert model.estimate() == baseline
    assert model.predict() == baseline.total_us
    with pytest.raises(ValueError, match="only once"):
        model.predict(8, dataSize=8)


def test_protocol_bytes_and_thresholds():
    c = Scenario()
    assert [c.protocol(size) for size in (8191, 8192, 2097151, 2097152)] == [
        "LL",
        "LL128",
        "LL128",
        "SIMPLE",
    ]
    assert wire_bytes(c, 65, "LL") == 256
    assert wire_bytes(c, 121, "LL128") == 256
    assert wire_bytes(c, 95, "RoCE") == 100
    assert wire_bytes(c, 95, "SIMPLE") == 95
    assert replace(c, forceProtocol=3).protocol(1) == "SIMPLE"
    assert replace(c, fecN=544, fecK=514, fecT=15).encoded(643) == 2 * 680


def test_direct_and_switched_packet_ledger():
    # A 959 B payload takes 10 ns at 800 Gb/s with a 41 B first-hop header.
    model = Surrogate(collective="p2p", forceProtocol=3, bandwidth=800, latency=17)
    assert model.estimate(959, topology="fullmesh").total_ns == 17 + 10
    assert (
        model.estimate(959, topology="switched", switchCutThroughDelay=31).total_ns
        == 2 * 17 + 31 + 2 * 10
    )
    assert (
        model.estimate(959, topology="switched", p2pIterations=7).total_ns == 2 * 17 + 200 + 8 * 10
    )


@pytest.mark.parametrize("topology", ["ring", "fullmesh"])
def test_slice_reuses_free_lanes_between_steps(topology):
    chunk = 128 << 10
    model = Surrogate(
        topology=topology,
        numGpus=8,
        algorithm="ring",
        collective="allreduce",
        ringProgress="slice",
        forceProtocol=3,
        numLanes=4,
        bandwidth=225,
        latency=135,
        bulkChunkSize=chunk,
        startupDelay=1,
    )
    # Each slice uses five fragments. Over 14 steps, four lanes can
    # carry 140 fragments in 35 waves. Two hop delays remain exposed.
    # The first transmission is issued after the startup delay.
    expected = 1 + 35 * ns(chunk + 41, 225) + 2 * 135
    assert model.estimate(8 * 10 * chunk).total_ns == expected


def test_private_proxy_can_drain_between_fragment_waves():
    c = Scenario(
        algorithm="hierarchical",
        collective="alltoall",
        numNodes=4,
        gpusPerNode=4,
        intraNodeTopology="fullmesh",
        interNodeTopology="fullmesh",
        intraNodeAlgorithm="fullmesh",
        numLanes=4,
        bandwidth=225,
        interNodeBandwidth=800,
        latency=135,
        interNodeLatency=3500,
        bulkChunkSize=1 << 20,
        dataSize=144204963,
        startupDelay=1,
        interNodeStartup=1,
    )
    # Each source sends nine local fragments and ten toward each remote
    # proxy. At proxy zero, three of the last host's 30 fragments arrive
    # on wave five. They drain before wave six, which starts the final
    # busy interval of 27 fragments on the 800 Gbit/s link.
    frame = 948717 + 41
    assert 3 * ns(frame, 800) < ns(frame, 225)
    remote = estimate(c).stages[-1]
    assert remote.duration_ns == 1 + 135 + 6 * ns(frame, 225) + 27 * ns(frame, 800) + 3500
    assert estimate(c).total_ns == 569175


def test_slice_reservation_budget(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Unexpected switched slice reservation")

    monkeypatch.setattr("surrogate.pipelines.switched_slices", fail)
    model = Surrogate(
        topology="switched",
        numGpus=8,
        algorithm="ring",
        collective="allreduce",
        ringProgress="slice",
        forceProtocol=3,
        linksPerGpu=4,
        bulkChunkSize=16384,
    )
    assert model.predict(128) > 0  # Empty second slice
    assert model.predict(8 << 20, vcCredits=8) > 0
    assert model.predict(8 << 20, bulkChunkSize=64) > 0


def test_credit_window_and_parallel_lanes():
    model = Surrogate(topology="switched", collective="p2p", bulkChunkSize=4096, forceProtocol=3)
    size = 16 << 20
    unmanaged = model.predict(size)
    assert model.predict(size, linksPerGpu=24) < model.predict(size, linksPerGpu=4) < unmanaged
    assert model.predict(size, vcCredits=1) > unmanaged
    assert model.predict(size, vcBufferSizeBytes=131072) == model.predict(size, vcCredits=1)


@pytest.mark.parametrize("topology", ["host", "leafspine", "fullmesh"])
@pytest.mark.parametrize("submission", ["startup", "detailed"])
def test_rotated_ring_shortcuts_preserve_the_complete_schedule(monkeypatch, topology, submission):
    from surrogate import multiring

    model = Surrogate(
        numNodes=16,
        gpusPerNode=8,
        interNodeTopology=topology,
        interNodeSpines=2 if topology == "leafspine" else 0,
        intraNodeTopology="fullmesh",
        numLanes=4,
        bandwidth=400,
        latency=135,
        interNodeBandwidth=200,
        interNodeLatency=950,
        algorithm="ncclring",
        ringChannels=8,
        rdmaSubmission=submission,
        rdmaQueueDepth=1 if topology == "fullmesh" else 128,
        pcieModel="tlp" if submission == "detailed" else "bandwidth",
    )
    size = 32 << 20
    issue = multiring.RingPorts.issue
    calls = 0

    def count_issues(*args, **kwargs):
        nonlocal calls
        calls += 1
        return issue(*args, **kwargs)

    monkeypatch.setattr(multiring.RingPorts, "issue", count_issues)
    result = model.estimate(size)
    shortened = calls
    calls = 0
    monkeypatch.setattr(multiring, "_MIN_PERIODIC_WORK", 1 << 30)
    monkeypatch.setattr(multiring, "_saturated_trunk", lambda *args: None)
    assert model.estimate(size) == result
    assert shortened < calls


@pytest.mark.parametrize("tags, window, queue", [(1, 256, 1), (4, 513, 2), (32, 4096, 64)])
def test_dma_windows_release_every_tag_and_posted_write(monkeypatch, tags, window, queue):
    from surrogate import ring_ports

    model = Surrogate(
        **HOSTS,
        algorithm="ncclring",
        ringChannels=3,
        rdmaSubmission="detailed",
        rdmaQueueDepth=1,
        rdmaLocalAddress=4093,
        rdmaRemoteAddress=31,
        rdmaMtu=2048,
        pcieModel="tlp",
        pcieTopology="root",
        pcieTags=tags,
        pcieMaxReadBytes=window,
        pcieQueuePackets=queue,
        pcieNonPostedHeaderCredits=1,
        pcieMps=128,
        pcieMrrs=512,
        pcieRcb=64,
    )
    ports = []
    init = ring_ports._Port.__init__

    def record(port, *args):
        init(port, *args)
        ports.append(port)

    monkeypatch.setattr(ring_ports._Port, "__init__", record)
    first = model.estimate(24 * 4321)
    assert len(ports) == 4
    assert first.total_ns > 0
    for p in ports:
        assert p.submitted == p.sent
        assert not (p.work or p.outstanding or p.pending or p.queued or p.admitted or p.posts)
        p._fill(first.total_ns)
        assert p.tags == p.bytes == 0 and not p.windows
    assert model.estimate(24 * 4321) == first


def test_grouping_limits_ring_work_and_uses_bulk_path_for_large_payloads(monkeypatch):
    from surrogate import ring_ports

    model = Surrogate(
        **HOSTS,
        algorithm="ncclring",
        ringChannels=4,
        rdmaSubmission="detailed",
        pcieModel="tlp",
        pcieTopology="root",
        pcieMrrs=256,
        pcieTags=32,
        rdmaMtu=8192,
    )
    original = ring_ports._Port._read
    work = []

    def read(port, now):
        _, _, index = port.admitted[0]
        if index != ring_ports._FETCH:
            work.append(port.ring.grants[index].tags)
        original(port, now)

    monkeypatch.setattr(ring_ports._Port, "_read", read)
    monkeypatch.setattr(ring_ports, "_MAX_GRANTS", 1024)
    small = model.predict(32 * 12288)
    assert len(work) <= ring_ports._MAX_GRANTS and max(work) > 1
    assert sum(work) > ring_ports._MAX_GRANTS
    work.clear()
    assert model.predict(1 << 32) > small > 0
    assert not work


def test_staged_ring_limits_the_dependency_graph_for_large_messages(monkeypatch):
    from surrogate import ring_rdma

    model = Surrogate(
        **HOSTS,
        algorithm="ncclring",
        ringChannels=2,
        rdmaSubmission="detailed",
        rdmaDataPath="staged",
        pcieModel="tlp",
        rdmaStagingChunkBytes=1024,
        rdmaStagingBufferBytes=3072,
        startupDelay=1,
    )
    calls = 0
    original = ring_rdma._StagedRing._network

    def transfer(*args):
        nonlocal calls
        calls += 1
        assert calls <= ring_rdma.MAX_REQUESTS
        return original(*args)

    monkeypatch.setattr(ring_rdma._StagedRing, "_network", transfer)
    first = model.estimate((1 << 32) + 16 * 91)
    assert calls > 0
    calls = 0
    second = model.estimate((1 << 33) + 16 * 91)
    assert 0 < calls <= ring_rdma.MAX_REQUESTS
    assert second.total_ns > first.total_ns > 0
    assert sum(stage.startup_ns for stage in first.stages) == 1


def test_trunk_fast_path_requires_continuous_service_and_a_hidden_drain():
    from surrogate.fabric import Train
    from surrogate.multiring import _saturated_trunk
    from surrogate.ring_rdma import _Window

    local = Train(1, 4, 4, 10)
    remote = Train(1, 80, 80, 150)
    window = _Window(Scenario(**HOSTS), 8, 80, 100)
    assert _saturated_trunk(local, remote, 8, 4, 1, 30, 0, window) == 30 * 320 + 150
    # Check uneven Clos fan-in, a late local tail, a shallow SQ and a
    # network train that drains faster than its source DMA.
    assert _saturated_trunk(local, remote, 8, 4, 3, 30, 0, window) is None
    tail = replace(local, flight=78)
    assert _saturated_trunk(tail, remote, 8, 4, 1, 30, 0, window) is None
    window.slots = 2
    assert _saturated_trunk(local, remote, 8, 4, 1, 30, 0, window) is None
    window.slots = 8
    window.wire = 60
    assert _saturated_trunk(local, remote, 8, 4, 1, 30, 0, window) is None


def test_rdma_queue_does_not_charge_an_ack_before_the_first_write():
    model = Surrogate(
        numNodes=2,
        gpusPerNode=1,
        algorithm="ring",
        rdmaSubmission="detailed",
        collective="allgather",
        rdmaDataPath="gpudirect",
        startupDelay=1,
    )
    single = model.estimate(1024, rdmaQueueDepth=1)
    assert single == model.estimate(1024, rdmaQueueDepth=4)
    assert single.stages[-1].name == "RDMA quiet"
    assert single.stages[-1].duration_ns > 0


def test_grouped_alltoall_launch_and_wire():
    model = Surrogate(
        topology="switched",
        collective="alltoall",
        p2pChannelsPerPeer=2,
        startupLL=100,
        startupSIMPLE=700,
    )
    at_limit = model.estimate(4 * 32768).stages[0]
    beyond = model.estimate(4 * 32769).stages[0]
    assert (at_limit.protocol, at_limit.startup_ns) == ("LL", 100)
    assert (beyond.protocol, beyond.startup_ns) == ("SIMPLE", 700)
    assert model.estimate(4 * 32769, startupAlltoAll=15).stages[0].startup_ns == 15
    mc = dict(fabricType="MetaXLink", protocolModel="ns3::McclProtocolModel")
    a = model.estimate(1 << 20, **mc, mcclOptimizationA2A=0)
    b = model.estimate(1 << 20, **mc, mcclOptimizationA2A=1, mcclAllToAllDispatch="grouped_p2p")
    assert a == b
    assert a.total_ns < model.estimate(1 << 20, **mc).total_ns


@pytest.mark.parametrize("topology", ["switched", "fullmesh"])
def test_destination_owned_protocol_cutoff(topology):
    n, channels = 5, 4
    limit = n * channels * 16384
    m = Surrogate(
        collective="alltoall",
        topology=topology,
        numGpus=n,
        p2pChannelsPerPeer=channels,
        startupLL=1900,
        startupSIMPLE=1600,
    )
    assert m.estimate(limit).stages[0].protocol == "LL"
    for i in range(1, n):
        both = m.estimate(limit + i).stages[0]
        assert (both.protocol, both.startup_ns) == ("per_transfer", 1900)
        assert m.estimate(limit + i, startupDelay=99).stages[0].startup_ns == 99
        assert m.estimate(limit + i, startupSIMPLE=2400).stages[0].startup_ns == 2400
        assert m.estimate(limit + i, forceProtocol=2).stages[0].protocol == "LL128"
    assert m.estimate(limit + n).stages[0].protocol == "SIMPLE"
    assert m.estimate(1).stages[0].protocol == "LL"
    with pytest.raises(ValueError, match="p2pChannelsPerPeer"):
        m.estimate(limit, p2pChannelsPerPeer=3)


def test_half_nanosecond_ties_on_distinct_links():
    # FromBitRate truncates the fractional seconds in 64.64.
    # The output serializer at a switch uses FromRate.
    assert ns(75, 400) == 1
    assert ns(75, 400, switch=True) == 2


def test_unequal_exchange_has_a_bounded_fallback(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Expanded a large rank-by-rank schedule")

    monkeypatch.setattr("surrogate.duplex._permutations", fail)
    n = 4096
    m = Surrogate(collective="alltoall", topology="switched", numGpus=n, linksPerGpu=8)
    mixed = m.estimate(n * 16384 + 1)
    assert mixed.stages[0].protocol == "per_transfer"
    assert mixed.total_ns >= m.estimate(n * 16384).total_ns
    assert m.estimate(1 << 42).total_ns > mixed.total_ns


@pytest.mark.parametrize(
    ("op", "expected"),
    [
        (
            "allreduce",
            ("local reducescatter", "remote reducescatter", "remote allgather", "local allgather"),
        ),
        ("allgather", ("local allgather", "remote allgather")),
        ("reducescatter", ("local reducescatter", "remote reducescatter")),
        ("alltoall", ("local alltoall", "remote alltoall")),
    ],
)
def test_hierarchy_follows_phase_barriers(op, expected):
    model = Surrogate(**HIER, collective=op, numGpus=123)
    result = model.estimate(1 << 25)
    assert result.ranks == 8
    assert tuple(stage.name for stage in result.stages) == expected
    assert all(s.protocol == ("SIMPLE" if s.domain == "scaleup" else "RoCE") for s in result.stages)
    assert model.predict(1 << 25, interNodeBandwidth=100) > result.total_us
    assert model.predict(1 << 25, bandwidth=100) > result.total_us


def test_hierarchy_separates_launch_compute_and_rail_sharing():
    model = Surrogate(
        **HIER,
        startupDelay=10,
        interNodeStartup=125,
        localComputeDelay=220,
        interNodeComputeDelay=90,
    )
    stages = model.estimate(1 << 22).stages
    assert [s.duration_ns for s in stages if s.domain == "compute"] == [220, 90]
    assert stages[0].startup_ns == 10
    assert [s.startup_ns for s in stages if s.domain == "scaleout"] == [125, 125]
    assert model.predict(1 << 24, interNodeTopology="rail") < model.predict(1 << 24)
    assert model.predict(1 << 24, interNodeTopology="leafspine", interNodeSpines=1) > model.predict(
        1 << 24, interNodeTopology="leafspine", interNodeSpines=4
    )


def test_remote_boundary_and_fabric_selection():
    model = Surrogate(**HOSTS, collective="p2p")
    assert model.estimate(rootRank=0).stages[0].domain == "scaleup"
    assert model.estimate(rootRank=3).stages[0].domain == "scaleout"
    assert model.estimate(rootRank=7, interNodeFabricType="ETH").stages[0].protocol == "ETH"


@pytest.mark.parametrize(
    ("address", "size", "read", "cpl", "posted"),
    [
        (0, 0, 0, 0, 0),
        (0, 8, 1, 1, 1),
        (1, 512, 2, 3, 3),
        (4095, 3, 2, 2, 2),
        (0, 1025, 3, 5, 5),
        (0, 1 << 36, 1 << 27, 1 << 28, 1 << 28),
    ],
)
def test_pcie_transaction_counts(address, size, read, cpl, posted):
    r = pcie_transfer(Scenario(), "read", size, address=address)
    w = pcie_transfer(Scenario(), "write", size, address=address)
    assert (r.read_requests, r.completion_tlps, r.write_tlps) == (read, cpl, 0)
    assert (w.read_requests, w.completion_tlps, w.write_tlps) == (0, 0, posted)


def test_pcie_mixed_hops_tags_and_credits():
    c = Scenario()
    size = 1 << 20
    fast = pcie_transfer(c, "read", size, switches=2)
    mixed = pcie_transfer(c, "read", size, link_lanes=(16, 8, 16))
    slow = pcie_transfer(replace(c, pcieLanes=8), "read", size, switches=2)
    assert fast == pcie_transfer(c, "read", size, link_lanes=(16, 16, 16))
    assert fast.duration_ns < mixed.duration_ns < slow.duration_ns
    assert mixed.read_requests == fast.read_requests == slow.read_requests
    assert pcie_transfer(replace(c, pcieTags=1), "read", size).duration_ns > slow.duration_ns
    assert (
        pcie_transfer(replace(c, pciePostedHeaderCredits=1), "write", size).duration_ns
        > fast.duration_ns
    )
    assert pcie_transfer(replace(c, pcieGeneration=5), "read", size).duration_ns < fast.duration_ns


def test_concurrent_host_writes_share_the_last_credit_window():
    c = Scenario(pcieGeneration=5, pciePostedHeaderCredits=16, pciePostedDataCredits=256)
    size = 64 << 10
    one = pcie_transfer(c, "write", size, host=True)
    shared = pcie_transfer(c, "write", size, host=True, ingress_ports=4)
    final_link = pcie_transfer(replace(c, pcieTopology="root"), "write", size, host=True)
    assert one.service_ns > shared.service_ns == final_link.service_ns
    assert shared.duration_ns > final_link.duration_ns
    assert shared.write_tlps == one.write_tlps == final_link.write_tlps
    assert shared == pcie_transfer(c, "write", size, host=True, ingress_ports=8)


def test_non_dword_read_window_respects_the_next_request_offset():
    # The first request carries five bytes. Each subsequent request
    # starts one byte past a DWORD and can carry at most four bytes.
    read = pcie_transfer(Scenario(pcieMaxReadBytes=5), "read", 14)
    assert read.read_requests == read.completion_tlps == 4


def test_arbitration_only_charges_busy_outputs():
    c = dict(
        topology="switched", forceProtocol=3, numGpus=4, dataSize=256, startupDelay=1, linksPerGpu=4
    )
    fan_in = Surrogate(**c, collective="allgather", algorithm="fullmesh")
    assert fan_in.estimate(switchArbInterval=180).total_ns - fan_in.estimate().total_ns == 80
    assert fan_in.estimate(numGpus=2) == fan_in.estimate(numGpus=2, switchArbInterval=180)
    rotated = Surrogate(**c, collective="alltoall")
    assert rotated.estimate() == rotated.estimate(switchArbInterval=180)


def test_pcie_mesh_link_sharing_and_rotation():
    c = Scenario(numNodes=4, gpusPerNode=8, pcieLanes=8, pcieGeneration=5)
    dense = pcie_exchange(c, "write", 65536)
    aligned = pcie_exchange(c, "write", 65536, pattern="aligned")
    assert dense.rounds == 24 and aligned.rounds == 3
    assert dense.write_tlps == 32 * 24 * 256
    assert dense.tlp_hops == dense.write_tlps * 3
    assert not dense.read_contention_ns
    assert dense.duration_ns == 8 * aligned.duration_ns
    assert dense.duration_ns < pcie_exchange(c, "write", 65536, trunk_lanes=4).duration_ns
    with pytest.raises(ValueError):
        pcie_exchange(Scenario(), "read", 1024, pattern="aligned")


def test_pcie_exchange_only_reports_exposed_read_contention():
    c = Scenario(numNodes=5, gpusPerNode=12, pcieLanes=2, pcieGeneration=3, pcieMps=512)
    isolated = pcie_exchange(c, "read", 512, pattern="aligned", trunk_lanes=32)
    assert not isolated.read_contention_ns
    busy = pcie_exchange(c, "read", 24 << 10, pattern="aligned", trunk_lanes=32)
    assert 0 < busy.read_contention_ns < busy.duration_ns
    assert busy.read_requests == 60 * busy.rounds * 48


def test_shared_read_queue_samples_a_bounded_prefix(monkeypatch):
    from surrogate import read_ports

    calls = []
    sample = read_ports._sample

    def observe(*args):
        calls.append(args)
        return sample(*args)

    monkeypatch.setattr(read_ports, "_sample", observe)
    c = Scenario(numNodes=5, gpusPerNode=4, pcieGeneration=3, pcieLanes=4, pcieMrrs=256)

    def exchange(config, size):
        return pcie_exchange(config, "read", size, pattern="aligned", trunk_lanes=32)

    exchange(c, 4096)  # issued requests fit the egress queue
    exchange(replace(c, pcieMps=128), 65536)  # split completions
    exchange(replace(c, pcieReplayBufferBytes=512), 65536)
    assert not calls
    small = exchange(c, 1 << 20)
    large = exchange(c, 1 << 30)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert large.duration_ns > small.duration_ns > 0
    assert large.read_requests == 1024 * small.read_requests
    assert large.tlp_hops == 1024 * small.tlp_hops
    exchange(c, (1 << 20) + 17)
    assert calls[-1][-2] == 17


def test_pcie_collective_launch_is_per_local_injector(capsys):
    main(["--pcieHierarchy=read"])
    defaults = json.loads(capsys.readouterr().out)
    expected = pcie_hierarchy(Scenario.pcie_collective(), "read").as_dict()
    assert defaults == json.loads(json.dumps(expected))
    assert defaults["ranks"] == 8 and defaults["data_bytes"] == 65536
    assert [s["startup_ns"] for s in defaults["stages"]] == [3500, 0, 0, 3500]
    c = Scenario.pcie_collective(startupDelay="17")
    result = pcie_hierarchy(c, "read")
    assert defaults["total_ns"] - result.total_ns == 2 * (3500 - 17)
    # gpu-cluster-sim continues to use its phase-specific startup table.
    assert estimate(c).stages[-1].startup_ns == c.startupSIMPLE


def test_pcie_hierarchy_uses_local_and_direct_pcie_stages():
    c = Scenario(**HIER, dataSize=4 << 20)
    result = pcie_hierarchy(c, "read")
    assert [s.domain for s in result.stages] == ["scaleup", "pcie", "pcie", "scaleup"]
    remote = pcie_exchange(c, "read", c.dataSize // c.ranks, pattern="aligned")
    assert result.stages[1].duration_ns == result.stages[2].duration_ns == remote.duration_ns
    assert (
        pcie_hierarchy(replace(c, interNodeBandwidth=1, interNodeStartup=98765), "read") == result
    )
    with pytest.raises(ValueError):
        pcie_hierarchy(replace(c, dataSize=105), "read")


def test_rdma_uses_memory_paths_and_cq_once():
    model = Surrogate(**RDMA)
    base = model.estimate(32768)
    staged = model.estimate(32768, rdmaDataPath="staged")
    assert staged.total_ns > base.total_ns
    assert [s.name for s in staged.stages if s.domain == "pcie"] == [
        "D2H staging",
        "source DMA",
        "destination DMA",
        "H2D staging",
    ]
    assert (
        model.estimate(32768, rdmaGpuPollNs=300, rdmaCqWriteNs=100).total_ns == base.total_ns + 400
    )
    assert model.estimate(32768, rdmaPcieReadGbps=10) == base
    assert model.estimate(32768, interNodeStartup=987654) == base


@pytest.mark.parametrize("op", ["signal", "fetch_add", "compare_swap"])
def test_atomic_word_size(op):
    model = Surrogate(**RDMA, rdmaOperation=op, rdmaDataPath="staged")
    assert model.predict(8) == model.predict(8 << 20)
    assert model.predict(8, rdmaStagingChunkBytes=4) == model.predict(8)
    with pytest.raises(ValueError, match="atomic word"):
        model.predict(8, rdmaStagingChunkBytes=4, rdmaStagingBufferBytes=4)


def test_staging_slots_and_partial_requests():
    model = Surrogate(**RDMA, rdmaDataPath="staged", rdmaStagingChunkBytes=32768)
    assert model.predict(65537) > model.predict(65536)
    assert model.predict(1 << 20, rdmaStagingBufferBytes=32768) > model.predict(1 << 20)
    assert model.predict(65536, rdmaOperation="put_signal") > model.predict(65536)


@pytest.mark.parametrize("operation", ["read", "send_imm"])
def test_native_staging_pool_tracks_actual_bytes(operation):
    model = Surrogate(
        **RDMA,
        rdmaDataPath="staged",
        rdmaOperation=operation,
        rdmaStagingChunkBytes=16384,
        p2pIterations=4,
    )
    # Four 4097-byte transfers exceed a 16 KiB pool by just four bytes.
    small = model.estimate(4097, rdmaStagingBufferBytes=16384)
    fits = model.estimate(4097, rdmaStagingBufferBytes=16388)
    large = model.estimate(4097, rdmaStagingBufferBytes=65536)
    assert small.total_ns > fits.total_ns == large.total_ns
    assert large.total_ns < 4 * model.estimate(4097, p2pIterations=1).total_ns
    assert model.estimate(4097, rdmaQueueDepth=1).total_ns > large.total_ns


def test_staging_pool_is_carried_across_phases():
    model = Surrogate(
        algorithm="hierarchical",
        numNodes=2,
        gpusPerNode=2,
        interNodeTopology="host",
        rdmaDataPath="staged",
        rdmaSubmission="detailed",
        pcieModel="tlp",
        interNodeLatency=10000,
    )
    small = model.estimate(4 * 123132)
    large = model.estimate(4 * 123132, rdmaStagingBufferBytes=1 << 20)
    assert small.total_ns > large.total_ns
    assert "wait for staging space" in [s.name for s in small.stages]
    assert "wait for staging space" not in [s.name for s in large.stages]


def test_profile_has_precedence_and_relative_paths(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = CONFIG / "h200-tree-allreduce.cfg"
    model = Surrogate(protocolConfig=cfg, bandwidth=20, algorithm="ring", numGpus=8)
    assert (model.scenario.algorithm, model.scenario.bandwidth) == ("tree", 170)
    assert model.predict(1 << 20, bandwidth=8, algorithm="ring") == model.predict(1 << 20)
    (tmp_path / "tiny.profile").write_text("bandwidthGbps = 200\nlatencyNs = 50\n")
    (tmp_path / "tiny.cfg").write_text(
        "[stack]\nprofile = tiny.profile\nbandwidthGbps = 400\n[op]\ncollective = p2p\n"
    )
    assert Surrogate(protocolConfig=tmp_path / "tiny.cfg").scenario.bandwidth == 400


@pytest.mark.parametrize(
    "invalid",
    [
        {"numGpu": 8},
        {"dataSize": -1},
        {"dataSize": 1.5},
        {"numGpus": True},
        {"numNodes": 0},
        {"rootRank": 4},
        {"linkDataRate": -1},
        {"pcieMps": 17},
        {"pcieLanes": 3},
        {"pcieTags": 0},
        {"pcieModel": "tlp"},
        {"interNodeTopology": "unsupported"},
        {"soRoceWireEfficiency": "nan"},
        {"vcCredits": 0},
        {"fecK": 20},
        {"rdmaMtu": 0},
        {"algorithm": "hierarchical"},
        {"algorithm": "nvls"},
        {"collective": "rdma"},
        {"rdmaSubmission": "detailed"},
        {"collective": "allgather", "algorithm": "tree"},
        dict(RDMA, rdmaOperation="compare_swap", rdmaRemoteAddress=17),
        dict(RDMA, rdmaOperation="put_signal", rdmaSignalAddress=0),
        dict(RDMA, rdmaOperation="send", rdmaReceivePostDelayNs=1000000),
        dict(RDMA, rdmaOperation="send_imm", rdmaReceivePostNs=1000000),
        dict(RDMA, rdmaQueueDepth=1 << 21),
        dict(RDMA, rdmaQpsPerPeer=65537),
        dict(HIER, interNodeTopology="ring"),
        dict(HOSTS, algorithm="tree", rdmaSubmission="detailed"),
        dict(HOSTS, collective="broadcast", rdmaSubmission="detailed"),
        dict(HOSTS, topology="switched", algorithm="sharp"),
        {"numGpus": 1, "collective": "incast"},
        {"p2pIterations": 1000001},
        {"protocolConfig": CONFIG / "p2p-roce-lossy.cfg"},
        {"protocolConfig": "missing.cfg"},
    ],
)
def test_unsupported_inputs_are_not_silently_ignored(invalid):
    with pytest.raises(ValueError):
        Surrogate(**invalid).estimate()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"link_lanes": []},
        {"link_lanes": [16, 6]},
        {"link_lanes": [16], "switches": 2},
        {"address": -1},
        {"switches": -2},
        {"source_gbps": float("inf")},
        {"destination_gbps": True},
        {"destination_gbps": -1},
        {"ingress_ports": 0},
        {"ingress_ports": True},
        {"host": True, "ingress_ports": 2},
    ],
)
def test_invalid_pcie_path(kwargs):
    with pytest.raises(ValueError):
        pcie_transfer(Scenario(), "read", 8192, **kwargs)


@pytest.mark.parametrize(
    ("operation", "field"), [("read", "source_gbps"), ("write", "destination_gbps")]
)
@pytest.mark.parametrize("rates", [(128.0, 128), (128, 128.0)])
def test_pcie_memory_rate_is_independent_of_cache_order(operation, field, rates):
    from surrogate.pcie import _ledger

    _ledger.cache_clear()
    c = Scenario()
    base = pcie_transfer(c, operation, 24).duration_ns
    for rate in rates:
        duration = pcie_transfer(c, operation, 24, **{field: rate}).duration_ns
        assert duration == base + ns(24, 128)
    assert pcie_transfer(c, operation, 24, **{field: 127.9}).duration_ns == base + 2


def test_cli(capsys):
    main(["--algorithm=hierarchical", "--numNodes=2", "--gpusPerNode=4", "--dataSize=102400"])
    output = json.loads(capsys.readouterr().out)
    assert output["total_ns"] == sum(stage["duration_ns"] for stage in output["stages"])
    assert output["total_us"] == output["total_ns"] / 1000
    main(["--pcieTransfer=read", "--pcieLinkLanes=16,4,16", "--dataSize=1025"])
    output = json.loads(capsys.readouterr().out)
    assert output["read_requests"] == 3
    main(["--pcieExchange=write", "--numNodes=4", "--gpusPerNode=8", "--dataSize=1024"])
    assert json.loads(capsys.readouterr().out)["rounds"] == 24
    main(["--pcieHierarchy=read", "--numNodes=2", "--gpusPerNode=4", "--dataSize=8192"])
    assert json.loads(capsys.readouterr().out)["stages"][1]["domain"] == "pcie"
    with pytest.raises(SystemExit) as exc:
        main(["--pcieHost"])
    assert exc.value.code == 2


def test_whole_dma_rates_agree_across_input_formats(monkeypatch, capsys):
    # 72 B / 384 Gbps takes 1.5 ns before rounding.
    request = dict(RDMA, pcieModel="bandwidth", dataSize=72, rdmaPcieReadGbps=384)
    expected = Surrogate(**request).estimate().total_ns
    for value in (384.0, "384", "3.84e2"):
        assert Surrogate(**dict(request, rdmaPcieReadGbps=value)).estimate().total_ns == expected
    assert Scenario(rdmaPcieReadGbps=384.5).rdmaPcieReadGbps == 384.5
    profile = Surrogate(protocolConfig=CONFIG / "ibgda-p2p.cfg", **HOSTS)
    rate = profile.scenario.rdmaPcieReadGbps
    assert ns(2384, rate) == ns(2384, 256)
    main([f"--{name}={value}" for name, value in request.items()])
    assert json.loads(capsys.readouterr().out)["total_ns"] == expected
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request) + "\n"))
    main(["--batch", "-"])
    assert json.loads(capsys.readouterr().out)["total_ns"] == expected


@pytest.mark.parametrize("stdin", [False, True])
def test_batch_matches_single_requests(tmp_path, monkeypatch, capsys, stdin):
    requests = [
        {},
        dict(HIER, dataSize=1 << 20, collective="alltoall"),
        dict(RDMA, rdmaOperation="read", dataSize=32768),
        dict(pcieTransfer="write", pcieHost=True, dataSize=1024),
        dict(pcieExchange="read", numNodes=2, gpusPerNode=4, dataSize=300),
        dict(pcieHierarchy="write", numNodes=4, gpusPerNode=4, dataSize=8192),
    ]
    expected = []
    for row in requests:
        main([f"--{k}" if v is True else f"--{k}={v}" for k, v in row.items()])
        expected.append(json.loads(capsys.readouterr().out))
    data = "\n\n".join(map(json.dumps, requests))
    if stdin:
        monkeypatch.setattr("sys.stdin", StringIO(data))
        main(["--batch", "-"])
    else:
        source = tmp_path / "cases.jsonl"
        source.write_text(data)
        main([f"--batch={source}"])
    assert [json.loads(s) for s in capsys.readouterr().out.splitlines()] == expected


@pytest.mark.parametrize(
    "entry",
    [
        "not JSON",
        '["options"]',
        '{"batch":"-"}',
        '{"help":"x"}',
        '{"pcieHost":"false"}',
        '{"dataSize":null}',
        '{"dataSize":-1}',
        '{"dataSiz":123}',
        '{"pcieTransfer":"read","pcieExchange":"read"}',
    ],
)
def test_batch_reports_line_and_stops_at_bad_row(entry, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", StringIO("{}\n\n" + entry + "\n{}\n"))
    with pytest.raises(SystemExit) as error:
        main(["--batch", "-"])
    assert error.value.code == 2
    result = capsys.readouterr()
    assert "line 3" in result.err
    assert len(result.out.splitlines()) == 1
    assert json.loads(result.out)["total_ns"] == Surrogate().estimate().total_ns


def test_batch_rejects_shared_options():
    with pytest.raises(SystemExit) as error:
        main(["--batch", "-", "--numGpus=4"])
    assert error.value.code == 2


def test_striped_curve_preserves_barriers_and_excludes_flags_from_payload(tmp_path, capsys):
    layout = StripedLayout(roundBytes=4096)
    assert layout.anchors == (512, 1024, 2048, 4096)
    curve = StripedWrites(layout, (500, 840, 1460, 2330))
    point = curve.estimate(4096 + 1536)
    assert point.rounds == 2
    assert point.write_tlps == 32 * 24 * (22 + 2)
    assert point.tlp_hops == 3 * point.write_tlps
    assert point.duration_ns == 2330 + (840 + 1460) // 2
    assert curve.predict(8192) == 4.66
    path = tmp_path / "curve.json"
    path.write_text(json.dumps(curve.as_dict()))
    main([f"--pcieStriped={path}", "--dataSize=5632"])
    assert json.loads(capsys.readouterr().out)["total_ns"] == point.duration_ns
    with pytest.raises(SystemExit):
        main([f"--pcieStriped={path}", "--dataSize=512", "--pcieLanes=16"])
    with pytest.raises(ValueError):
        curve.estimate(1500)
    with pytest.raises(ValueError):
        StripedWrites(layout, (1, 2, 3))
    with pytest.raises(ValueError):
        StripedWrites.from_dict({"pattern": "striped", "layout": {}, "durations_ns": []})
    with pytest.raises(ValueError):
        StripedLayout(roundBytes=1025)
