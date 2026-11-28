"""Tests for the concurrent pull/cleanup tick simulator."""

import unittest

from disksim.disk.model import (
    Container,
    Disk,
    DiskFullError,
    Image,
    Layer,
    Pod,
)
from disksim.disk.probe import DiskProbe, DiskPressure, Thresholds
from disksim.eviction.gc import ActionKind
from disksim.sim.simulator import SimEvent, Simulator


def layer(digest: str, size: int) -> Layer:
    return Layer(digest=digest, size=size)


class SimulatorTests(unittest.TestCase):
    def test_pull_above_goal_triggers_nothing(self) -> None:
        disk = Disk(capacity=1000)
        events = [
            SimEvent(0, "pull", {"image": Image("a:1", [layer("a", 100)])}),
            SimEvent(1, "pull", {"image": Image("b:1", [layer("b", 200)])}),
        ]
        result = Simulator(
            disk, events,
            DiskProbe(Thresholds(hard_available=0.15, reclaim_goal=0.20)),
        ).run()
        self.assertEqual(result.actions, [])
        self.assertEqual(result.pressure_ticks, 0)
        self.assertIs(result.final_probe.state, DiskPressure.NONE)

    def test_cleanup_races_pull_and_stops_at_recovery_line(self) -> None:
        # 1000-byte disk. Preload an unused 600-byte image and a running
        # 300-byte image with one pod (writable 50). Free starts at 50.
        disk = Disk(capacity=1000)
        disk.pull(Image("stale:1", [layer("stale", 600)]))
        disk.pull(Image("run:1", [layer("run", 300)]))
        disk.add_pod(
            Pod("p1", "app",
                containers=[Container("c", "run:1", writable_size=50)])
        )
        # A 250-byte incoming image shares no layers.
        incoming = Image("new:1", [layer("new", 250)])
        events = [
            SimEvent(0, "pull", {"image": incoming}, optional=True),
        ]
        # Goal 200 free. The pull cannot fit (50 free < 250): recorded as
        # failed; GC then removes stale:1, freeing 600 -> healthy, no eviction.
        result = Simulator(
            disk, events,
            DiskProbe(Thresholds(hard_available=100, reclaim_goal=200)),
        ).run()
        self.assertFalse(events[0].applied)
        # Failed pull is contained (ImagePullBackOff semantics); GC then
        # reclaims the stale image and no pod is disturbed.
        self.assertEqual(result.eviction_ticks, 0)
        self.assertGreaterEqual(disk.available, 200)
        self.assertNotIn("stale:1", disk.images)
        self.assertIn("p1", disk.pods)

    def test_eviction_stops_once_goal_met_amid_growth(self) -> None:
        # Disk 1000. One image 500, three small BestEffort pods each with
        # writable 80 -> used 740, free 260: healthy against hard=150 at
        # tick 0, so nothing happens yet.
        disk = Disk(capacity=1000)
        disk.pull(Image("run:1", [layer("run", 500)]))
        for i in range(3):
            disk.add_pod(
                Pod(
                    uid=f"p{i}", name=f"app{i}", eviction_rank=0,
                    containers=[
                        Container("c", "run:1", writable_size=80)
                    ],
                )
            )
        # At tick 1, 200 bytes of log writes land on p0: free drops to 60,
        # below hard (150). Goal = 250; each eviction frees only 80 because
        # the image layers stay shared by the survivors. The loop must evict
        # exactly enough pods to cross the goal, then stop.
        events = [SimEvent(1, "grow", {"uid": "p0", "delta": 200})]
        result = Simulator(
            disk, events,
            DiskProbe(Thresholds(hard_available=150, reclaim_goal=250)),
        ).run()
        evictions = [
            a for a in result.actions if a.kind is ActionKind.POD_EVICTION
        ]
        # p0 carries the 200 bytes of growth itself: evicting it returns
        # 80 (writable) + 200 (growth) = 280 in one shot, free jumps 60->340
        # and crosses the 250 goal. Exactly one eviction, and the other two
        # pods are left alone -- the loop stops at the recovery line instead
        # of draining the whole candidate list.
        self.assertEqual(len(evictions), 1)
        self.assertEqual(evictions[0].freed_bytes, 280)
        self.assertGreaterEqual(result.final_probe.snapshot.available, 250)
        self.assertEqual({p.uid for p in disk.evictable_pods()}, {"p1", "p2"})
        # Tick 0 was healthy; pressure only appeared at tick 1.
        self.assertEqual(result.pressure_ticks, 1)
        self.assertEqual(result.eviction_ticks, 1)

    def test_optional_failed_pull_does_not_crash_run(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("big:1", [layer("big", 950)]))
        events = [
            SimEvent(
                0, "pull",
                {"image": Image("other:1", [layer("o", 100)])},
                optional=True,
            )
        ]
        result = Simulator(disk, events).run()  # default thresholds
        self.assertFalse(events[0].applied)
        self.assertEqual(result.pressure_ticks, 1)

    def test_mandatory_failed_pull_raises(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("big:1", [layer("big", 950)]))
        events = [
            SimEvent(0, "pull", {"image": Image("o:1", [layer("o", 100)])})
        ]
        with self.assertRaises(DiskFullError):
            Simulator(disk, events).run()

    def test_shared_layer_pull_costs_only_missing_bytes(self) -> None:
        disk = Disk(capacity=1000)
        base = layer("base", 500)
        disk.pull(Image("a:1", [base, layer("a", 100)]))  # free 400
        events = [
            SimEvent(0, "pull",
                     {"image": Image("b:1", [base, layer("b", 100)])})
        ]
        result = Simulator(
            disk, events,
            DiskProbe(Thresholds(hard_available=0.15, reclaim_goal=0.20)),
        ).run()
        self.assertTrue(events[0].applied)
        self.assertIn("fetched 100B", events[0].note)
        self.assertEqual(result.pressure_ticks, 0)
        self.assertEqual(disk.image_used, 700)


if __name__ == "__main__":
    unittest.main()
