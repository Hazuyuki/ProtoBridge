# SPDX-License-Identifier: GPL-2.0-only
"""Inputs shared with scratch/gpu-cluster-sim.cc. Time is in ns, rates in Gbit/s."""

import math
from dataclasses import dataclass, fields
from numbers import Integral, Real


@dataclass(frozen=True)
class Scenario:
    # Spelling and defaults deliberately follow the simulator flags.
    collective: str = "allreduce"
    algorithm: str = "ring"
    dataSize: int = 1 << 20
    numGpus: int = 4
    numNodes: int = 1
    gpusPerNode: int = 8
    rootRank: int = 0
    topology: str = "ring"
    bandwidth: int = 800
    latency: int = 500
    linkDataRate: int = 0
    linksPerGpu: int = 1
    numLanes: int = 1
    switchCutThroughDelay: int = 200
    switchArbInterval: int = 100
    switchVoqDepth: int = 10000
    voqDropThreshold: int = 0  # Lossless prediction. Pass 0 explicitly to ns-3 on ETH.
    bulkChunkSize: int = 8 << 20
    sprayChunkSize: int = 128 << 10
    vcCredits: int = 104857600
    vcBufferSizeBytes: int = 0
    fecN: int = 0
    fecK: int = 0
    fecT: int = 0
    fecEnabled: int = 1
    fecEncodeLatency: int = 50
    fecDecodeLatency: int = 80
    protocolModel: str = "ns3::NcclProtocolModel"
    fabricType: str = "NVLink"
    protocolWireEfficiency: float = 1.0
    forceProtocol: int = 0
    llThreshold: int = 8192
    ll128Threshold: int = 2 << 20
    startupDelay: int = 0
    startupLL: int = 65000
    startupLL128: int = 65000
    startupSIMPLE: int = 65000
    startupNVLS: int = 23000
    startupAlltoAll: int = 0
    startupAllGather: int = 0
    startupPerGpuNs: int = 0
    p2pChannelsPerPeer: int = 0
    mcclOptimizationA2A: int = -1
    mcclAllToAllDispatch: str = ""
    p2pIterations: int = 1
    ringProgress: str = "chunk"
    ringChannels: int = 0
    ringBufferBytes: int = 4 << 20
    ringElementBytes: int = 1
    treeMaxChannels: int = 0
    treeSimpleBufferBytes: int = 4 << 20
    rootedRingChunksPerHop: int = 32
    sharpAggregationDelay: int = 500
    nvlsNumPartitions: int = 8
    perStepSwOverhead: int = 0
    swOverheadPerByte: int = 0
    computeBaseLL: int = 0
    computeBaseLL128: int = 0
    computeBaseSIMPLE: int = 0

    # Host and inter-host fabric.
    intraNodeTopology: str = "switched"
    intraNodeAlgorithm: str = "fullmesh"
    interNodeTopology: str = "fullmesh"
    interNodeSpines: int = 0
    interNodeFabricType: str = "RoCE"
    interNodeBandwidth: int = 400
    interNodeLatency: int = 10000
    interNodeStartup: int = 40000
    soRoceWireEfficiency: float = -1.0
    soTxWindow: int = 0
    localStartupLL: int = 0
    localStartupLL128: int = 0
    localStartupSIMPLE: int = 0
    interNodeStartupLL: int = 0
    interNodeStartupLL128: int = 0
    interNodeStartupSIMPLE: int = 0
    fullmeshPerStepLL: int = 0
    fullmeshPerStepLL128: int = 0
    fullmeshPerStepSIMPLE: int = 0
    localComputeDelay: int = 0
    localComputePerByte: int = 0
    localComputeBaseLL: int = 0
    localComputeBaseLL128: int = 0
    localComputeBaseSIMPLE: int = 0
    interNodeComputeDelay: int = 0
    interNodeComputePerByte: int = 0
    interNodeComputeBaseLL: int = 0
    interNodeComputeBaseLL128: int = 0
    interNodeComputeBaseSIMPLE: int = 0
    interNodeBwRamp: int = 0
    interNodeBwRampThreshold: int = 0

    # Detailed RDMA and PCIe submission.
    rdmaSubmission: str = "startup"
    rdmaOperation: str = "write"
    rdmaInitiator: str = "gpu"
    rdmaDataPath: str = "gpudirect"
    rdmaGpuProducers: int = 1
    rdmaCpuWorkers: int = 1
    rdmaQpsPerPeer: int = 1
    rdmaMapQpByProducer: int = 1
    rdmaQueueDepth: int = 128
    rdmaDoorbellBatch: int = 1
    rdmaCqModeration: int = 1
    rdmaMtu: int = 4096
    rdmaWqeBytes: int = 64
    rdmaDoorbellBytes: int = 8
    rdmaCqeBytes: int = 64
    rdmaGpuWqeBuildNs: int = 0
    rdmaGpuPublishNs: int = 0
    rdmaGpuDoorbellNs: int = 0
    rdmaBatchTimeoutNs: int = 100
    rdmaWqeFetchNs: int = 0
    rdmaDmaReadNs: int = 0
    rdmaDmaWriteNs: int = 0
    rdmaCqWriteNs: int = 0
    rdmaGpuPollNs: int = 0
    rdmaPcieReadGbps: float = 0.0
    rdmaPcieWriteGbps: float = 0.0
    rdmaHbmReadGbps: float = 0.0
    rdmaHbmWriteGbps: float = 0.0
    rdmaCpuWqeBuildNs: int = 0
    rdmaCpuPublishNs: int = 0
    rdmaCpuDoorbellNs: int = 0
    rdmaCpuPollNs: int = 0
    rdmaCpuHandoffNs: int = 0
    rdmaHostReadGbps: float = 0.0
    rdmaHostWriteGbps: float = 0.0
    rdmaD2hGbps: float = 0.0
    rdmaH2dGbps: float = 0.0
    rdmaD2hNs: int = 0
    rdmaH2dNs: int = 0
    rdmaStagingChunkBytes: int = 65536
    rdmaStagingBufferBytes: int = 131072
    rdmaMaxReadAtomic: int = 16
    rdmaResponderDepth: int = 16
    rdmaReceiveQueueDepth: int = 128
    rdmaReadServiceNs: int = 0
    rdmaAtomicServiceNs: int = 0
    rdmaReceivePostNs: int = 0
    rdmaReceivePostDelayNs: int = 0
    rdmaSignalPollNs: int = 0
    rdmaLocalAddress: int = 0
    rdmaRemoteAddress: int = 0
    rdmaSignalAddress: int = 1 << 48
    pcieModel: str = "bandwidth"
    pcieTopology: str = "switch"
    pcieGeneration: int = 4
    pcieLanes: int = 16
    pcieMps: int = 256
    pcieMrrs: int = 512
    pcieRcb: int = 128
    pcieTags: int = 32
    pcieMaxReadBytes: int = 16384
    pcieCompletionBufferBytes: int = 32768
    pcieQueuePackets: int = 64
    pciePostedHeaderCredits: int = 32
    pciePostedDataCredits: int = 512
    pcieNonPostedHeaderCredits: int = 32
    pcieNonPostedDataCredits: int = 32
    pcieCompletionHeaderCredits: int = 32
    pcieCompletionDataCredits: int = 512
    pcieReplayBufferBytes: int = 65536
    pcieAckEvery: int = 8
    pcieLinkLatencyNs: int = 10
    pcieSwitchLatencyNs: int = 20
    pcieRootLatencyNs: int = 50
    pcieCreditUpdateNs: int = 50
    pcieAckDelayNs: int = 50

    @classmethod
    def pcie_collective(cls, **options):
        """Match the local GPU fabric and workload defaults in pcie-collective.cc."""
        defaults = dict(
            algorithm="hierarchical",
            numNodes=2,
            gpusPerNode=4,
            dataSize=65536,
            intraNodeTopology="fullmesh",
            intraNodeAlgorithm="fullmesh",
            protocolModel="ns3::McclProtocolModel",
            fabricType="MetaXLink",
            forceProtocol=3,
            bandwidth=225,
            latency=135,
            startupDelay=3500,
        )
        return cls(**{**defaults, **parse_flags(options)})

    @property
    def ranks(self):
        return self.numGpus if self.numNodes == 1 else self.numNodes * self.gpusPerNode

    @property
    def local_topology(self):
        return self.topology if self.numNodes == 1 else self.intraNodeTopology

    @property
    def nccl(self):
        return self.protocolModel == "ns3::NcclProtocolModel"

    @property
    def detailed(self):
        return self.rdmaSubmission != "startup"

    @property
    def pcie_rate(self):
        return (8 << (self.pcieGeneration - 3)) * self.pcieLanes * 128 / 130

    @property
    def coding_ns(self):
        return self.fecEncodeLatency + self.fecDecodeLatency if self.fecEnabled and self.fecN else 0

    def encoded(self, payload):
        if not self.fecEnabled or not self.fecN:
            return payload
        # Reed-Solomon symbols are 10 bits. Round up whole codewords first.
        words = (payload * 8 + self.fecK * 10 - 1) // (self.fecK * 10)
        return (words * self.fecN * 10 + 7) // 8

    def protocol(self, size):
        """Sender wire protocol. Hierarchical phases have a separate selector."""
        if not self.nccl:
            return "SIMPLE"
        if self.forceProtocol:
            return ("", "LL", "LL128", "SIMPLE")[self.forceProtocol]
        return self.threshold_protocol(size)

    def threshold_protocol(self, size):
        return (
            "LL" if size < self.llThreshold else "LL128" if size < self.ll128Threshold else "SIMPLE"
        )

    def by_protocol(self, prefix, protocol, fallback=0):
        if any(getattr(self, prefix + name) for name in ("LL", "LL128", "SIMPLE")):
            return getattr(self, prefix + protocol)
        return fallback

    def startup(self, protocol):
        return getattr(self, "startup" + protocol) + self.startupPerGpuNs * self.ranks

    def __post_init__(self):
        for key, kind in _TYPES.items():
            value = getattr(self, key)
            # Convert fixed-width scalars before products such as bytes * ranks.
            if kind is str:
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
                continue
            if kind is Real:
                if type(value) not in (int, float):
                    if isinstance(value, bool) or not isinstance(value, Real):
                        raise ValueError(f"{key} must be a real number")
                    value = float(value)
                    object.__setattr__(self, key, value)
                if not math.isfinite(value):
                    raise ValueError(f"{key} must be finite")
                # A whole Gbps rate must use the same half-ns rounding path
                # whether supplied as a Python integer, a float or a CLI flag.
                if type(value) is float and value.is_integer() and key.endswith("Gbps"):
                    object.__setattr__(self, key, int(value))
            elif type(value) is not int:
                if isinstance(value, bool) or not isinstance(value, Integral):
                    raise ValueError(f"{key} has invalid type or value {value!r}")
                value = int(value)
                object.__setattr__(self, key, value)
            if value < 0 and not (
                key in ("soRoceWireEfficiency", "mcclOptimizationA2A") and value == -1
            ):
                raise ValueError(f"{key} cannot be negative")
            if not value and key in _POSITIVE:
                raise ValueError(f"{key} must be positive")
        for key, choices in _CHOICES.items():
            if getattr(self, key) not in choices:
                raise ValueError(
                    f"Unsupported {key}={getattr(self, key)!r}. Expected one of {choices}"
                )
        if self.ranks > 65535 or self.rootRank >= self.ranks:
            raise ValueError("Invalid rank count or rootRank")
        if self.dataSize >= 1 << 64:
            raise ValueError("dataSize exceeds the simulator byte count")
        if self.p2pIterations > 1000000:
            raise ValueError("p2pIterations cannot exceed one million")
        if self.collective in ("p2p", "incast", "fanout"):
            peers = 1 if self.collective == "p2p" else self.ranks - 1
            if self.ranks < 2 or self.p2pIterations * self.dataSize * peers >= 1 << 64:
                raise ValueError("Invalid traffic pattern rank count or byte count")
        if any((self.fecN, self.fecK, self.fecT)) and not (
            0 < self.fecK <= self.fecN and self.fecK + 2 * self.fecT <= self.fecN
        ):
            raise ValueError("Invalid Reed-Solomon code")
        if self.treeMaxChannels > 64 or not 4096 <= self.treeSimpleBufferBytes <= (1 << 31) - 1:
            raise ValueError("Invalid tree channel count or SIMPLE buffer")
        if self.ringBufferBytes < 128 or self.ringBufferBytes % 8:
            raise ValueError("Ring SIMPLE buffer must be at least 128 bytes and divisible by 8")
        if not 0.01 <= self.protocolWireEfficiency <= 1:
            raise ValueError("protocolWireEfficiency must be between 0.01 and 1")
        if self.soRoceWireEfficiency != -1 and not 0.01 <= self.soRoceWireEfficiency <= 1:
            raise ValueError("soRoceWireEfficiency must be -1 or between 0.01 and 1")
        if self.collective == "rdma" and (not self.detailed or self.numNodes == 1):
            raise ValueError("rdma requires detailed submission and at least two nodes")
        if self.detailed and (self.numNodes < 2 or self.interNodeFabricType != "RoCE"):
            raise ValueError("Detailed RDMA requires at least two nodes and RoCE")
        if self.rdmaSubmission == "ibgda" and (
            self.rdmaDataPath != "gpudirect" or self.rdmaInitiator != "gpu"
        ):
            raise ValueError("IBGDA requires a GPU initiator and GPUDirect")
        if self.rdmaOperation != "write" and self.collective != "rdma":
            raise ValueError("rdmaOperation selects the native rdma workload only")
        if self.collective == "rdma" and not self.dataSize:
            raise ValueError("Native RDMA requires a positive data size")
        if self.rdmaOperation in ("fetch_add", "compare_swap") and (
            self.rdmaRemoteAddress % 8 or self.rdmaLocalAddress % 8
        ):
            raise ValueError("RDMA atomic addresses must be 8-byte aligned")
        if self.collective == "rdma":
            length = (
                8
                if self.rdmaOperation in ("fetch_add", "compare_swap", "signal")
                else self.dataSize
            )
            if (
                max(
                    self.rdmaLocalAddress + length,
                    self.rdmaRemoteAddress + length,
                    self.rdmaSignalAddress + 8,
                )
                >= 1 << 64
            ):
                raise ValueError("RDMA address range overflows")
            if self.rdmaOperation in ("signal", "put_signal") and self.rdmaSignalAddress % 8:
                raise ValueError("RDMA signal address must be 8-byte aligned")
            if (
                self.rdmaOperation == "put_signal"
                and self.rdmaSignalAddress < self.rdmaRemoteAddress + length
                and self.rdmaRemoteAddress < self.rdmaSignalAddress + 8
            ):
                raise ValueError("RDMA signal must not overlap the destination payload")
        if (
            self.collective == "alltoall"
            and self.numNodes == 1
            and self.nccl
            and self.fabricType == "NVLink"
            and self.local_topology in ("switched", "fullmesh")
            and self.p2pChannelsPerPeer not in (0, 1, 2, 4, 8, 16, 32, 64)
        ):
            raise ValueError("p2pChannelsPerPeer must be zero or a power of two up to 64")
        if self.mcclOptimizationA2A != -1 or self.mcclAllToAllDispatch:
            expected = "grouped_p2p" if self.mcclOptimizationA2A == 1 else ""
            if (
                self.mcclAllToAllDispatch != expected
                or self.numNodes != 1
                or self.protocolModel != "ns3::McclProtocolModel"
                or self.collective != "alltoall"
                or self.algorithm not in ("ring", "auto")
                or self.topology == "ring"
                or self.fabricType != "MetaXLink"
                or self.dataSize % self.numGpus
            ):
                raise ValueError("MCCL needs a grouped, equal-count, local MetaXLink AllToAll")
        if self.pcieModel == "tlp" and not self.detailed:
            raise ValueError("pcieModel=tlp requires detailed RDMA")
        if self.rdmaStagingBufferBytes < self.rdmaStagingChunkBytes:
            raise ValueError("Staging buffer cannot hold a staging chunk")
        if (
            self.rdmaDataPath == "staged"
            and self.rdmaStagingBufferBytes < 8
            and self.rdmaOperation in ("fetch_add", "compare_swap", "signal", "put_signal")
        ):
            raise ValueError("Staging buffer cannot hold an atomic word")
        if (
            max(
                self.rdmaGpuProducers,
                self.rdmaCpuWorkers,
                self.rdmaQpsPerPeer,
                self.rdmaMaxReadAtomic,
                self.rdmaResponderDepth,
            )
            > 65536
            or max(self.rdmaQueueDepth, self.rdmaReceiveQueueDepth) > 1 << 20
        ):
            raise ValueError("RDMA producer, QP, responder or queue limit exceeded")
        if (
            self.rdmaDoorbellBatch > self.rdmaQueueDepth
            or self.rdmaCqModeration > self.rdmaQueueDepth
        ):
            raise ValueError("RDMA batching and moderation must fit in the submission queue")
        if self.rdmaMtu > (1 << 20) or self.rdmaDoorbellBytes > 4096 or self.rdmaCqeBytes > 4096:
            raise ValueError("RDMA MTU, doorbell or CQE exceeds the simulator limit")
        if self.rdmaDoorbellBatch > 1 and not self.rdmaBatchTimeoutNs:
            raise ValueError("Batched doorbells require a timeout")
        if self.pcieTags > 256 or min(self.pcieMaxReadBytes, self.pcieCompletionBufferBytes) < 4:
            raise ValueError("Invalid PCIe tag or read window size")
        if max(self.pcieQueuePackets, self.pcieAckEvery) > 65536:
            raise ValueError("PCIe queue length and ACK interval must not exceed 65536")
        if min(self.pciePostedDataCredits, self.pcieCompletionDataCredits) < self.pcieMps // 16:
            raise ValueError("PCIe data credits must accommodate one MPS")
        if self.pcieReplayBufferBytes < self.pcieMps + 24:
            raise ValueError("PCIe replay buffer must accommodate one TLP")


