# SPDX-License-Identifier: GPL-2.0-only
"""Fast, parameter-matched ns-3 checks for the schedule-based surrogate."""

import sys

import pytest
from test_ibgda import ROOT, pytestmark, run  # noqa: F401

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples" / "gpu-cluster"))

import calibrate_striped_pcie as stripes  # noqa: E402
import validate_surrogate as validation  # noqa: E402

from surrogate import Scenario, Surrogate, pcie_hierarchy  # noqa: E402

SCALEUP = dict(topology="switched", numGpus=8, linksPerGpu=4, startupDelay=1)
SCALEOUT = dict(numNodes=4, gpusPerNode=1, interNodeLatency=1000, interNodeBandwidth=200)
HIER = dict(
    algorithm="hierarchical",
    numNodes=2,
    gpusPerNode=4,
    interNodeTopology="host",
    interNodeLatency=950,
)
RDMA = dict(
    numNodes=2,
    gpusPerNode=1,
    collective="rdma",
    algorithm="p2p",
    interNodeTopology="tor",
    interNodeLatency=1000,
    rdmaSubmission="detailed",
    pcieModel="tlp",
)


def compare(flags, limit=0.05):
    expected = Surrogate(**flags).estimate()
    fields = run(*(f"--{k}={v}" for k, v in flags.items()))
    assert int(fields["switchDroppedPackets"]) == int(fields["retransmittedPackets"]) == 0
    ns = int(fields["simTimeNs"])
    assert ns > 0
    assert all(0 <= s.startup_ns <= s.duration_ns for s in expected.stages)
    assert abs(expected.total_ns / ns - 1) <= limit, (flags, expected, ns)


@pytest.mark.parametrize(
    "hosts,gpus,lanes,bulk,size,rate,delay,network,flight,fabric",
    [
        (4, 4, 4, 1048576, 144204963, 225, 135, 800, 3500, "RoCE"),
        (5, 2, 8, 65536, 4980740, 400, 360, 800, 3500, "RoCE"),
        (6, 2, 12, 32768, 9718086, 100, 510, 400, 3500, "ETH"),
        (4, 4, 12, 65536, 15379600, 160, 510, 1600, 950, "ETH"),
        (8, 4, 3, 8192, 2426359, 160, 135, 400, 250, "RoCE"),
    ],
)
def test_private_proxy_waves(hosts, gpus, lanes, bulk, size, rate, delay, network, flight, fabric):
    compare(
        dict(
            algorithm="hierarchical",
            collective="alltoall",
            numNodes=hosts,
            gpusPerNode=gpus,
            numLanes=lanes,
            bulkChunkSize=bulk,
            dataSize=size,
            bandwidth=rate,
            latency=delay,
            interNodeBandwidth=network,
            interNodeLatency=flight,
            interNodeFabricType=fabric,
            intraNodeAlgorithm="fullmesh",
            intraNodeTopology="fullmesh",
            interNodeTopology="fullmesh",
            startupDelay=1,
            interNodeStartup=1,
            switchVoqDepth=65536,
        ),
        limit=0.01,
    )


@pytest.mark.parametrize(
    "topology,ranks,lanes,size,bulk,rate,latency,delay,element,compute",
    [
        ("fullmesh", 8, 4, 9455199, 131072, 225, 510, 100, 1, 0),
        ("fullmesh", 2, 8, 655237, 16384, 225, 135, 100, 4, 0),
        ("ring", 8, 4, 8 * 10 * 131072, 131072, 225, 135, 200, 1, 0),
        ("ring", 4, 4, 4194313, 131072, 400, 360, 200, 2, 0),
        ("switched", 4, 2, 1572618, 65536, 160, 510, 200, 4, 0),
        ("switched", 16, 1, 774668, 16384, 800, 135, 200, 4, 200),
    ],
)
def test_slice_lane_reuse(
    topology, ranks, lanes, size, bulk, rate, latency, delay, element, compute
):
    compare(
        dict(
            topology=topology,
            numGpus=ranks,
            algorithm="ring",
            collective="allreduce",
            ringProgress="slice",
            forceProtocol=3,
            startupDelay=1,
            linksPerGpu=lanes if topology == "switched" else 1,
            numLanes=1 if topology == "switched" else lanes,
            dataSize=size,
            bulkChunkSize=bulk,
            bandwidth=rate,
            latency=latency,
            switchCutThroughDelay=delay,
            switchVoqDepth=65536,
            ringElementBytes=element,
            perStepSwOverhead=compute,
        ),
        limit=0.01,
    )


