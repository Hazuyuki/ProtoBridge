# SPDX-License-Identifier: GPL-2.0-only
"""Closed-form serialization, pipeline fill and contention for homogeneous paths."""

import math
from dataclasses import dataclass, replace
from typing import Optional

from .config import Scenario


def ceildiv(value, divisor):
    return (value + divisor - 1) // divisor


def wire_bytes(c, size, protocol):
    if protocol == "RoCE":
        efficiency = 0.95 if c.soRoceWireEfficiency == -1 else c.soRoceWireEfficiency
        return math.ceil(size / efficiency)
    if protocol == "ETH":
        return size
    if protocol == "LL":
        return 128 * ceildiv(size, 64)
    if protocol == "LL128":
        return 128 * ceildiv(size, 120)
    if protocol == "SIMPLE":
        return math.ceil(size / c.protocolWireEfficiency)
    raise ValueError(f"Unknown protocol {protocol}")


def ns(bytes_, gbps, *, switch=False):
    """ns-3 rounds each link serialization independently to the nearest ns."""
    if type(gbps) is int and gbps:
        whole, rem = divmod(bytes_ * 8, gbps)
        if 2 * rem == gbps:
            if switch:
                # NvSwitch::ForwardPacket uses FromRate, which converts
                # double seconds to the nearest 64.64 fixed-point value.
                value = bytes_ * 8 / (gbps * 1000000000) * (1 << 64)
                fixed = int(value) + (value - int(value) >= 0.5)
            else:
                # TimeBounds::FromBitRate truncates the fractional second
                # to 64 binary places. This matters for a half-ns tie.
                fixed = ((bytes_ * 8) << 64) // (gbps * 1000000000)
            return (fixed * 1000000000 + (1 << 63)) >> 64
        return whole + (2 * rem > gbps)
    return int(bytes_ * 8 / gbps + 0.5) if gbps else 0


@dataclass(frozen=True)
class Train:
    """Regular bulk fragments on parallel lanes. No packet objects or event loop."""

    pieces: int
    head: int  # serialization time of the first fragment
    service: int  # time the most loaded transmit lane is occupied
    flight: int  # propagation and switching plus downstream head serialization
    stalls: int = 0

    @property
    def duration(self):
        return self.flight + self.service + self.stalls


