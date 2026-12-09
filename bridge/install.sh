#!/bin/sh
# Install the Grundfos Bluetooth-to-MQTT bridge on Raspberry Pi OS (Lite).
# Run from anywhere:  curl -sSL https://raw.githubusercontent.com/tastyfrankfurt/grundfos-bluetooth/master/bridge/install.sh | sudo sh
set -e

REPO=https://github.com/tastyfrankfurt/grundfos-bluetooth.git
DIR=/opt/grundfos-bluetooth
BRANCH=${BRANCH:-master}

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo." >&2
  exit 1
fi

. /etc/os-release
if [ "${VERSION_ID:-0}" -lt 13 ] 2>/dev/null; then
  echo "This needs Raspberry Pi OS based on Debian 13 (Trixie) or newer; found ${PRETTY_NAME}." >&2
  echo "Flash a current Raspberry Pi OS Lite (32-bit) image with Raspberry Pi Imager." >&2
  exit 1
fi

echo "Installing packages (Debian builds, so nothing has to compile on a Pi Zero)..."
apt-get update
apt-get install -y git bluez python3 python3-bleak python3-dbus-fast python3-paho-mqtt

if [ -d "$DIR/.git" ]; then
  echo "Updating $DIR..."
  git -C "$DIR" fetch --depth 1 origin "$BRANCH"
  git -C "$DIR" checkout -q -B "$BRANCH" FETCH_HEAD
else
  git clone --depth 1 --branch "$BRANCH" "$REPO" "$DIR"
fi

if [ ! -f /etc/grundfos-bridge.env ]; then
  install -m 600 "$DIR/bridge/grundfos-bridge.env.example" /etc/grundfos-bridge.env
  echo "Created /etc/grundfos-bridge.env"
fi

install -m 644 "$DIR/bridge/grundfos-bridge.service" /etc/systemd/system/grundfos-bridge.service
systemctl daemon-reload
rfkill unblock bluetooth 2>/dev/null || true
systemctl enable --now bluetooth

cat <<'MSG'

Installed. Next:
  1. sudo nano /etc/grundfos-bridge.env      (MQTT host, user and password)
  2. sudo /opt/grundfos-bluetooth/bridge/pair.sh
     and press Connect on the pump when asked
  3. sudo systemctl enable --now grundfos-bridge
MSG
