"""Production deploy (scripts/deploy.sh and deploy.yml) without a server or Docker.

The deploy script runs for real against real Git repositories. Docker, sudo, curl
and sleep are stubs that record every call and emulate just enough state: ``up``
starts the image named by VOXBENTO_TAG in .env, and /healthz answers from that image.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
DEPLOY = ROOT / "scripts" / "deploy.sh"
PREFIX = "ghcr.io/fossasia/voxbento"

DOCKER = r"""#!/usr/bin/env bash
state=$STUB_STATE
printf 'docker|%s|%s\n' "$*" "$PWD" >> "$CALLS"
fail() { [ "${FAIL_STAGE:-}" = "$1" ]; }
count() { n=$(( $(cat "$state/$1" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$state/$1"; echo "$n"; }
tag_in_env() { sed -n 's/^VOXBENTO_TAG=//p' .env | tail -n 1; }
args="$*"
case "$args" in
  "compose --project-name voxbento ps -q --status running portal")
    [ -f "$state/portal" ] && cat "$state/portal"; exit 0 ;;
  "compose --project-name voxbento ps -q portal")
    [ -f "$state/portal" ] && cat "$state/portal"; exit 0 ;;
  "inspect -f {{.Image}} "*) cat "$state/image"; exit 0 ;;
  "compose --project-name voxbento exec -T portal .venv/bin/python - live-booths")
    cat > /dev/null
    n=$(count live)
    fail live && exit 1
    var=LIVE_$n; echo "${!var:-{\"live\": []\}}"; exit 0 ;;
  "login "*)
    cat > "$state/login-stdin"
    echo "$DOCKER_CONFIG" > "$state/docker-config"
    fail login && exit 1; exit 0 ;;
  "pull -q "*)
    fail pull && exit 1; exit 0 ;;
  "image inspect -f {{index .Config.Labels \"org.opencontainers.image.revision\"}} "*)
    if [ -n "${LABEL:-}" ]; then echo "$LABEL"; else echo "${args##*:}"; fi; exit 0 ;;
  "image inspect -f {{.Id}} "*) echo "img-${args##*:}"; exit 0 ;;
  "compose --project-name voxbento pull -q") fail compose-pull && exit 1; exit 0 ;;
  "compose --project-name voxbento run --rm --no-deps portal uv run python -c "*)
    test "$(tag_in_env)" = "$TARGET" || exit 93
    fail preflight && exit 42; exit 0 ;;
  "compose --project-name voxbento run --rm --no-deps -T portal .venv/bin/python - schema")
    cat > /dev/null
    n=$(count schema)
    var=SCHEMA_$n; out=${!var:-'{"current": "053", "head": "053", "known": true}'}
    echo "$out"
    case "$out" in *'"known": false'*) exit 3 ;; esac
    exit 0 ;;
  "compose --project-name voxbento run --rm --no-deps -T -v "*":/backup portal .venv/bin/python - backup "*)
    cat > /dev/null
    fail backup && { echo '{"error": "disk full"}'; exit 4; }
    if [ -n "${NO_BACKUP:-}" ]; then echo '{"backup": null, "reason": "no database yet"}'; exit 0; fi
    dir=${args#*-T -v }; dir=${dir%%:/backup*}
    name=${args#* backup /backup/}; name=${name%% *}
    touch "$dir/$name"; echo "{\"backup\": \"/backup/$name\"}"; exit 0 ;;
  "compose --project-name voxbento run --rm --no-deps -T -v "*":/backup:ro portal .venv/bin/python - restore "*)
    cat > /dev/null
    fail restore && exit 4; exit 0 ;;
  "compose --project-name voxbento config --services") echo "${SERVICES:-portal}"; exit 0 ;;
  "compose --project-name voxbento config") if [ -n "${CONFIG_FILE:-}" ]; then echo "$(<"$CONFIG_FILE")"; else echo "${CONFIG:-services: {}}"; fi; exit 0 ;;
  "ps -q --filter label=com.docker.compose.project=voxbento --filter label=com.docker.compose.service=program-relay")
    echo "${RELAY_RUNNING:-}"; exit 0 ;;
  "ps -q --filter label=com.docker.compose.project=voxbento --filter label=com.docker.compose.service=mediamtx --filter publish=1936")
    echo "${RTMPS_OPEN:-}"; exit 0 ;;
  "compose --project-name voxbento up -d --no-build --remove-orphans")
    n=$(count up)
    fail "up$n" && exit 1
    tag=$(tag_in_env)
    echo "cid" > "$state/portal"
    echo "img-${tag:-built}" > "$state/image"; exit 0 ;;
  "compose --project-name voxbento stop portal") exit 0 ;;
  "compose --project-name voxbento logs portal --tail=80") echo "portal logs"; exit 0 ;;
  "image ls --format {{.Tag}} "*) printf '%s\n' ${IMAGE_TAGS:-}; exit 0 ;;
  "image rm "*) exit 0 ;;
  "image prune "*) exit 0 ;;
  "volume inspect "*) case " ${LEGACY_VOLUMES:-} " in *" ${args#volume inspect } "*) exit 0 ;; esac; exit 1 ;;
  "volume rm "*) case " ${BUSY_VOLUMES:-} " in *" ${args#volume rm } "*) exit 1 ;; esac; exit 0 ;;
  "compose --project-name voxbento ps") exit 0 ;;
