#!/bin/sh
# Pair the bridge with the pump once. Pass --forget to replace an old bond.
set -e
if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo." >&2
  exit 1
fi
systemctl stop grundfos-bridge 2>/dev/null || true
set -a
. /etc/grundfos-bridge.env
set +a
exec python3 /opt/grundfos-bluetooth/bridge/grundfos_bridge.py pair "$@"