@pytest.mark.parametrize(
    "flags",
    [
        dict(SCALEUP, algorithm="ring", dataSize=4096),
        dict(
            SCALEUP,
            topology="ring",
            algorithm="tree",
            numLanes=4,
            numGpus=4,
            bandwidth=800,
            latency=510,
            bulkChunkSize=1048576,
            dataSize=3130527,
        ),
        dict(SCALEUP, topology="ring", algorithm="fullmesh", numLanes=2, dataSize=8 << 20),
        dict(
            SCALEUP,
            topology="ring",
            ringProgress="slice",
            forceProtocol=3,
            bulkChunkSize=131072,
            numLanes=2,
            latency=360,
            bandwidth=160,
            dataSize=4925275,
        ),
        dict(SCALEOUT, interNodeTopology="ring", collective="fanout", dataSize=1048576),
        dict(
            SCALEOUT,
            interNodeTopology="ring",
            collective="allgather",
            algorithm="hierarchical",
            dataSize=1048576,
            numNodes=8,
        ),
        dict(
            HIER,
            numNodes=16,
            gpusPerNode=8,
            interNodeTopology="leafspine",
            interNodeSpines=4,
            dataSize=1 << 26,
            linksPerGpu=4,
        ),
        dict(
            HIER,
            numNodes=8,
            gpusPerNode=8,
            interNodeTopology="rail",
            collective="alltoall",
            dataSize=1 << 20,
            linksPerGpu=4,
        ),
        dict(
            RDMA,
            rdmaOperation="send",
            rdmaReceivePostNs=15,
            rdmaReceivePostDelayNs=20,
            pcieNonPostedDataCredits=0,
            dataSize=1024,
        ),
        dict(SCALEUP, algorithm="tree", dataSize=98304),
        dict(
            SCALEUP,
            topology="switched",
            numGpus=2,
            algorithm="tree",
            linksPerGpu=24,
            bandwidth=400,
            latency=360,
            switchCutThroughDelay=100,
            dataSize=11137380,
        ),
        dict(
            SCALEUP,
            topology="switched",
            numGpus=2,
            algorithm="tree",
            linksPerGpu=18,
            forceProtocol=2,
            bandwidth=200,
            latency=200,
            dataSize=8056865,
        ),
        dict(
            HIER,
            collective="allgather",
            interNodeTopology="tor",
            interNodeLatency=250,
            interNodeBandwidth=800,
            rdmaSubmission="detailed",
            pcieModel="tlp",
            pcieGeneration=5,
            pcieTopology="root",
            rdmaInitiator="cpu",
            dataSize=1810864,
        ),
        dict(SCALEUP, algorithm="tree", forceProtocol=3, treeMaxChannels=8, dataSize=32 << 20),
        dict(SCALEUP, algorithm="ring", ringProgress="slice", forceProtocol=3, dataSize=24 << 20),
        dict(SCALEUP, algorithm="sharp", dataSize=32 << 20),
        dict(SCALEUP, algorithm="nvls", dataSize=32 << 20),
        dict(SCALEUP, collective="allgather", algorithm="nvls", dataSize=16 << 20),
        dict(SCALEUP, algorithm="fullmesh", topology="fullmesh", numLanes=4, dataSize=16 << 20),
        dict(SCALEUP, collective="broadcast", rootRank=3, dataSize=32 << 20),
        dict(SCALEUP, collective="reduce", rootRank=5, dataSize=64 << 20),
        dict(SCALEUP, collective="alltoall", p2pChannelsPerPeer=2, dataSize=262144),
        dict(SCALEUP, collective="alltoall", p2pChannelsPerPeer=2, dataSize=262152),
        dict(
            SCALEUP,
            collective="alltoall",
            protocolModel="ns3::McclProtocolModel",
            fabricType="MetaXLink",
            mcclOptimizationA2A=0,
            dataSize=8388608,
        ),
        dict(
            SCALEUP,
            collective="alltoall",
            protocolModel="ns3::McclProtocolModel",
            fabricType="MetaXLink",
            mcclOptimizationA2A=1,
            mcclAllToAllDispatch="grouped_p2p",
            dataSize=8388608,
        ),
        dict(SCALEOUT, interNodeTopology="tor", collective="incast", dataSize=32768),
        dict(
            SCALEOUT,
            interNodeTopology="host",
            collective="fanout",
            interNodeFabricType="ETH",
            voqDropThreshold=0,
            dataSize=129311,
        ),
        dict(SCALEOUT, interNodeTopology="leafspine", collective="p2p", dataSize=524288),
        dict(SCALEOUT, interNodeTopology="ring", dataSize=16777216),
        dict(
            SCALEOUT,
            gpusPerNode=4,
            algorithm="ncclring",
            ringChannels=4,
            interNodeTopology="rail",
            dataSize=64 << 20,
        ),
        dict(HIER, collective="allgather", intraNodeAlgorithm="ring", dataSize=3 << 20),
        dict(HIER, collective="reducescatter", intraNodeTopology="fullmesh", dataSize=16 << 20),
        dict(
            HIER,
            collective="allreduce",
            interNodeTopology="leafspine",
            interNodeSpines=2,
            dataSize=16 << 20,
        ),
        dict(HIER, collective="alltoall", numNodes=4, gpusPerNode=8, dataSize=8 << 20),
        # Slow local proxy, several switch egress lanes, fast private remote links.
        dict(
            HIER,
            collective="alltoall",
            interNodeTopology="fullmesh",
            gpusPerNode=8,
            interNodeBandwidth=800,
            bandwidth=160,
            linksPerGpu=8,
            bulkChunkSize=131072,
            dataSize=16 << 20,
        ),
        dict(HIER, collective="alltoall", interNodeTopology="rail", numNodes=4, dataSize=16 << 20),
        dict(
            HIER,
            collective="allreduce",
            rdmaSubmission="detailed",
            pcieModel="tlp",
            rdmaDataPath="gpudirect",
            dataSize=1 << 20,
        ),
        dict(
            HIER,
            collective="alltoall",
            rdmaSubmission="detailed",
            pcieModel="tlp",
            rdmaDataPath="host",
            dataSize=524288,
        ),
        # A short tail after each 64 KiB chunk. Reads that wait for
        # previous H2D copies leave room for other ports' writes.
        dict(
            HIER,
            collective="alltoall",
            gpusPerNode=8,
            interNodeTopology="tor",
            interNodeLatency=250,
            interNodeBandwidth=200,
            startupDelay=1,
            interNodeStartup=1,
            rdmaSubmission="detailed",
            rdmaInitiator="cpu",
            rdmaDataPath="staged",
            pcieModel="tlp",
            dataSize=16 * (72 << 10),
        ),
        # The shared trunk drains synchronized refills from all four NICs.
        dict(
            HIER,
            collective="allgather",
            interNodeBandwidth=200,
            startupDelay=1,
            interNodeStartup=1,
            rdmaSubmission="detailed",
            rdmaInitiator="gpu",
            rdmaDataPath="staged",
            pcieModel="tlp",
            pcieGeneration=5,
            dataSize=1 << 20,
        ),
        dict(
            HIER,
            collective="allreduce",
            gpusPerNode=2,
            interNodeLatency=10000,
            rdmaSubmission="detailed",
            pcieModel="tlp",
            rdmaDataPath="staged",
            dataSize=4 * 123132,
            rdmaInitiator="cpu",
        ),
        dict(
            HIER,
            collective="reducescatter",
            numNodes=4,
            gpusPerNode=2,
            interNodeLatency=10000,
            interNodeBandwidth=800,
            rdmaSubmission="detailed",
            pcieTopology="root",
            pcieModel="tlp",
            rdmaDataPath="staged",
            pcieGeneration=5,
            rdmaInitiator="cpu",
            dataSize=8 * 96482,
            startupDelay=1,
        ),
        dict(
            RDMA,
            pcieModel="bandwidth",
            rdmaPcieReadGbps=130,
            rdmaPcieWriteGbps=150,
            rdmaDoorbellBatch=4,
            rdmaGpuWqeBuildNs=75,
            dataSize=1 << 20,
        ),
        dict(RDMA, rdmaSubmission="ibgda", dataSize=100031),
        dict(
            RDMA,
            rdmaInitiator="cpu",
            rdmaDataPath="host",
            pcieGeneration=3,
            pcieLanes=8,
            pcieTags=4,
            rdmaLocalAddress=4095,
            rdmaRemoteAddress=7,
            dataSize=9001,
        ),
        dict(RDMA, rdmaDataPath="staged", dataSize=100000, rdmaStagingBufferBytes=131072),
    ],
)
def test_against_packet_time(flags):
    compare(flags)


