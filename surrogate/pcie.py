# SPDX-License-Identifier: GPL-2.0-only
"""Analytical PCIe Gen3-5 transaction trains for PcieFabric.

Read requests travel in the opposite direction to completions. Count one
partial page, a repeated block of identical pages and one tail, independent
of transfer length. All timings use ns and include the final memory service.
"""

import math
from dataclasses import dataclass
from functools import lru_cache
from numbers import Integral, Real

from .fabric import ceildiv, ns
from .read_ports import ordered_reads


@dataclass(frozen=True)
class PcieTransfer:
    duration_ns: int
    service_ns: int
    read_requests: int = 0
    completion_tlps: int = 0
    write_tlps: int = 0


def _requests(address, size, limit):
    """Runs of equal MRd/MWr sizes, including DWORD and 4 KiB boundaries."""
    while size > 0:
        offset = address % 4096
        count = size // 4096 if not offset and size >= 4096 else 1
        page = min(4096 - offset, size)
        left = page
        while left:
            span = min(limit - address % 4, left)
            repeats = 1 if address % 4 or span % 4 else left // span
            yield address, span, repeats * count
            left -= span * repeats
            address += span * repeats
        size -= count * page
        address += (count - 1) * page


def _pieces(address, span, mps, rcb):
    """A non-final CplD must end on a read completion boundary."""
    while span:
        length = min(mps - address % 4, span)
        if length < span:
            length -= (address + length) % rcb
        yield length, 4 * ceildiv(address % 4 + length, 4)
        address += length
        span -= length


@lru_cache(maxsize=4096)
def _ledger(read, address, size, limit, mps, rcb, rate, src, dst):
    requests = packets = link = source = sink = 0
    first = None
    for start, span, count in _requests(address, size, limit):
        requests += count
        read_time = ns(span, src)
        source += count * read_time
        parts = (
            _pieces(start, span, mps, rcb) if read else [(span, 4 * ceildiv(start % 4 + span, 4))]
        )
        for length, wire in parts:
            # 16 B MRd/MWr or 12 B CplD header, 8 B data-link/framing.
            tx = max(1, ns(wire + (20 if read else 24), rate))
            store = ns(length, dst)
            if first is None:
                first = span, wire, tx, read_time, store
            packets += count
            link += count * tx
            sink += count * store
    return first, requests, packets, link, source, sink


