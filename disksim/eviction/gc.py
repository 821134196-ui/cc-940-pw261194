"""Image garbage collection and pod eviction, driven by real references.

Both reclaimers share the same contract:

1. the *planner* computes, without mutating the disk, how many bytes removing
   an object would actually return -- shared read-only layers are only
   counted when their last reference dies;
2. the *actuator* performs the removal and reports the real freed bytes,
   which the model itself derives from reference counting;
3. after every single action the caller re-checks the recovery goal, so work
   stops the moment the node is healthy again instead of draining the whole
   candidate list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional

from ..disk.model import Disk, Pod, bytes_human
from ..disk.probe import DiskProbe, ProbeResult


class ActionKind(str, Enum):
    IMAGE_GC = "image_gc"
    POD_EVICTION = "pod_eviction"


@dataclass
class ReclaimAction:
    kind: ActionKind
    target: str
    # Logical size of the removed object (what naive accounting would claim).
    logical_bytes: int
    # Bytes actually returned to the disk (reference-based accounting).
    freed_bytes: int
    reason: str

    def describe(self) -> str:
        gap = ""
        if self.freed_bytes != self.logical_bytes:
            gap = (
                f" (logical {bytes_human(self.logical_bytes)}, "
                f"{bytes_human(self.logical_bytes - self.freed_bytes)} "
                f"shared/retained)"
            )
        return (
            f"{self.kind.value:13s} {self.target:35s} "
            f"freed={bytes_human(self.freed_bytes):>9s}{gap}  {self.reason}"
        )


@dataclass
class ReclaimReport:
    actions: List[ReclaimAction] = field(default_factory=list)
    probes: List[ProbeResult] = field(default_factory=list)

    @property
    def total_freed(self) -> int:
        return sum(a.freed_bytes for a in self.actions)

    @property
    def total_logical(self) -> int:
        return sum(a.logical_bytes for a in self.actions)

    @property
    def images_removed(self) -> int:
        return sum(1 for a in self.actions if a.kind is ActionKind.IMAGE_GC)

    @property
    def pods_evicted(self) -> int:
        return sum(1 for a in self.actions if a.kind is ActionKind.POD_EVICTION)

    @property
    def recovered(self) -> bool:
        return bool(self.probes) and self.probes[-1].shortfall_to_goal == 0

    def describe(self) -> str:
        lines = [a.describe() for a in self.actions]
        lines.append(
            f"total freed={bytes_human(self.total_freed)} "
            f"(logical claims totalled {bytes_human(self.total_logical)}, "
            f"over-claim {bytes_human(self.total_logical - self.total_freed)}); "
            f"images removed={self.images_removed}, pods evicted="
            f"{self.pods_evicted}, recovered={self.recovered}"
        )
        return "\n".join(lines)


class ImageGC:
    """Unused-image garbage collector (kubelet imageManager/GCPolicy).

    kubelet deletes images not used by any running container, oldest first,
    until the disk crosses the high threshold.  We pick the image whose
    removal yields the most *physical* bytes first -- this is strictly better
    under shared layers, where logical size ordering is misleading -- while
    keeping the same stop semantics.
    """

    def __init__(self, disk: Disk) -> None:
        self.disk = disk

    def plan(self) -> List[tuple]:
        """Return ``[(image, reclaimable_bytes, logical_bytes), ...]`` sorted."""
        plan = []
        for image in self.disk.unused_images():
            reclaimable = self.disk.preview_remove_image(image.name)
            plan.append((image, reclaimable, image.logical_size))
        # Most real reclaim first; ties broken by name for determinism.
        plan.sort(key=lambda item: (-item[1], item[0].name))
        return plan

    def run(self, probe: DiskProbe, report: ReclaimReport) -> bool:
        """GC until the recovery goal is met or candidates run out.

        Returns ``True`` if the goal is met after running.
        """
        for image, reclaimable, logical in self.plan():
            current = probe.probe(self.disk)
            report.probes.append(current)
            if current.shortfall_to_goal == 0:
                return True
            if reclaimable == 0:
                # Every layer is still pinned by a running container: removing
                # the image tag frees nothing, so skip it rather than spend
                # the action.
                continue
            freed = self.disk.remove_image(image.name)
            report.actions.append(
                ReclaimAction(
                    kind=ActionKind.IMAGE_GC,
                    target=image.name,
                    logical_bytes=logical,
                    freed_bytes=freed,
                    reason="unused image; reclaim first its exclusive layers",
                )
            )
        final = probe.probe(self.disk)
        report.probes.append(final)
        return final.shortfall_to_goal == 0


class Evictor:
    """Pod evictor, mirroring kubelet's node-oom / disk eviction ordering.

    Ordering (simplified QoS + disk usage):

    1. DaemonSet pods are never chosen.
    2. Lower :attr:`Pod.eviction_rank` first (BestEffort before Burstable
       before Guaranteed).
    3. Within a rank, the pod whose eviction returns the most real bytes first.

    One pod is evicted per round and the recovery goal is re-checked, so once
    a concurrent image pull has been balanced out the eviction storm stops.
    """

    def __init__(self, disk: Disk) -> None:
        self.disk = disk

    def plan(self) -> List[tuple]:
        plan = []
        for pod in self.disk.evictable_pods():
            reclaimable = self.disk.preview_evict(pod.uid)
            plan.append((pod, reclaimable))
        plan.sort(key=lambda item: (item[0].eviction_rank, -item[1], item[0].uid))
        return plan

    def evict_one(self, reason: str, report: ReclaimReport) -> Optional[Pod]:
        plan = self.plan()
        if not plan:
            return None
        pod, reclaimable = plan[0]
        freed = self.disk.evict_pod(pod.uid)
        report.actions.append(
            ReclaimAction(
                kind=ActionKind.POD_EVICTION,
                target=f"{pod.namespace}/{pod.name}({pod.uid})",
                logical_bytes=pod.local_usage,
                freed_bytes=freed,
                reason=(
                    f"{reason}; rank={pod.eviction_rank}, "
                    f"{bytes_human(freed - pod.local_usage)} of image layers "
                    f"became unreferenced"
                    if freed > pod.local_usage
                    else f"{reason}; rank={pod.eviction_rank}, layers still shared"
                ),
            )
        )
        return pod


class ReclaimLoop:
    """Full probe -> image GC -> pod eviction cycle.

    The order matters and matches kubelet: cheap non-disruptive reclamation
    (deleting unused images) always runs before killing workloads.  Eviction
    only starts for whatever shortfall the GC cannot cover, and every eviction
    is followed by a fresh probe so the loop exits immediately when the
    recovery line is reached.
    """

    def __init__(self, disk: Disk, probe: Optional[DiskProbe] = None) -> None:
        self.disk = disk
        self.probe = probe or DiskProbe()
        self.gc = ImageGC(disk)
        self.evictor = Evictor(disk)

    def run_once(self) -> ReclaimReport:
        report = ReclaimReport()
        first = self.probe.probe(self.disk)
        report.probes.append(first)
        if not first.needs_reclaim:
            return report

        # Phase 1: non-disruptive image garbage collection.
        recovered = self.gc.run(self.probe, report)
        if recovered:
            return report

        # Phase 2: pod eviction, one probe at a time.
        while True:
            current = self.probe.probe(self.disk)
            report.probes.append(current)
            if current.shortfall_to_goal == 0:
                return report
            pod = self.evictor.evict_one(
                reason=(
                    "disk pressure beyond image-GC headroom; "
                    f"shortfall to goal {bytes_human(current.shortfall_to_goal)}"
                ),
                report=report,
            )
            if pod is None:
                # Nothing left to evict (DaemonSet-only workload): the node
                # stays pressured and must wait for external cleanup.
                final = self.probe.probe(self.disk)
                report.probes.append(final)
                return report