esac
echo "unexpected docker call: $args" >&2
exit 97
"""

SUDO = r"""#!/usr/bin/env bash
printf 'sudo|%s|%s\n' "$*" "$PWD" >> "$CALLS"
case "$*" in
  *validate*) stage=caddy ;;
  install*) stage=install ;;
  mv*) stage=rename ;;
  *reload*) stage=reload ;;
esac
n=$(( $(cat "$STUB_STATE/sudo-$stage" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STUB_STATE/sudo-$stage"
if [ "${FAIL_STAGE:-}" = "$stage" ] || [ "${FAIL_STAGE:-}" = "$stage$n" ]; then exit 42; fi
"""

CURL = r"""#!/usr/bin/env bash
printf 'curl|%s\n' "$*" >> "$CALLS"
image=$(cat "$STUB_STATE/image" 2>/dev/null)
# Like curl -w '%{http_code}' when nothing listens yet.
case " ${REFUSED:-} " in *" $image "*) printf 000; exit 7 ;; esac
case " ${UNHEALTHY:-} " in *" $image "*) printf 503 ;; *) printf 200 ;; esac
"""


def git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Deploy Test", "-c", "user.email=deploy@example.test", *args],
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()


class Server:
    """A fake server: real Git checkout, stubbed Docker and Caddy."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        remote = tmp_path / "remote"
        remote.mkdir()
        git(remote, "init", "-b", "main")
        (remote / "release.txt").write_text("old")
        (remote / "Caddyfile").write_text("old config")
        (remote / ".gitignore").write_text(".env\n")
        git(remote, "add", ".")
        git(remote, "commit", "-m", "Old release")
        self.old = git(remote, "rev-parse", "HEAD")
        self.live = tmp_path / "voxbento"
        git(tmp_path, "clone", "-q", str(remote), str(self.live))
        (self.live / ".env").write_text(
            f"SECRET_KEY=test-only\nVOXBENTO_TAG={self.old}\nVOXBENTO_IMAGE_PREFIX={PREFIX}\n"
        )
        (self.live / ".env").chmod(0o600)
        (remote / "release.txt").write_text("new")
        (remote / "Caddyfile").write_text("new config")
        git(remote, "commit", "-qam", "Candidate release")
        self.new = git(remote, "rev-parse", "HEAD")
        self.state = tmp_path / "stub"
        self.state.mkdir()
        # The old release is running.
        (self.state / "portal").write_text("cid\n")
        (self.state / "image").write_text(f"img-{self.old}\n")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in (("docker", DOCKER), ("sudo", SUDO), ("curl", CURL), ("sleep", "#!/bin/sh\n")):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.run_dir = tmp_path / "voxbento-deploy" / "runs" / "1-1"
        self.run_dir.mkdir(parents=True)
        self.calls_file = tmp_path / "calls"
        self.env = {
            "HOME": str(tmp_path),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CALLS": str(self.calls_file),
            "STUB_STATE": str(self.state),
            "TMPDIR": str(tmp_path),
            "TARGET": self.new,
            "VOXBENTO_IMAGE_PREFIX": PREFIX,
        }

    def deploy(self, target: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(DEPLOY), self.new if target is None else target],
            cwd=self.run_dir,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    @property
    def calls(self) -> list[str]:
        return self.calls_file.read_text().splitlines() if self.calls_file.exists() else []

    def index(self, fragment: str) -> int:
        return next(i for i, call in enumerate(self.calls) if fragment in call)

    def head(self) -> str:
        return git(self.live, "rev-parse", "HEAD")

    def env_file(self) -> str:
        return (self.live / ".env").read_text()

    @property
    def backups(self) -> list[str]:
        return sorted(p.name for p in (self.tmp / "voxbento-deploy" / "backups").glob("*.db"))

    def assert_clean(self) -> None:
        assert not list(self.tmp.glob("voxbento-deploy.*"))
        assert not list(self.tmp.glob("voxbento-docker.*"))
        assert not (self.tmp / "voxbento-deploy" / "lock").exists()
        assert len(git(self.live, "worktree", "list").splitlines()) == 1

    def assert_untouched(self) -> None:
        assert self.head() == self.old
        assert (self.live / "release.txt").read_text() == "old"
        assert f"VOXBENTO_TAG={self.old}" in self.env_file()
        assert not any(" up " in call for call in self.calls)
        assert not any(call.startswith("sudo|install") for call in self.calls)
        assert not any("image prune" in call for call in self.calls)
        self.assert_clean()


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_successful_deploy_pulls_checks_backs_up_then_switches(server: Server) -> None:
    result = server.deploy()
    assert result.returncode == 0, output(result)
    assert server.head() == server.new
    assert (server.live / "release.txt").read_text() == "new"
    env_file = server.env_file()
    assert env_file.startswith("SECRET_KEY=test-only\n")
    assert env_file.count("VOXBENTO_TAG=") == 1 and f"VOXBENTO_TAG={server.new}\n" in env_file
    assert env_file.count("VOXBENTO_IMAGE_PREFIX=") == 1
    assert (server.live / ".env").stat().st_mode & 0o777 == 0o600
    assert (server.state / "image").read_text().strip() == f"img-{server.new}"

    calls = server.calls
    compose = [call for call in calls if call.startswith("docker|compose ")]
    assert all(call.startswith("docker|compose --project-name voxbento ") for call in compose)
    for service in ("portal", "floor-bot", "program-relay"):
        assert f"docker|pull -q {PREFIX}-{service}:{server.new}|" in "\n".join(calls) + "|"
    # Checks run in the candidate checkout, never the live one.
    preflight = next(call.split("|") for call in calls if "uv run python -c" in call)
    assert preflight[2] != str(server.live)
    schema = next(call.split("|") for call in calls if " - schema" in call)
    assert schema[2] == preflight[2]
    order = [
        server.index("live-booths"),
        server.index("docker|pull -q"),
        server.index("compose --project-name voxbento pull -q"),
        server.index("uv run python -c"),
        server.index(" - schema"),
        server.index("sudo|caddy validate"),
        max(i for i, call in enumerate(calls) if "live-booths" in call),
        server.index(" - backup "),
        server.index("sudo|install -m 644 Caddyfile /etc/caddy/Caddyfile.next"),
        server.index("sudo|mv -f /etc/caddy/Caddyfile.next /etc/caddy/Caddyfile"),
        server.index("sudo|systemctl reload caddy"),
        server.index(" up -d --no-build --remove-orphans"),
        server.index("curl|"),
        server.index("image prune"),
    ]
    assert order == sorted(order), calls
    assert sum("live-booths" in call for call in calls) == 2
    up = next(call.split("|") for call in calls if " up " in call)
    assert up[2] == str(server.live)
    assert not any(" build" in call for call in compose)
    assert len(server.backups) == 1 and server.backups[0].startswith("pre-deploy-")
    assert server.backups[0].endswith(f"-{server.old[:12]}.db")
    history = (server.tmp / "voxbento-deploy" / "history").read_text()
    assert history == f"{server.new}\n"
    assert "login" not in "\n".join(calls)
    server.assert_clean()


