# SPDX-License-Identifier: GPL-2.0-only
"""Optional response curve for the ordered, all-peers-at-once write schedule.

One PCIe ingress cannot bypass its earlier posted writes to another port.
Synchronous writers visiting peers in the same order can therefore block
each other even when a trunk is idle. A curve samples this interaction
over one barrier interval. It is specific to the immutable link layout.
"""

from bisect import bisect_left
from dataclasses import asdict, dataclass

from .config import Scenario
from .fabric import ceildiv
from .pcie import PcieExchange


@dataclass(frozen=True)
class StripedLayout:
    """Parameters of pcie-exchange --pattern=striped."""

    switches: int = 4
    ranksPerSwitch: int = 8
    generation: int = 5
    accessLanes: int = 8
    trunkLanes: int = 16
    switchNs: int = 20
    stripeBytes: int = 512
    roundBytes: int = 32768
    mps: int = 256

    def __post_init__(self):
        if any(type(x) is not int or x < 0 for x in asdict(self).values()):
            raise ValueError("Striped PCIe parameters need nonnegative integers")
        ranks = self.switches * self.ranksPerSwitch
        if ranks < 2 or ranks + self.switches >= 65535:
            raise ValueError("Invalid PCIe switch or endpoint count")
        for width in (self.accessLanes, self.trunkLanes):
            Scenario(pcieGeneration=self.generation, pcieLanes=width, pcieMps=self.mps)
        if (
            not self.stripeBytes
            or 4096 % self.stripeBytes
            or not self.roundBytes
            or self.roundBytes % self.stripeBytes
        ):
            raise ValueError("Stripes must divide a page and rounds must contain whole stripes")

    @property
    def anchors(self):
        """Log-spaced full stripes up to and including one whole round."""
        sizes = []
        size = self.stripeBytes
        while size < self.roundBytes:
            sizes.append(size)
            size *= 2
        return (*sizes, self.roundBytes)

    def counts(self, size):
        if type(size) is not int or size < 1 or size % self.stripeBytes:
            raise ValueError("Provide a positive whole number of stripes per peer")
        rounds = ceildiv(size, self.roundBytes)
        g = self.ranksPerSwitch
        peers = g - 1 if self.switches == 1 else (self.switches - 1) * g
        # One extra one-byte MWr per peer per round, excluded from payload.
        writes = (size // self.stripeBytes) * ceildiv(self.stripeBytes, self.mps) + rounds
        writes *= self.switches * g * peers
        return rounds, writes, writes * (2 if self.switches == 1 else 3)


@dataclass(frozen=True)
class StripedWrites:
    """A sampled PCIe schedule, independent of all analytical predictions."""

    layout: StripedLayout
    durations_ns: tuple

    def __post_init__(self):
        if (
            not isinstance(self.layout, StripedLayout)
            or not isinstance(self.durations_ns, tuple)
            or len(self.durations_ns) != len(self.layout.anchors)
            or any(type(t) is not int or t <= 0 for t in self.durations_ns)
        ):
            raise ValueError("Need one positive duration per stripe anchor")

    def as_dict(self):
        return dict(pattern="striped", layout=asdict(self.layout), durations_ns=self.durations_ns)

    @classmethod
    def from_dict(cls, curve):
        if not isinstance(curve, dict) or curve.get("pattern") != "striped":
            raise ValueError("Expected a striped PCIe curve")
        try:
            layout = StripedLayout(**curve["layout"])
            if set(curve["layout"]) != set(asdict(layout)):
                raise ValueError("Incomplete PCIe layout")
            return cls(layout, tuple(curve["durations_ns"]))
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid striped PCIe curve") from exc

    def estimate(self, bytes_per_peer):
        rounds, writes, hops = self.layout.counts(bytes_per_peer)
        full, remainder = divmod(bytes_per_peer, self.layout.roundBytes)
        # Every full round ends at the same barrier, so never extrapolate
        # the slope of the short (and often nonlinear) message curve.
        time = full * self.durations_ns[-1]
        if remainder:
            sizes = self.layout.anchors
            j = bisect_left(sizes, remainder)
            time += self.durations_ns[j]
            if sizes[j] != remainder:
                delta = self.durations_ns[j] - self.durations_ns[j - 1]
                time -= round(delta * (sizes[j] - remainder) / (sizes[j] - sizes[j - 1]))
        return PcieExchange(time, rounds, 0, 0, writes, hops)

    def predict(self, bytes_per_peer):
        """Return total latency in microseconds."""
        return self.estimate(bytes_per_peer).duration_ns / 1000
