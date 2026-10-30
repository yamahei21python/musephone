#!/bin/bash
# Installs the public tunnel (Serveo via SSH through the egress proxy) as a
# systemd system service. Cloudflare Quick Tunnel was the first choice but
# cloudflared dials directly and this VM has no direct egress (proxy-only),
# so the SSH-based tunnel is used instead: SSH honours the proxy via
# ProxyCommand+socat. Unit files under /etc do not survive VM replacement;
# re-run this script after a replacement.
set -e
cat > /etc/systemd/system/voice-tunnel.service <<'UNIT'
[Unit]
Description=Voice backend public tunnel (Serveo via SSH+proxy)
After=network.target voice-queue.service
Wants=voice-queue.service

[Service]
Type=simple
User=root
ExecStart=/usr/bin/ssh -i /home/user/.ssh/id_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=/home/user/.ssh/known_hosts -o StrictHostKeyChecking=accept-new -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o "ProxyCommand=socat - PROXY:hatch-egress-proxy:serveo.net:443,proxyport=3128" -p 443 -R 80:127.0.0.1:8765 serveo.net
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable voice-tunnel.service
systemctl restart voice-tunnel.service
systemctl --no-pager status voice-tunnel.service | head -6