def test_registry_token_is_used_once_and_never_stored(server: Server) -> None:
    token = server.run_dir / "ghcr-token"
    token.write_text("ghs_short_lived")
    result = server.deploy(GHCR_TOKEN_FILE="ghcr-token", GHCR_USER="fossasia")
    assert result.returncode == 0, output(result)
    assert not token.exists()
    assert (server.state / "login-stdin").read_text() == "ghs_short_lived\n"
    assert "docker|login -u fossasia --password-stdin ghcr.io|" in "\n".join(server.calls)
    config = Path((server.state / "docker-config").read_text().strip())
    assert config.parent == server.tmp and not config.exists()
    server.assert_clean()


def test_failed_registry_login_stops_before_pulling(server: Server) -> None:
    token = server.run_dir / "ghcr-token"
    token.write_text("bad")
    result = server.deploy(GHCR_TOKEN_FILE=str(token), FAIL_STAGE="login")
    assert result.returncode == 1
    assert "registry login failed" in result.stderr
    assert not token.exists()
    assert not any("pull" in call for call in server.calls)
    server.assert_untouched()


def test_token_file_is_deleted_even_when_the_deploy_stops_early(server: Server) -> None:
    token = server.run_dir / "ghcr-token"
    token.write_text("t")
    result = server.deploy("not-a-sha", GHCR_TOKEN_FILE=str(token))
    assert result.returncode == 1
    assert not token.exists()


