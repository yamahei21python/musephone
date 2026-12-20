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
# TYPE_BYE は audio_relay 側で切断通知として扱う。FrameChannel.recv_loop は
# ディスパッチせず無視する (on_audio/on_ctrl を呼ばない)。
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
        # 直近に受信した TYPE_AUDIO フレームの seq (ctrl/bye では更新しない)
        self.last_seq = None

    def _ts(self):
        return int((time.monotonic() - self.t0) * 1000)

    def send(self, ftype, payload):
        """1フレーム送信。seq採番〜フレーム生成〜sendallをsend_lockで直列化。"""
        with self.send_lock:
            ts = self._ts()
            frame = pack_frame(self.seq, ts, payload, ftype)
            self.sock.sendall(LEN.pack(len(frame)) + frame)
            self.sent_bytes += LEN.size + len(frame)
            self.seq += 1

    def send_ctrl(self, obj):
        """ctrlフレーム (TYPE_CTRL + JSON) 送信。"""
        self.send(TYPE_CTRL, json.dumps(obj).encode())

    def send_batch(self, ftype, payloads):
        """複数フレームを1回のsendallにまとめる。tsはフレーム毎に現時刻。

        seq採番〜フレーム生成〜sendallをsend_lock内で行い、send() と直列化する。
        """
        with self.send_lock:
            blob = b""
            for payload in payloads:
                ts = self._ts()
                frame = pack_frame(self.seq, ts, payload, ftype)
                blob += LEN.pack(len(frame)) + frame
                self.seq += 1
            self.sock.sendall(blob)
            self.sent_bytes += len(blob)

    def recv_loop(self, on_audio, on_ctrl, on_close=None):
        """フレーム境界を読み、音声はpayload、ctrlはdictでコールバック。

        切断 (EOF/OSError) で on_close を1回呼んで return。
        不正フレームはスキップ。TYPE_BYE は無視 (コールバックしない)。
        """
        buf = b""
        closed = False

        def close_once():
            nonlocal closed
            if not closed:
                closed = True
                if on_close:
                    on_close()

        def read_more():
            try:
                return self.sock.recv(65536)
            except OSError:
                close_once()
                return None

        try:
            while True:
                while len(buf) < LEN.size:
                    chunk = read_more()
                    if chunk is None:
                        return
                    if not chunk:
                        return
                    buf += chunk
                (flen,) = LEN.unpack(buf[:LEN.size])
                while len(buf) < LEN.size + flen:
                    chunk = read_more()
                    if chunk is None:
                        return
                    if not chunk:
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
                    if not isinstance(obj, dict):
                        continue
                    on_ctrl(obj)
                # TYPE_BYE / 未知タイプは無視 (挙動維持)
        finally:
            close_once()
