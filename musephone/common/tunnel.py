"""HTTP CONNECT プロキシ経由のTCPトンネル共通処理 (stdlib のみ)。

VMはtailnetに直接参加しておらず、到達経路はruntimeプロキシの
HTTP CONNECT (port 3130 = Tailscale) のみ。UDP/ICMPは通らない
(2026-12-20実測・docs/devices/tailscale.md)。
HTTPS_PROXY のポートは egress 用 (3128) を指すことがあるため、
connect_direct は URL のポートを使わず、ホストと認証情報だけを借りて
Tailscale 用ポート (既定 3130、MUSEPHONE_PROXY_PORT で上書き可) へ接続する。
現行SSH逆転送は CONNECT -> SSHチャネル -> 逆転送TCP と二重包装で、
直結は CONNECT -> PiのTCPリスナ と1枚少ない。
プロキシ認証情報は環境変数から読むだけで保存・ログ出力しない。

phone-call (link_direct) と phone-bridge (forwarder) の両方から使う。
phone-call 側のモジュールは import しない (循環import回避)。
"""
import base64
import os
import socket
import urllib.parse

PI_HOST = os.environ.get("MUSEPHONE_PI_HOST", "100.64.0.1")
DEFAULT_PROXY_PORT = 3130
PROXY_PORT_ENV = "MUSEPHONE_PROXY_PORT"

_MISSING_PROXY_MSG = (
    "HTTPS_PROXY が未設定: CONNECTプロキシURL "
    "(例 http://127.0.0.1:3130) を設定すること")
_FWD_MISSING_PROXY_MSG = (
    "HTTPS_PROXY is not set; cannot locate the runtime proxy")
_FWD_BAD_HOST_MSG = "could not parse proxy host from HTTPS_PROXY"


MAX_HEADER_BYTES = 65536


def redact_proxy_url(url=None):
    """認証情報を除いた scheme://host[:port] を返す。不正なら固定文言。"""
    if url is None:
        url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    try:
        u = urllib.parse.urlparse(url)
        scheme = u.scheme or "http"
        host = u.hostname
    except ValueError:
        return "<invalid proxy URL>"
    if not host:
        return "<invalid proxy URL>"
    try:
        port = u.port
    except ValueError:
        port = None
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"


def _proxy_url():
    """HTTPS_PROXY を解析して返す。未設定・不正は明確な RuntimeError。"""
    url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not url:
        raise RuntimeError(_MISSING_PROXY_MSG)
    u = urllib.parse.urlparse(url)
    if not u.hostname:
        raise RuntimeError(
            f"HTTPS_PROXY のURLにホスト名がない: {redact_proxy_url(url)}")
    return u


