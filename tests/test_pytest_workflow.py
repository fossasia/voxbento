"""Regression checks for the CI shard runner and scheduled timing refresh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_duration_refresh_breaks_ties_by_pytest_item_name(tmp_path):
    # CI places tmp_path inside the checkout. Give the nested pytest run its
    # own root so its node IDs match the tests/... keys in the timing files.
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    fresh = {}
    # File order is a,c,b,d. Pytest's item order for equal weights is a,b,c,d,
    # which puts both expensive tests in the first group.
    for module, names in [("test_one", "ac"), ("test_two", "bd")]:
        path = tests / f"{module}.py"
        path.write_text("".join(f"def test_{name}(): pass\n" for name in names))
        for name in names:
            fresh[f"tests/{path.name}::test_{name}"] = 20 if name in "ac" else 1
    (tmp_path / "old.json").write_text("{}")
    (tmp_path / "fresh.json").write_text(json.dumps(fresh))
    result = subprocess.run(
        [sys.executable, ROOT / ".github/scripts/duration-gain.py", "old.json", "fresh.json", "2"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert "committed timings 40.0s, with refreshed timings 21.0s" in result.stdout
    assert "refresh=true" in result.stdout


@pytest.mark.parametrize("failure", ["none", "1", "7", "13"])
def test_shard_runner_streams_output_and_propagates_failures(tmp_path, failure):
    workflow = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
    job = workflow["jobs"]["pytest-shard"]
    step = next(step for step in job["steps"] if step.get("name") == "Run duration-balanced tests")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "tracked").touch()
    subprocess.run(["git", "add", "tracked"], cwd=tmp_path, check=True)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        """#!/bin/bash
set -eu
while [[ $1 != --group ]]; do shift; done
group=$2
[[ -f tracked && $PWD == "$RUNNER_TEMP/pytest-$group" && $TMPDIR == "$PWD/tmp" ]]
if [[ $group == 1 ]]; then
  # Wait for the other worker's output to reach the job before exiting.
  for ((i=0; i<200; i++)); do
    if grep -Fq '[group 7] done' "$RUNNER_TEMP/output"; then break; fi
    sleep 0.05
  done
  grep -Fq '[group 7] done' "$RUNNER_TEMP/output"
fi
echo done
[[ $group != "$FAILURE" ]]
"""
    )
    python.chmod(0o755)
    output = tmp_path / "output"
    env = dict(os.environ, GITHUB_WORKSPACE=str(tmp_path), RUNNER_TEMP=str(tmp_path), FAILURE=failure)
    shards = job["strategy"]["matrix"]["group"] if failure == "none" else [1]
    with output.open("w") as log:
        for shard in shards:
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", step["run"]],
                cwd=tmp_path,
                env={**env, "SHARD": str(shard)},
                stdout=log,
                timeout=30,
            )
            assert result.returncode == (0 if failure == "none" else 1)
    expected = range(1, 19) if failure == "none" else (1, 7, 13)
    assert sorted(output.read_text().splitlines()) == sorted(f"[group {n}] done" for n in expected)
