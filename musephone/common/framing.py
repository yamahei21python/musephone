"""Pi⇔VM フレームプロトコル + フレーム送受信チャネル。

header 12byte: magic(2) ver(1) type(1) seq(4) timestamp_ms(4)
transport: 長さプレフィックス (LEN = !H) + frame。
stdlib のみ。relay / wire を import しない (循環防止)。
"""
import json
import struct
import threading
import time

MAGIC = b"MP"
VERSION = 1
TYPE_AUDIO = 1
TYPE_BYE = 3
TYPE_CTRL = 10
HEADER = struct.Struct("!2sBBII")
LEN = struct.Struct("!H")


def pack_frame(seq, ts_ms, payload, ftype=TYPE_AUDIO):
    return HEADER.pack(MAGIC, VERSION, ftype, seq & 0xFFFFFFFF, ts_ms & 0xFFFFFFFF) + payload


def unpack_frame(data):
    if len(data) < HEADER.size:
        raise ValueError("short frame")
    magic, ver, ftype, seq, ts = HEADER.unpack(data[:HEADER.size])
    if magic != MAGIC or ver != VERSION:
        raise ValueError("bad magic/version")
    return ftype, seq, ts, data[HEADER.size:]


class FrameChannel:
    """長さプレフィックス付きフレームの送受信チャネル。

    sock: 接続済みソケット。t0: タイムスタンプ基点 (monotonic秒)。
    seq / send_lock / sent_bytes / recv_bytes を保持する。
    """

    def __init__(self, sock, t0=None):
        self.sock = sock
        self.t0 = time.monotonic() if t0 is None else t0
        self.seq = 0
        self.send_lock = threading.Lock()
        self.sent_bytes = 0
        self.recv_bytes = 0
        self.last_seq = None  # 直近に unpack したフレームの seq

    def _ts(self):
        return int((time.monotonic() - self.t0) * 1000)

    def send(self, ftype, payload):
        """1フレーム送信。seq単調増、send_lockで直列化。"""
        ts = self._ts()
        frame = pack_frame(self.seq, ts, payload, ftype)
        with self.send_lock:
            self.sock.sendall(LEN.pack(len(frame)) + frame)
            self.sent_bytes += LEN.size + len(frame)
            self.seq += 1

    def send_ctrl(self, obj):
        """ctrlフレーム (TYPE_CTRL + JSON) 送信。"""
        self.send(TYPE_CTRL, json.dumps(obj).encode())

    def send_batch(self, ftype, payloads):
        """複数フレームを1回のsendallにまとめる。tsはフレーム毎に現時刻。"""
        blob = b""
        for payload in payloads:
            ts = self._ts()
            frame = pack_frame(self.seq, ts, payload, ftype)
            blob += LEN.pack(len(frame)) + frame
            self.seq += 1
        with self.send_lock:
            self.sock.sendall(blob)
            self.sent_bytes += len(blob)

    def recv_loop(self, on_audio, on_ctrl, on_close=None):
        """フレーム境界を読み、音声はpayload、ctrlはdictでコールバック。

        切断で on_close を呼んで return。不正フレームはスキップ。
        """
        buf = b""
        while True:
            while len(buf) < LEN.size:
                chunk = self.sock.recv(65536)
                if not chunk:
                    if on_close:
                        on_close()
                    return
                buf += chunk
            (flen,) = LEN.unpack(buf[:LEN.size])
            while len(buf) < LEN.size + flen:
                chunk = self.sock.recv(65536)
                if not chunk:
                    if on_close:
                        on_close()
                    return
                buf += chunk
            data, buf = buf[LEN.size:LEN.size + flen], buf[LEN.size + flen:]
            self.recv_bytes += LEN.size + flen
            try:
                ftype, seq, ts, payload = unpack_frame(data)
            except ValueError:
                continue
            if ftype == TYPE_AUDIO:
                self.last_seq = seq
                on_audio(payload)
            elif ftype == TYPE_CTRL:
                try:
                    obj = json.loads(payload.decode())
                except (ValueError, UnicodeDecodeError):
                    continue
                on_ctrl(obj)
