#!/usr/bin/env bash
# Prepares a fresh Ubuntu 22.04/24.04 server (Oracle Cloud Always Free, Google Cloud e2-micro,
# any VPS; x86_64 or arm64) to run Wanger's bots. Safe to run again.
#   sudo apt-get install -y git
#   git clone https://github.com/arazshirafkan/public-bot-wanger.git /tmp/pbw
#   sudo bash /tmp/pbw/deploy/bootstrap.sh
# Then fill in /opt/wanger/env/*.env and: sudo systemctl start wanger-bots
set -euo pipefail

REPO_URL="${WANGER_REPO_URL:-https://github.com/arazshirafkan/public-bot-wanger.git}"
BRANCH="${WANGER_BRANCH:-main}"
BASE=/opt/wanger
APP="$BASE/public-bot-wanger"
ENV_DIR="$BASE/env"

if [ "$(id -u)" -ne 0 ]; then
  echo "run it with sudo" >&2
  exit 1
fi
export DEBIAN_FRONTEND=noninteractive

echo "== packages (git, Docker, Compose)"
apt-get update -q
apt-get install -y -q git ca-certificates docker.io docker-compose-v2
systemctl enable --now docker

echo "== swap (small machines need it for builds)"
mem_kb=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
if [ "$mem_kb" -lt 2000000 ] && [ -z "$(swapon --show)" ]; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

echo "== container logs are rotated (never fill the disk)"
if [ ! -f /etc/docker/daemon.json ]; then
  printf '{"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"3"}}\n' \
    >/etc/docker/daemon.json
  systemctl restart docker
fi

echo "== the repository"
mkdir -p "$BASE"
if [ ! -d "$APP/.git" ]; then
  git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP"
fi

echo "== secrets (one file per bot, root only)"
install -d -m 700 "$ENV_DIR"
missing=0
while read -r bot; do
  case "$bot" in "" | \#*) continue ;; esac
  file="$ENV_DIR/$bot.env"
  if [ ! -f "$file" ]; then
    install -m 600 "$APP/deploy/env/$bot.env.example" "$file"
  fi
  # any <PREFIX>_DATABASE_URL with a value: a bot's prefix is not always its folder name
  # (wanger-rap-news uses WANGER_RAPNEWS_, as its spec requires)
  if ! grep -Eq '^[A-Z0-9_]+_DATABASE_URL=.+' "$file"; then
    echo "   ✎ fill in $file"
    missing=1
  fi
done <"$APP/deploy/bots"

echo "== systemd: the bots, and an update check every 5 minutes"
install -m 644 "$APP"/deploy/systemd/*.service "$APP"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now wanger-update.timer
systemctl enable wanger-bots.service

if [ "$missing" -eq 1 ]; then
  echo
  echo "Almost done: fill in the files above (sudo nano <file>), then:"
  echo "  sudo systemctl start wanger-bots"
else
  systemctl restart wanger-bots.service
  echo
  echo "Started. Check:  sudo docker compose -f $APP/deploy/docker-compose.yml ps"
fi
