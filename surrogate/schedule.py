# SPDX-License-Identifier: GPL-2.0-only
"""Critical-path stages and the delays shared by collective schedules."""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Stage:
    """A non-overlapping portion of the critical path, including its startup."""

    name: str
    domain: str
    duration_ns: int
    protocol: str = ""
    startup_ns: int = 0

    def __post_init__(self):
        if not 0 <= self.startup_ns <= self.duration_ns:
            raise ValueError(f"Invalid elapsed or startup time in {self.name}")


@dataclass(frozen=True)
class Prediction:
    collective: str
    algorithm: str
    ranks: int
    data_bytes: int
    stages: tuple[Stage, ...]

    @property
    def total_ns(self):
        return sum(stage.duration_ns for stage in self.stages)

    @property
    def total_us(self):
        return self.total_ns / 1000

    def as_dict(self):
        return dict(asdict(self), total_ns=self.total_ns, total_us=self.total_us)


def startup(c, protocol):
    if c.collective == "alltoall" and c.startupAlltoAll:
        return c.startupAlltoAll
    if c.collective == "allgather" and c.startupAllGather:
        return c.startupAllGather
    return c.startupDelay or c.startup(protocol)


def ring_overhead(c, size):
    if c.collective != "allreduce":
        return c.perStepSwOverhead
    fixed = 0 if c.swOverheadPerByte else c.perStepSwOverhead
    base = c.by_protocol("computeBase", c.threshold_protocol(size), fixed)
    return base + size * c.swOverheadPerByte
