# SPDX-License-Identifier: GPL-2.0-only
"""Live driver checks for protocol and algorithm choices near size boundaries."""

import sys

import pytest
from test_ibgda import ROOT, pytestmark, run  # noqa: F401

sys.path.insert(0, str(ROOT))
from surrogate import Surrogate  # noqa: E402

MCCL = dict(protocolModel="ns3::McclProtocolModel", fabricType="MetaXLink")


def cases():
    """Move one byte per peer across each threshold, keeping equal shards.

    P2P uses the entire transfer. For the AUTO choice, move the total
    tensor by one rank count to keep every GPU's partition integral.
    """
    for n in (4, 8, 16, 32):
        common = dict(
            numGpus=n,
            topology="switched",
            linksPerGpu=4,
            bandwidth=225,
            latency=135,
            startupLL=1200,
            startupLL128=3500,
            startupSIMPLE=7500,
            switchVoqDepth=65536,
        )
        for threshold in (8192, 2 << 20):
            for shift in (-1, 0, 1):
                size = threshold + shift
                for algo in ("ring", "fullmesh", "tree"):
                    ops = (
                        ("allreduce",)
                        if algo == "tree"
                        else ("allreduce", "allgather", "reducescatter")
                    )
                    for op in ops:
                        yield (
                            "peer-" + algo,
                            dict(common, algorithm=algo, collective=op, dataSize=n * size),
                        )
                yield "p2p", dict(common, collective="p2p", dataSize=size)
                for mode in (0, 1):
                    d = dict(
                        common,
                        **MCCL,
                        topology="fullmesh",
                        collective="alltoall",
                        mcclOptimizationA2A=mode,
                        dataSize=n * size,
                    )
                    if mode:
                        d["mcclAllToAllDispatch"] = "grouped_p2p"
                    yield f"mccl-{mode}", d
        for shift in (-1, 0, 1):
            for channels in (1, 2, 4, 8):
                yield (
                    "grouped-p2p",
                    dict(
                        common,
                        collective="alltoall",
                        p2pChannelsPerPeer=channels,
                        dataSize=n * (16384 * channels + shift),
                    ),
                )
            for op in ("allreduce", "allgather"):
                yield (
                    "auto-" + op,
                    dict(common, algorithm="auto", collective=op, dataSize=(8 << 20) + shift * n),
                )
            for chunk in (128 << 10, 8 << 20):
                yield (
                    "bulk",
                    dict(
                        common,
                        collective="p2p",
                        bulkChunkSize=chunk,
                        forceProtocol=3,
                        dataSize=chunk + shift,
                    ),
                )


def case_id(family, flags):
    return f"{family}-{flags['collective']}-{flags['numGpus']}r-{flags['dataSize']}B"


@pytest.mark.parametrize("flags", [pytest.param(d, id=case_id(f, d)) for f, d in cases()])
def test_schedule_selectors(flags):
    estimate = Surrogate(**flags).estimate()
    packet = run(*(f"--{k}={v}" for k, v in flags.items()))
    assert int(packet["switchDroppedPackets"]) == int(packet["retransmittedPackets"]) == 0
    assert estimate.algorithm == packet["selectedAlgorithm"]
    # Startup for a ring uses the whole tensor. Only compare the protocols
    # on the wire, which may have been selected from individual shards.
    protocols = {s.protocol for s in estimate.stages if s.domain == "scaleup"}
    assert packet["selectedProtocol"] in {"LL", "LL128", "SIMPLE"}
    assert protocols == {packet["selectedProtocol"]}
    ref = int(packet["simTimeNs"])
    assert ref > 0
    assert abs(estimate.total_ns / ref - 1) <= 0.10, (estimate, ref)


@pytest.mark.parametrize("n", [2, 3, 4, 5, 8, 16, 32])
@pytest.mark.parametrize("topology", ["fullmesh", "switched"])
@pytest.mark.parametrize("channels", [1, 8])
def test_grouped_mixed_protocol(n, topology, channels):
    # Exactly one rank owns a SIMPLE shard. All others still receive LL.
    flags = dict(
        numGpus=n,
        collective="alltoall",
        topology=topology,
        linksPerGpu=2,
        latency=510,
        bandwidth=400,
        switchArbInterval=50,
        switchCutThroughDelay=200,
        dataSize=n * channels * 16384 + 1,
        p2pChannelsPerPeer=channels,
        startupLL=2000 if channels == 8 else 8800,
        startupSIMPLE=5100,
    )
    estimate = Surrogate(**flags).estimate()
    packet = run(*(f"--{k}={v}" for k, v in flags.items()))
    assert estimate.stages[0].protocol == packet["selectedProtocol"] == "per_transfer"
    assert estimate.stages[0].startup_ns == max(flags["startupLL"], flags["startupSIMPLE"])
    assert abs(estimate.total_ns / int(packet["simTimeNs"]) - 1) <= 0.02


@pytest.mark.parametrize(
    "overrides",
    [
        dict(
            numGpus=32,
            dataSize=8736,
            linksPerGpu=18,
            latency=135,
            bandwidth=160,
            switchCutThroughDelay=100,
            **MCCL,
            mcclOptimizationA2A=0,
        ),
        dict(
            numGpus=4,
            dataSize=1320556,
            linksPerGpu=4,
            latency=360,
            bandwidth=400,
            **MCCL,
            mcclOptimizationA2A=1,
            mcclAllToAllDispatch="grouped_p2p",
        ),
        dict(
            numGpus=8,
            dataSize=12067310,
            linksPerGpu=4,
            latency=80,
            bandwidth=225,
            switchArbInterval=200,
            bulkChunkSize=1 << 20,
            p2pChannelsPerPeer=4,
        ),
        dict(numGpus=32, dataSize=227, linksPerGpu=18, latency=135, bandwidth=225),
        dict(numGpus=8, dataSize=3, linksPerGpu=4, latency=135, bandwidth=225),
        dict(
            numGpus=64,
            dataSize=2499,
            linksPerGpu=18,
            latency=80,
            bandwidth=448,
            switchArbInterval=200,
            forceProtocol=1,
        ),
    ],
)
def test_switch_tail_and_padding(overrides):
    flags = dict(topology="switched", collective="alltoall", startupDelay=1, **overrides)
    estimate = Surrogate(**flags).estimate()
    packet = run(*(f"--{k}={v}" for k, v in flags.items()))
    assert estimate.stages[0].protocol == packet["selectedProtocol"]
    assert abs(estimate.total_ns / int(packet["simTimeNs"]) - 1) <= 0.02
