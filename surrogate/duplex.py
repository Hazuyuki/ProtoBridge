# SPDX-License-Identifier: GPL-2.0-only
"""Link reservations for rings and bounded switch models for Ring and Tree.

An otherwise regular reduction can send one short tail a tick earlier than
its neighbours. The resulting credits reach the switch mixed with the return
data. Round-robin egress can then put successive bursts on a busy port.
On a rotating ring an incomplete stripe can also shift the next port.
"""

from heapq import heappop, heappush
from itertools import count

from .fabric import ceildiv, ns, wire_bytes


class RingPorts:
    """Local transmit availability for a multi-host ring.

    A bulk send leaves some lanes free a serialization interval earlier
    when the last stripe is partial. Record the spray cursor across sends,
    including any change in the device set at a host boundary.
    """

    def __init__(self, path, ranks, passes, local, proxy):
        self.width = min(path.lanes, path.credits) if path.credits else path.lanes
        self.proxy_width = self.width if path.hops == 1 else 1
        self.offset = [0] * ranks
        # With direct links the two directions have different transmit
        # devices. A switched host reuses the same uplink in both phases.
        self.count = passes if path.hops == 1 else 1
        # Keep one time per port for balanced stripes. Only split out
        # individual lanes for a short last stripe or a proxy on device 0.
        uneven = local.pieces % self.width != 0
        if proxy:
            uneven |= self.proxy_width == 1 or proxy.pieces % self.width != 0
        self.split = 1 < self.width <= 256 and uneven
        if self.split:
            self.free = [[[0] * self.width for _ in range(ranks)] for _ in range(self.count)]
        else:
            self.free = [[0] * ranks for _ in range(self.count)]

    def issue(self, now, src, phase, train, *, forwarded=False):
        """Return the effective start, i.e. last departure minus idle service."""
        ports = self.free[phase % self.count]
        if not self.split:
            begin = max(now, ports[src])
            ports[src] = begin + train.service
            return begin
        lanes = self.proxy_width if forwarded else self.width
        full, tail = divmod(train.pieces, lanes)
        free = ports[src]
        end = 0
        for i in range(min(lanes, train.pieces)):
            device = (self.offset[src] + i) % lanes
            service = min(train.service, train.head * (full + (i < tail)))
            free[device] = max(now, free[device]) + service
            end = max(end, free[device])
        self.offset[src] = (self.offset[src] + train.pieces) % lanes
        return end - train.service


def _runs(ports, start, width):
    """Group adjacent lanes with identical availability, wrapping at the end."""
    size = len(ports)
    first = start
    for i in range(1, width + 1):
        last = (start + i) % size
        if i == width or ports[first] != ports[last]:
            yield first, (last - first) % size or size
            first = last


def _book(ports, first, width, now, service, tick=0):
    """Reserve a group of adjacent lanes sharing the same start time."""
    for start, n in _runs(ports, first, width):
        begin = max(ports[start], tick) if ports[start] > now else now
        end = begin + service
        for lane in range(start, start + n):
            ports[lane % len(ports)] = end
        yield begin, end, n


