#!/bin/sh
# Build and (re)start the relay. The data directory belongs to the container's unprivileged user.
set -e
cd "$(dirname "$0")"
[ -f .env ] || { echo "copy .env.example to .env and set RELAY_BASE_URL first" >&2; exit 1; }
mkdir -p data
[ "$(stat -c %u data)" = 10001 ] || sudo chown -R 10001:10001 data
chmod 700 data 2>/dev/null || sudo chmod 700 data
sudo docker compose up -d --build
sudo docker compose ps
