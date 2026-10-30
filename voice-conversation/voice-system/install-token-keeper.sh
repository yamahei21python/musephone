#!/bin/bash
# Install/reinstall the Live token keeper as a systemd unit.
# Units under /etc do not survive VM replacement; rerun this after one,
# like install-service.sh and install-poller.sh.
set -e
PROXY="${HTTPS_PROXY:-${https_proxy:-}}"
if [ -z "$PROXY" ]; then
  echo "HTTPS_PROXY is not set in this shell; cannot bake the proxy into the unit" >&2
  exit 1
fi
cat > /etc/systemd/system/voice-token-keeper.service <<UNIT
[Unit]
Description=Gemini Live token keeper (stocks the phone relay mailbox)
After=network.target voice-queue.service
Wants=voice-queue.service

[Service]
Type=simple
User=root
WorkingDirectory=/home/user/workspace/voice-system
Environment=HTTPS_PROXY=$PROXY
Environment=https_proxy=$PROXY
ExecStart=/usr/bin/python3 /home/user/workspace/voice-system/token_keeper.py --interval 120 --target 2
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable voice-token-keeper.service
systemctl restart voice-token-keeper.service
systemctl --no-pager status voice-token-keeper.service | head -8
