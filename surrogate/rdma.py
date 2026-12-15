# SPDX-License-Identifier: GPL-2.0-only
"""Bounded analytical model for the detailed RDMA submission path.

The unit of scheduling is a work request. A regular train of work requests
is evaluated using its fill, slowest resource and outstanding window. No
ns-3 runtime, traces or per-packet event queue are needed.
"""

from collections import deque
from dataclasses import dataclass, replace

from .fabric import ceildiv, local_path, ns, remote_path, spine_load, wire_bytes
from .pcie import PcieTransfer, pcie_transfer
from .schedule import Stage
from .staging import MAX_REQUESTS, MAX_REQUESTS_PER_RANK, StagedExchange, StagedWork


def _staged_writers(c):
    """Independent ingress links contributing to a shared host port."""
    if c.algorithm == "hierarchical" and c.rdmaDataPath == "staged" and c.pcieTopology == "switch":
        return c.gpusPerNode
    return 1


def _dma(c, read, size, offset, host):
    """NIC reads a payload/WQE or writes a payload/CQE."""
    source = (c.rdmaHostReadGbps if host else c.rdmaHbmReadGbps) if read else 0
    sink = 0 if read else (c.rdmaHostWriteGbps if host else c.rdmaHbmWriteGbps)
    if c.pcieModel == "tlp":
        return pcie_transfer(
            c,
            "read" if read else "write",
            size,
            address=offset,
            host=host,
            source_gbps=source,
            destination_gbps=sink,
            ingress_ports=_staged_writers(c) if host and not read else 1,
        )
    bus = c.rdmaPcieReadGbps if read else c.rdmaPcieWriteGbps
    service = max(ns(size, bus), ns(size, source or sink))
    return PcieTransfer(service, service)


def _copy_train(c, size, to_gpu):
    """Copy engines and the PCIe path progress concurrently."""
    latency = c.rdmaH2dNs if to_gpu else c.rdmaD2hNs
    src = c.rdmaHostReadGbps if to_gpu else c.rdmaHbmReadGbps
    dst = c.rdmaHbmWriteGbps if to_gpu else c.rdmaHostWriteGbps
    engine = ns(size, c.rdmaH2dGbps if to_gpu else c.rdmaD2hGbps)
    if c.pcieModel == "tlp":
        copy = pcie_transfer(
            c,
            "read" if to_gpu else "write",
            size,
            host=True,
            source_gbps=src,
            destination_gbps=dst,
            ingress_ports=1 if to_gpu else _staged_writers(c),
        )
        return replace(
            copy,
            duration_ns=max(copy.duration_ns, engine) + latency,
            service_ns=max(copy.service_ns, engine),
        )
    service = max(engine, ns(size, src), ns(size, dst))
    return PcieTransfer(service + latency, service)


def _copy(c, size, to_gpu):
    if c.rdmaDataPath != "staged":
        return 0
    return _copy_train(c, size, to_gpu).duration_ns


def _submission(c, count, *, stage_gap=None):
    """Producer, publication, doorbell, WQE fetch and CQ observation."""
    cpu = c.rdmaInitiator == "cpu"
    build = c.rdmaCpuWqeBuildNs if cpu else c.rdmaGpuWqeBuildNs
    publish = c.rdmaCpuPublishNs if cpu else c.rdmaGpuPublishNs
    bell = c.rdmaCpuDoorbellNs if cpu else c.rdmaGpuDoorbellNs
    poll = c.rdmaCpuPollNs if cpu else c.rdmaGpuPollNs
    handoff = c.rdmaCpuHandoffNs if cpu and c.rdmaDataPath != "host" else 0
    workers = c.rdmaCpuWorkers if cpu else c.rdmaGpuProducers
    qps = min(c.rdmaQpsPerPeer, workers) if c.rdmaMapQpByProducer else c.rdmaQpsPerPeer
    timeout = 0
    if c.rdmaDoorbellBatch > 1:
        timeout = c.rdmaBatchTimeoutNs
        if count >= qps * c.rdmaDoorbellBatch and (
            c.rdmaDataPath != "staged" or stage_gap is not None
        ):
            tick = max(ceildiv(build * qps, workers), publish, stage_gap or 0)
            timeout = min(timeout, tick * (c.rdmaDoorbellBatch - 1))
    cq = c.rdmaCqWriteNs + poll
    if c.pcieModel == "tlp":
        bell += pcie_transfer(c, "write", c.rdmaDoorbellBytes, host=cpu).duration_ns
        cq += _dma(c, False, c.rdmaCqeBytes, 0, cpu).duration_ns
    wqe = _dma(c, True, c.rdmaWqeBytes, 0, cpu)
    fetch = wqe.duration_ns + c.rdmaWqeFetchNs
    start = handoff + build + publish + timeout + bell + fetch
    gap = max(
        ceildiv(build, workers),
        ceildiv(publish, qps),
        wqe.service_ns,
        ceildiv(c.rdmaWqeFetchNs, qps),
    )
    return start, cq, gap, qps


