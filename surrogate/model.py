# SPDX-License-Identifier: GPL-2.0-only
"""Schedule-aware latency prediction for the inline ProtoBridge driver."""

from dataclasses import replace
from heapq import heappop, heappush

from .config import Scenario, parse_flags
from .duplex import RingPorts, grouped_exchange, parallel_ring
from .fabric import (
    Train,
    ceildiv,
    local_exchange,
    local_path,
    proxy_train,
    remote_exchange,
    remote_path,
    wire_bytes,
)
from .pcie import pcie_exchange
from .pipelines import pipeline
from .profile import read_profile
from .rdma import batch, remote_phase, transfer
from .schedule import Prediction, Stage, ring_overhead, startup


def _algorithm(c):
    if c.numNodes > 1 and c.interNodeTopology == "ring" and c.gpusPerNode != 1:
        raise ValueError("The inter-host gateway ring currently requires one rank per host")
    if c.collective in ("p2p", "incast", "fanout", "rdma"):
        return "p2p"
    if c.algorithm == "hierarchical":
        if c.numNodes < 2 or c.collective not in (
            "allreduce",
            "reducescatter",
            "allgather",
            "alltoall",
        ):
            raise ValueError("Hierarchical collectives require a supported multi-host workload")
        return c.algorithm
    if c.collective == "alltoall":
        if c.algorithm not in ("ring", "auto", "direct", "fullmesh", "collnetdirect"):
            raise ValueError("AllToAll requires a direct or ring exchange")
        return "ring" if c.topology == "ring" else "direct"
    offload = (
        c.numNodes == 1
        and c.nccl
        and c.fabricType == "NVLink"
        and c.forceProtocol in (0, 3)
        and c.topology == "switched"
        and c.collective in ("allreduce", "allgather")
    )
    if c.algorithm == "auto":
        if offload and c.dataSize >= 8 << 20:
            return "nvls"
        return "tree" if c.collective == "allreduce" and c.dataSize < 64 << 20 else "ring"
    if c.algorithm == "nvls" and not offload:
        raise ValueError("NVLS requires single-host NCCL SIMPLE on switched NVLink")
    if c.algorithm == "sharp" and (c.numNodes > 1 or c.topology != "switched"):
        raise ValueError("SHARP requires a single switched host")
    if c.algorithm in ("tree", "sharp", "ncclring") and c.collective != "allreduce":
        raise ValueError("Tree, ncclring and SHARP require AllReduce")
    if c.algorithm == "fullmesh" and c.collective not in (
        "allreduce",
        "reducescatter",
        "allgather",
    ):
        raise ValueError("Unsupported fullmesh operation")
    if c.algorithm in ("p2p", "direct", "collnetdirect"):
        raise ValueError(f"Unsupported {c.collective} with algorithm {c.algorithm}")
    return c.algorithm


def _compute(c, prefix, size, protocol):
    rate = getattr(c, prefix + "ComputePerByte")
    fixed = 0 if rate else getattr(c, prefix + "ComputeDelay")
    return rate * size + c.by_protocol(prefix + "ComputeBase", protocol, fixed)


