"""Exercise production deployment failures without contacting a server or Docker."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"


def msys_path(path: Path) -> str:
    """Convert a Windows path to Git Bash/MSYS format."""
    value = path.resolve().as_posix()
    return f"/{value[0].lower()}{value[2:]}" if len(value) > 2 and value[1] == ":" else value

def git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Deploy Test", "-c", "user.email=deploy@example.test", *args],
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()


@pytest.fixture
def deployment(tmp_path: Path) -> tuple[Path, Path, str, dict[str, str]]:
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    (remote / "release.txt").write_text("old")
    (remote / "Caddyfile").write_text("candidate config")
    (remote / "docker-compose.yml").write_text("image: x:${VOXBENTO_TAG:-local}\n")
    (remote / ".gitignore").write_text(".env\n")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "Old release")
    live = tmp_path / "live"
    git(tmp_path, "clone", str(remote), str(live))
    (live / ".env").write_text("SECRET_KEY=test-only\nVOXBENTO_TAG=oldtag\n")
    (remote / "release.txt").write_text("new")
    git(remote, "commit", "-am", "Candidate release")
    candidate = git(remote, "rev-parse", "HEAD")

    binaries = tmp_path / "bin"
    binaries.mkdir()
    stub = """#!/bin/sh
name=$(basename "$0")
printf '%s|%s|%s|%s\\n' "$name" "$*" "$PWD" "$(cat "$LIVE/release.txt")" >> "$CALLS"
case "$name:$*" in
  docker:*pull*) stage=pull ;;
  docker:*run*) stage=preflight
    test "$(cat release.txt)" = "${EXPECT_RELEASE:-new}" || exit 91
    test -f .env || exit 92 ;;
  sudo:*validate*) stage=caddy ;;
  sudo:install*) stage=install ;;
  sudo:mv*) stage=rename ;;
  sudo:*reload*) stage=reload ;;
  docker:*"volume inspect"*) exit 1 ;;
  curl:*)
    if [ "$FAIL_STAGE" = health ]; then printf 503; else printf 200; fi
    exit 0 ;;
  sleep:*)
    exit 0 ;;
  *) stage=other ;;
