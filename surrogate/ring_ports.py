# SPDX-License-Identifier: GPL-2.0-only
"""Bounded DMA windows on rotated multi-host rings.

An ordinal can receive posted writes while reading its own next shard.
A waiting read may lose access to the NIC for much longer than one DMA.
Follow this feedback on a representative host, collapsing data-link
traffic, completions, posted writes and link hops into service intervals.
"""

from collections import deque
from dataclasses import dataclass, replace
from heapq import heappop, heappush
from itertools import count
from math import ceil

from . import rdma
from .fabric import Train, ceildiv, local_path, ns, remote_path
from .multiring import RingPorts
from .pcie import _requests

_MAX_GRANTS = 16384
# The last grant describes fetching the work queue entry, before data grants 0..n-1.
_FETCH = -1


@dataclass(frozen=True)
class _Grant:
    """Reads admitted together. A nonnegative fragment releases a network burst."""

    size: int
    tags: int
    request: float
    latency: int
    service: int
    fragment: int = -1


@dataclass(frozen=True)
class _Burst:
    """Network serialization and destination posted-write train for one DMA."""

    wire: int
    flight: int
    count: int
    write: int
    tail: int


def _control(c, service, packets):
    """Mean ACK and flow-update occupancy on the requesting port."""
    slot = max(1, round(service / packets))
    ack = min(c.pcieAckEvery, max(1, ceildiv(c.pcieAckDelayNs, slot)))
    update = max(1, ceildiv(c.pcieCreditUpdateNs, slot))
    return packets * (1 / ack + 1 / update) * max(1, ns(8, c.pcie_rate))