def _mixed_ring(c, local, remote, passes, overhead, channels=1, reverse=True):
    """Track a single host's distinct shard positions on a homogeneous ring.

    Adjacent nodes have identical schedules. A shard can start its return
    journey before every other shard has completed ReduceScatter. Preserve
    that issue order when serializing the NIC in each direction.
    """
    g = c.gpusPerNode
    length = c.ranks - 1
    frontier = [(0, rank, channel, 0) for rank in range(g) for channel in range(channels)]
    nic = [[0] * g for _ in range(passes)]
    # ReduceScatter and the reversed AllGather can be active at once.
    # A host switch has one uplink per peer host. The two neighbours
    # coincide on a two-host ring. Clos uses destination ordinal modulo
    # spine count, so opposite directions can also use the same uplink.
    trunks = []
    if c.interNodeTopology == "leafspine":
        trunks = [0] * min(g, c.interNodeSpines or g)
    elif c.interNodeTopology == "host":
        trunks = [0] * min(passes, c.numNodes - 1)
    path = local_path(c)
    proxy = None
    if c.interNodeTopology in ("rail", "fullmesh") and g > 1 and channels > 1:
        route = replace(path, lanes=1) if path.hops > 1 else path
        proxy = route.train(
            wire_bytes(c, max(1, c.dataSize // (c.ranks * channels)), c.interNodeFabricType)
        )
    ports = RingPorts(path, g, passes, local, proxy)
    finish = 0
    while frontier:
        now, src, channel, step = heappop(frontier)
        phase = step // length if reverse else 0
        direction = 1 if phase == 0 else -1
        dst = (src + direction) % g
        crosses = dst == channel if not phase else src == channel
        train = remote if crosses else local
        if crosses:
            begin = max(now, nic[phase][src])
            if proxy:
                begin = max(begin, ports.issue(now, src, phase, proxy, forwarded=True))
            elif remote.pieces > 1:
                # A fragmented send over one NIC rotates the global
                # FabricEndpoint spray cursor modulo one.
                ports.offset[src] = 0
            nic[phase][src] = begin + train.service
        else:
            begin = ports.issue(now, src, phase, local)
        if crosses and trunks:
            index = (dst if c.interNodeTopology == "leafspine" else phase) % len(trunks)
            begin = max(begin, trunks[index])
            trunks[index] = begin + train.service
        end = begin + train.duration
        if step + 1 == passes * length:
            finish = max(end, finish)
        else:
            heappush(frontier, (end + overhead, dst, channel, step + 1))
    return finish


def _remote_train(c, size, same_index=False):
    if not c.detailed:
        if not same_index and c.gpusPerNode > 1 and c.interNodeTopology in ("rail", "fullmesh"):
            return proxy_train(c, size), 0
        return remote_path(c).train(wire_bytes(c, size, c.interNodeFabricType)), 0
    flow = batch(c, size, 1, "write")
    service = min(flow.ready, flow.service)
    return Train(1, flow.first_tx, service, flow.ready - service), flow.ack


def _parallel_ring(c):
    """NcclRingAllReduce rotates each channel's inter-host boundary."""
    steps = 2 * (c.ranks - 1)
    g = c.gpusPerNode if c.numNodes > 1 else c.ranks
    count = min(g, c.ringChannels or g, max(1, 65535 // steps))
    size = max(1, c.dataSize // (count * c.ranks))
    protocol = c.protocol(size)
    start = startup(c, c.protocol(c.dataSize))
    path = local_path(c)
    wire = wire_bytes(c, size, protocol)
    local = path.train(wire)
    compute = ring_overhead(c, size)
    ack = 0
    if c.numNodes == 1:
        duration = parallel_ring(c, path, wire, local, count, steps, compute)
    else:
        remote, ack = _remote_train(c, size)
        duration = _mixed_ring(c, local, remote, 2, compute, count, reverse=False)
    yield Stage(
        "parallel rings",
        "scaleup" if c.numNodes == 1 else "hierarchical",
        start + duration,
        protocol,
        start,
    )
    if ack:
        yield Stage("RDMA quiet", "rdma", ack)


def _ring(c, protocol):
    """One shard traverses adjacent ranks. Only host boundaries use the NIC."""
    n = c.ranks
    passes = 2 if c.collective == "allreduce" else 1
    steps = passes * (n - 1)
    size = ceildiv(c.dataSize, n)
    start = startup(c, c.protocol(c.dataSize))
    local_train = local_path(c).train(wire_bytes(c, size, protocol))
    local = local_train.duration
    remote = 0
    queued = 0
    count = 0
    ack = 0
    compute = ring_overhead(c, c.dataSize // n)
    if c.numNodes > 1:
        train, ack = _remote_train(c, size)
        remote = train.duration
        # The chunk-mode AllReduce reverses direction for AllGather. A
        # critical path can cross the same host boundary twice in a row.
        count = (n - 1) // c.gpusPerNode
        if remote > local and (n - 1) % c.gpusPerNode:
            count += 1
        count *= passes
        # Different flight times can bunch shards together on either
        # side of a host boundary, even if neither link is saturated
        # on average. Track the readiness of each local position.
        if c.gpusPerNode > 1:
            chain = count * remote + (steps - count) * local + (steps - 1) * compute
            busy = _mixed_ring(c, local_train, train, passes, compute)
            queued = max(0, busy - chain)
    yield Stage("ring launch", "startup", start, c.protocol(c.dataSize), start)
    if count < steps:
        yield Stage("local ring steps", "scaleup", (steps - count) * local, protocol)
    if count:
        yield Stage("remote ring steps", "scaleout", count * remote, c.interNodeFabricType)
    if queued:
        yield Stage("ring queue", "hierarchical", queued, protocol)
    overhead = (steps - 1) * compute
    if overhead:
        yield Stage("step overhead", "compute", overhead)
    if ack:
        yield Stage("RDMA quiet", "rdma", ack)


def _remote_rounds(c, shard, protocol):
    """Ring-pipeline AllToAll advances on any complete received shard.

    Track one representative node. Position i in every host advances at the
    same time, and its next peer lies (round + 1) positions further along.
    """
    g = c.gpusPerNode
    remote, ack = _remote_train(c, shard)
    if g == 1:
        if c.interNodeTopology == "ring":
            # Remote gateways use a bidirectional ring as well.
            return _ring_rounds(c, remote_path(c), remote), ack
        return remote.duration * (c.ranks - 1), ack
    aligned, _ = _remote_train(c, shard, same_index=True)
    local = local_path(c).train(wire_bytes(c, shard, protocol))
    arrivals = [(0, src) for src in range(g)]
    next_round = [1] * g
    free = {}
    quiet = ready = 0
    while arrivals:
        now, src = heappop(arrivals)
        step = next_round[src]
        if step == c.ranks:
            continue
        next_round[src] += 1
        target = (src + step) % c.ranks
        host, dst = divmod(target, g)
        if not host:
            train = local
            ports = [("gpu", src), ("in", dst)] if c.intraNodeTopology == "switched" else []
        else:
            train = aligned if src == dst else remote
            ports = [("nic", src), ("rx", dst)]
            if c.interNodeTopology == "host":
                ports.append(("trunk", host))
            elif c.interNodeTopology == "leafspine":
                ports.append(("spine", dst % (c.interNodeSpines or g)))
            elif c.interNodeTopology == "fullmesh":
                ports = [("direct", host, dst)]
        for port in ports:
            now = max(now, free.get(port, 0))
            free[port] = now + train.service
        end = now + train.duration
        ready = max(ready, end)
        if host:
            quiet = max(quiet, end + ack)
        heappush(arrivals, (end, dst))
    return ready, max(0, quiet - ready)


def _ring_rounds(c, path, first):
    # Sum of shortest distances from one source is floor(N^2 / 4).
    n = c.ranks
    forwards = n * n // 4 - n + 1
    time = (n - 1) * first.duration
    if forwards:
        # Transit traffic funnels onto one device. Its first fragment
        # can start forwarding while other input lanes are still busy.
        transit = first.pieces * first.head
        spacing = path.latency + first.head
        second = max(first.service, spacing) + path.latency + transit
        time += (n - 3) * (second - first.duration)
        if first.pieces % path.lanes and not first.stalls:
            # Offsets 2 .. n-2 relay on the first lane. A partial stripe
            # can leave that lane free one fragment early. Count those
            # rounds by subtracting the first direct send from the prefix.
            rounds = ceildiv(first.pieces, path.lanes)
            occupied = ceildiv((n - 2) * first.pieces, path.lanes) - rounds
            early = (n - 3) * rounds - occupied
            time -= early * min(first.head, max(0, first.service - spacing))
        time += (forwards - n + 3) * max(transit, spacing)
    return time


def _flat_exchange(c, algorithm, protocol):
    n = c.ranks
    shard = ceildiv(c.dataSize, n)
    startup_protocol = c.protocol(c.dataSize)
    ack = 0
    if c.numNodes > 1:
        if algorithm == "ring":
            time, ack = _remote_rounds(c, shard, protocol)
        else:
            if c.detailed:
                remote, ack, _ = remote_phase(c, shard, c.gpusPerNode > 1)
            else:
                remote = remote_exchange(c, shard, c.gpusPerNode > 1, flat_protocol=protocol)
            time = max(remote, local_exchange(c, shard, protocol, c.gpusPerNode))
            ack = max(0, remote + ack - time)
        domain = "scaleout"
        protocol = c.interNodeFabricType
    elif algorithm == "ring":
        path = local_path(c)
        wire = wire_bytes(c, shard, protocol)
        time = _ring_rounds(c, path, path.train(wire))
        domain = "scaleup"
    elif c.collective == "alltoall" and (
        (c.nccl and c.fabricType == "NVLink") or c.mcclOptimizationA2A >= 0
    ):
        small = large = protocol
        if c.nccl and c.fabricType == "NVLink":
            limit = (c.p2pChannelsPerPeer or 1) * 16384
            if not c.forceProtocol:
                small = "LL" if c.dataSize // n <= limit else "SIMPLE"
                large = "LL" if shard <= limit else "SIMPLE"
            # The injector waits for the slower protocol once at launch.
            startup_protocol = max((small, large), key=lambda p: startup(c, p))
        protocol = "per_transfer" if small != large else large
        time = grouped_exchange(c, small, large)
        domain = "scaleup"
    else:
        time = local_exchange(c, shard, protocol, n)
        domain = "scaleup"
    start = startup(c, startup_protocol)
    name = "reducescatter" if c.collective == "allreduce" else c.collective
    yield Stage(name, domain, start + time, protocol, start)
    if c.collective in ("allreduce", "reducescatter") and c.numNodes == 1:
        compute = _compute(c, "local", shard, protocol)
        if compute:
            yield Stage("exposed local reduction", "compute", compute)
    if c.collective == "allreduce":
        if c.numNodes == 1 and c.topology == "ring":
            time = local_exchange(c, shard, protocol, n, phase=1)
        yield Stage("allgather", domain, time, protocol)
    if ack:
        yield Stage("RDMA quiet", "rdma", ack)


def _phase_start(c, local, size, *, first=False):
    protocol = c.threshold_protocol(size)
    if first:
        override = {"allgather": c.startupAllGather, "alltoall": c.startupAlltoAll}
        explicit = override.get(c.collective) or c.startupDelay
        if explicit:
            return explicit
    if local:
        return c.by_protocol("localStartup", protocol, c.startup(protocol))
    if c.detailed:
        return 0
    fallback = c.interNodeStartup or c.interNodeLatency or c.startup(protocol)
    return c.by_protocol("interNodeStartup", protocol, fallback)


def _hierarchy(c, pcie_operation=None, trunk_lanes=16):
    """Follow the per-collective remainder grids in hierarchical-*.cc."""
    d, g = c.dataSize, c.gpusPerNode
    reduce = c.collective in ("allreduce", "reducescatter")
    ar = c.collective == "allreduce"
    dense = c.collective == "alltoall"
    segment = d // g
    shard = d // c.ranks
    local = ceildiv(d, g) if ar else ceildiv(d, c.ranks)
    launch_size = d if ar else segment if reduce else shard
    start = _phase_start(c, True, launch_size, first=True)
    extra = 0
    if c.intraNodeAlgorithm == "fullmesh":
        protocol = c.threshold_protocol(segment if reduce else shard)
        extra = (g - 1) * c.by_protocol("fullmeshPerStep", protocol)
    # The four hierarchical injectors set SIMPLE explicitly on the local
    # wire. Startup tables still use the per-phase protocol thresholds.
    if reduce and c.intraNodeAlgorithm == "ring":
        service = local_path(c).train(wire_bytes(c, local * (g - 1), "SIMPLE")).duration
    else:
        service = local_exchange(c, local, "SIMPLE", g)
    label = "reducescatter" if reduce else c.collective
    yield Stage("local " + label, "scaleup", start + extra + service, "SIMPLE", start + extra)
    if reduce:
        compute = _compute(c, "local", segment, c.threshold_protocol(segment))
        if compute:
            yield Stage("local reduction", "compute", compute)
    # AllGather uploads each node's concatenated chunk. AllToAll sends
    # individual rank chunks to every remote peer. Reductions use rails.
    inter_size = shard * g if c.collective == "allgather" else shard
    remote = (
        min(d, (shard + 1) * g, shard * g + d % c.ranks)
        if c.collective == "allgather"
        else ceildiv(d, c.ranks)
    )
    ramp = 0
    if c.interNodeBwRampThreshold and not dense:
        ramp = c.interNodeBwRamp // (1 + inter_size // c.interNodeBwRampThreshold)
    pending = 0
    reuse = 0
    domain, remote_protocol = "scaleout", c.interNodeFabricType
    if pcie_operation:
        domain, remote_protocol = "pcie", pcie_operation
        exchange = pcie_exchange(
            c,
            pcie_operation,
            remote,
            trunk_lanes=trunk_lanes,
            pattern="alltoall" if dense else "aligned",
        )
        service, ack, barrier = exchange.duration_ns, 0, 0
    elif c.detailed:
        service, ack, barrier = remote_phase(c, remote, dense)
    else:
        service, ack, barrier = remote_exchange(c, remote, dense), 0, 0
    for phase in ("reducescatter", "allgather") if ar else (label,):
        start = 0 if pcie_operation else _phase_start(c, False, inter_size) + ramp
        if reuse > start:
            yield Stage("wait for staging space", "rdma", reuse - start)
            pending -= reuse - start
        reuse = barrier
        pending = max(pending - start - service, ack)
        yield Stage("remote " + phase, domain, start + service, remote_protocol, start)
        if phase == "reducescatter":
            compute = _compute(c, "interNode", segment, c.threshold_protocol(segment))
            if compute:
                yield Stage("inter-node reduction", "compute", compute)
                pending -= compute
                reuse -= compute
    if ar:
        # The PCIe example launches two standalone local injectors with
        # the same explicit delay. Network hierarchies apply the override
        # to the first stage only and then use the local startup table.
        start = _phase_start(c, True, segment, first=bool(pcie_operation)) + extra
        service = local_exchange(c, local, "SIMPLE", g)
        yield Stage("local allgather", "scaleup", start + service, "SIMPLE", start)
        pending -= start + service
    if pending > 0:
        yield Stage("RDMA quiet", "rdma", pending)


def _ring_fan(c, path, train):
    """Fan transfers enter on all lanes and forward on one device per hop."""
    n, it = c.ranks, c.p2pIterations
    hops = n // 2
    first = train.flight + train.stalls + path.continuous(train, it)
    if hops <= 1:
        return first
    spacing = path.latency + train.head
    burst = it * train.pieces * train.head
    if c.collective == "incast":
        # The last link either drains a continuous train or waits for
        # the most distant sender to propagate through the ring.
        second = max(first - train.flight, spacing) + path.latency + burst
        return second + (hops - 2) * max(spacing, burst)
    # Only the second hop queues a subset of first-hop traffic. Subsequent
    # hops see successively shorter subsequences of an already paced stream.
    result = 0
    issued = [0, 0]
    free = [0, 0]
    for dest in range(n):
        if dest == c.rootRank:
            continue
        delta = (dest - c.rootRank) % n
        side = int(delta > hops)
        distance = min(delta, n - delta)
        # Count fragments across iterations and peers. The next transfer
        # can start on the first available lane of a partial stripe.
        start = spacing + (issued[side] // path.lanes) * train.head
        issued[side] += train.pieces * it
        if distance == 1:
            service = ceildiv(issued[side], path.lanes) * train.head
            result = max(result, service + train.flight + train.stalls)
        else:
            free[side] = max(free[side], start) + burst
            result = max(result, free[side] + path.latency + (distance - 2) * spacing)
    return result


def _pattern(c):
    local = c.numNodes == 1 or ((c.rootRank + 1) % c.gpusPerNode != 0 and c.collective == "p2p")
    fan = c.collective in ("fanout", "incast")
    if c.collective == "rdma" or (not local and c.detailed):
        yield from transfer(c)
        return
    if local:
        protocol = c.protocol(c.dataSize)
        path = local_path(c)
        domain = "scaleup"
        peers = c.ranks - 1 if fan and c.topology == "switched" else 1
    else:
        protocol = c.interNodeFabricType
        path = remote_path(c)
        domain = "scaleout"
        peers = (c.numNodes - 1) * c.gpusPerNode if fan and path.hops > 1 else 1
    train = path.train(wire_bytes(c, c.dataSize, protocol))
    if not fan and not local and c.gpusPerNode > 1 and c.interNodeTopology in ("rail", "fullmesh"):
        train = proxy_train(c, c.dataSize)
    duration = train.flight + train.stalls + path.continuous(train, peers * c.p2pIterations)
    if fan and (c.local_topology if local else c.interNodeTopology) == "ring":
        duration = _ring_fan(c, path, train)
    if c.collective == "incast" and path.hops > 1 and peers > 1:
        duration += max(0, c.switchArbInterval - train.head)
    yield Stage(c.collective, domain, duration, protocol)


def _stages(c, algorithm):
    if c.dataSize == 0:
        return
    if c.ranks == 1:
        if c.collective in ("broadcast", "reduce"):
            start = startup(c, c.protocol(c.dataSize))
            yield Stage("launch", "startup", start, startup_ns=start)
        return
    if algorithm == "p2p":
        yield from _pattern(c)
    elif algorithm == "hierarchical":
        yield from _hierarchy(c)
    elif algorithm == "ncclring":
        yield from _parallel_ring(c)
    else:
        protocol = c.protocol(c.dataSize // c.ranks or c.dataSize)
        slices = c.numNodes == 1 and c.nccl and protocol == "SIMPLE"
        if c.ringProgress == "slice" and not slices:
            raise ValueError("Slice progress requires a single host and NCCL SIMPLE")
        if c.collective == "alltoall" or algorithm == "fullmesh":
            yield from _flat_exchange(c, algorithm, protocol)
        elif (
            algorithm == "ring"
            and c.collective in ("allreduce", "allgather", "reducescatter")
            and (c.collective != "allreduce" or c.ringProgress == "chunk" or not slices)
        ):
            yield from _ring(c, protocol)
        else:
            yield from pipeline(c, algorithm, protocol)


def estimate(scenario):
    """Evaluate an immutable scenario. Does not require ns-3 or access to a trace."""
    algorithm = _algorithm(scenario)
    if scenario.detailed and (
        algorithm == "tree" or scenario.collective in ("broadcast", "reduce")
    ):
        raise ValueError("Use the packet simulator for Tree or rooted pipelines with detailed RDMA")
    stages = tuple(_stages(scenario, algorithm))
    return Prediction(scenario.collective, algorithm, scenario.ranks, scenario.dataSize, stages)


def pcie_hierarchy(scenario, operation, *, trunk_lanes=16):
    """Local collective phases separated by barrier-synchronized PCIe exchanges.

    Each group has an independent local fabric and one PCIe switch. Cross-group
    traffic traverses the PCIe mesh directly, without a NIC or an RDMA launch.
    """
    c = scenario
    if _algorithm(c) != "hierarchical" or c.detailed:
        raise ValueError("Use a hierarchical collective without RDMA for a PCIe mesh")
    if operation not in ("read", "write") or c.dataSize % c.ranks:
        raise ValueError("PCIe hierarchy requires read/write and equal rank shards")
    stages = tuple(_hierarchy(c, operation, trunk_lanes)) if c.dataSize else ()
    return Prediction(c.collective, "hierarchical", c.ranks, c.dataSize, stages)


class Surrogate:
    """Reusable simulator-parameter model. predict returns microseconds."""

    def __init__(self, *, protocolConfig=None, **options):
        self._profile = {}
        self._stencil = None
        if protocolConfig:
            self._profile, self._stencil = read_profile(protocolConfig)
        self.scenario = Scenario(**{**parse_flags(options), **self._profile})

    def estimate(self, data_bytes=None, **overrides):
        if data_bytes is not None:
            if "dataSize" in overrides:
                raise ValueError("Supply the data size only once")
            overrides["dataSize"] = data_bytes
        scenario = self.scenario
        if overrides:
            scenario = replace(scenario, **{**parse_flags(overrides), **self._profile})
        if self._stencil is not None:
            return self._stencil.estimate(scenario)
        return estimate(scenario)

    def predict(self, data_bytes=None, **overrides):
        return self.estimate(data_bytes, **overrides).total_us
