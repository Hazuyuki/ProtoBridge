# SPDX-License-Identifier: GPL-2.0-only
"""Multi-host rings with shared local links and rotated NIC assignments."""

from dataclasses import replace
from heapq import heappop, heappush
from itertools import count

from .duplex import LaneSwitch, stripe_for
from .fabric import ceildiv, local_path, remote_path, wire_bytes

# Smaller schedules are cheaper to evaluate than to check for recurrence.
_MIN_PERIODIC_WORK = 4096


def _extend(times, ranks, steps):
    """Extrapolate between matching positions, charging drain once."""
    sampled = len(times)
    if sampled == steps:
        return times[-1]
    # Use complete rotations for the separation. Exclude the final
    # measurement, when no new shards are issued, and the first if
    # possible. Two local positions give just one interior comparison.
    distance = (sampled // ranks - 1) * ranks
    first = int(sampled - distance > 2)
    early = times[first : -distance - 1]
    late = times[distance + first : -1]
    period = (sum(late) - sum(early)) / (distance * len(early))
    return times[-1] + round(period * (steps - sampled))


def _switched_channels(c, path, local, remote, channels, steps, overhead, proxy):
    """Resolve the order of overlapping channels at one representative host.

    A local transfer and a proxy hop can contend for both switch ports.
    A short returning credit can trigger arbitration even if data
    serialization is much longer than the arbitration interval. When
    there is no exposed local queue use the train reservation below.
    """
    g = c.gpusPerNode
    spines = c.interNodeSpines or g
    if c.interNodeTopology == "host":
        spines = 1
    elif c.interNodeTopology != "leafspine":
        spines = g
    shared = spines < channels
    if proxy:
        if path.lanes == 1 or not local.head:
            return None
    elif local.head <= c.switchArbInterval or (
        not shared and remote.service >= (channels - 1) * local.service
    ):
        return None

    size = max(1, c.dataSize // (c.ranks * channels))
    stripe = stripe_for(path, wire_bytes(c, size, c.protocol(size)), size)
    # Limit the work to 2048 stripes, retaining at least two rotations
    # for extrapolation. Within a stripe, equal departures are one group.
    crossing = remote.pieces if proxy or shared else 1
    per_step = channels * ((g - 1) * stripe.waves(path) + crossing)
    sample = min(steps, 2048 // per_step)
    if sample < min(steps, 2 * g):
        return None

    if proxy:
        # The proxy forwards the original fragments on arrival. It uses
        # the local switch and device zero to reach the right ordinal.
        wire = wire_bytes(c, size, c.interNodeFabricType)
        relay = stripe_for(replace(path, lanes=1), wire, size)
        network = remote_path(c).train(ceildiv(wire, relay.pieces))
    else:
        network = remote

    extra = c.numNodes - 1 if c.interNodeTopology == "fullmesh" else 1
    switch = LaneSwitch(path, g, c.switchArbInterval, extra)
    nic = [0] * g
    trunk = [0] * spines
    received = [[0] * channels for _ in range(g)]
    completed = [[0] * channels for _ in range(g)]
    times = [0] * sample
    events = []
    order = count()

    def schedule(when, issued, action, *args):
        heappush(events, (when, issued, next(order), action, args))

    def uplink(now, dst, channel, remaining):
        # Host switches and shared spines interleave simultaneous
        # trains. Each ingress is FIFO. Reserve the trunk in arrival
        # order and deliver a single completion for the last fragment.
        port = dst % spines
        begin = max(trunk[port], now)
        trunk[port] = begin + network.head
        if remaining == 1:
            schedule(trunk[port] + network.flight, begin, consume, dst, channel, size)
        else:
            schedule(now + network.head, now, uplink, dst, channel, remaining - 1)

    def cross(now, src, dst, channel, amount):
        begin = max(nic[src], now)
        nic[src] = begin + network.service
        if shared:
            schedule(begin, begin, uplink, dst, channel, network.pieces)
        else:
            schedule(begin + network.duration, begin, consume, dst, channel, amount)

    def transmit(now, src, dst, width, service, channel, amount):
        credit = channel is None
        ingress, forward = service
        for start, arrival, group in switch.ingress(
            now, src, width, ingress, credit=credit, proxy=channel == dst
        ):
            schedule(arrival, start, forward_group, src, dst, group, forward, channel, amount)

    def forward_group(now, src, dst, width, service, channel, amount):
        for start, arrival, group in switch.egress(now, dst, width, service):
            if channel == dst:
                schedule(arrival, start, cross, src, dst, channel, group * amount)
            elif channel is not None:
                schedule(arrival, start, deliver, src, dst, group, channel, group * amount)

    def deliver(now, src, dst, width, channel, amount):
        # Only a local source consumed a credit.
        transmit(now, dst, src, width, switch.ack, None, 0)
        consume(now, dst, channel, amount)

    def consume(now, dst, channel, amount):
        # NcclRingAllReduce consumes effective bytes in channel order.
        # A later stripe can arrive before the tail of an earlier one.
        received[dst][channel] += amount
        if received[dst][channel] < size:
            return
        received[dst][channel] -= size
        step = completed[dst][channel]
        completed[dst][channel] += 1
        times[step] = now
        if step + 1 < sample:
            schedule(now + overhead, now, issue, dst, channel)

    def issue(now, src, channel):
        dst = (src + 1) % g
        if channel == dst and not proxy:
            if remote.pieces > 1:
                switch.cursor[src] = 0
            cross(now, src, dst, channel, size)
            return
        data = relay if channel == dst else stripe
        portion = ceildiv(size, data.pieces)
        last = size - (data.pieces - 1) * portion
        tail = int(data.body != data.tail or last != portion)
        transmit(now, src, dst, data.pieces - tail, data.body, channel, portion)
        if tail:
            transmit(now, src, dst, 1, data.tail, channel, last)
        if channel != dst:
            skip = data.advance - data.pieces
            switch.cursor[src] = (switch.cursor[src] + skip) % path.lanes
        elif data.pieces > 1:
            switch.cursor[src] = 0

    for src in range(g):
        for channel in range(channels):
            issue(0, src, channel)
    while events:
        when, _, _, action, args = heappop(events)
        action(when, *args)
    return _extend(times, g, steps)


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


def _saturated_trunk(local, remote, ranks, channels, trunks, steps, overhead, window):
    """Finish time if even the last local arrival can keep the uplink busy.

    At most one channel per source crosses the host boundary in a step.
    Allow one preceding local burst to be draining when the next starts.
    A whole turn, including the last send on the busiest trunk, must also
    fit within one service interval per position. Use the full schedule
    near the transition and whenever a shallow SQ can stall the sender.
    """
    # When a DMA takes longer than the wire transfer, interleaving
    # successive requesters can leave gaps between reserved trunk slots.
    if window and window.wire != remote.service:
        return None
    # The final two departures can belong to the same channel. The
    # earlier one may need another local hop after the trunk drains.
    if local.duration + overhead > remote.service:
        return None
    load, partial = divmod(channels, min(channels, trunks))
    if partial:
        return None
    interval = load * remote.service
    hop = local.duration + (channels - 1) * local.service + overhead
    arrival = interval + remote.duration - remote.service
    if 2 * hop > interval or (ranks - 1) * hop + arrival + overhead > ranks * interval:
        return None
    # Successive transfers from the same requester can be consecutive
    # in a burst, even when more channels share the trunk on average.
    if window and remote.duration + window.ack > window.slots * remote.service:
        return None
    finish = (steps - 1) * interval + arrival
    if window:
        window.quiet = finish + window.ack
    return finish


def _ring_state(frontier, epoch, ports, nic, trunks, window):
    """State relative to the next event, for channels that never reverse."""
    now = frontier[0][0]

    def relative(row):
        return tuple(t - now if t > now else 0 for t in row)

    if ports.split:
        local = tuple(relative(row) for row in ports.free[0])
    else:
        local = relative(ports.free[0])
    # Every (src, channel, step) occurs at most once. A translation of
    # all the times and step numbers preserves the heap's tie breaking.
    pending = frozenset((t - now, src, ch, step - epoch) for t, src, ch, step in frontier)
    queues = window.remaining(now) if window else ()
    return pending, tuple(ports.offset), local, relative(nic[0]), relative(trunks), queues


def mixed_ring(
    c, local, remote, passes, overhead, channels=1, reverse=True, *, relay=None, window=None
):
    """Track a single host's distinct shard positions on a homogeneous ring.

    Adjacent nodes have identical schedules. A shard can start its return
    journey before every other shard has completed ReduceScatter. Preserve
    that issue order when serializing the NIC in each direction.
    """
    g = c.gpusPerNode
    length = c.ranks - 1
    nic = [[0] * g for _ in range(passes)]
    # ReduceScatter and the reversed AllGather can be active at once.
    # A host switch has one uplink per peer host. The two neighbours
    # coincide on a two-host ring. Clos uses destination ordinal modulo
    # spine count, so opposite directions can also use the same uplink.
    trunks = []
    if c.interNodeTopology == "leafspine":
        trunks = [0] * min(g, c.interNodeSpines or g)
    elif c.interNodeTopology == "host":
        trunks = [0] * min(passes if reverse else 1, c.numNodes - 1)
    path = local_path(c)
    proxy = relay
    if not c.detailed and c.interNodeTopology in ("rail", "fullmesh") and g > 1:
        route = replace(path, lanes=1) if path.hops > 1 else path
        proxy = route.train(
            wire_bytes(c, max(1, c.dataSize // (c.ranks * channels)), c.interNodeFabricType)
        )
    if (
        channels > 1
        and path.hops == 2
        and path.lanes <= 256
        and not (path.coding or local.stalls or remote.stalls or c.detailed)
    ):
        busy = _switched_channels(
            c, path, local, remote, channels, length * passes, overhead, proxy
        )
        if busy is not None:
            return busy
    steps = passes * length
    if not reverse and not proxy and trunks:
        finish = _saturated_trunk(local, remote, g, channels, len(trunks), steps, overhead, window)
        if finish is not None:
            return finish

    frontier = [(0, rank, channel, 0) for rank in range(g) for channel in range(channels)]
    ports = RingPorts(path, g, passes, local, proxy)
    # Look for an exact recurrence after multiples of one step's work.
    # Keep one checkpoint and double the interval between replacements.
    # No sampling error is introduced when a queue or cursor drifts.
    width = len(frontier)
    detect = not reverse and width * steps >= _MIN_PERIODIC_WORK
    checkpoint = None
    tick = epoch = extra = 0
    saved = baseline = 0
    finish = 0
    while frontier:
        now, src, channel, step = heappop(frontier)
        phase = step // length if reverse else 0
        direction = 1 if phase == 0 else -1
        dst = (src + direction) % g
        crosses = dst == channel if not phase else src == channel
        train = remote if crosses else local
        if crosses:
            if window:
                release = window.next_issue(now, src, phase)
                if release > now:
                    # Another direction can use the trunk before this
                    # requester has a free queue entry.
                    heappush(frontier, (release, src, channel, step))
                    continue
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
            # A slower DMA train can hide queueing on a faster trunk.
            # Only the serialized bytes occupy the trunk, even if the
            # NIC is still waiting for its final read completion.
            wire = window.wire if window else train.service
            trunks[index] = max(begin, trunks[index]) + wire
            begin = max(begin, trunks[index] - train.service)
        end = begin + train.duration
        if crosses and window:
            window.observe(end, src, phase)
        if step + 1 == steps:
            finish = max(end, finish)
        else:
            heappush(frontier, (end + overhead, dst, channel, step + 1))
        if detect:
            tick += 1
            if tick == width and len(frontier) == width:
                tick = 0
                epoch += 1
                state = _ring_state(frontier, epoch, ports, nic, trunks, window)
                if state == checkpoint:
                    remaining = steps - 1 - max(item[3] for item in frontier)
                    repeats = remaining // (epoch - saved)
                    extra = repeats * (frontier[0][0] - baseline)
                    steps -= repeats * (epoch - saved)
                    detect = False
                elif epoch & (epoch - 1) == 0:
                    checkpoint = state
                    saved = epoch
                    baseline = frontier[0][0]
    if window:
        window.quiet += extra
    return finish + extra
