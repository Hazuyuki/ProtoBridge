# ProtoBridge example catalog

Run commands from the repository root. The main command-line simulator lives
at [`scratch/gpu-cluster-sim.cc`](../../scratch/gpu-cluster-sim.cc); the examples
below use that application or show how to call the module from C++.

```bash
./ns3 configure --enable-examples --enable-tests -d debug
./ns3 build gpu-cluster-sim gpu-cluster-example ring-topology-example \
  hybrid-cluster-example protocol-profile-demo custom-network-topology custom-pcie-topology \
  pcie-exchange
```

The C++ examples require `--enable-examples`. Several experiment scripts call
the debug simulator directly, so use the debug build above for those scripts.
Full sweeps run many simulations and regenerate their recorded CSV/JSON or
figures; the single-configuration examples are the quickest starting point.

## C++ API examples

These examples live in [`src/gpu-cluster/examples/`](../../src/gpu-cluster/examples/)
and are registered with the module build.

To write a new topology, follow the
[topology development guide](../../doc/TOPOLOGY_GUIDE.md), starting with the
custom network and PCIe examples below.

| Executable | Purpose |
|---|---|
| `gpu-cluster-example` | Build endpoints and exchange packets on point-to-point links. |
| `ring-topology-example` | Build a ring with an optional link-degradation model. |
| `hybrid-cluster-example` | Connect GPU fabrics through Ethernet gateways. |
| `protocol-profile-demo` | Load a `.profile` and inspect the protocol/FEC/credit bundle; no traffic is simulated. |
| `custom-network-topology` | Wire a four-endpoint, two-switch RoCE graph; install routes and run concurrent Writes, optionally with PCIe TLP execution. |
| `custom-pcie-topology` | Execute PCIe reads and writes across two switches with configurable generation and link widths. |
| `pcie-exchange` | Run cyclic peer transfers or ordered striped writes on a mesh of PCIe switches. |

```bash
./ns3 run "gpu-cluster-example --numGpus=2 --numPackets=4" --no-build
./ns3 run "ring-topology-example --numGpus=4" --no-build
./ns3 run "hybrid-cluster-example --gpusPerNode=2" --no-build
./ns3 run "protocol-profile-demo --profile=configs/protocol_profiles/h200-ll128.profile" --no-build
./ns3 run "custom-network-topology --pcieModel=tlp" --no-build
./ns3 run "custom-pcie-topology --bytes=4096" --no-build
./ns3 run "pcie-exchange --switches=4 --ranksPerSwitch=8 --accessLanes=8 --trunkLanes=16 --bytes=4096" --no-build
```

## Runnable configurations

The 19 files in [`configs/protocol_configs/`](../../configs/protocol_configs/)
are inputs to `gpu-cluster-sim`, not separate programs.

| Configuration | Scenario |
|---|---|
| `h200-ring-allreduce.cfg` | Calibrated H200 ring allreduce. |
| `h200-tree-allreduce.cfg` | H200 tree allreduce. |
| `h200-nvls-allgather.cfg` | H200 NVLS allgather. |
| `h200-request-response.cfg` | Request/response transfer stencil. |
| `p2p-single.cfg` | One scale-up point-to-point transfer. |
| `p2p-roce.cfg` | Scale-out RoCE point-to-point transfer. |
| `p2p-roce-lossy.cfg` | RoCE with loss and go-back-N recovery. |
| `p2p-roce-lossy-sack.cfg` | RoCE with loss and selective recovery. |
| `p2p-eth.cfg` | Plain Ethernet point-to-point transfer. |
| `p2p-eth-incast.cfg` | Plain Ethernet incast. |
| `eth-hierarchical.cfg` | Hierarchical collective over Ethernet scale-out. |
| `rdma-host-p2p.cfg` | CPU initiation, host-memory payload. |
| `rdma-staged-p2p.cfg` | CPU initiation, GPU payload through host staging. |
| `rdma-gpudirect-p2p.cfg` | CPU initiation, direct GPU-memory payload. |
| `ibgda-p2p.cfg` | GPU initiation with GPUDirect payload. |
| `rdma-read.cfg` | Addressed RDMA Read/Get. |
| `rdma-send.cfg` | Send/Recv with posted receives. |
| `rdma-atomic.cfg` | 64-bit RDMA atomic. |
| `rdma-put-signal.cfg` | Payload followed by a signal update. |

Single-node example:

```bash
./ns3 run "gpu-cluster-sim --protocolConfig=configs/protocol_configs/h200-ring-allreduce.cfg --numGpus=8 --dataSize=1048576" --no-build
```

Detailed multi-node RDMA example, with optional PCIe TLP execution:

```bash
./ns3 run "gpu-cluster-sim --protocolConfig=configs/protocol_configs/rdma-read.cfg --numNodes=2 --gpusPerNode=2 --dataSize=9000 --pcieModel=tlp --pcieTraceFile=/tmp/pcie.csv" --no-build
```

The three reusable profiles are `h200-ll128.profile`, `rdma-common.profile`
and `ibgda-roce.profile`. See [Configuration](../../doc/CONFIG_GUIDE.md) for
precedence and authoring, [RDMA](../../doc/RDMA.md) for operations and memory
paths, and [PCIe](../../doc/PCIE.md) for TLP settings. RDMA/IBGDA example costs
are illustrative; the calibration guide records which other inputs are fitted.

## Schedule validation

To check the predictor without building ns-3, replay the saved packet
timings. A full replay covers the five validation suites. Use `--suite`
for a single sweep or `--csv` for a new file of per-case results.

```bash
python3 examples/gpu-cluster/replay_surrogate.py --suite rdma-ring
python3 examples/gpu-cluster/replay_surrogate.py --csv /tmp/pb-replay.csv
```

