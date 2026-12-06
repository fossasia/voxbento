#!/usr/bin/env bash
# Prepare a fresh Ubuntu 22.04 or 24.04 server for VoxBento production deploys.
# Read website/docs/configuration/deployment.mdx first. Run as root; safe to re-run.
#
#   sudo scripts/bootstrap-server.sh --deploy-key 'ssh-ed25519 AAAA... github-deploy'
#
# Installs Docker and Caddy from their official apt repositories, enables a firewall
# that also covers ports Docker publishes, adds swap and log limits, and creates the
# deploy user with its checkout and a .env holding generated secrets. Existing files,
# keys and secrets are never replaced.
#
# Options:
#   --deploy-key KEY    public key the deploy workflow signs in with (PROD_SSH_KEY's pair)
#   --user NAME         deploy user, default "deploy"
#   --repo URL          default https://github.com/fossasia/voxbento.git
#   --swap SIZE         swap file size when the server has none, default 4G; 0 skips
#   --rtmps             also open TCP 1936 for RTMPS program ingest (docs/program-relay.md)
set -euo pipefail

deploy_user=deploy
deploy_key=""
repo=https://github.com/fossasia/voxbento.git
swap_size=4G
rtmps=false

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}
log() { printf '=== %s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --deploy-key) deploy_key=${2:?--deploy-key needs a value}; shift 2 ;;
    --user) deploy_user=${2:?--user needs a value}; shift 2 ;;
    --repo) repo=${2:?--repo needs a value}; shift 2 ;;
    --swap) swap_size=${2:?--swap needs a value}; shift 2 ;;
    --rtmps) rtmps=true; shift ;;
    -h | --help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

[ "$(id -u)" = 0 ] || die "run as root (sudo)"
# shellcheck source=/dev/null
. /etc/os-release
[ "${ID:-}" = ubuntu ] || die "this script supports Ubuntu only"
[[ $deploy_user =~ ^[a-z_][a-z0-9_-]*$ ]] || die "invalid user name: $deploy_user"
[[ $swap_size =~ ^[0-9]+[MG]?$ ]] || die "invalid swap size: $swap_size"
if [ -n "$deploy_key" ]; then
  printf '%s\n' "$deploy_key" | ssh-keygen -l -f - >/dev/null 2>&1 || die "--deploy-key is not a valid public key"
fi
codename=${UBUNTU_CODENAME:-$VERSION_CODENAME}
export DEBIAN_FRONTEND=noninteractive

log "Packages"
apt-get update -q
apt-get install -y -q ca-certificates curl git gnupg openssl python3 ufw debian-keyring debian-archive-keyring

log "Docker"
install -m 0755 -d /etc/apt/keyrings
if [ ! -f /etc/apt/keyrings/docker.asc ]; then
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
fi
cat >/etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $codename
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF

log "Caddy"
if [ ! -f /usr/share/keyrings/caddy-stable-archive-keyring.gpg ]; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key |
    gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
fi
curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt >/etc/apt/sources.list.d/caddy-stable.list
chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
apt-get update -q
apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin caddy
# Host-owned routes the VoxBento Caddyfile imports (see the deployment docs).
install -d -m 755 /etc/caddy/voxbento-routes

log "Log rotation"
# Container logs: rotate at 10 MB, keep 3 files per container. Applies to containers created from now on.
python3 - <<'EOF'
import json, pathlib
path = pathlib.Path("/etc/docker/daemon.json")
config = json.loads(path.read_text()) if path.exists() and path.read_text().strip() else {}
if "log-driver" not in config:
    config["log-driver"] = "json-file"
    config["log-opts"] = {"max-size": "10m", "max-file": "3"}
    path.write_text(json.dumps(config, indent=2) + "\n")
    print("set Docker log rotation")
EOF
systemctl restart docker
# Caddy and the host log to journald; cap it at 1 GB.
install -d -m 755 /etc/systemd/journald.conf.d
if [ ! -f /etc/systemd/journald.conf.d/voxbento.conf ]; then
  printf '[Journal]\nSystemMaxUse=1G\n' >/etc/systemd/journald.conf.d/voxbento.conf
  systemctl restart systemd-journald
fi

log "Swap"
if [ "$swap_size" = 0 ] || [ -n "$(swapon --noheadings --show=NAME)" ]; then
  echo "skipped (${swap_size} requested; active: $(swapon --noheadings --show=NAME | tr '\n' ' '))"
else
  [ -e /swapfile ] && die "/swapfile exists but is not active; check it by hand"
  fallocate -l "$swap_size" /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
  printf 'vm.swappiness=10\n' >/etc/sysctl.d/90-voxbento-swap.conf
  sysctl -q -p /etc/sysctl.d/90-voxbento-swap.conf
fi

log "Firewall"
# Docker publishes container ports through its own iptables chains, ahead of ufw, so
# plain ufw rules do not protect them. This block (from github.com/chaifeng/ufw-docker)
# sends that traffic through ufw's route rules: only ports allowed below with
# "ufw route allow" reach containers from outside. Local traffic (Caddy to 127.0.0.1)
# is unaffected.
if ! grep -q '^# BEGIN UFW AND DOCKER' /etc/ufw/after.rules; then
  cat >>/etc/ufw/after.rules <<'EOF'
# BEGIN UFW AND DOCKER
*filter
:ufw-user-forward - [0:0]
:ufw-docker-logging-deny - [0:0]
:DOCKER-USER - [0:0]
-A DOCKER-USER -j ufw-user-forward