def _control(c, size=0):
    path = remote_path(c)
    if size:
        size = max(size + 10, wire_bytes(c, size, c.interNodeFabricType))
    return (
        path.fixed
        + ns(size + 41, path.gbps)
        + (path.hops - 1) * ns(size + 39, path.gbps, switch=True)
    )


def _fragments(c, size, native, lanes=1):
    """Native operations reserve immediate-data space. Bulk writes rebalance."""
    if native:
        efficiency = 0.95 if c.soRoceWireEfficiency == -1 else c.soRoceWireEfficiency
        cap = max(1, min(c.rdmaMtu - 14, int(c.rdmaMtu * efficiency) - 4))
        span = min(cap, size)
        wire = max(span + 10, wire_bytes(c, span, c.interNodeFabricType))
    else:
        total = wire_bytes(c, size, c.interNodeFabricType)
        # The first hop to a different ordinal can use several private
        # links. SendBulkWireTransferSizeImpl keeps a piece per device.
        chunks = max(lanes, ceildiv(total, min(c.rdmaMtu, c.bulkChunkSize)))
        wire = ceildiv(total, chunks)
        span = ceildiv(size, ceildiv(total, wire))
    count = ceildiv(size, span)
    tail = size - (count - 1) * span
    if native:
        last = max(tail + 10, wire_bytes(c, tail, c.interNodeFabricType))
    else:
        last = total - (count - 1) * wire
    return count, span, tail, wire, last


