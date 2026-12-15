# SPDX-License-Identifier: GPL-2.0-only
"""Bounded two-rank Tree correction for unequal stripe serialization times.

An otherwise regular reduction can send one short tail a tick earlier than
its neighbours. The resulting credits reach the switch mixed with the return
data. Round-robin egress then puts successive data cohorts on an already
occupied port. This effect disappears when the ingress times round equally.
"""

from heapq import heappop, heappush
from itertools import count

from .fabric import ceildiv, ns, wire_bytes


def _runs(ports, start, width):
    """Group adjacent lanes with identical availability, wrapping at the end."""
    size = len(ports)
    first = start
    for i in range(1, width + 1):
        last = (start + i) % size
        if i == width or ports[first] != ports[last]:
            yield first, (last - first) % size or size
            first = last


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
        ports = ingress[side]
        for start, n in _runs(ports, base, width):
            begin = max(now, ports[start])
            latest = begin + tx
            for lane in range(start, start + n):
                ports[lane % lanes] = latest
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
            ports = egress[side]
            for start, n in _runs(ports, cursor[side], width):
                begin = max(now, ports[start])
                for lane in range(start, start + n):
                    ports[lane % lanes] = begin + service
                if key is not None:
                    arrival = begin + service + path.latency + path.switch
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