The replay checks a digest of the ordered inputs, protocol files and
packet times. Rerun the packet tools below for new scenarios or changes
to the simulator. The [calibration guide](../../doc/CALIBRATION.md#schedule-model-against-ns-3)
explains how to make a new reference with `--capture`.

The validation scripts use the Python standard library and discover
**release** binaries. For other builds, specify the executable paths
with `--sim`, `--chain` and `--mesh` as applicable. Use separate output
directories. The one-sample runs below are smoke tests.

```bash
./ns3 configure --enable-examples --enable-tests -d release
./ns3 build gpu-cluster-sim custom-pcie-topology pcie-exchange pcie-collective
python3 examples/gpu-cluster/validate_surrogate.py --samples 1 --output-dir /tmp/pb-schedules
python3 examples/gpu-cluster/validate_surrogate.py --suite pcie-collective \
  --samples 1 --output-dir /tmp/pb-pcie-groups
python3 examples/gpu-cluster/validate_surrogate.py --suite pcie-hierarchy \
  --samples 1 --output-dir /tmp/pb-pcie-phases
python3 examples/gpu-cluster/validate_surrogate.py --suite rdma-ring \
  --samples 1 --output-dir /tmp/pb-rdma-ring
python3 examples/gpu-cluster/calibrate_striped_pcie.py --output-dir /tmp/pb-striped
```

The standard suite pairs each estimate with one packet run. For the same
sample count and seed, `pcie-collective` runs the GPU and PCIe phases in a
single simulation and `pcie-hierarchy` sums separate packet runs at explicit
barriers. The striped test builds a curve from the ordered-write example
and checks other sizes for that layout.

The standard suite also supports disjoint draws. For example, pass
`--seed 3 --samples 8 --exclude-seeds 1 2` to avoid exact inputs generated
by seeds 1 and 2 with eight samples on the same script revision. A repeated
domain and flag set is redrawn in its original workload and size interval
before simulation. Other inputs stay unchanged. The summary records the
excluded seeds and redraw count. Very small intervals can run out of
distinct sizes. In that case reduce the sample count or exclude fewer seeds.

For a separate set of PCIe chain forwarding delays, pass e.g.
`--chain-delays-ns 15 40 100 170`. This replaces `10 20 85 230` ns,
preserving the sample count, byte intervals, widths and other domains.
The seed exclusions use the same four delays as the current run. To
compare against a saved matrix that used other options or exclusions,
also compare the actual flag sets in the two `points.csv` files.

Use `--suite fixed` for fixed local and inter-host links. Use
`--suite fixed-collective` for GPU and PCIe transfers and `fixed-pcie`
for the same schedules split at barriers. The following command selects
three sizes around 8 MiB. Omit `--sizes` to sweep 1 KiB through 32 MiB.

```bash
python3 examples/gpu-cluster/validate_surrogate.py --suite fixed-collective \
  --sizes 7340032 8388608 9437184 --timeout 3600 --output-dir /tmp/pb-fixed-groups
```

`--suite rdma-ring` covers five network layouts, ordinary and rotated rings,
two PCIe models and three RDMA data paths. Each sample adds 60 packet runs
in a common shard-size interval. The ordinary ring includes AllReduce,
ReduceScatter and AllGather. Rotated rings run AllReduce.

`--suite pcie-pressure` concentrates aligned reads on narrow access links.
`--suite staging-pressure` varies the PCIe queue depth and posted credits
for each of `--samples` staged RDMA workloads. Each workload gives five
packet runs. The queue depths are 32, 64 and 128 packets at 32 header
credits. The other two runs use 16 and 64 header credits at depth 64.
All runs have enough posted data credits for one 256-byte payload per
header credit.

Every validation suite writes `points.csv` and `summary.json`. A failure
to complete or a failed accuracy check returns a nonzero exit code. Set
`--jobs 1` when comparing wall times. `median_pair_speedup` is the median
of the ns-3 wall time divided by prediction time on each input. It includes
starting the simulator process. See the
[validation conditions](../../doc/CALIBRATION.md#schedule-model-against-ns-3)
for full commands and the interpretation of results.

## Reference comparisons

For Python sweeps and figures, install the calibration and plotting dependencies:

```bash
python -m pip install -r surrogate/requirements.txt matplotlib
```

| Script | Reference and output |
|---|---|
| [`surrogate_ns3_consistency.py`](surrogate_ns3_consistency.py) | Compare ring/tree/fullmesh/NVLS surrogate predictions with packet simulation; writes CSV/JSON. |
| [`roce_p2p_ns3_sweep.py`](roce_p2p_ns3_sweep.py) | Compare RoCE P2P latency against a third-party perftest curve. |
| [`roce_p2p_bw_sweep.py`](roce_p2p_bw_sweep.py) | Sweep the per-QP bandwidth ceiling against the perftest bandwidth curve. |
| [`eth_gbn_loss_sweep.py`](eth_gbn_loss_sweep.py) | Compare go-back-N and selective recovery with the SRNIC loss-recovery reference. |
| [`demystify_nccl_sweep.py`](demystify_nccl_sweep.py) | Compare NCCL protocol shapes with digitized Ring/Tree measurements. |
| [`plot_measured_anchors.py`](plot_measured_anchors.py) | Plot the recorded SRNIC, NCCL and perftest comparisons. |

Measured-reference CSVs, recorded JSON/CSV results and comparison figures stay
beside their scripts. Their assumptions and fit limits are in
[Calibration and validation](../../doc/CALIBRATION.md).

## Parameter-sweep studies

| Directory | What to run and inspect |
|---|---|
| [`collective_topology_dcqcn/`](collective_topology_dcqcn/README.md) | Collective/topology, NCCL-ring, DCQCN-parameter and lossy-RoCE sweeps; plotting scripts reproduce each comparison. |
| [`random_traffic_dcqcn/`](random_traffic_dcqcn/README.md) | Random-traffic injection rate and congestion-control throughput. |
| [`credit_bdp_sweep/`](credit_bdp_sweep/README.md) | Credit-window versus BDP, traffic patterns and completion latency. |
| [`datasize_injection_sweeps/`](datasize_injection_sweeps/README.md) | Data size, injection rate, message size, node count and chunk size on the matched scale-out fabric. |

The per-study README lists its run and plotting scripts. Some stored results
predate model changes; use their recorded parameters and the calibration guide
when interpreting them. The other directories under repository `examples/`
contain bundled ns-3 examples.

## Calibration scripts

Executable fitting scripts live in [`calibration/`](calibration/). Their
parameter JSON and sweep CSV data remain in
[`configs/calibration/`](../../configs/calibration/).

| Script | Action |
|---|---|
| [`fullmesh_ns3_sweep.py`](calibration/fullmesh_ns3_sweep.py) | Run the full-mesh sweep and fit schedule bandwidth. |
| [`tree_ns3_sweep.py`](calibration/tree_ns3_sweep.py) | Run the tree sweep and fit bandwidth/pipeline cost; `--refit` uses the cached CSV. |
| [`roce_p2p_calib.py`](calibration/roce_p2p_calib.py) | Fit scalar RoCE parameters to the embedded perftest reference. |

```bash
python examples/gpu-cluster/calibration/tree_ns3_sweep.py --refit
```

This refits and writes `configs/calibration/tree_calib.json`. See
[Calibration](../../doc/CALIBRATION.md) before treating a fitted parameter as a
hardware measurement.