def _stream(c, read, address, span, count):
    """Time to first MTU and service of the full MTUs that follow it.

    The request split pattern repeats every 4 KiB. Sample at most sixteen
    offsets from the interior, even for a multi-GiB transfer.
    """
    host = c.rdmaDataPath != "gpudirect"
    first = _dma(c, read, span, address, host)
    latency = c.rdmaDmaReadNs if read else c.rdmaDmaWriteNs
    if count <= 1 or span % 4096 == 0 or c.pcieModel != "tlp":
        service = first.service_ns * count
    else:
        points = min(16, count)
        sample = sum(
            _dma(c, read, span, address + (i * count // points) * span, host).service_ns
            for i in range(points)
        )
        service = round(sample * count / points)
    return latency + first.duration_ns, service


@dataclass(frozen=True)
class Flow:
    stages: tuple
    ack: int
    service: int
    network: int
    source: int
    sink: int
    first_tx: int

    @property
    def ready(self):
        return sum(stage.duration_ns for stage in self.stages)

    @property
    def completion(self):
        return self.ready + self.ack


def _payload(c, size, native, read, lanes=1):
    path = remote_path(c)
    count, span, tail, wire, last = _fragments(c, size, native, lanes)
    src, dst = c.rdmaLocalAddress, c.rdmaRemoteAddress
    if read:
        src, dst = dst, src
    if c.rdmaDataPath == "staged":
        src = dst = 0
    full = count - int(tail != span)
    fetch, source = _stream(c, True, src, span, full)
    store, sink = _stream(c, False, dst, span, full)
    tx = ns(wire + 41, path.gbps)
    forward = ns(wire + 39, path.gbps, switch=True)
    flight = path.fixed + (path.hops - 1) * forward
    network = full * tx
    head = fetch + tx + flight + store
    service = max(network, source, sink)
    delay = head + round(service * (full - 1) / full)
    if full != count:
        # A shorter final packet can drain before the next full-packet slot.
        fetch_tail = _dma(c, True, tail, src + full * span, c.rdmaDataPath != "gpudirect")
        store_tail = _dma(c, False, tail, dst + full * span, c.rdmaDataPath != "gpudirect")
        tx_tail = ns(last + 41, path.gbps)
        ready = max(fetch_tail.service_ns, tx) + tx_tail - tx
        delay += max(
            store_tail.service_ns, ready + store_tail.duration_ns + c.rdmaDmaWriteNs - store
        )
        source += fetch_tail.service_ns
        sink += store_tail.service_ns
        network += tx_tail
        service = max(network, source, sink)
    if c.soTxWindow and count > c.soTxWindow:
        rtt = tx + flight + store + _control(c)
        if not native:
            rtt += fetch
        gap = max(0, rtt - round(service * c.soTxWindow / count))
        delay += ((count - 1) // c.soTxWindow) * gap
        service = max(service, round(count * rtt / c.soTxWindow))
    stages = [
        Stage("source DMA", "pcie", fetch),
        Stage("network pipeline", "scaleout", delay - fetch - store, c.interNodeFabricType),
        Stage("destination DMA", "pcie", store),
    ]
    return Flow(tuple(stages), 0, service, network, source, sink, tx)


def _outstanding(c, op, qps):
    slots = c.rdmaQueueDepth * qps
    if op in ("signal", "fetch_add", "compare_swap", "read"):
        slots = min(slots, c.rdmaMaxReadAtomic * qps, c.rdmaResponderDepth)
    if op in ("send", "send_imm", "write_imm"):
        slots = min(slots, c.rdmaReceiveQueueDepth)
    return slots


def _work(c, size, op, count, *, submission=None, lanes=1):
    native = c.collective == "rdma"
    read = op == "read"
    start, cq, gap, qps = submission or _submission(c, count)
    signal = op == "signal"
    atomic = signal or op in ("fetch_add", "compare_swap")
    if atomic:
        size = 8
    stages = [Stage("WQE and doorbell", "rdma", start, startup_ns=start)]
    if read or atomic:
        request = _control(c, 16 if read else 20 if signal else 28)
        stages.append(Stage("RDMA request", "scaleout", request, c.interNodeFabricType))
    d2h = _copy(c, size, False)
    h2d = _copy(c, size, True)
    if d2h:
        stages.insert(len(stages) if read or atomic else 0, Stage("D2H staging", "pcie", d2h))
    ack = _control(c)
    if atomic:
        host = c.rdmaDataPath != "gpudirect"
        read_ns = _dma(c, True, 8, 0, host).duration_ns + c.rdmaDmaReadNs
        write_ns = _dma(c, False, 8, 0, host).duration_ns + c.rdmaDmaWriteNs
        execute = read_ns + c.rdmaAtomicServiceNs + write_ns + h2d
        stages.append(Stage("remote update", "rdma", execute))
        if not signal:
            response = _control(c, 8) + write_ns + h2d
            if c.pcieModel != "tlp":
                response += read_ns
            stages.append(Stage("atomic response", "rdma", response))
        quiet = max(ack + cq, c.rdmaSignalPollNs) if signal else cq
        flow = Flow(tuple(stages), quiet, max(gap, execute), 0, 0, 0, 0)
    else:
        if read and c.rdmaReadServiceNs:
            stages.append(Stage("responder", "rdma", c.rdmaReadServiceNs))
        payload = _payload(c, size, native, read, lanes)
        stages.extend(payload.stages)
        if h2d:
            stages.append(Stage("H2D staging", "pcie", h2d))
        # Native writes acknowledge visibility. The timing-only bulk path
        # acknowledges host staging before the final H2D copy.
        quiet = cq if read else ack + cq if native else max(0, ack + cq - h2d)
        service = max(payload.service, gap, d2h, h2d)
        flow = Flow(
            tuple(stages),
            quiet,
            service,
            payload.network,
            payload.source,
            payload.sink,
            payload.first_tx,
        )
    slots = _outstanding(c, op, qps)
    if op in ("send", "send_imm", "write_imm"):
        if c.rdmaReceivePostNs or c.rdmaReceivePostDelayNs:
            # A receive must be posted before its first fragment is matched.
            # Check both ends of the pre-posted train. Receiver-not-ready
            # retries and timeouts are outside this lossless model.
            first = start + d2h + payload.stages[0].duration_ns + remote_path(c).fixed
            first += remote_path(c).hops * payload.first_tx
            waiting = c.rdmaReceivePostDelayNs + c.rdmaReceivePostNs
            waiting += (min(count, slots) - 1) * max(0, c.rdmaReceivePostNs - flow.service)
            if waiting >= first:
                raise ValueError("A late receive can trigger RNR retries. Use the packet simulator")
    if c.rdmaDataPath == "staged":
        slots = min(slots, c.rdmaStagingBufferBytes // size)
    return flow, slots


def batch(c, size, iterations, op, *, lanes=1):
    """Staging buffers are returned on completion, not on first transmission."""
    # Atomics and signals operate on a single word even when the benchmark
    # passes a large dataSize. Normalize before splitting staging buffers.
    if op in ("fetch_add", "compare_swap", "signal"):
        size = chunk = 8
    else:
        chunk = min(size, c.rdmaStagingChunkBytes) if c.rdmaDataPath == "staged" else size
    chunks = ceildiv(size, chunk)
    count = chunks * iterations
    flow, slots = _work(c, chunk, op, count, lanes=lanes)
    if count == 1:
        return flow
    if op == "read" and c.rdmaDataPath == "staged":
        # A responder retains its source staging slot through response ACK.
        start = flow.stages[0].duration_ns + flow.stages[1].duration_ns
        cycle = flow.ready - start + _control(c)
    else:
        cycle = flow.completion
    period = flow.service
    grouped = 0
    if c.rdmaDataPath == "staged" and op != "read":
        _, cq, _, qps = _submission(c, count)
        if c.collective != "rdma":
            # The GPU can reuse its source buffer while the peer is still
            # copying the payload to device memory.
            cycle = flow.ready - _copy(c, chunk, True) + _control(c) + cq
        # The GPU doorbell is a posted write. It cannot pass the remaining
        # D2H writes the same requester has already enqueued.
        if c.pcieModel == "tlp" and c.rdmaInitiator == "gpu":
            pending = min(count, slots) * chunk
            if count <= slots and size % chunk:
                pending -= chunk - size % chunk
            queue = pcie_transfer(
                c,
                "write",
                pending,
                host=True,
                source_gbps=c.rdmaHbmReadGbps,
                destination_gbps=c.rdmaHostWriteGbps,
            )
            grouped = max(
                0,
                queue.duration_ns
                - _copy(c, chunk, False)
                - c.rdmaGpuWqeBuildNs
                - c.rdmaGpuPublishNs,
            )
        moderation = min(c.rdmaCqModeration, ceildiv(slots, qps))
        if moderation > 1:
            # A group releases its staging slots together on CQ observation.
            cycle += (moderation - 1) * qps * period + grouped
    gap = max(0, cycle - slots * period)
    extra = grouped + (count - 1) * period + ((count - 1) // slots) * gap
    partial = size % chunk
    if partial:
        tail, _ = _work(c, partial, op, count, lanes=lanes)
        # A partial request can overlap pipeline fill. It still consumes
        # its own service slot and cannot move any previous full WR.
        last_slot = period + (gap if (count - 1) % slots == 0 else 0)
        extra -= (period - tail.service) * (iterations - 1)
        extra -= min(last_slot - tail.service, flow.ready - tail.ready)
    stages = flow.stages + (Stage("remaining work requests", "rdma", extra),)
    service = max(period * count, count * cycle // slots)
    return Flow(
        stages,
        flow.ack,
        service,
        count * flow.network,
        count * flow.source,
        count * flow.sink,
        flow.first_tx,
    )


def _staged_incast(c, flow, peers):
    """Independent senders have independent staging and QP windows.

    Incast shares writes and H2D on a single receiver. Source-side waits
    for CQ observation can overlap across all senders.
    """
    chunk = min(c.dataSize, c.rdmaStagingChunkBytes)
    work, slots = _work(c, chunk, "write", peers)
    count = ceildiv(c.dataSize, chunk) * c.p2pIterations
    d2h, h2d = _copy(c, chunk, False), _copy(c, chunk, True)
    busy = max(work.network, work.sink, h2d)
    if c.pcieModel != "tlp" or c.pcieTopology != "switch":
        return max(flow.completion, work.completion + (count * peers - 1) * busy)
    senders = c.gpusPerNode
    # MRds return the staged data to the destination GPU over the same
    # upstream port as the NIC's payload writes.
    rate = c.pcie_rate
    requests = pcie_transfer(c, "read", chunk, host=True).read_requests
    busy = max(busy, work.sink + requests * max(1, ns(24, rate)))
    queued = min(count, slots) if c.rdmaInitiator == "gpu" else 1
    upload = pcie_transfer(c, "write", chunk * senders, host=True).service_ns
    first = work.completion - d2h + max(d2h, queued * upload)
    drain = first + (count * peers - 1) * busy
    source = max(d2h, upload) + max(work.network, senders * work.source)
    cycle = work.completion - d2h - work.service + source
    waves = (count - 1) // slots
    sender = first + waves * cycle + ((count - 1) % slots) * work.service
    return max(drain, sender, flow.completion)


@dataclass(frozen=True)
class _StagedChunk:
    size: int
    upload: PcieTransfer
    download: PcieTransfer
    pipeline_ns: int
    service_ns: int


def _native_chunk(c, size, flow, setup):
    """One chunk of a staged native operation, including a partial last WR."""
    upload = _copy_train(c, size, False)
    download = _copy_train(c, size, True)
    pipeline = flow.ready - setup - upload.duration_ns - download.duration_ns
    service = max(flow.network, flow.source, flow.sink)
    if c.pcieTopology == "switch":
        # The NIC's MRds share the switch-to-root port with GPU D2H
        # writes. At the receiver the corresponding pair is H2D and NIC
        # writes. PumpPort rotates the non-posted and posted classes.
        # While both queues are backlogged one MWr can hide one MRd.
        writes, reads = upload.write_tlps, download.read_requests
        upstream = max(upload.service_ns, flow.sink)
        downstream = max(download.service_ns, flow.source)
        serialized = round(min(upstream, downstream) * max(0, reads - writes) / reads)
        requests = reads * max(1, ns(24, c.pcie_rate))
        service = max(service, upstream + requests, downstream + serialized)
    return _StagedChunk(size, upload, download, pipeline, service)


def _native_staged(c, op, chunk, pieces):
    """Pipeline WQEs, with FIFO staging allocation and posted-write ordering.

    Per-request service can overlap the flight of earlier requests. Reuse
    depends on actual bytes released, especially when the same application
    issues multiple messages ending in a much shorter chunk.
    """
    read = op == "read"
    gpu = c.rdmaInitiator == "gpu"
    count = pieces * c.p2pIterations
    cadence = 0 if read else _copy_train(c, chunk, False).service_ns
    submission = _submission(c, count, stage_gap=cadence)
    start, cq, gap, qps = submission
    limit = _outstanding(c, op, qps)
    first, _ = _work(c, chunk, op, count, submission=submission)
    setup = start + (_control(c, 16) if read else 0)
    requests = [_native_chunk(c, chunk, first, setup)] * pieces
    if c.dataSize % chunk:
        size = c.dataSize % chunk
        last, _ = _work(c, size, op, count, submission=submission)
        requests[-1] = _native_chunk(c, size, last, setup)
    requests *= c.p2pIterations
    handoff = 0 if gpu else c.rdmaCpuHandoffNs
    publish = c.rdmaGpuWqeBuildNs + c.rdmaGpuPublishNs
    if c.rdmaDoorbellBatch > 1:
        publish += c.rdmaBatchTimeoutNs
    # Reads stage at the responder after the request arrives. For writes
    # the source can start staging as soon as the producer hands off work.
    available = setup if read else handoff
    recycling = _control(c) if read else first.ack
    uploaded = []
    release = deque()
    used = upload = issue = pipeline = download = ready = released = 0

    def reserve(deadline=None):
        """Admit one copy or all copies issued by the given deadline."""
        nonlocal available, used, upload, released
        while len(uploaded) < count:
            w = requests[len(uploaded)]
            while used + w.size > c.rdmaStagingBufferBytes or len(uploaded) - released >= limit:
                if not release or (deadline is not None and release[0][0] > deadline):
                    return
                available, amount = release.popleft()
                released += 1
                used -= amount
            used += w.size
            upload = max(upload, available) + w.upload.service_ns
            uploaded.append(upload + w.upload.duration_ns - w.upload.service_ns)
            if deadline is None:
                return

    for i, w in enumerate(requests):
        if len(uploaded) == i:
            reserve()
        begin = uploaded[i]
        if op == "put_signal" and i and i % pieces == 0:
            # Staging runs ahead. Publishing the next data WQE waits for
            # the previous payload ACK and the producer's signal WQE.
            begin = max(begin, ready + first.ack - cq + gap)
        if not read:
            if gpu:
                # The doorbell cannot pass D2H writes already issued by
                # this GPU. Re-evaluate this on each staging pool refill.
                deadline = begin + publish
                reserve(deadline)
                begin += max(0, uploaded[-1] - deadline)
            begin += start - handoff
        begin = max(issue, begin)
        issue = begin + gap
        begin = max(begin, pipeline)
        pipeline = begin + w.service_ns
        download = max(download, begin + w.pipeline_ns) + w.download.service_ns
        ready = download + w.download.duration_ns - w.download.service_ns
        release.append((ready + recycling, w.size))

    yield from first.stages
    yield Stage("remaining work requests", "rdma", ready - first.ready)
    if op == "put_signal":
        signal = batch(c, 8, 1, "signal").completion - handoff
        yield Stage("fenced signal", "rdma", max(first.ack, first.ack - cq + signal))
    elif first.ack:
        yield Stage("completion", "rdma", first.ack)


def transfer(c):
    """Detailed remote P2P, native RDMA operations and root traffic patterns."""
    op = c.rdmaOperation if c.collective == "rdma" else "write"
    peers = (c.numNodes - 1) * c.gpusPerNode
    count = c.p2pIterations * (peers if c.collective == "fanout" else 1)
    if (
        c.collective == "rdma"
        and c.rdmaDataPath == "staged"
        and c.pcieModel == "tlp"
        and c.rdmaCqModeration == 1
        and op not in ("signal", "fetch_add", "compare_swap")
    ):
        chunk = min(c.rdmaStagingChunkBytes, c.dataSize)
        pieces = ceildiv(c.dataSize, chunk)
        if 1 < pieces * count <= MAX_REQUESTS:
            yield from _native_staged(c, op, chunk, pieces)
            return
    flow = batch(c, c.dataSize, 1 if op == "put_signal" else count, op)
    yield from flow.stages
    if c.collective == "incast" and peers > 1:
        if c.rdmaDataPath == "staged":
            extra = _staged_incast(c, flow, peers) - flow.completion
        else:
            extra = (peers - 1) * max(flow.network, flow.sink)
        yield Stage("shared receiver", "scaleout", extra)
    if op == "put_signal":
        # The fence releases on acknowledgement, before CQ observation.
        signal = batch(c, 8, 1, "signal")
        _, cq, gap, _ = _submission(c, 1)
        handoff = c.rdmaCpuHandoffNs if c.rdmaInitiator == "cpu" and c.rdmaDataPath != "host" else 0
        signal_ns = signal.completion - handoff
        if count > 1:
            # The next data WQE shares a QP with the signal. They can
            # start together after the preceding data is acknowledged.
            overlap = _copy(c, min(c.dataSize, c.rdmaStagingChunkBytes), False)
            period = max(signal_ns, flow.completion - handoff - overlap + gap) - cq
            yield Stage("remaining puts", "rdma", (count - 1) * period)
        yield Stage("fenced signal", "rdma", max(flow.ack, flow.ack - cq + signal_ns))
    elif flow.ack:
        yield Stage("completion", "rdma", flow.ack)


def _shared_bus(c, size, messages, trunk):
    """Synchronous traffic on the switch-to-root link of one host.

    All local submitters share both directions. DMA writes and D2H consume
    upstream slots. Completions for DMA reads and H2D consume downstream
    slots. The root port is independent of the NIC and GPU edge ports.
    """
    g = c.gpusPerNode
    staged = c.rdmaDataPath == "staged"
    chunk = min(size, c.rdmaStagingChunkBytes) if staged else size
    count = messages * ceildiv(size, chunk)
    work, slots = _work(c, chunk, "write", count)
    load = messages * size / chunk
    read = _dma(c, True, chunk, 0, True)
    # Read requests share upstream service with posted writes.
    rate = c.pcie_rate
    requests = read.read_requests * max(1, ns(24, rate))
    wire = trunk * work.network // messages
    receive = g * (work.sink + requests)
    send = g * work.source
    if not staged:
        src, dst = _duplex(c, work, chunk)
        busy = max(send, receive, wire, src, dst)
        # Peers on the same destination host share one root. Other hosts
        # must wait for their turn in the sender's ordered list.
        offset = (c.numNodes - 2) * load / (c.numNodes - 1)
        # Matched rails concentrate concurrent writes on each NIC. For a
        # dense exchange those writes are distributed across g NICs.
        preceding = send
        if messages == c.numNodes - 1 and offset:
            overlap = max(0, load * send - (work.ready - work.service))
            fraction = min(1, overlap / max(1, load * send))
            # Earlier peers have an initial read window in flight. Once
            # every stream has also filled a posted queue, the reverse
            # burst can delay subsequent reads at the shared root.
            window = min(c.pcieMaxReadBytes, c.pcieCompletionBufferBytes, c.pcieTags * c.pcieMrrs)
            queue = c.pcieQueuePackets * c.pcieMps
            early = max(0, 1 - (messages - 1) * window / chunk)
            late = max(0, 1 - messages * (window + queue) / chunk)
            preceding += (g * src - send) * fraction * early
            busy += max(0, g * src - busy) * fraction * late * offset / load
        return (work.ready - work.service + round(load * busy + offset * preceding), work.ack)

    d2h, h2d = _copy(c, chunk, False), _copy(c, chunk, True)
    upload = max(d2h, g * pcie_transfer(c, "write", chunk, host=True).service_ns)
    download = max(h2d, g * read.service_ns)
    # Outstanding writes precede the doorbell on the same GPU port.
    queued = min(slots, load) if c.rdmaInitiator == "gpu" else 1
    fill = work.ready - d2h - h2d - work.service
    period = max(receive + upload, send + download, wire)
    cycle = round(queued * upload) + fill + max(send, receive, wire) + _control(c)
    # Ordered peers form a pipeline across hosts. The final destination
    # starts draining after each sender has served the earlier hosts.
    preceding = (c.numNodes - 2) * load / (c.numNodes - 1)
    extra = max(0, cycle - period * slots) * int((count + preceding - 1) // slots)
    ready = fill + round(queued * upload + (load + preceding) * period) + extra
    return ready, max(0, _control(c) + _submission(c, count)[1] - download)


def _duplex(c, flow, size):
    """PCIe read-window limit when the NIC also posts incoming writes.

    A non-relaxed read on the same requester cannot bypass older MWr
    entries. Under sustained incast the completion latency therefore
    includes the queued writes and the request's own round trip.
    """
    if c.pcieModel != "tlp" or c.rdmaDataPath == "staged":
        return flow.source, flow.sink
    span = min(c.pcieMrrs, c.pcieMaxReadBytes, c.pcieCompletionBufferBytes, size)
    tags = min(c.pcieTags, c.pcieMaxReadBytes // span, c.pcieCompletionBufferBytes // span)
    host = c.rdmaDataPath == "host"
    request = _dma(c, True, span, 0, host)
    write = _dma(c, False, c.pcieMps, 0, host)
    rate = c.pcie_rate
    mrd = max(1, ns(24, rate))
    count, mtu, tail, _, _ = _fragments(c, size, False)
    # Each MTU starts a fresh read. Most offsets do not align with the
    # 4 KiB page, so some requests split at that boundary.
    requests = (count - 1) * ceildiv(mtu, span) + ceildiv(tail, span)
    if mtu % span:
        requests += (size - 1) // 4096
    backlog = min(c.pcieQueuePackets, size // c.pcieMps)
    blocked = request.duration_ns + backlog * write.service_ns
    # At a shared root, the writes of every NIC contend with these MRds.
    ports = c.gpusPerNode if host and c.pcieTopology == "switch" else 1
    if flow.network > ports * flow.sink:
        blocked = request.duration_ns
    send = max(flow.source, round(requests * blocked / tags))
    return send, flow.sink + requests * mrd


def _proxy_service(c, size):
    """Local serialization of a WR forwarded through another GPU."""
    path = local_path(c)
    count, _, _, wire, last = _fragments(c, size, False)
    head = ns(wire + 41, path.gbps)
    if path.hops == 1:
        return ceildiv(count, path.lanes) * head
    return (count - 1) * head + ns(last + 41, path.gbps)


def _staged_cost(c, size, count):
    w, _ = _work(c, size, "write", count)
    upload = _copy(c, size, False)
    download = _copy(c, size, True)
    read = _dma(c, True, size, 0, True)
    write = pcie_transfer(c, "write", size, host=True, ingress_ports=_staged_writers(c))
    requests = read.read_requests * max(1, ns(24, c.pcie_rate))
    submit, cq, issue_gap, _ = _submission(c, count)
    fill = w.ready - upload - download - submit - w.service
    return StagedWork(
        size,
        submit,
        issue_gap,
        write.service_ns,
        upload,
        download,
        read.service_ns,
        requests,
        w.first_tx,
        fill,
        w.network,
        w.source,
        w.sink,
        _control(c) + cq,
        _proxy_service(c, size) if c.interNodeTopology in ("fullmesh", "rail") else 0,
    )


def _incast(c, flow, size, dense, messages):
    """Ordered reads on a NIC whose ingress also carries the reverse exchange.

    Return the mean service at the last sender, the service before the
    incast, the receive cost and any exposed part of a shared uplink burst.
    """
    blocked, sink = _duplex(c, flow, size)
    source = flow.source
    if messages == 1:
        # One opposing write stream still shares bandwidth with MRds.
        return max(source, sink), source, sink, 0
    injection = messages * source
    overlap = max(0, injection - (flow.ready - flow.service))
    fraction = min(1, overlap / max(1, injection))
    mean = source + round((blocked - source) * fraction)
    if c.pcieModel != "tlp" or c.rdmaDataPath == "staged" or c.interNodeTopology == "ring":
        return mean, mean, sink, 0

    k = flow.network
    if c.numNodes == 2:
        # With dedicated ports and only one remote host, the last
        # incoming burst has no following message to hold up.
        if c.interNodeTopology != "host":
            mean = source + round((mean - source) * (messages - 1) / messages)
        return mean, mean, sink, 0

    # The initial outstanding window is already in flight when writes
    # arrive. A second window can be fully delayed by the posted queue.
    # Matched rails share the exposure over the other peer intervals.
    outstanding = min(c.pcieTags * c.pcieMrrs, c.pcieMaxReadBytes, c.pcieCompletionBufferBytes)
    window = source * outstanding / size
    exposed = max(0, overlap - window)
    spread = window if dense else window + (messages - 2) * source
    fraction = min(1, exposed / max(1, spread))
    delay = (blocked - source) * fraction
    if dense and sink > k:
        # The mean residual write burst ahead of a new MRd is half a
        # burst, bounded by the backlog accumulated during one message.
        residual = min(sink / 2, sink - k)
        delay = max(delay, residual * min(1, exposed / max(1, window, source)))
    source += round(delay)
    stall = 0
    if not dense and c.interNodeTopology == "host" and sink > k:
        # Part of the first shared-trunk burst is hidden by the sender.
        # Never charge more than the remaining work at the receiver.
        burst = c.gpusPerNode * k
        stall = round(max(0, min(burst - source, messages * sink - burst)) * fraction)
    return source, mean, sink, stall


def _proxy_phase(c, size, flow, shared):
    """Dense exchanges through the local GPU attached to the destination rail.

    Equal ordinals use direct NIC routes. Other ordinals incur a local
    hop both for the payload and on the ACK path. All forwarded traffic
    on a switched host starts on device zero. With local point-to-point
    links, different proxies can be fed independently.
    """
    g, groups = c.gpusPerNode, c.numNodes - 1
    messages = g * groups
    private = c.interNodeTopology == "fullmesh"
    path = local_path(c)
    local = _proxy_service(c, size)
    peers = groups if path.hops == 1 else groups * (g - 1)
    # Private links deliver the streams of all source hosts in parallel.
    k = flow.network
    ingress = replace(flow, network=ceildiv(k, groups)) if private else flow
    source, _, sink, _ = _incast(c, ingress, size, True, messages)
    fill = flow.ready - flow.service
    bus = 0
    if shared:
        source = max(source, g * flow.source)
        ready, _ = _shared_bus(c, size, messages, 1)
        bus = ready - fill
    lead = max((messages - 1) * source, (peers - 1) * local)
    drain = max(messages * sink, (g if private else messages) * k)
    direct = g if private else (2 * groups - 1) * g
    forwarded = g if private else messages + (groups - 1) * (g - 1)
    indirect = max(bus, lead + drain, forwarded * k) + path.fixed
    busy = max(direct * k, indirect)
    extra_ack = max(0, indirect + path.fixed - busy)
    return fill + busy, flow.ack + extra_ack, 0


def remote_phase(c, size, dense):
    """Return data-ready latency, CQ tail and a potential staging barrier."""
    if not size:
        return 0, 0, 0
    n, g = c.numNodes, c.gpusPerNode
    peers = g if dense else 1
    messages = (n - 1) * peers
    staged = c.rdmaDataPath == "staged"
    if staged and c.pcieModel == "tlp" and c.interNodeTopology != "ring":
        chunk = min(c.rdmaStagingChunkBytes, size)
        count = messages * ceildiv(size, chunk)
        if count * c.ranks <= MAX_REQUESTS and count <= min(
            c.rdmaQueueDepth, MAX_REQUESTS_PER_RANK
        ):
            chunks = [_staged_cost(c, chunk, count)] * (size // chunk)
            if size % chunk:
                chunks.append(_staged_cost(c, size % chunk, count))
            tlp = pcie_transfer(c, "write", c.pcieMps, host=True, ingress_ports=_staged_writers(c))
            queue = tlp.service_ns * c.pcieQueuePackets
            return StagedExchange(c, chunks, dense, queue).run()

    # Collapsed train for non-staged transfers and very large exchanges.
    flow = batch(c, size, 1, "write")
    trunk = 1
    k, head = flow.network, flow.first_tx
    serial = (n - 2) * peers
    wire = 0
    if c.interNodeTopology == "host":
        trunk = g * peers
        drain = serial * k if dense else (n - 2) * head + max(0, n - 1 - g) * (k - head)
        wire = (trunk + serial) * k + drain
    elif c.interNodeTopology in ("tor", "rail"):
        wire = (2 * messages - 1) * k
    elif c.interNodeTopology == "leafspine":
        width, _, load = spine_load(c, dense)
        trunk = width * messages
        wire = load * k
    shared = (
        c.pcieModel == "tlp"
        and c.pcieTopology == "switch"
        and c.rdmaDataPath != "gpudirect"
        and (g > 1 or n > 2)
    )
    if dense and g > 1 and c.interNodeTopology in ("fullmesh", "rail") and not staged:
        return _proxy_phase(c, size, flow, shared)
    if shared:
        ready, quiet = _shared_bus(c, size, messages, trunk)
        return max(ready, flow.ready - flow.service + wire), quiet, 0
    if c.interNodeTopology == "fullmesh" and not staged:
        # Each remote host has a private link. While the sink keeps up
        # only source reads serialize. Otherwise the incoming streams
        # share a PCIe port, each with a fraction of the wire interval.
        ingress = replace(flow, network=ceildiv(k, messages))
        source, mean, sink, _ = _incast(c, ingress, size, False, messages)
        if messages * sink < k:
            return flow.ready + (messages - 1) * source, flow.ack, 0
        busy = max(flow.service, source) + (messages - 1) * (mean + sink)
        return flow.ready - flow.service + busy, flow.ack, 0
    # Last destination in submission order waits for earlier messages,
    # then drains its fan-in. Parallel host trunks serialize independently.
    source, mean, sink, stall = _incast(c, flow, size, dense, messages)
    offset = (messages - 1) * max(source, flow.network) + stall
    drain = (messages - 1) * max(sink, flow.network)
    if staged:
        # The receive-side pool can block the next peer until H2D finishes.
        offset = drain = (messages - 1) * flow.service
    if c.interNodeTopology == "fullmesh":
        offset, drain = (messages - 1) * flow.source, (messages - 1) * flow.sink
    if c.interNodeTopology == "host" and dense and not staged:
        # The final destination receives a full burst after the sender
        # drains earlier hosts and the trunk drains earlier local ranks.
        lead = serial * max(mean, k) + (g - 1) * max(g * k, mean)
        drain_overlap = 0
        if c.pcieModel == "tlp":
            # Earlier groups can drain while the trunk is still busy.
            # The last group cannot finish before its final byte arrives.
            slack = (g - 1) * max(0, g * k - (n - 1) * sink)
            drain_overlap = min(slack, messages * max(0, sink - k))
        wire = max(wire, lead + messages * max(k, sink) - drain_overlap)
    busy = max(
        max(source, flow.service) + offset + drain,
        trunk * flow.network,
        wire,
        messages * flow.service,
    )
    return flow.ready + busy - flow.service, flow.ack, 0
