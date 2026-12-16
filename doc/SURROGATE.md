# Latency surrogate

A lossless schedule model follows ProtoBridge's collective, network and
memory paths. It takes the simulator's parameter names and returns an
estimate of the completion time. It runs in Python without a simulator
binary, a trace or a model checkpoint. A separate **optional** model for
ordered striped PCIe writes uses samples for one specific layout.

For the existing H200 presets and wire-rate factories, jump to
[original theory](#original-wire-rate-and-h200-theory). See
[schedule validation](CALIBRATION.md#schedule-model-against-ns-3) for the
packet references, supported range of the comparisons and outliers.

## Schedule quickstart

Use Python 3.10 or newer from the repository root. The schedule API and CLI
use the standard library. List accepted fields and defaults with
`python3 -m surrogate --help`. These examples print JSON.

```bash
# 8 GPUs on a local switch
python3 -m surrogate --numGpus=8 --topology=switched --algorithm=ring \
  --collective=allreduce --dataSize=16777216

# One GPU per host on a two-spine fabric
python3 -m surrogate --numNodes=4 --gpusPerNode=1 --interNodeTopology=leafspine \
  --interNodeSpines=2 --collective=p2p --dataSize=1048576

# Four hosts, eight GPUs per host, dense cross-host exchange
python3 -m surrogate --numNodes=4 --gpusPerNode=8 --algorithm=hierarchical \
  --collective=alltoall --dataSize=33554432

# A native GPU-initiated Read with PCIe transactions
python3 -m surrogate --numNodes=2 --gpusPerNode=1 --interNodeTopology=host \
  --collective=rdma --algorithm=p2p --rdmaOperation=read --rdmaInitiator=gpu \
  --rdmaSubmission=detailed --pcieModel=tlp --dataSize=1048576
```

```python
from surrogate import Scenario, Surrogate, estimate

model = Surrogate(numNodes=2, gpusPerNode=8, interNodeTopology="host",
                  algorithm="hierarchical", collective="allreduce")
result = model.estimate(256 << 20)
assert result.total_ns == sum(s.duration_ns for s in result.stages)
for stage in result.stages:
    print(stage.name, stage.domain, stage.protocol, stage.duration_ns, stage.startup_ns)

# Overrides apply to a single call. predict() returns microseconds.
times_us = [model.predict(1 << i, collective="alltoall") for i in range(12, 27)]
prediction = estimate(Scenario(topology="fullmesh", numGpus=8, dataSize=1 << 20))
print(prediction.as_dict())
```

- `Surrogate(**flags)` accepts named arguments and numeric strings as
  produced by command-line tools. `estimate(Scenario(...))` accepts a
  typed immutable scenario. No arguments are forwarded to a shell.
- `total_ns` is the sum of non-overlapping critical-path stages. A stage's
  `startup_ns` is **included** in its `duration_ns`. A stage can contain
  concurrent transfers. Adding busy times from all GPUs would overcount it.
  `total_us` and `predict()` convert ns to µs once.
- Use `numGpus` for one host. With `numNodes > 1`, the rank count is
  `numNodes * gpusPerNode`. Network rates are in decimal Gbit/s, sizes
  in bytes and delays in ns. See [configuration](CONFIG_GUIDE.md) for
  parameter meanings.
- Pass the same `dataSize` as `gpu-cluster-sim`. For equal-count AllToAll
  with `R` ranks and a `D`-byte input per rank, each peer owns `D/R` bytes,
  including the self shard. The rank sends `(R−1)D/R` bytes to other ranks.
  Divide that by the **whole** operation time for external payload rate per
  rank. This excludes headers, retries and the local copy. For P2P, the
  size is per transfer. In standalone PCIe exchanges it is **per pair**.
- `Surrogate(protocolConfig="configs/protocol_configs/h200-ring-allreduce.cfg",
  numGpus=8)` loads a stack and operation. Profile and operation fields
  take precedence over like-named constructor and query fields. Supply
  cluster dimensions and topology separately. Only the supported stack,
  collective and transfer stencil forms are parsed. The validation matrix
  exercises the 17 bundled lossless programs.

### Run several predictions in one process

Use `python3 -m surrogate --batch cases.jsonl` for a file or `--batch -`
for standard input. Each nonblank line is a JSON object with option names
without `--`. Supply each configuration in full, including any overrides.
Values are strings or numbers, except that `pcieHost` takes a JSON boolean.
Modes can differ between lines. Output is one JSON result per request,
in the same order. An invalid request stops processing with its input
line number and exit code 2. Earlier results remain on standard output.

```bash
printf '%s\n' \
  '{"numGpus":8,"collective":"allreduce","dataSize":1048576}' \
  '{"numNodes":4,"gpusPerNode":8,"algorithm":"hierarchical","collective":"alltoall","dataSize":33554432}' \
  '{"pcieTransfer":"read","dataSize":1024,"pcieLinkLanes":"16,8,16"}' \
  | python3 -m surrogate --batch -
```

For repeated predictions in Python, construct the model once and call
`model.estimate(size)`. Starting a new Python process for each point can
cost more than a short packet simulation.

## Schedule coverage

| Path | Supported examples and modeled constraints |
|---|---|
| Scale-up | `ring`, `switched` and `fullmesh` fabrics. Ring and full-mesh reductions and gathers, direct or rotating AllToAll, tree AllReduce, rooted Reduce and Broadcast, P2P, incast and fanout. Switched offloads include SHARP AllReduce and NVLS AllReduce/AllGather. |
| Scale-out | RoCE or lossless ETH. Use `host`, `tor`, `rail`, `fullmesh`, `leafspine` or a `ring` with one rank per host. Shared uplinks, aligned rails, local proxies and destination fan-in affect the critical path. Multi-host `ring` supports AllReduce, AllGather and ReduceScatter. Use `ncclring` for rotated AllReduce channels. |
| Hierarchical | `algorithm=hierarchical` for AllReduce, ReduceScatter, AllGather and AllToAll. Select `intraNodeAlgorithm=ring` or `fullmesh` and `intraNodeTopology=switched` or `fullmesh` separately. Choose the remote path with `interNodeTopology`. |
| RDMA | `startup`, `detailed` or `ibgda` submission. CPU or GPU initiation, `gpudirect`, `host` or `staged` payloads. Native `rdma` workloads support `write`, `read`, `send`, `write_imm`, `send_imm`, `signal`, `put_signal`, `fetch_add` and `compare_swap`. |
| PCIe | Bandwidth-based service or Gen3–5 TLP service in detailed RDMA, isolated paths of mixed widths, GPU exchanges through PCIe switches, and a local collective with a PCIe inter-group phase. |

### Wire time and dependencies

The model first builds a schedule, then computes the service and flight
time of each message train. It uses the configured links, lanes, chunks,
switch delays, protocol expansion, FEC and credit windows. A saturated
pipeline pays the fill time once, plus the bottleneck's serialization and
exposed stalls. The model shares a port across transfers that use it.
Ring slices, tree dependencies, multi-channel crossings and staging buffers
can serialize work that the raw link rates alone would allow to overlap.

For a single-node SIMPLE ring with `ringProgress=slice`, the model
tracks when each of the two slices can move to the next rank. A partial
stripe leaves some lanes free for the next send. On a switch, returning
credits also move the output cursor. Per-step compute waits for both
slices. This calculation uses one representative rank, so unequal
shards at the end of a loop can still change completion time. It falls
back to a train estimate for more than 1024 waves per loop or 256 lanes,
link coding, or a credit window smaller than the two slices together.

On a switched NCCL ring, the channels share transmit ports and the spray
cursor. A partial stripe can shift the next assignment. Where necessary,
the model schedules at most 1024 groups of stripes at a representative
rank and extends the observed cadence. A multi-host ring reserves local
lanes and actual uplinks. Opposite directions can use different uplinks
at the transition from ReduceScatter to AllGather.

For multi-host `ncclring`, each channel enters the next node at a
different local GPU. On a switched host, the model resolves competing
local stripes and proxy ingress at one representative node. Data and
returning credits have separate transmit cursors and share the output
lanes. Each receiver accumulates effective bytes per channel, so an early
fragment of the next step can advance the current one. On a shared uplink
the last fragment waits for interleaved senders.

With startup-only submission this calculation budgets 2048 stripes across
all channels. For longer rings it compares matching positions in
successive rotations and excludes the final drain from the estimated
period. Single-channel transfers, cases
that cannot fit two sample rotations, detailed RDMA, FEC, credit-limited
paths and links whose remote service hides local contention use whole
transfer reservations. The multi-host estimate assumes equal-sized
shards, so individual arrival orders can differ for byte remainders.

For long unidirectional rings the reservation model can skip repetitions
when the outstanding work, relative arrival times, port availability
and spray positions match an earlier step. It evaluates the remaining
drain explicitly. A separate fast path uses the service time of a
saturated trunk when even a late local burst can keep up, the last local
hop fits between departures and the sender has enough queue slots.
Otherwise the scheduler resolves competing transfers in issue order.

On a physical ring, an endpoint can inject on several lanes, while a relay
uses one device per direction. A full exchange tracks the spray position
across destinations and phases. Each hop removes one destination from the
forwarded traffic. The model sums the serialization on the relay device,
the gaps on the final short hops, and an estimate of the reverse credits
that share the busy device. It does not reconstruct individual credit
arrival times.

For NCCL, LL carries 64 bytes per 128 wire bytes and LL128 carries 120 per
128. SIMPLE uses `protocolWireEfficiency`. `forceProtocol` values 1, 2 and
3 select LL, LL128 and SIMPLE where supported.

For local grouped NCCL AllToAll on switched or full-mesh NVLink,
destination rank `j` owns `D // R + (j < D % R)` bytes. Unless forced, each
transfer uses LL up to and including `16384 * (p2pChannelsPerPeer or 1)`
bytes, then SIMPLE. The stage reports `per_transfer` when both occur.
For example, four ranks, one channel and 65537 bytes produce one
16385-byte SIMPLE destination and three 16384-byte LL destinations.
The launch uses the larger startup once, subject to the explicit startup
overrides. The smaller LL messages can take longer on the wire.

On a switch, a short fragment or a returning credit can move the next
egress assignment. The model groups equal lanes and uses a representative
rank when the peer transfers have the same timing. If the destination
sizes change that timing, it follows NCCL's peer offsets across ranks.
The budget is 1024 waves of link transmissions, or 4096 if all the data
can reach the switch ahead of any returning credit. For larger schedules
it estimates the busy time from the slower destination class.

The MCCL model uses SIMPLE on the wire. To exercise ProtoBridge's local
MCCL AllToAll dispatch, use
`protocolModel=ns3::McclProtocolModel`, `fabricType=MetaXLink`, a switched
or full-mesh topology and an equal shard per rank. Use
`mcclOptimizationA2A=0` or `mcclOptimizationA2A=1` together with
`mcclAllToAllDispatch=grouped_p2p` for the latter setting.

For equal shards with `N` groups of `G` ranks and `R=N·G`, the hierarchy
uses the following chunk sizes. Local ring service may combine several
chunks into one transfer. The packet workloads can round final chunks
for non-divisible sizes on the network path.

| Collective | First local phase | Inter-group traffic | Last local phase |
|---|---|---|---|
| AllReduce | ReduceScatter, `D/G` | ReduceScatter then AllGather, each `D/R` per remote group on the matching rail | AllGather, `D/G` |
| ReduceScatter | ReduceScatter, `D/R` | `D/R` per remote group on the matching rail | — |
| AllGather | AllGather, `D/R` | `D/N` per remote group on the matching rail | — |
| AllToAll | AllToAll, `D/R` | `D/R` to each remote rank | — |

Local hierarchical phases explicitly send SIMPLE. Startup and exposed
reduction costs can still select protocol-specific tables. This distinction
matters at size thresholds. The model uses configuration values, including
any startup and throughput parameters already present in a loaded profile.
The schedule validation does not fit an efficiency or startup table by GPU
or collective.

When both tiers are full meshes, a hierarchical AllToAll can reach a
remote GPU through a local GPU with the matching ordinal. Its dedicated
inter-node link can drain between arrivals from the other local GPUs.
For startup-only transfers with multiple local lanes and a large enough
credit window, the model groups lanes by how many fragments they send
to each host. Sending directly to the matching ordinal resets the lane
cursor, so the first and subsequent destinations can load different
lanes. At each arrival boundary the model checks when the uplink could
finish all remaining fragments. It charges the latest such completion
once. Nonuniform shards and short final fragments can still move it by
several link ticks.

Detailed RoCE submission models WQE construction, batching, doorbells,
DMA, network work and completion observation. The exposed CQ tail appears
after overlapping work. For staged traffic, source buffers become reusable
at CQ observation and destination buffers after the H2D copy. Native staged
TLP payloads with `rdmaCqModeration=1` use a buffer and copy schedule for
2–8192 work requests. Hierarchical staged TLP exchanges on host, ToR,
full-mesh, rail and leaf-spine networks follow dependencies up to 8192
requests in a phase and `min(rdmaQueueDepth, 256)` per rank. Larger
exchanges use a steady-state service approximation.

On a multi-host ring with detailed RoCE writes, one schedule represents
the corresponding positions at all hosts. A slow DMA can keep the
requester busy while another sender uses the trunk. Posted writes and
outgoing read requests can contend on one PCIe port. The estimate of
this wait depends on the read window, direction and active channels.
In particular, a host switch can carry all the channels through one
root link. For GPUDirect the traffic can stay on separate edge ports.

In a multi-channel `ncclring` with TLP service, the model schedules
groups of outgoing reads alongside incoming writes. A request needs
space, a tag and a byte reservation. Writes can take newly available
slots before a blocked read. A read already in the queue waits for
older writes, then competes with newer ones. Descriptors fetched from
the payload memory share the response path. At a host root, waiting
for one full response port can delay another port.

The model groups reads within each network fragment. A prediction
resolves up to 16,384 payload grants and 16,384 local steps on the
representative host. It uses whole transfers if this budget cannot
accommodate the required windows, a descriptor needs several reads,
or a remote transmit window would split the transfer. Host memory
behind a shared PCIe switch or with an explicit DRAM rate also uses
the shared service approximation. Timing is sensitive to the order of
simultaneous bidirectional DMA. Small queues and tight tag limits can
still produce large errors.

For staged rings, the model tracks up to 8192 writes at one host and
256 chunks per boundary crossing. Longer payloads use two shorter
transfers with the same final partial chunk to estimate the cost of
additional staging cycles. If fewer than 24 chunks per crossing fit in
the budget, the model uses bulk service rates instead. These schedules
include queue occupancy, the reverse ACK path and an estimate of shared
copy and PCIe occupancy. They do not resolve every TLP or CQ event.

```bash
python3 -m surrogate --algorithm=ncclring --collective=allreduce \
  --numNodes=4 --gpusPerNode=4 --ringChannels=2 --interNodeTopology=rail \
  --rdmaSubmission=detailed --rdmaDataPath=staged --pcieModel=tlp \
  --pcieTopology=switch --dataSize=8388608
```

On a switched PCIe fabric, the GPU and NIC both write to the host. Their
individual ingress links have separate credit windows. The last hop to
the host has a single window. During a synchronized upload, posted writes
can fill the switch and leave a queue at the inputs. The model estimates
how long a CPU-initiated work descriptor fetch and payload read wait to
enter the switch. A GPU doorbell follows its requester's uploads.
When the whole dense exchange fits the staging pool and each peer needs
one request, the GPU model also estimates a continuous pipeline from the
issue rate, service on each PCIe direction and network time. This limits
gaps introduced by scheduling whole requests. The approximation is less
reliable when only part of a transfer overlaps or a buffer turns over.

For a partially occupied AllReduce staging pool, returning ACKs release
bytes in time for successive uploads of the second phase. The model
charges only the wait left after earlier uploads. A one-chunk pool
prevents a second full upload from queuing. Reads beyond the outstanding
PCIe window can still stall. For two hosts sharing a trunk, the model
estimates how much of a refill can overlap the prior batch by comparing
the first expected ACK with the end of the posted reads. This estimate
is sensitive to how closely spaced the ranks' ACKs are in the packet run.

For a standalone `pcie_transfer` write to a switched host, leave
`ingress_ports=1` for an isolated writer. For concurrent writing
endpoints, the optional count adjusts the ingress credit bound. The
returned time covers one sender. Sharing of the common link must still
be scheduled across all writers, as in the staged model.

In inter-host full mesh and rail networks, equal local ordinals communicate
directly. Other pairs use the local GPU matching the destination ordinal
as a proxy, with local hops for data and the returning acknowledgment.
Full mesh has a private path per remote host. Rail shares the outbound
port for that ordinal. Leaf-spine traffic shares uplinks by destination
ordinal modulo the spine count. A shared host trunk can interleave packets
for several receiving GPUs. The schedule carries the first packet times
through to the receiver to account for cut-through overlap.

For dense AllToAll, the proxy forwards fragments as they arrive. The last
rail receiver may drain its queue between local waves. The estimate takes
the later of continuous transmission and the final arriving wave. Uneven
stripes can give a shorter local lane a head start on the next host. The
model averages the ordering of arrivals on a tied clock tick. In a shared
host exchange, a partial group of larger shards can instead separate ranks
by a tick, changing the last receiver's queue by a whole packet time.

## PCIe estimates

```bash
# MRd and CplD across x16, x8, x16 links, from the requester outward
python3 -m surrogate --pcieTransfer=read --pcieGeneration=5 \
  --pcieLinkLanes=16,8,16 --dataSize=65536

# 4 PCIe switches with 8 endpoints each, 4 KiB per remote pair
python3 -m surrogate --pcieExchange=write --numNodes=4 --gpusPerNode=8 \
  --pcieGeneration=5 --pcieLanes=8 --pcieTrunkLanes=16 --dataSize=4096

# Match the pcie-collective example in the PCIe guide, 1 MiB per rank
python3 -m surrogate --pcieHierarchy=read --collective=allreduce \
  --numNodes=4 --gpusPerNode=8 --pcieLanes=8 --pcieTrunkLanes=16 --dataSize=1048576
```

- `pcie_transfer(scenario, "read", size, link_lanes=(16, 8, 16))` predicts
  an isolated DMA. `duration_ns` includes the first transaction's flight.
  `service_ns` estimates sustained service for concatenating trains. With
  no explicit path it uses `pcieTopology` and the host/endpoint target.
- `pcie_exchange(scenario, "write", bytes_per_peer, trunk_lanes=16)`
  estimates the `pcie-exchange` example. Use `pattern="aligned"` for one
  peer with the same local rank in every remote group. The default
  `"alltoall"` rotates over all remote ranks, or every other GPU when there
  is just one switch. Counts are across all endpoints. Latency is for the
  full exchange through the last barrier.
- `pcie_hierarchy(scenario, "read", trunk_lanes=16)` replaces the remote
  network stages by synchronized PCIe exchanges. It requires a hierarchical
  workload with equal rank shards. Each local fabric runs independently.
  `pcie-collective` runs all groups on a common ns-3 timeline and keeps the
  links alive across barriers. A second reference sums separate local and
  PCIe packet runs at those barriers. Both use direct GPU transfers with
  no NIC, RDMA launch or overlap across phases.

`--pcieHierarchy` and `Scenario.pcie_collective(**options)` use the
[pcie-collective example](PCIE.md#pcie-examples) defaults. These include
two groups of four GPUs, 65536 bytes, full mesh, MCCL SIMPLE, 225 Gbit/s
and 135 ns per link. An explicit `startupDelay` (3500 ns by default)
applies to **each** local injector, including the final AllGather of
AllReduce. With no explicit launch (`startupDelay=0`), estimates use
the configured protocol tables. Other hierarchical network workloads
retain the first-phase override behavior of `gpu-cluster-sim`.

TLP accounting respects DWORD padding, 4 KiB pages, maximum request and
payload sizes, completion boundaries and MRd/CplD directions. The model
counts repeated pages together. It estimates link serialization, tag and
credit windows, ACK/UpdateFC traffic, replay-buffer capacity and shared
trunks. Under simultaneous reads, requests and completions can compete on
the same link. In a PCIe exchange, `read_contention_ns` reports the
additional delay assigned to exposed request/completion contention. It
is included in `duration_ns`.

At a shared switch input, one read can delay later reads to **other**
outputs. When the initial tag window can fill the queue and each read
has one completion, the aligned exchange can use a bounded port schedule.
It follows the request order, tag reuse and the timing of ACKs and credit
returns at one representative group. It samples up to 256 requests per GPU
and two rotations, preserving the short final completion. Longer transfers
reuse the cadence after the first third of that sample. This costs more
than a train estimate but bounds work independently of message size.
The train model still handles groups with more than 32 endpoints,
multi-completion requests, small replay buffers, saturated trunks and
rotating peer ordinals. Both approximations can miss the timing and
arbitration order of individual ports in the [packet model](PCIE.md).

### Optional ordered striped writes

This separate schedule sends a stripe to every peer in rank order before
the next stripe. Each batch ends with one notification per ordered pair
and a barrier. Use the calibration script to build a curve with the
`pcie-exchange` binary, then query that curve without ns-3.

```bash
python3 examples/gpu-cluster/calibrate_striped_pcie.py --output-dir /tmp/pb-striped \
  --switches=4 --ranksPerSwitch=8 --generation=5 --accessLanes=8 --trunkLanes=16 \
  --roundBytes=32768 --stripeBytes=512
python3 -m surrogate --pcieStriped=/tmp/pb-striped/curve.json --dataSize=12288
```

Use a whole number of stripes per peer. `StripedWrites.from_dict` accepts
the decoded JSON. The curve stores measured times for powers of two in
stripes up to one full round, including the round boundary. A query adds
the full rounds and interpolates only the leftover payload within a round.
The test excludes anchor sizes from the residuals. Rebuild the curve for
any change to the layout, generation, timing, MPS, round or stripe size.
The analytical schedules above do not read this file.

## When to run the packet simulator

Use ns-3 for loss, retransmission, RNR, arbitrary custom graphs, packet
traces or detailed queue behavior. The schedule model assumes successful
delivery, no competing jobs and no loss. It treats nominal profile BER as
error free and rejects explicit LLR profiles. Use `voqDropThreshold=0`
for lossless Ethernet comparisons and check actual drops and completion
status even with that setting. A finite estimate cannot certify that a
switch queue is large enough. The main synthetic traffic sweeps set
`switchVoqDepth=65536` to avoid overflowing VOQs. See the
[queue example](CALIBRATION.md#schedule-model-against-ns-3) for the
impact of a smaller depth. The physical topology `interNodeTopology=ring`
requires one rank per host. Detailed RDMA tree and rooted pipelines are outside this model.

An estimate follows the configured ProtoBridge schedule. It makes no
claim about which protocol or algorithm a particular library version
selects on a physical GPU. Recheck a proposed design with packet execution,
especially near changes in protocol, fan-in, tag pressure or staging reuse.

---

## Original wire-rate and H200 theory

The rest of this guide describes the factories in
`surrogate.theory.whitebox_surrogate_v2`. Their `predict()` interface,
defaults and [mechanism equations](#mechanism-equations) are unchanged.
The required `collective` argument selects `allreduce`, `allgather`,
`alltoall` or `sendrecv`. The schedule is selected separately.

## 1. Quickstart

```python
from surrogate.theory.whitebox_surrogate_v2 import make_surrogate_from_wire

# Build a surrogate for H200 NVLink4: 25 GB/s per link, 18 links per GPU.
s = make_surrogate_from_wire(b_link_bytes_per_us=25000, num_lanes=18, algo="ring")

# Predict mean latency of a 256 MiB ring AllReduce on 8 GPUs.
lat_us = s.predict(256 * 1024 * 1024, 8, "ring", credits=128, ber=0, collective="allreduce")
# lat_us == 1325.5  (the H200 reference point)
```

Build a surrogate once, then query it for each operation.

---

## 2. The input model — three stages

| Stage | What you give | Required? |
|---|---|---|
| **① Build** a surrogate | per-link wire rate, lane count, algorithm | yes (or use an H200 preset) |
| **② Query** a latency | data size, GPU count, algorithm, credits, `collective` | yes (5 inputs) |
| **③ Topology** (optional) | a fabric name + physical numbers | no — omit = ideal NVSwitch |

Omitting stage ③ gives the **default fabric**: an ideal non-blocking NVSwitch.
That default is byte-identical to the model before topology support was added,
so the H200 calibration is unchanged. You only need ③ when modeling a real
fabric whose bisection bandwidth or path length differs from ideal NVSwitch.

---

## 3. Build a surrogate

### Recommended: single-wire-rate factory

```python
make_surrogate_from_wire(b_link_bytes_per_us, num_lanes, algo,
                         eta_ring=0.40, eta_tree=0.685, eta_nvls=1.20,
                         eta_fullmesh=1.0, **overrides)
```

Derives every schedule bandwidth from **one** physical input — the per-GPU
NVLink aggregate `B_agg = num_lanes * b_link` — plus three N-independent
efficiency factors. No per-bandwidth calibration needed.

| Input | Meaning | H200 NVLink4 |
|---|---|---|
| `b_link_bytes_per_us` | single NVLink unidirectional wire rate | `25000` (25 GB/s) |
| `num_lanes` | NVLink links per GPU | `18` |
| `algo` | `ring` / `tree` / `nvls` / `fullmesh` (`fm`) | — |
| `eta_ring` / `eta_tree` / `eta_nvls` / `eta_fullmesh` | efficiency factors (defaulted) | 0.40 / 0.685 / 1.20 / 1.0 |

The wire-rate factory derives schedule bandwidths from the per-link rate and
efficiency factors. Use it when describing a platform from its link parameters;
use the presets below to retain the shipped calibration constants.

### H200 presets

```python
from surrogate.theory.whitebox_surrogate_v2 import make_h200_ring_theory, make_h200_tree_theory, make_h200_nvls_theory, make_h200_fullmesh_theory
s = make_h200_ring_theory()      # ships the exact calibrated H200 ring numbers
```

The presets retain their recorded calibration values and accept `**overrides`
(any `__init__` keyword). Calibration sources differ by schedule. For
AlltoAll and Send-Recv use `make_h200_alltoall_theory()` (SIMPLE 46 µs
startup) and `make_h200_sendrecv_theory()` (15 µs startup); both reuse the
H200 ring anchor with a protocol-appropriate startup. For the full-mesh
algorithm use `make_h200_fullmesh_theory()`; its bandwidth is fitted to ns-3.

### Custom hardware

Pass `**overrides` to either factory to replace any anchor value, or construct
directly for a non-H200 platform:

```python
from surrogate.theory import whitebox_surrogate_v2 as wb
s = wb.make_h200_ring_theory(num_lanes=8, startup_us=7)          # H200 ring, 8 lanes, 7us startup
s = wb.TheoryDerivedSurrogate(ring_bw_bytes_per_us=120000, link_latency_us=0.3,
                              credit_bdp_ring_packets=60, startup_us=10.0, num_lanes=8)
```

The full `__init__` parameter list (21 knobs, all defaulted) is in the
`TheoryDerivedSurrogate` class docstring. The parameters that move the clean
(`ber=0`) mean latency:

| Parameter | Units | Affects | H200 ring |
|-----------|-------|---------|-----------|
| `ring_bw_bytes_per_us` | bytes/µs | ring serialization | 177000 |
| `tree_bw_per_level_bytes_per_us` | bytes/µs | tree GPU↔NVSwitch trunk (ns-3-calibrated) | 308300 |
| `nvls_bw_bytes_per_us` | bytes/µs | NVLS serialization | 535500 |
| `fullmesh_bw_bytes_per_us` | bytes/µs | full-mesh serialization (ns-3-calibrated) | 449890 |
| `link_latency_us` | µs (400 ns = 0.4) | ring/nvls/fullmesh propagation | 0.4 |
| `t_min_switch_us` | µs | tree fixed (NVSwitch pipeline cost) | 1.06 |
| `credit_bdp_ring_packets` | packets | ring credit pressure Φ_credit | 91.5 |
| `credit_bdp_tree_packets` | packets | tree credit pressure Φ_credit | 35.5 |
| `startup_us` / `nvls_startup_us` | µs | protocol startup (fixed) | 15.0 / 23.0 |

The remaining knobs (`packet_bw_bytes_per_us`, `spray_chunk_bytes`,
`bulk_chunk_bytes`, `num_lanes`, `fec_*`, `retry_source_*`) only take effect
under link degradation (ber>0) or with FEC/LLR enabled. The bandwidth
parameters are *effective* transfer rates already incorporating protocol
efficiency and spray (not raw per-link × lanes products); the H200 values are
the calibrated anchor, so custom values yield a physically-plausible but
uncalibrated estimate.

---

## 4. Query a latency — `predict()`

```text
s.predict(data_bytes, num_gpus, algo, credits, ber=0, ..., topology=None, *, collective)
```

### Required (5)

| Input | Meaning |
|---|---|
| `data_bytes` | operation data size in bytes |
| `num_gpus` | participating GPU count N |
| `algo` | `ring` / `tree` / `nvls` / `fullmesh` |
| `credits` | flow-control credit count |
| `collective` | `'allreduce'` / `'allgather'` / `'alltoall'` / `'sendrecv'` (keyword-only; not inferred from `algo`) |

### Optional, grouped by mechanism (all defaulted)

| Group | Parameters |
|---|---|
| Reliability / retransmission | `ber`, `fec_enabled`, `llr_enabled`, `fec_n`/`fec_k`/`fec_t`, `retry_mode` (`'gobackn'`/`'sack'`), `retry_buffer_entries`/`retry_buffer_bytes`, `retry_limit`, `strict_reliability`. For NVLS/SHARP collectives the retry-latency term fragments at the collective spray geometry (`SendCollectiveBulk`, e.g. 128 x 128 KiB at 4 GPU / 64 MiB AllGather), not the DATA bulk path — matching the reliability model. |
| Optical links | `optical_fraction`, `optical_hops` |
| Contention | `competing_bw` (traffic on the shared bottleneck) |
| Memory | `mem_bw` |
| Startup | `startup_us` |
| Ablation switches | `include_credit`, `include_fec`, `include_retransmission`, `include_contention` |
| Topology | `topology` (see §5) |

For the common case — clean ideal fabric, `ber=0` — you usually pass only the
five required inputs (`data_bytes`, `num_gpus`, `algo`, `credits`,
`collective`). The rest engage physical mechanisms only when set.

### Collective — AlltoAll and Send-Recv

The algorithm alone no longer fixes the collective. `collective=` names the
operation and, with `algo`, fixes the step count and per-step volume. The
mapping is:

| `collective` | `algo` | steps | modeled work per step | modeled per-GPU work |
|---|---|---|---|---|
| `allreduce` | `ring` | `2(N-1)` | `D(N-1)/N / steps` | `D(N-1)/N` |
| `allgather` | `ring` | `N-1` (one pass) | `D(N-1)/N / steps` | `D(N-1)/N` |
| `allreduce` | `tree` | `2⌊log₂N⌋` | `α(N)·D/steps` (α(N)=1.0/2.0/3.0 structural trunk load: single edge / root with two children / interior node) | `α(N)·D` per trunk |
| `allgather` | `nvls` | `2` | `D/N` | `D` (multicast) |
| `allreduce` | `fullmesh` | `2` | `D/N` | `D/N` per peer (N−1 concurrent) |
| `allgather` | `fullmesh` | `1` | `D/N` | `D/N` per peer (N−1 concurrent) |
| `alltoall` | `ring` / `collnetdirect` | `N-1` | `D/N` | `D(N-1)/N` |
| `alltoall` | `tree` | `⌈log₂N⌉` | `D(N-1)/N / steps` | `D(N-1)/N` |
| `sendrecv` | any | `1` | `D` | `D` (single hop) |

The table describes the surrogate's schedule accounting. Full-mesh peers
transfer concurrently on dedicated bundles, so one phase serializes `D/N` on
each bundle. AlltoAll uses the ring rate plus an optional topology bisection
cap. Send-Recv uses one hop and no pipeline credit-pressure term. Fit conditions
are recorded in [Calibration](CALIBRATION.md).

```python
from surrogate.theory.whitebox_surrogate_v2 import make_h200_alltoall_theory
s = make_h200_alltoall_theory()                         # 46 µs SIMPLE startup
# 256 MiB AlltoAll on 8 GPUs: 7 partner phases, D/N per phase.
s.predict(256 * 1024 * 1024, 8, "ring", credits=128, ber=0, collective="alltoall")

# Send-Recv: one hop, latency = startup + D/ring_bw + link_lat.
s.predict(256 * 1024 * 1024, 8, "ring", credits=128, ber=0, collective="sendrecv")
```

`collective` is required — omitting it raises `TypeError`, and an unknown
name raises `ValueError`. It is never inferred from `algo`.

### Tail latency — `predict_tail()`

Same signature plus `percentile=99` (drops the `include_*` ablation switches):

```python
p99 = s.predict_tail(256 * 1024 * 1024, 8, "ring", credits=128, ber=0, collective="allreduce", percentile=99)
```

---

## 5. Topology (optional) — model a real fabric

By default the model assumes ideal non-blocking NVSwitch (infinite bisection,
1 hop). Pass a `topology=` descriptor to model how a **real** fabric influences
the two parameters topology actually affects: a **bisection-bandwidth cap** on
the schedule serialization rate (`min(algo_bw, bisection)`) and **hop-count
propagation** (`(hop-1) * link_latency` added per step). Three ways to supply
it, simplest first:

### ① Name + physical numbers (recommended)

```python
from surrogate.theory.whitebox_surrogate_v2 import make_topology_from_family

# 8-GPU ring fabric: bisection = 2 links x 25 GB/s = 50 GB/s, hop = 1.
t = make_topology_from_family("ring", N=8, per_link_gbps=25)
s.predict(256 * 1024 * 1024, 8, "ring", credits=128, ber=0, collective="allreduce", topology=t)   # ~4718 us
```

`make_topology_from_family(family, N, links_per_gpu=None, per_link_gbps=None, **params)`
applies the per-family bisection + hop formulas copied from ProtoBridge's DSE
topology grammar, so a **name** + physical numbers yield a `Topology`. Supports
15 families: `ring`, `fullmesh`, `hypercube`, `3d_torus`, `mesh2d`,
`2dfullmesh`, `switched`, `nvl72`, `multiplane`, `leafspine`, `3levelhier`,
`fattree`, `railfattree`, `dragonflyplus`, `2dfullmeshclos`. Family-specific
builder params (`dims`, `radix`, `num_leaf`, `num_planes`, `rail_*`, ...) are
optional kwargs.

> **Unit convention — important.** `per_link_gbps` is the per-link
> **unidirectional** wire rate in GB/s, i.e. `b_link_bytes_per_us / 1000`
> (25 for H200 NVLink4). It must match the `b_link` you used to build the
> surrogate, because the bisection caps the surrogate's own `b_link`-derived
> bandwidth. Non-blocking NVSwitch families (`switched` / `nvl72` /
> `multiplane`) never cap the rate, so `per_link_gbps` may be omitted for them
> (the result equals the ideal fabric).

### ② Hand-computed two numbers

```python
from surrogate.theory.whitebox_surrogate_v2 import make_topology
t = make_topology(bisection_gbps=50, hop_count=1)        # 50 GB/s bisection, 1 hop
```

### ③ Raw dataclass

```python
from surrogate.theory.whitebox_surrogate_v2 import Topology
t = Topology(bisection_bw_bytes_per_us=50000.0, hop_count=1.0)   # raw B/us
```

### What each fabric does

| Fabric | Bisection | Hop | Effect |
|---|---|---|---|
| `switched` / `nvl72` / `multiplane` (NVSwitch) | effectively infinite | 1 | no cap → **ideal** (== default) |
| `ring` | `2 * per_link` (tight) | 1 | caps the rate → much slower |
| `fullmesh` | `N * (N-1) * per_link / 2` (large) | 1 | usually uncapped |
| `3d_torus` / `mesh2d` / `2dfullmesh` | `(N/min_dim) * per_link / 2` | 1 | may cap |
| `leafspine` / `fattree` / `dragonflyplus` / ... | `N * lpg * per_link / 8` | `_leaftier_hop` > 1 | cap + extra hops |

Per-family formulas are implemented by `make_topology_from_name` in
[`whitebox_surrogate_v2.py`](../surrogate/theory/whitebox_surrogate_v2.py).

---

## 6. Scale-out (So) fabric + hierarchical (Su→So) collectives

A hierarchy composes a local stage and a remote stage with their own rates,
startup and topology inputs. The shipped scale-out preset approximates an
uncongested path; packet queues, PFC and detailed synchronization execute in
ns-3. Validate the analytical composition against the selected workload and
reference conditions.

### Compose a hierarchy

Construct a `TheoryDerivedSurrogate` for each local/remote stage using the
[factories or custom inputs](#3-build-a-surrogate) above, then compose them:

```python
from surrogate.theory.whitebox_surrogate_v2 import (
    HierarchicalSurrogate, TheoryDerivedSurrogate, make_surrogate_from_wire,
)

su = make_surrogate_from_wire(20000, 6, "ring", startup_us=10.0)
so = TheoryDerivedSurrogate(
    ring_bw_bytes_per_us=100000, num_lanes=4, startup_us=40.0,
    link_latency_us=1.0, t_min_switch_us=1.5, wire_efficiency=0.95,
)
h = HierarchicalSurrogate(su, so, gpus_per_node=8, num_nodes=4)
lat_us = h.predict(1 << 20, "ring", credits=128, collective="allreduce")
```

The local stage uses per-GPU links; the remote stage uses NICs per node,
Ethernet bandwidth/efficiency and RDMA startup. `make_h200_hierarchical_theory`
is a preset for this composition. Pass `so_factory=make_h200_ethernet_theory`
to that preset for the plain-Ethernet stage described below.

### So topology — `so_topology`

```python
from surrogate.theory.whitebox_surrogate_v2 import make_topology_from_family
so_topo = make_topology_from_family("so_spineleaf", N=num_nodes,
                                     links_per_gpu=8, per_link_gbps=50.0)
```

Three So families (`N` = node count, `links_per_gpu` = NICs/node,
`per_link_gbps` = unidirectional Ethernet GB/s, 50 = 400GbE):

| Family | Hop | Bisection | Use |
|---|---|---|---|
| `so_fullmesh` | 1 | non-blocking | **lower bound** (default); per-node NIC is the bottleneck |
| `so_spineleaf` | 2 | leaf uplink / spine downlink | oversubscribed, 1 inter-switch hop |
| `so_fattree` | 3 | tier-capped | most oversubscribed, 2 inter-switch hops |

For a fully custom So fabric use `make_topology(bisection_gbps=..., hop_count=...)` (§5 ②).

### `predict()` — `collective=` is required, selects the phase decomposition

`collective` is a **required keyword-only** argument (same rule as §4); it selects
how the Su and So stages compose:

| `collective` | Decomposition | So-stage volume |
|---|---|---|
| `allreduce` | Su(rs) + So(rs) + So(ag) + Su(ag) — 4 phases | `D/n_su` (per-node reduced chunk) |
| `allgather` | Su(ag) + So(ag) — 2 phases (ns-3 `Complete()` fires at end of inter-node AG; no third local broadcast) | full `D` (each GPU exchanges the gathered node buffer `D/n_so` with its `n_so−1` peers: `D·(n_so−1)/n_so` per GPU) |
| `alltoall` | Su + So — 2 phases | full `D` (each GPU sends its `D/(n_su·n_so)` chunk to every GPU on the other nodes: `D·(n_so−1)/n_so` per GPU; the Su stage moves `D/n_so` total — the local-peer share `D·(n_su−1)/(n_su·n_so)` per GPU) |
| `sendrecv` | So only — 1 phase | no Su stage (single inter-node hop) |

The composition example above uses explicit non-H200 stage inputs.

---

### Plain Ethernet scale-out

`make_h200_ethernet_theory()` is the lossy counterpart to
`make_h200_roce_theory()`: the same 400GbE L2 wire (`ring_bw=160000`) but a
**store-and-forward** switch pipeline instead of RoCE's cut-through RDMA path,
and `wire_efficiency=1.0` (plain L2 data carries no RoCE IP/UDP/IB headers —
mirroring the ns-3 `EthernetProtocolModel`, which locks `WireEfficiency=1.0`).

```python
from surrogate.theory.whitebox_surrogate_v2 import make_h200_ethernet_theory, make_h200_hierarchical_theory
# Plain-Ethernet So stage in a hierarchical 2-node allreduce (the lossy
# counterpart to the RoCE So stage). The lossy drop/NACK/LLR-retransmit
# behavior is ns-3-only; the surrogate is the uncongested mean (same split
# as RoCE/DCQCN).
h = make_h200_hierarchical_theory(gpus_per_node=8, num_nodes=2,
                                  so_factory=make_h200_ethernet_theory)
h.predict(256 * 1024 * 1024, "ring", credits=128, collective="allreduce")
```

The store-and-forward latency (`link_latency_us=3.0`, `t_min_switch_us=3.0`
vs RoCE's 1.0/1.5) dominates at small messages; at large messages the serial
term dominates and plain Ethernet is marginally faster (no RoCE header
overhead). The profile is a spec-derived **lower bound anchored to ns-3** (no
perftest/blog ground truth for plain Ethernet, unlike RoCE's `ib_write_lat`);
the parity test asserts surrogate ≤ ns-3 with a sanity floor. Calibration +
the ns-3 lossy model (VOQ tail-drop → switch NACK → LLR/SACK retransmit) are
in [Calibration](CALIBRATION.md#plain-ethernet).

## Scope

The model combines collective schedules, credit pressure, FEC expansion,
retry/reload work, shared contention and optional fabric bisection/hop limits.
Omitting `topology` selects an ideal nonblocking NVSwitch fabric. Predictions
can lie above or below packet simulation; accuracy depends on the calibration,
credit window and topology. Use [CALIBRATION.md](CALIBRATION.md) for provenance
and use packet simulation to check configurations selected by the surrogate.

NIC firmware, switch queue dynamics, GPU instructions and stateful RDMA/PCIe
submission are outside these original theory factories. For analytical
estimates of RDMA submission and TLP timings, use the
[schedule API](#schedule-quickstart).


## Tests

```bash
python3 -m pytest surrogate/test/ -q
python3 test/parity/test_surrogate_vs_ns3_fullmesh.py   # fullmesh vs ns-3 (6 pts)
```

`test_theory.py` checks the model is finite, monotone in size, within a 2×
physical band of the ns-3 H200 baseline, and exercises the topology and
collective kwargs: `collective` is required (omitting it raises `TypeError`)
and validated (a bad name raises `ValueError`), an explicit `collective`
reproduces the calibrated ring/tree/nvls configs, the full-mesh algorithm
(steps/per-step/credit, ns-3 reproduction at 256 MiB, `T_AR ≈ 2·T_AG`,
faster-than-ring), the ber>0 GBN-retransmission
path runs under an explicit collective, plus AlltoAll step/volume for ring+tree,
Send-Recv single-hop decomposition, the AlltoAll bisection-cap contention, the
hierarchical (Su→So) decomposition with its required `collective=` and So-family
ordering (`so_fullmesh` ≤ `so_spineleaf` ≤ `so_fattree`) + node-count
monotonicity, and the topology name→Topology factory + error paths. The
full-mesh parity test asserts the ns-3-calibrated surrogate tracks ns-3
within a tight [0.95, 1.05] band across N=8 AR+AG at {16,64,256} MiB.

## Mechanism equations

### Design Rule

The surrogate keeps fixed latency separate from serialized packet work:

```text
L_hat = S_protocol
        + steps * T_fixed
        + steps * T_serial * Phi_credit * Phi_fec * Phi_share
        + T_retransmission
        + T_reload
        + T_fec_latency
```

Credit pressure, FEC expansion, and contention scale only serialized work.
They do not multiply protocol startup, propagation, or switch-pipeline delay.

### Transfer Work

The collective schedule determines the number of steps and data per step.
Serialized time is

```text
T_serial = B_step / BW_eff
```

`B_step` and `steps` are defined once in the
[collective schedule table](#collective--alltoall-and-send-recv).
The [factory parameter table](#custom-hardware) gives the shipped effective
rates. Ring uses link propagation for fixed service; tree uses switched-path
service; NVLS uses its multicast schedule. AlltoAll and Send-Recv use the ring
rate. A supplied topology caps serialization by the available bisection rate.

### Credit Pressure

With `C` credits and `B_chunk` bytes per credit, the sender can keep
`C * B_chunk` bytes in flight. The schedule requires

```text
C_bdp = BW_path * T_credit_return / B_chunk
Phi_credit = max(1, C_bdp / C)
```

The ratio `C / C_bdp` is the fraction of path bandwidth sustainable by the
credit window. The current H200 profile uses 91.5 packets for ring and 35.5
packets for tree. NVLS does not apply the endpoint credit factor in the
evaluated profile. The scale-out (So) presets (`make_h200_roce_theory`,
`make_h200_ethernet_theory`) pin both BDPs to infinity: the ns-3 So
(inter-node) path bypasses the per-VC credit gate — scale-out traffic is
governed by ECN/DCQCN or VOQ tail-drop + LLR, not credits — so the So stage
must not inherit the NVLink credit window.

### FEC

For RS(`N_fec`, `K_fec`, `T_fec`), coding expands protected traffic by

```text
Phi_fec =
    1 + f_optical * (N_fec / K_fec - 1)
```

The codec pipeline latency is added separately as `T_fec_latency`.

For a pre-FEC BER `b`, a ten-bit symbol is erroneous with probability

```text
p_symbol = 1 - (1 - b)^10
```

If `X` is binomial with `N_fec` trials and probability `p_symbol`, a codeword
is uncorrectable with probability `Pr[X > T_fec]`. Packet failure probability
accounts for every codeword carried by that packet.

### Link-Level Retransmission

One protocol step can issue several packet fragments in parallel. The step
cannot complete until its slowest required fragment arrives. If each fragment
fails with probability `p` and the step contains `P` fragments, the expected
maximum number of attempts is

```text
E[A_max] = sum over r >= 0 of (1 - (1 - p^r)^P)
```

Selective Acknowledgment retransmits only failed fragments:

```text
T_retransmission,SACK =
    steps * T_serial * (E[A_max] - 1)
```

Go-Back-N also retransmits the issued suffix of the active window. Its mean
suffix length is `(W + 1) / 2`, where

```text
W = min(C, C_bdp, packets_per_transfer)
```

The implementation enforces that Go-Back-N cannot predict less
retransmission delay than Selective Acknowledgment. When a required packet is
absent from the configured retry buffer, `T_reload` adds the source latency
and source transfer time. The optical study uses GPU HBM as this source.

### Contention

`rho_shared` is the fraction of the selected link or switch-output capacity
consumed by concurrent traffic using that bottleneck. Residual capacity is
`BW_eff * (1 - rho_shared)`, so

```text
Phi_share = 1 / (1 - rho_shared)
```

`BW_eff` is the capacity the serial term actually serializes over — the
collective's schedule rate (ring rate for alltoall/sendrecv phases, tree/NVLS
trunk otherwise) already capped by any topology bisection/egress bottleneck.
Computing `rho_shared` against the uncapped link rate understates the penalty
exactly when the bottleneck is tightest (25 GB/s competing on a 50 GB/s-capped
link doubles the transfer; against the raw 177 GB/s rate it would barely
register).

Disjoint routes use `rho_shared = 0`. Source injection rate is not substituted
for bottleneck utilization.

## Implementation

The formulas and public factories are implemented in
[`whitebox_surrogate_v2.py`](../surrogate/theory/whitebox_surrogate_v2.py).
The [example catalog](../examples/gpu-cluster/README.md) lists independent
comparisons and sweep scripts; their recorded outputs have different scopes
from hardware validation.
