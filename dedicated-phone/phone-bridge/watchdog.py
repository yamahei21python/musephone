#!/usr/bin/env python3
"""
Watchdog for the phone bridge: keeps the forwarder process and the adb
connection alive (auto-reconnect).

Behaviour, every `check_interval_seconds`:
  1. If nothing listens on the local forwarder port, (re)start forwarder.py
     targeting config phone_ip:phone_port.
  2. If the adb device is not in state "device" (missing / offline /
     unauthorized), run disconnect + connect and verify with a shell probe.
State changes are logged to logs/watchdog-YYYYMMDD.log (no spam: steady
state logs a heartbeat once per hour only).

Limits: after the phone reboots, its ADB port 5555 is closed until the user
re-runs `adb tcpip 5555` (or reads the new wireless-debugging port), so the
watchdog can only wait and keep trying gently; it logs that state.
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

# 単体配備時は repo root 相当 (../..) に musephone/ を配置すること。
_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from musephone.common.adb import AdbTarget  # noqa: E402

BASE = Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text())
ADB = str(BASE.parent / "platform-tools" / "adb")
SERIAL = CFG["serial"]
INTERVAL = CFG.get("check_interval_seconds", 45)
LOGDIR = BASE / "logs"

target = AdbTarget(ADB, SERIAL)


def log(msg):
    LOGDIR.mkdir(parents=True, exist_ok=True)
    path = LOGDIR / ("watchdog-" + time.strftime("%Y%m%d") + ".log")
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}"
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def port_listening(port):
    s = socket.socket()
    s.settimeout(2)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def device_state():
    try:
        r = target.run("devices", timeout=20, use_serial=False, retry=False)
    except Exception as e:  # noqa: BLE001
        return f"error:{e}"
    for line in r.stdout.splitlines():
        if line.startswith(SERIAL):
            parts = line.split()
            return parts[1] if len(parts) > 1 else "unknown"
    return "absent"


def probe():
    try:
        r = target.run("shell", "echo", "ok", timeout=25, retry=False)
        return "ok" in r.stdout
    except Exception:  # noqa: BLE001
        return False


def reconnect():
    try:
        target.disconnect(timeout=20)
    except Exception:  # noqa: BLE001
        pass
    try:
        r = target.connect(timeout=60)
        return (r.stdout + r.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return f"connect error: {e}"


def main():
    log(f"watchdog started (serial={SERIAL}, target={CFG['phone_ip']}:{CFG['phone_port']})")
    fwd_proc = None
    fwd_log = None
    last_state = None
    last_heartbeat = 0
    while True:
        try:
            # 1. forwarder
            if not port_listening(CFG["listen_port"]):
                log("forwarder not listening; starting it")
                # Close the previous handle before reopening: every restart
                # used to leak one file descriptor.
                if fwd_log is not None:
                    try:
                        fwd_log.close()
                    except OSError:
                        pass
                fwd_log = open(BASE / "forwarder.log", "ab")
                fwd_proc = subprocess.Popen(
                    [sys.executable, str(BASE / "forwarder.py"),
                     "--target-host", CFG["phone_ip"],
                     "--target-port", str(CFG["phone_port"]),
                     "--listen-port", str(CFG["listen_port"])],
                    stdout=fwd_log,
                    stderr=subprocess.STDOUT,
                )
                time.sleep(2)

            # 2. adb connection
            state = device_state()
            if state == "device":
                if probe():
                    if last_state != "ok":
                        log("connection healthy")
                        last_state = "ok"
                    elif time.time() - last_heartbeat > 3600:
                        log("heartbeat: connection healthy")
                        last_heartbeat = time.time()
                else:
                    log("device listed but probe failed; reconnecting")
                    log("reconnect: " + reconnect())
                    last_state = "reconnected"
            else:
                log(f"device state is '{state}'; reconnecting")
                log("reconnect: " + reconnect())
                time.sleep(2)
                now = device_state()
                if now == "device" and probe():
                    log("reconnected and healthy")
                    last_state = "ok"
                else:
                    log(f"still not healthy (state={now}); will keep trying each cycle")
                    last_state = "down"
        except Exception as e:  # noqa: BLE001
            log(f"watchdog cycle error: {e}")
            last_state = "error"
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