@pytest.mark.parametrize(
    "topology,ranks,channels,lanes,rate,size",
    [
        ("fullmesh", 4, 4, 2, 400, 5 << 20),
        ("ring", 8, 4, 4, 400, 17 << 20),
        ("switched", 8, 2, 8, 160, 22 << 20),
        ("switched", 16, 16, 8, 225, 1 << 18),
    ],
)
def test_local_ring_channels_share_the_spray_cursor(topology, ranks, channels, lanes, rate, size):
    flags = dict(
        algorithm="ncclring",
        topology=topology,
        numGpus=ranks,
        ringChannels=channels,
        linksPerGpu=lanes,
        numLanes=lanes,
        bandwidth=rate,
        latency=135,
        dataSize=size,
        bulkChunkSize=1 << 17,
        startupDelay=1,
    )
    compare(flags, limit=0.01)


@pytest.mark.parametrize(
    "layout",
    [
        dict(
            numNodes=3,
            gpusPerNode=2,
            algorithm="ring",
            interNodeTopology="leafspine",
            interNodeSpines=2,
            bandwidth=225,
            dataSize=32 << 20,
        ),
        dict(
            numNodes=4,
            gpusPerNode=4,
            algorithm="ncclring",
            interNodeTopology="fullmesh",
            intraNodeTopology="fullmesh",
            numLanes=2,
            bandwidth=160,
            dataSize=18 << 20,
        ),
    ],
)
def test_ring_with_slow_local_links(layout):
    flags = dict(
        layout,
        interNodeBandwidth=400,
        interNodeLatency=950,
        latency=135,
        linksPerGpu=1,
        bulkChunkSize=1 << 17,
        startupDelay=1,
    )
    compare(flags, limit=0.01)


@pytest.mark.parametrize(
    "topology,nodes,spines",
    [("host", 2, 0), ("host", 3, 0), ("leafspine", 3, 2), ("leafspine", 3, 3)],
)
def test_ring_reversal_overlap(topology, nodes, spines):
    """The two directions use one uplink only for the first and last layouts."""
    flags = dict(
        algorithm="ring",
        numNodes=nodes,
        gpusPerNode=4,
        interNodeTopology=topology,
        interNodeSpines=spines,
        interNodeBandwidth=100,
        interNodeLatency=10000,
        linksPerGpu=24,
        bandwidth=400,
        bulkChunkSize=1 << 20,
        startupDelay=1,
        dataSize=32 << 20,
    )
    compare(flags, limit=0.01)


@pytest.mark.parametrize("topology", ["leafspine", "rail", "fullmesh"])
@pytest.mark.parametrize("path", ["gpudirect", "host", "staged"])
@pytest.mark.parametrize("op", ["allgather", "alltoall"])
def test_hierarchical_rdma_routes(topology, path, op):
    """Matching ordinals, forwarding through local GPUs and concurrent spines."""
    flags = dict(
        HIER,
        numNodes=3,
        linksPerGpu=4,
        collective=op,
        dataSize=12 * (32 << 10),
        startupDelay=1,
        interNodeTopology=topology,
        interNodeBandwidth=200,
        interNodeStartup=1,
        rdmaSubmission="detailed",
        rdmaDataPath=path,
        pcieModel="tlp",
    )
    if topology == "leafspine":
        flags["interNodeSpines"] = 2
    compare(flags, limit=0.10)


