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
        {"HTTPS_PROXY": "", "https_proxy": ""},
        clear=False)


def _set_proxy(url):
    return mock.patch.dict(
        os.environ,
        {"HTTPS_PROXY": url, "https_proxy": ""},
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


if __name__ == "__main__":
    unittest.main()
