"""Check that every workflow_run trigger names a workflow that exists."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def workflow_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def watched_workflows(workflow: dict) -> list[str]:
    # PyYAML reads the bare `on:` key as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    if not isinstance(triggers, dict):
        return []
    workflow_run = triggers.get("workflow_run") or {}
    return list(workflow_run.get("workflows", []))


WORKFLOW_NAMES = {load(path).get("name") for path in workflow_files()}
WATCHERS = [path for path in workflow_files() if watched_workflows(load(path))]


def test_some_workflows_use_workflow_run():
    assert WATCHERS


@pytest.mark.parametrize("path", WATCHERS, ids=lambda path: path.name)
def test_workflow_run_names_match_existing_workflows(path: Path):
    missing = [name for name in watched_workflows(load(path)) if name not in WORKFLOW_NAMES]
    assert not missing, f"{path.name} watches workflows that don't exist: {missing}"
