import base64
import os
import socket
import threading
import unittest
from unittest import mock

from musephone.common import tunnel


def _clear_proxy():
    return mock.patch.dict(
        os.environ,
        {"HTTPS_PROXY": "", "https_proxy": "",
         tunnel.PROXY_PORT_ENV: ""},
        clear=False)


def _set_proxy(url, proxy_port_env=""):
    return mock.patch.dict(
        os.environ,
        {"HTTPS_PROXY": url, "https_proxy": "",
         tunnel.PROXY_PORT_ENV: proxy_port_env},
        clear=False)


class MissingProxyTest(unittest.TestCase):
    def test_proxy_endpoint_missing_raises_with_message(self):
        with _clear_proxy():
            with self.assertRaises(RuntimeError) as cm:
                tunnel.proxy_endpoint()
        self.assertEqual(str(cm.exception), tunnel._MISSING_PROXY_MSG)

    def test_proxy_endpoint_custom_error_cls_and_messages(self):
        with _clear_proxy():
            with self.assertRaises(SystemExit) as cm:
                tunnel.proxy_endpoint(
                    error_cls=SystemExit,
                    missing_msg=tunnel._FWD_MISSING_PROXY_MSG)
        self.assertEqual(str(cm.exception), tunnel._FWD_MISSING_PROXY_MSG)

    def test_open_tunnel_default_missing_raises_system_exit(self):
        with _clear_proxy():
            with self.assertRaises(SystemExit) as cm:
                tunnel.open_tunnel("10.0.0.1", 19001)
        self.assertEqual(str(cm.exception), tunnel._FWD_MISSING_PROXY_MSG)

    def test_proxy_endpoint_bad_host_message(self):
        with _set_proxy("http://:3130"):
            with self.assertRaises(RuntimeError) as cm:
                tunnel.proxy_endpoint(bad_host_msg=tunnel._FWD_BAD_HOST_MSG)
        self.assertEqual(str(cm.exception), tunnel._FWD_BAD_HOST_MSG)


class ProxyEndpointTest(unittest.TestCase):
    def test_port_priority_arg_over_url_over_default(self):
        with _set_proxy("http://127.0.0.1:9999"):
            self.assertEqual(tunnel.proxy_endpoint(proxy_port=3130)[:2],
                             ("127.0.0.1", 3130))
            self.assertEqual(tunnel.proxy_endpoint()[:2],
                             ("127.0.0.1", 9999))
        with _set_proxy("http://127.0.0.1"):
            self.assertEqual(tunnel.proxy_endpoint()[:2],
                             ("127.0.0.1", tunnel.DEFAULT_PROXY_PORT))

    def test_basic_auth_base64_and_unquote(self):
        with _set_proxy("http://us%40er:p%3Ass@127.0.0.1:3130"):
            host, port, auth = tunnel.proxy_endpoint()
        self.assertEqual((host, port), ("127.0.0.1", 3130))
        expected = base64.b64encode(b"us@er:p:ss").decode()
        self.assertEqual(auth, f"Proxy-Authorization: Basic {expected}")

    def test_unquote_false_keeps_raw_credentials(self):
        with _set_proxy("http://us%40er:p%3Ass@127.0.0.1:3130"):
            _, _, auth = tunnel.proxy_endpoint(unquote=False)
        expected = base64.b64encode(b"us%40er:p%3Ass").decode()
        self.assertEqual(auth, f"Proxy-Authorization: Basic {expected}")

    def test_no_auth_gives_empty_header(self):
        with _set_proxy("http://127.0.0.1:3130"):
            _, _, auth = tunnel.proxy_endpoint()
        self.assertEqual(auth, "")


class _FakeProxy:
    def __init__(self, response):
        self.response = response
        self.received = b""
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(2)
            data = b""
            while b"\r\n\r\n" not in data:
                try:
                    chunk = conn.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
            self.received = data
            try:
                conn.sendall(self.response)
            except OSError:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        self._t.join(timeout=2)


