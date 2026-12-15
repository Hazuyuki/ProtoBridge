# SPDX-License-Identifier: GPL-2.0-only
"""Link reservations for rings and bounded switch models for symmetric exchanges.

An otherwise regular reduction can send one short tail a tick earlier than
its neighbours. The resulting credits reach the switch mixed with the return
data. Round-robin egress can then put successive bursts on a busy port.
On a rotating ring an incomplete stripe can also shift the next port.
"""

from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from .fabric import ceildiv, local_path, ns, wire_bytes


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
    if width == len(ports) and ports.count(ports[0]) == width:
        begin = max(ports[0], tick) if ports[0] > now else now
        end = begin + service
        ports[:] = [end] * width
        yield begin, end, width
        return
    for start, n in _runs(ports, first, width):
        begin = max(ports[start], tick) if ports[start] > now else now
        end = begin + service
        for lane in range(start, start + n):
            ports[lane % len(ports)] = end
        yield begin, end, n


@dataclass(frozen=True)
class _Stripe:
    """Lane cursor advance, emitted pieces, and (ingress, egress) service times."""

    advance: int
    pieces: int
    body: tuple
    tail: tuple

    def waves(self, path):
        return ceildiv(self.pieces, path.lanes)


def _stripe(path, wire, payload):
    """Match FabricEndpoint::SendBulkWireTransferSizeImpl including padding."""
    if not payload:
        return _Stripe(0, 0, (), ())
    advance = min(wire, max(path.lanes, ceildiv(wire, path.bulk)))
    body = ceildiv(wire, advance)
    chunks = ceildiv(wire, body)
    # Do not inject a padding-only fragment, but advance the cursor
    # by the original stripe, including the unused lanes.
    pieces = ceildiv(payload, ceildiv(payload, chunks))
    tail = min(body, wire - (pieces - 1) * body)

    def service(b):
        return ns(b + 41, path.gbps), ns(b + 39, path.gbps, switch=True)

    return _Stripe(advance, pieces, service(body), service(tail))


