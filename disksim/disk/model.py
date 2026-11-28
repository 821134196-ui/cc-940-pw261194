"""Local disk model: layers, images, pods and reference-based accounting.

Storage layout on a node (everything below the kubelet root + image store):

    image store
      layer <digest>          read-only, content-addressed, *shared*
      image <name:tag>        an ordered list of layer digests
    kubelet root
      pod <uid>/writable      per-container writable layer
      pod <uid>/ephemeral     emptyDir / ephemeral-local-ssd usage

The crucial property is that layer bytes are charged exactly once on the
disk no matter how many images/containers reference them.  Deleting an image
or a pod therefore only frees the layers whose *reference count drops to
zero*, which is what :meth:`Disk.reclaimable_without` and the garbage
collector compute.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Set, Tuple


def bytes_human(n: int) -> str:
    """Render a byte count the way kubelet/`du -h` roughly would."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    size = float(n)
    for unit in units:
        if abs(size) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)}{unit}"
            return f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{n}B"


class DiskFullError(Exception):
    """Raised when an operation cannot fit in the remaining local disk."""


@dataclass(frozen=True)
class Layer:
    """A read-only content-addressed layer.

    ``digest`` is the identity: two images listing the same digest share one
    physical copy on disk.
    """

    digest: str
    size: int

    def __post_init__(self) -> None:
        if self.size < 0:
            raise ValueError(f"layer {self.digest!r} has negative size")


@dataclass
class Image:
    """An image: a name plus the ordered list of layer digests it needs."""

    name: str
    layers: List[Layer]
    pinned: bool = False  # mirror of a runtime "keep" / never-GC policy

    @property
    def logical_size(self) -> int:
        """Sum of layer sizes, counting shared layers as if they were private.

        This is the number ``crictl images`` shows.  It is *not* the disk
        space removing the image would free.
        """
        return sum(layer.size for layer in self.layers)

    @property
    def digests(self) -> Tuple[str, ...]:
        return tuple(layer.digest for layer in self.layers)


@dataclass
class Container:
    """A running (or recently running) container of a pod."""

    name: str
    image_name: str
    writable_size: int = 0  # container's read-write layer
    # Extra read-write bytes the container is actively writing while alive
    # (logs, tmpfs spill).  Freed on eviction, grows while it runs.
    runtime_growth: int = 0
    # Layer digests captured at container creation.  Kept on the container
    # because the image tag may have been garbage-collected while the
    # container keeps the layers pinned -- eviction must still release them.
    layer_digests: Tuple[str, ...] = field(default_factory=tuple)


@dataclass
class Pod:
    uid: str
    name: str
    namespace: str = "default"
    containers: List[Container] = field(default_factory=list)
    # emptyDir / ephemeral local storage, freed together with the pod
    ephemeral_usage: int = 0
    # QoS-ish rank: lower rank is evicted first, mirroring kubelet ordering
    # (BestEffort < Burstable < Guaranteed, then by usage vs request).
    eviction_rank: int = 0
    # Static/mirror pods and DaemonSet pods are filtered out by kubelet.
    daemonset: bool = False

    @property
    def writable_usage(self) -> int:
        return sum(c.writable_size + c.runtime_growth for c in self.containers)

    @property
    def local_usage(self) -> int:
        """Bytes under the kubelet pod directory that die with the pod."""
        return self.writable_usage + self.ephemeral_usage


@dataclass
class DiskSnapshot:
    """Point-in-time probe of the disk, like a kubelet stats summary."""

    capacity: int
    image_used: int          # bytes physically held by the image store
    pod_used: int            # bytes held by pod writable layers + ephemeral
    available: int

    @property
    def used(self) -> int:
        return self.image_used + self.pod_used

    @property
    def used_fraction(self) -> float:
        return self.used / self.capacity if self.capacity else 0.0

    @property
    def available_fraction(self) -> float:
        return self.available / self.capacity if self.capacity else 0.0


