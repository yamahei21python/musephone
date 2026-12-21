#!/bin/bash
# Installs the voice backend as a systemd system service.
# Unit files under /etc do not survive VM replacement; re-run after replacement.
set -e
umask 077
PROXY="${HTTPS_PROXY:-${https_proxy:-}}"
if [ -z "$PROXY" ]; then
  echo "HTTPS_PROXY is not set in this shell; cannot bake the proxy into the unit" >&2
  exit 1
fi
cat > /etc/systemd/system/voice-queue.service <<UNIT
[Unit]
Description=Voice conversation backend (requirements v1.3)
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/home/user/workspace/voice-system
Environment=HF_HOME=/home/user/.cache/huggingface
Environment=HTTPS_PROXY=$PROXY
Environment=https_proxy=$PROXY
ExecStart=/usr/bin/python3 /home/user/workspace/voice-system/queue_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable voice-queue.service
systemctl restart voice-queue.service
systemctl --no-pager status voice-queue.service | head -6