@pytest.mark.parametrize("credits", [16, 32, 64])
def test_cpu_staging_during_a_shared_write_burst(credits):
    flags = dict(
        HIER,
        numNodes=4,
        collective="alltoall",
        dataSize=16 * (8 << 10),
        interNodeTopology="tor",
        interNodeBandwidth=200,
        rdmaSubmission="detailed",
        rdmaDataPath="staged",
        rdmaInitiator="cpu",
        rdmaStagingBufferBytes=1 << 20,
        pcieModel="tlp",
        pciePostedHeaderCredits=credits,
        pciePostedDataCredits=credits * 16,
        startupDelay=1,
        startupLL=1,
        startupLL128=1,
        startupSIMPLE=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.10)


def test_interleaved_trunk_and_receiver_overlap():
    # Four local ordinals share each trunk. Three interleaved input
    # streams fit on each receiver, apart from their coinciding tails.
    flags = dict(
        HIER,
        numNodes=4,
        collective="reducescatter",
        dataSize=512 << 10,
        interNodeLatency=250,
        interNodeBandwidth=100,
        rdmaSubmission="detailed",
        rdmaDataPath="staged",
        rdmaInitiator="cpu",
        pcieModel="tlp",
        pcieTopology="root",
        pcieGeneration=5,
        startupDelay=1,
        startupLL=1,
        startupLL128=1,
        startupSIMPLE=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.01)


def test_gpu_staged_reads_and_copies_share_downstream():
    flags = dict(
        HIER,
        numNodes=3,
        collective="alltoall",
        dataSize=12 * (20 << 10),
        interNodeTopology="rail",
        interNodeBandwidth=800,
        rdmaSubmission="detailed",
        rdmaDataPath="staged",
        rdmaInitiator="gpu",
        rdmaStagingBufferBytes=1 << 20,
        pcieModel="tlp",
        startupDelay=1,
        startupLL=1,
        startupLL128=1,
        startupSIMPLE=1,
        interNodeStartup=1,
    )
    compare(flags)


@pytest.mark.parametrize(
    "nodes,gpus,op,fabric,latency,bandwidth,shard",
    [
        (4, 4, "allgather", "host", 950, 400, 32 << 10),
        (3, 4, "alltoall", "host", 250, 800, 64 << 10),
        (3, 2, "alltoall", "tor", 950, 800, 128 << 10),
        (2, 2, "alltoall", "tor", 250, 800, 64 << 10),
    ],
)
def test_gpudirect_reverse_writes(nodes, gpus, op, fabric, latency, bandwidth, shard):
    """Exercise shared trunks, independent ports and the first in-flight read window."""
    compare(
        dict(
            HIER,
            numNodes=nodes,
            gpusPerNode=gpus,
            collective=op,
            dataSize=nodes * gpus * shard,
            interNodeTopology=fabric,
            interNodeLatency=latency,
            interNodeBandwidth=bandwidth,
            startupDelay=1,
            interNodeStartup=1,
            linksPerGpu=4,
            rdmaDataPath="gpudirect",
            rdmaInitiator="cpu",
            rdmaSubmission="detailed",
            pcieModel="tlp",
        )
    )


@pytest.mark.parametrize(
    "options",
    [
        # Short copies can overlap their flight. Batch completion depends on
        # the copy cadence as well as the WQE producer.
        dict(
            rdmaOperation="write_imm",
            interNodeTopology="fullmesh",
            interNodeLatency=250,
            p2pIterations=4,
            pcieGeneration=3,
            pcieLanes=4,
            pcieMps=128,
            pcieMrrs=1024,
            pcieTags=4,
            dataSize=104,
        ),
        dict(
            rdmaOperation="send_imm",
            interNodeTopology="fullmesh",
            interNodeLatency=250,
            interNodeBandwidth=100,
            p2pIterations=4,
            rdmaDoorbellBatch=4,
            pcieMrrs=256,
            pcieTags=16,
            dataSize=130,
        ),
        # Two slots, repeated refills. A GPU doorbell can be blocked again
        # after the initial D2H burst.
        dict(
            rdmaOperation="send_imm",
            interNodeTopology="host",
            interNodeLatency=950,
            interNodeBandwidth=800,
            p2pIterations=2,
            rdmaDoorbellBatch=4,
            pcieTopology="root",
            pcieGeneration=5,
            pcieLanes=4,
            pcieMps=128,
            pcieMrrs=1024,
            pcieRcb=64,
            pcieTags=16,
            dataSize=745355,
        ),
        # More read requests than posted writes on a shared root port.
        dict(
            rdmaOperation="read",
            interNodeLatency=250,
            interNodeBandwidth=800,
            rdmaInitiator="cpu",
            rdmaStagingChunkBytes=32768,
            pcieLanes=4,
            pcieMps=512,
            pcieMrrs=128,
            pcieTags=16,
            dataSize=631178,
        ),
        dict(
            rdmaOperation="put_signal",
            interNodeTopology="fullmesh",
            interNodeLatency=950,
            p2pIterations=4,
            rdmaStagingChunkBytes=16384,
            pcieTopology="root",
            pcieMrrs=128,
            dataSize=137231,
        ),
    ],
)
def test_staged_native_train(options):
    flags = dict(
        RDMA,
        rdmaDataPath="staged",
        rdmaDmaReadNs=35,
        rdmaDmaWriteNs=45,
        rdmaGpuWqeBuildNs=60,
        rdmaGpuPollNs=40,
        rdmaCpuHandoffNs=350,
        rdmaCpuWqeBuildNs=150,
        rdmaCpuPollNs=90,
        rdmaReadServiceNs=40,
        rdmaAtomicServiceNs=130,
    )
    compare({**flags, **options})


