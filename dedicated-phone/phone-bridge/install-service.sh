#!/bin/bash
# リポジトリルート (例: ~/musephone) の dedicated-phone/phone-bridge 前提。実機での新パス配備は未検証。
# Installs the phone-bridge watchdog as a systemd system service.
set -e
BRIDGE_DIR="$(cd "$(dirname "$0")" && pwd)"
case "$BRIDGE_DIR" in
  *" "*)
    echo "BRIDGE_DIR contains spaces: $BRIDGE_DIR; systemd unit cannot be generated" >&2
    exit 1
    ;;
esac
for f in watchdog.py cleanup.py; do
  if [ ! -f "$BRIDGE_DIR/$f" ]; then
    echo "Missing required file: $BRIDGE_DIR/$f" >&2
    exit 1
  fi
done
PLATFORM_TOOLS="${MUSEPHONE_PLATFORM_TOOLS:-$BRIDGE_DIR/../platform-tools}"
if [ -x "$PLATFORM_TOOLS/adb" ]; then
  PLATFORM_TOOLS="$(cd "$PLATFORM_TOOLS" && pwd)"
  PLATFORM_TOOLS_ENV="Environment=MUSEPHONE_PLATFORM_TOOLS=$PLATFORM_TOOLS"
else
  echo "WARNING: adb not executable at $PLATFORM_TOOLS/adb; MUSEPHONE_PLATFORM_TOOLS not set in unit" >&2
  PLATFORM_TOOLS_ENV=""
fi
PROXY="${HTTPS_PROXY:-${https_proxy:-}}"
if [ -z "$PROXY" ]; then
  echo "HTTPS_PROXY is not set in this shell; cannot bake the proxy into the unit" >&2
  exit 1
fi
cat > /etc/systemd/system/phone-bridge.service <<EOF
[Unit]
Description=Phone bridge watchdog (forwarder + adb auto-reconnect)
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=$BRIDGE_DIR
Environment=HTTPS_PROXY=$PROXY
Environment=https_proxy=$PROXY
$PLATFORM_TOOLS_ENV
ExecStart=/usr/bin/python3 $BRIDGE_DIR/watchdog.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable phone-bridge.service
systemctl restart phone-bridge.service
systemctl --no-pager status phone-bridge.service | head -12

# Weekly cleanup of logs/screenshots older than 30 days
cat > /etc/systemd/system/phone-bridge-cleanup.service <<EOF
[Unit]
Description=Phone bridge log cleanup (30-day retention)

[Service]
Type=oneshot
User=root
ExecStart=/usr/bin/python3 $BRIDGE_DIR/cleanup.py
EOF
cat > /etc/systemd/system/phone-bridge-cleanup.timer <<EOF
[Unit]
Description=Weekly phone bridge cleanup

[Timer]
OnCalendar=weekly
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now phone-bridge-cleanup.timer
systemctl list-timers phone-bridge-cleanup.timer --no-pager | head -4
