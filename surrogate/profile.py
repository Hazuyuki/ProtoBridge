# SPDX-License-Identifier: GPL-2.0-only
"""Read ProtoBridge stack profiles and a bounded subset of OTP stencils."""

import configparser
import re
from dataclasses import dataclass
from pathlib import Path

from .config import parse_flags
from .fabric import local_path, remote_path, wire_bytes
from .rdma import batch
from .schedule import Prediction, Stage

# Mapping in gpu-cluster-sim.cc, ProtocolProfile::Build and ApplyRdmaProfile.
_NAMES = {
    "bandwidthGbps": "bandwidth",
    "latencyNs": "latency",
    "switchArbIntervalNs": "switchArbInterval",
    "interNodeBandwidthGbps": "interNodeBandwidth",
    "interNodeLatencyNs": "interNodeLatency",
    "StartupDelayLL": "startupLL",
    "StartupDelayLL128": "startupLL128",
    "StartupDelaySIMPLE": "startupSIMPLE",
    "StartupNVLS": "startupNVLS",
    "LlThreshold": "llThreshold",
    "Ll128Threshold": "ll128Threshold",
    "PerGpuStartupDelayNs": "startupPerGpuNs",
    "SimpleWireEfficiency": "protocolWireEfficiency",
    "WireEfficiency": "protocolWireEfficiency",
    "StartupDelayNs": "startupSIMPLE",
    "fecEncodeLatencyNs": "fecEncodeLatency",
    "fecDecodeLatencyNs": "fecDecodeLatency",
}
_STACK = set(
    """
    protocolModel forceProtocol p2pChannelsPerPeer rootedRingChunksPerHop numLanes
    linksPerGpu sprayChunkSize switchVoqDepth interNodeFabricType interNodeTopology
    fecN fecK fecT fecEnabled vcCredits
""".split()
)
# These settings do not add latency in the error-free, single-VC path.
_PASSIVE = {
    "vcCount",
    "flowControl",
    "llrMode",
    "llrEnabled",
    "berIntraNodeElectrical",
    "berIntraRackElectrical",
    "berInterRackOptical",
}
_IG = {
    "Producers": "GpuProducers",
    "WqeBuildNs": "GpuWqeBuildNs",
    "PublishNs": "GpuPublishNs",
    "DoorbellNs": "GpuDoorbellNs",
}


def _ini(path, flat=False):
    config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    config.optionxform = str
    try:
        config.read_string(("[profile]\n" if flat else "") + path.read_text(encoding="utf-8"))
    except (OSError, configparser.Error) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    return config


def _stack(values):
    if values.get("llrEnabled", "0").lower() not in ("0", "false"):
        raise ValueError("Loss/retry profiles require the packet simulator")
    result = {}
    for key, value in values.items():
        if key in _PASSIVE:
            continue
        if key.startswith("ibgda"):
            suffix = key[5:]
            key = "rdma" + _IG.get(suffix, suffix)
        if key in _NAMES:
            key = _NAMES[key]
        elif key not in _STACK and not key.startswith(("rdma", "pcie")):
            raise ValueError(f"Unsupported stack option {key}")
        if value.lower() in ("true", "false"):
            value = int(value.lower() == "true")
        result[key] = value
    if result.get("protocolModel") == "ns3::RoceProtocolModel" and result.get("rdmaSubmission") in (
        "detailed",
        "ibgda",
    ):
        result["startupSIMPLE"] = 0
    return parse_flags(result)