@pytest.mark.parametrize(
    ("target", "env", "message"),
    [
        ("abc123", {}, "usage: deploy.sh"),
        ("", {}, "usage: deploy.sh"),
        (None, {"VOXBENTO_IMAGE_PREFIX": ""}, "VOXBENTO_IMAGE_PREFIX is missing"),
        (None, {"VOXBENTO_IMAGE_PREFIX": "ghcr.io/Fossasia/x"}, "invalid"),
        (None, {"VOXBENTO_IMAGE_PREFIX": "ghcr.io/x y"}, "invalid"),
        ("f" * 40, {}, "is not in origin"),
    ],
)
def test_bad_input_is_refused_before_anything_changes(
    server: Server, target: str | None, env: dict[str, str], message: str
) -> None:
    result = server.deploy(target, **env)
    assert result.returncode == 1
    assert message in result.stderr
    assert not any("pull" in call for call in server.calls)
    server.assert_untouched()


def test_local_changes_in_the_live_checkout_stop_the_deploy(server: Server) -> None:
    (server.live / "release.txt").write_text("edited on the server")
    result = server.deploy()
    assert result.returncode == 1
    assert "local changes" in result.stderr
    assert server.head() == server.old


def test_live_booths_freeze_the_deploy(server: Server) -> None:
    result = server.deploy(LIVE_1='{"live": ["fossasia-1/de", "fossasia-1/fr"]}')
    assert result.returncode == 1
    assert "booths are live (fossasia-1/de fossasia-1/fr)" in result.stderr
    assert not any("pull" in call for call in server.calls)
    server.assert_untouched()


def test_a_booth_that_goes_live_during_the_pull_still_freezes(server: Server) -> None:
    result = server.deploy(LIVE_2='{"live": ["late/de"]}')
    assert result.returncode == 1
    assert "booths are live (late/de)" in result.stderr
    assert not any(" - backup " in call for call in server.calls)
    server.assert_untouched()


def test_force_deploys_through_the_freeze_without_asking(server: Server) -> None:
    result = server.deploy(LIVE_1='{"live": ["a/de"]}', LIVE_2='{"live": ["a/de"]}', DEPLOY_FORCE="true")
    assert result.returncode == 0, output(result)
    assert not any("live-booths" in call for call in server.calls)
    assert server.head() == server.new


def test_an_unreadable_freeze_check_fails_closed(server: Server) -> None:
    result = server.deploy(FAIL_STAGE="live")
    assert result.returncode == 1
    assert "freeze check failed" in result.stderr
    server.assert_untouched()


def test_no_running_portal_means_nothing_is_live(server: Server) -> None:
    (server.state / "portal").unlink()
    result = server.deploy()
    assert result.returncode == 0, output(result)
    assert not any("live-booths" in call for call in server.calls)
    assert server.head() == server.new


