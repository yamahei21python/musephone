#!/bin/bash
# Prints the current public tunnel URL (latest one in the service log).
journalctl -u voice-tunnel.service --no-pager -o cat 2>/dev/null \
  | grep -oE 'https://[a-zA-Z0-9.-]+\.(serveousercontent\.com|serveo\.net)' \
  | tail -1
