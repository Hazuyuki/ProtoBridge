# SPDX-License-Identifier: GPL-2.0-only
"""Ring boundaries with detailed RDMA submission.

A rotated channel crosses the host boundary at a different GPU. This
determines which local links, host memory and PCIe ports contend. Collapse
equivalent hosts, and schedule whole work requests for the finite pools.
"""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from heapq import heappop, heappush
from itertools import count

from . import rdma
from .fabric import Train, ceildiv, local_path, ns, wire_bytes
from .multiring import RingPorts, mixed_ring
from .pcie import pcie_transfer
from .ring_ports import ring_windows
from .staging import MAX_REQUESTS, MAX_REQUESTS_PER_RANK, _controls


def _relay(c, size, lanes):
    """Additional local DATA and ACK hops for a change of ordinal."""
    if c.gpusPerNode == 1 or c.interNodeTopology not in ("rail", "fullmesh"):
        return None, 0
    path = local_path(c)
    pieces, _, _, wire, last = rdma._fragments(c, size, False, lanes)
    head = ns(wire + 41, path.gbps)
    flight = path.fixed + (path.hops - 1) * ns(wire + 39, path.gbps, switch=True)
    service = ceildiv(pieces, lanes) * head
    if (pieces - 1) % lanes == 0:
        service += ns(last + 41, path.gbps) - head
    ack = path.fixed + ns(41, path.gbps) + (path.hops - 1) * ns(39, path.gbps, switch=True)
    return Train(pieces, head, service, flight), ack


