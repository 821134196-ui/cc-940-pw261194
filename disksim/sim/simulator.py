"""Tick-driven simulator: cleanup racing concurrent image pulls.

Real nodes do not freeze while kubelet reclaims: new pods get scheduled and
new images keep landing on the same disk.  The simulator runs a discrete
event loop where, on every tick,

1. scheduled events (image pulls, pod writes, pod arrivals) are applied;
2. the disk is probed;
3. if pressure is observed, one :class:`~disksim.eviction.gc.ReclaimLoop`
   runs -- image GC first, then as few pod evictions as are needed to reach
   the recovery goal;
4. the loop stops reclaiming the instant the goal is met, so a pull that
   merely dips below the hard line but stays above the goal triggers no
   eviction at all, and extra evictions never happen "just in case".

A pull that does not fit raises :class:`~disksim.disk.model.DiskFullError`;
the scenario can mark such an event ``optional`` so the run continues (the
pull is recorded as failed), mirroring a container stuck in
``ImagePullBackOff`` rather than crashing the node.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..disk.model import (
    Disk,
    DiskFullError,
    Image,
    Pod,
    bytes_human,
)
from ..disk.probe import DiskProbe, ProbeResult
from ..eviction.gc import ReclaimAction, ReclaimLoop, ReclaimReport


@dataclass
class SimEvent:
    tick: int
    kind: str                 # pull | add_pod | grow | evict_external
    payload: Dict[str, Any]
    optional: bool = False
    applied: bool = False
    note: str = ""


@dataclass
class TickRecord:
    tick: int
    events: List[SimEvent] = field(default_factory=list)
    probe_before: Optional[ProbeResult] = None
    reclaim: Optional[ReclaimReport] = None
    probe_after: Optional[ProbeResult] = None


@dataclass
class SimResult:
    records: List[TickRecord]
    pressure_ticks: int
    eviction_ticks: int

    @property
    def actions(self) -> List[ReclaimAction]:
        return [
            action
            for record in self.records
            if record.reclaim
            for action in record.reclaim.actions
        ]

    @property
    def total_freed(self) -> int:
        return sum(action.freed_bytes for action in self.actions)

    @property
    def final_probe(self) -> ProbeResult:
        return self.records[-1].probe_after

    def timeline(self) -> str:
        lines = []
        for record in self.records:
            header = f"--- tick {record.tick} ---"
            lines.append(header)
            for event in record.events:
                mark = "ok " if event.applied else "FAIL"
                lines.append(
                    f"  event {mark} {event.kind} {event.payload} "
                    f"{event.note}".rstrip()
                )
            if record.probe_before:
                lines.append(f"  probe-before {record.probe_before.describe()}")
            if record.reclaim and record.reclaim.actions:
                for action in record.reclaim.actions:
                    lines.append(f"  {action.describe()}")
            if record.probe_after:
                lines.append(f"  probe-after  {record.probe_after.describe()}")
        lines.append(
            f"summary: pressure ticks={self.pressure_ticks}, "
            f"ticks with evictions={self.eviction_ticks}, "
            f"total reclaimed={bytes_human(self.total_freed)}, "
            f"final state={self.final_probe.state.value}, "
            f"free={bytes_human(self.final_probe.snapshot.available)}"
        )
        return "\n".join(lines)


class Simulator:
    def __init__(
        self,
        disk: Disk,
        events: List[SimEvent],
        probe: Optional[DiskProbe] = None,
        max_ticks: Optional[int] = None,
    ) -> None:
        self.disk = disk
        self.events = sorted(events, key=lambda e: (e.tick, e.kind))
        self.probe = probe or DiskProbe()
        last_tick = self.events[-1].tick if self.events else 0
        self.max_ticks = max_ticks if max_ticks is not None else last_tick + 1
        # Registry of pods that may arrive during the run, keyed by uid.
        self.pending_pods: Dict[str, Pod] = {}

    # ------------------------------------------------------------------ #
    def _apply_event(self, event: SimEvent, record: TickRecord) -> None:
        try:
            if event.kind == "pull":
                image = event.payload["image"]
                if not isinstance(image, Image):
                    raise TypeError("pull event payload needs an Image")
                fetched = self.disk.pull(image)
                event.applied = True
                event.note = f"fetched {bytes_human(fetched)} (shared layers free)"
            elif event.kind == "add_pod":
                pod = event.payload["pod"]
                if not isinstance(pod, Pod):
                    raise TypeError("add_pod event payload needs a Pod")
                self.disk.add_pod(pod)
                event.applied = True
                event.note = "pod scheduled"
            elif event.kind == "grow":
                self.disk.grow_pod_writes(
                    event.payload["uid"], int(event.payload["delta"])
                )
                event.applied = True
                event.note = f"+{bytes_human(int(event.payload['delta']))} writes"
            else:
                raise ValueError(f"unknown event kind {event.kind!r}")
        except DiskFullError as exc:
            event.note = str(exc)
            if not event.optional:
                raise

    # ------------------------------------------------------------------ #
    def run(self) -> SimResult:
        by_tick: Dict[int, List[SimEvent]] = {}
        for event in self.events:
            by_tick.setdefault(event.tick, []).append(event)

        records: List[TickRecord] = []
        pressure_ticks = 0
        eviction_ticks = 0

        for tick in range(self.max_ticks):
            record = TickRecord(tick=tick)
            # 1. everything scheduled this tick lands first.
            for event in by_tick.get(tick, []):
                record.events.append(event)
                self._apply_event(event, record)

            # 2. probe the post-write state.
            before = self.probe.probe(self.disk)
            record.probe_before = before

            # 3. reclaim only while the node is actually over a line.
            if before.needs_reclaim:
                pressure_ticks += 1
                loop = ReclaimLoop(self.disk, self.probe)
                report = loop.run_once()
                record.reclaim = report
                if report.pods_evicted:
                    eviction_ticks += 1

            # 4. fresh probe; the recovery goal is the hard stop condition.
            record.probe_after = self.probe.probe(self.disk)
            records.append(record)

        return SimResult(
            records=records,
            pressure_ticks=pressure_ticks,
            eviction_ticks=eviction_ticks,
        )
