"""Estimate both shard layouts using times from the same fresh run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from pytest_split.algorithms import Algorithms


class Collection:
    # least_duration breaks ties using str(item), which a node ID cannot reproduce.
    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.items = session.items


def main(old_path: str, fresh_path: str, count: str) -> None:
    old = json.loads(Path(old_path).read_text())
    fresh = json.loads(Path(fresh_path).read_text())
    collection = Collection()
    result = pytest.main(["tests/", "--collect-only", "-qq", "-p", "no:warnings"], plugins=[collection])
    if result != pytest.ExitCode.OK or not fresh:
        raise SystemExit("Failed to collect tests or missing timing measurements")

    def slowest(weights: dict[str, float]) -> float:
        shards = Algorithms.least_duration.value(int(count), collection.items, weights)
        return max(sum(fresh.get(item.nodeid, 0) for item in shard.selected) for shard in shards)

    before = slowest(old)
    after = slowest(fresh)
    print(f"Predicted longest shard with committed timings {before:.1f}s, with refreshed timings {after:.1f}s.")
    print(f"refresh={'true' if before - after >= 10 else 'false'}")


if __name__ == "__main__":
    main(*sys.argv[1:])