def _read_traffic(c, size, lanes):
    """MRds and reverse data-link control traffic on a busy NIC port."""
    pieces, span, tail, _, _ = rdma._fragments(c, size, False, lanes)
    address = c.rdmaLocalAddress
    full = pieces - 1
    # Each fragment starts a separate DMA. Bound the number of sampled
    # page offsets independently of the size, just as in rdma._stream.
    samples = min(16, full)
    requests = 0
    for i in range(samples):
        offset = (address + (i * full // samples) * span) % 4096
        requests += rdma._dma(c, True, span, offset, True).read_requests
    requests = round(requests * full / max(1, samples))
    requests += rdma._dma(c, True, tail, (address + full * span) % 4096, True).read_requests
    return requests * max(1, ns(24, c.pcie_rate)) + _controls(c, size)


def _read_delay(c, size, channels, steps, interval, flow, traffic):
    """Approximate non-posted read stalls on a bidirectional NIC.

    An incoming MWr and an outgoing MRd use the same physical direction.
    Older posted writes can delay recycling tags even when the opposite
    direction has spare capacity. Only requests beyond the initially open
    window see this delay. Account for time when the next read is limited
    by a slower trunk instead.
    """
    g = c.gpusPerNode
    spines = g
    if c.interNodeTopology == "host":
        spines = 1
    elif c.interNodeTopology == "leafspine":
        spines = c.interNodeSpines or g
    wire = ceildiv(channels, spines) * flow.network
    pace = max(interval, wire, flow.source, flow.sink, 1)
    free = max(0, pace - flow.sink)
    window = min(c.pcieTags * c.pcieMrrs, c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    refill = max(0, size - window) / size
    # Share the wait between control traffic and available slots.
    busy = traffic / (traffic + free)
    blocked = flow.source * refill * busy * (flow.source / pace)
    # With all boundaries active there is no NIC that only injects
    # writes. A pause also throttles incoming traffic around the ring.
    if channels == g:
        blocked /= channels
    delay = max(0, traffic - free, blocked - max(0, wire - flow.source))
    return round((steps - 1) * delay)


class _Window:
    """Outstanding work per requester and peer, including the return path."""

    def __init__(self, c, slots, wire, ack):
        self.peers = min(2, c.numNodes - 1)
        self.slots = slots
        self.wire = wire
        self.ack = ack
        self.release = defaultdict(deque)
        self.quiet = 0

    def next_issue(self, now, src, phase):
        queue = self.release[src, phase % self.peers]
        while queue and queue[0] <= now:
            queue.popleft()
        return queue[0] if len(queue) == self.slots else now

    def observe(self, end, src, phase):
        self.release[src, phase % self.peers].append(end + self.ack)
        self.quiet = max(self.quiet, end + self.ack)

    def remaining(self, now):
        return tuple(
            (key, tuple(t - now for t in queue if t > now))
            for key, queue in self.release.items()
            if queue and queue[-1] > now
        )


def detailed_ring(c, size, local, passes, overhead, channels=1, reverse=True):
    """Return time to receive the last shard and the remaining CQ wait."""
    g = c.gpusPerNode
    steps = passes * (c.ranks - 1)
    proxy = g > 1 and c.interNodeTopology in ("rail", "fullmesh")
    lanes = c.numLanes if proxy and c.intraNodeTopology == "fullmesh" else 1
    staged = c.rdmaDataPath == "staged"
    unit = min(size, c.rdmaStagingChunkBytes) if staged else size
    chunks = ceildiv(size, unit)
    if staged:
        budget = MAX_REQUESTS // (steps * channels)
        args = passes, overhead, channels, reverse, lanes
        if chunks <= min(MAX_REQUESTS_PER_RANK, budget):
            return _StagedRing(c, local, *args).run(size, unit)
        if budget >= 24:
            return _extend_staged(c, size, unit, budget, args)

    flow = rdma.batch(c, size, 1, "write", lanes=lanes)
    relay, back = _relay(c, size, lanes)
    if not reverse and not staged and channels > 1 and c.pcieModel == "tlp":
        times = ring_windows(c, size, local, steps, overhead, channels, flow, relay, back, lanes)
        if times is not None:
            return times
    ready, ack = flow.ready, flow.ack + back
    service = min(ready, flow.service)
    traffic = 0
    if staged:
        # Very long trains use the steady service rates of the bulk
        # model. Bound the cost even when the staging chunk is tiny.
        if c.pcieModel == "tlp" and c.pcieTopology == "switch":
            host = replace(c, gpusPerNode=channels, numNodes=2)
            shared, _ = rdma._shared_bus(host, size, 1, 1)
            service += max(0, shared - ready)
            ready = max(ready, shared)
    elif channels > 1 and c.pcieModel == "tlp":
        traffic = _read_traffic(c, size, lanes)
        if c.pcieTopology == "switch" and c.rdmaDataPath == "host":
            # Every active ordinal contributes an ingress to the same
            # root. Full duplex permits reads and writes to overlap.
            shared = channels * max(flow.source, flow.sink + traffic)
            ready += max(0, shared - service)
            service = max(service, shared)
            traffic = 0
    if relay:
        ready += relay.flight + relay.head + max(0, relay.service - service)
        service = max(service, relay.service)
    if c.rdmaDataPath != "gpudirect":
        host = max(ns(size, c.rdmaHostReadGbps), ns(size, c.rdmaHostWriteGbps))
        service = max(service, channels * host * (2 if staged else 1))
    # A requester cannot exceed the number of outstanding work requests.
    slots = rdma._outstanding(c, "write", rdma._submission(c, chunks)[3])
    if staged:
        slots = min(slots, c.rdmaStagingBufferBytes // unit)
    window = _Window(c, slots, flow.network, ack)
    ready = max(ready, service)
    remote = Train(1, flow.first_tx, service, ready - service)
    duration = mixed_ring(
        c, local, remote, passes, overhead, channels, reverse, relay=relay, window=window
    )
    ack = max(0, window.quiet - duration)
    if traffic:
        # Dependency pacing can keep the local ports idle. Use the
        # measured separation of the analytical train schedule as well
        # as the steady demand at a boundary GPU.
        interval = max(
            (duration - ready) / (steps - 1),
            (channels - 1) * local.service + (relay.service if relay else 0),
            (ready + (g - 1) * local.duration) / g,
        )
        duration += _read_delay(c, size, channels, steps, interval, flow, traffic)
    return duration, ack


def _extend_staged(c, size, unit, budget, args):
    """Sample two shorter shards with the same tail and pool alignment.

    The second sample includes more pool reuse cycles. Their difference
    excludes the common pipeline fill, last partial chunk and drain.
    """
    full, tail = divmod(size, unit)
    limit = min(64, (budget - 2) * 2 // 3)
    period = c.rdmaStagingBufferBytes // unit
    if 2 * period > limit:
        period = 1  # Cannot fit two aligned releases in the sample.
    late = limit - (limit - full) % period
    early = late - ceildiv(late, 2 * period) * period
    if not early:
        early = late // 2
    path = local_path(c)

    def sample(count):
        amount = count * unit + tail
        local = path.train(wire_bytes(c, amount, c.protocol(size)))
        return _StagedRing(c, local, *args).run(amount, unit)

    start, _ = sample(early)
    end, quiet = sample(late)
    extra = round(max(0, end - start) * (full - late) / (late - early))
    return end + extra, quiet


@dataclass(frozen=True)
class _Cost:
    size: int
    upload: int
    download: int
    host_read: int
    host_write: int
    request: int
    controls: int
    source: int
    sink: int
    wire: int
    flight: int
    relay: Train | None
    back: int


@dataclass
class _Shard:
    src: int
    dst: int
    channel: int
    step: int
    remaining: int


class _StagedRing:
    """Track the source and destination pools separately on each GPU.

    A chunk leaves source staging on CQ observation, but can advance the
    next ring step only after the receiving GPU has finished its H2D.
    The two events can occur in either order.
    """

    def __init__(self, c, local, passes, overhead, channels, reverse, lanes):
        self.c = c
        self.path = local_path(c)
        self.local = local
        self.g = g = c.gpusPerNode
        self.passes = passes
        self.steps = passes * (c.ranks - 1)
        self.overhead = overhead
        self.channels = channels
        self.reverse = reverse
        self.lanes = lanes
        self.capacity = c.rdmaStagingBufferBytes
        self.tlp = c.pcieModel == "tlp"
        self.shared = self.tlp and c.pcieTopology == "switch"
        self.events = []
        self.order = count()
        self.ready = self.quiet = 0
        self.source = [0] * g
        self.destination = [0] * g
        self.waiting = [deque() for _ in range(g)]
        self.incoming = [deque() for _ in range(g)]
        self.staged = [deque() for _ in range(g)]
        self.occupied = [0] * g
        self.completed = [deque() for _ in range(g)]
        self.up = self.down = 0
        self.upload = [0] * g
        self.download = [0] * g
        self.issue = [0] * g
        self.read = [0] * g
        self.outgoing = [deque() for _ in range(g)]
        self.write = [0] * g
        self.send = [0] * g
        self.last_tx = [0] * g
        self.receive = [0] * g
        self.local_arrival = [0] * g
        self.trunk = {}

    def _cost(self, size, chunks):
        c = self.c
        flow, _ = rdma._work(c, size, "write", chunks, lanes=self.lanes)
        upload = rdma._copy(c, size, False)
        download = rdma._copy(c, size, True)
        flight = flow.ready - upload - download - self.submit
        flight -= max(flow.source, flow.network, flow.sink)
        relay, back = _relay(c, size, self.lanes)
        if relay:
            flight += relay.flight + relay.head

        # The GPU copy engines and the NIC can run concurrently, but
        # share the same host memory resources or switch-to-root link.
        host_read = ns(size, c.rdmaHostReadGbps)
        host_write = ns(size, c.rdmaHostWriteGbps)
        request = controls = 0
        if self.shared:
            transfer = pcie_transfer(c, "read", size, host=True)
            host_read = transfer.service_ns
            host_write = pcie_transfer(c, "write", size, host=True).service_ns
            request = transfer.read_requests * max(1, ns(24, c.pcie_rate))
            controls = _controls(c, size)
        return _Cost(
            size,
            upload,
            download,
            host_read,
            host_write,
            request,
            controls,
            flow.source,
            flow.sink,
            flow.network,
            max(0, flight),
            relay,
            back,
        )

    def _at(self, now, action, *args):
        heappush(self.events, (now, next(self.order), action, args))

    def _advance(self, now, src, channel, step):
        if step == self.steps:
            self.ready = max(self.ready, now)
            return
        reverse = self.reverse and step >= self.c.ranks - 1
        dst = (src + (-1 if reverse else 1)) % self.g
        if (src if reverse else dst) == channel:
            shard = _Shard(src, dst, channel, step, len(self.chunks))
            self.waiting[src].extend((shard, cost) for cost in self.chunks)
            self._upload(now, src)
        else:
            start = self.ports.issue(now, src, int(reverse), self.local)
            end = start + self.local.duration
            self.local_arrival[dst] = max(end, self.local_arrival[dst])
            self._next(end, dst, channel, step)

    def _next(self, now, dst, channel, step):
        pause = self.overhead if step + 1 < self.steps else 0
        self._at(now + pause, self._advance, dst, channel, step + 1)

    def _upload(self, now, src):
        while self.waiting[src]:
            shard, w = self.waiting[src][0]
            if self.source[src] + w.size > self.capacity:
                break
            self.source[src] += w.size
            self.waiting[src].popleft()
            start = max(now, self.upload[src])
            if self.shared:
                start = max(start, self.up)
                self.up = start + w.host_write
            else:
                self.up = max(now, self.up) + w.host_write
            self.upload[src] = start + w.upload
            self._at(max(self.upload[src], self.up), self._submit, src, (shard, w))
            if self.shared and self.waiting[src]:
                # Round robin between simultaneous uploads at one root.
                self._at(now, self._upload, src)
                break

    def _submit(self, now, src, entry=None):
        if entry:
            self.staged[src].append(entry)
        while self.staged[src] and self.occupied[src] < self.depth:
            shard, w = self.staged[src].popleft()
            self.occupied[src] += 1
            # A GPU doorbell cannot pass previously issued D2H writes.
            start = now
            if self.tlp and self.c.rdmaInitiator == "gpu":
                start = max(start, self.upload[src])
            if self.shared:
                # Interleaved streams complete together at the end of
                # the current group, before the next upload wave.
                start = max(start, min(self.up, start + (self.channels - 1) * w.host_write))
            start = max(start + self.submit, self.issue[src])
            self.issue[src] = start + self.gap
            self.outgoing[src].append((start, shard, w))
            if len(self.outgoing[src]) == 1:
                self._at(max(start, self.read[src]), self._read, src)

    def _read(self, now, src):
        # Only reserve the head. This lets writes use the port between
        # two read requests and preserves FIFO order on simultaneous sends.
        requested, shard, w = self.outgoing[src].popleft()
        start = now
        if self.tlp:
            # A sparse incoming stream on a private port leaves gaps
            # for MRds. A busy posted queue must first make progress.
            if self.shared or w.wire <= w.sink:
                start = max(start, self.write[src])
            # A GPU can issue another copy during the WQE fetch. Only
            # a still arriving WQE competes with it, not a queued one.
            if self.c.rdmaInitiator == "gpu" and now == requested:
                start = max(start, self.upload[src])
        if self.shared:
            self.up = max(self.up, start) + w.request
            start = max(start, self.down)
            self.down = start + w.source + w.controls
        else:
            self.down = max(self.down, now) + w.host_read
        self.read[src] = start + w.source
        if self.outgoing[src]:
            self._at(max(self.read[src], self.outgoing[src][0][0]), self._read, src)
        self._at(max(start, self.down - w.source), self._network, shard, w)

    def _network(self, now, shard, w):
        src, dst = shard.src, shard.dst
        phase = int(self.reverse and shard.step >= self.c.ranks - 1)
        start = max(now, self.send[src])
        if w.relay:
            start = max(start, self.ports.issue(now, src, phase, w.relay, forwarded=True))
        self.send[src] = start + w.wire
        # The transmit reservations use the start of the DMA train as
        # their origin. An ACK sees the physical departure, including
        # serialization of the first read.
        head = min(w.source, self.c.rdmaMtu * w.source // w.size)
        self.last_tx[src] = self.send[src] + head
        topology = self.c.interNodeTopology
        if topology in ("host", "leafspine"):
            port = (
                phase % (self.c.numNodes - 1)
                if topology == "host"
                else dst % (self.c.interNodeSpines or self.g)
            )
            start = max(start, self.trunk.get(port, 0))
            self.trunk[port] = start + w.wire
        service = max(w.wire, w.relay.service if w.relay else 0)
        end = max(now + w.source, start + service) + w.flight
        head = end - max(w.source, service)
        self._at(max(self.receive[dst], head), self._store, dst, (shard, w, end))
        self.receive[dst] = max(self.receive[dst], head)

    def _store(self, now, dst, entry=None):
        if entry:
            self.incoming[dst].append(entry)
        while self.incoming[dst]:
            shard, w, end = self.incoming[dst][0]
            if self.destination[dst] + w.size > self.capacity:
                break
            self.incoming[dst].popleft()
            self.destination[dst] += w.size
            start = max(now, self.write[dst])
            if self.shared:
                start = max(start, self.up)
                self.up = start + w.sink + w.controls
            else:
                self.up = max(self.up, now) + w.host_write
            done = max(end, start + w.sink, self.up)
            self.write[dst] = done
            self._at(done, self._response, shard, w)

    def _response(self, now, shard, w):
        src, dst = shard.src, shard.dst
        back = now + w.back
        if not w.relay or self.g == 2:
            back = max(back, self.last_tx[dst])
        if w.relay and (self.path.hops == 2 or self.g == 2):
            # ACKs may queue behind a local transfer on the same port.
            back = max(back, self.local_arrival[src])
        self._at(back + self.ack, self._complete, src, w.size)
        start = max(now, self.download[dst])
        if self.tlp:
            start = max(start, self.upload[dst])
        if self.shared:
            start = max(start, self.down)
            self.up = max(now, self.up) + w.request
            self.down = start + w.host_read + w.controls
        else:
            self.down = max(now, self.down) + w.host_read
        self.download[dst] = start + w.download
        self._at(max(self.download[dst], self.down), self._deliver, shard, w)

    def _complete(self, now, src, size):
        batch = self.completed[src]
        batch.append(size)
        if len(batch) >= min(self.c.rdmaCqModeration, self.occupied[src]):
            self.quiet = max(self.quiet, now)
            self.occupied[src] -= len(batch)
            self.source[src] -= sum(batch)
            batch.clear()
            self._submit(now, src)
            self._upload(now, src)

    def _deliver(self, now, shard, w):
        self.destination[shard.dst] -= w.size
        self._store(now, shard.dst)
        shard.remaining -= 1
        if not shard.remaining:
            self._next(now, shard.dst, shard.channel, shard.step)

    def run(self, size, unit):
        chunks = ceildiv(size, unit)
        self.submit, cq, self.gap, qps = rdma._submission(self.c, chunks)
        self.depth = rdma._outstanding(self.c, "write", qps)
        self.ack = rdma._control(self.c) + cq
        full = self._cost(unit, chunks)
        self.chunks = [full] * (size // unit)
        if size % unit:
            self.chunks.append(self._cost(size % unit, chunks))
        self.ports = RingPorts(self.path, self.g, self.passes, self.local, full.relay)
        for src in range(self.g):
            for channel in range(self.channels):
                self._at(0, self._advance, src, channel, 0)
        while self.events:
            now, _, action, args = heappop(self.events)
            action(now, *args)
        return self.ready, max(0, self.quiet - self.ready)
