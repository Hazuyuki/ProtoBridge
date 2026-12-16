# SPDX-License-Identifier: GPL-2.0-only
"""Chunk pipelines, SIMPLE FIFO progress and switch-assisted collectives."""

from heapq import heappop, heappush
from itertools import count

from .duplex import stripe_for, switched_slices, tree_duplex
from .fabric import ceildiv, local_path, ns, remote_path, wire_bytes
from .multiring import RingPorts
from .schedule import Stage, ring_overhead, startup


def _quantum(size, scale):
    return min(size, max(64 << 10, min(8 << 20, size // scale)))


def _rooted(c, protocol):
    """One full tensor along an open chain. The slowest edge sets throughput."""
    hops = c.ranks - 1
    chunk = _quantum(c.dataSize, hops * c.rootedRingChunksPerHop)
    local = local_path(c).train(wire_bytes(c, chunk, protocol))
    remote_hops = 0
    if c.numNodes > 1:
        # Broadcast starts at the root, Reduce ends there.
        first = c.rootRank + (c.collective == "reduce")
        remote_hops = c.numNodes - int(first % c.gpusPerNode == 0)
    fill = (hops - remote_hops) * local.duration
    service = local.service if hops > remote_hops else 0
    if remote_hops:
        path = remote_path(c)
        remote = path.train(wire_bytes(c, chunk, c.interNodeFabricType))
        fill += remote_hops * remote.duration
        service = max(service, remote.service)
    if not remote_hops and local.pieces % local_path(c).lanes:
        service = local.head * local.pieces / local_path(c).lanes
    return fill + round((c.dataSize - chunk) * service / chunk)


def _slice_lanes(c, path, steps, first, second, a, b, compute):
    """Retain the transmit cursor across slices and successive ring steps."""
    lanes = path.lanes
    if (
        not 1 <= lanes <= 256
        or path.coding
        or not second
        or (path.hops == 1 and a.pieces % lanes == 0 and b.pieces % lanes == 0)
        or (path.credits and a.pieces + b.pieces > path.credits)
        or steps * (ceildiv(a.pieces, lanes) + ceildiv(b.pieces, lanes)) > 1024
    ):
        return None
    if path.hops == 2:
        first_stripe = stripe_for(path, wire_bytes(c, first, "SIMPLE"), first)
        second_stripe = stripe_for(path, wire_bytes(c, second, "SIMPLE"), second)
        return switched_slices(
            path, c.switchArbInterval, first_stripe, second_stripe, steps, compute
        )
    # Each rank is at the same position. A partially filled stripe
    # can leave lanes free for the next send before the others drain.
    ports = RingPorts(path, 1, 1, a, b)
    issued = left = right = 0
    for step in range(steps):
        issued = max(left, right) + compute if step and compute else max(issued, left)
        left = ports.issue(issued, 0, 0, a) + a.duration
        issued = max(issued, right)
        right = ports.issue(issued, 0, 0, b) + b.duration
    return max(left, right)


def _slices(c):
    """Two slices per chunk, four SIMPLE send slots, a barrier between loops."""
    if c.numNodes > 1:
        raise ValueError("SIMPLE slice progress requires a single node")
    path = local_path(c)
    steps = (c.ranks - 1) * 2
    element = c.ringElementBytes
    step = c.ringBufferBytes // 8 // element * element
    capacity = 4 * step * c.ranks

    def loop(size):
        segment = ceildiv(size, c.ranks)
        alignment = ceildiv(segment, 32 * element) * 16 * element
        first = min(segment, max(alignment, 2 * step // element // 32 * element))
        a = path.train(wire_bytes(c, first, "SIMPLE"))
        b = path.train(wire_bytes(c, segment - first, "SIMPLE"))
        compute = ring_overhead(c, segment)
        duration = _slice_lanes(c, path, steps, first, segment - first, a, b, compute)
        if duration is not None:
            return duration
        # Bulk sends share a spray cursor. Two partial last stripes can
        # occupy one round, e.g. 3 + 3 fragments on 2 lanes take 3 rounds.
        lanes = path.lanes
        end = a.service + b.service
        x, y = a.pieces % lanes, b.pieces % lanes
        if x and y and x + y <= lanes and not (a.stalls or b.stalls):
            end -= min(a.head, b.head)
        ready = max(a.duration, end + b.flight + b.stalls)
        # With two ranks the return credits use the same device as the
        # next send. Other rings have a separate reverse-direction port.
        if c.ranks == 2 and path.hops == 1:
            ready += max(0, a.pieces + b.pieces - 1) * ns(41, path.gbps)
        if compute:
            return steps * ready + (steps - 1) * compute
        # Issue in FIFO order. The next first slice depends on the previous
        # first receipt and the sum of both serialization intervals.
        period = max(a.duration, b.duration, end)
        return ready + (steps - 1) * period

    full, tail = divmod(c.dataSize, capacity)
    return (loop(capacity) * full if full else 0) + (loop(tail) if tail else 0)


def _local_tree(c):
    """NCCL local tree uses a reverse chain followed by a forward chain.

    Equal channel shares advance together. The short group can progress
    independently. Eight outstanding chunks are allowed per hop and group.
    """
    path = local_path(c)
    size = c.dataSize
    hops = 2 * (c.ranks - 1)
    limit = c.treeMaxChannels or 2
    budget = max(1, min(limit, size // (512 * 64)))
    cell = 8192
    share = ceildiv(size, budget * cell) * cell
    count = ceildiv(size, share)
    last = size - share * (count - 1)
    chunk = c.treeSimpleBufferBytes // 8 // 512 * 512
    groups = [(last, count)] if share == last or count == 1 else [(share, count - 1), (last, 1)]
    head = service = total = 0
    for part, channels in groups:
        quantum = min(chunk, part)
        train = path.train(wire_bytes(c, quantum, "SIMPLE"))
        tx = path.continuous(train, channels)
        delay = train.duration + tx - train.service
        pace = quantum * channels * c.swOverheadPerByte
        head = max(head, delay + pace + c.perStepSwOverhead)
        service = max(service, tx, pace)
        total += round(part * max(tx, pace, ceildiv(delay, 8)) / quantum)
    # Interior GPUs forward both halves of the chain on the same uplink.
    # Direct wiring has a dedicated device for each direction.
    elapsed = (hops - 1) * head + total + head - service
    if path.hops > 1 and c.ranks > 2:
        elapsed = max(elapsed, (hops - 2) * head + 2 * total)
    return tree_duplex(c, path, "SIMPLE", groups, chunk, 8, elapsed)


def _spray(c, size, result=False):
    """Collective uploads and partition multicast have separate chunk limits."""
    path = local_path(c)
    if not result and path.lanes == 1 and size <= 500 << 20:
        count = 1
    else:
        limit = (128 << 10) if result else c.sprayChunkSize
        count = max(path.lanes, ceildiv(size, limit))
        if size > 512 << 20:
            balanced = ceildiv(size, (8 << 20) * path.lanes) * path.lanes
            count = min(count, balanced)
    width = ceildiv(size, count)
    return ceildiv(size, width), ns(c.encoded(width) + 41, path.gbps)


def _offload(c, protocol):
    """Switch waits for all contributions before multicasting each partition."""
    gather = c.collective == "allgather"
    size = ceildiv(c.dataSize, c.ranks) if gather else c.dataSize
    lanes = c.linksPerGpu
    wire = size if gather else wire_bytes(c, size, protocol)
    count, tx = _spray(c, wire)
    upload = ceildiv(count, lanes) * tx
    fixed = 2 * (c.latency + c.coding_ns) + c.sharpAggregationDelay
    if gather:
        return fixed + upload + ceildiv(count * min(c.ranks, c.dataSize), lanes) * tx
    partitions = c.nvlsNumPartitions
    if partitions < 2:
        return fixed + upload * 2
    part = wire // partitions
    if not part:
        return fixed + upload * 2
    pieces, service = _spray(c, part, result=True)
    multicast = ceildiv(pieces, lanes) * service
    # First partition starts returning before the rest have arrived.
    first = ceildiv(ceildiv(count, partitions), lanes) * tx
    return fixed + max(first + multicast * partitions, upload + multicast)


def pipeline(c, algorithm, protocol):
    if algorithm in ("nvls", "sharp"):
        start = c.startupDelay or (
            c.startupNVLS if algorithm == "nvls" else c.startup(c.protocol(1))
        )
        if c.collective == "allgather":
            start = c.startupAllGather or start
        protocol = "SIMPLE" if algorithm == "nvls" else c.protocol(c.dataSize)
        duration = _offload(c, protocol)
    elif algorithm == "tree":
        start = startup(c, protocol)
        if c.numNodes == 1 and c.nccl and protocol == "SIMPLE":
            duration = _local_tree(c)
        else:
            duration = _binary_tree(c, protocol)
    else:
        start = startup(c, c.protocol(c.dataSize))
        duration = _slices(c) if c.collective == "allreduce" else _rooted(c, protocol)
    domain = "scaleup" if c.numNodes == 1 else "scaleout"
    yield Stage(algorithm + " " + c.collective, domain, start + duration, protocol, start)


def _tree_route(c, src, dst, size, protocol):
    """Per-port service and forwarding time of one logical tree quantum."""
    g = c.gpusPerNode
    local = c.numNodes == 1 or src // g == dst // g
    path = local_path(c) if local else remote_path(c)
    wire = wire_bytes(c, size, protocol if local else c.interNodeFabricType)
    topology = c.local_topology if local else c.interNodeTopology
    if topology == "ring":
        distance = (dst - src) % c.ranks
        direction = 1 if distance <= c.ranks // 2 else -1
        ports = [
            ("ring", (src + j * direction) % c.ranks, direction)
            for j in range(min(distance, c.ranks - distance))
        ]
    elif path.hops == 1:
        ports = [("pair", src, dst)]
    elif local:
        ports = [("gpu", src), ("gpu-in", dst)]
    else:
        ports = [("nic", src)]
        if topology == "host":
            ports.append(("trunk", src // g, dst // g))
        elif topology == "leafspine":
            spine = (dst % g) % (c.interNodeSpines or g)
            ports.extend([("up", src // g, spine), ("down", spine, dst // g)])
        ports.append(("nic-in", dst))
    train = path.train(wire)
    first = (ports[0], train.service, path.latency + train.stalls + c.coding_ns)
    if path.hops == 1:
        if len(ports) == 1:
            return (first,)
        # The originating rank stripes across lanes. Intermediate ranks
        # forward on a single device. Only the last relay waits for the
        # entire train to drain before the next reduction can start.
        first = (ports[0], train.service, path.latency + train.head - train.service)
        relay = train.pieces * train.head
        through = path.latency + train.head - relay
        return (
            (first,)
            + tuple((p, relay, through) for p in ports[1:-1])
            + ((ports[-1], relay, path.latency),)
        )
    # A steady sequence of quanta shares the endpoint spray cursor.
    # On a multi-fragment hop only the downstream head is charged again.
    service = train.service
    if train.pieces % path.lanes and train.pieces > path.lanes:
        service = round(train.pieces * train.head / path.lanes)
        first = (ports[0], service, path.latency + train.stalls + c.coding_ns)
    extra = (train.flight - path.fixed) // (path.hops - 1)
    return (first,) + tuple(
        (p, service, path.latency + path.switch + extra - service) for p in ports[1:]
    )


def _tree_stripes(c, src, dst, size, protocol):
    """Separate the ring's forwarding device from the unshared source lanes."""
    route = _tree_route(c, src, dst, size, protocol)
    if c.numNodes != 1 or c.topology != "ring" or c.numLanes == 1:
        return ((size, route),)
    train = local_path(c).train(wire_bytes(c, size, protocol))
    if train.pieces < 2:
        return ((size, route),)

    def stripe(port, pieces, first):
        result = [(port, first, c.latency if len(route) == 1 else c.latency + train.head - first)]
        relay = pieces * train.head
        for p, _, _ in route[1:]:
            result.append(
                (p, relay, c.latency if p == route[-1][0] else c.latency + train.head - relay)
            )
        return tuple(result)

    # Transit traffic always uses the logical device (lane zero).
    # Packets on the other lanes can reach the relay while it is busy.
    share = ceildiv(train.pieces, c.numLanes)
    side = train.pieces - share
    bytes_ = ceildiv(size * share, train.pieces)
    port = route[0][0]
    return (
        (bytes_, stripe(port, share, train.service)),
        (size - bytes_, stripe(("source", port), side, ceildiv(side, c.numLanes - 1) * train.head)),
    )


def _binary_tree(c, protocol):
    """The generic tree synchronizes both children before forwarding a chunk.

    A direct mesh has no shared ports. For a contended tree use max-plus
    scheduling over logical chunks. Extrapolate a long steady section from
    a bounded prefix, independent of the number of packets on each hop.
    """
    n, d = c.ranks, c.dataSize
    depth = n.bit_length() - 1
    chunk = _quantum(d, 32 * (n - 1).bit_length())
    direct = (
        c.numNodes == 1 and (c.local_topology == "fullmesh" or (c.topology == "ring" and n <= 3))
    ) or (c.numNodes > 1 and c.gpusPerNode == 1 and c.interNodeTopology == "fullmesh")
    if direct:
        path = local_path(c) if c.numNodes == 1 else remote_path(c)
        wire = wire_bytes(c, chunk, protocol if c.numNodes == 1 else c.interNodeFabricType)
        train = path.train(wire)
        pace = chunk * c.swOverheadPerByte
        fill = 2 * depth * (train.duration + c.perStepSwOverhead + pace)
        # Return credits on the reverse device share it with the downward
        # broadcast. The return port carries one credit per input fragment.
        credits = train.pieces * ns(41, path.gbps)
        return fill + round((d / chunk - 1) * max(train.service + credits, pace))
    length, last = divmod(d, chunk)
    # Bound the number of tree edges in the critical-path calculation.
    if n > 256:
        raise ValueError("Contended binary Tree supports up to 256 ranks")
    width = min(length, 32 * (n - 1).bit_length())
    span = width + int(last != 0)
    routes = {}
    work = []
    order = count()
    free = {}
    issued = {}
    received = {}
    delivered = {}

    def submit(rank, up, i, now):
        size = last if i == width else chunk
        flow = rank, up
        start = max(now, issued.get(flow, now + c.perStepSwOverhead))
        issue = start + c.swOverheadPerByte * size
        issued[flow] = issue
        children = ((rank - 1) // 2,) if up else range(2 * rank + 1, min(n, 2 * rank + 3))
        for other in children:
            key = rank, other, size
            if key not in routes:
                routes[key] = _tree_stripes(c, rank, other, size, protocol)
            for share, route in routes[key]:
                heappush(work, (issue, next(order), route, rank, other, up, share))

    for rank in range(n // 2, n):
        for i in range(span):
            submit(rank, True, i, 0)
    done = [0] * span
    while work:
        now, _, route, src, rank, up, share = heappop(work)
        if route:
            port, tx, flight = route[0]
            end = max(now, free.get(port, 0)) + tx
            free[port] = end
            heappush(work, (end + flight, next(order), route[1:], src, rank, up, share))
            continue
        # PumpUp/PumpDown consume whole chunks of cumulative byte progress,
        # including bytes from a faster lane of a later submission.
        before = delivered.get((src, rank), 0)
        after = before + share
        delivered[src, rank] = after
        complete = span if after == width * chunk + last else after // chunk
        for i in range(before // chunk, complete):
            if up:
                if 2 * rank + 2 < n and (rank, i) not in received:
                    received[rank, i] = now
                else:
                    submit(rank, rank != 0, i, now)
            elif 2 * rank + 1 < n:
                submit(rank, False, i, now)
            else:
                done[i] = max(done[i], now)
    if length > width:
        period = (done[width - 1] - done[width // 2 - 1]) / (width - width // 2)
        return max(done) + round(period * (length - width))
    elapsed = max(done)
    if n == 2 and c.numNodes == 1:
        elapsed = tree_duplex(c, local_path(c), protocol, [(d, 1)], chunk, 33, elapsed)
    return elapsed
