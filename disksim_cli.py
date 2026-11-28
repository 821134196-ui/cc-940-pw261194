#!/usr/bin/env python3
"""Command-line entry point: run a disk-pressure scenario and print a timeline.

Usage:
    python3 -I disksim_cli.py scenarios/node_pressure.json
    python3 -I disksim_cli.py scenarios/node_pressure.json --summary
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from disksim.disk.model import bytes_human  # noqa: E402
from disksim.sim.scenario import run_scenario  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Simulate kubelet disk GC/eviction against a JSON scenario."
    )
    parser.add_argument("scenario", type=Path, help="path to a scenario JSON file")
    parser.add_argument(
        "--summary", action="store_true",
        help="print only the final summary, not the per-tick timeline",
    )
    args = parser.parse_args()

    if not args.scenario.is_file():
        parser.error(f"scenario file not found: {args.scenario}")

    simulator = run_scenario(args.scenario)
    result = simulator.run()

    print(f"scenario: {args.scenario}")
    if not args.summary:
        print(result.timeline())
    else:
        final = result.final_probe
        print(
            f"pressure_ticks={result.pressure_ticks} "
            f"eviction_ticks={result.eviction_ticks} "
            f"actions={len(result.actions)} "
            f"reclaimed={bytes_human(result.total_freed)} "
            f"final_state={final.state.value} "
            f"free={bytes_human(final.snapshot.available)}/"
            f"{bytes_human(final.snapshot.capacity)}"
        )
        for action in result.actions:
            print("  " + action.describe())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