@dataclass(frozen=True)
class Path:
    gbps: int
    latency: int
    hops: int
    lanes: int
    switch: int
    bulk: int
    credits: int = 0
    coding: Optional[Scenario] = None

    @property
    def fixed(self):
        return (
            self.hops * self.latency
            + (self.hops - 1) * self.switch
            + (self.coding.coding_ns if self.coding else 0)
        )

    def train(self, size):
        """Bulk DATA uses the wire ledger, balanced over the physical devices.

        FabricEndpoint::SendBulkWireTransferSizeImpl splits on bulkChunkSize,
        independently of the multicast spray size. The first hop includes PPP.
        A switch sees the 39-byte FabricHeader after removing PPP.
        """
        if size <= 0:
            return Train(0, 0, 0, 0)
        lanes = min(self.lanes, size)
        body = ceildiv(size, max(lanes, ceildiv(size, self.bulk)))
        count = ceildiv(size, body)
        if self.credits:
            lanes = min(lanes, self.credits)
        rounds = ceildiv(count, lanes)
        encoded = self.coding.encoded(body) if self.coding else body
        head = ns(encoded + 41, self.gbps)
        downstream = ns(encoded + 39, self.gbps, switch=True)
        last = size - (count - 1) * body
        service = rounds * head
        if (count - 1) % lanes == 0:
            if self.coding:
                last = self.coding.encoded(last)
            service -= head - ns(last + 41, self.gbps)
        flight = self.fixed + (self.hops - 1) * downstream
        stalls = 0
        if self.credits and count > self.credits:
            window = self.credits
            ack = self.fixed + ns(41, self.gbps) * self.hops
            gap = max(0, head + flight + ack - ceildiv(window, lanes) * head)
            stalls = ((count - 1) // window) * gap
        return Train(count, head, service, flight, stalls)

    def continuous(self, train, copies):
        """The spray cursor advances across transfers on the same ports."""
        if copies <= 1 or self.lanes == 1 or train.stalls or train.pieces % self.lanes == 0:
            return copies * train.service
        return ceildiv(copies * train.pieces, self.lanes) * train.head


def local_path(c: Scenario):
    switched = c.local_topology == "switched"
    lanes = c.linksPerGpu if switched else c.numLanes
    rate = c.linkDataRate if c.numNodes == 1 and c.linkDataRate else c.bandwidth
    credits = (
        max(1, c.vcBufferSizeBytes // c.sprayChunkSize) if c.vcBufferSizeBytes else c.vcCredits
    )
    return Path(
        rate,
        c.latency,
        2 if switched else 1,
        lanes,
        c.switchCutThroughDelay,
        c.bulkChunkSize,
        credits,
        c if c.fecN and c.fecEnabled else None,
    )


def remote_path(c: Scenario):
    hops = {"fullmesh": 1, "ring": 1, "host": 3, "tor": 2, "rail": 2, "leafspine": 4}
    credits = (
        max(1, c.vcBufferSizeBytes // c.sprayChunkSize) if c.vcBufferSizeBytes else c.vcCredits
    )
    window = min(credits, c.soTxWindow) if c.soTxWindow else credits
    return Path(
        c.interNodeBandwidth,
        c.interNodeLatency,
        hops[c.interNodeTopology],
        1,
        c.switchCutThroughDelay,
        c.bulkChunkSize,
        window,
        c if c.fecN and c.fecEnabled else None,
    )


def proxy_train(c, size):
    """Reach a different ordinal over rail or private same-index links.

    The first GPU uses the local fabric to reach the matching rail. The
    proxy forwards the original fragments, without rebalancing them.
    """
    path = local_path(c)
    if c.intraNodeTopology == "switched":
        path = replace(path, lanes=1)
    wire = wire_bytes(c, size, c.interNodeFabricType)
    first = path.train(wire)
    remote = replace(remote_path(c), bulk=ceildiv(wire, first.pieces)).train(wire)
    service = max(first.service, remote.service)
    full = max(
        first.duration + remote.flight + remote.head, first.flight + first.head + remote.duration
    )
    return Train(first.pieces, remote.head, service, full - service)


def _rail_overlap(hosts, sources, lanes, pieces):
    """Earlier fragments queued for the last host on a partial stripe.

    Between two peers on a private local link, a fragmented direct
    send resets the spray offset. Each peer then uses the same set of
    longer lanes. A short lane can start sending to the last host while
    other lanes are still serving the preceding hosts.
    """
    rounds, long_lanes = divmod(pieces, lanes)
    if not long_lanes or hosts < 2:
        return 0
    # At most one extra fragment per preceding host and long lane.
    # Use the mean position among tied arrivals on the same tick.
    extra = sources * long_lanes
    lead = (hosts - 1) * extra - ceildiv(extra, 2)
    # Only the traffic on the shorter lanes can move ahead.
    short = (hosts - 1) * sources * rounds * (lanes - long_lanes)
    return min(lead, short)


def _private_proxy(c, local, burst, proxy, head, size):
    """Finish the last host's fan-in on its private inter-node link.

    Each local source sends to the same proxy once per remote host.
    Keep the arrival waves on that GPU pair's lanes, grouped across
    sources. The proxy's own direct transfer is already on the uplink.
    """
    lanes, hosts, sources = local.lanes, c.numNodes - 1, c.gpusPerNode - 1
    pieces = proxy.pieces
    if (
        c.detailed
        or lanes == 1
        or pieces <= lanes
        or local.coding
        or c.soTxWindow
        or (local.credits and local.credits < pieces * hosts)
        or burst.stalls
        or not head
    ):
        return None

    # A short lane sends k fragments per host. A long one sends k+1.
    # Sending to the matching GPU on a remote host resets the endpoint
    # cursor (one device). Only the first host can therefore use a
    # different set of long lanes, left over from the local phase.
    k, tail = divmod(pieces, lanes)
    short = sources * (lanes - tail)
    long = sources * tail
    moved = 0
    if hosts > 1 and tail:
        initial = sources * local.train(wire_bytes(c, size, "SIMPLE")).pieces
        # At proxy zero all other GPUs reach it before their first
        # direct send. With j destinations after that send, the cursor
        # for the next host starts at j*tail. Count lanes that switch
        # from long to short, and the same number from short to long.
        for j in range(sources):
            offset = (initial - j * tail) % lanes
            moved += min(tail, lanes - tail, offset, lanes - offset)

    uplink = proxy.head
    finish = burst.service + pieces * sources * uplink
    # Later proxies have fewer changes, down to zero at the last GPU.
    # At a given wave the remaining service is affine in that count.
    # Checking both extremes bounds every intermediate proxy.
    for changed in (0, moved) if moved else (0,):
        groups = (
            # Lane count, first and last departures for the final host.
            (short - changed, (hosts - 1) * k + 1, hosts * k),
            (long - changed, (hosts - 1) * (k + 1) + 1, hosts * (k + 1)),
            (changed, (hosts - 1) * k + 2, hosts * k + 1),
            (changed, (hosts - 1) * (k + 1), hosts * (k + 1) - 1),
        )
        # A busy interval ends after its first arrival plus service
        # for all remaining fragments. Between group boundaries that
        # expression is linear, so even very long sends take fixed work.
        for count, first, last in groups:
            if count:
                for wave in (first, last):
                    remaining = sum(
                        width * max(0, stop - max(start, wave) + 1) for width, start, stop in groups
                    )
                    finish = max(finish, local.fixed + wave * head + remaining * uplink)
    return finish + burst.flight


def _dense_proxy(c, size, burst, flat_protocol):
    """Last remote peer in a destination-ordered exchange through proxies."""
    n, g = c.numNodes, c.gpusPerNode
    hosts, sources = n - 1, g - 1
    proxy = proxy_train(c, size)
    local = local_path(c)
    direct = local.hops == 1
    lanes = local.lanes if direct else 1
    frame = ceildiv(wire_bytes(c, size, c.interNodeFabricType), proxy.pieces)
    head = ns(frame + 41, local.gbps)
    injection = head * ceildiv(proxy.pieces, lanes)

    if direct and c.interNodeTopology == "fullmesh" and not flat_protocol:
        private = _private_proxy(c, local, burst, proxy, head, size)
        if private is not None:
            return private

    def merged(senders, fanin=1):
        # A switched proxy receives one lane per sender up to the
        # egress width. Direct links have independent lane groups.
        width = senders * lanes if direct else min(senders, local.lanes)
        pieces = proxy.pieces * senders
        waves, last = divmod(pieces - 1, width)
        # Bound by continuous service and the final arriving wave.
        # Several hosts can deliver identical waves into one rail.
        tx = fanin * proxy.head
        return max(pieces * tx, waves * head + (last + 1) * tx)

    skew = hosts - 1 if direct else hosts * sources - 1
    indirect = proxy.duration + skew * injection + merged(sources) - merged(1)
    local_wait = 0
    if not direct and sources > local.lanes:
        local_wait = max(0, c.switchArbInterval - sources * max(head, proxy.head))
    if flat_protocol:
        # A flat exchange shares the GPU port with the earlier local
        # destinations. Hierarchical AllToAll drains these separately.
        prior = local.train(wire_bytes(c, size, flat_protocol))
        indirect += prior.service * (1 if direct else sources)
    if c.interNodeTopology == "fullmesh":
        return max(indirect + local_wait, burst.duration + sources * burst.service)

    # Same-ordinal traffic issues first on the NIC. The rail egress can
    # be busy from its arrival, or wait for the first forwarded packet.
    # Proxies preserve their local fragmentation into the next hop.
    service = proxy.pieces * proxy.head if direct else burst.service
    earlier = (hosts - 1) * sources
    backlog = earlier * service
    if direct and burst.pieces > 1:
        backlog -= _rail_overlap(hosts, sources, lanes, proxy.pieces) * proxy.head
    forwarded = hosts * sources * service
    arrival = burst.duration + 2 * (hosts - 1) * burst.service
    flight = burst.flight - burst.head + proxy.head if direct else burst.flight
    link = max(arrival, flight + hosts * burst.service + backlog) + forwarded

    # With a slower local fabric, the sink can drain between waves.
    # Charge the fan-in actually exposed after the last local injection.
    lead = (hosts - 1) * (1 if direct else sources) * injection
    pending = max(0, backlog - lead)
    rail_wait = max(0, c.switchArbInterval - (earlier + 1) * burst.service) if hosts > 1 else 0
    drain = merged(sources, hosts) - merged(sources)
    return max(link, indirect + pending + drain + max(local_wait, rail_wait))


def _ring_origin(path, train, peers, hops, phase):
    """Last local fragment on the relay lane, over all possible source ranks."""
    lanes, pieces = path.lanes, train.pieces
    if not pieces % lanes or train.stalls:
        return path.continuous(train, hops)

    # Endpoints spray in destination order, skipping self. The clockwise
    # peers occupy a contiguous interval or wrap around the end, in which
    # case the *other* direction occupies a contiguous interval. Count the
    # fragments assigned to device zero. The cursor persists across phases.
    period = lanes // math.gcd(lanes, pieces)

    def prefix(k):
        return ceildiv((phase * peers + k) * pieces, lanes)

    def counts(length):
        for start in range(min(period, peers - length + 1)):
            yield prefix(start + length) - prefix(start)

    straight = max(counts(hops))
    wrapped = prefix(peers) - prefix(0) - min(counts(peers - hops))
    return max(straight, wrapped) * train.head


def _ring_exchange(path, train, participants, *, phase=0, local=False):
    """Estimate a full exchange in destination order on a physical ring."""
    hops = participants // 2
    if hops < 2:
        return train.duration
    # The endpoint can inject on every lane, but forwarded fragments
    # all use device zero. The first relay needs that lane to be free
    # and the first fragment for the second destination to have arrived.
    origin = _ring_origin(path, train, participants - 1, hops, phase)
    spacing = train.head + path.fixed
    first = max(origin, spacing + (train.pieces // path.lanes) * train.head)
    relay = train.head * train.pieces
    forwarded = hops * (hops - 1) // 2 * relay

    # One destination drops out on each hop. When only k transfers
    # remain, the next wave arrives after spacing but this port stays
    # busy for k * relay. Sum the exposed gaps over the last short waves.
    dry = min(hops - 2, spacing // relay) if relay else hops - 2
    gaps = dry * spacing - dry * (dry + 1) // 2 * relay

    # Reverse CREDIT packets use the same device. Approximate their
    # exposed service by the returning paths up to the last busy relay.
    # The final destination's credits follow completion of the data.
    busy = hops - 1 - dry if local else 0
    credit = train.pieces * ns(41, path.gbps)
    credits = busy * (busy + 1) // 2 * credit
    if busy:
        # The first one-hop reply can start as soon as data arrives
        # and device zero is idle, before the first relay is ready.
        credits -= min(credit, first - max(origin, spacing))
    return first + forwarded + gaps + path.fixed + credits + train.stalls


def local_exchange(c, size, protocol, participants, *, phase=0):
    """All ranks submit transfers in destination order.

    On a shared switch the final receiver sees a synchronized burst
    after the preceding destinations have been served.
    """
    if participants < 2 or not size:
        return 0
    path = local_path(c)
    train = path.train(wire_bytes(c, size, protocol))
    if c.local_topology == "ring":
        return _ring_exchange(path, train, participants, phase=phase, local=True)
    if path.hops == 1:
        return train.duration
    sent = path.continuous(train, participants - 1)
    if participants == 2:
        return train.flight + train.stalls + sent
    # NvSwitch forwards the first arrival on a free output immediately.
    # Simultaneous peers wait for Arbitrate(), armed by the first ingress.
    # The final receiver's queue can drain only after that tick and after
    # the first packet on its output has finished serializing.
    return train.flight + train.stalls + sent - train.service + max(sent, c.switchArbInterval)


def spine_load(c, all_peers):
    """Width, start offset and serialized transfers on the busiest spine."""
    g = c.gpusPerNode
    spines = c.interNodeSpines or g
    # Destination i is pinned to spine i % spines. The last spine
    # at maximum load gets its first packet after this many peers.
    width = ceildiv(g, spines)
    skew = (g - 1) % spines if all_peers else 0
    return width, skew, (2 * c.numNodes - 3) * width * (g if all_peers else 1) + skew


def remote_exchange(c, size, all_peers, *, flat_protocol=None):
    """Same-rank exchanges or a dense exchange between all remote ranks.

    At a host switch each ordered node pair shares one trunk. A ToR has
    independent NIC ports. The Clos hashes by destination local rank. A
    last-destination burst can queue at the receiver after trunk serialization.
    """
    if not size:
        return 0
    n, g = c.numNodes, c.gpusPerNode
    path = remote_path(c)
    burst = path.train(wire_bytes(c, size, c.interNodeFabricType))
    if c.interNodeTopology == "ring":
        return _ring_exchange(path, burst, n)
    if c.interNodeTopology in ("rail", "fullmesh") and all_peers and g > 1:
        return _dense_proxy(c, size, burst, flat_protocol)
    if path.hops == 1:
        return burst.duration
    peers = g if all_peers else 1
    sent = (n - 1) * peers
    if c.interNodeTopology == "host":
        # At the end of the last trunk transmission, one packet is
        # forwarded per output cycle. An aligned exchange spreads packets
        # across g local destinations, a dense exchange serializes a whole
        # group of g sources on each destination in turn.
        offset = (n - 2) * peers
        trunk = g * peers
        if all_peers:
            drain = (n - 2) * g * burst.service
        else:
            drain = (n - 2) * burst.head + max(0, n - 1 - g) * (burst.service - burst.head)
            # One extra byte can move a source to a different ns tick.
            # When a partially enlarged group precedes the last host,
            # that group's own host skips it. Its ordinal order differs
            # from the other senders, freeing one receive cycle at fan-in.
            rem = c.dataSize % c.ranks
            if (
                n > 2
                and c.collective in ("allreduce", "reducescatter")
                and rem % g
                and rem < (n - 1) * g
                and size > 1
                and path.train(wire_bytes(c, size - 1, c.interNodeFabricType)).service
                != burst.service
            ):
                drain -= burst.head
        # With one NIC the destination switch sees a simultaneous fan-in.
        # Otherwise the first shared port is the source host's trunk.
        elapsed = burst.head + (offset * burst.service if g > 1 else 0)
        wait = max(0, c.switchArbInterval - elapsed) if n > 2 or g > 1 else 0
        return burst.duration + (offset + trunk - 1) * burst.service + drain + wait
    if c.interNodeTopology == "leafspine":
        width, skew, load = spine_load(c, all_peers)
        # An oversubscribed leaf queues before the spine. Otherwise
        # contention starts at the destination-facing port.
        elapsed = (1 + skew) if width > 1 else (g if peers > 1 else n - 1)
        wait = max(0, c.switchArbInterval - elapsed * burst.service) if width > 1 or sent > 1 else 0
        return burst.duration + (load - 1) * burst.service + wait
    wait = max(0, c.switchArbInterval - sent * burst.service) if sent > 1 else 0
    return burst.duration + 2 * (sent - 1) * burst.service + wait