@pytest.mark.parametrize("interval", [1, 100, 225])
def test_switch_queues_wait_for_arbitration(interval):
    compare(
        dict(
            SCALEUP,
            collective="allgather",
            algorithm="fullmesh",
            forceProtocol=3,
            dataSize=8 * 64,
            switchArbInterval=interval,
        ),
        limit=0.005,
    )
    compare(
        dict(
            HIER,
            collective="reducescatter",
            numNodes=3,
            gpusPerNode=4,
            intraNodeTopology="fullmesh",
            interNodeTopology="tor",
            interNodeStartup=1,
            startupDelay=1,
            dataSize=12 * 64,
            switchArbInterval=interval,
        ),
        limit=0.005,
    )


@pytest.mark.parametrize("operation", validation.OPERATIONS)
def test_native_operations(operation):
    compare(
        dict(
            RDMA,
            rdmaOperation=operation,
            rdmaReadServiceNs=200,
            rdmaAtomicServiceNs=125,
            pcieGeneration=5,
            pcieTopology="root",
            dataSize=8192,
        )
    )


@pytest.mark.parametrize("flags", list(validation.profile_options()))
def test_lossless_profile(flags):
    compare(dict(flags, dataSize=141872))


@pytest.mark.parametrize("size", [3, 4096, 65537, 262144])
@pytest.mark.parametrize(
    "generation,widths", [(3, (8, 16, 4, 16)), (4, (16, 16, 16, 16)), (5, (4, 8, 16, 2))]
)
def test_custom_pcie_transaction_counts_and_time(size, generation, widths):
    candidates = list((ROOT / "build/src/gpu-cluster/examples").glob("*-custom-pcie-topology*"))
    if not candidates:
        pytest.skip("Build the custom-pcie-topology example first")
    nic, trunk, gpu0, gpu1 = widths
    flags = dict(
        bytes=size,
        generation=generation,
        switchNs=85,
        nicLanes=nic,
        trunkLanes=trunk,
        gpu0Lanes=gpu0,
        gpu1Lanes=gpu1,
    )
    row = validation.run_case((validation.CHAIN, flags), None, candidates[0], 30)
    assert row["status"] == "complete", row
    assert row["abs_error_pct"] < 5, row


def mesh_result(flags):
    candidates = list((ROOT / "build/src/gpu-cluster/examples").glob("*-pcie-exchange*"))
    if not candidates:
        pytest.skip("Build the pcie-exchange example first")
    row = validation.run_case((validation.MESH, flags), None, None, 60, mesh=candidates[0])
    assert row["status"] == "complete", row
    assert row["abs_error_pct"] < 5, row
    return row["ns3_ns"]


@pytest.mark.parametrize("op", ["write", "read"])
@pytest.mark.parametrize("n,g", [(1, 4), (2, 8), (3, 4), (4, 8)])
def test_pcie_mesh_against_shared_trunks(n, g, op):
    mesh_result(
        dict(
            bytes=4096,
            operation=op,
            pattern="alltoall",
            switches=n,
            ranksPerSwitch=g,
            generation=5,
            switchNs=20,
            accessLanes=8,
            trunkLanes=16,
            mps=256,
            mrrs=512,
        )
    )


@pytest.mark.parametrize("size", [4096, 16384, 65536])
def test_completion_queue_behind_initial_read_burst(size):
    mesh_result(
        dict(
            bytes=size,
            operation="read",
            pattern="aligned",
            switches=2,
            ranksPerSwitch=8,
            generation=5,
            switchNs=40,
            accessLanes=16,
            trunkLanes=32,
            mps=128,
            mrrs=128,
        )
    )


@pytest.mark.parametrize(
    "n,g,delay,size",
    [(3, 7, 100, 3839), (3, 4, 20, 63370), (4, 4, 20, 63370)],
)
def test_mesh_read_window_and_narrow_access_links(n, g, delay, size):
    # The first train stops before filling the tag window. The others
    # recycle tags over both one-way and opposite-pair rotations.
    mesh_result(
        dict(
            bytes=size,
            operation="read",
            pattern="aligned",
            switches=n,
            ranksPerSwitch=g,
            generation=3,
            switchNs=delay,
            accessLanes=4,
            trunkLanes=32,
            mps=256,
            mrrs=256,
        )
    )


@pytest.mark.parametrize(
    "n,g,generation,lanes,delay,size",
    [
        (4, 8, 3, 2, 80, 8031),
        (5, 16, 4, 2, 30, 6753),
        (3, 12, 4, 4, 30, 53635),
    ],
)
def test_ordered_reads_share_the_switch_input(n, g, generation, lanes, delay, size):
    # An earlier read can stall every later ordinal on the same trunk.
    # The second case also has pending control traffic across rotations.
    mesh_result(
        dict(
            bytes=size,
            operation="read",
            pattern="aligned",
            switches=n,
            ranksPerSwitch=g,
            generation=generation,
            switchNs=delay,
            accessLanes=lanes,
            trunkLanes=32,
            mps=512,
            mrrs=256,
        )
    )


def test_credit_updates_during_slow_access_completion():
    # The first CplD takes longer than one flight and credit cycle.
    # The final MRd is short, which changes the next rotation's start.
    mesh_result(
        dict(
            bytes=23694,
            operation="read",
            pattern="aligned",
            switches=5,
            ranksPerSwitch=12,
            generation=3,
            switchNs=20,
            accessLanes=2,
            trunkLanes=32,
            mps=512,
            mrrs=512,
        )
    )


