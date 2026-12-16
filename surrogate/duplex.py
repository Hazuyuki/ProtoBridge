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


def _book(ports, first, width, now, service, tick=0):
    """Reserve adjacent lanes with the same effective start time."""
    n = len(ports)
    if width == n and max(ports) <= now:
        end = now + service
        ports[:] = [end] * width
        yield now, end, width
        return
    group = 0
    prev = None
    for k in range(width):
        index = (first + k) % n
        ready = ports[index]
        begin = now if ready <= now else max(ready, tick)
        if begin != prev:
            if group:
                yield prev, prev + service, group
            group = 0
            prev = begin
        group += 1
        ports[index] = begin + service
    if group:
        yield prev, prev + service, group


@dataclass(frozen=True)
class _Stripe:
    """Lane cursor advance, emitted pieces, and (ingress, egress) service times."""

    advance: int
    pieces: int
    body: tuple
    tail: tuple

    def waves(self, path):
        return ceildiv(self.pieces, path.lanes)


def stripe_for(path, wire, payload):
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
    stripe = stripe_for(path, wire, wire)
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

    high = stripe_for(path, wire, large)
    low = stripe_for(path, small_wire, size) if extra else high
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


class LaneSwitch:
    """Reserve simultaneous lanes as a group on a local switch.

    Source DATA and returning CREDITs have separate round-robin cursors.
    At the destination, both use the same output cursor. Multi-host
    endpoints rotate the credit index over their whole device table
    before mapping it to the permitted local lanes.
    """

    def __init__(self, path, ranks, interval, extra_devices=0):
        self.path = path
        self.interval = interval
        self.devices = path.lanes + extra_devices
        self.tx = [[0] * path.lanes for _ in range(ranks)]
        self.rx = [[0] * path.lanes for _ in range(ranks)]
        self.cursor = [0] * ranks
        self.credit = [0] * ranks
        self.receive = [0] * ranks
        self.tick = 0
        self.queued = []
        self.ack = ns(41, path.gbps), ns(39, path.gbps, switch=True)

    def ingress(self, now, src, width, service, *, credit=False, proxy=False):
        """Yield issue time, switch arrival and group width."""
        lanes = self.path.lanes
        index = self.credit if credit else self.cursor
        period = self.devices if credit else lanes
        while width:
            # A gateway route names device zero. For a credit, split
            # the group where the endpoint's device index wraps.
            n = 1 if proxy else min(width, lanes, period - index[src])
            first = 0 if proxy else index[src] % lanes
            for start, end, group in _book(self.tx[src], first, n, now, service):
                yield start, end + self.path.latency, group
            if not proxy:
                index[src] = (index[src] + n) % period
            width -= n

    def egress(self, now, dst, width, service):
        """Yield each reservation's grant, receiver arrival and width."""
        if self.interval and now >= self.tick:
            # The switch wakes on its earliest queued grant. Waiting
            # until the last busy port clears can add a full wave.
            while self.queued and self.queued[0] < now:
                heappop(self.queued)
            self.tick = self.queued[0] if self.queued else now + self.interval
        first = self.receive[dst]
        flight = self.path.switch + self.path.latency
        for start, end, group in _book(self.rx[dst], first, width, now, service, self.tick):
            if self.interval and start > now:
                heappush(self.queued, start)
            yield start, end + flight, group
        self.receive[dst] = (first + width) % self.path.lanes


def switched_slices(path, interval, first, second, steps, wait):
    """Advance one representative sender, respecting FIFO issue order."""
    times = _permutations(path, interval, 1, first, 2 * steps, wait, second=second)
    return max(times[-2:])


def _permutations(
    path, interval, channels, high, steps=1, compute=0, *, low=None, extra=0, second=None
):
    """Bounded lane reservations for symmetric rings and rotating exchanges.

    A return credit uses an independent transmit cursor, then shares the
    destination's switch cursor with arriving data. A burst on adjacent
    lanes with equal availability is one reservation, including its return.
    """
    ranks = channels + 1 if low is not None else 1
    switch = LaneSwitch(path, ranks, interval)
    lanes = path.lanes
    cursor = switch.cursor
    events = []
    order = count()
    left = {}
    # A zero-duration slice can arrive at time zero.
    times = [-1 if second is not None else 0] * steps
    pending = 2

    def send(now, src, dst, width, service, key):
        ingress, forward = service
        for start, arrival, group in switch.ingress(now, src, width, ingress, credit=key is None):
            heappush(events, (arrival, start, next(order), src, dst, group, forward, key))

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
        if second is not None:
            issue(0, 1, 0, 0, second)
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
    latest = max(max(p) for p in switch.tx)
    need_credits = steps > 1 or latest >= path.fixed
    while events:
        now, _, _, src, dst, width, service, key = heappop(events)
        if not width:
            stripe = second if second is not None and key % 2 else high
            issue(now, key, src, dst, stripe)
        elif service is not None:
            for start, arrival, group in switch.egress(now, dst, width, service):
                if key is not None:
                    if need_credits:
                        heappush(events, (arrival, start, next(order), src, dst, group, None, key))
                    else:
                        times[0] = max(times[0], arrival)
        else:
            send(now, dst, src, width, switch.ack, None)
            left[key] -= width
            if not left[key]:
                del left[key]
                step = key[0]
                times[step] = now
                if second is not None:
                    # Slice j can forward as soon as its predecessor (j-2)
                    # arrives, provided the previous issue is ready. Identical
                    # ranks have then also consumed the FIFO slot at j-4.
                    # Compute adds a whole-chunk barrier before either slice.
                    while pending < steps and times[pending - 2] >= 0:
                        if compute and times[(pending - 2) ^ 1] < 0:
                            break
                        heappush(
                            events, (now + compute, now, next(order), src, dst, 0, None, pending)
                        )
                        pending += 1
                elif step + 1 < steps:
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