class OpenTunnelTest(unittest.TestCase):
    def test_open_tunnel_success_with_early_data(self):
        proxy = _FakeProxy(
            b"HTTP/1.1 200 Connection established\r\n\r\nhello")
        try:
            with _set_proxy(f"http://127.0.0.1:{proxy.port}"):
                sock, early = tunnel.open_tunnel(
                    "10.0.0.2", 19001, keepalive=False)
            try:
                self.assertEqual(early, b"hello")
                self.assertIsNone(sock.gettimeout())
            finally:
                sock.close()
            self.assertTrue(
                proxy.received.startswith(
                    b"CONNECT 10.0.0.2:19001 HTTP/1.1\r\n"))
        finally:
            proxy.close()

    def test_open_tunnel_early_data_rejected(self):
        proxy = _FakeProxy(
            b"HTTP/1.1 200 Connection established\r\n\r\nearly")
        try:
            with _set_proxy(f"http://127.0.0.1:{proxy.port}"):
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.open_tunnel(
                        "10.0.0.2", 19001, allow_early_data=False,
                        keepalive=False)
            self.assertIn("early data", str(cm.exception))
        finally:
            proxy.close()

    def test_open_tunnel_non_200_raises_connection_error(self):
        proxy = _FakeProxy(b"HTTP/1.1 407 Proxy Auth Required\r\n\r\n")
        try:
            with _set_proxy(f"http://127.0.0.1:{proxy.port}"):
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.open_tunnel(
                        "10.0.0.2", 19001, keepalive=False)
            self.assertIn("CONNECT failed", str(cm.exception))
        finally:
            proxy.close()


class _FakeSock:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.sent = b""
        self.closed = False
        self.timeout = 30

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        self.closed = True

    def settimeout(self, t):
        self.timeout = t

    def setsockopt(self, *args):
        pass


class ConnectDirectTest(unittest.TestCase):
    def test_non_200_status_raises_and_closes(self):
        fake = _FakeSock(
            [b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n"])
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake) as conn:
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIn("CONNECT failed", str(cm.exception))
        self.assertTrue(fake.closed)
        conn.assert_called_once_with(("127.0.0.1", 3130), timeout=30)
        self.assertTrue(
            fake.sent.startswith(b"CONNECT 10.0.0.2:19001 HTTP/1.1\r\n"))

    def test_early_data_raises_and_closes(self):
        fake = _FakeSock(
            [b"HTTP/1.1 200 Connection established\r\n\r\nxyz"])
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake):
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIn("early data", str(cm.exception))
        self.assertTrue(fake.closed)

    def test_success_returns_socket_with_auth(self):
        fake = _FakeSock([b"HTTP/1.1 200 Connection established\r\n\r\n"])
        with _set_proxy("http://u:p@127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake):
                sock = tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIs(sock, fake)
        self.assertFalse(fake.closed)
        self.assertIsNone(fake.timeout)
        cred = base64.b64encode(b"u:p").decode()
        self.assertIn(
            f"Proxy-Authorization: Basic {cred}".encode(), fake.sent)

    def test_missing_proxy_raises_runtime_error(self):
        with _clear_proxy():
            with self.assertRaises(RuntimeError) as cm:
                tunnel.connect_direct()
        self.assertEqual(str(cm.exception), tunnel._MISSING_PROXY_MSG)


class TailscaleProxyPortTest(unittest.TestCase):
    """HTTPS_PROXY の egress ポート (3128) ではなく 3130 へ CONNECT する。"""

    def _connect(self, url, proxy_port_env=""):
        fake = _FakeSock([b"HTTP/1.1 200 Connection established\r\n\r\n"])
        with _set_proxy(url, proxy_port_env):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake) as conn:
                sock = tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIs(sock, fake)
        return conn

    def test_egress_port_in_url_is_ignored(self):
        conn = self._connect("http://127.0.0.1:3128")
        conn.assert_called_once_with(
            ("127.0.0.1", tunnel.DEFAULT_PROXY_PORT), timeout=30)

    def test_env_override_takes_priority_over_url_port(self):
        conn = self._connect("http://127.0.0.1:3128", "4444")
        conn.assert_called_once_with(("127.0.0.1", 4444), timeout=30)

    def test_empty_env_uses_default(self):
        with _set_proxy("http://127.0.0.1:3128", "  "):
            self.assertEqual(tunnel.tailscale_proxy_port(),
                             tunnel.DEFAULT_PROXY_PORT)

    def test_invalid_env_raises_without_connecting(self):
        for raw in ("abc", "0", "-1", "70000", "31.30"):
            with self.subTest(raw=raw):
                with _set_proxy("http://127.0.0.1:3128", raw):
                    with mock.patch.object(
                            tunnel.socket, "create_connection") as conn:
                        with self.assertRaises(RuntimeError) as cm:
                            tunnel.connect_direct("10.0.0.2", 19001)
                self.assertIn(tunnel.PROXY_PORT_ENV, str(cm.exception))
                conn.assert_not_called()


