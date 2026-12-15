/* SPDX-License-Identifier: GPL-2.0-only
 * Barrier-synchronized GPU peer transfers through a mesh of PCIe switches.
 * Each group owns one switch. Each switch pair shares one full-duplex link.
 */
#include "ns3/command-line.h"
#include "ns3/pcie-fabric.h"
#include "ns3/simulator.h"

#include <algorithm>
#include <cstdint>
#include <functional>
#include <iostream>
#include <string>
#include <vector>

using namespace ns3;

int
main(int argc, char* argv[])
{
    uint32_t switches = 2, ranksPerSwitch = 4, bytes = 4096;
    uint32_t trunkLanes = 16, switchNs = 20;
    uint32_t stripeBytes = 512, roundBytes = 512 * 1024;
    std::string operation = "write", pattern = "alltoall";
    PcieConfig config;
    CommandLine cmd(__FILE__);
    cmd.AddValue("switches", "PCIe switch count", switches);
    cmd.AddValue("ranksPerSwitch", "GPU endpoints attached to each switch", ranksPerSwitch);
    cmd.AddValue("bytes", "Payload per ordered GPU pair", bytes);
    cmd.AddValue("operation", "read or write", operation);
    cmd.AddValue("pattern", "alltoall, aligned (matching ordinal), or striped writes", pattern);
    cmd.AddValue("stripeBytes",
                 "Bytes posted to a peer before moving to the next peer",
                 stripeBytes);
    cmd.AddValue("roundBytes", "Maximum bytes per peer between notification barriers", roundBytes);
    cmd.AddValue("generation", "PCIe generation", config.generation);
    cmd.AddValue("accessLanes", "Width of an endpoint-to-switch link", config.lanes);
    cmd.AddValue("trunkLanes", "Width of a switch-to-switch link", trunkLanes);
    cmd.AddValue("switchNs", "Forwarding delay per switch in ns", switchNs);
    cmd.AddValue("mps", "Maximum payload size", config.mps);
    cmd.AddValue("mrrs", "Maximum read request size", config.mrrs);
    cmd.Parse(argc, argv);

    const uint64_t ranks = static_cast<uint64_t>(switches) * ranksPerSwitch;
    NS_ABORT_MSG_IF(!switches || !ranksPerSwitch || ranks < 2 || ranks + switches >= UINT16_MAX,
                    "Use at least two endpoints and fewer than 65535 devices");
    NS_ABORT_MSG_IF(!bytes || bytes > (64u << 20), "Use 1..64 MiB per peer");
    NS_ABORT_MSG_IF(operation != "read" && operation != "write", "Select read or write");
    const bool striped = pattern == "striped";
    NS_ABORT_MSG_IF(!striped && pattern != "alltoall" && (pattern != "aligned" || switches == 1),
                    "Select alltoall, striped, or aligned with at least two switches");
    NS_ABORT_MSG_IF(striped && (operation != "write" || !stripeBytes || 4096 % stripeBytes ||
                                !roundBytes || roundBytes % stripeBytes),
                    "Striped writes need stripes dividing a page and whole stripes per round");

    config.switchLatency = NanoSeconds(switchNs);
    auto fabric = CreateObject<PcieFabric>();
    fabric->Configure(config);
    std::vector<uint16_t> bridges, devices;
    for (uint32_t group = 0; group < switches; ++group)
    {
        const auto bridge = fabric->AddSwitch("switch" + std::to_string(group));
        for (const auto other : bridges)
        {
            fabric->AddLink(bridge, other, trunkLanes);
        }
        bridges.push_back(bridge);
        for (uint32_t i = 0; i < ranksPerSwitch; ++i)
        {
            const auto endpoint = fabric->AddEndpoint("gpu" + std::to_string(devices.size()));
            devices.push_back(endpoint);
            fabric->AddLink(endpoint, bridge);
        }
    }

    // Rotate target groups, then ordinals. A multi-switch run exchanges
    // only remote pairs. In a single-switch run all other GPUs participate.
    const uint32_t peers = pattern == "aligned" ? 1 : ranksPerSwitch;
    const uint32_t partners = switches == 1 ? ranksPerSwitch - 1 : (switches - 1) * peers;
    const uint32_t rounds = striped ? 1 + (bytes - 1) / roundBytes : partners;
    uint32_t round = 0;
    uint64_t outstanding = 0, completedNs = 0;
    std::function<void()> issue;
    const auto done = [&] {
        if (--outstanding == 0)
        {
            if (++round == rounds)
            {
                completedNs = Simulator::Now().GetNanoSeconds();
            }
            else
            {
                Simulator::ScheduleNow(issue);
            }
        }
    };
    issue = [&] {
        if (striped)
        {
            // Each source iterates over peers in rank order for every stripe.
            // A one-byte posted notification per peer uses the same queues.
            // Issue the next batch only after all payloads and flags arrive.
            const auto span = std::min(roundBytes, bytes - round * roundBytes);
            outstanding = ranks * partners * (2 + (span - 1) / stripeBytes);
            for (uint32_t src = 0; src < ranks; ++src)
            {
                std::vector<uint16_t> targets;
                for (uint32_t dst = 0; dst < ranks; ++dst)
                {
                    if (switches == 1 ? src != dst : src / ranksPerSwitch != dst / ranksPerSwitch)
                    {
                        targets.push_back(devices[dst]);
                    }
                }
                for (uint32_t i = 0; i < span; i += stripeBytes)
                {
                    for (const auto target : targets)
                    {
                        fabric->Write(devices[src],
                                      target,
                                      std::min(stripeBytes, span - i),
                                      done,
                                      PcieTraffic::PAYLOAD,
                                      i);
                    }
                }
                for (const auto target : targets)
                {
                    fabric->Write(devices[src], target, 1, done, PcieTraffic::DOORBELL, src);
                }
            }
            return;
        }
        outstanding = ranks;
        for (uint32_t src = 0; src < ranks; ++src)
        {
            const uint32_t group = (src / ranksPerSwitch + 1 + round / peers) % switches;
            const uint32_t rotation = switches == 1 ? round + 1 : round % peers;
            const uint32_t dst = group * ranksPerSwitch + (src + rotation) % ranksPerSwitch;
            if (operation == "read")
            {
                fabric->Read(devices[src], devices[dst], bytes, done);
            }
            else
            {
                fabric->Write(devices[src], devices[dst], bytes, done);
            }
        }
    };
    issue();
    Simulator::Run();
    const auto& stats = fabric->GetStats();
    const bool ok = round == rounds && !fabric->HasPending();
    std::cout << "status=" << (ok ? "complete" : "incomplete") << "\ncompletedNs=" << completedNs
              << "\nrounds=" << round << "\nreadRequests=" << stats.readRequests
              << "\nwriteTlps=" << stats.writeTlps << "\ncompletionTlps=" << stats.completionTlps
              << "\ntlpHops=" << stats.tlpHops << "\nlinkAcks=" << stats.linkAcks
              << "\nflowUpdates=" << stats.flowUpdates << "\ncreditStalls=" << stats.creditStalls
              << "\nqueueStalls=" << stats.queueStalls << '\n';
    fabric->Dispose();
    Simulator::Destroy();
    return ok ? 0 : 1;
}