@pytest.mark.parametrize("op", validation.COLLECTIVES)
@pytest.mark.parametrize("transfer", ["write", "read"])
@pytest.mark.parametrize("topology", ["fullmesh", "switched"])
def test_pcie_collective_single_run(op, transfer, topology):
    candidates = list((ROOT / "build/src/gpu-cluster/examples").glob("*-pcie-collective*"))
    if not candidates:
        pytest.skip("Build the pcie-collective example first")
    cases = validation.integrated_cases(validation.fixed_cases([65536], pcie=True))
    flags = next(f for _, f in cases if f["collective"] == op and f["pcieHierarchy"] == transfer)
    flags["intraNodeTopology"] = topology
    row = validation.run_case((validation.INTEGRATED, flags), candidates[0], None, 60)
    assert row["status"] == "complete", row
    n, g = flags["numNodes"], flags["gpusPerNode"]
    passes = 2 if op == "allreduce" else 1
    assert int(row["endpointTxPackets"]) == n * g * (g - 1) * passes
    assert int(row["rounds"]) == (n - 1) * (g if op == "alltoall" else passes)
    assert row["abs_error_pct"] < 5, row


@pytest.mark.parametrize("op", validation.COLLECTIVES)
@pytest.mark.parametrize("transfer", ["write", "read"])
def test_pcie_hierarchy_against_barrier_separated_packet_runs(op, transfer):
    # The local phase and PCIe exchange have separate fabrics, with a
    # barrier in between. Sum their actual packet times independently.
    n, g, shard = 4, 4, 8192
    params = dict(
        numNodes=n,
        gpusPerNode=g,
        algorithm="hierarchical",
        collective=op,
        intraNodeTopology="fullmesh",
        pcieGeneration=5,
        pcieLanes=8,
        startupDelay=1,
        startupLL=1,
        startupLL128=1,
        startupSIMPLE=1,
        dataSize=shard * n * g,
        forceProtocol=3,
    )
    result = pcie_hierarchy(Scenario(**params), transfer)
    locals_ = ("reducescatter", "allgather") if op == "allreduce" else (op,)
    local_bytes = shard * n * g if op == "allreduce" else shard * g
    local = 0
    for phase in locals_:
        f = run(
            f"--collective={phase}",
            "--topology=fullmesh",
            f"--numGpus={g}",
            "--algorithm=fullmesh",
            "--startupDelay=1",
            "--forceProtocol=3",
            f"--dataSize={local_bytes}",
        )
        local += int(f["simTimeNs"])
    per_peer = shard * g if op == "allgather" else shard
    remote = mesh_result(
        dict(
            bytes=per_peer,
            operation=transfer,
            pattern="alltoall" if op == "alltoall" else "aligned",
            switches=n,
            ranksPerSwitch=g,
            generation=5,
            switchNs=20,
            accessLanes=8,
            trunkLanes=16,
            mps=256,
            mrrs=512,
        )
    )
    expected = local + (2 if op == "allreduce" else 1) * remote
    assert abs(result.total_ns / expected - 1) < 0.05, (result, expected)


def test_ordered_stripes_with_notification_barrier():
    matches = list((ROOT / "build/src/gpu-cluster/examples").glob("*-pcie-exchange*"))
    if not matches:
        pytest.skip("Build pcie-exchange first")
    layout = stripes.StripedLayout(switches=2, ranksPerSwitch=4, roundBytes=4096)
    rows = [stripes.measure(matches[0], 30, layout, x) for x in layout.anchors]
    assert all(row["status"] == "complete" and "prediction_ns" not in row for row in rows)
    curve = stripes.StripedWrites(layout, tuple(row["ns3_ns"] for row in rows))
    for size in (1536, 4096 + 3072):
        row = stripes.measure(matches[0], 30, layout, size, curve)
        assert row["status"] == "complete", row
        assert row["abs_error_pct"] < 5


@pytest.mark.parametrize(
    "op,ranks,lanes,bulk,rate,latency,size,iterations",
    [
        ("fanout", 3, 4, 524288, 400, 80, 2621439, 3),
        ("incast", 3, 4, 65536, 160, 135, 330412, 2),
        ("alltoall", 5, 3, 524288, 160, 360, 7864316, 1),
        ("allreduce", 4, 2, 16384, 400, 360, 305689, 1),
        ("allreduce", 4, 1, 16384, 800, 510, 196607, 1),
        ("reducescatter", 16, 3, 524288, 160, 80, 3116, 1),
        ("reducescatter", 5, 12, 16384, 160, 80, 1376, 1),
    ],
)
def test_ring_relay_lane_and_spray_cursor(op, ranks, lanes, bulk, rate, latency, size, iterations):
    flags = dict(
        numGpus=ranks,
        topology="ring",
        numLanes=lanes,
        bandwidth=rate,
        latency=latency,
        collective=op,
        bulkChunkSize=bulk,
        dataSize=size,
        startupDelay=1,
    )
    if iterations > 1:
        flags.update(p2pIterations=iterations, rootRank=2)
    elif op != "alltoall":
        flags["algorithm"] = "fullmesh"
    compare(flags, 0.02)


