#!/usr/bin/env bash
# Update the code on the DATA VM and rebuild the jobs image: ./deploy/scripts/update_data.sh <data_public_ip> [branch, default: current local branch]
# Jobs are then started by hand, e.g.:
#   ssh ubuntu@<ip> "cd /opt/electoraldrift && docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm jobs python run_samples.py"
set -euo pipefail
IP="${1:?usage: update_data.sh <data_public_ip> [branch]}"
BRANCH="${2:-$(git rev-parse --abbrev-ref HEAD)}"   # default: the branch checked out locally
ssh "ubuntu@${IP}" "set -e; cd /opt/electoraldrift \
  && git fetch origin && git checkout ${BRANCH} && git pull --ff-only origin ${BRANCH} \
  && docker compose --env-file .env -f deploy/data/docker-compose.yml --profile jobs build"