def parallel_ring(c, path, wire, train, channels, steps, compute):
    """Concurrent ring channels with symmetric source and destination loads.

    Full waves advance at the slower of the channel cycle and port service.
    For incomplete waves on a switch, reverse credits can shift the next
    destination port. Sample one representative rank, coalescing simultaneous
    lanes, then extend the average step interval.
    """
    serial = path.continuous(train, channels * steps)
    chain = (steps - 1) * (train.duration + compute) + path.continuous(train, channels)
    estimate = max(serial, chain) + train.flight + train.stalls
    # A zero-tick credit followed by a single tick of data has no
    # intermediate busy tick. Use the train estimate for that limit.
    if train.head <= 1 and ns(41, path.gbps) == 0:
        return estimate
    interval = c.switchArbInterval if train.head < c.switchArbInterval else 0
    if (
        path.hops != 2
        or channels == 1
        or not 2 <= path.lanes <= 256
        or path.coding
        or train.stalls
        or (train.pieces % path.lanes == 0 and not interval)
    ):
        return estimate
    stripe = _stripe(path, wire, wire)
    sampled = min(steps, 1024 // (channels * stripe.waves(path)))
    if sampled < 2:
        return estimate
    times = _permutations(path, interval, channels, stripe, sampled, compute)
    if sampled == steps:
        return times[-1]
    period = (times[-1] - times[0]) / (sampled - 1)
    return times[-1] + round((steps - sampled) * period)


def grouped_exchange(c, small_protocol, large_protocol):
    """Concurrent local AllToAll in peer-offset order.

    Every offset is a permutation. Equal peer transfers use a single
    representative rank. A remainder can change the last fragment's
    timing, or even the wire protocol, for the first few destinations.
    """
    path = local_path(c)
    peers = c.ranks - 1
    size, extra = divmod(c.dataSize, c.ranks)
    large = size + bool(extra)
    wire = wire_bytes(c, large, large_protocol)
    train = path.train(wire)
    small_wire = wire_bytes(c, size, small_protocol) if extra else wire

    def duration(b):
        return path.continuous(b, peers) + b.flight + b.stalls

    # A smaller LL payload may need more wire bytes than a SIMPLE
    # transfer. Both destination classes have to finish.
    other = path.train(small_wire) if small_wire != wire else train
    if path.hops == 1:
        return max(train.duration, other.duration)
    estimate = max(duration(train), duration(other))
    if peers == 1 or not 1 <= path.lanes <= 256 or path.coding or train.stalls or other.stalls:
        return estimate

    high = _stripe(path, wire, large)
    low = _stripe(path, small_wire, size) if extra else high
    work = peers * max(high.waves(path), low.waves(path))
    if high != low:
        # A synchronized full wave on every link, with identical ingress
        # and egress serialization, is source-limited when no arbitration
        # tick is exposed. The slower receiver determines the makespan.
        if all(
            s.pieces == s.advance
            and s.pieces
            and s.pieces % path.lanes == 0
            and s.body == s.tail
            and s.body[0] == s.body[1]
            and s.body[0] >= c.switchArbInterval
            for s in (high, low)
        ):
            return estimate
        # Allow more work when the entire burst can arrive before
        # the first credit returns to the switch.
        finish = peers * max(train.service, other.service)
        budget = 4096 if finish < path.fixed else 1024
        if work * c.ranks > budget or peers * max(high.pieces, low.pieces) > path.credits:
            return estimate
        return _permutations(path, c.switchArbInterval, peers, high, low=low, extra=extra)[0]
    if work > 1024 or (
        high.pieces == train.pieces and high.pieces % path.lanes == 0 and high.body == high.tail
    ):
        return estimate
    return _permutations(path, c.switchArbInterval, peers, high)[0]


def _permutations(path, interval, channels, high, steps=1, compute=0, *, low=None, extra=0):
    """Bounded lane reservations for symmetric rings and rotating exchanges.

    A return credit uses an independent transmit cursor, then shares the
    destination's switch cursor with arriving data. A burst on adjacent
    lanes with equal availability is one reservation, including its return.
    """
    ranks = channels + 1 if low is not None else 1
    lanes = path.lanes
    tx = [[0] * lanes for _ in range(ranks)]
    rx = [[0] * lanes for _ in range(ranks)]
    cursor = [0] * ranks
    credit = [0] * ranks
    receive = [0] * ranks
    tick = 0
    queued = []
    events = []
    order = count()
    left = {}
    times = [0] * steps
    ack = ns(41, path.gbps), ns(39, path.gbps, switch=True)

    def send(now, src, dst, width, service, key):
        pos = credit if key is None else cursor
        ingress, forward = service
        while width:
            n = min(width, lanes)
            for start, end, group in _book(tx[src], pos[src], n, now, ingress):
                heappush(
                    events, (end + path.latency, start, next(order), src, dst, group, forward, key)
                )
            pos[src] = (pos[src] + n) % lanes
            width -= n

    def issue(now, step, src, dst, stripe):
        if not stripe.pieces:
            return
        key = (step, next(order))
        left[key] = stripe.pieces
        tail = int(stripe.body != stripe.tail)
        send(now, src, dst, stripe.pieces - tail, stripe.body, key)
        if tail:
            send(now, src, dst, 1, stripe.tail, key)
        cursor[src] = (cursor[src] + stripe.advance - stripe.pieces) % lanes

    if ranks == 1:
        for _ in range(channels):
            issue(0, 0, 0, 0, high)
    else:
        # AlltoAllInjector uses the triangular NCCL peer schedule,
        # skipping the unused slots above a non-power-of-two rank count.
        slots = 1 << (ranks - 1).bit_length()
        offsets = [(k * (k + 1) // 2) % slots for k in range(1, slots)]
        for src in range(ranks):
            for delta in offsets:
                if delta < ranks:
                    dst = (src + delta) % ranks
                    issue(0, 0, src, dst, high if dst < extra else low)
    # A credit cannot move the spray cursor before the first
    # receiver finishes the round trip. Avoid scheduling the reverse
    # path when the whole burst is already at the switch by then.
    latest = max(max(p) for p in tx)
    need_credits = steps > 1 or latest >= path.fixed
    while events:
        now, _, _, src, dst, width, service, key = heappop(events)
        if not width:
            issue(now, key, src, dst, high)
        elif service is not None:
            if interval and now >= tick:
                # The switch wakes on its earliest queued grant. Waiting
                # until the last busy port clears can add a full wave.
                while queued and queued[0] < now:
                    heappop(queued)
                tick = queued[0] if queued else now + interval
            for start, end, group in _book(rx[dst], receive[dst], width, now, service, tick):
                if interval and start > now:
                    heappush(queued, start)
                if key is not None:
                    arrival = end + path.switch + path.latency
                    if need_credits:
                        heappush(events, (arrival, start, next(order), src, dst, group, None, key))
                    else:
                        times[0] = max(times[0], arrival)
            receive[dst] = (receive[dst] + width) % lanes
        else:
            send(now, dst, src, width, ack, None)
            left[key] -= width
            if not left[key]:
                del left[key]
                step = key[0]
                times[step] = now
                if step + 1 < steps:
                    # NcclRingAllReduce schedules the next step after
                    # processing all credits at this instant.
                    heappush(events, (now + compute, now, next(order), src, dst, 0, None, step + 1))
    return times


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
        tx, forward = ns(payload + 41, rate), ns(payload + 39, rate, switch=True)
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
