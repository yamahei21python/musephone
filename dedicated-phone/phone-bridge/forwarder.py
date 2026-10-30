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
from urllib.parse import urlparse

BUFFER = 65536


def proxy_endpoint():
    raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not raw:
        raise SystemExit("HTTPS_PROXY is not set; cannot locate the runtime proxy")
    u = urlparse(raw)
    host = u.hostname
    if not host:
        raise SystemExit("could not parse proxy host from HTTPS_PROXY")
    auth = ""
    if u.username:
        import base64
        creds = f"{u.username}:{u.password or ''}".encode()
        auth = "Proxy-Authorization: Basic " + base64.b64encode(creds).decode() + "\r\n"
    # Tailscale doc: reuse the runtime proxy with only its port changed to 3130.
    return host, 3130, auth


def keepalive(sock):
    """Let the OS notice a peer that vanished without sending a FIN.

    The tunnel is idle most of the time (adb sends nothing between
    commands), so a dead path would otherwise leave a half-open socket
    that never errors and never frees its two relay threads.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # Idle/interval/count names differ between Linux and macOS; apply
        # whichever this platform has and ignore the rest.
        for names, value in ((("TCP_KEEPIDLE", "TCP_KEEPALIVE"), 60),
                             (("TCP_KEEPINTVL",), 15),
                             (("TCP_KEEPCNT",), 4)):
            for name in names:
                if hasattr(socket, name):
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
                    except OSError:
                        pass
                    break
    except OSError:
        pass


def open_tunnel(target_host, target_port):
    phost, pport, auth = proxy_endpoint()
    s = socket.create_connection((phost, pport), timeout=30)
    req = (
        f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
        f"Host: {target_host}:{target_port}\r\n"
        f"{auth}"
        f"Proxy-Connection: keep-alive\r\n\r\n"
    )
    s.sendall(req.encode())
    # Read response headers (byte by byte is slow; read until CRLFCRLF)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise ConnectionError("proxy closed connection during CONNECT")
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
    if " 200 " not in f"{status_line} ":
        raise ConnectionError(f"CONNECT failed: {status_line}")
    # The handshake timeout must not survive into the relay phase: left at
    # 30 s, an idle connection (adb sends nothing between commands) raised
    # TimeoutError inside relay() and tore the tunnel down every 30 s.
    s.settimeout(None)
    keepalive(s)
    return s, rest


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
        upstream, rest = open_tunnel(target_host, target_port)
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
