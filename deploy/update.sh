#!/usr/bin/env bash
# Pull-based deploy (run by wanger-update.timer every 5 minutes): when main has a new commit,
# check it out and rebuild/restart the bots. A failed build leaves the running bots untouched.
# The server's checkout is never edited by hand: local changes are discarded here.
# Usage: update.sh [--force]   (--force rebuilds even without a new commit)
set -euo pipefail

APP="${WANGER_APP:-/opt/wanger/public-bot-wanger}"
BRANCH="${WANGER_BRANCH:-main}"
cd "$APP"

git fetch --quiet origin "$BRANCH"
if [ "$(git rev-parse HEAD)" = "$(git rev-parse "origin/$BRANCH")" ] && [ "${1:-}" != "--force" ]; then
  exit 0
fi
git reset --quiet --hard "origin/$BRANCH"
docker compose -f deploy/docker-compose.yml up -d --build --remove-orphans
docker image prune -f >/dev/null
echo "wanger: deployed $(git rev-parse --short HEAD)"
