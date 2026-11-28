"""Build simulation objects from a plain JSON scenario.

Scenario schema (all sizes in bytes unless a ``"unit"`` of KiB/MiB/GiB is
given on the disk)::

    {
      "disk": {"capacity": "20GiB", "reserved": "1GiB"},
      "thresholds": {"hard_available": "15%", "reclaim_goal": "20%"},
      "images": [
        {"name": "base:1", "layers": [{"digest": "l-base", "size": "400MiB"}]},
        {"name": "app:1",  "layers": [{"digest": "l-base", "size": "400MiB"},
                                      {"digest": "l-app",  "size": "120MiB"}],
         "pinned": false}
      ],
      "pods": [
        {"uid": "p-1", "name": "web", "namespace": "prod",
         "eviction_rank": 0, "daemonset": false,
         "containers": [{"name": "c", "image": "app:1",
                         "writable_size": "50MiB"}],
         "ephemeral_usage": "10MiB"}
      ],
      "events": [
        {"tick": 0, "kind": "pull", "image": "new:1", "optional": true},
        {"tick": 1, "kind": "grow", "uid": "p-1", "delta": "200MiB"}
      ]
    }

Only objects referenced at parse time need to exist: images used by initial
pods must appear in ``images``; images referenced by ``pull`` events may be
defined inline or in the same image list.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..disk.model import Container, Disk, Image, Layer, Pod
from ..disk.probe import DiskProbe, Thresholds
from ..sim.simulator import SimEvent, Simulator

_UNITS = {
    "B": 1,
    "KIB": 1024, "K": 1024, "KB": 1000,
    "MIB": 1024 ** 2, "M": 1024 ** 2, "MB": 1000 ** 2,
    "GIB": 1024 ** 3, "G": 1024 ** 3, "GB": 1000 ** 3,
    "TIB": 1024 ** 4, "T": 1024 ** 4, "TB": 1000 ** 4,
}


def parse_size(value: Any) -> int:
    """Parse ``"1.5GiB"`` / ``"15%"``-free callers handle percent / bytes."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().upper()
    for suffix in sorted(_UNITS, key=len, reverse=True):
        if text.endswith(suffix):
            number = text[: -len(suffix)].strip()
            return int(float(number) * _UNITS[suffix])
    return int(float(text))


def parse_threshold(value: Any) -> float:
    """Percent strings become fractions (0.15); sizes become byte counts."""
    if isinstance(value, str) and value.strip().endswith("%"):
        return float(value.strip().rstrip("%")) / 100.0
    return float(parse_size(value))


def _build_image(spec: Dict[str, Any]) -> Image:
    layers = [
        Layer(digest=layer_spec["digest"], size=parse_size(layer_spec["size"]))
        for layer_spec in spec["layers"]
    ]
    return Image(
        name=spec["name"],
        layers=layers,
        pinned=bool(spec.get("pinned", False)),
    )


def load_scenario(path: str | Path) -> Tuple[Disk, DiskProbe, List[SimEvent], int]:
    """Parse a scenario file into ready-to-run simulation inputs."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    disk_spec = data["disk"]
    disk = Disk(
        capacity=parse_size(disk_spec["capacity"]),
        reserved=parse_size(disk_spec.get("reserved", 0)),
    )

    image_specs = {spec["name"]: spec for spec in data.get("images", [])}
    images: Dict[str, Image] = {}

    def get_image(name: str) -> Image:
        if name not in images:
            if name not in image_specs:
                raise KeyError(f"scenario references undefined image {name!r}")
            images[name] = _build_image(image_specs[name])
        return images[name]

    for spec in data.get("images", []):
        get_image(spec["name"])

    # Initial images land on disk first; pulls naturally dedupe shared layers.
    for image in images.values():
        disk.pull(image)

    for pod_spec in data.get("pods", []):
        containers = [
            Container(
                name=container_spec["name"],
                image_name=container_spec["image"],
                writable_size=parse_size(container_spec.get("writable_size", 0)),
                runtime_growth=parse_size(container_spec.get("runtime_growth", 0)),
            )
            for container_spec in pod_spec.get("containers", [])
        ]
        disk.add_pod(
            Pod(
                uid=pod_spec["uid"],
                name=pod_spec["name"],
                namespace=pod_spec.get("namespace", "default"),
                containers=containers,
                ephemeral_usage=parse_size(pod_spec.get("ephemeral_usage", 0)),
                eviction_rank=int(pod_spec.get("eviction_rank", 0)),
                daemonset=bool(pod_spec.get("daemonset", False)),
            )
        )

    threshold_spec = data.get("thresholds", {})
    thresholds = Thresholds(
        hard_available=parse_threshold(
            threshold_spec.get("hard_available", 0.15)
        ),
        reclaim_goal=parse_threshold(threshold_spec.get("reclaim_goal", 0.20)),
    )
    probe = DiskProbe(thresholds)

    events: List[SimEvent] = []
    for event_spec in data.get("events", []):
        kind = event_spec["kind"]
        payload: Dict[str, Any]
        if kind == "pull":
            image_name = event_spec["image"]
            if image_name in images:
                payload = {"image": images[image_name]}
            elif "image_spec" in event_spec:
                inline = _build_image(event_spec["image_spec"])
                images[inline.name] = inline
                payload = {"image": inline}
            else:
                raise KeyError(
                    f"pull event for {image_name!r} has no matching image"
                )
        elif kind == "add_pod":
            raise NotImplementedError(
                "initial pods belong in 'pods'; inline add_pod is not parsed"
            )
        elif kind == "grow":
            payload = {
                "uid": event_spec["uid"],
                "delta": parse_size(event_spec["delta"]),
            }
        else:
            raise ValueError(f"unknown event kind {kind!r}")
        events.append(
            SimEvent(
                tick=int(event_spec["tick"]),
                kind=kind,
                payload=payload,
                optional=bool(event_spec.get("optional", False)),
            )
        )

    max_ticks = int(
        data.get("max_ticks", (max((e.tick for e in events), default=-1) + 1))
    )
    return disk, probe, events, max_ticks


def run_scenario(path: str | Path) -> Simulator:
    disk, probe, events, max_ticks = load_scenario(path)
    return Simulator(disk, events, probe, max_ticks=max_ticks)
