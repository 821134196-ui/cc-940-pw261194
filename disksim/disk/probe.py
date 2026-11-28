"""Disk-pressure probing, modelled on kubelet eviction thresholds.

Two lines matter on a node:

* **hard / trigger line** -- once available bytes (or inodes, not modelled
  here) cross below ``eviction_hard`` the kubelet enters disk pressure and
  starts reclaim;
* **reclaim / recovery line** -- kubelet keeps reclaiming until usage drops
  below ``eviction_maximum_grace_period`` style recovery, i.e. until
  available bytes reach ``reclaim_goal``.  Stopping at the trigger line would
  immediately re-trigger on the next write, which is why the two differ.

Thresholds may be expressed as percentages of *usable* capacity
(``capacity - reserved``) or as absolute byte counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .model import Disk, DiskSnapshot, bytes_human


class DiskPressure(str, Enum):
    NONE = "none"            # above the recovery goal
    RECLAIMING = "reclaiming"  # between trigger line and recovery goal
    PRESSURE = "pressure"    # at/below the hard trigger line


def _as_bytes(value: float, usable_capacity: int) -> int:
    if isinstance(value, float) and 0.0 < value < 1.0:
        return int(value * usable_capacity)
    if value < 0:
        raise ValueError("threshold must be non-negative")
    return int(value)


@dataclass(frozen=True)
class Thresholds:
    """Available-space trigger and recovery lines.

    ``hard_available``  -- minimum free bytes; below it pressure starts.
    ``reclaim_goal``    -- free bytes the reclaim loop must restore before it
                           may stop.  Must be >= ``hard_available``.
    Both accept either an absolute byte count (int) or a fraction of usable
    capacity (float in (0, 1)).
    """

    hard_available: float = 0.15      # nodefs.available<15% style default
    reclaim_goal: float = 0.20        # recover back to 20% free before stopping

    def resolve(self, disk: Disk) -> "ResolvedThresholds":
        usable = disk.capacity - disk.reserved
        hard = _as_bytes(self.hard_available, usable)
        goal = _as_bytes(self.reclaim_goal, usable)
        if goal < hard:
            raise ValueError(
                "reclaim_goal must be at least hard_available, otherwise the "
                "reclaim loop could never satisfy its stop condition"
            )
        return ResolvedThresholds(hard_available=hard, reclaim_goal=goal)


@dataclass(frozen=True)
class ResolvedThresholds:
    hard_available: int
    reclaim_goal: int


@dataclass(frozen=True)
class ProbeResult:
    snapshot: DiskSnapshot
    state: DiskPressure
    hard_available: int
    reclaim_goal: int
    # Bytes still missing to reach each line (0 when already satisfied).
    shortfall_to_hard: int
    shortfall_to_goal: int

    @property
    def needs_reclaim(self) -> bool:
        return self.state is not DiskPressure.NONE

    def describe(self) -> str:
        snap = self.snapshot
        return (
            f"[{self.state.value:11s}] used={bytes_human(snap.used)}/"
            f"{bytes_human(snap.capacity)} "
            f"free={bytes_human(snap.available)} "
            f"hard={bytes_human(self.hard_available)} "
            f"goal={bytes_human(self.reclaim_goal)} "
            f"shortfall={bytes_human(self.shortfall_to_goal)}"
        )


class DiskProbe:
    """Stateless probe: turns a :class:`Disk` into a :class:`ProbeResult`."""

    def __init__(self, thresholds: Optional[Thresholds] = None) -> None:
        self.thresholds = thresholds or Thresholds()

    def probe(self, disk: Disk) -> ProbeResult:
        resolved = self.thresholds.resolve(disk)
        snap = disk.snapshot()
        shortfall_hard = max(0, resolved.hard_available - snap.available)
        shortfall_goal = max(0, resolved.reclaim_goal - snap.available)
        if shortfall_hard > 0:
            state = DiskPressure.PRESSURE
        elif shortfall_goal > 0:
            state = DiskPressure.RECLAIMING
        else:
            state = DiskPressure.NONE
        return ProbeResult(
            snapshot=snap,
            state=state,
            hard_available=resolved.hard_available,
            reclaim_goal=resolved.reclaim_goal,
            shortfall_to_hard=shortfall_hard,
            shortfall_to_goal=shortfall_goal,
        )
