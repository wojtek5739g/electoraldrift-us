#!/usr/bin/env bash
# Update the code on the DATA VM and rebuild the jobs image: ./deploy/scripts/update_data.sh <data_public_ip> [branch, default: current local branch]
# Jobs are then started by hand, e.g.:
#   ssh ubuntu@<ip> "cd /opt/electoraldrift && docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm jobs python run_samples.py"
set -euo pipefail
IP="${1:?usage: update_data.sh <data_public_ip> [branch]}"
BRANCH="${2:-$(git rev-parse --abbrev-ref HEAD)}"   # default: the branch checked out locally
# Jobs regenerate files under reports/ on the VM. Before pulling, any such changes are copied to
# ~/reports-backup-<time> on the VM and reset, so they never block the update (copy them to your machine
# with scp and commit them if you want to keep them in the repository).
ssh "ubuntu@${IP}" "set -e; cd /opt/electoraldrift \
  && if [ -n \"\$(git status --porcelain -- reports)\" ]; then B=~/reports-backup-\$(date +%Y%m%d-%H%M%S); \
       cp -a reports \$B && git checkout -- reports && git clean -fdq reports && echo \"reports/ changes backed up to \$B\"; fi \
  && git fetch origin && git checkout ${BRANCH} && git pull --ff-only origin ${BRANCH} \
  && docker compose --env-file .env -f deploy/data/docker-compose.yml --profile jobs build"