class HandshakeErrorCleanupTest(unittest.TestCase):
    """R6-1-03: CONNECT中のsendall/recv OSError/Timeoutでcloseして再raise。"""

    def _assert_cleanup(self, opener, exc):
        for op in ("sendall", "recv"):
            with self.subTest(op=op, exc=type(exc).__name__):
                fake = _FakeSock([])
                error = exc("handshake failure")
                with _set_proxy("http://127.0.0.1:3130"):
                    with mock.patch.object(
                            tunnel.socket, "create_connection",
                            return_value=fake):
                        if op == "sendall":
                            with mock.patch.object(
                                    fake, "sendall", side_effect=error):
                                with self.assertRaises(type(error)) as cm:
                                    opener()
                        else:
                            with mock.patch.object(
                                    fake, "recv", side_effect=error):
                                with self.assertRaises(type(error)) as cm:
                                    opener()
                self.assertIs(cm.exception, error)
                self.assertTrue(fake.closed)

    def test_connect_direct_oserror_and_timeout_close_socket(self):
        for exc in (OSError, TimeoutError):
            self._assert_cleanup(lambda: tunnel.connect_direct(
                "10.0.0.2", 19001), exc)

    def test_open_tunnel_oserror_and_timeout_close_socket(self):
        for exc in (OSError, TimeoutError):
            self._assert_cleanup(lambda: tunnel.open_tunnel(
                "10.0.0.2", 19001, keepalive=False), exc)


class AuthEncodingAsymmetryTest(unittest.TestCase):
    """R6-1-04: open_tunnel(unquote=False) と connect_direct(unquote=True) を固定。"""

    ENCODED_URL = "http://us%40er:p%3Ass@127.0.0.1:3130"

    def test_open_tunnel_sends_raw_percent_encoded_credentials(self):
        fake = _FakeSock(
            [b"HTTP/1.1 200 Connection established\r\n\r\n"])
        with _set_proxy(self.ENCODED_URL):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake):
                sock, early = tunnel.open_tunnel(
                    "10.0.0.2", 19001, keepalive=False)
        self.assertIs(sock, fake)
        self.assertEqual(early, b"")
        raw = base64.b64encode(b"us%40er:p%3Ass").decode()
        decoded = base64.b64encode(b"us@er:p:ss").decode()
        self.assertIn(
            f"Proxy-Authorization: Basic {raw}".encode(), fake.sent)
        self.assertNotIn(
            f"Proxy-Authorization: Basic {decoded}".encode(), fake.sent)

    def test_connect_direct_sends_decoded_credentials(self):
        fake = _FakeSock(
            [b"HTTP/1.1 200 Connection established\r\n\r\n"])
        with _set_proxy(self.ENCODED_URL):
            with mock.patch.object(
                    tunnel.socket, "create_connection",
                    return_value=fake):
                sock = tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIs(sock, fake)
        decoded = base64.b64encode(b"us@er:p:ss").decode()
        raw = base64.b64encode(b"us%40er:p%3Ass").decode()
        self.assertIn(
            f"Proxy-Authorization: Basic {decoded}".encode(), fake.sent)
        self.assertNotIn(
            f"Proxy-Authorization: Basic {raw}".encode(), fake.sent)


class InvalidPortTest(unittest.TestCase):
    """R6-1-07: 不正ポートの ValueError を error_cls に変換。"""

    class CustomError(Exception):
        pass

    def test_proxy_endpoint_converts_value_error_to_error_cls(self):
        for url in ("http://127.0.0.1:notaport",
                    "http://127.0.0.1:70000"):
            with self.subTest(url=url):
                with _set_proxy(url):
                    with self.assertRaises(self.CustomError) as cm:
                        tunnel.proxy_endpoint(error_cls=self.CustomError)
                self.assertIn("ポート", str(cm.exception))

    def test_open_tunnel_default_error_cls_on_invalid_port(self):
        with _set_proxy("http://127.0.0.1:notaport"):
            with self.assertRaises(SystemExit) as cm:
                tunnel.open_tunnel("10.0.0.2", 19001)
        self.assertIn("ポート", str(cm.exception))

    def test_connect_direct_invalid_port_runtime_error(self):
        with _set_proxy("http://127.0.0.1:notaport"):
            with mock.patch.object(
                    tunnel.socket, "create_connection") as conn:
                with self.assertRaises(RuntimeError) as cm:
                    tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIn("ポート", str(cm.exception))
        conn.assert_not_called()


