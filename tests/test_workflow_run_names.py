"""Ensure every workflow_run trigger references an existing workflow name."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS_DIR = Path(__file__).parents[1] / ".github" / "workflows"


def test_workflow_run_names_match_existing_workflows() -> None:
    parsed: dict[str, dict] = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.y*ml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            parsed[path.name] = data

    workflow_names = {
        data["name"] for data in parsed.values() if isinstance(data.get("name"), str)
    }

    missing: list[str] = []
    for filename, data in parsed.items():
        # PyYAML parses an unquoted `on:` key as boolean True under YAML 1.1.
        triggers = data.get("on")
        if triggers is None:
            triggers = data.get(True)
        if not isinstance(triggers, dict):
            continue
        workflow_run = triggers.get("workflow_run")
        if not isinstance(workflow_run, dict):
            continue
        for watched in workflow_run.get("workflows") or []:
            if watched not in workflow_names:
                missing.append(f"{filename}: {watched!r}")

    assert not missing, f"workflow_run references unknown workflow(s): {missing}"