class Disk:
    """The node's local disk with image store and kubelet pod directories.

    The disk holds *physical* bytes.  Image layers are deduplicated by digest:
    the store keeps one :class:`Layer` per digest plus a reference count, and
    ``image_used`` is the sum of the sizes of layers with a non-zero refcount.
    """

    def __init__(self, capacity: int, reserved: int = 0) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if reserved < 0 or reserved >= capacity:
            raise ValueError("reserved must be in [0, capacity)")
        self.capacity = capacity
        # Node-level reservation (kubelet --system-reserved / kube-reserved +
        # eviction-hard headroom base).  Usable capacity is capacity-reserved.
        self.reserved = reserved

        # digest -> Layer for every layer physically present
        self._layers: Dict[str, Layer] = {}
        # digest -> set of referrers (image names; containers refer via image)
        self._layer_refs: Dict[str, Set[str]] = {}
        # image name -> Image
        self._images: Dict[str, Image] = {}
        # pod uid -> Pod
        self._pods: Dict[str, Pod] = {}

    # ------------------------------------------------------------------ #
    # basic introspection
    # ------------------------------------------------------------------ #
    @property
    def images(self) -> Dict[str, Image]:
        return dict(self._images)

    @property
    def pods(self) -> Dict[str, Pod]:
        return dict(self._pods)

    def layer_refcount(self, digest: str) -> int:
        return len(self._layer_refs.get(digest, ()))

    def image_present(self, name: str) -> bool:
        return name in self._images

    @property
    def image_used(self) -> int:
        """Physical bytes in the image store (each shared layer counted once)."""
        return sum(
            layer.size
            for digest, layer in self._layers.items()
            if self._layer_refs.get(digest)
        )

    @property
    def pod_used(self) -> int:
        return sum(pod.local_usage for pod in self._pods.values())

    @property
    def used(self) -> int:
        return self.image_used + self.pod_used

    @property
    def available(self) -> int:
        return max(0, self.capacity - self.reserved - self.used)

    def snapshot(self) -> DiskSnapshot:
        return DiskSnapshot(
            capacity=self.capacity,
            image_used=self.image_used,
            pod_used=self.pod_used,
            available=self.available,
        )

    # ------------------------------------------------------------------ #
    # image pulls
    # ------------------------------------------------------------------ #
    def pull(self, image: Image) -> int:
        """Pull an image, materialising only the layers not already present.

        Returns the number of bytes actually fetched (shared layers already on
        disk cost nothing, exactly as with a real registry pull).  Raises
        :class:`DiskFullError` if the new bytes do not fit.
        """
        if image.name in self._images:
            return 0
        needed = [
            layer
            for layer in image.layers
            if not self._layer_refs.get(layer.digest)
        ]
        fetch_bytes = sum(layer.size for layer in needed)
        if fetch_bytes > self.available:
            raise DiskFullError(
                f"cannot pull {image.name!r}: needs {bytes_human(fetch_bytes)}, "
                f"only {bytes_human(self.available)} free"
            )
        for layer in image.layers:
            existing = self._layers.get(layer.digest)
            if existing is None:
                self._layers[layer.digest] = layer
            elif existing.size != layer.size:
                raise ValueError(
                    f"digest {layer.digest!r} reused with conflicting sizes"
                )
            # Namespace every referrer kind so an image name and a pod uid can
            # never collide as set elements.
            self._layer_refs.setdefault(layer.digest, set()).add(
                f"image:{image.name}"
            )
        self._images[image.name] = image
        return fetch_bytes

    def needed_bytes_for(self, image: Image) -> int:
        """Bytes a pull of ``image`` would fetch given what is already shared."""
        if image.name in self._images:
            return 0
        return sum(
            layer.size
            for layer in image.layers
            if not self._layer_refs.get(layer.digest)
        )

    # ------------------------------------------------------------------ #
    # pod lifecycle
    # ------------------------------------------------------------------ #
    def add_pod(self, pod: Pod) -> None:
        if pod.uid in self._pods:
            raise ValueError(f"duplicate pod uid {pod.uid!r}")
        # A running container also pins its image's layers while alive.
        for container in pod.containers:
            image = self._images.get(container.image_name)
            if image is not None:
                # Remember the digests so eviction works even after the image
                # tag itself has been GC'd (layers stay pinned by this pod).
                if not container.layer_digests:
                    container.layer_digests = image.digests
            elif not container.layer_digests:
                # Image tag already GC'd: the caller must tell us which layer
                # digests this container is still pinning.
                raise KeyError(
                    f"pod {pod.uid!r} container {container.name!r} references "
                    f"missing image {container.image_name!r} without "
                    f"layer_digests"
                )
            for digest in container.layer_digests:
                if digest not in self._layers:
                    raise KeyError(
                        f"container {container.name!r} pins unknown layer "
                        f"{digest!r}"
                    )
                self._layer_refs.setdefault(digest, set()).add(
                    f"pod:{pod.uid}:{container.name}"
                )
        self._pods[pod.uid] = pod

    def grow_pod_writes(self, uid: str, delta: int) -> None:
        """Charge additional read-write bytes to a pod (log growth, etc.)."""
        if delta < 0:
            raise ValueError("growth must be non-negative")
        if delta > self.available:
            raise DiskFullError(
                f"pod {uid!r} write of {bytes_human(delta)} exceeds free "
                f"{bytes_human(self.available)}"
            )
        pod = self._pods[uid]
        if not pod.containers:
            pod.ephemeral_usage += delta
        else:
            pod.containers[0].runtime_growth += delta

    # ------------------------------------------------------------------ #
    # removal, with reference-count based reclaim
    # ------------------------------------------------------------------ #
    def remove_image(self, name: str) -> int:
        """Delete an image; return the bytes actually freed on disk.

        Layers still referenced by another image or a running container are
        retained, so the return value is often less than the image's logical
        size -- possibly zero.
        """
        image = self._images.pop(name)
        freed = 0
        for digest in image.digests:
            refs = self._layer_refs[digest]
            refs.discard(f"image:{name}")
            if not refs:
                freed += self._layers.pop(digest).size
                del self._layer_refs[digest]
        return freed

    def evict_pod(self, uid: str) -> int:
        """Evict a pod and return the bytes actually reclaimed.

        Reclaim = the pod's writable/ephemeral bytes **plus** image layers
        whose last reference was this pod's containers.  Shared layers survive.
        """
        pod = self._pods.pop(uid)
        freed = pod.local_usage
        for container in pod.containers:
            referrer = f"pod:{uid}:{container.name}"
            for digest in container.layer_digests:
                refs = self._layer_refs.get(digest)
                if refs is None:
                    continue
                refs.discard(referrer)
                if not refs:
                    freed += self._layers.pop(digest).size
                    del self._layer_refs[digest]
        return freed

    # ------------------------------------------------------------------ #
    # planning helpers (no mutation)
    # ------------------------------------------------------------------ #
    def unused_images(self) -> List[Image]:
        """Images no running container references (the GC candidate set).

        Pinned images are excluded, matching images a runtime was told to
        never collect.
        """
        in_use: Set[str] = {
            container.image_name
            for pod in self._pods.values()
            for container in pod.containers
        }
        return [
            image
            for name, image in self._images.items()
            if name not in in_use and not image.pinned
        ]

    def reclaimable_without(self, image_names: Iterable[str]) -> int:
        """Bytes that would physically vanish if these images were deleted.

        Computed from the *resulting* reference set, so shared layers are only
        counted when every referrer is in the removal set (or already gone).
        """
        removed = {f"image:{name}" for name in image_names}
        freed = 0
        for digest, layer in self._layers.items():
            # Image references look like "image:<name>" (in ``removed``);
            # pod references look like "pod:<uid>:<container>" and stay alive.
            remaining = self._layer_refs[digest] - removed
            if not remaining:
                freed += layer.size
        return freed

    def evictable_pods(self) -> List[Pod]:
        """Pods kubelet would consider evicting (DaemonSet pods are exempt)."""
        return [pod for pod in self._pods.values() if not pod.daemonset]

    def preview_evict(self, uid: str) -> int:
        """Bytes :meth:`evict_pod` would free, without touching the disk."""
        pod = self._pods[uid]
        freed = pod.local_usage
        dying_refs = {
            f"pod:{uid}:{container.name}" for container in pod.containers
        }
        pinned_digests = {
            digest
            for container in pod.containers
            for digest in container.layer_digests
        }
        for digest in pinned_digests:
            layer = self._layers.get(digest)
            if layer is None:
                continue
            remaining = self._layer_refs[digest] - dying_refs
            if not remaining:
                freed += layer.size
        return freed

    def preview_remove_image(self, name: str) -> int:
        """Bytes :meth:`remove_image` would free, without touching the disk."""
        image = self._images[name]
        freed = 0
        for digest in image.digests:
            refs = self._layer_refs[digest] - {f"image:{name}"}
            if not refs:
                freed += self._layers[digest].size
        return freed
