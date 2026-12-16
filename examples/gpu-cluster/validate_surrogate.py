#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run paired, reproducible predictions and live ns-3 packet simulations."""

import argparse
import csv
import hashlib
import json
import math
import random
import re
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from surrogate import Scenario, Surrogate, pcie_exchange, pcie_hierarchy, pcie_transfer  # noqa: E402

COLLECTIVES = ("allreduce", "reducescatter", "allgather", "alltoall")
FABRICS = ("host", "tor", "rail", "fullmesh", "leafspine")
MEMORIES = ("gpudirect", "host", "staged")
OPERATIONS = (
    "write",
    "read",
    "send",
    "write_imm",
    "send_imm",
    "signal",
    "put_signal",
    "fetch_add",
    "compare_swap",
)
MCCL = dict(protocolModel="ns3::McclProtocolModel", fabricType="MetaXLink")
CHAIN = "pcie-chain"
CHAIN_DELAYS_NS = (10, 20, 85, 230)
MESH = "pcie-mesh"
COMPOSED = "pcie-hierarchy"
INTEGRATED = "pcie-collective"
FIXED_SIZES = tuple(x << 10 for x in (1, 4, 16, 64, 256, 512)) + tuple(
    x << 20 for x in (1, 2, 4, 6, 7, 8, 9, 10, 12, 16, 32)
)


def profile_options():
    """The shipped lossless stack and operation programs, with their host shapes."""
    for path in sorted((ROOT / "configs/protocol_configs").glob("*.cfg")):
        name = path.stem
        if name in ("p2p-roce-lossy", "p2p-roce-lossy-sack"):
            continue
        if name.startswith("h200") or name == "p2p-single":
            shape = dict(numGpus=8)
        elif name == "eth-hierarchical":
            shape = dict(numNodes=2, gpusPerNode=4)
        else:
            fabric = "ETH" if "eth" in name else "RoCE"
            shape = dict(
                numNodes=2, gpusPerNode=2, interNodeTopology="host", interNodeFabricType=fabric
            )
        yield dict(shape, protocolConfig=str(path.relative_to(ROOT)))


def cases(seed, samples, *, exclude_seeds=(), chain_delays_ns=CHAIN_DELAYS_NS):
    """One random size inside each log interval for every workload stratum."""
    rng = random.Random(seed)
    if not exclude_seeds:
        for index in range(samples):
            yield from stratum(rng, index, samples, chain_delays_ns)
        return

    def key(case):
        domain, flags = case
        return domain, json.dumps(flags, sort_keys=True)

    # A different seed alone can repeat an input, especially in the first
    # few byte intervals. Redraw only those entries, keeping the operation
    # and interval fixed. The main RNG stream and all other inputs stay
    # unchanged. This step never sees packet times or predictions.
    seen = {
        key(case)
        for prior in exclude_seeds
        for case in cases(prior, samples, chain_delays_ns=chain_delays_ns)
    }
    redraw = random.Random(f"redraw-{seed}")
    for index in range(samples):
        batch = list(stratum(rng, index, samples, chain_delays_ns))
        pending = range(len(batch))
        for attempt in range(128):
            if attempt:
                replacement = list(stratum(redraw, index, samples, chain_delays_ns))
                for pos in pending:
                    batch[pos] = replacement[pos]
            collisions = []
            for pos in pending:
                identity = key(batch[pos])
                if identity in seen:
                    collisions.append(pos)
                else:
                    seen.add(identity)
            if not collisions:
                break
            pending = collisions
        else:
            raise ValueError(
                f"No disjoint input in interval {index}, position {collisions[0]}. "
                "Try fewer intervals or fewer excluded seeds."
            )
        yield from batch