class RedactProxyUrlTest(unittest.TestCase):
    """R7-1-01: 例外メッセージに認証情報を含めない。"""

    def test_redact_proxy_url_keeps_scheme_host_port_only(self):
        self.assertEqual(
            tunnel.redact_proxy_url(
                "http://user:secret@127.0.0.1:3130/path?q=1"),
            "http://127.0.0.1:3130")
        self.assertEqual(
            tunnel.redact_proxy_url("http://user:secret@proxy.local"),
            "http://proxy.local")
        self.assertEqual(tunnel.redact_proxy_url("http://:3130"),
                         "<invalid proxy URL>")

    def _assert_no_creds(self, msg):
        self.assertNotIn("user", msg)
        self.assertNotIn("secret", msg)
        self.assertNotIn("topsecret", msg)

    def test_invalid_port_messages_do_not_leak_credentials(self):
        url = "http://user:secret@127.0.0.1:notaport"
        with _set_proxy(url):
            with self.assertRaises(RuntimeError) as cm:
                tunnel.proxy_endpoint()
        self.assertIn("127.0.0.1", str(cm.exception))
        self._assert_no_creds(str(cm.exception))
        with _set_proxy(url):
            with self.assertRaises(RuntimeError) as cm:
                tunnel.connect_direct("10.0.0.2", 19001)
        self._assert_no_creds(str(cm.exception))
        with _set_proxy("http://user:topsecret@127.0.0.1:notaport"):
            with self.assertRaises(SystemExit) as cm:
                tunnel.open_tunnel("10.0.0.2", 19001)
        self._assert_no_creds(str(cm.exception))

    def test_missing_host_messages_do_not_leak_credentials(self):
        url = "http://user:secret@:3130"
        with _set_proxy(url):
            with self.assertRaises(RuntimeError) as cm:
                tunnel.proxy_endpoint()
        self._assert_no_creds(str(cm.exception))
        with _set_proxy(url):
            with self.assertRaises(RuntimeError) as cm:
                tunnel.connect_direct("10.0.0.2", 19001)
        self._assert_no_creds(str(cm.exception))


class PostHandshakeCleanupTest(unittest.TestCase):
    """R7-1-04: ハンドシェイク後のsettimeout/setsockopt失敗でclose。"""

    def _run_opener(self, opener, fail_attr, proc):
        fake = _FakeSock(
            [b"HTTP/1.1 200 Connection established\r\n\r\n"])
        def raiser(*a, **kw):
            raise proc("post-handshake failure")
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection", return_value=fake):
                with mock.patch.object(fake, fail_attr, side_effect=raiser):
                    with self.assertRaises(OSError) as cm:
                        opener()
        self.assertIsInstance(cm.exception, proc)
        self.assertTrue(fake.closed)

    def test_connect_direct_post_handshake_errors_close(self):
        for attr in ("settimeout", "setsockopt"):
            for exc in (OSError, TimeoutError):
                with self.subTest(attr=attr, exc=exc.__name__):
                    self._run_opener(
                        lambda: tunnel.connect_direct("10.0.0.2", 19001),
                        attr, exc)

    def test_open_tunnel_post_handshake_errors_close(self):
        for attr in ("settimeout", "setsockopt"):
            for exc in (OSError, TimeoutError):
                with self.subTest(attr=attr, exc=exc.__name__):
                    self._run_opener(
                        lambda: tunnel.open_tunnel(
                            "10.0.0.2", 19001, keepalive=False, nodelay=True),
                        attr, exc)


class HeaderSizeLimitTest(unittest.TestCase):
    """R7-1-05: CONNECT応答ヘッダ 64KB 上限超過で close + ConnectionError。"""

    def test_connect_direct_oversized_headers_close_and_raise(self):
        fake = _FakeSock([b"X" * (tunnel.MAX_HEADER_BYTES + 1)])
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection", return_value=fake):
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIn("exceed", str(cm.exception))
        self.assertTrue(fake.closed)

    def test_open_tunnel_oversized_headers_close_and_raise(self):
        fake = _FakeSock([b"X" * (tunnel.MAX_HEADER_BYTES + 1)])
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection", return_value=fake):
                with self.assertRaises(ConnectionError) as cm:
                    tunnel.open_tunnel(
                        "10.0.0.2", 19001, keepalive=False)
        self.assertIn("exceed", str(cm.exception))
        self.assertTrue(fake.closed)

    def test_headers_just_under_limit_accepted(self):
        prefix = b"HTTP/1.1 200 Connection established\r\nX-Pad: "
        suffix = b"\r\n\r\n"
        pad_len = tunnel.MAX_HEADER_BYTES - len(prefix) - len(suffix)
        response = prefix + b"a" * pad_len + suffix
        self.assertEqual(len(response), tunnel.MAX_HEADER_BYTES)
        fake = _FakeSock([response])
        with _set_proxy("http://127.0.0.1:3130"):
            with mock.patch.object(
                    tunnel.socket, "create_connection", return_value=fake):
                sock = tunnel.connect_direct("10.0.0.2", 19001)
        self.assertIs(sock, fake)
        self.assertFalse(fake.closed)


if __name__ == "__main__":
    unittest.main()