@dataclass(frozen=True)
class Stencil:
    transfers: tuple
    copies: int
    startup: str
    step: int

    def estimate(self, c):
        auto = c.startup(c.protocol(c.dataSize))
        launch = auto if self.startup == "auto" else int(self.startup)
        stages = [Stage("stencil launch", "startup", launch, startup_ns=launch)]
        for i, (src, dst, size) in enumerate(self.transfers):
            if i and self.step:
                stages.append(Stage("step delay", "compute", self.step))
            target = c.ranks - 1 if dst == "N-1" else int(dst)
            size = c.dataSize if size == "dataSize" else int(size)
            if not (0 <= src < c.ranks and 0 <= target < c.ranks and size > 0) or src == target:
                raise ValueError("Invalid stencil rank or message size")
            remote = c.numNodes > 1 and src // c.gpusPerNode != target // c.gpusPerNode
            if self.copies > 1 and (self.copies > c.gpusPerNode or not remote or c.detailed):
                raise ValueError("Replicated stencil requires a single remote incast without RDMA")
            if remote and c.detailed:
                flow = batch(c, size, 1, "write")
                stages.extend(flow.stages)
                if flow.ack:
                    stages.append(Stage("completion", "rdma", flow.ack))
                continue
            protocol = c.interNodeFabricType if remote else c.protocol(size)
            path = remote_path(c) if remote else local_path(c)
            if (
                not remote
                and c.local_topology == "ring"
                and abs(src - target) not in (1, c.ranks - 1)
            ):
                raise ValueError("Only adjacent ring stencil peers are supported")
            train = path.train(wire_bytes(c, size, protocol))
            duration = train.duration + (self.copies - 1) * train.service
            stages.append(
                Stage(f"{src} to {target}", "scaleout" if remote else "scaleup", duration, protocol)
            )
        return Prediction(c.collective, "stencil", c.ranks, c.dataSize, tuple(stages))


def _stencil(op):
    """Accept only literal adjacent ranks and the common N-1 incast form."""
    if op.pop("complete", "all") != "all" or op.pop("param.N", "numGpus") != "numGpus":
        raise ValueError("Expected complete=all and param.N=numGpus")
    startup = op.pop("startup", "auto")
    step = int(op.pop("per_step_delay", "0"))
    copies = re.fullmatch(r"0 *\.\. *(\d+)", op.pop("replicate.gpu", "0 .. 0"))
    if not copies or step < 0 or (startup != "auto" and not startup.isdecimal()):
        raise ValueError("Unsupported stencil replication or startup")
    copies = int(copies[1]) + 1
    items = []
    while f"transfer.{len(items)}.kind" in op:
        prefix = f"transfer.{len(items)}."
        kind = op.pop(prefix + "kind")
        src = op.pop(prefix + "src", "").replace(" ", "")
        dst = op.pop(prefix + "dst", "").replace(" ", "")
        if src == "1modN":
            src = "1"
        if dst == "1modN":
            dst = "1"
        size = op.pop(prefix + "bytes", "")
        vc = op.pop(prefix + "vc", "0")
        if (
            kind not in ("P2P", "DATA")
            or vc != "0"
            or (copies > 1 and src != "gpu")
            or (src != "gpu" and not src.isdecimal())
            or (dst != "N-1" and not dst.isdecimal())
            or (size != "dataSize" and not size.isdecimal())
        ):
            raise ValueError(f"Unsupported transfer in {prefix}")
        items.append((0 if src == "gpu" else int(src), dst, size))
    if op or not items:
        raise ValueError(f"Unsupported OTP stencil, remaining keys: {list(op)}")
    return Stencil(tuple(items), copies, startup, step)


def read_profile(filename):
    """Apply profile, stack overrides, then the collective or transfer program."""
    path = Path(filename)
    config = _ini(path)
    if set(config.sections()) != {"stack", "op"} or "profile" not in config["stack"]:
        raise ValueError("Expected [stack] with profile and [op] in protocolConfig")
    stack = dict(config["stack"])
    profile = Path(stack.pop("profile"))
    if not profile.is_absolute() and not profile.is_file():
        # Shipped profiles name paths relative to the repository root.
        # Standalone inputs can keep the profile beside their .cfg file.
        adjacent = path.parent / profile
        profile = adjacent if adjacent.is_file() else Path(__file__).resolve().parents[1] / profile
    values = dict(_ini(profile, flat=True)["profile"])
    values.update(stack)
    options = _stack(values)
    op = dict(config["op"])
    if not set(op) - {"collective", "algorithm", "topology"}:
        return {**options, **parse_flags(op)}, None
    stencil = _stencil(op)
    options["collective"] = "incast" if stencil.copies > 1 else "p2p"
    options["algorithm"] = "p2p"
    return options, stencil
