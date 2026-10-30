#!/bin/bash
# Installs the phone-bridge watchdog as a systemd system service.
# Unit files under /etc do not survive VM replacement; re-run this script
# after a replacement (all other files live in ~/workspace and persist).
set -e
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
WorkingDirectory=/home/user/workspace/tools/phone-bridge
Environment=HTTPS_PROXY=$PROXY
Environment=https_proxy=$PROXY
ExecStart=/usr/bin/python3 /home/user/workspace/tools/phone-bridge/watchdog.py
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
ExecStart=/usr/bin/python3 /home/user/workspace/tools/phone-bridge/cleanup.py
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
