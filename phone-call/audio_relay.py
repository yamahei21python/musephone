#!/usr/bin/env python3
"""Pi⇔VM 音声中継プロトコル (Phase 1.5)

設計判断:
- トランスポートは TCP (長さプレフィックス+フレーム)。当初UDP想定だったが
  VM環境でUDP送信が禁止されており (2026-12-20実測 PermissionError)、
  Tailscale経由でも確実に通るTCPを採用。16kbpsではTCPの再送遅延も
  限定的で、受信側で古いフレーム (300ms超) を捨てて遅延蓄積を防ぐ。
- フレーム: 20ms Opus mono 16kHz 16kbps (両側とも OpusCodec(bitrate=16000)、
  DESIGN.mdに16kbpsと明記)。
- ヘッダ 12byte: magic(2) ver(1) type(1) seq(4) timestamp_ms(4)
- コーデックは codec.py (OpusCodec / PcmMockCodec) を別途 import すること。
"""
import os
import socket
import sys
import threading
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.framing import (
    LEN,
    TYPE_AUDIO,
    TYPE_BYE,
    pack_frame,
    unpack_frame,
)

# 実運用は両側とも OpusCodec(bitrate=16000) 指定、DESIGN.mdも16kbps。
BITRATE = 16000


# ---- TCP transport (本番採用) ----
MAX_FRAME_AGE_MS = 300
# 12byteヘッダ + Opusフレーム上限(4KB) に余裕を見た受信長上限
MAX_FRAME_BYTES = 8192


class TcpSender:
    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.seq = 0
        self.t0 = time.monotonic()

    def send_audio(self, payload):
        ts = int((time.monotonic() - self.t0) * 1000)
        frame = pack_frame(self.seq, ts, payload)
        self.sock.sendall(LEN.pack(len(frame)) + frame)
        self.seq += 1

    def close(self):
        frame = pack_frame(self.seq, 0, b"", TYPE_BYE)
        try:
            self.sock.sendall(LEN.pack(len(frame)) + frame)
        finally:
            self.sock.close()


class TcpReceiver(threading.Thread):
    """TCP受信 -> Opus復号 -> PCMコールバック。古いフレームは捨てる。"""

    def __init__(self, port, codec, on_pcm, host="0.0.0.0"):
        super().__init__(daemon=True)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.srv.bind((host, port))
            self.srv.listen(1)
            self.port = self.srv.getsockname()[1]
        except Exception:
            try:
                self.srv.close()
            except OSError:
                pass
            raise
        self.codec = codec
        self.on_pcm = on_pcm
        self.stats = {"received": 0, "stale_dropped": 0}

    def _read_exact(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def run(self):
        conn = None
        try:
            conn, _ = self.srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            t0 = None
            while True:
                head = self._read_exact(conn, LEN.size)
                if head is None:
                    break
                (flen,) = LEN.unpack(head)
                if flen <= 0 or flen > MAX_FRAME_BYTES:
                    break
                data = self._read_exact(conn, flen)
                if data is None:
                    break
                try:
                    ftype, seq, ts, payload = unpack_frame(data)
                except ValueError:
                    continue
                if ftype == TYPE_BYE:
                    break
                if ftype != TYPE_AUDIO:
                    continue
                now = time.monotonic()
                if t0 is None:
                    t0 = now - ts / 1000
                age_ms = (now - t0) * 1000 - ts
                self.stats["received"] += 1
                if age_ms > MAX_FRAME_AGE_MS and self.stats["received"] > 10:
                    self.stats["stale_dropped"] += 1
                    continue
                self.on_pcm(self.codec.decode(payload))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            try:
                self.srv.close()
            except OSError:
                pass
