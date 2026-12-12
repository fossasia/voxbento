"""Check that every workflow_run trigger names a workflow that exists."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def workflow_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def workflow_name(path: Path, workflow) -> str:
    # GitHub names a workflow without `name:` after its path in the repo.
    if isinstance(workflow, dict) and workflow.get("name"):
        return workflow["name"]
    return path.relative_to(ROOT).as_posix()


def watched_workflows(workflow) -> list[str]:
    if not isinstance(workflow, dict):
        return []
    # PyYAML reads the bare `on:` key as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    if not isinstance(triggers, dict):
        return []
    workflow_run = triggers.get("workflow_run")
    if not isinstance(workflow_run, dict):
        return []
    return list(workflow_run.get("workflows") or [])


WORKFLOW_NAMES = {workflow_name(path, load(path)) for path in workflow_files()}
WATCHERS = [path for path in workflow_files() if watched_workflows(load(path))]


def test_some_workflows_use_workflow_run():
    assert WATCHERS


@pytest.mark.parametrize("path", WATCHERS, ids=lambda path: path.name)
def test_workflow_run_names_match_existing_workflows(path: Path):
    missing = [name for name in watched_workflows(load(path)) if name not in WORKFLOW_NAMES]
    assert not missing, f"{path.name} watches workflows that don't exist: {missing}"


def test_unnamed_workflow_is_known_by_its_path():
    path = WORKFLOWS / "unnamed.yml"
    assert workflow_name(path, {"on": "push"}) == ".github/workflows/unnamed.yml"
    assert workflow_name(path, {"name": "Named"}) == "Named"


@pytest.mark.parametrize(
    "workflow", [None, [], "text", {"on": {"workflow_run": None}}, {"on": {"workflow_run": ["CI"]}}]
)
def test_odd_shapes_have_no_watched_workflows(workflow):
    assert watched_workflows(workflow) == []


@pytest.mark.parametrize("path", workflow_files(), ids=lambda path: path.name)
def test_workflow_files_are_mappings(path: Path):
    assert isinstance(load(path), dict), f"{path.name} is not a YAML mapping"