@pytest.mark.parametrize(
    ("stage", "failed_call", "code"),
    [
        ("pull", f"docker|pull -q {PREFIX}-portal:", 1),
        ("compose-pull", "docker|compose --project-name voxbento pull -q|", 1),
        ("preflight", "settings.validate_production_secrets()", 42),
        ("caddy", "sudo|caddy validate --config Caddyfile --adapter caddyfile|", 42),
    ],
)
def test_failed_pull_or_preflight_leaves_the_live_release_untouched(
    server: Server, stage: str, failed_call: str, code: int
) -> None:
    result = server.deploy(FAIL_STAGE=stage)
    assert result.returncode == code, output(result)
    assert any(failed_call in call for call in server.calls)
    server.assert_untouched()


def test_image_built_from_another_commit_is_refused(server: Server) -> None:
    result = server.deploy(LABEL="0" * 40)
    assert result.returncode == 1
    assert f"was built from '{'0' * 40}', not {server.new}" in result.stderr
    server.assert_untouched()


def test_a_database_newer_than_the_release_blocks_the_deploy(server: Server) -> None:
    result = server.deploy(SCHEMA_1='{"current": "060", "head": "053", "known": false}')
    assert result.returncode == 1
    assert "rollback across a migration" in result.stderr
    assert '"current": "060"' in result.stdout
    server.assert_untouched()


def test_running_relay_blocks_a_deploy_that_would_remove_it(server: Server) -> None:
    result = server.deploy(RELAY_RUNNING="relay-id", SERVICES="portal\nmediamtx")
    assert result.returncode == 1
    assert "program-relay is running but this deploy would remove it" in result.stdout
    server.assert_untouched()
    result = server.deploy(RELAY_RUNNING="relay-id", SERVICES="portal\nprogram-relay")
    assert result.returncode == 0, output(result)


def test_open_rtmps_port_blocks_a_deploy_that_would_close_it(server: Server) -> None:
    result = server.deploy(RTMPS_OPEN="mtx-id")
    assert result.returncode == 1
    assert "MediaMTX accepts RTMPS on 1936" in result.stdout
    server.assert_untouched()
    result = server.deploy(RTMPS_OPEN="mtx-id", CONFIG="MTX_RTMPSADDRESS: :1936")
    assert result.returncode == 0, output(result)


def test_guards_read_all_of_a_large_compose_config(server: Server) -> None:
    # The match comes first; a grep that stopped there would break the pipe under pipefail.
    # Bigger than any pipe buffer, and a file because Linux caps one env var at 128 KiB.
    config = server.tmp / "large-config.yml"
    config.write_text("MTX_RTMPSADDRESS: :1936\n" + "x" * 4_000_000)
    result = server.deploy(RTMPS_OPEN="mtx-id", CONFIG_FILE=str(config))
    assert result.returncode == 0, output(result)


def test_failed_deploy_with_nothing_running_before_stays_in_place(server: Server) -> None:
    # A fresh server, or a stack someone stopped: there is no release to roll back to.
    (server.state / "portal").unlink()
    (server.state / "image").unlink()
    result = server.deploy(REFUSED=f"img-{server.new}")
    assert result.returncode == 1, output(result)
    assert "attempt 1/30: HTTP 000\n" in result.stdout
    assert f"no release was running before it, so {server.new} stays in place" in result.stderr
    assert "Rolling back" not in result.stdout
    assert server.head() == server.new
    assert f"VOXBENTO_TAG={server.new}" in server.env_file()
    assert sum(" up -d " in call for call in server.calls) == 1
    assert not (server.tmp / "voxbento-deploy" / "history").exists()
    server.assert_clean()


def test_failed_backup_stops_before_the_switch(server: Server) -> None:
    result = server.deploy(FAIL_STAGE="backup")
    assert result.returncode == 1
    assert "database backup failed" in result.stderr
    server.assert_untouched()


@pytest.mark.parametrize("stage", ["install1", "rename1", "reload1", "up1"])
def test_failed_switch_rolls_back_to_the_previous_release(server: Server, stage: str) -> None:
    result = server.deploy(FAIL_STAGE=stage)
    assert result.returncode == 1, output(result)
    assert f"deploy failed; rolled back to {server.old}" in result.stderr
    assert server.head() == server.old
    assert f"VOXBENTO_TAG={server.old}" in server.env_file()
    assert (server.state / "image").read_text().strip() == f"img-{server.old}"
    assert not any("image prune" in call for call in server.calls)
    assert not (server.tmp / "voxbento-deploy" / "history").exists()
    reloads = sum(call.startswith("sudo|systemctl reload caddy") for call in server.calls)
    # A half-installed Caddyfile is never reloaded; the rollback reloads the old one.
    assert reloads == (1 if stage in {"install1", "rename1"} else 2)
    server.assert_clean()


