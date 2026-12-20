#!/usr/bin/env python3
"""VM -> Pi 直結TCP (SSH層なし)。

VMはtailnetに直接参加しておらず、到達経路はruntimeプロキシの
HTTP CONNECT (port 3130 = Tailscale) のみ。UDP/ICMPは通らない
(2026-12-20実測・docs/devices/tailscale.md)。
現行SSH逆転送は CONNECT -> SSHチャネル -> 逆転送TCP と二重包装で、
直結は CONNECT -> PiのTCPリスナ と1枚少ない。
プロキシ認証情報は環境変数から読むだけで保存・ログ出力しない。
"""
import base64
import os
import socket
import urllib.parse

PI_HOST = os.environ.get("MUSEPHONE_PI_HOST", "100.64.0.1")
DEFAULT_PROXY_PORT = 3130


def _proxy_url():
    """HTTPS_PROXY を解析して返す。未設定・不正は明確な RuntimeError。"""
    url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not url:
        raise RuntimeError(
            "HTTPS_PROXY が未設定: CONNECTプロキシURL "
            "(例 http://127.0.0.1:3130) を設定すること")
    u = urllib.parse.urlparse(url)
    if not u.hostname:
        raise RuntimeError(f"HTTPS_PROXY のURLにホスト名がない: {url!r}")
    return u


def connect_direct(host=PI_HOST, port=19001, timeout=30):
    """プロキシCONNECT経由で host:port へTCP接続し socket を返す。"""
    u = _proxy_url()
    proxy_port = u.port or DEFAULT_PROXY_PORT
    s = socket.create_connection((u.hostname, proxy_port), timeout=timeout)
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if u.username:
        cred = base64.b64encode(
            f"{urllib.parse.unquote(u.username)}:"
            f"{urllib.parse.unquote(u.password or '')}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {cred}")
    s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            s.close()
            raise ConnectionError("proxy closed during CONNECT")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0]
    if b" 200" not in status:
        s.close()
        raise ConnectionError(f"CONNECT failed: {status!r}")
    rest = buf.split(b"\r\n\r\n", 1)[1]
    if rest:
        # 相手が即送したバイト。呼び出し側が読めるよう先頭に積む代わりに
        # ここでは想定外として扱う (Pi側は認証待ちで先に送らない設計)。
        s.close()
        raise ConnectionError(f"unexpected early data: {len(rest)} bytes")
    s.settimeout(None)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s