def _window(total, count, capacity, turnaround):
    """Elapsed train service and sustained service under a sliding window."""
    if not count:
        return 0, 0
    cycle = max(0, turnaround - capacity * total / count)
    return (
        round(total + ((count - 1) // capacity) * cycle),
        round(total + count * cycle / capacity),
    )


def _memory_rate(value):
    # int and float compare equal as _ledger cache keys. Canonicalize
    # whole rates before lookup so a half-ns tie cannot depend on call order.
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("Memory service rates must be finite and nonnegative")
    if type(value) is int:
        return value
    value = float(value)
    return int(value) if value.is_integer() else value


def pcie_transfer(
    c,
    operation,
    size,
    *,
    address=0,
    host=False,
    switches=None,
    link_lanes=None,
    source_gbps=0,
    destination_gbps=0,
    ingress_ports=1,
):
    """Predict an isolated NIC DMA, optionally with mixed link widths.

    Use operation='read' for MRd+CplD or 'write' for posted MWr. host=True
    targets the root complex. An explicit number of PCIe switches models a
    custom chain between two endpoints, as in custom-pcie-topology.cc.
    Alternatively supply one lane count per link, starting at the NIC.
    For synchronized writes to host memory, ingress_ports counts the
    independent senders feeding the switch. The result is still per
    sender. The caller schedules contention on the common uplink.
    """
    if operation not in ("read", "write") or any(
        not isinstance(v, Integral) or isinstance(v, bool) or v < 0 for v in (size, address)
    ):
        raise ValueError("PCIe needs read/write and a nonnegative size and address")
    address, size = int(address), int(size)
    if address + size > (1 << 64) - 1:
        raise ValueError("PCIe address range overflows")
    source_gbps = _memory_rate(source_gbps)
    destination_gbps = _memory_rate(destination_gbps)
    if switches is not None and (type(switches) is not int or switches < 0):
        raise ValueError("switches must be a nonnegative integer")
    if host and switches is not None:
        raise ValueError("Choose a host target or a custom chain")
    if type(ingress_ports) is not int or ingress_ports < 1:
        raise ValueError("ingress_ports must be a positive integer")
    if ingress_ports > 1 and (operation != "write" or not host or c.pcieTopology != "switch"):
        raise ValueError("Multiple ingress ports require switched writes to host memory")
    rate = c.pcie_rate
    if link_lanes is not None:
        if switches is not None or host:
            raise ValueError("link_lanes specifies the entire PCIe path")
        if (
            not isinstance(link_lanes, (tuple, list))
            or not link_lanes
            or any(
                type(lanes) is not int or lanes not in (1, 2, 4, 8, 16, 32) for lanes in link_lanes
            )
        ):
            raise ValueError("Expected a nonempty list of PCIe widths from x1 to x32")
        rates = [rate * lanes / c.pcieLanes for lanes in link_lanes]
        switches = len(rates) - 1
        rate = min(rates)
    if not size:
        return PcieTransfer(0, 0)
    read = operation == "read"
    if switches is not None:
        hops, delay = switches + 1, c.pcieSwitchLatencyNs
    elif c.pcieTopology == "root":
        hops, delay = 1 if host else 2, c.pcieRootLatencyNs
    else:
        hops, delay = 2, c.pcieSwitchLatencyNs
    fixed = hops * c.pcieLinkLatencyNs + (hops - 1) * delay
    window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    limit = min(c.pcieMrrs, window) if read else c.pcieMps
    first, requests, packets, link, source, sink = _ledger(
        read, address % 4096, size, limit, c.pcieMps, c.pcieRcb, rate, source_gbps, destination_gbps
    )
    _, wire, head, fetch, store = first
    header = c.pcieCompletionHeaderCredits if read else c.pciePostedHeaderCredits
    data = c.pcieCompletionDataCredits if read else c.pciePostedDataCredits
    payload = min(c.pcieMps, limit, 4 * ceildiv(size, 4))
    credits = min(header, data // ceildiv(payload, 16))
    dllp = max(1, ns(8, rate))
    credit_link = head + 2 * c.pcieLinkLatencyNs + dllp + c.pcieCreditUpdateNs
    credit_rtt = credit_link + max(store, delay if hops > 1 else 0)
    if ingress_ports > 1:
        # Each ingress has its own credits. Forwarding at the switch
        # returns those credits. The outgoing link has only one window
        # and its credit return depends on the host, not a second switch.
        credit_rtt = max(ceildiv(credit_rtt, ingress_ports), credit_link + store)
    replay = c.pcieReplayBufferBytes // (payload + (20 if read else 24))
    ack_rtt = (
        head + 2 * c.pcieLinkLatencyNs + dllp + min((c.pcieAckEvery - 1) * head, c.pcieAckDelayNs)
    )
    # The first TLP pays each hop's own serialization. Subsequent TLPs
    # pipeline at the slowest link's rate, including its credit windows.
    data_fill = (hops - 1) * head
    if link_lanes is not None:
        data_fill = sum(max(1, ns(wire + (20 if read else 24), r)) for r in rates) - head
    flight = fixed + data_fill + fetch + store
    request_cost = steady_link = 0
    if read:
        mrd = max(1, ns(24, rate))
        request_fill = (
            sum(max(1, ns(24, r)) for r in rates) if link_lanes is not None else hops * mrd
        )
        flight += fixed + request_fill
        # DLLPs acknowledging requests consume completion-direction slots.
        # The initial train is normally issued back-to-back. Once tags are
        # recycled, its spacing follows the completion rate.
        tags = min(c.pcieTags, window // limit)
        initial = min(tags, requests)
        spacing = max(mrd, round(link / requests))
        data_link = link
        for count, interval in ((initial, mrd), (requests - initial, spacing)):
            ack = min(c.pcieAckEvery, max(1, ceildiv(c.pcieAckDelayNs, interval)))
            fc = max(1, ceildiv(c.pcieCreditUpdateNs, interval))
            link += (count // ack + count // fc) * dllp
        # With a long stream of DMA transactions the initial, closely
        # spaced requests occur only once. Charge the steady cadence to
        # service_ns so callers can concatenate trains without refilling.
        steady_link = data_link + round(requests * dllp * (1 / ack + 1 / fc))
        turnaround = mrd + 2 * c.pcieLinkLatencyNs + dllp + c.pcieCreditUpdateNs
        turnaround += delay if hops > 1 else 0
        request_cost = _window(requests * mrd, requests, c.pcieNonPostedHeaderCredits, turnaround)[
            0
        ]
    elapsed, service = max(link, source, sink), max(link, source, sink)
    for capacity, turnaround in ((credits, credit_rtt), (replay, ack_rtt)):
        t, s = _window(link, packets, capacity, turnaround)
        elapsed, service = max(elapsed, t), max(service, s)
    if hops > 1:
        # An egress queue holds frames during switch or RC forwarding.
        t, s = _window(link, packets, c.pcieQueuePackets, delay)
        elapsed, service = max(elapsed, t), max(service, s)
    # Subtract the head service counted both in fill time and in the
    # dominant resource's train. A single transaction pays them all once.
    elapsed = max(elapsed, request_cost) + head - max(head, fetch, store)
    service = max(service, request_cost)
    if read:
        cycle = flight + round(link / requests)
        t, s = _window(elapsed, requests, tags, cycle)
        return PcieTransfer(flight + t, max(service, s, steady_link), requests, packets)
    return PcieTransfer(flight + elapsed, service, write_tlps=packets)


@dataclass(frozen=True)
class PcieExchange:
    """Synchronized exchange, counting transactions across all endpoints.

    read_contention_ns is the part of duration_ns exposed by interference
    between requests and completions beyond the basic link/window costs.
    """

    duration_ns: int
    rounds: int
    read_requests: int
    completion_tlps: int
    write_tlps: int
    tlp_hops: int
    read_contention_ns: int = 0


def _mesh_port(c, size, read, lanes, flows, *, trunk=False, bidirectional=True):
    """First TLP and aggregate service on one directed port of the mesh.

    A read generates requests in the opposite direction to the payload.
    If the reverse link also carries a data flow, its requests, ACKs and
    credit updates compete with the payload on this port.
    """
    rate = c.pcie_rate * lanes / c.pcieLanes
    window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    limit = min(c.pcieMrrs, window) if read else c.pcieMps
    first, requests, packets, link, _, _ = _ledger(
        read, 0, size, limit, c.pcieMps, c.pcieRcb, rate, 0, 0
    )
    head = first[2]
    packets *= flows
    requests = requests * flows if read else 0
    total = link * flows
    mrd, dllp = max(1, ns(24, rate)), max(1, ns(8, rate))
    turnaround = 2 * c.pcieLinkLatencyNs + c.pcieSwitchLatencyNs + c.pcieCreditUpdateNs + dllp
    wait = 0
    if read and bidirectional:
        # The initial MRds issue while the first CplD makes its way back.
        tags = min(c.pcieTags, window // limit)
        if trunk:
            access = max(1, ns(first[1] + 20, c.pcie_rate))
            flight = (
                3 * c.pcieLinkLatencyNs
                + 2 * c.pcieSwitchLatencyNs
                + access
                + mrd
                + max(1, ns(24, c.pcie_rate))
            )
            # With both groups reading, the queue may be full of MRds
            # before the first completion arrives. The first CplD can
            # only be selected after a slot has opened for it. This wait
            # is outside the completion credit window.
            queued = max(0, min(requests, flows * tags) - c.pcieQueuePackets)
            credits = c.pcieNonPostedHeaderCredits
            first = queued * mrd + (queued // credits) * max(0, mrd + turnaround - credits * mrd)
            wait = max(0, first - flight)
            total += max(0, requests * mrd - max(flight, queued * mrd))
        else:
            total += max(0, requests - tags) * mrd

    reverse = packets + requests if bidirectional else requests
    if reverse:
        cadence = total / reverse
        ack = min(c.pcieAckEvery, max(1, math.ceil(c.pcieAckDelayNs / cadence)))
        update = max(1, math.ceil(c.pcieCreditUpdateNs / cadence))
        # Link ACKs are cumulative. UpdateFC has separate credit classes.
        controls = reverse // ack + min(packets, reverse // update)
        if read and bidirectional:
            controls += min(requests, reverse // update)
        total += controls * dllp
    if trunk:
        headers = c.pcieCompletionHeaderCredits if read else c.pciePostedHeaderCredits
        data = c.pcieCompletionDataCredits if read else c.pciePostedDataCredits
        capacity = min(headers, data // ceildiv(min(limit, c.pcieMps), 16))
        total = _window(total, packets, capacity, head + turnaround)[0]
    return head, total + wait, mrd


def _read_contention(c, single, flows, access_port, trunk_port, bidirectional):
    """Estimate lost overlap when MRds and returning CplDs meet at an edge.

    A switch returns the ingress credit when the frame *leaves* the
    egress queue. Under simultaneous reads, the two access links and two
    trunk directions can each be waiting for the next port. Approximate
    the blocked fraction by spreading excess read demand over those four
    queues. Several CplDs per MRd dilute request contention. Estimate
    steady-state pressure after the initial request burst.

    This is a queueing approximation, not a simulation of FC timer phases.
    Bound the penalty by the overlap possible on the directed ports.
    """
    requests = single.read_requests
    capacity = c.pcieQueuePackets
    if requests * flows <= capacity:
        return 0
    window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    tags = min(requests, c.pcieTags, window // min(c.pcieMrrs, window))
    demand = tags * flows * requests / single.completion_tlps
    blocked = min(1, max(0, demand - capacity) / (4 * capacity))
    if not blocked:
        return 0
    head, edge, mrd = access_port
    trunk_head, trunk, trunk_mrd = trunk_port
    # Each GPU can issue requests until the first peer needs the same
    # access port for a completion. On average half this initial burst
    # precedes contention. The first queue must also have had time to fill.
    flight = 3 * c.pcieLinkLatencyNs + 2 * c.pcieSwitchLatencyNs + 2 * mrd + trunk_mrd
    burst = min(tags, flight / mrd)
    occupied = 1 - max(capacity / flows, burst / 2) / requests

    load = flows * trunk_head / (head + mrd)
    if head <= c.pcieCreditUpdateNs:
        # Several completions can share a credit update. A busy trunk
        # hides stalls during both the initial burst and the steady train.
        blocked *= min(1, 1 / load) * min(1, edge / trunk)
    else:
        # A completion occupies the link for at least one credit-update
        # period. Only reads issued during the flight and first credit
        # cycle can overlap it at both ends of the access link.
        live = min(1, (flight + c.pcieCreditUpdateNs) / head)
        outstanding = burst * flows
        headers = c.pcieNonPostedHeaderCredits
        if mrd * c.pcieAckEvery < c.pcieAckDelayNs:
            # Cumulative ACKs allow the initial reads to run ahead. If
            # the first CplD is still serializing, some requests can wait
            # in the ingress credit window outside the egress queue.
            live *= min(1, outstanding * load / capacity)
            if flight < head:
                live *= min(1, outstanding / (capacity + headers))
        else:
            # With timer-driven ACKs, read admission is gated by the
            # non-posted header credits on the trunk.
            blocked *= min(1, outstanding * load / headers)
        blocked *= live**2

    # An idle edge can absorb the additional work. Conversely, at most
    # two independent trunk directions can interfere with one edge. For
    # opposite pairs half the work is already on the same directed trunk.
    overlap = max(0, min(edge, 2 * edge - trunk, 2 * trunk))
    return round(overlap * occupied * blocked / (2 if bidirectional else 1))


def pcie_exchange(c, operation, size, *, pattern="alltoall", trunk_lanes=16):
    """Predict the cyclic rounds in the pcie-exchange packet example.

    The size is bytes per ordered GPU pair. A single switch has numGpus
    endpoints. With multiple switches, numNodes is the switch count and
    gpusPerNode is the number of endpoints attached to each switch. Only
    cross-switch pairs participate in that case.
    """
    n = c.numNodes
    g = c.numGpus if n == 1 else c.gpusPerNode
    if c.ranks < 2 or (pattern != "alltoall" and (pattern != "aligned" or n == 1)):
        raise ValueError("Use alltoall or aligned remote pairs with two or more GPUs")
    if c.pcieTopology != "switch":
        raise ValueError("PCIe mesh exchanges require a switched topology")
    if not size:
        raise ValueError("PCIe exchange requires a positive message size")
    if type(trunk_lanes) is not int or trunk_lanes not in (1, 2, 4, 8, 16, 32):
        raise ValueError("Invalid PCIe trunk width")
    access = c.pcieLanes
    path = (access, trunk_lanes, access) if n > 1 else (access, access)
    single = pcie_transfer(c, operation, size, link_lanes=path)
    read = operation == "read"
    access_port = _mesh_port(c, size, read, access, 1)
    edge_head, edge_cost, edge_mrd = access_port
    fixed = len(path) * c.pcieLinkLatencyNs + (len(path) - 1) * c.pcieSwitchLatencyNs

    def rotation(bidirectional, count):
        fill = fixed + 2 * edge_head
        interference = 0
        if read:
            fill += fixed + 2 * edge_mrd
        drain = edge_cost - edge_head
        if n > 1:
            trunk_port = _mesh_port(
                c, size, read, trunk_lanes, g, trunk=True, bidirectional=bidirectional
            )
            head, cost, mrd = trunk_port
            fill += head + (mrd if read else 0)
            drain = max(drain, cost - head)
            if read:
                # Aligned groups have matching ordinal positions across
                # rotations. If the trunk leaves enough edge service
                # exposed, a blocked request can gate several GPUs.
                if pattern == "aligned" and cost < 2 * edge_cost:
                    shared = ordered_reads(c, int(size), trunk_lanes, bidirectional, count)
                    if shared is not None:
                        base = count * max(single.duration_ns, fill + drain)
                        return max(base, shared), max(0, shared - base)
                interference = _read_contention(
                    c, single, g, access_port, trunk_port, bidirectional
                )
        base = max(single.duration_ns, fill + drain)
        elapsed = max(base, fill + drain + interference)
        return count * elapsed, count * (elapsed - base)

    # In an even switch ring, only the opposite group sends back on the
    # same switch pair. The other offsets use different return paths.
    peers = g if pattern == "alltoall" else 1
    rounds = g - 1 if n == 1 else (n - 1) * peers
    duplex = rounds if n == 1 else peers if n % 2 == 0 else 0
    duration = contention = 0
    for paired, count in ((True, duplex), (False, rounds - duplex)):
        if count:
            elapsed, exposed = rotation(paired, count)
            duration += elapsed
            contention += exposed
    copies = rounds * c.ranks
    requests = copies * single.read_requests
    completions = copies * single.completion_tlps
    writes = copies * single.write_tlps
    hops = len(path) * (requests + completions + writes)
    return PcieExchange(duration, rounds, requests, completions, writes, hops, contention)
