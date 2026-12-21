#!/usr/bin/env bash
# Configure the private-network interface on a VM where it was attached after first boot (the app VM),
# and let the private subnet through ufw. Run as root on the VM:
#   ssh ubuntu@<app_public_ip> 'sudo bash -s' < deploy/scripts/enable_private_nic.sh
set -euo pipefail
PRIVATE_CIDR="${PRIVATE_CIDR:-10.10.0.0/24}"
PUB=$(ip route show default | awk '{print $5; exit}')
for i in $(ls /sys/class/net | grep -E '^(ens|eth)'); do
  if [ "$i" != "$PUB" ] && ! ip -4 addr show "$i" | grep -q inet; then
    printf 'network:\n  version: 2\n  ethernets:\n    %s:\n      dhcp4: true\n      dhcp4-overrides:\n        use-routes: false\n' "$i" \
      > /etc/netplan/60-private.yaml
    chmod 600 /etc/netplan/60-private.yaml
    netplan apply
    echo "configured $i"
  fi
done
ufw allow from "$PRIVATE_CIDR"
ip -br -4 addr