@pytest.mark.parametrize(
    "layout,pool",
    [
        # AllReduce can launch the next remote phase with only some of
        # its staging slots free. The other slots wait for CQ entries.
        *[
            (
                dict(
                    numNodes=4,
                    interNodeTopology="tor",
                    interNodeLatency=15000,
                    interNodeBandwidth=400,
                    collective="allreduce",
                    dataSize=409840,
                    pcieTopology="root",
                    rdmaInitiator="cpu",
                ),
                kib,
            )
            for kib in (128, 256)
        ],
        # The same spine serializes interleaved requests on both links.
        *[
            (
                dict(
                    numNodes=4,
                    gpusPerNode=8,
                    interNodeTopology="leafspine",
                    interNodeSpines=1,
                    interNodeBandwidth=100,
                    pcieTopology="root",
                    dataSize=2509024,
                ),
                kib,
            )
            for kib in (128, 512)
        ],
        # Two and four outstanding requests on a single shared trunk.
        *[(dict(interNodeBandwidth=200, dataSize=8 * 1541512), kib) for kib in (128, 256)],
        # A one-chunk pool limits the backlog of PCIe writes.
        (
            dict(
                gpusPerNode=8,
                interNodeTopology="tor",
                interNodeLatency=250,
                interNodeBandwidth=400,
                pcieGeneration=3,
                pcieLanes=8,
                pcieMps=128,
                pcieMrrs=1024,
                rdmaStagingChunkBytes=8192,
                dataSize=1313168,
            ),
            8,
        ),
    ],
)
def test_staging_pool_and_shared_uplinks(layout, pool):
    flags = dict(
        HIER,
        collective="reducescatter",
        rdmaDataPath="staged",
        rdmaInitiator="gpu",
        rdmaSubmission="detailed",
        pcieModel="tlp",
        pcieTopology="switch",
        pcieGeneration=5,
        rdmaStagingBufferBytes=pool << 10,
        startupDelay=1,
        startupLL=1,
        startupLL128=1,
        startupSIMPLE=1,
        interNodeStartup=1,
    )
    compare({**flags, **layout}, limit=0.10)


@pytest.mark.parametrize(
    "local,nodes,gpus,lanes,rate,remote,chunk,size",
    [
        ("switched", 4, 2, 8, 225, 800, 1 << 17, 104425969),
        ("fullmesh", 2, 4, 1, 160, 800, 1 << 16, 7943048),
        ("fullmesh", 8, 4, 2, 225, 200, 1 << 20, 89631008),
        ("fullmesh", 4, 3, 2, 160, 800, 1 << 17, 45512172),
    ],
)
def test_rail_receivers_drain_between_forwarded_waves(
    local, nodes, gpus, lanes, rate, remote, chunk, size
):
    flags = dict(
        HIER,
        collective="alltoall",
        numNodes=nodes,
        gpusPerNode=gpus,
        intraNodeTopology=local,
        interNodeTopology="rail",
        linksPerGpu=lanes,
        numLanes=lanes,
        bandwidth=rate,
        latency=510,
        interNodeBandwidth=remote,
        bulkChunkSize=chunk,
        dataSize=size,
        startupDelay=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.02)


@pytest.mark.parametrize("remainder", [0, 1, 2, 3, 5, 6, 7])
def test_partial_group_changes_host_trunk_arrival_order(remainder):
    flags = dict(
        HIER,
        collective="reducescatter",
        numNodes=4,
        gpusPerNode=2,
        intraNodeTopology="switched",
        linksPerGpu=1,
        numLanes=4,
        bandwidth=400,
        latency=510,
        interNodeBandwidth=100,
        bulkChunkSize=1 << 20,
        dataSize=2464880 + remainder,
        startupDelay=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.01)


@pytest.mark.parametrize(
    "topology,nodes,gpus,links,rate,remote,latency,delay,bulk,size",
    [
        # Proxy traffic shares device zero with local stripes. The
        # second row has several fragments in each proxy transfer.
        ("rail", 2, 4, 24, 225, 200, 3500, 100, 8388608, 34041776),
        ("fullmesh", 8, 2, 24, 800, 800, 950, 200, 1048576, 39096581),
        ("fullmesh", 4, 2, 18, 160, 200, 950, 200, 1048576, 816888),
        # The trunk interleaves fragments of simultaneous senders.
        ("host", 2, 2, 4, 225, 800, 3500, 100, 32768, 3350280),
        ("tor", 8, 4, 2, 100, 800, 10000, 200, 131072, 18916722),
        # The 46-step run exceeds the stripe budget. Its final drain
        # is longer than a typical step.
        ("leafspine", 3, 8, 8, 160, 800, 950, 100, 1048576, 41502720),
    ],
)
def test_rotated_channels_share_local_switch(
    topology, nodes, gpus, links, rate, remote, latency, delay, bulk, size
):
    flags = dict(
        algorithm="ncclring",
        numNodes=nodes,
        gpusPerNode=gpus,
        ringChannels=gpus,
        intraNodeTopology="switched",
        interNodeTopology=topology,
        linksPerGpu=links,
        bandwidth=rate,
        latency=510 if topology == "tor" else 135,
        interNodeSpines=4 if topology == "leafspine" else 0,
        interNodeBandwidth=remote,
        interNodeLatency=latency,
        switchCutThroughDelay=delay,
        bulkChunkSize=bulk,
        dataSize=size,
        startupDelay=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.01)


def test_ring_reversal_shares_proxy_device():
    flags = dict(
        algorithm="ring",
        numNodes=2,
        gpusPerNode=2,
        intraNodeTopology="switched",
        interNodeTopology="fullmesh",
        linksPerGpu=18,
        bandwidth=800,
        latency=360,
        interNodeBandwidth=800,
        interNodeLatency=10000,
        switchCutThroughDelay=200,
        bulkChunkSize=131072,
        dataSize=56919841,
        startupDelay=1,
        interNodeStartup=1,
    )
    compare(flags, limit=0.01)


