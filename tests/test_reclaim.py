"""Tests for probing thresholds and the probe -> GC -> eviction loop."""

import unittest

from disksim.disk.model import (
    Container,
    Disk,
    Image,
    Layer,
    Pod,
)
from disksim.disk.probe import DiskPressure, DiskProbe, Thresholds
from disksim.eviction.gc import ActionKind, ImageGC, ReclaimLoop, ReclaimReport


def layer(digest: str, size: int) -> Layer:
    return Layer(digest=digest, size=size)


def fill_disk() -> Disk:
    """1000-byte disk: app images sharing a 300-byte base, plus pods."""
    disk = Disk(capacity=1000)
    base = layer("sha256:base", 300)
    # Two unused images (GC candidates): exclusive layers of 200 each.
    disk.pull(Image("old:1", [base, layer("sha256:old1", 200)]))
    disk.pull(Image("old:2", [base, layer("sha256:old2", 200)]))
    # Running image: base + 150 exclusive.
    disk.pull(Image("run:1", [base, layer("sha256:run", 150)]))
    # image_used = 300 + 200 + 200 + 150 = 850
    disk.add_pod(
        Pod(
            uid="p1", name="besteffort", eviction_rank=0,
            containers=[Container("c", "run:1", writable_size=80)],
        )
    )
    disk.add_pod(
        Pod(
            uid="p2", name="burstable", eviction_rank=1,
            containers=[Container("c", "run:1", writable_size=40)],
        )
    )
    # used = 850 + 120 = 970, free = 30
    return disk


class ProbeTests(unittest.TestCase):
    def test_pressure_states(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("x", [layer("x", 100)]))  # 10% used, 90% free
        probe = DiskProbe(Thresholds(hard_available=0.15, reclaim_goal=0.20))
        result = probe.probe(disk)
        self.assertIs(result.state, DiskPressure.NONE)

        disk.pull(Image("y", [layer("y", 720)]))  # 82% used, 18% free
        result = probe.probe(disk)
        self.assertIs(result.state, DiskPressure.RECLAIMING)

        disk.pull(Image("z", [layer("z", 50)]))  # 87% used, 13% free
        result = probe.probe(disk)
        self.assertIs(result.state, DiskPressure.PRESSURE)
        self.assertEqual(result.shortfall_to_hard, 20)
        self.assertEqual(result.shortfall_to_goal, 70)

    def test_invalid_goal_below_hard_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Thresholds(hard_available=0.20, reclaim_goal=0.10).resolve(
                Disk(capacity=1000)
            )


class ReclaimLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = DiskProbe(
            Thresholds(hard_available=100, reclaim_goal=200)
        )

    def test_healthy_node_does_nothing(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("x", [layer("x", 100)]))
        report = ReclaimLoop(disk, self.probe).run_once()
        self.assertEqual(report.actions, [])
        # Nothing was pressured, so there is nothing to have recovered from.
        self.assertEqual(len(report.probes), 1)
        self.assertFalse(report.probes[0].needs_reclaim)

    def test_gc_runs_before_eviction_and_reaches_goal(self) -> None:
        disk = fill_disk()  # free=30, goal=200 -> shortfall 170
        report = ReclaimLoop(disk, self.probe).run_once()

        # GC alone can cover it: old:1 removal frees its exclusive 200
        # (base stays shared), taking free from 30 to 230 >= 200.
        self.assertGreaterEqual(report.images_removed, 1)
        self.assertEqual(report.pods_evicted, 0)
        kinds = [a.kind for a in report.actions]
        self.assertNotIn(ActionKind.POD_EVICTION, kinds)
        self.assertTrue(report.recovered)
        self.assertGreaterEqual(disk.available, 200)
        # Shared base keeps its one remaining image ref (run:1) plus its
        # two running-container refs from p1/p2.
        self.assertIn("run:1", disk.images)
        self.assertEqual(disk.layer_refcount("sha256:base"), 4)

    def test_eviction_starts_when_gc_headroom_insufficient(self) -> None:
        disk = fill_disk()
        # Tight goal: need 300 free; GC can free 400 exclusive bytes but the
        # first GC action (200) leaves free=230 < 300, then a second GC (200)
        # reaches 430 -> still no eviction needed. Tighten further via pod
        # growth so even full GC (400) cannot hit 500: grow p1 by 120 ->
        # free becomes negative impossible; instead raise goal above what GC
        # yields while keeping pods as the only remaining source.
        probe = DiskProbe(Thresholds(hard_available=400, reclaim_goal=480))
        report = ReclaimLoop(disk, probe).run_once()
        # GC frees 400 (free 30 -> 430), still short 50 -> evict rank-0 pod.
        self.assertEqual(report.images_removed, 2)
        self.assertEqual(report.pods_evicted, 1)
        evicted = [
            a for a in report.actions if a.kind is ActionKind.POD_EVICTION
        ][0]
        self.assertIn("besteffort", evicted.target)  # rank 0 before rank 1
        self.assertTrue(report.recovered)
        self.assertGreaterEqual(disk.available, 480)
        # Evicting p1 frees 80 writable; run:1 layers stay (p2 still uses it).
        self.assertIn("p2", disk.pods)
        self.assertNotIn("p1", disk.pods)
        # run layer had refs {image:run:1, pod:p1:c, pod:p2:c}; after p1's
        # eviction two remain.
        self.assertEqual(disk.layer_refcount("sha256:run"), 2)

    def test_eviction_frees_unreferenced_image_layers(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("solo:1", [layer("s1", 400), layer("s2", 300)]))
        disk.add_pod(
            Pod("p1", "solo",
                containers=[Container("c", "solo:1", writable_size=100)])
        )
        # GC drops the image tag (frees nothing: the container pins all
        # layers), leaving eviction as the only remaining reclaim source.
        self.assertEqual(disk.remove_image("solo:1"), 0)
        # free=200; goal 400; no unused images left, eviction is the only
        # option. Eviction now returns the orphaned image layers too.
        report = ReclaimLoop(
            disk, DiskProbe(Thresholds(hard_available=300, reclaim_goal=400))
        ).run_once()
        self.assertEqual(report.images_removed, 0)
        self.assertEqual(report.pods_evicted, 1)
        action = report.actions[0]
        # Reclaim includes all 700 image bytes plus 100 writable.
        self.assertEqual(action.freed_bytes, 800)
        self.assertEqual(action.logical_bytes, 100)
        self.assertEqual(disk.image_used, 0)

    def test_no_evictable_pod_leaves_node_pressured(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(Image("run:1", [layer("r", 800)]))
        disk.add_pod(
            Pod("d1", "agent", daemonset=True,
                containers=[Container("c", "run:1", writable_size=100)])
        )
        report = ReclaimLoop(
            disk, DiskProbe(Thresholds(hard_available=200, reclaim_goal=300))
        ).run_once()
        self.assertEqual(report.actions, [])
        self.assertFalse(report.recovered)
        self.assertIn("d1", disk.pods)

    def test_logical_vs_physical_reclaim_is_reported(self) -> None:
        disk = fill_disk()
        report = ReclaimLoop(disk, self.probe).run_once()
        gc_action = report.actions[0]
        # old:1 logical size is 500 but only its 200 exclusive layer frees.
        self.assertEqual(gc_action.logical_bytes, 500)
        self.assertEqual(gc_action.freed_bytes, 200)
        self.assertGreater(
            report.total_logical - report.total_freed, 0
        )

    def test_loop_stops_at_recovery_line_without_over_eviction(self) -> None:
        # Five identical BestEffort pods, each 60 writable bytes; one 500-byte
        # image they all share; no unused images. Free starts at 200, goal 350.
        disk = Disk(capacity=1000)
        disk.pull(Image("run:1", [layer("run", 500)]))
        for i in range(5):
            disk.add_pod(
                Pod(
                    uid=f"p{i}", name=f"w{i}", eviction_rank=0,
                    containers=[
                        Container("c", "run:1", writable_size=60)
                    ],
                )
            )
        # used = 500 + 300 = 800, free = 200; shortfall to goal (350) = 150.
        # Each eviction returns exactly 60 (shared layer always stays), so the
        # loop needs 3 evictions (60 -> 120 -> 180 >= 150) and must NOT touch
        # the remaining two pods.
        report = ReclaimLoop(
            disk, DiskProbe(Thresholds(hard_available=300, reclaim_goal=350))
        ).run_once()
        self.assertEqual(report.pods_evicted, 3)
        self.assertEqual(len(disk.evictable_pods()), 2)
        self.assertTrue(report.recovered)
        # The shared layer survives every eviction: its image ref plus the
        # two surviving container refs.
        self.assertEqual(disk.layer_refcount("run"), 3)
        self.assertEqual(disk.image_used, 500)

    def test_gc_prefers_image_returning_most_physical_bytes(self) -> None:
        disk = Disk(capacity=1000)
        # small-exclusive image versus big-exclusive image, sharing a base.
        base = layer("base", 100)
        disk.pull(Image("small:1", [base, layer("s", 50)]))
        disk.pull(Image("big:1", [base, layer("b", 300)]))
        gc = ImageGC(disk)
        plan = gc.plan()
        self.assertEqual([img.name for img, _, _ in plan], ["big:1", "small:1"])
        # Physical reclaim ordering ignores the shared 100-byte base entirely.
        self.assertEqual([reclaim for _, reclaim, _ in plan], [300, 50])

    def test_gc_skips_zero_reclaim_image(self) -> None:
        disk = Disk(capacity=1000)
        base = layer("base", 400)
        # An in-use image pins the shared base.
        disk.pull(Image("inuse:1", [base]))
        disk.add_pod(
            Pod("p1", "w",
                containers=[Container("c", "inuse:1", writable_size=450)])
        )
        # A second, unused image whose only layer is that same base: as a tag
        # it is collectable, but removing it returns zero physical bytes.
        disk.pull(Image("shared-only:1", [base]))
        # used = 400 image + 450 pod = 850, free = 150 -> below goal 200.
        self.assertEqual(
            {i.name for i in disk.unused_images()}, {"shared-only:1"}
        )
        report = ReclaimReport()
        recovered = ImageGC(disk).run(
            DiskProbe(Thresholds(hard_available=100, reclaim_goal=200)),
            report,
        )
        # The only candidate reclaims nothing; GC spends no action and the
        # node remains pressured, handing the shortfall to the eviction phase.
        self.assertFalse(recovered)
        self.assertEqual(report.actions, [])
        self.assertIn("shared-only:1", disk.images)


if __name__ == "__main__":
    unittest.main()
