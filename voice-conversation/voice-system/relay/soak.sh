#!/bin/bash
# Overnight soak probe for the phone relay: health every 5 min, 1MB pull hourly.
# /health is public; /blob needs the device token (fail-closed since 2026-10-30).
LOG=~/workspace/voice-system/relay/soak.log
TOKEN_FILE=~/relay/.token
i=0
while true; do
  i=$((i+1))
  TS=$(date '+%Y-%m-%d %H:%M:%S')
  # `|| OUT=FAIL` goes after the assignment: the old `$(curl ... || echo FAIL)`
  # concatenated curl's -w output with FAIL ("000 0.83FAIL").
  OUT=$(curl -s -o /dev/null -w "%{http_code} %{time_total}" --max-time 25 \
        http://127.0.0.1:18765/health 2>/dev/null) || OUT="FAIL"
  echo "$TS health $OUT" >> "$LOG"
  if [ $((i % 12)) -eq 0 ]; then
    AUTH=""
    [ -s "$TOKEN_FILE" ] && AUTH="Authorization: Bearer $(cat "$TOKEN_FILE")"
    SPD=$(curl -s -o /dev/null -H "$AUTH" -w "%{speed_download}" --max-time 120 \
          http://127.0.0.1:18765/blob 2>/dev/null) || SPD="FAIL"
    echo "$TS blob_speed_Bps $SPD" >> "$LOG"
  fi
  sleep 300
done
