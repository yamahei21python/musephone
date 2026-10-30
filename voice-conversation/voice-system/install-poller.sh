#!/bin/bash
# Install/reinstall the vm-poller systemd unit (units under /etc do not
# survive VM replacement; rerun this after one, like install-service.sh).
set -e
sudo cp "$(dirname "$0")/relay/vm-poller.service" /etc/systemd/system/vm-poller.service
sudo systemctl daemon-reload
sudo systemctl enable vm-poller.service
sudo systemctl restart vm-poller.service
systemctl --no-pager status vm-poller.service | head -8
