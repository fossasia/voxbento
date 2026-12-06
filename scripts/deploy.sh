#!/usr/bin/env bash
# Production deploy, run on the server by .github/workflows/deploy.yml.
# See website/docs/configuration/deployment.mdx before changing the order of steps.
#
#   deploy.sh <commit-sha>
#
# Pulls the images CI built for <commit-sha>, checks them, backs up the database,
# then switches the stack and waits for /healthz. A failed switch rolls back to the
# previous commit, images and Caddyfile, and restores the backup when the new
# portal already migrated the database. Nothing builds on the server.
#
# Environment:
#   VOXBENTO_IMAGE_PREFIX  required, e.g. ghcr.io/fossasia/voxbento (images are <prefix>-portal etc.)
#   DEPLOY_FORCE=true      deploy even while booths are live
#   GHCR_USER, GHCR_TOKEN_FILE  registry login for this run only; the token file is deleted
#   VOXBENTO_DIR           live checkout, default $HOME/voxbento
# Backups, release history, the lock and run logs live in $HOME/voxbento-deploy.
set -euo pipefail

log() { printf '=== %s\n' "$*"; }
die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

# Read the short-lived registry token and delete its file before anything can fail.
registry_token=""
if [ -n "${GHCR_TOKEN_FILE:-}" ]; then
  registry_token=$(cat "$GHCR_TOKEN_FILE")
  rm -f "$GHCR_TOKEN_FILE"
fi

target=${1:-}
[[ $target =~ ^[0-9a-f]{40}$ ]] || die "usage: deploy.sh <full commit sha>"
prefix=${VOXBENTO_IMAGE_PREFIX:-}
[[ $prefix =~ ^[a-z0-9][a-z0-9._/:-]*$ ]] || die "VOXBENTO_IMAGE_PREFIX is missing or invalid"
force=${DEPLOY_FORCE:-false}
deploy_dir=${VOXBENTO_DIR:-$HOME/voxbento}
state_dir=$HOME/voxbento-deploy
backup_dir="$state_dir/backups"
db_helper="$(cd "$(dirname "$0")" && pwd)/deploy_db.py"
app_services=(portal floor-bot program-relay)
# Rollback targets: this many recent releases keep their images on the server.
keep_releases=3
keep_backups=10
# Compose reads these from .env; a stray value in the login environment must not win.
unset VOXBENTO_TAG VOXBENTO_IMAGE_PREFIX

compose() { docker compose --project-name voxbento "$@"; }

env_get() { sed -n "s/^$1=//p" "$2" | tail -n 1; }

# Replace (or remove, with an empty value) one key in an env file, atomically.
env_set() {
  local key=$1 value=$2 file=$3 tmp
  tmp=$(mktemp "$file.XXXXXX") || return 1
  grep -v "^$key=" "$file" >"$tmp" || true
  if [ -n "$value" ]; then printf '%s=%s\n' "$key" "$value" >>"$tmp"; fi
  chmod "$(stat -c %a "$file" 2>/dev/null || stat -f %Lp "$file")" "$tmp" && mv -f "$tmp" "$file"
}

db() { compose run --rm --no-deps -T "$@"; }

# Booths with something live, read through the running portal. Prints their ids.
live_booths() {
  if [ -z "$(compose ps -q --status running portal 2>/dev/null)" ]; then
    return 0
  fi
  local out
  out=$(compose exec -T portal .venv/bin/python - live-booths <"$db_helper") || {
    echo "could not read live booths from the running portal" >&2
    return 1
  }
  python3 -c 'import json, sys; print(" ".join(json.loads(sys.argv[1])["live"]))' "$out"
}

check_freeze() {
  [ "$force" = true ] && return 0
  local live
  live=$(live_booths) || die "deploy freeze check failed; re-run with force to deploy anyway"
  if [ -n "$live" ]; then
    die "booths are live ($live); deploy refused. Re-run after the session, or with force."
  fi
}

running_portal_image() {
  local id
  id=$(compose ps -q portal 2>/dev/null) || return 0
  [ -n "$id" ] && docker inspect -f '{{.Image}}' "$id"
  return 0
}

wait_healthy() {
  local expected=$1 status i
  for i in $(seq 1 30); do
    # curl already prints 000 when it cannot connect.
    status=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/healthz 2>/dev/null) || true
    echo "  attempt $i/30: HTTP $status"
    if [ "$status" = 200 ]; then
      # A 200 from a container still running the old image proves nothing.
      if [ -z "$expected" ] || [ "$(running_portal_image)" = "$expected" ]; then
        return 0
      fi
      echo "  portal answered but is not running the expected image"
    fi
    sleep 3
  done
  return 1
}

install_caddyfile() {
  [ -f Caddyfile ] || return 0
  # Rename on the same filesystem: Caddy must never read a partial copy.
  sudo install -m 644 Caddyfile /etc/caddy/Caddyfile.next &&
    sudo mv -f /etc/caddy/Caddyfile.next /etc/caddy/Caddyfile &&
    sudo systemctl reload caddy
}