def test_unhealthy_release_rolls_back_and_keeps_the_database(server: Server) -> None:
    result = server.deploy(UNHEALTHY=f"img-{server.new}")
    assert result.returncode == 1, output(result)
    assert "did not become healthy" in result.stdout
    assert "portal logs" in result.stdout
    assert server.head() == server.old
    assert (server.state / "image").read_text().strip() == f"img-{server.old}"
    assert sum(" up -d " in call for call in server.calls) == 2
    # Same schema before and after: the database keeps what was written meanwhile.
    assert not any(" - restore " in call for call in server.calls)
    assert not any("stop portal" in call for call in server.calls)
    # The old Caddyfile goes back too.
    assert sum(call.startswith("sudo|systemctl reload caddy") for call in server.calls) == 2
    reinstall = [call.split("|")[2] for call in server.calls if call.startswith("sudo|install")]
    assert reinstall == [str(server.live), str(server.live)]
    assert len(server.backups) == 1
    server.assert_clean()


def test_rollback_restores_the_backup_when_the_release_migrated(server: Server) -> None:
    result = server.deploy(
        UNHEALTHY=f"img-{server.new}",
        SCHEMA_2='{"current": "054", "head": "054", "known": true}',
    )
    assert result.returncode == 1, output(result)
    assert "moved the database from '053' to '054'" in result.stdout
    stop = server.index("stop portal")
    restore = server.index(" - restore /backup/" + server.backups[0])
    rollback_up = max(i for i, call in enumerate(server.calls) if " up -d " in call)
    assert stop < restore < rollback_up
    assert ":/backup:ro portal" in server.calls[restore]
    assert server.head() == server.old


def test_rollback_restores_when_the_revision_cannot_be_read(server: Server) -> None:
    result = server.deploy(UNHEALTHY=f"img-{server.new}", SCHEMA_2="not json")
    assert result.returncode == 1, output(result)
    assert "to 'unknown'" in result.stdout
    assert any(" - restore " in call for call in server.calls)


def test_rollback_without_a_backup_warns_and_still_switches_back(server: Server) -> None:
    result = server.deploy(
        UNHEALTHY=f"img-{server.new}",
        NO_BACKUP="1",
        SCHEMA_2='{"current": "054", "head": "054", "known": true}',
    )
    assert result.returncode == 1, output(result)
    assert "there is no backup to restore" in result.stdout
    assert not any(" - restore " in call for call in server.calls)
    assert server.head() == server.old


def test_failed_restore_stops_with_the_stack_needing_attention(server: Server) -> None:
    result = server.deploy(
        UNHEALTHY=f"img-{server.new}",
        SCHEMA_2='{"current": "054", "head": "054", "known": true}',
        FAIL_STAGE="restore",
    )
    assert result.returncode == 2
    assert "rollback to" in result.stderr and "failed too" in result.stderr


def test_failed_rollback_exits_2(server: Server) -> None:
    result = server.deploy(UNHEALTHY=f"img-{server.new} img-{server.old}")
    assert result.returncode == 2, output(result)
    assert "the stack needs attention now" in result.stderr
    server.assert_clean()


def test_a_200_from_the_old_container_is_not_health(server: Server) -> None:
    # `up` "succeeds" but the old container keeps answering.
    (server.bin / "docker").write_text(
        DOCKER.replace('echo "img-${tag:-built}" > "$state/image"; exit 0 ;;', "exit 0 ;;")
    )
    result = server.deploy()
    assert result.returncode == 1, output(result)
    assert "not running the expected image" in result.stdout
    assert server.head() == server.old


def test_first_image_deploy_can_roll_back_to_built_images(server: Server) -> None:
    (server.live / ".env").write_text("SECRET_KEY=test-only\n")
    (server.state / "image").write_text("img-built\n")
    result = server.deploy(UNHEALTHY=f"img-{server.new}")
    assert result.returncode == 1, output(result)
    assert server.env_file() == "SECRET_KEY=test-only\n"
    assert (server.state / "image").read_text().strip() == "img-built"
    assert f"deploy failed; rolled back to {server.old}" in result.stderr


