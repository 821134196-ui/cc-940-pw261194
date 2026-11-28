"""Local-disk reclaim simulation, kubelet-style.

The package models the pieces of a node's local disk that kubelet manages:

* content-addressed image layers (read-only, shared between containers),
* per-pod writable layers and ephemeral volumes,
* the probe -> image garbage-collection -> pod eviction control loop.

Reclaim is always computed from *actual references* rather than from the
logical size of the object being removed: a shared layer frees nothing until
its last container goes away.
"""

from .disk.model import (
    Disk,
    DiskFullError,
    Image,
    Layer,
    Pod,
    Container,
    DiskSnapshot,
    bytes_human,
)
from .disk.probe import Thresholds, ProbeResult, DiskProbe, DiskPressure
from .eviction.gc import ImageGC, Evictor, ReclaimAction, ReclaimReport
from .sim.simulator import Simulator, SimEvent, SimResult

__all__ = [
    "Disk",
    "DiskFullError",
    "Image",
    "Layer",
    "Pod",
    "Container",
    "DiskSnapshot",
    "Thresholds",
    "ProbeResult",
    "DiskProbe",
    "DiskPressure",
    "ImageGC",
    "Evictor",
    "ReclaimAction",
    "ReclaimReport",
    "Simulator",
    "SimEvent",
    "SimResult",
    "bytes_human",
]
