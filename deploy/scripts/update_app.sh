#!/usr/bin/env bash
# Redeploy the web app on the APP VM: ./deploy/scripts/update_app.sh <app_public_ip> [branch]
set -euo pipefail
IP="${1:?usage: update_app.sh <app_public_ip> [branch]}"
BRANCH="${2:-main}"
ssh "ubuntu@${IP}" "set -e; cd /opt/electoraldrift \
  && git fetch origin && git checkout ${BRANCH} && git pull --ff-only origin ${BRANCH} \
  && docker compose --env-file .env -f deploy/app/docker-compose.yml up -d --build --remove-orphans \
  && docker compose --env-file .env -f deploy/app/docker-compose.yml ps"
