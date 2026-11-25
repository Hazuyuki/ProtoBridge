/*
 * SPDX-License-Identifier: GPL-2.0-only
 */
#ifndef ROOTED_RING_PIPELINE_H
#define ROOTED_RING_PIPELINE_H

#include "ns3/abort.h"

#include <algorithm>
#include <cstdint>

namespace ns3
{

inline constexpr uint32_t DEFAULT_ROOTED_RING_CHUNKS_PER_HOP = 32;

/// Maximum payload a rank forwards at once on a Broadcast or Reduce chain.
inline uint64_t
RootedRingChunkBytes(uint64_t dataSize, uint16_t numGpus, uint32_t chunksPerHop)
{
    NS_ABORT_MSG_IF(chunksPerHop == 0, "rootedRingChunksPerHop must be positive");
    const uint64_t hops = numGpus > 1 ? numGpus - 1 : 1;
    const uint64_t chunk = std::clamp<uint64_t>(dataSize / (hops * chunksPerHop),
                                                64ULL * 1024, 8ULL * 1024 * 1024);
    return std::min(dataSize, chunk);
}

} // namespace ns3

#endif // ROOTED_RING_PIPELINE_H