-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
-A DOCKER-USER -m conntrack --ctstate INVALID -j DROP
-A DOCKER-USER -i docker0 -o docker0 -j ACCEPT

-A DOCKER-USER -j RETURN -s 10.0.0.0/8
-A DOCKER-USER -j RETURN -s 172.16.0.0/12
-A DOCKER-USER -j RETURN -s 192.168.0.0/16

-A DOCKER-USER -j ufw-docker-logging-deny -m conntrack --ctstate NEW -d 10.0.0.0/8
-A DOCKER-USER -j ufw-docker-logging-deny -m conntrack --ctstate NEW -d 172.16.0.0/12
-A DOCKER-USER -j ufw-docker-logging-deny -m conntrack --ctstate NEW -d 192.168.0.0/16

-A DOCKER-USER -j RETURN

-A ufw-docker-logging-deny -m limit --limit 3/min --limit-burst 10 -j LOG --log-prefix "[UFW DOCKER BLOCK] "
-A ufw-docker-logging-deny -j DROP

COMMIT
# END UFW AND DOCKER
EOF
fi
# Read all of sshd's output: an early exit would kill sshd with SIGPIPE under pipefail.
ssh_port=$(sshd -T 2>/dev/null | awk '$1 == "port" && !found {print $2; found = 1}')
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
# Allow SSH before enabling, so this session is never locked out.
ufw allow "${ssh_port:-22}/tcp" comment ssh >/dev/null
ufw allow 80/tcp comment 'caddy http' >/dev/null
ufw allow 443/tcp comment 'caddy https' >/dev/null
ufw allow 443/udp comment 'caddy http3' >/dev/null
ufw route allow proto udp from any to any port 8189 comment 'mediamtx webrtc' >/dev/null
ufw route allow proto udp from any to any port 10000 comment 'jitsi media' >/dev/null
if [ "$rtmps" = true ]; then
  ufw route allow proto tcp from any to any port 1936 comment 'rtmps ingest' >/dev/null
fi
ufw --force enable >/dev/null
# Reload so a re-run picks up the Docker block even when ufw was already enabled.
ufw reload >/dev/null
ufw status verbose

log "Deploy user"
if ! id "$deploy_user" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash "$deploy_user"
fi
usermod -aG docker "$deploy_user"
home=$(getent passwd "$deploy_user" | cut -d: -f6)
install -d -m 700 -o "$deploy_user" -g "$deploy_user" "$home/.ssh"
keys="$home/.ssh/authorized_keys"
touch "$keys"
chown "$deploy_user:$deploy_user" "$keys"
chmod 600 "$keys"
if [ -n "$deploy_key" ] && ! grep -qxF "$deploy_key" "$keys"; then
  printf '%s\n' "$deploy_key" >>"$keys"
fi
# Exactly the Caddy commands scripts/deploy.sh runs, nothing else.
sudoers=/etc/sudoers.d/voxbento-deploy
cat >"$sudoers.tmp" <<EOF
$deploy_user ALL=(root) NOPASSWD: /usr/bin/caddy validate --config Caddyfile --adapter caddyfile, \\
  /usr/bin/install -m 644 Caddyfile /etc/caddy/Caddyfile.next, \\
  /usr/bin/mv -f /etc/caddy/Caddyfile.next /etc/caddy/Caddyfile, \\
  /usr/bin/systemctl reload caddy
EOF
chmod 440 "$sudoers.tmp"
visudo -cqf "$sudoers.tmp" || die "generated sudoers file is invalid"
mv -f "$sudoers.tmp" "$sudoers"

log "Checkout and .env"
checkout="$home/voxbento"
if [ ! -d "$checkout/.git" ]; then
  sudo -u "$deploy_user" git clone -q "$repo" "$checkout"
fi
if [ ! -f "$checkout/.env" ]; then
  public_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
  # Drop the template's lines for these keys and append generated values, so a key
  # missing from an older .env.example is still set.
  generated=$(
    printf 'SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
    printf 'API_KEY_ENCRYPTION_KEY=%s\n' "$(openssl rand -hex 32)"
    printf 'MEDIAMTX_AUTH_HOOK_SECRET=%s\n' "$(openssl rand -hex 32)"
    printf 'JVB_AUTH_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'JICOFO_AUTH_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'JVB_ADVERTISE_IPS=%s\n' "$public_ip"
  )
  (
    umask 077
    grep -vE '^(SECRET_KEY|API_KEY_ENCRYPTION_KEY|MEDIAMTX_AUTH_HOOK_SECRET|JVB_AUTH_PASSWORD|JICOFO_AUTH_PASSWORD|JVB_ADVERTISE_IPS)=' \
      "$checkout/.env.example" >"$checkout/.env" || true
    printf '\n# Generated by scripts/bootstrap-server.sh\n%s\n' "$generated" >>"$checkout/.env"
  )
  chown "$deploy_user:$deploy_user" "$checkout/.env"
  echo "wrote $checkout/.env with generated secrets and JVB_ADVERTISE_IPS=$public_ip"
fi

cat <<EOF

Done. Next:
  1. Fill in the rest of $checkout/.env (domains, SMTP, MEDIAMTX_WHIP_BASE, PUBLIC_BASE_URL).
  2. Point DNS at this server and add the GitHub production environment secrets:
     PROD_HOST, PROD_USER=$deploy_user, PROD_SSH_KEY and
     PROD_SSH_KNOWN_HOSTS (run: ssh-keyscan -p ${ssh_port:-22} <this server's address>).
  3. Run the "Deploy to Production" workflow.
EOF