_TYPES = {f.name: {int: Integral, float: Real, str: str}[f.type] for f in fields(Scenario)}
_POSITIVE = set(
    """
    numGpus numNodes gpusPerNode bandwidth interNodeBandwidth linksPerGpu numLanes
    bulkChunkSize sprayChunkSize vcCredits p2pIterations ringBufferBytes ringElementBytes
    treeSimpleBufferBytes rootedRingChunksPerHop switchVoqDepth rdmaGpuProducers
    rdmaCpuWorkers rdmaQpsPerPeer rdmaQueueDepth rdmaDoorbellBatch rdmaCqModeration
    rdmaMtu rdmaWqeBytes rdmaDoorbellBytes rdmaCqeBytes rdmaStagingChunkBytes
    rdmaStagingBufferBytes rdmaMaxReadAtomic rdmaResponderDepth rdmaReceiveQueueDepth pcieLanes pcieTags
    pcieMaxReadBytes pcieCompletionBufferBytes pcieQueuePackets pciePostedHeaderCredits
    pciePostedDataCredits pcieNonPostedHeaderCredits pcieCompletionHeaderCredits
    pcieCompletionDataCredits pcieReplayBufferBytes pcieAckEvery
""".split()
)
_CHOICES = {
    "collective": (
        "allreduce",
        "allgather",
        "reducescatter",
        "alltoall",
        "broadcast",
        "reduce",
        "p2p",
        "fanout",
        "incast",
        "rdma",
    ),
    "algorithm": (
        "auto",
        "ring",
        "ncclring",
        "fullmesh",
        "direct",
        "p2p",
        "collnetdirect",
        "tree",
        "nvls",
        "sharp",
        "hierarchical",
    ),
    "topology": ("switched", "ring", "fullmesh"),
    "intraNodeTopology": ("switched", "fullmesh"),
    "intraNodeAlgorithm": ("ring", "fullmesh"),
    "interNodeTopology": ("host", "tor", "rail", "fullmesh", "ring", "leafspine"),
    "protocolModel": ("ns3::NcclProtocolModel", "ns3::McclProtocolModel", "ns3::RoceProtocolModel"),
    "fecEnabled": (0, 1),
    "voqDropThreshold": (0,),
    "interNodeFabricType": ("RoCE", "ETH"),
    "fabricType": ("NVLink", "MetaXLink"),
    "forceProtocol": (0, 1, 2, 3),
    "mcclOptimizationA2A": (-1, 0, 1),
    "ringProgress": ("chunk", "auto", "slice"),
    "ringElementBytes": (1, 2, 4, 8, 16),
    "rdmaSubmission": ("startup", "detailed", "ibgda"),
    "rdmaDataPath": ("gpudirect", "host", "staged"),
    "rdmaInitiator": ("gpu", "cpu"),
    "rdmaMapQpByProducer": (0, 1),
    "rdmaOperation": (
        "write",
        "read",
        "send",
        "write_imm",
        "send_imm",
        "put_signal",
        "signal",
        "compare_swap",
        "fetch_add",
    ),
    "pcieModel": ("bandwidth", "tlp"),
    "pcieTopology": ("switch", "root"),
    "pcieLanes": (1, 2, 4, 8, 16, 32),
    "pcieGeneration": (3, 4, 5),
    "pcieMps": (128, 256, 512, 1024, 2048, 4096),
    "pcieMrrs": (128, 256, 512, 1024, 2048, 4096),
    "pcieRcb": (64, 128),
}


def parse_flags(options):
    """Normalize simulator --key=value strings without falling back on typos."""
    values = {}
    for key, value in options.items():
        if key not in _TYPES:
            raise ValueError(f"Unsupported simulator option {key}")
        if isinstance(value, str) and _TYPES[key] is not str:
            try:
                value = (int if _TYPES[key] is Integral else float)(value)
            except ValueError as exc:
                raise ValueError(f"Invalid {key}={value!r}") from exc
        values[key] = value
    return values
