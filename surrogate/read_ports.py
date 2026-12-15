# SPDX-License-Identifier: GPL-2.0-only
"""Bounded service schedule for ordered PCIe reads with a shared ingress.

One busy GPU can delay every other GPU behind the same switch input.
PcieFabric::Ordered compares *across* egress queues. A read request can
only leave a switch after earlier reads from that input have left, even
if they have different destinations. Completions for distinct tags may
pass. An aggregate bandwidth or average duty cycle misses this effect.

Collapse symmetric groups to one representative switch, one request
stream and one return stream. Use only service times, ordinal positions
and cumulative credit counts. The schedule has a fixed work limit and
never creates packets, addresses, routes or ns-3 objects.
"""

from collections import deque
from functools import lru_cache
from heapq import heappop, heappush
from itertools import count

from .fabric import ceildiv, ns

_REQUEST, _COMPLETION = range(2)
_UP, _TRUNK, _DOWN = range(3)
_MAX_REQUESTS = 256
_MAX_ENDPOINTS = 32


def ordered_reads(c, size, trunk_lanes, paired, rounds):
    """Duration of all matching-ordinal rotations or None for the train model.

    Model one completion per request. Split completions and small replay
    buffers need a different credit ledger. Keep those on the train path.
    """
    request = c.pcieMrrs
    window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    reads = ceildiv(size, request)
    live = min(reads, c.pcieTags, window // request)
    if (
        request > c.pcieMps
        or c.gpusPerNode > _MAX_ENDPOINTS
        or live > c.pcieQueuePackets
        or live * c.gpusPerNode <= c.pcieQueuePackets
        or c.pcieReplayBufferBytes
        < c.pcieNonPostedHeaderCredits * 24 + c.pcieCompletionHeaderCredits * (request + 20)
    ):
        return None

    # Only the first rotation starts without pending link-layer controls.
    # Sample a second rotation for the subsequent steady state. Once the
    # sample is full, longer trains reuse the same timing observations.
    # Keep the final short completion in the sample. Its departure time
    # sets the phase of outstanding ACK and credit timers at the barrier.
    length = min(reads, _MAX_REQUESTS)
    tail = size - request * (reads - 1)
    samples = _sample(c, trunk_lanes, paired, min(rounds, 2), length, tail, live)

    def extrapolate(sample):
        elapsed, span = sample
        measured = length - length // 3
        extra = (span * (reads - length) + measured // 2) // measured
        return elapsed + extra

    return extrapolate(samples[0]) + (rounds - 1) * extrapolate(samples[-1])


@lru_cache(maxsize=256)
def _sample(c, trunk_lanes, paired, rotations, length, tail, live):
    # For opposite peers one trunk direction carries reads *and* responses
    # to reads from the peer. Other offsets use separate directed trunks.
    run = _Schedule(c, length, tail, live)
    edge = c.pcie_rate
    trunk = edge * trunk_lanes / c.pcieLanes
    run.up = [_Port(run, _UP, edge) for _ in range(c.gpusPerNode)]
    run.down = [_Port(run, _DOWN, edge) for _ in range(c.gpusPerNode)]
    reads = _Port(run, _TRUNK, trunk)
    run.trunks = [reads, reads if paired else _Port(run, _TRUNK, trunk)]
    for a, b in [*zip(run.up, run.down, strict=True), run.trunks]:
        a.reverse = b
        b.reverse = a

    result = tuple(run.rotation() for _ in range(rotations))
    # Release any pending ACKs and credit events from the sampled prefix.
    run.events.clear()
    for p in (*run.up, *run.down, *run.trunks):
        p.reverse = p.run = None
    return result


class _Schedule:
    def __init__(self, c, length, tail, live):
        self.c = c
        self.length = length
        self.tail = tail
        self.live = live
        self.now = 0
        self.events = []
        self.sequence = count()
        self.order = deque()

    def schedule(self, when, callback, value=None):
        heappush(self.events, (when, next(self.sequence), callback, value))

    def rotation(self):
        start = self.now
        self.finished = [0] * len(self.up)
        self.completed = 0
        for i, port in enumerate(self.up):
            for j in range(1, min(self.live, self.length) + 1):
                port.push((i, j, _REQUEST))
        total = self.length * len(self.up)
        warm = self.length // 3 * len(self.up)
        mark = None if warm else start
        while self.completed < total:
            self.now, _, func, value = heappop(self.events)
            func(value)
            if self.completed == warm and mark is None:
                mark = self.now
        return self.now - start, self.now - mark

    def delivered(self, item):
        i, j, kind = item
        if kind == _REQUEST:
            self.up[i].push((i, j, _COMPLETION))
        else:
            self.completed += 1
            self.finished[i] += 1
            # Delivery frees one read tag at this ordinal.
            next_read = self.finished[i] + self.live
            if next_read <= self.length:
                self.up[i].push((i, next_read, _REQUEST))


class _Port:
    """Round-robin reservation of one directed port with control priority."""

    def __init__(self, run, tier, rate):
        c = run.c
        self.run = run
        self.tier = tier
        # MRd, full CplD, partial CplD, DLLP.
        sizes = (24, c.pcieMrrs + 20, 4 * ceildiv(run.tail, 4) + 20, 8)
        self.service = tuple(max(1, ns(b, rate)) for b in sizes)
        self.available = [
            c.pcieNonPostedHeaderCredits,
            min(c.pcieCompletionHeaderCredits, c.pcieCompletionDataCredits // (c.pcieMrrs // 16)),
        ]
        self.preferred = _REQUEST
        self.busy = False
        self.wake = 0
        self.queue = (deque(), deque())
        self.waiting = deque()
        self.controls = deque()
        self.returned = [0, 0]
        self.ack_count = self.ack_generation = 0

    def push(self, item, previous=None):
        run = self.run
        ready = run.now + (run.c.pcieSwitchLatencyNs if previous else 0)
        entry = (ready, item, previous)
        if len(self.queue[0]) + len(self.queue[1]) >= run.c.pcieQueuePackets:
            self.waiting.append(entry)
        else:
            self.queue[item[2]].append(entry)
        self.reserve()

    def release(self, kind):
        # A switch holds the incoming credit until forwarding begins.
        if not any(self.returned):
            run = self.run
            run.schedule(run.now + run.c.pcieCreditUpdateNs, self.update)
        self.returned[kind] += 1

    def update(self, _):
        for kind, value in enumerate(self.returned):
            if value:
                self.reverse.controls.append((kind, value))
                self.returned[kind] = 0
        self.reverse.reserve()

    def ack(self, generation):
        if self.ack_generation == generation:
            self.ack_count = 0
            self.ack_generation += 1
            self.reverse.controls.append(None)
            self.reverse.reserve()

    def grant(self, delta):
        kind, value = delta
        self.available[kind] += value
        self.reserve()

    def receive(self, item):
        run = self.run
        self.ack_count += 1
        if self.ack_count >= run.c.pcieAckEvery:
            self.ack(self.ack_generation)
        elif self.ack_count == 1:
            run.schedule(run.now + run.c.pcieAckDelayNs, self.ack, self.ack_generation)

        i, _, kind = item
        if self.tier == _UP:
            run.trunks[kind].push(item, self)
        elif self.tier == _TRUNK:
            if kind == _REQUEST:
                run.order.append(item)
            run.down[i].push(item, self)
        else:
            self.release(kind)
            run.schedule(run.now, run.delivered, item)

    def restart(self, when):
        if self.wake == when:
            self.wake = 0
            self.reserve()

    def free(self, _):
        self.busy = False
        self.reserve()

    def reserve(self):
        if self.busy:
            return
        run = self.run
        if self.controls:
            credit = self.controls.popleft()
            self.busy = True
            end = run.now + self.service[3]
            run.schedule(end, self.free)
            if credit:
                run.schedule(end + run.c.pcieLinkLatencyNs, self.reverse.grant, credit)
            return

        earliest = None
        for kind in (self.preferred, 1 - self.preferred):
            queue = self.queue[kind]
            if not queue:
                continue
            ready, item, previous = queue[0]
            if ready > run.now:
                earliest = ready if earliest is None else min(ready, earliest)
                continue
            if not self.available[kind]:
                continue
            ordered = self.tier == _DOWN and kind == _REQUEST
            if ordered and run.order[0] != item:
                continue
            queue.popleft()
            if self.waiting:
                entry = self.waiting.popleft()
                self.queue[entry[1][2]].append(entry)
            self.available[kind] -= 1
            self.preferred = 1 - kind
            self.busy = True
            if previous:
                previous.release(kind)
            last = kind == _COMPLETION and item[1] == run.length
            end = run.now + self.service[2 if last else kind]
            run.schedule(end, self.free)
            run.schedule(end + run.c.pcieLinkLatencyNs, self.receive, item)
            if ordered:
                run.order.popleft()
                if run.order:
                    run.down[run.order[0][0]].reserve()
            return

        if earliest is not None and earliest != self.wake:
            self.wake = earliest
            run.schedule(earliest, self.restart, earliest)