esac
if [ "$FAIL_STAGE" = "$stage" ]; then exit 42; fi
"""
    for command in ("docker", "sudo", "curl", "sleep"):
        executable = binaries / command
        executable.write_text(stub)
        executable.chmod(0o755)
    workflow = yaml.safe_load(WORKFLOW.read_text())
    script = workflow["jobs"]["deploy"]["steps"][1]["with"]["script"]
    old_cd = 'cd "${VOXBENTO_DIR:-$HOME/voxbento}"'
    assert old_cd in script
    script = script.replace(old_cd, f"cd {shlex.quote(msys_path(live))}")
    env = {
        "HOME": msys_path(tmp_path),
        "PATH": f"{msys_path(binaries)}:/mingw64/bin:/usr/bin:/bin",
        "LIVE": msys_path(live),
        "CALLS": msys_path(tmp_path / "calls"),
        "TMPDIR": msys_path(tmp_path),
        "FAIL_STAGE": "",
    }
    return live, tmp_path, candidate, {**env, "DEPLOY_SCRIPT": script}


def run_deployment(
    env: dict[str, str], stage: str
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash") or r"C:\Program Files\Git\bin\bash.exe"
    return subprocess.run(
        [
            bash,
            "-c",
            'export PATH="$TEST_PATH"; eval "$DEPLOY_SCRIPT"',
        ],
        env={**env, "FAIL_STAGE": stage, "TEST_PATH": env["PATH"]},
        capture_output=True,
        text=True,
        timeout=60,
    )

@pytest.mark.parametrize("stage", ["pull", "preflight", "caddy"])
def test_failed_preflight_leaves_live_release_untouched(
    deployment: tuple[Path, Path, str, dict[str, str]],
    stage: str,
) -> None:
    live, temporary, _, env = deployment
    old_commit = git(live, "rev-parse", "HEAD")
    result = run_deployment(env, stage)
    assert result.returncode == 42, result.stdout + result.stderr
    assert git(live, "rev-parse", "HEAD") == old_commit
    assert (live / "release.txt").read_text() == "old"
    calls = (temporary / "calls").read_text()
    assert " up " not in calls
    assert "sudo|cp " not in calls
    assert "image prune" not in calls
    assert not list(temporary.glob("voxbento-deploy.*"))
    assert len(git(live, "worktree", "list").splitlines()) == 1


def test_successful_deploy_uses_candidate_then_preserves_project_identity(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    live, temporary, candidate, env = deployment
    result = run_deployment(env, "")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(live, "rev-parse", "HEAD") == candidate
    calls = (temporary / "calls").read_text().splitlines()
    compose_calls = [call.split("|") for call in calls if "docker|compose " in call]
    assert compose_calls
    assert all(call[1].startswith("compose --project-name voxbento ") for call in compose_calls)
    preflight = next(call for call in compose_calls if " run " in call[1])
    assert preflight[2] != str(live)
    assert preflight[3] == "old"
    replace = next(call for call in compose_calls if " up " in call[1])
    assert "up -d --no-build --remove-orphans" in replace[1]
    assert replace[2:] == [msys_path(live), "new"]
    health = next(i for i, call in enumerate(calls) if call.startswith("curl|"))
    prune = next(i for i, call in enumerate(calls) if "image prune" in call)
    assert health < prune
    install = next(i for i, call in enumerate(calls) if call.startswith("sudo|install -m 644 "))
    rename = next(i for i, call in enumerate(calls) if call.startswith("sudo|mv -f "))
    reload = next(i for i, call in enumerate(calls) if call.startswith("sudo|systemctl reload caddy|"))
    up = next(i for i, call in enumerate(calls) if " up " in call)
    assert install < rename < reload < up
    assert "sudo|cp " not in "\n".join(calls)
    assert not list(temporary.glob("voxbento-deploy.*"))


@pytest.mark.parametrize("stage", ["install", "rename", "reload"])
def test_failed_caddy_install_stops_container_replacement(
    deployment: tuple[Path, Path, str, dict[str, str]],
    stage: str,
) -> None:
    _, temporary, _, env = deployment
    result = run_deployment(env, stage)
    assert result.returncode == 42, result.stdout + result.stderr
    calls = (temporary / "calls").read_text()
    assert " up " not in calls
    assert "image prune" not in calls
    if stage in {"install", "rename"}:
        assert "systemctl reload" not in calls
    assert not list(temporary.glob("voxbento-deploy.*"))


def test_unhealthy_replacement_retains_rollback_images(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    _, temporary, _, env = deployment
    result = run_deployment(env, "health")
    assert result.returncode == 1, result.stdout + result.stderr
    calls = (temporary / "calls").read_text()
    assert "logs portal --tail=50" in calls
    assert "image prune" not in calls
    assert not list(temporary.glob("voxbento-deploy.*"))


def test_portal_uses_image_code_and_keeps_persistent_data() -> None:
    portal = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["portal"]
    assert portal["volumes"] == ["portal-data:/data", "supertonic-cache:/root/.cache"]
    assert portal["env_file"] == [{"path": ".env", "required": False}]
    assert ".env" in (ROOT / ".dockerignore").read_text().splitlines()


def test_mediamtx_public_hosts_come_from_env_not_a_hardcoded_ip() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "MTX_WEBRTCADDITIONALHOSTS" in compose
    assert "${MEDIAMTX_PUBLIC_HOSTS:-${JVB_ADVERTISE_IPS:-127.0.0.1}}" in compose
    mediamtx = (ROOT / "mediamtx.yml").read_text()
    assert "100.56.6.172" not in mediamtx


def test_deploy_uses_home_directory_and_prunes_only_this_project() -> None:
    script = yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy"]["steps"][1]["with"]["script"]
    assert "/home/ubuntu" not in script
    assert 'cd "${VOXBENTO_DIR:-$HOME/voxbento}"' in script
    assert "docker image prune -f --filter label=com.docker.compose.project=voxbento" in script


def test_deploy_pulls_images_from_ghcr_and_never_builds_on_the_server() -> None:
    script = yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy"]["steps"][1]["with"]["script"]
    assert "compose build" not in script
    assert "compose pull $ours" in script
    assert "image_tag=$candidate_commit" in script
    assert 'set_image_tag "$deployment_dir/.env" "$image_tag"' in script


def test_successful_deploy_records_the_image_tag_in_the_live_env(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    live, _, candidate, env = deployment
    result = run_deployment(env, "")
    assert result.returncode == 0, result.stdout + result.stderr
    tags = [line for line in (live / ".env").read_text().splitlines() if line.startswith("VOXBENTO_TAG=")]
    assert tags == [f"VOXBENTO_TAG={candidate}"]


def test_failed_health_check_keeps_the_previous_image_tag(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    live, _, _, env = deployment
    result = run_deployment(env, "health")
    assert result.returncode == 1, result.stdout + result.stderr
    tags = [line for line in (live / ".env").read_text().splitlines() if line.startswith("VOXBENTO_TAG=")]
    assert tags == ["VOXBENTO_TAG=oldtag"]


def test_release_without_ghcr_images_is_refused(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    live, temporary, _, env = deployment
    remote = temporary / "remote"
    (remote / "docker-compose.yml").write_text("image: x\n")
    git(remote, "commit", "-am", "No image tag")
    result = run_deployment(env, "")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "predates GHCR image deploys" in result.stdout + result.stderr
    assert " up " not in (temporary / "calls").read_text()


def test_ci_builds_and_pushes_the_three_images_before_deploying() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert jobs["deploy"]["needs"] == "images"
    assert jobs["images"]["permissions"]["packages"] == "write"
    assert jobs["deploy"]["permissions"] == {"contents": "read", "packages": "read"}
    pushes = [s for s in jobs["images"]["steps"] if str(s.get("uses", "")).startswith("docker/build-push-action")]
    tags = {s["with"]["tags"] for s in pushes}
    sha = "${{ steps.commit.outputs.sha }}"
    assert tags == {
        f"ghcr.io/fossasia/voxbento-portal:{sha}",
        f"ghcr.io/fossasia/voxbento-floor-bot:{sha}",
        f"ghcr.io/fossasia/voxbento-program-relay:{sha}",
    }
    assert all(s["with"]["push"] is True for s in pushes)
    assert all("existing.outputs[" in s["if"] and "!= 'true'" in s["if"] for s in pushes)


def test_only_upstream_pushes_to_main_reach_the_privileged_build() -> None:
    condition = yaml.safe_load(WORKFLOW.read_text())["jobs"]["images"]["if"]
    for required in (
        "github.repository == 'fossasia/voxbento'",
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.head_branch == 'main'",
        "github.event.workflow_run.head_repository.full_name == 'fossasia/voxbento'",
    ):
        assert required in condition


def test_checkout_does_not_keep_credentials_and_git_stays_out_of_images() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["images"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False
    assert ".git" in (ROOT / ".dockerignore").read_text().splitlines()


def test_stale_workflow_runs_do_not_deploy() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    resolve = next(s for s in jobs["images"]["steps"] if s.get("id") == "commit")
    assert "no longer the latest main commit" in resolve["run"]
    assert "needs.images.outputs.stale != 'true'" in jobs["deploy"]["if"]


def test_compose_services_name_their_ghcr_images() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    relay = yaml.safe_load((ROOT / "docker-compose.relay.yml").read_text())["services"]
    for service, name in (
        (services["portal"], "voxbento-portal"),
        (services["floor-bot"], "voxbento-floor-bot"),
        (relay["program-relay"], "voxbento-program-relay"),
    ):
        assert service["image"] == f"${{VOXBENTO_REGISTRY:-ghcr.io/fossasia}}/{name}:${{VOXBENTO_TAG:-local}}"
        assert "build" in service


def test_rollback_checks_out_the_selected_commit_exactly(
    deployment: tuple[Path, Path, str, dict[str, str]],
) -> None:
    live, _, candidate, env = deployment
    old = git(live, "rev-parse", "HEAD")
    result = run_deployment({**env, "DEPLOY_COMMIT": old, "EXPECT_RELEASE": "old"}, "")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(live, "rev-parse", "HEAD") == old
    assert (live / "release.txt").read_text() == "old"
    tags = [line for line in (live / ".env").read_text().splitlines() if line.startswith("VOXBENTO_TAG=")]
    assert tags == [f"VOXBENTO_TAG={old}"]
    assert old != candidate


def test_manual_run_can_build_images_without_deploying() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    deploy_input = workflow[True]["workflow_dispatch"]["inputs"]["deploy"]
    assert deploy_input["default"] is True
    condition = workflow["jobs"]["deploy"]["if"]
    assert "inputs.deploy" in condition
    assert "needs.images.outputs.stale != 'true'" in condition