@pytest.mark.parametrize("collective", ["allreduce", "allgather", "reducescatter"])
@pytest.mark.parametrize("queue", [1, 4])
def test_detailed_ring_admits_other_senders_while_waiting_for_ack(collective, queue):
    compare(
        dict(
            HIER,
            algorithm="ring",
            collective=collective,
            interNodeLatency=3500,
            interNodeBandwidth=200,
            linksPerGpu=4,
            bandwidth=400,
            latency=360,
            rdmaSubmission="detailed",
            rdmaQueueDepth=queue,
            rdmaPcieReadGbps=192,
            rdmaPcieWriteGbps=205,
            startupDelay=1,
            dataSize=8 * 11020,
        )
    )


def test_rotating_ring_shares_only_the_network_part_of_the_dma_train():
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            numNodes=4,
            ringChannels=4,
            interNodeLatency=250,
            interNodeBandwidth=800,
            intraNodeTopology="fullmesh",
            numLanes=4,
            bandwidth=400,
            latency=135,
            rdmaSubmission="detailed",
            rdmaPcieReadGbps=192,
            rdmaPcieWriteGbps=205,
            startupDelay=1,
            dataSize=12 << 20,
        )
    )


@pytest.mark.parametrize(
    "channels, topology, queue",
    [(1, "root", 16), (2, "root", 16), (4, "root", 16), (4, "root", 128), (4, "switch", 16)],
)
def test_rotated_channels_contend_with_incoming_writes(channels, topology, queue):
    # Hold the DMA per channel constant. With multiple channels the NIC
    # can still have incoming writes when it needs its next read.
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            ringChannels=channels,
            dataSize=51146 * channels * 8,
            intraNodeTopology="fullmesh",
            interNodeTopology="fullmesh",
            interNodeLatency=250,
            interNodeBandwidth=200,
            linksPerGpu=18,
            numLanes=1,
            bandwidth=800,
            latency=135,
            switchCutThroughDelay=100,
            switchVoqDepth=65536,
            bulkChunkSize=8388608,
            rdmaSubmission="detailed",
            rdmaDataPath="gpudirect",
            rdmaInitiator="cpu",
            pcieGeneration=4,
            pcieLanes=8,
            pcieModel="tlp",
            pcieMps=128,
            pcieMrrs=256,
            pcieQueuePackets=queue,
            pcieTags=64,
            pcieTopology=topology,
            startupDelay=1,
            interNodeStartup=1,
            startupLL=1,
            startupLL128=1,
            startupSIMPLE=1,
        ),
        limit=0.1,
    )


def test_host_read_responses_wait_for_space_at_the_first_destination():
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            gpusPerNode=8,
            ringChannels=4,
            dataSize=25131 * 4 * 16,
            intraNodeTopology="switched",
            interNodeTopology="rail",
            interNodeLatency=250,
            interNodeBandwidth=200,
            linksPerGpu=4,
            numLanes=4,
            bandwidth=800,
            latency=300,
            switchCutThroughDelay=100,
            switchVoqDepth=65536,
            rdmaSubmission="detailed",
            rdmaDataPath="host",
            rdmaInitiator="gpu",
            rdmaMtu=8192,
            pcieGeneration=4,
            pcieLanes=16,
            pcieModel="tlp",
            pcieMps=128,
            pcieMrrs=512,
            pcieQueuePackets=16,
            pcieTags=64,
            pcieTopology="root",
            startupDelay=1,
            interNodeStartup=1,
            startupLL=1,
            startupLL128=1,
            startupSIMPLE=1,
        )
    )


def test_rotating_ring_shares_one_host_root_for_two_channels():
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            gpusPerNode=3,
            ringChannels=2,
            interNodeTopology="fullmesh",
            interNodeLatency=3500,
            interNodeBandwidth=800,
            linksPerGpu=18,
            bandwidth=160,
            latency=360,
            rdmaDataPath="host",
            rdmaSubmission="detailed",
            pcieModel="tlp",
            pcieTopology="switch",
            pcieMrrs=256,
            pcieQueuePackets=128,
            pcieTags=8,
            startupDelay=1,
            dataSize=12 * 28080,
        )
    )


@pytest.mark.parametrize("chunks", [3, 270])
def test_detailed_ring_accounts_for_each_round_of_staging_reuse(chunks):
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            gpusPerNode=2,
            ringChannels=2,
            interNodeTopology="rail",
            interNodeLatency=250,
            interNodeBandwidth=200,
            linksPerGpu=4,
            latency=360,
            rdmaDataPath="staged",
            rdmaSubmission="detailed",
            pcieModel="tlp",
            rdmaStagingBufferBytes=512,
            rdmaStagingChunkBytes=512,
            startupDelay=1,
            dataSize=8 * 512 * chunks,
        )
    )


def test_detailed_ring_returns_ack_during_the_reverse_stream():
    compare(
        dict(
            HIER,
            algorithm="ncclring",
            gpusPerNode=2,
            ringChannels=2,
            interNodeTopology="tor",
            interNodeBandwidth=100,
            intraNodeTopology="fullmesh",
            numLanes=4,
            bandwidth=160,
            latency=510,
            rdmaDataPath="staged",
            rdmaSubmission="detailed",
            pcieTopology="root",
            pcieModel="tlp",
            pcieGeneration=5,
            pcieLanes=8,
            pcieMrrs=256,
            pcieTags=64,
            rdmaMtu=8192,
            rdmaStagingChunkBytes=32768,
            startupDelay=1,
            dataSize=8 * 119445,
            **validation.MCCL,
        ),
        limit=0.1,
    )
