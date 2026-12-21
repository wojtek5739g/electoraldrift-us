#!/usr/bin/env bash
# Allow SSH from one more IP on BOTH running VMs (cloud-init only applies admin_cidrs on first boot).
# You must currently be able to SSH in (i.e. connect from an IP that is already allowed).
#   bash deploy/scripts/allow_ssh.sh 31.0.0.1          # one more address
#   bash deploy/scripts/allow_ssh.sh                   # your current address (from ifconfig.me)
# Also add the address to admin_cidrs in terraform.tfvars, so new VMs get it too.
set -euo pipefail
NEW_IP="${1:-$(curl -4 -fsS https://ifconfig.me)}"
cd "$(dirname "$0")/../terraform"
for HOST in "$(terraform output -raw app_public_ip)" "$(terraform output -raw data_public_ip)"; do
  echo "== $HOST: allowing SSH from ${NEW_IP}/32"
  ssh -o ConnectTimeout=10 "ubuntu@${HOST}" \
    "sudo ufw allow from ${NEW_IP}/32 to any port 22 proto tcp && sudo ufw status | grep 22/tcp" \
    || echo "   could not connect to $HOST from this IP - skip it, or use: ssh -J ubuntu@<other_vm> ubuntu@<private_ip>"
done