def test_redeploying_the_running_release_is_harmless(server: Server) -> None:
    assert server.deploy().returncode == 0
    result = server.deploy()
    assert result.returncode == 0, output(result)
    assert (server.tmp / "voxbento-deploy" / "history").read_text() == f"{server.new}\n"


def test_rolling_back_to_an_older_commit(server: Server) -> None:
    assert server.deploy().returncode == 0
    result = server.deploy(server.old, TARGET=server.old)
    assert result.returncode == 0, output(result)
    assert server.head() == server.old
    assert f"VOXBENTO_TAG={server.old}" in server.env_file()
    history = (server.tmp / "voxbento-deploy" / "history").read_text().split()
    assert history == [server.new, server.old]


def test_cleanup_keeps_recent_releases_backups_and_logs(server: Server) -> None:
    shas = [f"{i:040x}" for i in range(1, 6)]
    state = server.tmp / "voxbento-deploy"
    (state / "history").write_text("\n".join([shas[0], shas[1], shas[2], shas[1], shas[3]]) + "\n")
    backups = state / "backups"
    backups.mkdir()
    for day in range(1, 13):
        (backups / f"pre-deploy-202601{day:02d}T000000Z-aaaaaaaaaaaa.db").write_text("x")
    (backups / "nightly-keep.db").write_text("x")
    for run in range(25):
        old_run = state / "runs" / f"{run + 100}-1"
        old_run.mkdir(exist_ok=True)
        os.utime(old_run, (run, run))
    result = server.deploy(IMAGE_TAGS=" ".join([*shas, server.new, "main", "local"]))
    assert result.returncode == 0, output(result)
    removed = {call.split("|")[1] for call in server.calls if call.startswith("docker|image rm ")}
    kept = {server.new, shas[3], shas[1]}
    expected = {
        f"image rm {PREFIX}-{service}:{sha}" for service in ("portal", "floor-bot", "program-relay") for sha in shas
    }
    expected -= {
        f"image rm {PREFIX}-{service}:{sha}" for service in ("portal", "floor-bot", "program-relay") for sha in kept
    }
    assert removed == expected
    names = server.backups
    assert len([n for n in names if n.startswith("pre-deploy-")]) == 10
    assert "nightly-keep.db" in names
    assert "pre-deploy-20260101T000000Z-aaaaaaaaaaaa.db" not in names
    runs = sorted(p.name for p in (state / "runs").iterdir())
    assert len(runs) == 20 and "1-1" in runs


def test_legacy_jitsi_volumes_are_removed_unless_in_use(server: Server) -> None:
    result = server.deploy(
        LEGACY_VOLUMES="voxbento_jitsi-web-config voxbento_jitsi-jvb-config",
        BUSY_VOLUMES="voxbento_jitsi-jvb-config",
    )
    assert result.returncode == 0, output(result)
    assert "Removed voxbento_jitsi-web-config" in result.stdout
    assert "Could not remove voxbento_jitsi-jvb-config" in result.stdout
    removals = [call.split("|")[1] for call in server.calls if call.startswith("docker|volume rm ")]
    assert removals == ["volume rm voxbento_jitsi-web-config", "volume rm voxbento_jitsi-jvb-config"]


def test_live_lock_blocks_a_second_deploy_and_stale_lock_is_cleared(server: Server) -> None:
    lock = server.tmp / "voxbento-deploy" / "lock"
    lock.mkdir(parents=True)
    holder = subprocess.Popen(["sleep", "30"])
    try:
        (lock / "pid").write_text(f"{holder.pid}\n")
        result = server.deploy()
        assert result.returncode == 1
        assert f"another deploy (pid {holder.pid}) is running" in result.stderr
        assert lock.exists()
        assert server.head() == server.old
    finally:
        holder.kill()
        holder.wait()
    result = server.deploy()
    assert result.returncode == 0, output(result)
    assert "Removing a stale deploy lock" in result.stdout
    assert not lock.exists()


