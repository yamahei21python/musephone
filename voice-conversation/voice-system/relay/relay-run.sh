#!/data/data/com.termux/files/usr/bin/bash
# Relay supervisor: keeps relay.py alive, restarting it if it exits.
# Started detached (setsid+nohup) by setup.sh so it survives the shell.
cd ~/relay || exit 1
while true; do
  echo "$(date '+%Y-%m-%d %H:%M:%S') launcher: starting relay.py" >> ~/relay/relay.log
  python ~/relay/relay.py >> ~/relay/relay.log 2>&1
  # Capture the exit status before anything else runs: a $(...) expansion
  # in the echo below would clobber $? with the status of the substitution.
  rc=$?
  echo "$(date '+%Y-%m-%d %H:%M:%S') launcher: relay.py exited (rc=$rc), restart in 3s" >> ~/relay/relay.log
  sleep 3
done
