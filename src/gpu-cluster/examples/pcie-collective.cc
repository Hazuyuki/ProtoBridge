/* SPDX-License-Identifier: GPL-2.0-only
 * Equal-shard, barrier-synchronized collectives across PCIe switch groups.
 * Run real GPU injectors in every group and keep the PCIe fabric alive
 * across all rounds and both reduction and distribution passes.
 */
#include "ns3/alltoall-injector.h"
#include "ns3/command-line.h"
#include "ns3/fabric-endpoint.h"
#include "ns3/fullmesh-allgather.h"
#include "ns3/fullmesh-reducescatter.h"
#include "ns3/gpu-cluster-helper.h"
#include "ns3/mccl-payload-builder.h"
#include "ns3/mccl-protocol-model.h"
#include "ns3/nvswitch.h"
#include "ns3/pcie-fabric.h"
#include "ns3/simulator.h"

#include <cstdint>
#include <functional>
#include <iostream>
#include <string>
#include <vector>

using namespace ns3;

int
main(int argc, char* argv[])
{
    uint32_t groups = 2, gpus = 4, rate = 225, latency = 135, lanes = 1, links = 1;
    uint32_t trunk = 16, switchNs = 20, startup = 3500;
    uint64_t bytes = 65536;
    std::string collective = "allreduce", topology = "fullmesh", direction = "read";
    PcieConfig config;
    CommandLine cmd(__FILE__);
    cmd.AddValue("numNodes", "Number of PCIe switch groups", groups);
    cmd.AddValue("gpusPerNode", "GPUs in each local fabric", gpus);
    cmd.AddValue("collective", "allreduce, allgather, reducescatter or alltoall", collective);
    cmd.AddValue("dataSize", "Bytes in the full input or output buffer per rank", bytes);
    cmd.AddValue("intraNodeTopology", "fullmesh or switched", topology);
    cmd.AddValue("startupDelay", "Launch delay per local phase in ns", startup);
    cmd.AddValue("bandwidth", "Local link rate in Gbps", rate);
    cmd.AddValue("latency", "Local link delay in ns", latency);
    cmd.AddValue("numLanes", "Parallel lanes per local full-mesh link", lanes);
    cmd.AddValue("linksPerGpu", "GPU links to the local switch", links);
    cmd.AddValue("pcieHierarchy", "read or write between groups", direction);
    cmd.AddValue("pcieGeneration", "Non-FLIT PCIe generation", config.generation);
    cmd.AddValue("pcieLanes", "Endpoint link width", config.lanes);
    cmd.AddValue("pcieTrunkLanes", "Inter-switch link width", trunk);
    cmd.AddValue("pcieSwitchLatencyNs", "Forwarding delay per PCIe switch in ns", switchNs);
    cmd.AddValue("pcieMps", "Maximum payload size", config.mps);
    cmd.AddValue("pcieMrrs", "Maximum read request size", config.mrrs);
    cmd.Parse(argc, argv);

    const uint64_t ranks = static_cast<uint64_t>(groups) * gpus;
    const bool reduce = collective == "allreduce";
    const bool dense = collective == "alltoall";
    NS_ABORT_MSG_IF(groups < 2 || gpus < 2 || ranks + groups >= UINT16_MAX,
                    "Use at least two groups of two or more GPUs and fewer than 65535 devices");
    NS_ABORT_MSG_IF(!bytes || bytes % ranks, "Use a positive multiple of the total rank count");
    NS_ABORT_MSG_IF(!reduce && !dense && collective != "allgather" && collective != "reducescatter",
                    "Unsupported collective");
    NS_ABORT_MSG_IF(direction != "read" && direction != "write", "Select read or write");
    NS_ABORT_MSG_IF(topology != "fullmesh" && topology != "switched", "Invalid local fabric");
    NS_ABORT_MSG_IF(!rate || !startup || !lanes || !links,
                    "Local capacity and launch must be positive");
    const uint64_t transfer = collective == "allgather" ? bytes / groups : bytes / ranks;
    NS_ABORT_MSG_IF(transfer > (64u << 20), "Use at most 64 MiB per PCIe peer transfer");

    config.switchLatency = NanoSeconds(switchNs);
    auto fabric = CreateObject<PcieFabric>();
    fabric->Configure(config);
    std::vector<uint16_t> bridges, devices;
    std::vector<std::vector<Ptr<FabricEndpoint>>> endpoints(groups);
    std::vector<Ptr<NvSwitch>> switches;
    for (uint32_t i = 0; i < groups; ++i)
    {
        const auto bridge = fabric->AddSwitch("switch" + std::to_string(i));
        for (const auto peer : bridges)
        {
            fabric->AddLink(bridge, peer, trunk);
        }
        bridges.push_back(bridge);
        GpuClusterTopologyHelper helper(gpus, 1);
        helper.SetLinkDataRate(std::to_string(rate) + "Gbps");
        helper.SetLinkDelay(std::to_string(latency) + "ns");
        helper.SetFabricType(FabricType::METAXLINK);
        if (topology == "fullmesh")
        {
            helper.SetNumLanes(lanes);
            helper.BuildFullMesh();
        }
        else
        {
            helper.SetLinksPerGpu(links);
            helper.SetSprayChunkSize(128 << 10);
            helper.BuildFullyConnected();
            auto node = helper.GetSwitchNodes().Get(0);
            for (uint32_t j = 0; j < node->GetNDevices(); ++j)
            {
                if (auto sw = DynamicCast<NvSwitch>(node->GetDevice(j)))
                {
                    sw->SetVoqDepth(10000);
                    sw->SetArbitrationInterval(100);
                    sw->SetCutThroughDelay(200);
                    switches.push_back(sw);
                }
            }
        }
        const auto apps = helper.GetEndpoints();
        for (uint32_t k = 0; k < gpus; ++k)
        {
            auto ep = DynamicCast<FabricEndpoint>(apps.Get(k));
            ep->SetNumVirtualChannels(1);
            ep->SetVcCredits(0, 104857600);
            ep->SetBypassReorderBuffer(true);
            ep->SetProtocolModel(CreateObject<McclProtocolModel>());
            ep->SetProtocolPayloadBuilder(CreateObject<McclPayloadBuilder>());
            ep->SetBulkChunkSize(8 << 20);
            endpoints[i].push_back(ep);

            const auto device = fabric->AddEndpoint("gpu" + std::to_string(devices.size()));
            fabric->AddLink(device, bridge);
            devices.push_back(device);
        }
    }

    // A local phase ends when the last group completes. Every inter-group
    // round ends when every source has received its transaction callback.
    const uint32_t peers = dense ? gpus : 1;
    const uint32_t pass = (groups - 1) * peers;
    const uint32_t rounds = pass * (reduce ? 2 : 1);
    uint32_t round = 0, remaining = 0;
    uint64_t completedNs = 0, pcieStartNs = 0, pcieNs = 0;
    std::vector<Ptr<CollectiveInjector>> injectors;
    std::function<void()> issue;
    auto local = [&](bool gather) {
        remaining = groups;
        for (const auto& group : endpoints)
        {
            Ptr<CollectiveInjector> op;
            if (gather || collective == "allgather")
            {
                op = CreateObject<FullMeshAllGather>();
            }
            else if (dense)
            {
                // Match gpu-cluster-sim on full-mesh and switched fabrics.
                auto exchange = CreateObject<AlltoAllInjector>();
                exchange->SetConcurrentMode(true);
                op = exchange;
            }
            else
            {
                op = CreateObject<FullMeshReduceScatter>();
            }
            op->Initialize(gpus, reduce ? bytes : bytes / groups, group);
            op->SetStartupDelay(NanoSeconds(startup));
            op->SetCompletionCallback([&, gather](uint64_t) {
                if (--remaining == 0)
                {
                    if (gather)
                    {
                        completedNs = Simulator::Now().GetNanoSeconds();
                    }
                    else
                    {
                        pcieStartNs = Simulator::Now().GetNanoSeconds();
                        Simulator::ScheduleNow(issue);
                    }
                }
            });
            injectors.push_back(op);
            op->Start();
        }
    };
    auto done = [&]() {
        if (--remaining != 0)
        {
            return;
        }
        if (++round < rounds)
        {
            Simulator::ScheduleNow(issue);
            return;
        }
        const auto now = Simulator::Now().GetNanoSeconds();
        pcieNs = now - pcieStartNs;
        if (reduce)
        {
            Simulator::ScheduleNow([&]() { local(true); });
        }
        else
        {
            completedNs = now;
        }
    };
    issue = [&]() {
        remaining = ranks;
        const uint32_t offset = 1 + (round % pass) / peers;
        for (uint32_t src = 0; src < ranks; ++src)
        {
            const uint32_t group = (src / gpus + offset) % groups;
            const uint32_t dst = group * gpus + (src + round % peers) % gpus;
            if (direction == "read")
            {
                fabric->Read(devices[src], devices[dst], transfer, done);
            }
            else
            {
                fabric->Write(devices[src], devices[dst], transfer, done);
            }
        }
    };
    local(false);
    Simulator::Run();
    uint64_t packets = 0, drops = 0, voqDrops = 0;
    for (const auto& group : endpoints)
    {
        for (const auto& ep : group)
        {
            packets += ep->GetTxPackets();
        }
    }
    for (const auto& sw : switches)
    {
        drops += sw->GetDroppedPackets();
        voqDrops += sw->GetVoqDrops();
    }
    const auto& stats = fabric->GetStats();
    const bool ok = completedNs && round == rounds && !remaining && !fabric->HasPending();
    std::cout << "status=" << (ok ? "complete" : "incomplete") << "\nsimTimeNs=" << completedNs
              << "\nlocalNs=" << (ok ? completedNs - pcieNs : 0) << "\npcieNs=" << pcieNs
              << "\nswitchDroppedPackets=" << drops << "\nswitchVoqDrops=" << voqDrops
              << "\nendpointTxPackets=" << packets << "\nrounds=" << round
              << "\nreadRequests=" << stats.readRequests << "\nwriteTlps=" << stats.writeTlps
              << "\ncompletionTlps=" << stats.completionTlps << "\ntlpHops=" << stats.tlpHops
              << '\n';
    for (const auto& op : injectors)
    {
        op->Dispose();
    }
    fabric->Dispose();
    Simulator::Destroy();
    return ok ? 0 : 1;
}