def test_compose_images_come_from_env_and_are_never_pulled_by_compose() -> None:
    for file, services in (
        ("docker-compose.yml", ("portal", "floor-bot")),
        ("docker-compose.relay.yml", ("program-relay",)),
    ):
        compose = yaml.safe_load((ROOT / file).read_text())["services"]
        for service in services:
            image = f"${{VOXBENTO_IMAGE_PREFIX:-ghcr.io/fossasia/voxbento}}-{service}:${{VOXBENTO_TAG:-local}}"
            assert compose[service]["image"] == image
            assert compose[service]["pull_policy"] == "never"
            assert "build" in compose[service]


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
    script = DEPLOY.read_text()
    assert "/home/ubuntu" not in script
    assert "deploy_dir=${VOXBENTO_DIR:-$HOME/voxbento}" in script
    assert "docker image prune -f --filter label=com.docker.compose.project=voxbento" in script


def test_workflow_builds_once_per_commit_and_deploys_only_main() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    triggers = workflow[True]
    assert triggers["workflow_run"]["branches"] == ["main"]
    assert set(triggers["workflow_dispatch"]["inputs"]) == {"ref", "force"}
    jobs = workflow["jobs"]
    assert "workflow_run.event == 'push'" in jobs["resolve"]["if"]
    assert "merge-base --is-ancestor" in jobs["resolve"]["steps"][1]["run"]
    images = jobs["images"]
    assert images["permissions"] == {"contents": "read", "packages": "write"}
    assert {entry["service"] for entry in images["strategy"]["matrix"]["include"]} == {
        "portal",
        "floor-bot",
        "program-relay",
    }
    build = next(step for step in images["steps"] if step.get("uses", "").startswith("docker/build-push-action"))
    assert build["if"] == "steps.existing.outputs.found == 'false'"
    assert "org.opencontainers.image.revision=${{ needs.resolve.outputs.sha }}" in build["with"]["labels"]
    assert build["with"]["cache-from"] == "type=gha,scope=${{ matrix.service }}"
    deploy = jobs["deploy"]
    assert deploy["needs"] == ["resolve", "images"]
    assert deploy["environment"] == "production"
    assert deploy["permissions"] == {"contents": "read", "packages": "read"}
    assert workflow["concurrency"] == {"group": "deploy-production", "cancel-in-progress": False}
    ssh = deploy["steps"][1]["run"]
    assert "StrictHostKeyChecking yes" in ssh and "PROD_SSH_KNOWN_HOSTS" in ssh


def gnu_tail() -> bool:
    return subprocess.run(["tail", "--version"], capture_output=True).returncode == 0


@pytest.mark.skipif(not gnu_tail(), reason="the server runs GNU tail (--pid)")
def test_deploy_step_streams_the_server_log_and_exit_code(tmp_path: Path) -> None:
    """Runs the workflow's Deploy step with ssh running the remote command locally."""
    step = next(s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["deploy"]["steps"] if s["name"] == "Deploy")
    home, runner_temp, scripts, bin_dir = (tmp_path / name for name in ("home", "temp", "scripts", "bin"))
    for directory in (home, runner_temp, scripts, bin_dir):
        directory.mkdir()
    # Writes its first line at once, like deploy.sh; tail must not miss it.
    (scripts / "deploy.sh").write_text(
        'echo "deploying $1 force=$DEPLOY_FORCE token=$(cat "$GHCR_TOKEN_FILE")"\nsleep 0.2\necho done\nexit 3\n'
    )
    (scripts / "deploy_db.py").write_text("")
    (bin_dir / "ssh").write_text('#!/usr/bin/env bash\ncd "$HOME" && exec bash -c "$2"\n')
    (bin_dir / "ssh").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "7",
        "GITHUB_RUN_ATTEMPT": "1",
        "SHA": "a" * 40,
        "PREFIX": PREFIX,
        "FORCE": "false",
        "GHCR_USER": "fossasia",
        "GHCR_TOKEN": "ghs_test",
        "VOXBENTO_DIR": "",
    }
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 3, output(result)
    assert result.stdout.splitlines() == [f"deploying {'a' * 40} force=false token=ghs_test", "done"]
    assert not (runner_temp / "ghcr-token").exists()
    run_dir = home / "voxbento-deploy" / "runs" / "7-1"
    assert run_dir.stat().st_mode & 0o777 == 0o700
    assert (run_dir / "deploy.log").read_text().endswith("done\n")
