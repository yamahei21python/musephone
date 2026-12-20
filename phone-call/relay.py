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
- コーデックは差し替え可能: OpusCodec (libopus ctypes) / PcmMockCodec。
"""
import ctypes
import socket
import struct
import threading
import time

MAGIC = b"MP"
VERSION = 1
TYPE_AUDIO = 1
TYPE_BYE = 3
HEADER = struct.Struct("!2sBBII")
SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320
# 実運用は両側とも OpusCodec(bitrate=16000) 指定、DESIGN.mdも16kbps。
BITRATE = 16000


def pack_frame(seq, ts_ms, payload, ftype=TYPE_AUDIO):
    return HEADER.pack(MAGIC, VERSION, ftype, seq & 0xFFFFFFFF, ts_ms & 0xFFFFFFFF) + payload


def unpack_frame(data):
    if len(data) < HEADER.size:
        raise ValueError("short frame")
    magic, ver, ftype, seq, ts = HEADER.unpack(data[:HEADER.size])
    if magic != MAGIC or ver != VERSION:
        raise ValueError("bad magic/version")
    return ftype, seq, ts, data[HEADER.size:]


# コーデックは codec.py へ移設 (macOS/Linux 両対応の libopus 解決込み)。
# 既存の import 互換のため再エクスポートする。
from codec import OpusCodec, PcmMockCodec, make_codec


# ---- TCP transport (本番採用) ----
LEN = struct.Struct("!H")
MAX_FRAME_AGE_MS = 300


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
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(1)
        self.codec = codec
        self.on_pcm = on_pcm
        self.port = self.srv.getsockname()[1]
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
        conn, _ = self.srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t0 = None
        while True:
            head = self._read_exact(conn, LEN.size)
            if head is None:
                break
            (flen,) = LEN.unpack(head)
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
        conn.close()
        self.srv.close()
