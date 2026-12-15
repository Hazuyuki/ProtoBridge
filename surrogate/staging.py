# SPDX-License-Identifier: GPL-2.0-only
"""Finite staging pools in a synchronous, detailed RDMA exchange.

Each record represents one entire work request, including all its MTUs and
TLPs. The critical path follows the availability of bytes in two different
pools. Source bytes return at CQ observation, destination bytes after H2D.
"""

from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass
from heapq import heappop, heappush

from .fabric import ceildiv, local_path, ns, remote_exchange

# Limit the dependency graph. Larger workloads use the steady rates in rdma.py.
MAX_REQUESTS = 8192
MAX_REQUESTS_PER_RANK = 256
_RELEASE, _SEND, _TRUNK, _SPINE, _RECEIVE, _WRITE, _ACK, _ACK_SPINE = range(8)


def _controls(c, size):
    """Return-link ACK and credit-update traffic for a stream of posted writes."""
    packets = ceildiv(size, c.pcieMps)
    step = max(1, ns(c.pcieMps + 24, c.pcie_rate))
    update = max(1, ceildiv(c.pcieCreditUpdateNs, step))
    ack = min(c.pcieAckEvery, max(1, ceildiv(c.pcieAckDelayNs, step)))
    return (packets // update + packets // ack) * max(1, ns(8, c.pcie_rate))


def _posted_window(c, queue_ns):
    """Return the posted-write window and the delay to enter a full switch.

    The egress queue holds only part of the writes in flight. Once a
    read enters it, arbitration can pick the read ahead of unrelated
    writes. Older writes still waiting for admission must enter first.
    Deduct a link round trip and half a credit-update period for credits
    that have left the switch but have yet to return to the requester.
    """
    credits = min(c.pciePostedHeaderCredits, c.pciePostedDataCredits // (c.pcieMps // 16))
    service = queue_ns // c.pcieQueuePackets
    window = c.gpusPerNode * credits * service
    flight = (
        2 * c.pcieLinkLatencyNs
        + c.pcieSwitchLatencyNs
        + c.pcieCreditUpdateNs // 2
        + service
        + max(1, ns(8, c.pcie_rate))
    )
    return window, max(0, window - queue_ns - flight)


@dataclass(frozen=True)
class StagedWork:
    size: int
    submit: int
    issue_gap: int
    upload: int
    d2h: int
    h2d: int
    download: int
    requests: int
    head: int
    fill: int
    wire: int
    source: int
    sink: int
    ack: int
    local: int = 0


class StagedExchange:
    """Schedule ordered peer writes over local, uplink and receiving ports."""

    def __init__(self, c, chunks, dense, queue_ns):
        self.c = c
        self.dense = dense
        self.shared = c.pcieTopology == "switch"
        self.private = c.interNodeTopology == "fullmesh"
        self.proxy = self.private or c.interNodeTopology == "rail"
        self.proxy_delay = local_path(c).fixed if self.proxy else 0
        self.spines = (
            (c.interNodeSpines or c.gpusPerNode) if c.interNodeTopology == "leafspine" else 0
        )
        self.queue_ns = queue_ns
        self.sequence = []
        g = c.gpusPerNode
        for rank in range(c.ranks):
            # Each source skips its own host. Reductions use matching rails.
            peers = range(c.ranks) if dense else range(rank % g, c.ranks, g)
            self.sequence.append(
                [(peer, chunk) for peer in peers if peer // g != rank // g for chunk in chunks]
            )
        self.total = sum(w.size for _, w in self.sequence[0])
        self.fits = self.total <= c.rdmaStagingBufferBytes
        self.posted_ns, self.admission_ns = _posted_window(c, queue_ns)
        self.first_send = 0
        self.bursts = {}
        self.thresholds = []
        self.elapsed = []
        if c.collective == "allreduce" and self.fits and 2 * self.total > c.rdmaStagingBufferBytes:
            # Both remote phases use the same WR sequence. The first
            # may finish while ACKs are still returning from host memory.
            # Precompute how much issue time the preceding requests in
            # the second phase can hide for each byte threshold.
            ports = g if self.shared else 1
            width = ceildiv(g, self.spines) if self.spines else 1
            used = elapsed = 0
            for _, w in self.sequence[0]:
                used += w.size
                self.thresholds.append(used)
                self.elapsed.append(elapsed)
                elapsed += max(w.upload * ports, w.wire * width, w.source * ports)
        self.events = []
        self.control = {size: _controls(c, size) for size in {w.size for w in chunks}}
        self.index = [0] * c.ranks
        self.available = [c.rdmaStagingBufferBytes] * c.ranks
        self.pending = [deque() for _ in range(c.ranks)]
        self.waiting = [deque() for _ in range(c.ranks)]
        self.sendq = [deque() for _ in range(c.ranks)]
        self.reads = [deque() for _ in range(c.ranks)]
        self.issued = [0] * c.ranks
        self.tx = [0] * c.ranks
        self.rx = [0] * c.ranks
        self.dma = [0] * c.ranks
        self.write = [0] * c.ranks
        self.deliver = [0] * c.ranks
        self.up = [0] * c.numNodes
        self.down = [0] * c.numNodes
        self.window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes, c.pcieTags * c.pcieMrrs)
        self.gaps = [deque(maxlen=c.pcieQueuePackets) for _ in range(c.numNodes)]
        self.trunk = defaultdict(int)
        self.trunk_heads = {}
        self.spine = defaultdict(int)
        self.local = defaultdict(int)
        self.allocated = [0] * c.ranks
        self.ready = self.quiet = self.reuse = 0

    def _launch(self, now, src):
        """Reserve whole bytes in issue order, including a short final chunk."""
        g = self.c.gpusPerNode
        host = src // g
        group = []
        sequence = self.sequence[src]
        upload = 0
        while self.index[src] < len(sequence):
            k = self.index[src]
            _, w = sequence[k]
            if self.available[src] < w.size:
                break
            self.available[src] -= w.size
            self.index[src] += 1
            start = max(self.dma[src], now)
            if self.shared:
                start = max(self.up[host], start)
                self.up[host] = start + w.upload
            self.dma[src] = start + w.upload
            upload += w.upload
            # In the initial synchronized burst, all g GPUs share the uplink.
            finish = g * upload if self.shared and not now else self.dma[src]
            group.append((finish, k, w))
        pending = self.sendq[src]
        idle = not pending
        for finish, k, w in group:
            # A GPU doorbell cannot pass outstanding D2H writes from the
            # same requester. A CPU can ring after the individual copy.
            if self.c.rdmaInitiator == "gpu":
                finish = group[-1][0]
            ready = max(self.issued[src], finish + w.d2h - w.upload + w.submit)
            if self.shared and self.fits and self.c.rdmaInitiator == "cpu":
                # The WQE fetch and then the payload read compete with
                # the remaining synchronized D2H writes. Refill traffic
                # has separate, asynchronous issue times in _send.
                ready += min(2 * self.admission_ns, max(0, group[-1][0] - ready))
                if src == 0 and k == 0:
                    self.first_send = ready
            self.issued[src] = ready + w.issue_gap
            pending.append((ready, k))
        if idle and pending:
            self._arm_send(src, now)

    def _arm_send(self, src, now):
        """Schedule only the FIFO head, allowing reads ahead of transmission."""
        ready, k = self.sendq[src][0]
        ready = max(ready, now)
        if self.shared:
            # Several short payloads may share the NIC's read window.
            # Recycle their slots on DMA completion. A large transfer
            # monopolizes the window until its last batch of reads.
            active = self.reads[src]
            w = self.sequence[src][k][1]
            while active and active[0][0] <= ready:
                active.popleft()
            used = min(self.window, w.size) + sum(amount for _, amount, _ in active)
            tags = min(self.c.pcieTags, ceildiv(w.size, self.c.pcieMrrs)) + sum(
                n for _, _, n in active
            )
            while used > self.window or tags > self.c.pcieTags:
                end, amount, n = active.popleft()
                ready = max(ready, end)
                used -= amount
                tags -= n
        else:
            ready = max(ready, self.tx[src])
        heappush(self.events, (ready, _SEND, src, k))

    def _down(self, now, host, service, w):
        """Reserve downstream bandwidth after a host-memory read.

        The receiver may already have scheduled a future H2D copy. A read
        fitting one tag window can use the idle interval before that copy,
        allowing for a queue of older writes at its requester.
        """
        holes = self.gaps[host]
        if w.size <= self.window and now < self.down[host]:
            for i, (a, b) in enumerate(holes):
                start = max(a, now)
                if start + service + self.queue_ns <= b:
                    holes[i] = (start + service, b)
                    return start
        start = max(now, self.down[host])
        if now > self.down[host]:
            holes.append((self.down[host], now))
        self.down[host] = start + service
        return start

    def _send(self, now, src, k, w):
        host = src // self.c.gpusPerNode
        issued = now
        self.sendq[src].popleft()
        # At the NIC a non-posted read waits behind ordered PCIe writes.
        now = max(now, self.write[src])
        if self.shared:
            if self.c.rdmaInitiator == "cpu" and not self.fits:
                now += min(self.queue_ns, max(0, self.up[host] - now))
            self.up[host] = max(self.up[host], now) + w.requests
            now = self._down(now, host, w.source + self.control[w.size], w)
        finish = now + w.source
        if self.shared and not self.fits and not self.dense and self.c.numNodes > 2:
            # Matching ordinals on several hosts converge on one target.
            # Beyond the combined outstanding read windows, completions
            # must take turns on the shared port. Delay the tail at the
            # requester without reserving that port a second time.
            ports = self.c.gpusPerNode
            excess = max(0, w.size - ports * self.window)
            finish += (ports - 1) * w.source * excess // w.size
        if self.shared:
            active = self.reads[src]
            tags = min(self.c.pcieTags, ceildiv(w.size, self.c.pcieMrrs))
            end = max(finish, active[-1][0]) if active else finish
            active.append((end, min(w.size, self.window), tags))
        if self.proxy:
            # Private inter-host links can run in parallel. A rail has a
            # single transmitter for the corresponding local ordinal.
            g = self.c.gpusPerNode
            dst = self.sequence[src][k][0] % g
            arrival = max(finish, now + w.wire)
            if src % g != dst:
                port = (src, dst) if self.c.intraNodeTopology == "fullmesh" else src
                self.local[port] = max(self.local[port], now) + w.local
                arrival = max(arrival, self.local[port]) + self.proxy_delay
                self.tx[src] = finish if self.private else max(finish, self.local[port])
            else:
                self.tx[src] = finish if self.private else arrival
        else:
            self.tx[src] = max(finish, max(self.tx[src], now) + w.wire)
            arrival = self.tx[src]
        if self.sendq[src]:
            self._arm_send(src, issued)
        step = _RECEIVE if self.c.interNodeTopology == "tor" else _TRUNK
        if (
            self.shared
            and not self.fits
            and (self.spines or self.c.interNodeTopology == "host")
            and w.wire >= (self.spines or 1) * w.source
        ):
            # When the trunk is slower, MTUs from simultaneous PCIe
            # reads merge into one burst. Reserve trunk bandwidth from
            # the leading arrival instead of waiting for each entire DMA.
            dst = self.sequence[src][k][0]
            key = self._trunk_port(src, dst), issued, k
            arrival = self.bursts.setdefault(key, arrival)
        heappush(self.events, (arrival, step, src, k))

    def _trunk_port(self, src, dst):
        """First shared link on the route, also used for the reverse ACK."""
        g = self.c.gpusPerNode
        if self.spines:
            return src // g, dst % g % self.spines
        if self.proxy:
            return src // g, dst if self.private else dst % g
        return src // g, dst // g

    def _forward(self, now, step, src, k):
        """The switch interleaves simultaneous arrivals at fragment granularity."""
        groups = defaultdict(list)
        g = self.c.gpusPerNode
        while True:
            dst, w = self.sequence[src][k]
            if step == _TRUNK:
                port = self._trunk_port(src, dst)
            elif step == _SPINE:
                port = (dst // g, dst % g % self.spines)
            else:
                port = dst
            groups[port].append((src, k, w))
            if not self.events or self.events[0][:2] != (now, step):
                break
            _, _, src, k = heappop(self.events)
        free = self.trunk if step == _TRUNK else self.spine if step == _SPINE else self.rx
        uplink = self.spines and step == _TRUNK
        forward = step != _RECEIVE and not self.private
        for port, arrivals in groups.items():
            begin = now - arrivals[0][2].wire
            interleaved = step != _TRUNK and any(
                (src, k) in self.trunk_heads for src, k, _ in arrivals
            )
            if interleaved:
                # Host trunks and spine links multiplex several GPUs.
                # The receiver has already forwarded part of this burst
                # by the time its tails arrive. Preserve the head times.
                begin = min(self.trunk_heads.pop((src, k), now - w.wire) for src, k, w in arrivals)
            start = max(begin, free[port])
            end = start + sum(work.wire for _, _, work in arrivals)
            if interleaved:
                end = max(end, now + sum(w.head for _, _, w in arrivals[1:]))
            free[port] = end
            # A shared trunk stripes each burst across the destination
            # GPUs. On equal-rate Clos links preserve this interleaving
            # through the spine when a staging refill depends on the
            # last MTU. A fully posted train can stream at link rate.
            combined = self.spines and not self.fits and forward
            split = (
                step == _TRUNK
                and self.c.interNodeTopology == "host"
                and len({self.sequence[src][k][0] for src, k, _ in arrivals}) > 1
            )
            if split or (combined and (len(arrivals) > 1 or interleaved)):
                head = start
                for src, k, w in arrivals:
                    self.trunk_heads[src, k] = head
                    head += w.head
            remaining = 0
            for src, k, w in reversed(arrivals):
                tail = end - remaining
                if forward:
                    heappush(self.events, (tail, _SPINE if uplink else _RECEIVE, src, k))
                    if not combined:
                        remaining += w.wire if uplink else w.head
                else:
                    # With all receives posted, DMA can stream during the
                    # burst. With a finite pool, its releases follow the
                    # last fragment of each interleaved transfer.
                    start_write = tail + w.fill - w.sink
                    if interleaved:
                        start_write = max(now, start_write)
                    heappush(self.events, (start_write, _WRITE, src, k))
                    if interleaved and self.fits:
                        # The earlier transfers can consume one DMA slot
                        # each during the incoming packet train.
                        remaining += min(w.wire, max(w.head, w.sink))
                    else:
                        remaining += w.wire if self.fits else w.head

    def _receive(self, now, src, k, dst, w):
        # AcquireReceiveStaging grants buffers in FIFO order. Until the
        # head can run, leave the shared bus available for other ranks.
        q = self.pending[dst]
        if not q or q[0] != (src, k):
            q.append((src, k))
            if len(q) > 1:
                return
        host = dst // self.c.gpusPerNode
        start = max(now, self.write[dst])
        occupied = self.waiting[dst]
        while self.allocated[dst] + w.size > self.c.rdmaStagingBufferBytes:
            release, size = occupied[0]
            if release > now:
                heappush(self.events, (release, _WRITE, src, k))
                return
            occupied.popleft()
            self.allocated[dst] -= size
        q.popleft()
        if q:
            heappush(self.events, (now, _WRITE, *q[0]))
        self.allocated[dst] += w.size
        if self.shared:
            start = max(start, self.up[host])
            self.up[host] = start + w.sink + self.control[w.size]
        done = start + w.sink
        if not self.shared and self.tx[dst] > start:
            done += min(self.tx[dst] - start, w.requests + self.control[w.size])
        self.write[dst] = done
        # The bulk path acknowledges the host copy before the GPU copy.
        heappush(self.events, (done, _ACK, src, k))
        start = max(done, self.deliver[dst], self.dma[dst])
        if self.shared:
            # A future H2D read does not reserve the whole upstream link
            # while its requester waits for an earlier download. The
            # other ports can each drain a queue of posted writes in the
            # gap. Keep the original earliest start for the actual copy.
            overlap = (self.c.gpusPerNode - 1) * self.queue_ns
            self.up[host] = max(start - overlap, self.up[host]) + w.requests
            if self.fits:
                # The H2D read can wait behind other NICs' posted writes.
                # Earlier GPU copies can hide that wait.
                writes = (self.c.gpusPerNode - 1) * w.sink
                start = max(start, done + min(self.admission_ns, max(0, writes - self.queue_ns)))
            start = self._down(start, host, w.download + self.control[w.size], w)
        self.deliver[dst] = start + w.download
        occupied.append((start + w.h2d, w.size))
        self.ready = max(self.ready, start + w.h2d)

    def _release(self, now, src, w):
        self.available[src] += w.size
        self._launch(now, src)
        if self.index[src] != len(self.sequence[src]):
            return
        after = self.available[src]
        before = after - w.size
        if self.thresholds:
            # Of the uploads newly enabled by this ACK, the first
            # has the least preceding traffic to hide the wait.
            i = bisect_right(self.thresholds, before)
            if i < len(self.thresholds) and self.thresholds[i] <= after:
                self.reuse = max(self.reuse, now - self.elapsed[i])
        elif before < self.sequence[src][0][1].size <= after:
            self.reuse = max(self.reuse, now)

    def _queue_drain(self):
        """Approximate queue drain missed by scheduling whole WRs.

        The PCIe requester can leave a queue of posted writes in front
        of a read when a staging pool turns over. At most one queue per
        turnover is exposed, bounded by one chunk per submitting port.
        CPU doorbells can arrive while other GPU copies are still being
        issued. On the shared link, reads beyond the first tag window
        must also wait for those copies. These waits overlap.
        """
        c = self.c
        w = self.sequence[0][0][1]
        ports = c.gpusPerNode if self.shared else 1
        turns = (self.total - 1) // c.rdmaStagingBufferBytes
        drain = turns * min(w.upload, self.queue_ns)
        if self.shared:
            slots = c.rdmaStagingBufferBytes // w.size
            if slots == 1:
                # No subsequent full upload can queue behind the first.
                # Only reads beyond the initial window need a refill.
                spill_bytes = max(0, w.size - self.window)
                return turns * spill_bytes * w.source // w.size
            # The first upload starts on an empty pool. Only the
            # remaining slots in a batch contribute queued writes.
            drain = drain * (slots - 1) // slots
        if self.shared and c.rdmaInitiator == "cpu" and w.size > self.window:
            peers = len({peer for peer, _ in self.sequence[0]})
            concurrent = min(peers, c.rdmaStagingBufferBytes // w.size)
            spill = (w.size - self.window) / w.size
            delay = min(self.queue_ns, spill * w.upload) + min(self.queue_ns, spill * w.source)
            if self.fits:
                # All peers can be in flight together. Only the final
                # admission stall remains exposed after the burst.
                concurrent = min(concurrent, 2)
                delay = min(delay, self.admission_ns)
            drain = max(drain, round((concurrent - 1) * delay))
        return ports * drain

    def _incast_drain(self, ready):
        """Exposed time when incoming writes overlap the initial upload.

        All hosts visit peers in rank order. The first target can receive
        a burst from every other host while still uploading its own data.
        The GPU and NIC then both write to the shared upstream link. Ordered
        reads behind these writes leave the downstream link temporarily idle.
        Estimate its missed overlap from the two directional service totals.
        """
        if not self.first_send:
            return 0
        g = self.c.gpusPerNode
        work = self.sequence[0]
        first = work[0][1]
        upload = g * sum(w.upload for _, w in work)
        remaining = upload - self.first_send - first.fill
        if remaining <= 0:
            return 0
        sink = g * sum(w.sink for _, w in work)
        # One NIC read and one GPU read, with reverse ACKs and UpdateFC.
        control = g * sum(self.control[w.size] for _, w in work)
        upstream = upload + sink + control + 2 * g * sum(w.requests for _, w in work)
        downstream = g * sum(w.source + w.download for _, w in work) + 2 * control
        # Allow overlap for traffic to the first peer host or two posted
        # windows and the pipeline fill. Admission of the first two reads
        # already delayed the start. Count only the additional stall, at
        # most the duration of both competing sets of writes.
        overlap = max(upload // (self.c.numNodes - 1), 2 * self.posted_ns + first.fill)
        overlap += 2 * self.admission_ns
        exposed = max(0, upstream + downstream - overlap - ready)
        return min(exposed, remaining + min(remaining, sink))

    def _aligned_target(self):
        """Completion of the last target on a shared PCIe switch.

        With matching rails, each source visits the last target at the
        same peer offset. Every NIC on that target receives a train from
        every other host. Interleaved writes keep the H2D engines waiting
        for the tail of a complete work request, even if a whole-request
        schedule was able to retire some of them earlier.
        """
        peers = self.c.numNodes - 1
        g = self.c.gpusPerNode
        if (
            self.dense
            or not self.fits
            or not self.shared
            or g < 2
            or len(self.sequence[0]) != peers
        ):
            return 0
        w = self.sequence[0][0][1]
        total = g * peers
        launch = total * w.upload + w.d2h - w.upload + w.submit
        # The first NIC can issue to this peer while the other
        # completion streams for the preceding peer are finishing.
        c = self.c
        cap = min(
            c.pcieCompletionHeaderCredits * c.pcieMps, c.pcieCompletionDataCredits * 16, self.window
        )
        lead = (g - 1) * min(w.source, cap * w.source // w.size)
        earlier = g * (peers - 1) * w.source
        first = max(launch, (self.first_send or launch) + earlier - lead)
        control = self.control[w.size]
        # Up to one posted window remains in flight as the first
        # completed WR starts an H2D read in the opposite direction.
        writes = max(0, total * (w.sink + control) - self.posted_ns)
        copies = total * (w.download + control) + w.h2d - w.download
        return first + w.fill + writes + copies

    def _gpu_burst(self):
        """Estimate a dense GPU-initiated exchange with all uploads posted.

        After the last D2H copy, payload reads and H2D completions can
        interleave at fragment granularity. Reserving the downstream port
        for whole WRs can create artificial gaps on the final target host.
        With one WR per peer and no pool turnover, the busy period on each
        host is bounded by the slowest of issue, DMA and network service,
        plus the initial fill and a local proxy hop where applicable.
        """
        c = self.c
        g = c.gpusPerNode
        count = len(self.sequence[0])
        if (
            not self.dense
            or not self.shared
            or not self.fits
            or c.rdmaInitiator != "gpu"
            or g < 2
            or count != g * (c.numNodes - 1)
        ):
            return None
        w = self.sequence[0][0][1]
        transfers = g * count
        launch = transfers * w.upload + w.d2h - w.upload + w.submit
        control = self.control[w.size]
        up = transfers * (w.sink + 2 * w.requests + control)
        down = transfers * (w.source + w.download + 2 * control)
        network = remote_exchange(c, w.size, True)
        service = max(up, down, network, count * w.issue_gap)
        return launch + w.fill + service + self.proxy_delay

    def _trunk_train(self):
        """Estimate a synchronized refill train on a single host pair.

        When all NICs share one trunk, the switch interleaves their MTUs.
        Scheduling whole WRs can retire the first rank too early and let
        it start the next batch before the trunk has drained. Estimate
        the wire plus exposed refill time independently of the PCIe path.
        With several remote hosts, their trunks progress independently.
        """
        if (
            not self.shared
            or self.fits
            or self.c.numNodes != 2
            or self.c.interNodeTopology != "host"
        ):
            return 0
        g = self.c.gpusPerNode
        work = self.sequence[0]
        first = work[0][1]
        pool = self.c.rdmaStagingBufferBytes
        available = pool
        reads = 0
        slots = 0
        batch = 0
        for _, w in work:
            if w.size > available:
                break
            available -= w.size
            batch += w.upload
            slots += 1
            reads += w.source + self.control[w.size]
        # GPU doorbells follow the queued uploads. A CPU can submit
        # after the first copy and subsequently overlap the refill with
        # the remaining ranks (mean position in the service order).
        launch = refill = g * batch
        if self.c.rdmaInitiator == "cpu":
            launch = g * first.upload
            refill = (g + 1) * first.upload // 2
        fill = first.submit + first.d2h - first.upload + first.fill
        wire = g * sum(w.wire for _, w in work)
        # Limit exposed refill to an upload batch and the first WR on
        # the trunk. Later responses can overlap the next upload.
        turns = (self.total - 1) // pool
        stall = min(g * batch + first.wire, refill + fill)
        if slots == 1:
            # With a single outstanding request the early finishers
            # can overlap the rest of the ranks' uploads.
            stall = max(0, stall - (g - 1) * first.upload // 2)

        # The remote NIC can issue an ACK after the first wire sweep,
        # pipeline fill and host write (mean position). Compare that
        # time with the end of the reads on the reverse path. Late reads
        # can overlap the next refill. Estimate the exposed fraction
        # over one upload and read sweep.
        response = g * first.wire + first.fill + (g + 1) * first.sink // 2
        sweep = max(1, g * (first.upload + first.source))
        exposed = max(0, min(sweep, response - g * reads))
        return launch + fill + wire + turns * stall * exposed // sweep

    def run(self):
        """Return data-ready time, CQ tail and wait for reuse by the next phase."""
        g = self.c.gpusPerNode
        for src in range(self.c.ranks):
            self._launch(0, src)
        while self.events:
            now, step, src, k = heappop(self.events)
            dst, w = self.sequence[src][k]
            if step == _RELEASE:
                self._release(now, src, w)
            elif step == _SEND:
                self._send(now, src, k, w)
            elif step in (_TRUNK, _SPINE, _RECEIVE):
                self._forward(now, step, src, k)
            elif step == _WRITE:
                self._receive(now, src, k, dst, w)
            else:
                if step == _ACK_SPINE:
                    # The ACK can encounter more traffic on the second
                    # link while queued on the first, including data
                    # that had not reached the spine when it was sent.
                    port = src // g, src % g % self.spines
                    now = max(now, self.spine[port])
                else:
                    # A shared root can reserve DMA bandwidth ahead of NIC issue.
                    tx = min(self.tx[dst], now + w.wire) if self.shared else self.tx[dst]
                    link = self.trunk.get(self._trunk_port(dst, src), 0)
                    now = max(now, tx, link)
                    if self.spines:
                        heappush(self.events, (now, _ACK_SPINE, src, k))
                        continue
                ack = max(now, self.rx[src]) + w.ack
                if src % g != dst % g:
                    ack += self.proxy_delay
                heappush(self.events, (ack, _RELEASE, src, k))
                self.quiet = max(self.quiet, ack)
        drain = self._queue_drain()
        incast = self._incast_drain(self.ready + drain)
        trunk = self._trunk_train()
        burst = max(self.ready + drain, self._aligned_target())
        ready = max(burst + incast, trunk)
        drain += incast
        quiet = self.quiet + drain
        if trunk:
            quiet = max(quiet, trunk + self.sequence[0][-1][1].ack)
        continuous = self._gpu_burst()
        if continuous is not None:
            ready = min(ready, continuous)
            quiet = min(quiet, continuous + self.sequence[0][-1][1].ack)
        return ready, max(0, quiet - ready), max(0, min(quiet, self.reuse + drain) - ready)
