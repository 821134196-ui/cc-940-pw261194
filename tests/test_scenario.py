"""Tests for JSON scenario parsing and end-to-end CLI-path runs."""

import json
import tempfile
import unittest
from pathlib import Path

from disksim.disk.model import bytes_human
from disksim.sim.scenario import (
    parse_size,
    parse_threshold,
    run_scenario,
)


class SizeParsingTests(unittest.TestCase):
    def test_byte_units(self) -> None:
        self.assertEqual(parse_size("100B"), 100)
        self.assertEqual(parse_size("1KiB"), 1024)
        self.assertEqual(parse_size("1MiB"), 1024 ** 2)
        self.assertEqual(parse_size("2GiB"), 2 * 1024 ** 3)
        self.assertEqual(parse_size(512), 512)

    def test_decimal_units(self) -> None:
        self.assertEqual(parse_size("1MB"), 1000 ** 2)
        self.assertEqual(parse_size("1.5KiB"), 1536)

    def test_threshold_percent_and_absolute(self) -> None:
        self.assertAlmostEqual(parse_threshold("15%"), 0.15)
        self.assertEqual(parse_threshold("1GiB"), 1024 ** 3)


class ScenarioRunTests(unittest.TestCase):
    SCENARIO = {
        "disk": {"capacity": "1000B", "reserved": 0},
        "thresholds": {"hard_available": 100, "reclaim_goal": 200},
        "images": [
            {"name": "base:1", "layers": [
                {"digest": "b", "size": 300}]},
            {"name": "app:1", "layers": [
                {"digest": "b", "size": 300},
                {"digest": "a", "size": 200}]},
        ],
        "pods": [
            {"uid": "p1", "name": "app", "eviction_rank": 0,
             "containers": [
                 {"name": "c", "image": "app:1",
                  "writable_size": 100}]},
        ],
        "events": [
            {"tick": 0, "kind": "grow", "uid": "p1",
             "delta": 250, "optional": False},
        ],
    }

    def test_end_to_end_reclaims_to_goal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scenario.json"
            path.write_text(json.dumps(self.SCENARIO))
            simulator = run_scenario(path)
            # image_used = 300 + 200 = 500 (shared base counted once),
            # pod = 100; initial free = 400.
            self.assertEqual(simulator.disk.image_used, 500)
            result = simulator.run()
            # grow pushes free to 150 (below goal 200, above hard 100):
            # base:1 is unused but reclaims nothing (base still pinned by
            # app:1 and the pod), so no GC action; one eviction frees only
            # the pod's 350 local bytes (100 writable + 250 growth) -- every
            # image layer keeps its image-tag reference and stays on disk.
            self.assertTrue(result.final_probe.shortfall_to_goal == 0)
            self.assertEqual(result.eviction_ticks, 1)
            self.assertEqual(len(result.actions), 1)
            self.assertEqual(result.actions[0].freed_bytes, 350)
            self.assertEqual(result.actions[0].logical_bytes, 350)
            self.assertNotIn("p1", simulator.disk.pods)
            # All image layers survive: tags still reference them.
            self.assertEqual(simulator.disk.image_used, 500)
            self.assertEqual(simulator.disk.layer_refcount("b"), 2)
            self.assertEqual(simulator.disk.layer_refcount("a"), 1)

    def test_optional_pull_failure_is_contained(self) -> None:
        scenario = dict(self.SCENARIO)
        scenario["events"] = [
            {"tick": 0, "kind": "pull", "image": "huge:1",
             "optional": True,
             "image_spec": {"name": "huge:1", "layers": [
                 {"digest": "h", "size": 900}]}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scenario.json"
            path.write_text(json.dumps(scenario))
            simulator = run_scenario(path)
            result = simulator.run()  # must not raise
            self.assertFalse(result.records[0].events[0].applied)
            self.assertIn("cannot pull", result.records[0].events[0].note)

    def test_human_rendering(self) -> None:
        self.assertEqual(bytes_human(0), "0B")
        self.assertEqual(bytes_human(1024), "1.0KiB")
        self.assertEqual(bytes_human(5 * 1024 ** 3), "5.0GiB")


if __name__ == "__main__":
    unittest.main()
