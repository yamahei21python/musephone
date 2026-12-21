"""link_direct.connect_direct のテスト (socket mock、実ネットワークなし)。"""
import base64
import unittest
from unittest import mock

import helpers  # noqa: F401
import link_direct  # シムが repo root を sys.path に追加する
from musephone.common import tunnel


class FakeSock:
    def __init__(self, recv_chunks):
        self.recv_chunks = list(recv_chunks)
        self.sent = []
        self.closed = False
        self.timeout_set = None
        self.nodelay = None

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, n):
        return self.recv_chunks.pop(0) if self.recv_chunks else b""

    def close(self):
        self.closed = True

    def settimeout(self, t):
        self.timeout_set = ("called", t)

    def setsockopt(self, level, opt, val):
        self.nodelay = (level, opt, val)


class TestConnectDirect(unittest.TestCase):
    def test_connect_line_and_proxy_auth(self):
        sock = FakeSock([b"HTTP/1.1 200 Connection established\r\n\r\n"])
        env = {"HTTPS_PROXY": "http://user:p%40ss@proxy.local:8080"}
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(tunnel.socket, "create_connection",
                                  return_value=sock) as cc:
            s = link_direct.connect_direct("100.64.0.1", 19001, timeout=7)
        self.assertIs(s, sock)
        # URL のポート (egress 用の想定) は使わず Tailscale 用 3130 へ接続する
        cc.assert_called_once_with(("proxy.local", 3130), timeout=7)
        sent = sock.sent[0].decode()
        self.assertIn("CONNECT 100.64.0.1:19001 HTTP/1.1", sent)
        self.assertIn("Host: 100.64.0.1:19001", sent)
        cred = base64.b64encode(b"user:p@ss").decode()
        self.assertIn(f"Proxy-Authorization: Basic {cred}", sent)
        self.assertEqual(sock.timeout_set, ("called", None))
        self.assertEqual(sock.nodelay[0], tunnel.socket.IPPROTO_TCP)
        self.assertEqual(sock.nodelay[2], 1)

    def test_no_auth_header_without_credentials(self):
        sock = FakeSock([b"HTTP/1.1 200 Connection established\r\n\r\n"])
        env = {"HTTPS_PROXY": "http://proxy.local"}
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(tunnel.socket, "create_connection",
                                  return_value=sock) as cc:
            link_direct.connect_direct()
        cc.assert_called_once_with(("proxy.local", 3130), timeout=30)
        sent = sock.sent[0].decode()
        self.assertNotIn("Proxy-Authorization", sent)

    def test_non_200_raises_and_closes(self):
        sock = FakeSock([b"HTTP/1.1 407 Proxy Auth Required\r\n\r\n"])
        with mock.patch.dict("os.environ",
                             {"HTTPS_PROXY": "http://proxy.local:8080"},
                             clear=True), \
                mock.patch.object(tunnel.socket, "create_connection",
                                  return_value=sock):
            with self.assertRaises(ConnectionError) as cm:
                link_direct.connect_direct()
        self.assertIn("CONNECT failed", str(cm.exception))
        self.assertTrue(sock.closed)

    def test_eof_and_early_data_raise(self):
        eof_sock = FakeSock([])
        with mock.patch.dict("os.environ",
                             {"HTTPS_PROXY": "http://proxy.local:8080"},
                             clear=True), \
                mock.patch.object(tunnel.socket, "create_connection",
                                  return_value=eof_sock):
            with self.assertRaises(ConnectionError):
                link_direct.connect_direct()
        self.assertTrue(eof_sock.closed)
        early_sock = FakeSock([b"HTTP/1.1 200 OK\r\n\r\nextra"])
        with mock.patch.dict("os.environ",
                             {"HTTPS_PROXY": "http://proxy.local:8080"},
                             clear=True), \
                mock.patch.object(tunnel.socket, "create_connection",
                                  return_value=early_sock):
            with self.assertRaises(ConnectionError) as cm:
                link_direct.connect_direct()
        self.assertIn("unexpected early data", str(cm.exception))
        self.assertTrue(early_sock.closed)


if __name__ == "__main__":
    unittest.main()
