# Calibration and validation

This guide records reference data, fitting conditions, comparison results
and reproduction commands. Protocol mechanisms are defined in
[Architecture](ARCHITECTURE.md), parameters in [Configuration](CONFIG_GUIDE.md),
and analytical equations in [Surrogate](SURROGATE.md#mechanism-equations).

The local GPU-fabric reference is NVIDIA H200 NVLink4. Third-party measurements,
fits to ns-3, and comparisons with ns3-rdma have separate scopes. Detailed
RDMA/IBGDA and PCIe defaults remain uncalibrated mechanism inputs.

## Reference map

| Case | Reference | What the recorded comparison establishes |
|---|---|---|
| [Schedule model](#schedule-model-against-ns-3) | 17,024 matched ns-3 runs | Accuracy and cost across scale-up, scale-out, hierarchical, RDMA and PCIe schedules under lossless operation. |
| H200 ring | H200 reference values and a committed ns-3 baseline | Workload-specific ring settings; credit and topology conventions matter. |
| RoCE P2P | Embedded third-party ConnectX-7 perftest data | Raw-RDMA latency/bandwidth parameters for the recorded setup. |
| Full-mesh | ns-3 sweep | A surrogate fit to packet simulation, without a hardware reference. |
| Tree | ns-3 sweep on the 18-lane fabric | A surrogate fit to packet simulation, without an H200 tree hardware reference. |
| Loss recovery | SRNIC Figure 11 / ConnectX-6 | Normalized recovery trends under random packet loss. |
| NCCL protocol shapes | Demystifying NCCL Figure 6 / four GH200s | Ring/tree and LL/LL128/SIMPLE trends under the mapped intra-node setup. |
| PFC and scale-out | Independent ns3-rdma runs | Matched simulator behavior with different pause criteria. |
| Shared contention | Native regression workloads | Controlled separation of link sharing and the optional WFQ penalty. |

Results below describe recorded experiments. Re-run their scripts to establish
numbers for a new commit or configuration. A fit to simulation does not supply
hardware timing for a different GPU, NIC, memory path or submission mode.

## Schedule model against ns-3

We compared the [Python schedule model](SURROGATE.md#schedule-quickstart)
with ns-3 packet simulations using the same inputs. Hardware accuracy
requires separate measurements. Link rates and launch times come from the input
configuration. The main comparisons use no fitted corrections. The older
theory presets and the optional striped-write interpolation have separate
scopes.

### Check the saved packet timings

From the repository root on Python 3.10 or newer, run the following
without an ns-3 build. The replay uses the standard library.

```bash
replay=examples/gpu-cluster/replay_surrogate.py
python3 "$replay" --suite pcie-collective
python3 "$replay" --csv /tmp/pb-replay.csv
```

The reference in `surrogate/calibration/schedule_ns3.json` stores the
17,024 packet durations and their provenance. The replay regenerates
the ordered input flags, checks their digest together with the bundled
configuration files and measured durations, then predicts each latency.
It exits with an error on changed inputs or a failed accuracy target.
The predictor has no dependency on this reference. Run the live tests
when the ns-3 implementation or its defaults change.

### Reproduce the comparisons

Use the repository root, Python 3.10+ and a release build with examples.
The scripts use the standard library. All five validation suites used
revision `9b6780bf1364` on Linux x86-64, GCC 11.4 and Python 3.10.12.
The schedule was frozen at `20f7174f1721`. The subsequent change
normalizes integer-valued DMA rates across JSON, CLI, profile and Python
inputs so the same half-nanosecond tie is rounded consistently.
We kept the input matrices fixed. Comparing the two revisions on the
same 17,024 inputs changed 51 predictions, all from configuration files,
by at most 60 ns. Repeating both pressure tests gave identical timings
and transaction counts in all 2,400 cases. Revision `25e6b0f` extends this
normalization to direct `pcie_transfer` memory arguments before the cache
lookup. We replayed the packet reference with this change and verified
every prediction against the live validation results.

The batch CLI produced the same predicted nanoseconds for all 17,024
operations. It processed 17,536 requests because each of the 512 PCIe
chains has one read followed by one write.

The supplementary fixed-size, size-extension, equal-payload, phase and
striped tests were collected on `810c1437b94d`. They do not exercise
the later changes to DMA scheduling on multi-host rings, SIMPLE slice
lane reuse or dedicated full-mesh proxies.
We verified each of their predictions on the validation revision.

```bash
./ns3 configure --enable-modules=gpu-cluster --enable-examples --enable-tests -d release
./ns3 build gpu-cluster-sim custom-pcie-topology pcie-exchange pcie-collective
validate=examples/gpu-cluster/validate_surrogate.py
out=/tmp/pb-validation

# Randomized domains. One packet process per point.
python3 "$validate" --samples 32 --seed 683164 \
  --exclude-seeds 926731 683118 683158 --chain-delays-ns 12 35 110 190 \
  --jobs 1 --timeout 600 \
  --output-dir "$out/main"
python3 "$validate" --suite pcie-collective --samples 32 --seed 683164 \
  --jobs 1 --timeout 600 --output-dir "$out/pcie-holdout"
# Multi-host rings, detailed writes and three memory paths.
python3 "$validate" --suite rdma-ring --samples 32 --seed 913269 \
  --jobs 1 --timeout 900 --output-dir "$out/ring-holdout"
# Independent access-link pressure sweep.
python3 "$validate" --suite pcie-pressure --samples 1200 --seed 8645126 \
  --jobs 4 --timeout 600 --output-dir "$out/pressure"
# For each staged exchange, vary queue depth and the posted credit window.
python3 "$validate" --suite staging-pressure --samples 240 --seed 417572 \
  --jobs 8 --timeout 900 --output-dir "$out/staging"
# Optionally save all five new packet suites in one new reference file.
python3 examples/gpu-cluster/replay_surrogate.py --reference "$out/packet.json" \
  --capture "$out/main" "$out/pcie-holdout" "$out/ring-holdout" \
  "$out/pressure" "$out/staging"
# Local GPU groups and PCIe on the same timeline.
python3 "$validate" --suite pcie-collective --samples 20 --seed 691381 \
  --jobs 4 --timeout 600 --output-dir "$out/integrated"
# The same inputs using separate packet processes for each phase.
python3 "$validate" --suite pcie-hierarchy --samples 20 --seed 691381 \
  --jobs 3 --timeout 300 --output-dir "$out/components"
# Seventeen sizes, including 7, 8 and 9 MiB.
for suite in fixed fixed-collective fixed-pcie; do
  python3 "$validate" --suite "$suite" --jobs 7 --timeout 3600 \
    --output-dir "$out/$suite"
done
# Additional local and inter-host inputs, 32 B to 1 GiB.
python3 "$validate" --suite fixed --jobs 2 --timeout 600 \
  --sizes 32 64 96 128 224 256 352 512 992 1056 8160 8192 8224 131040 \
  131072 131104 2097120 2097184 8388576 8388640 67108864 134217728 \
  268435456 536870912 1073741824 --output-dir "$out/size-extension"
# Separate interpolation test with 13 specific PCIe layouts.
python3 examples/gpu-cluster/calibrate_striped_pcie.py --matrix \
  --samples 16 --seed 78051 --jobs 2 --timeout 300 --output-dir "$out/striped"
```

For a quick check, use `--samples 1` on the standard suite. The standard
suite has 365 strata, each contributing one case per sample. The file
`points.csv` includes the input flags, predictions, packet
durations, signed errors and wall times. `summary.json` includes seeds,
revisions, binary digests and statistics. The harness makes predictions
before launching ns-3. A timeout, incomplete simulation, packet loss,
retransmission or a mismatched transaction count fails the comparison.
Rows with a measured duration remain in the statistics even if another
check fails.

### Scoring and scope

Each row contributes one absolute percentage error,
`100 × |estimate − reference| / reference`. MAPE is its arithmetic mean.
P95 is the value at one-based sorted position `ceil(0.95 × count)`.
The acceptance limits for this experiment were **MAPE ≤ 5% and P95 ≤ 10%**
for each primary domain and the aggregate, with zero invalid runs. These
are engineering targets for the selected input distribution. Some
individual configurations exceed 10%.

The standard matrix spans 2–32 local ranks, 2–8 single-rank hosts, and
4–128 ranks in mixed networks. Local fabrics include ring, switched
and full mesh with 160–800 Gbit/s per link. Network cases include host,
ToR, rail, full mesh, leaf-spine and a gateway ring. The test varies
launch delay, channels, lane counts, switch timing, message sizes,
protocol choices, transfer chunks, compute costs and per-phase paths.
The 17 bundled lossless programs also exercise configuration parsing.
PCIe tests cover Gen3–5 and mixed link widths. The native RDMA tests
include nine operations and GPU-direct, host and staged payloads.

| Schedule | Pairs | MAPE (%) | P95 (%) | Max (%) | >10% | Median speedup |
|---|---:|---:|---:|---:|---:|---:|
| Scale-up | 1,664 | 0.079 | 0.212 | 7.941 | 0 | 40.0× |
| Scale-out | 1,728 | 0.004 | 0.017 | 0.435 | 0 | 30.2× |
| Multi-host ring | 320 | 0.160 | 0.632 | 7.925 | 0 | 26.5× |
| Hierarchical | 1,920 | 0.014 | 0.028 | 3.919 | 0 | 49.1× |
| Hierarchical, 64 or 128 ranks | 640 | 0.027 | 0.063 | 3.711 | 0 | 411.5× |
| RDMA, bandwidth | 864 | 0.184 | 1.141 | 7.570 | 0 | 23.2× |
| RDMA, PCIe TLP | 864 | 0.384 | 1.771 | 13.191 | 4 | 15.3× |
| Hierarchical RDMA | 1,920 | 1.652 | 7.014 | 23.874 | 39 | 38.3× |
| Protocol profiles | 544 | 0.122 | 0.546 | 3.892 | 0 | 9.6× |
| PCIe chains | 512 | 0.144 | 0.746 | 3.371 | 0 | 25.6× |
| PCIe peer exchanges | 704 | 1.116 | 3.833 | 8.880 | 0 | 37.2× |
| Standard matrix | 11,680 | 0.413 | 2.413 | 23.874 | 43 | 32.0× |
| Local GPUs + PCIe | 1,024 | 0.714 | 2.609 | 15.686 | 2 | 26.9× |
| Standard plus integrated PCIe | 12,704 | 0.437 | 2.443 | 23.874 | 45 | 31.8× |
| Rings with detailed RDMA | 1,920 | 0.438 | 2.159 | 11.700 | 2 | 15.5× |
| All single-worker pairs | 14,624 | 0.437 | 2.402 | 23.874 | 47 | 29.2× |

The first 11 rows are the standard matrix. The integrated GPU + PCIe test
adds 1,024 pairs. In these 12,704 pairs all 12 domains passed both limits.
6,330 estimates matched to the nanosecond, 238 differed by more than 5% and
45 by more than 10%. P99 was 6.869%. Weighting by packet-simulated latency
gives 0.169% absolute error.

With the detailed RDMA ring matrix and two pressure tests below, all 17,024
packet runs completed. MAPE was 0.736%, P95 was 4.227% and P99 was 8.545%.
The worst absolute percentage error was 23.874%. 97 pairs exceeded 10%. This
aggregate depends on the mix of workloads. Repeating the five largest errors
from each of the five suites reproduced both durations in every pair.

We chose the first standard and integrated PCIe seed starting at 683161 that
avoided duplicate inputs and the development data. The first PCIe chain
interval contains only 8, 9, 10 and 11 bytes. Development runs at both 85
and 230 ns already included all four sizes, so the new chain grid uses 12,
35, 110 and 190 ns within the previous delay range. A direct comparison of
the two generators on the same seed changed only the 512 chain delays and
preserved all size intervals. In an earlier check of the generator, running
the same two pressure sweeps before and after adding the delay option
reproduced all 2,400 sets of inputs, transaction counts and durations. The
standard run redrew 16 collisions with three earlier seeds generated on the
new grid in the same strata. The checks use flags only, before running the
simulator. All 17,024 inputs were distinct and had no exact matches in
130,161 recorded development configurations, including when comparing flags
without suite names. The same kinds of links, operations and schedules
appear in both sets.

A previous 17,024-pair run (`f4b6451`) helped identify a SIMPLE ring error
on partially occupied lanes. We counted the entire run as development data
and redrew all five suites. In 720 additional development cases for this
issue, tracking lane availability and returning credits reduced P95 from
14.47% to 0.49%. On a separate set of 720 slice checks after the change,
MAPE fell from 2.142% to 0.168% and P95 from 14.225% to 0.603%. Maximum
error was 8.97%. The checks used 2, 4, 8 and 16 ranks on direct rings, full
meshes and switches with 1, 2, 3, 4 or 8 lanes. Both sets are outside the
table.

A second development run (`b62dbf5`) exposed a full-mesh AllToAll residual.
On four hosts of four GPUs, 144,204,963 input bytes and four lanes, ten
fragments per remote transfer leave lanes free at different times. Modelling
the proxy's last busy interval changed 631.373 µs to 569.175 µs, matching
ns-3. This proxy change alone affected one of the previous 17,024 pairs. On
960 separate, previously unseen full-mesh cases with 2–8 hosts, 2–8 GPUs per
host and 2–24 lanes, MAPE fell from 1.400% to 0.016% and P95 from 9.455% to
0.058%. The maximum fell from 26.47% to 1.89%. These checks are separate
from the final table, which uses new draws in all five suites.

In the standard and integrated PCIe tests, 39 of the 45 errors over 10% were
hierarchical RDMA. The largest relative error was -23.874% for
`hierarchical-rdma`, with 366.706 µs predicted and 481.709 µs simulated.
The workload is a 16-rank AllToAll with four GPUs per host, CPU
submission and a PCIe Gen5 root complex. In this case each rank has
2,296,704 bytes of input. Each of its 12 remote peers receives 143,544
bytes, split into two 65,536-byte chunks and a 12,472-byte tail. All 576
work queue entries completed. The last data was ready at 478.663 µs,
and the last completion was observed 3.046 µs later. The model's final
completion stage was 3.048 µs. Most of the shortfall is already present
at data delivery.

We varied one input at a time after scoring this point. These diagnostics
are outside the validation matrix. Rates and launch costs remain unchanged
in the examples below.

| Change from the original configuration | ns-3 (µs) | Estimate (µs) | Signed error (%) |
|---|---:|---:|---:|
| Original staged path | 481.709 | 366.706 | −23.87 |
| `rdmaStagingBufferBytes=143544` | 387.548 | 301.225 | −22.27 |
| `rdmaStagingChunkBytes=16384` | 342.984 | 337.186 | −1.69 |
| `rdmaStagingChunkBytes=8192` | 339.375 | 209.907 | −38.15 |
| `pcieTopology=switch` | 487.865 | 471.161 | −3.42 |
| `rdmaDataPath=gpudirect` | 203.547 | 203.663 | +0.06 |
| `rdmaQueueDepth=1` | 431.759 | 745.910 | +72.76 |

We also disabled switch marking with `--ecnThreshold=0` in the packet
simulator. With default queue depth the duration changed from 481.709 to
492.700 µs. At depth one it changed from 431.759 to 420.485 µs. This
perturbation alone does not explain the 115.003 µs shortfall. The
surrogate does not model explicit ECN feedback.

A larger buffer can admit the tail alongside two full chunks. This
changes packet latency while leaving considerable error in the estimated
overlap. The discrepancy also depends on PCIe sharing and the staging
path. A smaller chunk can either help or hurt accuracy. Use packet
simulation when choosing staging resources or very small queue depths.
For example, the depth-one estimate predicts the wrong direction for the
latency change.

To reproduce the original case and the depth-one stress case, use a
Bash array of the simulated parameters and add one override at a time.

```bash
case_flags=(
  --collective=alltoall --algorithm=hierarchical --dataSize=2296704
  --numNodes=4 --gpusPerNode=4 --intraNodeAlgorithm=fullmesh
  --intraNodeTopology=fullmesh --interNodeTopology=host --linksPerGpu=2
  --numLanes=4 --latency=360 --bandwidth=400 --interNodeBandwidth=200
  --interNodeLatency=950 --interNodeSpines=0 --switchCutThroughDelay=200
  --bulkChunkSize=1048576 --switchVoqDepth=65536 --startupDelay=1
  --startupLL=1 --startupLL128=1 --startupSIMPLE=1 --interNodeStartup=1
  --rdmaSubmission=detailed --rdmaInitiator=cpu --rdmaDataPath=staged
  --pcieModel=tlp --pcieGeneration=5 --pcieTopology=root
)
for depth in 128 1; do
  python3 -m surrogate "${case_flags[@]}" --rdmaQueueDepth="$depth"
  ./ns3 run gpu-cluster-sim --no-build -- "${case_flags[@]}" --rdmaQueueDepth="$depth"
done
```

Across the 1,792 standard and integrated tests with an explicit
`collective=alltoall`, MAPE was 0.832% and P95 was 5.052%. Of the
21 errors over 10%, 19 were in hierarchical RDMA. The other two were
integrated GPU and PCIe runs. Within the 480 hierarchical RDMA AllToAll
cases, P95 reached 9.130%. Among the 480 ordinary hierarchical AllToAll
cases, P95 was 0.042%.

### Multi-host ring and detailed RDMA

The additional 1,920 ring runs use 2–4 hosts with 2, 4 or 8 GPUs each. Each
combination of five network layouts, two ring algorithms, two PCIe models
and three memory paths contributes 32 cases. `ring` exercises AllReduce,
ReduceScatter and AllGather. `ncclring` exercises AllReduce with rotating
channels. Both CPU and GPU submission are present. Local and remote launches
are set to 1 ns to expose transfer and synchronization costs.

| RDMA payload | Pairs | MAPE (%) | P95 (%) | Max (%) | >10% |
|---|---:|---:|---:|---:|---:|
| GPUDirect | 640 | 0.326 | 1.785 | 7.364 | 0 |
| Host memory | 640 | 0.448 | 2.162 | 10.891 | 1 |
| Host staging | 640 | 0.540 | 2.559 | 11.700 | 1 |

Both errors above 10% involved `ncclring`, a ToR switch and PCIe
transactions. The largest was a staged four-channel AllReduce on three
hosts of eight GPUs. The model predicted 107.373 µs versus 121.600 µs in
ns-3. Changing only the channel count to one reduced the error to 0.21%.
The second was a single-channel host-memory AllReduce on four hosts of four
GPUs. Its 10.89% error fell to 0.14% when the PCIe topology changed from
switch to root. These controls indicate sensitivity to overlapping DMA
and shared paths. They do not establish a preferred hardware configuration.

#### Sensitivity to PCIe port contention

The following development comparisons use the same packet durations with the
previous model (`810c143`) and with the DMA window scheduler (`f4b6451`). We
used these workloads to develop the scheduler. They can overlap and are
excluded from the independent validation metrics.

| Development set | Pairs | Prior MAPE (%) | MAPE (%) | Prior P95 (%) | P95 (%) | Max (%) |
|---|---:|---:|---:|---:|---:|---:|
| Multi-channel | 1,344 | 3.05 | 1.38 | 12.58 | 5.90 | 18.38 |
| High contention | 144 | 24.03 | 4.73 | 37.76 | 16.56 | 25.39 |
| Mixed topology | 560 | 5.67 | 2.10 | 23.19 | 6.83 | 23.98 |

The high-contention sweep held two hosts with four GPUs each, four channels,
a 51,146-byte shard and PCIe Gen4 x8 fixed. It varied MPS, MRRS, queue depth
and tags. Its P95 still exceeds 10%. The mixed-topology sweep varied five
layouts and used GPUDirect or host memory. For example, in a four-channel
rail run with two hosts of eight GPUs, the shared root could hold up other
destinations behind a full response port. Accounting for this reduced the
shortfall from 21.55 µs to 2.44 µs against the packet time of 62.57 µs.

Across a broader development collection (31,033 observations in 47 sweeps),
6 sweeps exceeded 10% P95. Their largest outliers involved staging through a
shared PCIe switch. Check near-saturation cases with ns-3, particularly for
small queues, partial buffer reuse or many concurrent transfers.

A separate development check of 120 large ring cases gave MAPE 0.509%, P95
2.126% and maximum 9.644% against ns-3. The long-ring acceleration paths
also matched full schedule evaluation on 2,580 inputs. That second check
compares two ways to evaluate the same predictor. Neither check contributes
pairs to the table.

### Prediction cost

The speedup column is the median of paired wall-time ratios. One worker
evaluates the predictor in a loaded interpreter, including configuration and
transaction counts, then starts a fresh ns-3 process and captures its
output. Across 14,624 such pairs, the median predictor call took 707.1 µs
and the median packet run took 24.31 ms. Sums were 64.78 s and 4,262.10 s,
respectively (65.8×). The packet binary was faster in 13 cases, comprising
12 integrated GPU and PCIe runs and one PCIe peer exchange.

Process launch contributes to the ratio, especially for small messages. For
96 fixed local, scale-out and hierarchical inputs at 256 KiB, 8 MiB and 32
MiB we also measured both tools as fresh processes. Using the median of
three calls per process and nine in-process calls per input, the median
paired speedup was 0.13× for `python3 -m surrogate` and 35.1× when
constructing a `Surrogate` and calling `estimate()` within Python. The CLI
was faster on 0 of 96 inputs. With `--batch -`, one Python process handled
all 96 inputs in 254.8 ms (median of five runs including startup, standard
input and output). The sum of the per-input median packet process times was
2236.5 ms (8.8×). Wall times depend on the machine and load. The two
pressure tests ran in parallel workers and have no speedup claims.

### Schedule boundaries and fixed links

The fixed sweeps include AllReduce, ReduceScatter, AllGather and AllToAll.
Each size uses two local full-mesh configurations (4 and 8 ranks), four ToR
configurations (one GPU per host with 4, 8, 16 and 32 hosts), and two
configurations with eight local GPUs per host (2 and 4 hosts). The latter
use either RoCE, PCIe reads or PCIe writes between groups. Local GPU links
use MCCL SIMPLE at 225 Gbit/s with 135 ns delay. The network uses 400
Gbit/s. PCIe uses Gen5 x8 access and x16 switch links.

For the 17 sizes from 1 KiB to 32 MiB, 544 network and local runs plus 272
integrated GPU + PCIe runs gave MAPE 0.050%, P95 0.192% and maximum 2.868%.
An additional 25 sizes on local and network links (800 runs) included 32 B,
1 GiB and sizes on either side of common message boundaries. Their MAPE was
0.003% and P95 was 0.016%. These sweeps use fixed links, so their error
distribution can differ from the randomized matrices.

An additional 240 AllToAll runs keep outgoing bytes per rank equal across 4,
8, 16 and 32 ranks. For `R` ranks and `S` useful bytes excluding the
self-copy, set `dataSize = S × R / (R − 1)`. We rounded 20 target sizes in
KiB (3, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 6144, 7168, 8192,
9216, 10240, 12288, 16384, 24576, 32768) to the nearest multiple of 3255
bytes, the least common multiple of 3, 7, 15 and 31. Each size uses the 12
fixed AllToAll configurations above. Latency MAPE was 0.129% and P95 was
0.771%. For the effective rate `S / completion time` per rank, MAPE was
0.129% and P95 was 0.765%.

The driver reported a single wire protocol for 1,472 of the 1,664 local
cases. The predicted data stages matched all 1,472 reports. An additional
336 local cases checked the algorithm and protocol around per-rank LL and
LL128 thresholds, the grouped AllToAll cutoff at 16 KiB per channel per
peer, automatic NVLS selection, both MCCL dispatch settings and chunk
boundaries. All selections agreed. The per-phase label on multi-host
collectives does not expose one protocol for the entire operation.
On the 336 boundary cases, latency MAPE was 0.072%, P95 was 0.143%
and the largest error was 4.751%, on a tree workload.

### GPU and PCIe phases

The main GPU + PCIe reference uses `pcie-collective`, which keeps all local
GPU groups and the PCIe fabric on one ns-3 timeline. It reports separate
local and PCIe times. All groups meet at explicit barriers. Local elapsed
time follows the slowest group.

On the 1,024 integrated cases the local stage had 0.008% MAPE and 973 exact
timings. Measuring the PCIe portion alone gave 1.371% MAPE and 4.386% P95.
Its 5 errors above 10% warrant attention even where the full operation is
close. To check cancellation between stages, we summed the absolute errors
in ns for the two stages and divided by the reference total for each input.
That average was 0.7147%, compared with 0.7135% MAPE for the full operation.

As a sensitivity check, we ran 640 additional configurations both this way
and as separate packet processes at each barrier. The estimates were
identical across the two reference methods. Relative to the single-process
reference, the phase sums differed by 0.012% on average and at most 2.406%
(211 ns maximum absolute difference). All 50 nonzero differences were in the
PCIe portion. Link state can persist across barriers. For the 272 fixed GPU
+ PCIe runs the largest relative difference between reference methods was
0.064%. GPU packet counts after accounting for group replication and all
measured PCIe transaction counts agreed. The phase sums do not contribute
extra samples to the primary results.

### PCIe pressure and host staging

The two pressure suites deliberately concentrate on sources of large
residuals. The first uses matching-ordinal reads with 2–5 PCIe switches,
3–16 endpoints per switch, x2/x4/x8 access links and x16/x32 trunks.
Head-of-line blocking can couple requests for distinct output ports. The
second uses 240 staged RDMA workloads, each run with five combinations of
switch queue depth and posted credits. The local launch and network startup
overrides are 1 ns in that suite.

| Pressure test | Pairs | MAPE (%) | P95 (%) | Max (%) | >10% |
|---|---:|---:|---:|---:|---:|
| Aligned PCIe reads | 1,200 | 2.041 | 7.524 | 16.988 | 29 |
| Host staging | 1,200 | 3.071 | 8.263 | 17.711 | 21 |

The largest read error came from 5 switches with 16 endpoints each and Gen4
x2 access. The estimate was 11.806 µs versus 14.222 µs in ns-3. The largest
staged error was +17.711% on 3 hosts of 4 GPUs, for alltoall over the
leafspine topology. Partial overlap and staging-buffer reuse warrant a
packet check. For the staged tests we compared the percentage change from
depth 64 with 32 header credits, using each model's own baseline. Across the
960 changes the mean absolute difference was 1.757 percentage points and P95
was 6.741 points.

### Optional interpolation for striped writes

The separate ordered-write model uses seven ns-3 measurements per layout.
Across 13 layouts, its 91 calibration points and 208 test points have
disjoint tail sizes within each layout. Test MAPE was 0.337%, P95 1.323% and
maximum 2.527%. These numbers cover new sizes on the **same** layouts. A
different PCIe topology or ordering policy requires its own checks.

### Completion and queues

Predictions assume successful delivery. For example, the following
configuration overloads the default 10,000-packet VOQ. The binary can
exit successfully while reporting `status=incomplete`. It dropped 4,502
packets and completed only 42 of 128 WQEs in this example. The watchdog
time is invalid for latency scoring. With `--switchVoqDepth=65536`, all
128 WQEs completed without loss in 883.006 µs. The estimate was 864.025 µs.
This diagnostic is separate from the matrix.

```bash
./ns3 run "gpu-cluster-sim --numNodes=2 --gpusPerNode=8 --interNodeTopology=host --interNodeLatency=1000 --algorithm=hierarchical --rdmaDataPath=gpudirect --pcieModel=tlp --rdmaSubmission=detailed --collective=alltoall --dataSize=8388608" --no-build
```

## H200 ring and baseline data

The hardware/protocol reference lives in
[`h200-ll128.profile`](../configs/protocol_profiles/h200-ll128.profile).
The eight-GPU, 1 MiB ring example produces 38.3 us against the documented
37.24 us hardware reference. Use the full workload conditions when comparing
other sizes; this single point is not a dataset-wide accuracy metric.

[`h200_ring4_ar_baseline.json`](../surrogate/calibration/h200_ring4_ar_baseline.json)
contains 27 **ns-3** observations: nine sizes, three seeds each, four GPUs and
64 KiB–1 GiB payloads. Its 400 Gb/s link override differs from the eight-GPU
profile's 170 Gb/s effective per-lane value. The JSON does not record a credit
window; do not treat it as an unqualified pin for arbitrary credit settings.

One baseline-style run is:

```bash
./ns3 run "gpu-cluster-sim --numGpus=4 --topology=ring --algorithm=ring --dataSize=1048576 --bandwidth=400 --latency=400 --startupLL=15000 --startupLL128=25000 --startupSIMPLE=46000" --no-build
```

The analytical ring preset uses 177000 B/us, fitted to the H200 reference;
the wire-rate factory gives 180000 B/us under its 18-lane/25000-B/us inputs.
Recorded eight-GPU/256-MiB predictions change from approximately 1347.65 us
at 128 credits to +42.3% at 64 credits. NVLS uses a separate multicast-derived
rate of 535500 B/us; recorded comparisons on the 18-lane spray fabric place
it about 1.07–1.17 times ns-3. These presets are not universal lower bounds.

The [consistency report script](../examples/gpu-cluster/surrogate_ns3_consistency.py)
compares the four schedule presets. Stored reports can use older constants;
use the fitted files and workload conditions below for current parameter provenance.

## RoCE P2P

The [calibration script](../examples/gpu-cluster/calibration/roce_p2p_calib.py)
embeds a third-party perftest reference: ConnectX-7 400G, RoCEv2, RC, MTU 4096,
TX depth 128. Extracted constants are stored in
[`roce_p2p_calib.json`](../configs/calibration/roce_p2p_calib.json).
This reference measures raw one-sided RDMA; it does not identify collective
launch, GPU WQE construction, congestion-control or PCIe TLP service costs.

| Constant | Value | How extracted | Fit quality |
|----------|-------|----------------|-------------|
| per-QP single-flow ceiling | 49.0 Gbps | single-QP `ib_write_bw` saturation | direct |
| wire efficiency | 0.988 | 8-QP saturation 395/400 = 0.9875 | direct |
| per-message fixed latency | 1.45 µs | 2-byte `ib_write_lat` (doorbell + prop + completion) | — |
| single-write serialization rate | ~199 Gbps | 2B→64 KB `ib_write_lat` slope (JSON stores 199.26; surrogate uses the round 192 Gbps = 24 k B/µs, which fits the linear endpoints better) | — |
| NIC message-issue rate | ~8.2 Mmsg/s | 2B/4B/64B `ib_write_bw` (∝ S; mean 8.24, 64 B point 8.16) | MAPE 1.6 % |
| `ib_write_lat` curve L(S)=a+b·S^c | a=1.45, b=1.65e-3, c=0.669 | 4-point `curve_fit` | MAPE 0.11 % |
| saturation knee | 4 KB | 90 % of ceiling | — |
| line rate | 400 Gbps | ConnectX-7 spec | match |

The analytical `make_connectx7_p2p_perftest_theory()` preset records 2.60% MAPE
against `ib_write_lat`. The packet-level latency sweep records 5.26% MAPE
with startup 950 ns, link latency 100 ns, switch service 200 ns and 400-Gb/s
links on a shared-leaf (`tor`) topology. The bandwidth sweep with a 49-Gb/s
per-QP ceiling records 3.20% MAPE for sizes at least 64 MB; its small-size
transition remains sensitive to chunk coalescing and message issue rate.

```bash
python examples/gpu-cluster/calibration/roce_p2p_calib.py
python examples/gpu-cluster/roce_p2p_ns3_sweep.py
python examples/gpu-cluster/roce_p2p_bw_sweep.py
```

Use the embedded reference and each script's recorded settings. The data gives
no independent validation of multi-hop scaling, PFC/DCQCN, GPU initiation or
collective completion. RoCE framing and flow-control mechanisms are described
in [Architecture](ARCHITECTURE.md#flow-control-and-congestion).

## Plain Ethernet

The plain-Ethernet surrogate is an uncongested approximation with
`wire_efficiency=1.0` and store-and-forward service. It has no measured
hardware anchor in this repository. Packet simulation executes loss, NACKs
and LLR recovery; the analytical estimate omits those stateful dynamics.
Use [the surrogate's Ethernet stage](SURROGATE.md#plain-ethernet-scale-out)
and the [Ethernet configurations](../examples/gpu-cluster/README.md#runnable-configurations)
for the corresponding interfaces.

```bash
./ns3 run "gpu-cluster-sim --protocolConfig=configs/protocol_configs/p2p-eth.cfg --numNodes=2 --gpusPerNode=2 --dataSize=65536" --no-build
```

## Full-mesh AllReduce/AllGather

The [sweep](../examples/gpu-cluster/calibration/fullmesh_ns3_sweep.py) runs
N in {4,8,16}, AllReduce/AllGather and 1–256 MiB on dedicated peer bundles.
The recorded set contains 54 points; 30 SIMPLE-regime points (`D/N >= 2 MiB`)
fit one schedule-bandwidth parameter. The fit uses 18 lanes at 200 Gb/s each,
400 ns link latency and 15 us SIMPLE startup.

| Constant | Value | Anchor |
|----------|-------|--------|
| `fullmesh_bw` | 449890 B/µs | ns-3 sweep least-squares fit |
| `eta_fullmesh` | 0.9998 | `fullmesh_bw / (18 × 25000)` = 99.98% of the dedicated-bundle physics |
| MAPE | 0.10% | 30 SIMPLE-regime fit points |

The raw sweep and fit are
[`fullmesh_sweep.csv`](../configs/calibration/fullmesh_sweep.csv) and
[`fullmesh_calib.json`](../configs/calibration/fullmesh_calib.json).
The fit straddles ns-3; its recorded worst deviation is about 0.31%. LL/LL128
sizes outside the fit range have different startup and wire efficiencies.
AllReduce uses two phases and AllGather one, giving
`T_AR ≈ 2*T_AG - startup` under the matched conditions.

```bash
python examples/gpu-cluster/calibration/fullmesh_ns3_sweep.py
python -m pytest test/parity/test_surrogate_vs_ns3_fullmesh.py -q
```

The parity band is a regression tolerance, separate from the recorded fit error.
No physical full-mesh hardware timing is supplied by this fit.

## Tree AllReduce

The [tree sweep](../examples/gpu-cluster/calibration/tree_ns3_sweep.py) uses
18 separate GPU-to-switch lanes at 170 Gb/s, 400 ns links, 131072-byte spray
chunks, startup 15/25/46 us and unconstrained credits (`vcCredits=104857600`).
The aggregate trunk is 382500 B/us. Its 36 points cover N in {4,8,16,32}
and 1–256 MiB. The model fits bandwidth and fixed switch service jointly;
the structural tree-load factor is defined in the
[schedule equations](SURROGATE.md#mechanism-equations).

| Fitted quantity | Recorded value |
|---|---:|
| Tree bandwidth used by the preset | 308300 B/us, rounded from the fit |
| Fixed switch service used by the preset | 1.06 us, rounded from the fit |
| All-point MAPE | 1.88% |
| SIMPLE-regime MAPE | 2.00% |
| Per-N MAPE, N=4/8/16/32 | 2.39 / 1.28 / 1.63 / 2.25% |

Exact fitted values are in [`tree_calib.json`](../configs/calibration/tree_calib.json);
observations are in [`tree_sweep.csv`](../configs/calibration/tree_sweep.csv).
At the recorded N=8/256-MiB point, 64 credits gives 3367.8 us versus 2699.4 us
with unconstrained credits. This difference belongs to the experiment's credit
convention. A single aggregated link also differs from separate spray-routed
lanes; use the topology that the fit records.

```bash
python examples/gpu-cluster/calibration/tree_ns3_sweep.py
# Refit the recorded CSV without packet simulations:
python examples/gpu-cluster/calibration/tree_ns3_sweep.py --refit
```

This is a fit to the current full-volume tree schedule in ns-3, not an H200
tree hardware calibration. Refit after changes to that schedule, cut-through
service, credits or lane layout.

## Loss recovery under packet loss

The measured reference is [SRNIC, NSDI 2023, Figure 11](https://www.cse.ust.hk/~kaichen/papers/srnic-nsdi23.pdf):
ConnectX-6 go-back-N and the SRNIC selective-repeat prototype under random
packet loss. Digitized data and provenance are in
[`srnic_fig11_cx6_reference.csv`](../examples/gpu-cluster/srnic_fig11_cx6_reference.csv).

| ns-3 arm | cfg | measured analogue |
|---|---|---|
| `llrMode=gobackn` | `configs/protocol_configs/p2p-roce-lossy.cfg` | ConnectX-6 |
| `llrMode=sack` | `configs/protocol_configs/p2p-roce-lossy-sack.cfg` | SRNIC |

The [sweep](../examples/gpu-cluster/eth_gbn_loss_sweep.py) uses a 100G RoCE
`tor` fabric, two GPUs per node, 4096-byte chunks, a 16-MiB transfer, a 500-us
retry timer and three seeds. SACK uses `soTxWindow=16`; strict GBN uses
`soGbnStrict=1` and `soTxWindow=64`. Each curve is normalized by its own
zero-loss goodput; absolute plateaus differ from the reference hardware.

| loss rate | ns-3 GBN (strict) | CX-6 measured | ns-3 SACK | SRNIC measured |
|---|---|---|---|---|
| ≤1e-4 | 0.976–0.995 | 1.000 | 1.000 | 1.000 |
| 1e-3 | 0.919 | 0.933 | 0.979 | 0.990 |
| 2e-3 | 0.861 | 0.889 | 0.977 | 0.979 |
| 5e-3 | 0.725 | 0.744 | 0.968 | 0.907 |
| 1e-2 | 0.580 | 0.467 | **0.814** | **0.773** |
| 2e-2 | 0.383 | 0.278 | 0.590 | 0.619 |

Recorded SACK goodput is within about six percentage points of its reference;
strict GBN is within about three points up to 0.5% loss and remains below SACK.
At 1–2% loss, strict GBN is about ten points optimistic. The model's timeout
backstop does not reproduce every long hardware RTO stall. Keep the different
per-arm windows and normalization when reproducing this table.

```bash
python examples/gpu-cluster/eth_gbn_loss_sweep.py
python -m pytest test/parity/test_so_gbn_strict.py -q
```

A separate collective-level comparison with the
[Crusoe cluster report](https://saturncloud.io/blog/crusoe-nccl-cluster-validation/)
has different topology, scale and barrier behavior. Its figures remain
qualitative context; they are not a measured calibration for this loss model.

## NCCL protocol shapes

*Demystifying NCCL* (arXiv:2507.04786), Figure 6, supplies intra-node Ring/Tree
AllReduce timings for four GH200s on CSCS Alps, NCCL 2.19.1, forced protocols,
sizes 2^14–2^32 B and medians of 20 runs. The
[digitized reference](../examples/gpu-cluster/demystify_nccl_fig6_reference.csv)
records extraction provenance. Inter-node Slingshot/host-proxy results have a
different network and are outside this mapped comparison.

| arm | ns-3 CLI | physics |
|---|---|---|
| ring | `--topology=ring --numGpus=4 --numLanes=18 --bandwidth=200` | NCCL multi-channel rings aggregate all 3 pair-links → 450 GB/s per-GPU egress (same modeling decision as the H200 ring preset) |
| tree | `--topology=fullmesh --numGpus=4 --numLanes=6 --bandwidth=200` | intra-node tree/chain edges are single GPU pairs → 150 GB/s per edge |

The [sweep](../examples/gpu-cluster/demystify_nccl_sweep.py) fits six startup
offsets at 2^14 B, then keeps bandwidth and topology fixed for 2^16–2^32 B.
Recorded per-curve MAPE is ring LL/LL128/SIMPLE = 25.1/21.1/18.0%, and tree
LL/LL128/SIMPLE = 5.8/8.1/16.3%. Ring is optimistic through the transition
range; large-size tree ratios are closer to the measurements. The 2^32-B
runtime ratios isolate protocol shape:

| ratio | measured | ns-3 | dev |
|---|---|---|---|
| tree LL/Simple | 2.005 | 1.998 | −0.3% |
| tree LL128/Simple | 1.073 | 1.066 | −0.7% |
| ring LL/Simple | 2.363 | 1.872 | −21% |
| ring LL128/Simple | 1.089 | 0.996 | −8.5% |
| tree/ring (Simple) | 1.435 | 1.787 | +24.5% |

These residuals include kernel/channel scheduling and hardware efficiency that
the model does not explicitly execute. Use the mapped topology and protocol
conditions rather than treating the ratios as a global accuracy score.

```bash
python examples/gpu-cluster/demystify_nccl_sweep.py
python examples/gpu-cluster/plot_measured_anchors.py
```

## PFC and scale-out cross-checks

The ns3-rdma comparison uses 40-Gb/s links, 1-us link latency, 50 MB per
sender, 1000-byte chunks and `soTxWindow=64`. A shared-leaf `tor` with one GPU
per node matches the reference star; `host` and `leafspine` add forwarding
depth. External ns3-rdma patches and trace fixtures are not shipped here.
The commands below reproduce the ProtoBridge side of the recorded comparison.

### Two-sender PFC comparison

| Scenario | FCT | PAUSEs | RESUMEs | Drops |
|---|---|---|---|---|
| ns3-rdma, static thr | 20.29 ms | 27,035 | 2,254 | 0 |
| ns3-rdma, dynamic thr (α=16) | 19.51 ms | 24,936 | 2,078 | 0 |
| ns3-rdma, PFC off (control) | 20.29 ms | 0 | 0 | 0 |
| ns3-rdma, DCQCN on (control) | ~20.3 ms | 0 | 0 | 0 |
| PB mode 1 (explicit RESUME), tor | 21.90 ms | 1,584 | 14,253 | 0 |
| PB mode 1 (explicit RESUME), host | 23.60 ms | 1,548 | 13,932 | 0 |
| PB mode 3 (quanta 5 µs), tor | 22.35 ms | 13,932 | 13,928 | 0 |
| PB mode 3 (quanta 5 µs), host | 24.38 ms | 13,932 | 13,932 | 0 |
| PB, PFC off (control), tor/host | 21.90 ms | — | — | 0 |
| PB mode 1, 9000-B chunks, tor | 21.15 ms | 2 | 18 | 0 |
| PB mode 1, 9000-B chunks, host | 21.15 ms | 182 | 1,638 | 0 |
| PB mode 3, 9000-B chunks, tor/host | 21.15 ms | 16,871 | 18 | 0 |
| PB, PFC off, 9000-B chunks, tor/host | 21.15 ms | — | — | 0 |

All 1000-byte ProtoBridge rows use the bounded window. The 9000-byte rows have
the same FCT with or without that window under these conditions. The stacks
use different pause criteria: ProtoBridge uses output/destination occupancy;
ns3-rdma uses ingress priority-group occupancy. Compare FCT/recovery under
matched settings; global pause/resume counts are not equivalent.

### Incast scaling

FCT in ms, 50 MB per flow:

| Scenario | 2:1 | 4:1 | 8:1 | Drops |
|---|---|---|---|---|
| ns3-rdma, static thr | 20.29 | 40.58 | 81.17 | 0 |
| ns3-rdma, dynamic thr (α=16) | 19.51 | 39.79 | 80.37 | 0 |
| ns3-rdma, PFC off (control) | 20.29 | 40.58 | 81.17 | 0 |
| PB tor, PFC off | 21.90 | 43.79 | 87.58 | 0 |
| PB tor, mode 1 (static) | 21.90 | 43.79 | 87.58 | 0 |
| PB tor, mode 2 (dynamic) | 21.97 | 43.80 | 87.59 | 0 |
| PB tor, mode 3 (quanta) | 22.35 | 44.31 | 87.88 | 0 |
| PB host, PFC off | 21.90 | 43.79 | 87.58 | 0 |
| PB host, mode 1 | 23.60 | 45.60 | 89.40 | 0 |
| PB leafspine, PFC off | 21.90 | 43.80 | 87.58 | 0 |
| PB leafspine, mode 1 | 23.85 | 45.74 | 89.45 | 0 |
| PB leafspine, mode 3 | 23.85 | 46.48 | 90.05 | 0 |

```bash
./ns3 run "gpu-cluster-sim --topology=switched --collective=incast --numNodes=3 --gpusPerNode=1 --interNodeTopology=tor --interNodeBandwidth=40 --interNodeLatency=1000 --dataSize=50000000 --bulkChunkSize=1000 --soTxWindow=64 --switchPfcMode=3 --pfcPauseThreshold=20 --pfcPauseTime=5 --pfcResumeOffset=8" --no-build
```

Sweep node counts 3/5/9, PFC modes 0–3 and the three topologies for the scaling
table. The [data-size/injection study](../examples/gpu-cluster/datasize_injection_sweeps/README.md)
extends this workload. Report drops and completion along with latency when
changing headroom or thresholds.

## Shared contention regression

The following recorded native durations are in ns: `RngRun=1`, 16-MiB
allreduce, 1-MiB background packets starting at 5 us. Set all contention
weights to 1.0 to remove the additional WFQ penalty while retaining the same
traffic and link competition. The mechanism is defined in
[Architecture](ARCHITECTURE.md#shared-contention-and-workload-schedules).

| regime | bg flow | default weights | weights=1.0 | baseline |
|--------|---------|-----------------|-------------|----------|
| 2-node RoCE hierarchical | rank 0→4 (cross-node) | 2776201 | 2776201 | 1248928 |
| 2-node RoCE hierarchical | rank 0→1 (intra-node) | 1330831 | 1315771 | 1248928 |
| single-node Su ring | rank 0→2 | 450982 | 405462 | 319658 |

The cross-node background case is dominated by link sharing; its two weighted
runs are identical. The local background cases expose the additional weighted
service effect. The source [regression](../test/parity/test_contention_interference.py)
specifies each command. These are simulator regressions, without an independent
hardware calibration for the contention service term.

## Reporting a new validation result

Record the Git commit, exact command and resolved profile, size/rank/iteration
counts, algorithm, topology/lane layout, credit/window settings, error model,
seed and completion condition. Identify which parameters were fitted and keep
fitting points separate from the points used to report error. Preserve the
reference's units and operation layer. The
[example catalog](../examples/gpu-cluster/README.md) locates each run/fit/plot
script and its data; [CONTRIBUTING.md](../CONTRIBUTING.md) gives the test gates.