def tailscale_proxy_port():
    """Tailscale到達用CONNECTプロキシのポートを返す。

    HTTPS_PROXY のポートは egress 用 (3128) のことがあり、tailnet へは
    届かないため使わない。既定は DEFAULT_PROXY_PORT (3130)、
    MUSEPHONE_PROXY_PORT で上書きできる。不正値は RuntimeError。
    """
    raw = os.environ.get(PROXY_PORT_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_PROXY_PORT
    try:
        port = int(raw.strip(), 10)
    except ValueError as e:
        raise RuntimeError(
            f"{PROXY_PORT_ENV} が不正: 1〜65535 の整数を指定すること") from e
    if not 1 <= port <= 65535:
        raise RuntimeError(
            f"{PROXY_PORT_ENV} が不正: 1〜65535 の整数を指定すること")
    return port


def proxy_endpoint(proxy_port=None, *, error_cls=RuntimeError,
                   missing_msg=_MISSING_PROXY_MSG, bad_host_msg=None,
                   unquote=True):
    """HTTPS_PROXY を解析し (host, port, auth_header) を返す。

    proxy_port: 指定時はURLのポートより優先 (forwarder は 3130 固定)。
    auth_header: "Proxy-Authorization: Basic ..." (認証不要なら空文字)。
    """
    url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not url:
        raise error_cls(missing_msg)
    u = urllib.parse.urlparse(url)
    if not u.hostname:
        if bad_host_msg is not None:
            raise error_cls(bad_host_msg)
        raise error_cls(
            f"HTTPS_PROXY のURLにホスト名がない: {redact_proxy_url(url)}")
    if proxy_port is not None:
        port = proxy_port
    else:
        try:
            port = u.port or DEFAULT_PROXY_PORT
        except ValueError as e:
            raise error_cls(
                f"HTTPS_PROXY のポートが不正: {redact_proxy_url(url)}") from e
    auth = ""
    if u.username:
        user, password = u.username, u.password or ""
        if unquote:
            user = urllib.parse.unquote(user)
            password = urllib.parse.unquote(password)
        cred = base64.b64encode(f"{user}:{password}".encode()).decode()
        auth = f"Proxy-Authorization: Basic {cred}"
    return u.hostname, port, auth


def connect_direct(host=PI_HOST, port=19001, timeout=30):
    """プロキシCONNECT経由で host:port へTCP接続し socket を返す。

    HTTPS_PROXY からはホストと認証情報だけを使い、ポートは
    tailscale_proxy_port() (既定 3130) を使う。URL のポートは
    egress 用 (3128) のことがあり tailnet へ届かないため。
    URL のポート表記自体が壊れている場合は従来どおりエラーにする。
    """
    u = _proxy_url()
    try:
        _ = u.port
    except ValueError as e:
        raise RuntimeError(
            f"HTTPS_PROXY のポートが不正: {redact_proxy_url(u.geturl())}") from e
    proxy_port = tailscale_proxy_port()
    s = socket.create_connection((u.hostname, proxy_port), timeout=timeout)
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if u.username:
        cred = base64.b64encode(
            f"{urllib.parse.unquote(u.username)}:"
            f"{urllib.parse.unquote(u.password or '')}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {cred}")
    try:
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("proxy closed during CONNECT")
            buf += chunk
            if len(buf) > MAX_HEADER_BYTES:
                raise ConnectionError(
                    f"CONNECT response headers exceed {MAX_HEADER_BYTES} bytes")
    except OSError:
        s.close()
        raise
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
    try:
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        s.close()
        raise
    return s


def _apply_keepalive(sock):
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


def keepalive(sock):
    """TCP keepalive を設定 (失敗は無視)。"""
    _apply_keepalive(sock)


def open_tunnel(target_host, target_port, *, proxy_port=None,
                allow_early_data=True, keepalive=True, nodelay=False,
                proxy_error_cls=SystemExit,
                proxy_missing_msg=_FWD_MISSING_PROXY_MSG,
                proxy_bad_host_msg=_FWD_BAD_HOST_MSG):
    """CONNECT トンネルを開き (socket, early_data) を返す。

    forwarder 向け既定値: proxy_endpoint 例外は SystemExit、early data は
    先頭バイトとして返す (rest)、keepalive あり。nodelay=True で
    TCP_NODELAY を有効化。

    proxy_endpoint に unquote=False を渡すのは、forwarder の既存送信バイト
    (URLパーセントエンコード済みの認証情報をそのまま使う) を変えないため。
    connect_direct 側は unquote=True でデコードする非対称だが意図的。
    """
    phost, pport, auth = proxy_endpoint(
        proxy_port=proxy_port, error_cls=proxy_error_cls,
        missing_msg=proxy_missing_msg, bad_host_msg=proxy_bad_host_msg,
        unquote=False)
    s = socket.create_connection((phost, pport), timeout=30)
    req = (
        f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
        f"Host: {target_host}:{target_port}\r\n"
        + (f"{auth}\r\n" if auth else "")
        + "Proxy-Connection: keep-alive\r\n\r\n"
    )
    try:
        s.sendall(req.encode())
        # Read response headers (byte by byte is slow; read until CRLFCRLF)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError(
                    "proxy closed connection during CONNECT")
            buf += chunk
            if len(buf) > MAX_HEADER_BYTES:
                raise ConnectionError(
                    f"CONNECT response headers exceed {MAX_HEADER_BYTES} bytes")
    except OSError:
        s.close()
        raise
    head, _, rest = buf.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
    if " 200 " not in f"{status_line} ":
        s.close()
        raise ConnectionError(f"CONNECT failed: {status_line}")
    if rest and not allow_early_data:
        s.close()
        raise ConnectionError(f"unexpected early data: {len(rest)} bytes")
    # The handshake timeout must not survive into the relay phase: left at
    # 30 s, an idle connection (adb sends nothing between commands) raised
    # TimeoutError inside relay() and tore the tunnel down every 30 s.
    try:
        s.settimeout(None)
        if keepalive:
            _apply_keepalive(s)
        if nodelay:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        s.close()
        raise
    return s, rest
