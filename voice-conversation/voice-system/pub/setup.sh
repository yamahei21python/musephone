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
  name=$1
  i=1
  while [ "$i" -le "${FETCH_ATTEMPTS:-5}" ]; do
    rm -f "$name.part"
    # -fsS: HTTP 404/500 must fail, not save an error page as the script.
    if curl -fsS --max-time 60 -o "$name.part" "$BASE/pub/$name" \
       && verify_download "$name" "$name.part"; then
      mv "$name.part" "$name"
      return 0
    fi
    rm -f "$name.part"
    sleep "${FETCH_SLEEP:-3}"
    i=$((i+1))
  done
  echo "FETCH FAILED: $name"
  return 1
}
verify_download() {
  case "$1" in
    relay.py) grep -q 'relay.py' "$2" ;;
    relay-run.sh) grep -q 'relay.py' "$2" ;;
    client.html) grep -q -E '<!DOCTYPE html>|<html' "$2" ;;
    *) grep -q . "$2" ;;
  esac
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