def _shape(c, size, lanes, budget):
    # Group consecutive requests only within one source DMA. Page/word
    # boundaries, the last short fragment and the number of tags matter.
    pieces, span, last, wire, tail = rdma._fragments(c, size, False, lanes)
    if pieces > budget or (c.soTxWindow and pieces > c.soTxWindow):
        return None
    window = min(c.pcieCompletionBufferBytes, c.pcieMaxReadBytes)
    limit = min(c.pcieMrrs, window)
    max_group = min(c.pcieTags, c.pcieQueuePackets, c.pcieNonPostedHeaderCredits, window // limit)
    if c.rdmaWqeBytes > limit or ceildiv(size, limit) > min(_MAX_GRANTS, budget * max_group):
        return None
    route = remote_path(c)
    host = c.rdmaDataPath == "host"
    request_ns = max(1, ns(24, c.pcie_rate))
    fragments = []
    requests = []
    # Count the tag budget explicitly in the scheduler. Remove that bound
    # from the sustained service estimate of a single DMA.
    # Use the simulator's full tag space when measuring service alone.
    open_link = replace(
        c,
        pcieTags=256,
        pcieMaxReadBytes=256 * c.pcieMrrs,
        pcieCompletionBufferBytes=256 * c.pcieMrrs,
    )
    cache = {}
    for index in range(pieces):
        offset = index * span
        amount = last if index + 1 == pieces else span
        length = tail if index + 1 == pieces else wire
        dst = (c.rdmaRemoteAddress + offset) % 4096
        dma = rdma._dma(c, False, amount, dst, host)
        link = ns(length + 41, route.gbps)
        flight = route.fixed + (route.hops - 1) * ns(length + 39, route.gbps, switch=True)
        drain = max(0, dma.duration_ns - dma.service_ns) + c.rdmaDmaWriteNs
        fragments.append(_Burst(link, flight, dma.write_tlps, dma.service_ns, drain))
        parts = []
        src = (c.rdmaLocalAddress + offset) % 4096
        for addr, length, repeats in _requests(src, amount, limit):
            for j in range(repeats):
                # Each read is already confined to one page. Reuse costs
                # at the same alignment to a read completion boundary.
                key = ((addr + j * length) % c.pcieRcb, length)
                if key not in cache:
                    cache[key] = rdma._dma(open_link, True, length, key[0], host)
                parts.append((length, cache[key]))
        requests.append(parts)
    group = ceildiv(sum(map(len, requests)), budget)
    while group <= max_group and sum(ceildiv(len(req), group) for req in requests) > budget:
        group += 1
    if group > max_group:
        return None
    grants = []
    for index, parts in enumerate(requests):
        src = (c.rdmaLocalAddress + index * span) % 4096
        amount = last if index + 1 == pieces else span
        # Distribute the sustained cost of one DMA across its reads. When
        # the byte window itself splits requests sooner than MRRS, keep
        # the service calculated for those individual requests.
        total = sum(t.service_ns for _, t in parts)
        scale = 1
        if limit == c.pcieMrrs:
            full = rdma._dma(open_link, True, amount, src, host)
            scale = full.service_ns / total
        packets = sum(t.completion_tlps for _, t in parts)
        control = _control(c, round(total * scale), packets) / total
        for j in range(0, len(parts), group):
            block = parts[j : j + group]
            first = block[0][1]
            data = sum(length for length, _ in block)
            service = sum(t.service_ns for _, t in block)
            controls = service * control
            service = max(1, round(service * scale))
            last_idx = index if j + group >= len(parts) else -1
            grants.append(
                _Grant(
                    data,
                    len(block),
                    len(block) * request_ns + controls,
                    max(0, first.duration_ns - first.service_ns),
                    service,
                    last_idx,
                )
            )
    wqe = rdma._dma(c, True, c.rdmaWqeBytes, 0, c.rdmaInitiator == "cpu")
    grants.append(_Grant(c.rdmaWqeBytes, 1, request_ns, wqe.duration_ns, 0))
    return grants, fragments


class _Port:
    """One NIC with an outward write queue and returning read data."""

    def __init__(self, ring, rank):
        self.ring = ring
        self.rank = rank
        self.source = (rank - 1) % ring.g
        self.free = self.response = self.wake = 0
        self.work = deque()
        self.outstanding = 0
        self.pending = deque()
        self.admitted = deque()
        self.queued = 0
        self.posts = deque()
        self.submitted = self.sent = 0
        self.windows = []
        self.tags = self.bytes = 0
        self.credits = deque()
        self.previous_read = False
        self.slot = 0

    def launch(self, now, step):
        if self.outstanding == self.ring.depth:
            self.work.append(step)
            return
        self.outstanding += 1
        self.ring.plan(now + self.ring.launch, self.submit, step, _FETCH)

    def release(self, now):
        self.outstanding -= 1
        if self.work:
            self.launch(now, self.work.popleft())

    def submit(self, now, step, index):
        self.pending.append((step, index))
        self.pump(now)

    def _fill(self, now):
        space = self.ring.c.pcieQueuePackets - (self.submitted - self.sent) - self.queued
        if self.free > now and self.slot:
            space -= max(0, ceil((self.free - now) / self.slot) - 1)
        # A tag returns when its read data reaches the NIC. Byte and tag
        # limits are independent. Reserve both on admission.
        while self.windows and self.windows[0][0] <= now:
            _, size, tags = heappop(self.windows)
            self.tags -= tags
            self.bytes -= size
        while self.pending and space > 0:
            step, k = self.pending[0]
            grant = self.ring.grants[k]
            if (
                self.bytes + grant.size > self.ring.window
                or self.tags + grant.tags > self.ring.c.pcieTags
                or grant.tags > space
            ):
                break
            self.bytes += grant.size
            self.tags += grant.tags
            self.queued += grant.tags
            self.admitted.append((self.submitted, step, k))
            if k == _FETCH or k + 1 == len(self.ring.grants) - 1:
                self.pending.popleft()
            else:
                self.pending[0] = (step, k + 1)
            space -= grant.tags

    def receive(self, now, step, index):
        # Record reads admitted before this incoming burst. Later reads
        # cannot overtake it under the fabric's ordered transfer rules.
        if self.pending:
            self._fill(now)
        n = self.ring.bursts[index].count
        self.submitted += n
        self.posts.append((n, step, index))
        self.pump(now)

    def _write(self, now, all_older):
        n, step, index = self.posts[0]
        burst = self.ring.bursts[index]
        take = n if all_older else min(n, self.ring.grants[self.admitted[0][2]].tags)
        self.sent += take
        self.slot = burst.write / burst.count
        self.free = now + max(1, round(self.slot * take))
        if take < n:
            self.posts[0] = (n - take, step, index)
        else:
            self.posts.popleft()
            if index + 1 == len(self.ring.bursts):
                ready = self.free + burst.tail
                ack = ready + self.ring.ack
                self.ring.quiet = max(self.ring.quiet, ack)
                self.ring.plan(ack, self.ring.ports[self.source].release)
                self.ring.advance(ready, self.rank, self.rank, step)
        self.previous_read = False

    def _read(self, now):
        _, step, index = self.admitted.popleft()
        grant = self.ring.grants[index]
        self.queued -= grant.tags
        self.slot = 0
        self.previous_read = True
        # Non-posted link credits return on a separate clock from tags.
        while len(self.credits) + grant.tags > self.ring.c.pcieNonPostedHeaderCredits:
            now = max(now, self.credits.popleft())
        back = now + self.ring.credit_delay
        update = (
            self.credits[-1]
            if self.credits and self.credits[-1] >= back
            else back + self.ring.c.pcieCreditUpdateNs
        )
        self.credits.extend([update] * grant.tags)
        self.free = now + round(grant.request)
        if index == _FETCH:
            end = now + grant.latency
            # Descriptors stored with the payload share its response path.
            if self.ring.shared_fetch:
                end = max(self.response, self.ring.host_next, end)
                self.response = end
            self.ring.plan(end, self.submit, step, 0)
        else:
            end = max(now + grant.latency, self.response, self.ring.host_next) + grant.service
            if self.ring.host_queue_ns:
                self.ring.host_next = max(self.ring.host_next, end - self.ring.host_queue_ns)
            self.response = end
            if grant.fragment >= 0:
                self.ring.plan(
                    end + self.ring.c.rdmaDmaReadNs, self.ring.send, self.rank, step, grant.fragment
                )
        heappush(self.windows, (end, grant.size, grant.tags))

    def _resume(self, when):
        if not self.wake or when < self.wake:
            self.wake = when
            self.ring.plan(when, self._wake)

    def _wake(self, now):
        if self.wake == now:
            self.wake = 0
            self.pump(now)

    def pump(self, now):
        if self.free > now:
            self._resume(self.free)
            return
        self._fill(now)
        # Alternate ready classes, respecting the older posted prefix.
        older = not self.admitted or self.admitted[0][0] > self.sent
        if self.posts and (older or self.previous_read):
            self._write(now, older)
        elif self.admitted:
            self._read(now)
        elif self.pending:
            self._resume(self.windows[0][0])
            return
        else:
            return
        if self.posts or self.admitted or self.pending:
            self._resume(self.free)


class _Ring:
    def __init__(self, c, channels, steps, overhead, local, relay, flow, back, shape):
        self.c, self.channels, self.steps, self.overhead = c, channels, steps, overhead
        self.g = c.gpusPerNode
        self.grants, self.bursts = shape
        self.window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
        self.depth = rdma._outstanding(c, "write", rdma._submission(c, 1)[3])
        self.launch = flow.stages[0].duration_ns - self.grants[_FETCH].latency
        self.ack = flow.ack + back
        self.credit_delay = (
            2 * c.pcieLinkLatencyNs + max(1, ns(24, c.pcie_rate)) + max(1, ns(8, c.pcie_rate))
        )
        if c.pcieTopology == "switch":
            self.credit_delay += c.pcieSwitchLatencyNs
        elif c.rdmaDataPath == "gpudirect":
            self.credit_delay += c.pcieRootLatencyNs
        self.ports = [_Port(self, x) for x in range(self.g)]
        self.local = local
        self.proxy = Train(1, relay.head, relay.head, relay.flight) if relay else None
        self.lanes = RingPorts(local_path(c), self.g, 1, local, self.proxy)
        self.uplinks = [0] * self.g
        if c.interNodeTopology == "host":
            self.uplinks = [0]
        if c.interNodeTopology == "leafspine":
            self.uplinks = [0] * min(self.g, c.interNodeSpines or self.g)
        self.finish = self.quiet = 0
        self.shared_fetch = (c.rdmaInitiator == "cpu") == (c.rdmaDataPath == "host")
        # PcieFabric::IssueResponse takes the front request at the root,
        # even with a separate link per NIC. A full egress can hold up
        # other destinations. Account for one additional TLP on the wire.
        self.host_next = 0
        self.host_queue_ns = 0
        if c.rdmaDataPath == "host":
            self.host_queue_ns = (c.pcieQueuePackets + 1) * max(1, ns(c.pcieMps + 20, c.pcie_rate))
        self.events = []
        self.order = count()

    def plan(self, when, action, *args):
        heappush(self.events, (when, next(self.order), action, args))

    def send(self, now, src, step, index):
        if self.proxy:
            now = self.lanes.issue(now, src, 0, self.proxy, forwarded=True) + self.proxy.duration
        elif len(self.bursts) > 1:
            self.lanes.offset[src] = 0
        dest = (src + 1) % self.g
        lane = dest % len(self.uplinks)
        burst = self.bursts[index]
        self.uplinks[lane] = max(now, self.uplinks[lane]) + burst.wire
        self.plan(self.uplinks[lane] + burst.flight, self.ports[dest].receive, step, index)

    def advance(self, when, rank, channel, step):
        if step + 1 == self.steps:
            self.finish = max(self.finish, when)
        else:
            self.plan(when + self.overhead, self.issue, rank, channel, step + 1)

    def issue(self, now, rank, channel, step):
        peer = (rank + 1) % self.g
        if peer == channel:
            self.ports[rank].launch(now, step)
        else:
            start = self.lanes.issue(now, rank, 0, self.local)
            self.advance(start + self.local.duration, peer, channel, step)

    def run(self):
        for src in range(self.g):
            for chan in range(self.channels):
                self.plan(0, self.issue, src, chan, 0)
        while self.events:
            now, _, action, args = heappop(self.events)
            action(now, *args)
        # Ports point back to this scheduler. Release their queues now.
        self.ports.clear()
        return self.finish, max(0, self.quiet - self.finish)


def ring_windows(c, size, local, steps, overhead, channels, flow, relay, back, lanes):
    """Return last arrival and exposed ACK time, or defer to the bulk model.

    A single transfer per ordinal describes the other hosts by symmetry.
    Limit both local issues and groups of PCIe reads per prediction.
    A shared switch trunk or explicit host DRAM bandwidth needs the
    shared-service model instead.
    """
    if c.rdmaDataPath == "host" and (
        c.pcieTopology == "switch" or c.rdmaHostReadGbps or c.rdmaHostWriteGbps
    ):
        return None
    requests = steps * channels
    if requests * c.gpusPerNode > _MAX_GRANTS:
        return None
    shape = _shape(c, size, lanes, _MAX_GRANTS // requests)
    if shape is None:
        return None
    return _Ring(c, channels, steps, overhead, local, relay, flow, back, shape).run()
