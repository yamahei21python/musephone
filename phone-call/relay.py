#!/usr/bin/env python3
"""Pi⇔VM 音声中継プロトコル (Phase 1.5)

設計判断:
- トランスポートは TCP (長さプレフィックス+フレーム)。当初UDP想定だったが
  VM環境でUDP送信が禁止されており (2026-12-20実測 PermissionError)、
  Tailscale経由でも確実に通るTCPを採用。24kbpsではTCPの再送遅延も
  限定的で、受信側で古いフレーム (300ms超) を捨てて遅延蓄積を防ぐ。
  UDP実装 (UdpSender/UdpReceiver) も残すがVMでは未検証。
- ジッタバッファ+PLCはUDP時のロス対策として実装・単体テスト済み。
- フレーム: 20ms Opus mono 16kHz 24kbps (実測 ~3KB/s/方向)。
- ヘッダ 12byte: magic(2) ver(1) type(1) seq(4) timestamp_ms(4)
- パケットロス: ジッタバッファが欠番を検出し、Opus PLC
  (decode に None を渡す) で補完。連続ロス上限超過で無音。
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
TYPE_PING = 2
TYPE_BYE = 3
HEADER = struct.Struct("!2sBBII")
SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320
BITRATE = 24000


def pack_frame(seq, ts_ms, payload, ftype=TYPE_AUDIO):
    return HEADER.pack(MAGIC, VERSION, ftype, seq & 0xFFFFFFFF, ts_ms & 0xFFFFFFFF) + payload


def unpack_frame(data):
    if len(data) < HEADER.size:
        raise ValueError("short frame")
    magic, ver, ftype, seq, ts = HEADER.unpack(data[:HEADER.size])
    if magic != MAGIC or ver != VERSION:
        raise ValueError("bad magic/version")
    return ftype, seq, ts, data[HEADER.size:]


class OpusCodec:
    """libopus を ctypes で直接呼ぶ。VM/Pi 双方に libopus.so.0 があれば動く。"""

    def __init__(self, bitrate=BITRATE):
        self.lib = ctypes.CDLL("libopus.so.0")
        lib = self.lib
        lib.opus_encoder_create.restype = ctypes.c_void_p
        lib.opus_decoder_create.restype = ctypes.c_void_p
        err = ctypes.c_int(0)
        # OPUS_APPLICATION_VOIP = 2048, channels=1
        self.enc = lib.opus_encoder_create(SAMPLE_RATE, 1, 2048, ctypes.byref(err))
        if err.value != 0 or not self.enc:
            raise RuntimeError(f"opus_encoder_create failed: {err.value}")
        self.dec = lib.opus_decoder_create(SAMPLE_RATE, 1, ctypes.byref(err))
        if err.value != 0 or not self.dec:
            raise RuntimeError(f"opus_decoder_create failed: {err.value}")
        # OPUS_SET_BITRATE = 4002
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4002, bitrate)
        # OPUS_SET_INBAND_FEC = 4012, OPUS_SET_PACKET_LOSS_PERC = 4014
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4012, 1)
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4014, 10)

    def encode(self, pcm: bytes) -> bytes:
        """PCM s16le 20ms (640byte) -> Opusフレーム"""
        assert len(pcm) == FRAME_SAMPLES * 2, len(pcm)
        out = ctypes.create_string_buffer(4000)
        n = self.lib.opus_encode(ctypes.c_void_p(self.enc),
                                 ctypes.c_char_p(pcm), FRAME_SAMPLES,
                                 out, 4000)
        if n < 0:
            raise RuntimeError(f"opus_encode failed: {n}")
        return out.raw[:n]

    def decode(self, payload):
        """Opusフレーム -> PCM s16le 20ms。payload=None は PLC 補完。"""
        out = ctypes.create_string_buffer(FRAME_SAMPLES * 2)
        if payload is None:
            n = self.lib.opus_decode(ctypes.c_void_p(self.dec), None, 0,
                                     ctypes.cast(out, ctypes.POINTER(ctypes.c_int16)),
                                     FRAME_SAMPLES, 0)
        else:
            n = self.lib.opus_decode(ctypes.c_void_p(self.dec),
                                     ctypes.c_char_p(payload), len(payload),
                                     ctypes.cast(out, ctypes.POINTER(ctypes.c_int16)),
                                     FRAME_SAMPLES, 0)
        if n < 0:
            raise RuntimeError(f"opus_decode failed: {n}")
        return out.raw[:n * 2]

    def close(self):
        self.lib.opus_encoder_destroy(ctypes.c_void_p(self.enc))
        self.lib.opus_decoder_destroy(ctypes.c_void_p(self.dec))


class PcmMockCodec:
    """libopus が無い環境用。PCMをそのまま運ぶ (帯域超過するので本番不可)。"""

    def encode(self, pcm):
        return pcm

    def decode(self, payload):
        if payload is None:
            return b"\x00" * FRAME_SAMPLES * 2
        return payload

    def close(self):
        pass


def make_codec():
    try:
        return OpusCodec()
    except OSError:
        return PcmMockCodec()


class JitterBuffer:
    """seq順に並べ替え、欠番は None (PLC指示) として返す。"""

    def __init__(self, depth=3, max_consecutive_loss=10):
        self.depth = depth
        self.max_loss = max_consecutive_loss
        self.buf = {}
        self.next_seq = None
        self.loss_streak = 0
        self.stats = {"received": 0, "lost": 0, "late": 0}

    def push(self, seq, payload):
        self.stats["received"] += 1
        if self.next_seq is None:
            self.next_seq = seq
        if seq < self.next_seq:
            self.stats["late"] += 1
            return
        self.buf[seq] = payload

    def pop(self):
        """再生すべきフレームを返す。None=PLC補完、'WAIT'=まだ溜める。"""
        if self.next_seq is None or len(self.buf) < self.depth and self.next_seq not in self.buf:
            if self.next_seq is not None and self.next_seq in self.buf:
                pass
            elif self.next_seq is None or (self.buf and max(self.buf) - self.next_seq < self.depth):
                return "WAIT"
        if self.next_seq in self.buf:
            payload = self.buf.pop(self.next_seq)
            self.next_seq += 1
            self.loss_streak = 0
            return payload
        # 欠番: 後続が depth 以上先まで来ていればロス確定
        if self.buf and max(self.buf) - self.next_seq >= self.depth:
            self.next_seq += 1
            self.stats["lost"] += 1
            self.loss_streak += 1
            if self.loss_streak > self.max_loss:
                return b""  # 無音指示
            return None
        return "WAIT"


class UdpSender:
    def __init__(self, host, port):
        self.addr = (host, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.seq = 0
        self.t0 = time.monotonic()

    def send_audio(self, payload):
        ts = int((time.monotonic() - self.t0) * 1000)
        self.sock.sendto(pack_frame(self.seq, ts, payload), self.addr)
        self.seq += 1

    def close(self):
        self.sock.sendto(pack_frame(self.seq, 0, b"", TYPE_BYE), self.addr)
        self.sock.close()


class UdpReceiver(threading.Thread):
    """受信してジッタバッファ経由で PCM をコールバックへ渡す。"""

    def __init__(self, port, codec, on_pcm, host="0.0.0.0"):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.sock.settimeout(0.05)
        self.codec = codec
        self.on_pcm = on_pcm
        self.jb = JitterBuffer()
        self.stop_flag = False
        self.port = self.sock.getsockname()[1]

    def run(self):
        while not self.stop_flag:
            try:
                data, _ = self.sock.recvfrom(65535)
                ftype, seq, ts, payload = unpack_frame(data)
                if ftype == TYPE_BYE:
                    break
                if ftype == TYPE_AUDIO:
                    self.jb.push(seq, payload)
            except socket.timeout:
                pass
            except ValueError:
                continue
            while True:
                item = self.jb.pop()
                if item == "WAIT":
                    break
                if item == b"":
                    self.on_pcm(b"\x00" * FRAME_SAMPLES * 2)
                else:
                    self.on_pcm(self.codec.decode(item))
        # 残りを吐き出す
        while self.jb.buf:
            seq = self.jb.next_seq
            item = self.jb.buf.pop(seq, None)
            self.jb.next_seq += 1
            self.on_pcm(self.codec.decode(item))

    def stop(self):
        self.stop_flag = True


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