def parallel_ring(c, path, wire, train, channels, steps, compute):
    """Symmetric single-host ring with channels sharing a spray cursor.

    Full waves advance at the slower of the channel cycle and port service.
    For incomplete waves on a switch, reverse credits can shift the next
    destination port. Evaluate a bounded prefix on one representative rank,
    coalescing simultaneous lanes, then extend its average step interval.
    """
    serial = path.continuous(train, channels * steps)
    chain = (steps - 1) * (train.duration + compute) + path.continuous(train, channels)
    estimate = max(serial, chain) + train.flight + train.stalls
    lanes = path.lanes
    # Charge an exposed arbitration interval only for short fragments.
    # A zero-tick credit followed by a single tick of data has no
    # intermediate busy tick. Use the train estimate for that limit.
    if train.head <= 1 and ns(41, path.gbps) == 0:
        return estimate
    interval = c.switchArbInterval if train.head < c.switchArbInterval else 0
    if (
        path.hops != 2
        or channels == 1
        or not 2 <= lanes <= 256
        or path.coding
        or train.stalls
        or (train.pieces % lanes == 0 and not interval)
    ):
        return estimate
    # Bound the work independently of bytes, number of GPUs and steps.
    sampled = min(steps, 1024 // (channels * ceildiv(train.pieces, lanes)))
    if sampled < 2:
        return estimate
    tx = [0] * lanes
    rx = [0] * lanes
    cursor = [0, 0]  # bulk send and return credits have independent cursors
    receive = tick = queued = 0
    events = []
    order = count()
    left = {}
    times = [0] * sampled
    body = ceildiv(wire, train.pieces)
    tail = wire - (train.pieces - 1) * body

    def send(now, width, size, key):
        side = int(key is None)
        service = ns(size + 41, path.gbps)
        forward = ns(size + 39, path.gbps)
        while width:
            n = min(width, lanes)
            for start, end, group in _book(tx, cursor[side], n, now, service):
                heappush(events, (end + path.latency, start, next(order), group, forward, key))
            cursor[side] = (cursor[side] + n) % lanes
            width -= n

    def issue(now, step):
        key = (step, next(order))
        left[key] = train.pieces
        send(now, train.pieces - 1, body, key)
        send(now, 1, tail, key)

    for _ in range(channels):
        issue(0, 0)
    while events:
        now, _, _, width, service, key = heappop(events)
        if not width:
            issue(now, key)
        elif service is not None:
            if interval and now >= tick:
                tick = now + interval if queued <= now else queued
            for start, end, group in _book(rx, receive, width, now, service, tick):
                queued = max(queued, start)
                if key is not None:
                    arrival = end + path.switch + path.latency
                    heappush(events, (arrival, start, next(order), group, None, key))
            receive = (receive + width) % lanes
        else:
            send(now, width, 0, None)
            left[key] -= width
            if not left[key]:
                del left[key]
                step = key[0]
                times[step] = now
                if step + 1 < sampled:
                    # NcclRingAllReduce schedules the next step after
                    # processing all credits at this instant.
                    heappush(events, (now + compute, now, next(order), 0, None, step + 1))
    if sampled == steps:
        return times[-1]
    period = (times[-1] - times[0]) / (sampled - 1)
    return times[-1] + round((steps - sampled) * period)


def tree_duplex(c, path, protocol, groups, chunk, window, estimate):
    """Evaluate at most 256 stripes, treating equal lanes as one burst.

    At each hop a channel group can start the next chunk when the previous
    hop delivers it and a FIFO slot is available. The regular bandwidth
    model covers the remaining steady state, if any.
    """
    lanes = path.lanes
    if (
        path.hops != 2
        or not 2 <= lanes <= 256
        or path.coding
        or c.swOverheadPerByte
        or c.perStepSwOverhead
        or c.ranks != 2
        or c.numNodes != 1
    ):
        return estimate
    rate = path.gbps

    def skewed(size):
        wire = wire_bytes(c, size, protocol)
        body = ceildiv(wire, lanes)
        tail = wire - (lanes - 1) * body
        return tail > 0 and ns(body + 41, rate) != ns(tail + 41, rate)

    body = ceildiv(wire_bytes(c, chunk, protocol), lanes)
    if (
        body > path.bulk
        or path.credits < lanes * window
        or not (skewed(chunk) or any(skewed(size % chunk) for size, _ in groups if size % chunk))
    ):
        return estimate
    bound = 256 // sum(width for _, width in groups)
    if bound < window:
        return estimate
    chunks = [min(bound, ceildiv(size, chunk)) for size, _ in groups]
    if sum(chunks) < 2:
        return estimate

    ingress = [[0] * lanes for _ in range(2)]
    egress = [[0] * lanes for _ in range(2)]
    cursor = [0, 0]
    credits = [0, 0]
    delivered = [[0] * len(groups) for _ in range(2)]
    left = {}
    events = []
    order = count()

    def reserve(now, side, base, width, payload, key):
        tx, forward = ns(payload + 41, rate), ns(payload + 39, rate)
        for begin, latest, n in _book(ingress[side], base, width, now, tx):
            heappush(events, (latest + path.latency, begin, next(order), side, n, forward, key))

    def issue(now, side, group, index):
        size, width = groups[group]
        amount = wire_bytes(c, min(size - index * chunk, chunk), protocol)
        part = ceildiv(amount, lanes)
        used = ceildiv(amount, part)
        key = side, group, index
        left[key] = width * used
        for _ in range(width):
            reserve(now, side, 0, used - 1, part, key)
            reserve(now, side, used - 1, 1, amount - (used - 1) * part, key)

    for group, length in enumerate(chunks):
        for index in range(min(length, window)):
            issue(0, 0, group, index)

    elapsed = 0
    while events:
        now, _, _, side, width, service, key = heappop(events)
        if service is not None:
            for begin, end, n in _book(egress[side], cursor[side], width, now, service):
                if key is not None:
                    arrival = end + path.latency + path.switch
                    heappush(events, (arrival, begin, next(order), side, n, None, key))
            cursor[side] = (cursor[side] + width) % lanes
            continue

        # Credits are issued before the receiver advances the Tree FIFO.
        elapsed = now
        reverse = 1 - side
        reserve(now, reverse, credits[reverse], width, 0, None)
        credits[reverse] = (credits[reverse] + width) % lanes
        left[key] -= width
        _, group, _ = key
        i = delivered[side][group]
        while i < chunks[group] and left.get((side, group, i)) == 0:
            if i + window < chunks[group] and (not side or delivered[0][group] > i + window):
                issue(now, side, group, i + window)
            if not side and delivered[1][group] + window > i:
                issue(now, 1, group, i)
            i += 1
        delivered[side][group] = i
    remaining = sum(max(0, size - bound * chunk) * width for size, width in groups)
    return max(estimate, elapsed + round(remaining * ns(body + 41, rate) / chunk))
