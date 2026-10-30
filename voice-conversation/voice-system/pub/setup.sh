#!/data/data/com.termux/files/usr/bin/bash
# Relay setup inside Termux. Fetched from the VM via the public tunnel:
#   curl -sO <tunnel-base>/pub/setup.sh && BASE=<tunnel-base> bash setup.sh
# BASE is required (tunnel URLs rotate; a baked-in default would be stale).
# Fetches verify non-empty files and retry: a failed download must never
# leave a 0-byte file behind (that failure mode bit us once).
set -x
if [ -z "${BASE:-}" ]; then echo "ERROR: BASE not set"; exit 1; fi
termux-wake-lock
pkg install -y python
mkdir -p ~/relay
cd ~/relay
fetch() {
  for i in 1 2 3 4 5; do
    curl -sO --retry 3 --retry-all-errors "$BASE/pub/$1"
    [ -s "$1" ] && return 0
    sleep 3
  done
  echo "FETCH FAILED: $1"
  return 1
}
fetch relay.py || exit 1
fetch relay-run.sh || exit 1
fetch client.html || exit 1
wc -c relay.py relay-run.sh client.html
pkill -f "relay-run.sh" 2>/dev/null || true
pkill -f "relay.py" 2>/dev/null || true
sleep 2
setsid nohup bash ~/relay/relay-run.sh > ~/relay/launcher.out 2>&1 &
sleep 4
curl -s http://127.0.0.1:18765/health
echo "RELAY SETUP DONE"