def stratum(rng, i, samples, chain_delays_ns=CHAIN_DELAYS_NS):
    pick = rng.choice

    def size(low=10, high=26, align=1):
        bits = low + (high - low) * (i + rng.random()) / samples
        return max(1, int(2**bits / align)) * align

    def local():
        launch = (
            dict(startupDelay=1, startupLL=1, startupLL128=1, startupSIMPLE=1)
            if i % 2 == 0
            else dict(startupLL=2700, startupLL128=4300, startupSIMPLE=6800, startupPerGpuNs=13)
        )
        return dict(
            launch,
            bandwidth=pick((160, 225, 400, 800)),
            latency=pick((135, 360, 510)),
            linksPerGpu=pick((1, 2, 4, 8, 18, 24)),
            numLanes=pick((1, 2, 4)),
            bulkChunkSize=pick((131072, 1048576, 8388608)),
            switchCutThroughDelay=pick((100, 200)),
            switchVoqDepth=65536,
        )

    def net(t, g=1):
        return dict(
            local(),
            numNodes=pick((2, 3, 4, 8) if g == 1 else (2, 3, 4)),
            gpusPerNode=g,
            interNodeTopology=t,
            interNodeBandwidth=pick((100, 200, 400, 800)),
            interNodeLatency=pick((250, 950, 3500, 10000)),
            interNodeStartup=1 if i % 2 == 0 else 4750,
            interNodeSpines=pick((1, 2, 3)) if t == "leafspine" else 0,
        )

    for t in ("ring", "switched", "fullmesh"):
        n = pick((2, 4, 8, 16, 32))
        base = dict(local(), topology=t, numGpus=n)
        for op in COLLECTIVES + ("reduce", "broadcast", "p2p", "incast", "fanout"):
            yield "scaleup", dict(base, collective=op, dataSize=size(), rootRank=rng.randrange(n))
        yield "scaleup", dict(base, algorithm="tree", dataSize=size())
        yield (
            "scaleup",
            dict(
                base,
                algorithm="tree",
                forceProtocol=3,
                treeMaxChannels=pick((2, 4, 8, 24)),
                dataSize=size(17, 27),
            ),
        )
        yield "scaleup", dict(base, ringProgress="slice", forceProtocol=3, dataSize=size(16, 26))
        for op in COLLECTIVES[:3]:
            yield "scaleup", dict(base, algorithm="fullmesh", collective=op, dataSize=size())
        if t == "ring":
            continue
        for mode in (0, 1):
            mc = dict(
                base,
                **MCCL,
                collective="alltoall",
                mcclOptimizationA2A=mode,
                p2pChannelsPerPeer=pick((1, 2, 4)),
                dataSize=size(10, 26, n),
            )
            if mode:
                mc["mcclAllToAllDispatch"] = "grouped_p2p"
            yield "scaleup", mc
        if t == "switched":
            for algo, op in (("nvls", "allreduce"), ("nvls", "allgather"), ("sharp", "allreduce")):
                yield "scaleup", dict(base, algorithm=algo, collective=op, dataSize=size())

    for t in FABRICS + ("ring",):
        ops = COLLECTIVES + ("reduce", "broadcast", "p2p", "fanout", "incast")
        for op in ops:
            base = net(t)
            if i % 3 == 1 and t in ("tor", "host", "leafspine"):
                base["interNodeFabricType"] = "ETH"
                base["voqDropThreshold"] = 0
            yield "scaleout", dict(base, collective=op, dataSize=size())
        if t == "ring":
            continue
        for top, algo in (("switched", "ring"), ("switched", "fullmesh"), ("fullmesh", "fullmesh")):
            for op in COLLECTIVES:
                p = dict(
                    net(t, pick((2, 4, 8))),
                    algorithm="hierarchical",
                    collective=op,
                    intraNodeTopology=top,
                    intraNodeAlgorithm=algo,
                    dataSize=size(12, 28),
                )
                if i % 3 == 1:
                    p.update(MCCL)
                if i % 3 == 2:
                    p.update(
                        localComputeDelay=210,
                        interNodeComputeDelay=150,
                        interNodeBwRamp=1560,
                        interNodeBwRampThreshold=65536,
                        interNodeStartupLL=830,
                        interNodeStartupLL128=1430,
                        interNodeStartupSIMPLE=2910,
                    )
                yield "hierarchical", p
        for algo in ("ring", "ncclring"):
            g = pick((2, 4, 8))
            yield (
                "multi-host-ring",
                dict(
                    net(t, g),
                    algorithm=algo,
                    dataSize=size(12, 27),
                    ringChannels=pick((1, g // 2, g)) if algo == "ncclring" else 0,
                ),
            )
        for op in COLLECTIVES:
            # Large groups stress the shared trunk and destination fan-in.
            # Use equal rank shards so the byte ledger is exact.
            nodes = pick((8, 16))
            yield (
                "large-hierarchical",
                dict(
                    net(t, 8),
                    numNodes=nodes,
                    algorithm="hierarchical",
                    collective=op,
                    dataSize=size(14, 27, nodes * 8),
                ),
            )

    for mode, path, op in product(("bandwidth", "tlp"), MEMORIES, OPERATIONS):
        base = dict(
            net(pick(("host", "tor", "fullmesh"))),
            numNodes=2,
            collective="rdma",
            algorithm="p2p",
            rdmaSubmission="detailed",
            rdmaOperation=op,
            rdmaInitiator=pick(("gpu", "cpu")),
            rdmaDataPath=path,
            pcieModel=mode,
            p2pIterations=pick((1, 2, 4)),
            dataSize=size(4, 20),
            rdmaGpuWqeBuildNs=60,
            rdmaCpuWqeBuildNs=150,
            rdmaDoorbellBatch=pick((1, 4)),
            rdmaReadServiceNs=40,
            rdmaAtomicServiceNs=130,
            rdmaCpuHandoffNs=350,
            rdmaCpuPollNs=90,
            rdmaGpuPollNs=40,
            rdmaMtu=pick((1024, 2048, 4096, 8192)),
            rdmaDmaReadNs=35,
            rdmaDmaWriteNs=45,
            rdmaStagingChunkBytes=pick((16384, 32768, 65536)),
        )
        if mode == "tlp":
            base.update(
                pcieGeneration=pick((3, 4, 5)),
                pcieLanes=pick((4, 8, 16)),
                pcieTopology=pick(("switch", "root")),
                pcieMps=pick((128, 256, 512)),
                pcieMrrs=pick((256, 512, 1024)),
                pcieRcb=pick((64, 128)),
                pcieTags=pick((4, 16, 32, 64)),
                rdmaLocalAddress=rng.randrange(4096),
                rdmaRemoteAddress=rng.randrange(4096),
            )
            if op in ("fetch_add", "compare_swap"):
                base["rdmaLocalAddress"] &= ~7
                base["rdmaRemoteAddress"] &= ~7
        else:
            base.update(
                rdmaPcieReadGbps=192,
                rdmaPcieWriteGbps=205,
                rdmaD2hGbps=144,
                rdmaH2dGbps=165,
                rdmaHostReadGbps=250,
                rdmaHostWriteGbps=280,
            )
        yield "rdma-" + mode, base

    for t, path, op in product(FABRICS, MEMORIES, COLLECTIVES):
        g = pick((2, 4, 8))
        p = dict(
            net(t, g),
            algorithm="hierarchical",
            collective=op,
            rdmaSubmission="detailed",
            rdmaDataPath=path,
            pcieModel="tlp",
            pcieGeneration=pick((4, 5)),
            pcieTopology=pick(("switch", "root")),
            rdmaInitiator=pick(("gpu", "cpu")),
        )
        if i % 3 == 1:
            p.update(intraNodeTopology="fullmesh", intraNodeAlgorithm="fullmesh")
        p["dataSize"] = size(10, 18) * g * p["numNodes"]
        yield "hierarchical-rdma", p

    for row in profile_options():
        yield "profiles", dict(row, dataSize=size(11, 23, 8))
    for delay in chain_delays_ns:
        yield CHAIN, dict(bytes=size(3, 21), switchNs=delay)
        for gen in (3, 4, 5):
            widths = (1, 2, 4, 8, 16, 32)
            yield (
                CHAIN,
                dict(
                    bytes=size(3, 21),
                    switchNs=delay,
                    generation=gen,
                    trunkLanes=pick(widths),
                    gpu0Lanes=pick(widths),
                    gpu1Lanes=pick(widths),
                    nicLanes=pick(widths),
                ),
            )

    for n, width in ((1, 8), (2, 2), (2, 4), (2, 8), (3, 4), (4, 8)):
        for op in ("read", "write"):
            for pattern in ("alltoall", "aligned") if n > 1 else ("alltoall",):
                yield (
                    MESH,
                    dict(
                        switches=n,
                        ranksPerSwitch=width,
                        operation=op,
                        bytes=size(4, 16),
                        generation=pick((3, 4, 5)),
                        accessLanes=pick((4, 8, 16)),
                        trunkLanes=pick((4, 8, 16, 32)),
                        pattern=pattern,
                        switchNs=pick((10, 20, 40, 100)),
                        mps=pick((128, 256, 512)),
                        mrrs=pick((128, 256, 512, 1024)),
                    ),
                )


def composed_cases(seed, samples):
    """Independent local fabrics with a PCIe barrier between local phases."""
    rng = random.Random(seed)
    pick = rng.choice
    for i in range(samples):
        for (n, g), op, direction in product(
            ((2, 4), (2, 8), (3, 4), (4, 8)), COLLECTIVES, ("read", "write")
        ):
            shard = int(2 ** (5 + 11 * (i + rng.random()) / samples))
            launch = 1 if i % 2 == 0 else 3500
            yield (
                COMPOSED,
                dict(
                    MCCL,
                    algorithm="hierarchical",
                    collective=op,
                    dataSize=n * g * shard,
                    numNodes=n,
                    gpusPerNode=g,
                    intraNodeAlgorithm="fullmesh",
                    intraNodeTopology=pick(("fullmesh", "switched")),
                    bandwidth=pick((160, 225, 400)),
                    latency=pick((135, 360)),
                    numLanes=pick((1, 2, 4)),
                    linksPerGpu=pick((1, 4, 8)),
                    startupDelay=launch,
                    startupLL=launch,
                    startupLL128=launch,
                    startupSIMPLE=launch,
                    forceProtocol=3,
                    pcieHierarchy=direction,
                    pcieGeneration=pick((3, 4, 5)),
                    pcieLanes=pick((4, 8, 16)),
                    pcieTrunkLanes=pick((8, 16, 32)),
                    pcieSwitchLatencyNs=pick((10, 20, 40)),
                    pcieMps=pick((128, 256, 512)),
                    pcieMrrs=pick((128, 256, 512, 1024)),
                ),
            )


def fixed_cases(sizes, *, pcie):
    """Compare operations and ranks at equal input sizes with fixed links.

    Keep the PCIe compositions separate from single-run packet references.
    Common synthetic timing inputs are independent of operation and rank count.
    """
    launch = 3500
    local = dict(
        MCCL,
        bandwidth=225,
        latency=135,
        linksPerGpu=1,
        numLanes=1,
        startupDelay=launch,
        startupLL=launch,
        startupLL128=launch,
        startupSIMPLE=launch,
        forceProtocol=3,
    )
    network = dict(
        interNodeBandwidth=400,
        interNodeLatency=1000,
        interNodeStartup=launch,
        switchVoqDepth=65536,
    )
    for size, op in product(sizes, COLLECTIVES):
        common = dict(local, collective=op, dataSize=size)
        if not pcie:
            for g in (4, 8):
                yield "scaleup", dict(common, numGpus=g, topology="fullmesh", algorithm="fullmesh")
            for n in (4, 8, 16, 32):
                yield (
                    "scaleout",
                    dict(
                        network,
                        numNodes=n,
                        gpusPerNode=1,
                        collective=op,
                        dataSize=size,
                        interNodeTopology="tor",
                    ),
                )
        for n in (2, 4):
            multi = dict(
                common,
                numNodes=n,
                gpusPerNode=8,
                intraNodeTopology="fullmesh",
                intraNodeAlgorithm="fullmesh",
                algorithm="hierarchical",
            )
            if not pcie:
                yield (
                    "hierarchical",
                    dict(multi, **network, interNodeTopology="host", interNodeFabricType="RoCE"),
                )
                continue
            for direction in ("read", "write"):
                yield (
                    COMPOSED,
                    dict(
                        multi,
                        pcieHierarchy=direction,
                        pcieGeneration=5,
                        pcieLanes=8,
                        pcieTrunkLanes=16,
                        pcieSwitchLatencyNs=20,
                        pcieMps=256,
                        pcieMrrs=512,
                    ),
                )


def local_preset(launch):
    """Settings built into the local injectors in pcie-collective.cc."""
    return dict(
        MCCL,
        algorithm="hierarchical",
        intraNodeAlgorithm="fullmesh",
        startupLL=launch,
        startupLL128=launch,
        startupSIMPLE=launch,
        forceProtocol=3,
    )


def integrated_cases(source):
    """Run each composed configuration with all groups in one Simulator::Run."""
    for domain, flags in source:
        preset = local_preset(flags["startupDelay"])
        if domain != COMPOSED or any(flags.get(k) != v for k, v in preset.items()):
            raise ValueError("The integrated example requires the MCCL SIMPLE local preset")
        yield INTEGRATED, {k: v for k, v in flags.items() if k not in preset}


def pressure_cases(seed, samples):
    """Deliberately oversample narrow PCIe access links and wide trunks."""
    rng = random.Random(seed)
    for _ in range(samples):
        switches = rng.choice((2, 3, 3, 4, 5))
        width = rng.choice((3, 4, 5, 6, 7, 8, 10, 12, 14, 16))
        generation = rng.choice((3, 4, 5))
        access = rng.choice((2, 4, 4, 4, 8))
        trunk = rng.choice((16, 32, 32))
        mrrs = rng.choice((128, 256, 256, 512))
        mps = rng.choice((128, 256, 512))
        yield (
            MESH,
            dict(
                switches=switches,
                ranksPerSwitch=width,
                operation="read",
                pattern="aligned",
                bytes=int(2 ** rng.uniform(12, 15.5)),
                generation=generation,
                accessLanes=access,
                trunkLanes=trunk,
                switchNs=rng.choice((10, 20, 30, 40, 80)),
                mps=mps,
                mrrs=mrrs,
            ),
        )


def staging_cases(seed, samples):
    """Hold a workload fixed while varying queue depth or posted credits.

    Keep each host's initial set of requests within its staging pool. A
    nonzero launch override makes the transport effects easier to resolve.
    Favor larger local groups and CPU issue to exercise simultaneous D2H
    and NIC writes to the host.
    """
    rng = random.Random(seed)
    pick = rng.choice
    for _ in range(samples):
        g = pick((2, 4, 4, 8, 8))
        n = pick((3, 4))
        op = pick(COLLECTIVES)
        per_peer = int(2 ** rng.uniform(10, 15.3))
        options = dict(
            algorithm="hierarchical",
            numNodes=n,
            gpusPerNode=g,
            interNodeTopology=pick(("host", "tor", "rail", "leafspine", "fullmesh")),
            collective=op,
            dataSize=per_peer * n * (1 if op == "allgather" else g),
            startupDelay=1,
            startupLL=1,
            startupLL128=1,
            startupSIMPLE=1,
            interNodeStartup=1,
            interNodeBandwidth=pick((200, 400, 800)),
            interNodeLatency=pick((250, 950, 2500)),
            rdmaInitiator=pick(("cpu", "cpu", "gpu")),
            rdmaDataPath="staged",
            rdmaSubmission="detailed",
            rdmaStagingBufferBytes=1 << 20,
            pcieModel="tlp",
            pcieTopology="switch",
            pcieGeneration=pick((4, 5)),
            pcieLanes=pick((8, 16, 16)),
        )
        for queue, credits in ((32, 32), (64, 32), (128, 32), (64, 16), (64, 64)):
            yield (
                "hierarchical-rdma",
                dict(
                    options,
                    pcieQueuePackets=queue,
                    pciePostedHeaderCredits=credits,
                    pciePostedDataCredits=credits * 16,
                ),
            )


def rdma_ring_cases(seed, samples):
    """Cross host boundaries with detailed writes, with and without rotation.

    Hold shard sizes in the same range across rank counts and channel
    counts. A minimal launch delay makes PCIe and staging costs visible.
    """
    rng = random.Random(seed)
    pick = rng.choice
    for i in range(samples):
        for route, algorithm, mode, memory in product(
            FABRICS, ("ring", "ncclring"), ("bandwidth", "tlp"), MEMORIES
        ):
            n, g = pick((2, 3, 4)), pick((2, 4, 8))
            parallel = algorithm == "ncclring"
            channels = pick((1, max(2, g // 2), g)) if parallel else 1
            shard = int(2 ** (6 + 11 * (i + rng.random()) / samples))
            options = dict(
                numNodes=n,
                gpusPerNode=g,
                algorithm=algorithm,
                collective="allreduce" if parallel else pick(COLLECTIVES[:3]),
                dataSize=shard * n * g * channels,
                interNodeTopology=route,
                intraNodeTopology=pick(("switched", "fullmesh")),
                bandwidth=pick((160, 225, 400, 800)),
                latency=pick((135, 360, 510)),
                numLanes=pick((1, 2, 4)),
                linksPerGpu=pick((2, 4, 18)),
                interNodeBandwidth=pick((100, 200, 400, 800)),
                interNodeLatency=pick((250, 950, 3500)),
                startupDelay=1,
                interNodeStartup=1,
                perStepSwOverhead=pick((0, 50, 200)),
                switchVoqDepth=65536,
                rdmaSubmission="detailed",
                rdmaDataPath=memory,
                rdmaInitiator=pick(("cpu", "gpu")),
                rdmaMtu=pick((2048, 4096, 8192)),
                pcieModel=mode,
            )
            if parallel:
                options["ringChannels"] = channels
            if route == "leafspine":
                options["interNodeSpines"] = pick((1, 2, 4))
            if i % 2:
                options.update(MCCL)
            if memory == "staged":
                unit = pick((16384, 32768, 65536))
                options.update(
                    rdmaStagingChunkBytes=unit, rdmaStagingBufferBytes=unit * pick((1, 2, 4))
                )
            if mode == "tlp":
                options.update(
                    pcieTopology=pick(("root", "switch")),
                    pcieGeneration=pick((4, 5)),
                    pcieLanes=pick((8, 16)),
                    pcieTags=pick((16, 32, 64)),
                    pcieMrrs=pick((256, 512, 1024)),
                )
            else:
                options.update(
                    rdmaPcieReadGbps=pick((192, 384)),
                    rdmaPcieWriteGbps=pick((205, 410)),
                    rdmaHostReadGbps=pick((250, 500)),
                    rdmaHostWriteGbps=pick((280, 560)),
                    rdmaD2hGbps=pick((144, 300)),
                    rdmaH2dGbps=pick((165, 330)),
                )
            yield f"ring-rdma-{memory}", options


def packet_phases(flags):
    """Reference plan for equal shards, independent of the predicted stages."""
    n, g = flags["numNodes"], flags["gpusPerNode"]
    op = flags["collective"]
    shard = flags["dataSize"] // (n * g)
    local = {
        k: flags[k]
        for k in (
            "protocolModel",
            "fabricType",
            "bandwidth",
            "latency",
            "numLanes",
            "linksPerGpu",
            "startupDelay",
            "forceProtocol",
        )
    }
    local.update(
        numGpus=g,
        topology=flags["intraNodeTopology"],
        algorithm="fullmesh",
        dataSize=flags["dataSize"] if op == "allreduce" else shard * g,
    )
    yield "local", dict(local, collective="reducescatter" if op == "allreduce" else op)
    for _ in range(2 if op == "allreduce" else 1):
        yield (
            MESH,
            dict(
                switches=n,
                ranksPerSwitch=g,
                operation=flags["pcieHierarchy"],
                pattern="alltoall" if op == "alltoall" else "aligned",
                bytes=shard * g if op == "allgather" else shard,
                generation=flags["pcieGeneration"],
                accessLanes=flags["pcieLanes"],
                trunkLanes=flags["pcieTrunkLanes"],
                switchNs=flags["pcieSwitchLatencyNs"],
                mps=flags["pcieMps"],
                mrrs=flags["pcieMrrs"],
            ),
        )
    if op == "allreduce":
        yield "local", dict(local, collective="allgather")


def predict(domain, flags):
    if domain == INTEGRATED:
        options = dict(flags, **local_preset(flags["startupDelay"]))
        inputs = flags.copy()
        direction = inputs.pop("pcieHierarchy")
        trunk = inputs.pop("pcieTrunkLanes")
        result = pcie_hierarchy(Scenario.pcie_collective(**inputs), direction, trunk_lanes=trunk)
        counts = defaultdict(int)
        for tag, phase in packet_phases(options):
            if tag == MESH:
                for key, value in predict(tag, phase)[1].items():
                    counts[key] += value
        return result.total_ns, dict(counts)
    if domain == COMPOSED:
        options = flags.copy()
        direction = options.pop("pcieHierarchy")
        lanes = options.pop("pcieTrunkLanes")
        result = pcie_hierarchy(Scenario(**options), direction, trunk_lanes=lanes)
        return result.total_ns, {}
    if domain == MESH:
        c = Scenario(
            numNodes=flags["switches"],
            gpusPerNode=flags["ranksPerSwitch"],
            numGpus=flags["ranksPerSwitch"],
            pcieSwitchLatencyNs=flags["switchNs"],
            pcieGeneration=flags["generation"],
            pcieLanes=flags["accessLanes"],
            pcieMps=flags["mps"],
            pcieMrrs=flags["mrrs"],
        )
        result = pcie_exchange(
            c,
            flags["operation"],
            flags["bytes"],
            pattern=flags["pattern"],
            trunk_lanes=flags["trunkLanes"],
        )
        return result.duration_ns, dict(
            rounds=result.rounds,
            readRequests=result.read_requests,
            completionTlps=result.completion_tlps,
            writeTlps=result.write_tlps,
            tlpHops=result.tlp_hops,
        )
    if domain != CHAIN:
        result = Surrogate(**flags).estimate()
        return result.total_ns, {}
    # The example copies from one device to another via the NIC. Read
    # completions traverse two switches, posted writes traverse one.
    c = Scenario(pcieSwitchLatencyNs=flags["switchNs"], pcieGeneration=flags.get("generation", 4))
    nic = flags.get("nicLanes", 16)
    read = pcie_transfer(
        c,
        "read",
        flags["bytes"],
        link_lanes=(nic, flags.get("trunkLanes", 16), flags.get("gpu0Lanes", 16)),
    )
    write = pcie_transfer(c, "write", flags["bytes"], link_lanes=(nic, flags.get("gpu1Lanes", 16)))
    return read.duration_ns + write.duration_ns, dict(
        readRequests=read.read_requests,
        completionTlps=read.completion_tlps,
        writeTlps=write.write_tlps,
        tlpHops=3 * (read.read_requests + read.completion_tlps) + 2 * write.write_tlps,
    )


def _record_time(row, prediction, ref):
    if ref <= 0 or (prediction is not None and prediction <= 0):
        raise ValueError(f"Invalid duration, ns-3={ref}, predicted={prediction}")
    row["ns3_ns"] = ref
    if prediction is not None:
        row.update(
            error_pct=100 * (prediction - ref) / ref,
            abs_error_pct=100 * abs(prediction - ref) / ref,
        )


def run_case(case, sim, chain, timeout, mesh=None, *, predictor=predict):
    domain, flags = case
    row = dict(domain=domain, flags=json.dumps(flags, sort_keys=True), status="failed")
    binary = {CHAIN: chain, MESH: mesh}.get(domain, sim)
    args = [str(binary)] + [f"--{k}={v}" for k, v in flags.items()]
    try:
        start = time.perf_counter_ns()
        prediction, counts = predictor(domain, flags)
        if prediction is not None:  # Calibration anchors are measurements only.
            row["prediction_wall_ns"] = time.perf_counter_ns() - start
            row["prediction_ns"] = prediction
        if domain == COMPOSED:
            # Explicit barriers make these durations additive. Independent
            # local groups run in parallel, so only one group is timed.
            phases = [run_case(p, sim, chain, timeout, mesh) for p in packet_phases(flags)]
            row["components"] = json.dumps(phases, sort_keys=True)
            if any(p["status"] != "complete" for p in phases):
                raise ValueError("An incomplete phase invalidates the entire composition")
            row["ns3_wall_ns"] = sum(p["ns3_wall_ns"] for p in phases)
            _record_time(row, prediction, sum(p["ns3_ns"] for p in phases))
            row["status"] = "complete"
            return row
        start = time.perf_counter_ns()
        proc = subprocess.run(
            args,
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        row["ns3_wall_ns"] = time.perf_counter_ns() - start
        fields = dict(re.findall(r"^([A-Za-z0-9_]+)=(.*)$", proc.stdout, re.MULTILINE))
        for key in (
            "switchDroppedPackets",
            "switchVoqDrops",
            "retransmittedPackets",
            "endpointTxPackets",
            "selectedAlgorithm",
            "selectedProtocol",
            *counts,
        ):
            if key in fields:
                row[key] = fields[key]
        if proc.returncode or fields.get("status") != "complete":
            raise ValueError(
                f"exit={proc.returncode}, status={fields.get('status')}, "
                f"{proc.stdout[:320]} ... {proc.stdout[-120:]}"
            )
        ref = int(fields["completedNs" if domain in (MESH, CHAIN) else "simTimeNs"])
        _record_time(row, prediction, ref)
        if domain == INTEGRATED:
            row.update(local_ns=int(fields["localNs"]), pcie_ns=int(fields["pcieNs"]))
            if min(row["local_ns"], row["pcie_ns"], int(fields["endpointTxPackets"])) <= 0:
                raise ValueError("Expected positive local and PCIe durations and GPU traffic")
            if row["local_ns"] + row["pcie_ns"] != ref:
                raise ValueError("The GPU and PCIe phase durations must sum to simTimeNs")
        for key, expected in counts.items():
            if int(fields[key]) != expected:
                raise ValueError(f"{key} mismatch. ns-3={fields[key]}, surrogate={expected}")
        if any(
            int(row.get(name, 0))
            for name in ("switchDroppedPackets", "switchVoqDrops", "retransmittedPackets")
        ):
            raise ValueError("Packet loss or retransmission outside the validation envelope")
        row["status"] = "complete"
    except (
        ArithmeticError,
        KeyError,
        ValueError,
        TypeError,
        OSError,
        subprocess.TimeoutExpired,
    ) as exc:
        row["failure"] = str(exc)
    return row


def summarize(rows, mean_limit, tail_limit):
    # Include every reference with a valid duration, even if a separate
    # invariant (TLP count, drops, etc.) failed. Any failure fails the run.
    errors = sorted(row["abs_error_pct"] for row in rows if "abs_error_pct" in row)
    failures = sum(row["status"] != "complete" for row in rows)
    stats = dict(attempted=len(rows), measured=len(errors), failures=failures, passed=False)
    if errors:
        mean = statistics.mean(errors)
        p95 = errors[math.ceil(0.95 * len(errors)) - 1]
        # Compare like with like before taking the median. The ratio of
        # medians need not represent a typical pair on a mixed workload.
        speedups = [
            r["ns3_wall_ns"] / r["prediction_wall_ns"]
            for r in rows
            if "abs_error_pct" in r and r["prediction_wall_ns"] > 0
        ]
        stats.update(
            mape_pct=mean,
            p95_pct=p95,
            max_pct=errors[-1],
            p99_pct=errors[math.ceil(0.99 * len(errors)) - 1],
            above_10_percent_count=sum(e > 10 for e in errors),
            median_pair_speedup=statistics.median(speedups) if speedups else None,
            median_prediction_wall_us=statistics.median(
                r["prediction_wall_ns"] for r in rows if "abs_error_pct" in r
            )
            / 1000,
            median_ns3_wall_ms=statistics.median(
                r["ns3_wall_ns"] for r in rows if "abs_error_pct" in r
            )
            / 1e6,
            passed=not failures
            and len(errors) == len(rows)
            and mean <= mean_limit
            and p95 <= tail_limit,
        )
    return stats


def write_points(path, rows):
    with path.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(
            target, fieldnames=list(dict.fromkeys(k for row in rows for k in row))
        )
        writer.writeheader()
        writer.writerows(rows)


def executable(override, folder, suffix):
    if override:
        path = Path(override).resolve()
        if path.is_file():
            return path
    else:
        matches = sorted((ROOT / folder).glob(f"ns*-{suffix}"))
        if len(matches) == 1:
            return matches[0]
    raise SystemExit(
        f"Expected one release binary for {suffix}. Build it first or pass its path explicitly."
    )


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def revision():
    try:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
        return head + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--suite",
        choices=(
            "standard",
            COMPOSED,
            INTEGRATED,
            "fixed",
            "fixed-pcie",
            "fixed-collective",
            "pcie-pressure",
            "staging-pressure",
            "rdma-ring",
        ),
        default="standard",
        help="Use fixed or randomized inputs. pcie-hierarchy and fixed-pcie sum packet phases",
    )
    parser.add_argument("--seed", type=int, help="Randomized suites only (default 734619)")
    parser.add_argument(
        "--exclude-seeds",
        type=int,
        nargs="+",
        help="Exclude standard draws from these seeds with the same sample count and delays",
    )
    parser.add_argument(
        "--chain-delays-ns",
        type=int,
        nargs=len(CHAIN_DELAYS_NS),
        metavar="NS",
        help="Four distinct PCIe chain switch delays in the standard suite (default 10 20 85 230)",
    )
    parser.add_argument("--samples", type=int, help="Random samples per stratum (default 8)")
    parser.add_argument(
        "--sizes", type=int, nargs="+", help="Input byte counts for the fixed sweeps"
    )
    parser.add_argument(
        "--jobs", type=int, default=1, help="Use one worker for wall-time measurements"
    )
    parser.add_argument(
        "--timeout", type=float, default=120, help="Timeout per simulation in seconds"
    )
    parser.add_argument(
        "--mean-limit", type=float, default=5, help="Maximum MAPE in percent per domain"
    )
    parser.add_argument(
        "--tail-limit", type=float, default=10, help="Maximum P95 APE in percent per domain"
    )
    parser.add_argument("--sim", help="Path to gpu-cluster-sim or the integrated pcie-collective")
    parser.add_argument("--chain", help="Path to custom-pcie-topology")
    parser.add_argument("--mesh", help="Path to pcie-exchange")
    opts = parser.parse_args(argv)
    if opts.exclude_seeds and opts.suite != "standard":
        parser.error("--exclude-seeds requires the standard suite")
    if opts.chain_delays_ns is not None:
        if opts.suite != "standard":
            parser.error("--chain-delays-ns requires the standard suite")
        if len(set(opts.chain_delays_ns)) != len(CHAIN_DELAYS_NS) or not all(
            0 <= d <= 1_000_000_000 for d in opts.chain_delays_ns
        ):
            parser.error("Use four distinct PCIe switch delays between 0 and 1000000000 ns")
    integrated = opts.suite in (INTEGRATED, "fixed-collective")
    if opts.suite in ("fixed", "fixed-pcie", "fixed-collective"):
        if opts.samples is not None or opts.seed is not None:
            parser.error("Fixed sweeps use --sizes instead of --samples and --seed")
        opts.sizes = opts.sizes or FIXED_SIZES
        if len(set(opts.sizes)) != len(opts.sizes) or any(s <= 0 or s % 32 for s in opts.sizes):
            parser.error(
                "Use distinct positive multiples of 32 bytes for equal shards at all ranks"
            )
        if opts.suite != "fixed" and max(opts.sizes) > 128 << 20:
            parser.error("The two-group PCIe AllGather supports up to 128 MiB per rank")
        opts.samples = len(opts.sizes)
    else:
        if opts.sizes is not None:
            parser.error("--sizes requires a fixed sweep")
        if opts.samples is None:
            opts.samples = 8
        if opts.seed is None:
            opts.seed = 734619
    if min(opts.samples, opts.jobs, opts.timeout) <= 0 or not math.isfinite(opts.timeout):
        parser.error("samples, jobs and timeout must be finite and positive")
    if not all(math.isfinite(k) and k >= 0 for k in (opts.mean_limit, opts.tail_limit)):
        parser.error("Error limits must be finite and nonnegative")
    if integrated:
        sim = executable(opts.sim, "build/src/gpu-cluster/examples", INTEGRATED)
    elif opts.suite == "pcie-pressure":
        sim = None
    else:
        sim = executable(opts.sim, "build/scratch", "gpu-cluster-sim")
    chain = (
        executable(opts.chain, "build/src/gpu-cluster/examples", "custom-pcie-topology")
        if opts.suite == "standard"
        else None
    )
    mesh = (
        None
        if integrated or opts.suite in ("fixed", "staging-pressure", "rdma-ring")
        else executable(opts.mesh, "build/src/gpu-cluster/examples", "pcie-exchange")
    )
    meta = dict(
        revision=revision(),
        suite=opts.suite,
        seed=opts.seed,
        samples=opts.samples,
        jobs=opts.jobs,
        timeout_s=opts.timeout,
        python=sys.version,
        sim_sha256=digest(sim) if sim else None,
        chain_sha256=digest(chain) if chain else None,
        mesh_sha256=digest(mesh) if mesh else None,
        script_sha256=digest(Path(__file__)),
        mean_limit_pct=opts.mean_limit,
        p95_limit_pct=opts.tail_limit,
    )
    opts.output_dir.mkdir(parents=True, exist_ok=True)
    if opts.suite == "standard":
        if opts.chain_delays_ns is not None:
            meta["chain_delays_ns"] = opts.chain_delays_ns
        if opts.exclude_seeds:
            meta["exclude_seeds"] = opts.exclude_seeds
        delays = opts.chain_delays_ns or CHAIN_DELAYS_NS
        cases_iter = cases(
            opts.seed, opts.samples, exclude_seeds=opts.exclude_seeds, chain_delays_ns=delays
        )
    elif opts.sizes is not None:
        meta["sizes"] = opts.sizes
        cases_iter = fixed_cases(opts.sizes, pcie=opts.suite != "fixed")
    else:
        factory = {
            COMPOSED: composed_cases,
            INTEGRATED: composed_cases,
            "pcie-pressure": pressure_cases,
            "staging-pressure": staging_cases,
            "rdma-ring": rdma_ring_cases,
        }
        cases_iter = factory[opts.suite](opts.seed, opts.samples)
    matrix = list(integrated_cases(cases_iter) if integrated else cases_iter)
    if opts.exclude_seeds:
        original = cases(opts.seed, opts.samples, chain_delays_ns=delays)
        meta["redrawn_inputs"] = sum(a != b for a, b in zip(matrix, original, strict=True))
    rows = []
    groups = defaultdict(list)
    print(f"Running {len(matrix)} paired simulations with {opts.jobs} worker(s)", flush=True)
    with ThreadPoolExecutor(max_workers=opts.jobs) as pool:
        for i, row in enumerate(
            pool.map(lambda case: run_case(case, sim, chain, opts.timeout, mesh), matrix), 1
        ):
            rows.append(row)
            groups[row["domain"]].append(row)
            if row["status"] != "complete":
                print("FAILED", row["domain"], row["flags"], row["failure"], flush=True)
            if i % 100 == 0:
                print(f"{i}/{len(matrix)} paired", flush=True)

    write_points(opts.output_dir / "points.csv", rows)
    stats = {
        k: summarize(v, opts.mean_limit, opts.tail_limit)
        for k, v in {**groups, "overall": rows}.items()
    }
    passed = all(s["passed"] for s in stats.values())
    paths = defaultdict(list)
    routes = defaultdict(list)
    for row in groups.get("hierarchical-rdma", []):
        flags = json.loads(row["flags"])
        path = flags["rdmaDataPath"]
        paths[path].append(row)
        routes[flags["interNodeTopology"], path].append(row)
    summary = dict(
        meta,
        stats=stats,
        hierarchical_rdma_paths={
            k: summarize(v, opts.mean_limit, opts.tail_limit) for k, v in paths.items()
        },
        hierarchical_rdma_routes={
            f"{topology}/{path}": summarize(v, opts.mean_limit, opts.tail_limit)
            for (topology, path), v in routes.items()
        },
        passed=passed,
    )
    (opts.output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"{'Domain':<21}   Cases   Failed     MAPE%     P95%     Max%   Pass")
    for name, group in stats.items():
        print(
            f"{name:<21} {group['attempted']:7} {group['failures']:8} "
            f"{group.get('mape_pct', math.nan):9.3f} {group.get('p95_pct', math.nan):8.3f} "
            f"{group.get('max_pct', math.nan):8.3f}   {group['passed']}"
        )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
