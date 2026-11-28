"""Unit tests for the disk model's reference-based accounting."""

import unittest

from disksim.disk.model import (
    Container,
    Disk,
    DiskFullError,
    Image,
    Layer,
    Pod,
)


def make_layer(digest: str, size: int) -> Layer:
    return Layer(digest=digest, size=size)


class LayerSharingTests(unittest.TestCase):
    def setUp(self) -> None:
        # base (100) shared by app:1 and app:2; each adds its own 50 layer.
        self.base = make_layer("sha256:base", 100)
        self.app1 = Image("app:1", [self.base, make_layer("sha256:a1", 50)])
        self.app2 = Image("app:2", [self.base, make_layer("sha256:a2", 50)])

    def test_pull_dedupes_shared_layers(self) -> None:
        disk = Disk(capacity=1000)
        self.assertEqual(disk.pull(self.app1), 150)
        # Second pull fetches only its exclusive layer; base is already there.
        self.assertEqual(disk.pull(self.app2), 50)
        self.assertEqual(disk.image_used, 200)  # 100 + 50 + 50, not 300

    def test_repull_same_image_costs_nothing(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        self.assertEqual(disk.pull(self.app1), 0)

    def test_remove_image_keeps_shared_layer(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        # Logical size 150, but the 100-byte base stays referenced by app:2.
        freed = disk.remove_image("app:1")
        self.assertEqual(freed, 50)
        self.assertEqual(disk.image_used, 150)
        self.assertEqual(disk.layer_refcount("sha256:base"), 1)

    def test_remove_last_referent_frees_base(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        disk.remove_image("app:1")
        freed = disk.remove_image("app:2")
        self.assertEqual(freed, 150)  # base (100) finally unreferenced + a2
        self.assertEqual(disk.image_used, 0)

    def test_running_container_pins_layers(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        pod = Pod(
            uid="p1", name="worker",
            containers=[Container("c", "app:1", writable_size=20)],
        )
        disk.add_pod(pod)
        # Image tag disappears but its layers remain pinned by the container.
        freed = disk.remove_image("app:1")
        self.assertEqual(freed, 0)
        self.assertEqual(disk.image_used, 150)
        # Evicting the pod releases the writable bytes and the image layers.
        pod_freed = disk.evict_pod("p1")
        self.assertEqual(pod_freed, 20 + 150)
        self.assertEqual(disk.image_used, 0)
        self.assertEqual(disk.pod_used, 0)

    def test_eviction_with_shared_layer_counts_only_exclusive(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        pod = Pod(
            uid="p1", name="worker",
            containers=[Container("c", "app:1", writable_size=10)],
        )
        disk.add_pod(pod)
        # GC then drops the app:1 tag (frees nothing: base serves app:2 and
        # a1 is pinned by the running container).
        self.assertEqual(disk.remove_image("app:1"), 0)
        # Eviction frees writable 10 + a1 (50), whose last ref was this
        # container. The base still serves the app:2 image, so it survives.
        freed = disk.evict_pod("p1")
        self.assertEqual(freed, 10 + 50)
        self.assertEqual(disk.image_used, 150)
        self.assertEqual(disk.layer_refcount("sha256:base"), 1)

    def test_eviction_keeps_layers_of_other_present_image(self) -> None:
        """Without GC, evicting a pod cannot delete layers another image pins.

        This is the headline case from the node-disk problem: eviction's
        book reclaim is not guaranteed when read-only layers are shared.
        """
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        pod = Pod(
            uid="p1", name="worker",
            containers=[Container("c", "app:1", writable_size=10)],
        )
        disk.add_pod(pod)
        # Only the 10 writable bytes come back; both layers still have
        # image refs (app:1 itself and/or app:2).
        self.assertEqual(disk.evict_pod("p1"), 10)
        self.assertEqual(disk.image_used, 200)

    def test_preview_matches_actual_eviction(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        pod = Pod(
            uid="p1", name="worker",
            containers=[Container("c", "app:1", writable_size=10)],
        )
        disk.add_pod(pod)
        preview = disk.preview_evict("p1")
        actual = disk.evict_pod("p1")
        self.assertEqual(preview, actual)

    def test_preview_remove_image_matches_actual(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.pull(self.app2)
        self.assertEqual(
            disk.preview_remove_image("app:1"), disk.remove_image("app:1")
        )

    def test_unused_images_excludes_in_use_and_pinned(self) -> None:
        disk = Disk(capacity=1000)
        pinned = Image("keep:1", [make_layer("sha256:k", 30)], pinned=True)
        disk.pull(self.app1)
        disk.pull(self.app2)
        disk.pull(pinned)
        disk.add_pod(
            Pod("p1", "w", containers=[Container("c", "app:1")])
        )
        names = {img.name for img in disk.unused_images()}
        self.assertEqual(names, {"app:2"})

    def test_pull_disk_full_raises_and_changes_nothing(self) -> None:
        disk = Disk(capacity=120)
        with self.assertRaises(DiskFullError):
            disk.pull(self.app1)
        self.assertEqual(disk.image_used, 0)
        self.assertEqual(disk.images, {})

    def test_grow_respects_free_space(self) -> None:
        disk = Disk(capacity=100, reserved=0)
        disk.pull(Image("tiny", [make_layer("sha256:t", 60)]))
        disk.add_pod(Pod("p1", "w",
                         containers=[Container("c", "tiny")]))
        disk.grow_pod_writes("p1", 30)
        with self.assertRaises(DiskFullError):
            disk.grow_pod_writes("p1", 20)

    def test_daemonset_pods_not_evictable(self) -> None:
        disk = Disk(capacity=1000)
        disk.pull(self.app1)
        disk.add_pod(
            Pod("d1", "agent", daemonset=True,
                containers=[Container("c", "app:1")])
        )
        self.assertEqual(disk.evictable_pods(), [])

    def test_capacity_accounting_with_reservation(self) -> None:
        disk = Disk(capacity=1000, reserved=200)
        disk.pull(Image("x", [make_layer("sha256:x", 500)]))
        self.assertEqual(disk.available, 300)


if __name__ == "__main__":
    unittest.main()
