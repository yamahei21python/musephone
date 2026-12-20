#!/usr/bin/env python3
"""
TCP forwarder: local port -> (HTTP CONNECT via Muse runtime Tailscale proxy) -> tailnet target.

Why: Muse's Tailscale client reaches tailnet TCP services through the runtime proxy
(HTTPS_PROXY with its port changed to 3130). adb cannot speak HTTP CONNECT, so this
forwarder listens on 127.0.0.1:<listen> and relays each connection through a
CONNECT tunnel to <target-host>:<target-port> on the tailnet.

Usage:
  forwarder.py --target-host 100.x.x.x --target-port 5555 --listen-port 15555
Then:
  adb connect 127.0.0.1:15555
"""
import argparse
import os
import socket
import sys
import threading

# 単体配備時は repo root 相当 (../..) に musephone/ を配置すること。
_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from musephone.common.tunnel import keepalive, open_tunnel  # noqa: E402

BUFFER = 65536
PROXY_PORT = 3130


def relay(a, b, initial=b""):
    try:
        if initial:
            b.sendall(initial)
        while True:
            data = a.recv(BUFFER)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (a, b):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(client, target_host, target_port):
    try:
        upstream, rest = open_tunnel(
            target_host, target_port, proxy_port=PROXY_PORT,
            allow_early_data=True, keepalive=True, nodelay=False)
    except Exception as e:  # noqa: BLE001
        print(f"[forwarder] tunnel error: {e}", file=sys.stderr, flush=True)
        client.close()
        return
    keepalive(client)
    t = threading.Thread(target=relay, args=(client, upstream), daemon=True)
    t.start()
    relay(upstream, client, initial=rest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-host", required=True, help="tailnet IP of the phone (100.x.x.x)")
    ap.add_argument("--target-port", type=int, default=5555)
    ap.add_argument("--listen-port", type=int, default=15555)
    args = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.listen_port))
    srv.listen(5)
    print(
        f"[forwarder] 127.0.0.1:{args.listen_port} -> {args.target_host}:{args.target_port} via tailscale proxy",
        flush=True,
    )
    while True:
        client, _ = srv.accept()
        threading.Thread(
            target=handle, args=(client, args.target_host, args.target_port), daemon=True
        ).start()


if __name__ == "__main__":
    main()