# Point the live checkout and .env at a release and start it. $1 commit, $2 tag ("" = built images).
switch_to() {
  local commit=$1 tag=$2 image_prefix=$3
  git -c advice.detachedHead=false checkout -q --detach "$commit" || return 1
  env_set VOXBENTO_TAG "$tag" .env || return 1
  env_set VOXBENTO_IMAGE_PREFIX "$image_prefix" .env || return 1
  install_caddyfile || return 1
  compose up -d --no-build --remove-orphans || return 1
}

lock_dir="$state_dir/lock"
candidate_dir=""
docker_config=""
cleanup() {
  if [ -n "$candidate_dir" ]; then
    git -C "$deploy_dir" worktree remove --force "$candidate_dir" 2>/dev/null || rm -rf "$candidate_dir"
  fi
  if [ -n "$docker_config" ]; then rm -rf "$docker_config"; fi
  if [ "$(cat "$lock_dir/pid" 2>/dev/null)" = $$ ]; then rm -rf "$lock_dir"; fi
}
trap cleanup EXIT

mkdir -p "$backup_dir"
if ! mkdir "$lock_dir" 2>/dev/null; then
  holder=$(cat "$lock_dir/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
    die "another deploy (pid $holder) is running"
  fi
  echo "Removing a stale deploy lock"
  rm -rf "$lock_dir"
  mkdir "$lock_dir"
fi
echo $$ >"$lock_dir/pid"

log "Deploying $target: $(date -u)"
cd "$deploy_dir"
test -z "$(git status --porcelain --untracked-files=no)" || die "the live checkout has local changes"
git fetch -q origin
git cat-file -e "$target^{commit}" 2>/dev/null || die "commit $target is not in origin"
previous_commit=$(git rev-parse HEAD)
previous_tag=$(env_get VOXBENTO_TAG .env)
previous_prefix=$(env_get VOXBENTO_IMAGE_PREFIX .env)
previous_image=$(running_portal_image)

check_freeze

if [ -n "$registry_token" ]; then
  # A throwaway config: the short-lived token never lands in ~/.docker/config.json.
  docker_config=$(mktemp -d "${TMPDIR:-/tmp}/voxbento-docker.XXXXXX")
  export DOCKER_CONFIG=$docker_config
  # Keep plugins installed per user (docker compose) visible to the temporary config.
  if [ -d "$HOME/.docker/cli-plugins" ]; then ln -s "$HOME/.docker/cli-plugins" "$DOCKER_CONFIG/cli-plugins"; fi
  docker login -u "${GHCR_USER:-voxbento}" --password-stdin "${prefix%%/*}" <<<"$registry_token" >/dev/null ||
    die "registry login failed"
fi

log "Pulling images for $target"
for service in "${app_services[@]}"; do
  image="$prefix-$service:$target"
  docker pull -q "$image" >/dev/null || die "could not pull $image"
  revision=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
  [ "$revision" = "$target" ] || die "$image was built from '$revision', not $target"
done
new_image=$(docker image inspect -f '{{.Id}}' "$prefix-portal:$target")

# Validate in a separate checkout: the live one keeps serving until every check passes.
candidate_dir=$(mktemp -d "${TMPDIR:-/tmp}/voxbento-deploy.XXXXXX")
git worktree add -q --detach "$candidate_dir" "$target"
cd "$candidate_dir"
(
  umask 077
  cp "$deploy_dir/.env" .env
)
env_set VOXBENTO_TAG "$target" .env
env_set VOXBENTO_IMAGE_PREFIX "$prefix" .env
compose pull -q

log "Validating production configuration"
compose run --rm --no-deps portal \
  uv run python -c \
  "from portal.config import settings; settings.validate_production_secrets()"

schema=$(db portal .venv/bin/python - schema <"$db_helper") || {
  echo "$schema"
  die "the database is at a revision $target does not know (a rollback across a migration). \
Restore a backup from before that migration or run alembic downgrade first; see the deployment docs."
}
previous_revision=$(python3 -c 'import json, sys; print(json.loads(sys.argv[1])["current"] or "")' "$schema")
echo "database revision: ${previous_revision:-none}; release head: $(python3 -c 'import json, sys; print(json.loads(sys.argv[1])["head"])' "$schema")"

if [ -f Caddyfile ]; then
  sudo caddy validate --config Caddyfile --adapter caddyfile
fi

# YouTube relay mode lives in docker-compose.relay.yml, selected by COMPOSE_FILE
# in .env. Never let a deploy without it remove a running relay (--remove-orphans).
relay_running=$(docker ps -q --filter label=com.docker.compose.project=voxbento \
  --filter label=com.docker.compose.service=program-relay)
# grep without -q reads all input: an early exit would fail the pipe under pipefail.
if [ -n "$relay_running" ] && ! compose config --services | grep -x program-relay >/dev/null; then
  echo "ERROR: program-relay is running but this deploy would remove it."
  echo "Add COMPOSE_FILE=docker-compose.yml:docker-compose.relay.yml to .env"
  echo "(or run scripts/setup-youtube-relay.sh), then re-run the deploy."
  exit 1
fi
# RTMPS-only ingest lives in docker-compose.rtmps.yml (the relay file also opens it).
# Never let a deploy without either file close a listening RTMPS port.
rtmps_open=$(docker ps -q --filter label=com.docker.compose.project=voxbento \
  --filter label=com.docker.compose.service=mediamtx --filter publish=1936)
if [ -n "$rtmps_open" ] && ! compose config | grep MTX_RTMPSADDRESS >/dev/null; then
  echo "ERROR: MediaMTX accepts RTMPS on 1936 but this deploy would close it."
  echo "Add docker-compose.rtmps.yml (or docker-compose.relay.yml) to COMPOSE_FILE in .env"
  echo "(or run scripts/setup-youtube-relay.sh --ingest-only), then re-run the deploy."
  exit 1
fi

# Pulling and checking took a while; a booth may have gone live since the first check.
check_freeze

backup_file=""
backup_name="pre-deploy-$(date -u +%Y%m%dT%H%M%SZ)-${previous_commit:0:12}.db"
log "Backing up the database"
backup=$(db -v "$backup_dir:/backup" portal .venv/bin/python - backup "/backup/$backup_name" "$(id -u):$(id -g)" <"$db_helper") ||
  die "database backup failed: $backup"
echo "$backup"
if [ -f "$backup_dir/$backup_name" ]; then backup_file=$backup_name; fi

rollback() {
  log "Rolling back to $previous_commit"
  cd "$deploy_dir"
  compose logs portal --tail=80 || true
  local now
  now=$(db portal .venv/bin/python - schema <"$db_helper" 2>/dev/null | python3 -c 'import json, sys; print(json.load(sys.stdin)["current"] or "")' 2>/dev/null) || now="unknown"
  if [ "$now" != "$previous_revision" ]; then
    if [ -n "$backup_file" ]; then
      echo "The new release moved the database from '${previous_revision:-none}' to '$now'; restoring $backup_file"
      compose stop portal || true
      db -v "$backup_dir:/backup:ro" portal .venv/bin/python - restore "/backup/$backup_file" <"$db_helper" || return 1
    else
      echo "WARNING: the database moved to '$now' and there is no backup to restore"
    fi
  fi
  switch_to "$previous_commit" "$previous_tag" "$previous_prefix" || return 1
  log "Waiting for the previous release"
  wait_healthy "$previous_image"
}

log "Switching to $target"
cd "$deploy_dir"
if switch_to "$target" "$target" "$prefix" && log "Waiting for portal health" && wait_healthy "$new_image"; then
  log "Portal is healthy on $target"
else
  echo "ERROR: $target did not become healthy"
  # Nothing was serving before (a fresh server or a stopped stack), so there is no release to go back to.
  [ -n "$previous_image" ] || die "deploy failed; no release was running before it, so $target stays in place"
  if rollback; then
    die "deploy failed; rolled back to $previous_commit"
  fi
  printf 'ERROR: rollback to %s failed too; the stack needs attention now\n' "$previous_commit" >&2
  exit 2
fi

history="$state_dir/history"
if [ "$(tail -n 1 "$history" 2>/dev/null)" != "$target" ]; then echo "$target" >>"$history"; fi

log "Cleaning up"
# The newest distinct releases, newest first.
keep=$(awk '{line[NR] = $0} END {for (i = NR; i > 0; i--) if (!seen[line[i]]++) print line[i]}' "$history" |
  head -n "$keep_releases")
for service in "${app_services[@]}"; do
  docker image ls --format '{{.Tag}}' "$prefix-$service" | { grep -E '^[0-9a-f]{40}$' || true; } | while read -r tag; do
    if ! grep -qx "$tag" <<<"$keep"; then docker image rm "$prefix-$service:$tag" >/dev/null || true; fi
  done
done
docker image prune -f --filter label=com.docker.compose.project=voxbento
# Backup names start with a UTC timestamp, so name order is age order.
find "$backup_dir" -maxdepth 1 -name 'pre-deploy-*.db' | sort -r | tail -n +$((keep_backups + 1)) |
  while read -r old; do rm -f "$old"; done
# Logs of earlier workflow runs (this run's directory sorts with them, newest kept).
# shellcheck disable=SC2012 # run directory names are digits and dashes
{ ls -1dt "$state_dir"/runs/*/ 2>/dev/null || true; } | tail -n +21 | while read -r old; do rm -rf "$old"; done

# The rootless Jitsi layout uses new volumes. Remove the five
# pre-rootless generated-config volumes once no container uses them.
for legacy_jitsi_volume in \
  voxbento_jitsi-web-config \
  voxbento_jitsi-prosody-config \
  voxbento_jitsi-prosody-plugins \
  voxbento_jitsi-jicofo-config \
  voxbento_jitsi-jvb-config; do
  if docker volume inspect "$legacy_jitsi_volume" >/dev/null 2>&1; then
    if docker volume rm "$legacy_jitsi_volume"; then
      echo "Removed $legacy_jitsi_volume"
    else
      echo "WARNING: Could not remove $legacy_jitsi_volume; it may still be in use"
    fi
  fi
done

log "Deploy complete: $(date -u)"
compose ps
