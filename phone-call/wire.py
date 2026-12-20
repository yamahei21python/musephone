#!/usr/bin/env python3
"""Pi⇔VM フレーミング送受信の単一実装。

relay.pack_frame 形式 (長さプレフィックス+フレーム) を Pi側
(pi_bridge.Link) と VM側 (test_call.Orchestrator) で共用する。
stdlib のみ。

2026-12-21 中継停滞対策:
- 音声は有界キュー経由で別スレッド送信する。TCPが停滞しても
  録音/Liveスレッドが sendall でブロックせず、古い音声バッチは
  破棄して最新のみ送る (遅延蓄積・HoL回避)。
- ctrl はキューを迂回して直接送る (ping/hangupを音声の後ろに
  積まない)。ただしカーネル送信キュー自体は共有のため、
  SO_SNDBUF を小さめにし未送信量を計装する。
- 送受信タイムスタンプ・ブロック時間・破棄数・スループット
  時系列・受信キューイング遅延を stats() で取得できる。
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import collections
import json
import socket
import threading
import time

from musephone.common.framing import (  # noqa: F401 再エクスポート
    pack_frame, unpack_frame, LEN, TYPE_BYE,
)
from relay_diag import (FrameAgeEstimator, ThroughputSeries,
                        audio_max_age_ms)
from metrics import Distribution

TYPE_AUDIO = 1
TYPE_CTRL = 10
BATCH_FRAMES = 5  # 100msバッチ (20msフレーム×5)
# カーネル送信キュー上限の目安。停滞時に古い音声が大量滞留して
# ctrlまで遅らせるのを防ぐ (約1-2秒分の音声+余裕)。
SNDBUF_BYTES = 32768


class FrameChannel:
    """長さプレフィックス付きフレームの送受信チャネル。

    sock: 接続済みソケット (None可、後から代入)。
    t0: タイムスタンプ基点 (monotonic秒)。
    max_audio_age_ms: 送信キュー保持上限。これより古い音声は破棄。
    """

    def __init__(self, sock, t0=None, max_audio_age_ms=None,
                 sndbuf_bytes=SNDBUF_BYTES):
        self.sock = sock
        self.t0 = time.monotonic() if t0 is None else t0
        self.seq = 0
        self.send_lock = threading.Lock()
        self.sent_bytes = 0
        self.recv_bytes = 0
        self.last_seq = None  # 直近に unpack したフレームの seq
        self.last_audio_seq = None
        self.last_audio_ts_ms = None
        self.last_recv_t = None        # monotonic秒 (相対でなく絶対)
        self.last_audio_recv_t = None
        self.max_audio_age_ms = (audio_max_age_ms()
                                 if max_audio_age_ms is None
                                 else max_audio_age_ms)
        # 計装
        self.throughput = ThroughputSeries()
        self.recv_age = FrameAgeEstimator()
        self.send_block_ms = Distribution()
        self.sent_frames = {TYPE_AUDIO: 0, TYPE_CTRL: 0}
        self.recv_frames = {TYPE_AUDIO: 0, TYPE_CTRL: 0}
        self.last_send_start_t = None
        self.last_send_end_t = None
        self.send_errors = 0
        # 音声送信キュー (有界・古いものから破棄)
        self._audio_q = collections.deque()
        self._audio_cond = threading.Condition()
        self._sender_thread = None
        self._sender_stop = False
        self.queue_dropped_oldest = 0
        self.queue_dropped_stale = 0
        self.queue_max_depth = 0
        self.queue_wait_ms = Distribution()
        if sock is not None:
            self._tune_socket(sock, sndbuf_bytes)

    def _tune_socket(self, sock, sndbuf_bytes):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF,
                            sndbuf_bytes)
        except (OSError, AttributeError):
            pass

    def attach(self, sock):
        """後からソケットを接続する (VM側: 接続後に代入)。"""
        self.sock = sock
        self._tune_socket(sock, SNDBUF_BYTES)

    def _rel(self):
        return time.monotonic() - self.t0

    def _ts(self):
        return int(self._rel() * 1000)

    def _send_blob(self, blob, ftype, nframes):
        start = time.monotonic()
        self.last_send_start_t = start
        try:
            with self.send_lock:
                self.sock.sendall(blob)
        except Exception:
            self.send_errors += 1
            raise
        finally:
            end = time.monotonic()
            self.last_send_end_t = end
            self.send_block_ms.add((end - start) * 1000.0)
        self.sent_bytes += len(blob)
        self.sent_frames[ftype] = self.sent_frames.get(ftype, 0) + nframes
        key = "sent_audio" if ftype == TYPE_AUDIO else "sent_ctrl"
        self.throughput.add(self._rel(), key, len(blob))

    def send(self, ftype, payload):
        """1フレーム送信 (同期)。seq単調増、send_lockで直列化。"""
        frame = pack_frame(self.seq, self._ts(), payload, ftype)
        self.seq += 1
        self._send_blob(LEN.pack(len(frame)) + frame, ftype, 1)

    def send_ctrl(self, obj):
        """ctrlフレーム (TYPE_CTRL + JSON) 送信。音声キューを迂回。"""
        self.send(TYPE_CTRL, json.dumps(obj).encode())

    def send_batch(self, ftype, payloads):
        """複数フレームを1回のsendallにまとめる (同期)。

        tsはフレーム毎に現時刻。音声の本番経路は
        queue_audio_batch (非同期・破棄付き) を使う。
        """
        blob = b""
        for payload in payloads:
            frame = pack_frame(self.seq, self._ts(), payload, ftype)
            blob += LEN.pack(len(frame)) + frame
            self.seq += 1
        self._send_blob(blob, ftype, len(payloads))

    # ---- 非同期音声送信 (有界キュー・古いものから破棄) ----

    def queue_audio_batch(self, payloads):
        """音声バッチを送信キューへ。ブロックしない。

        キュー総年齢が max_audio_age_ms を超える分は古い方から
        破棄する。戻り値: 破棄したバッチ数 (この呼び出し分)。
        """
        now = time.monotonic()
        dropped = 0
        with self._audio_cond:
            self._audio_q.append((now, list(payloads)))
            # 保持上限: 最古バッチの年齢が上限を超えたら捨てる。
            # バッチ間隔100ms想定で深さ上限も併用する。
            max_depth = max(2, self.max_audio_age_ms // 100)
            while len(self._audio_q) > max_depth:
                self._audio_q.popleft()
                self.queue_dropped_oldest += 1
                dropped += 1
            while self._audio_q and \
                    (now - self._audio_q[0][0]) * 1000.0 > \
                    self.max_audio_age_ms and len(self._audio_q) > 1:
                self._audio_q.popleft()
                self.queue_dropped_stale += 1
                dropped += 1
            self.queue_max_depth = max(self.queue_max_depth,
                                       len(self._audio_q))
            if self._sender_thread is None:
                self._sender_thread = threading.Thread(
                    target=self._sender_loop, daemon=True,
                    name="frame-audio-sender")
                self._sender_thread.start()
            self._audio_cond.notify()
        return dropped

    def _sender_loop(self):
        while True:
            with self._audio_cond:
                while not self._audio_q and not self._sender_stop:
                    self._audio_cond.wait(timeout=1.0)
                if self._sender_stop and not self._audio_q:
                    return
                enqueued_at, payloads = self._audio_q.popleft()
                # 取り出し時点で古すぎるものは送らない (最新のみ)
                now = time.monotonic()
                while (now - enqueued_at) * 1000.0 > \
                        self.max_audio_age_ms and self._audio_q:
                    self.queue_dropped_stale += 1
                    enqueued_at, payloads = self._audio_q.popleft()
                    now = time.monotonic()
            self.queue_wait_ms.add(
                (time.monotonic() - enqueued_at) * 1000.0)
            try:
                self.send_batch(TYPE_AUDIO, payloads)
            except Exception:
                # 送信失敗は上位の切断検出 (recv_loop/on_close) に委ねる。
                # キューを空にして終了する。
                with self._audio_cond:
                    self.queue_dropped_stale += len(self._audio_q)
                    self._audio_q.clear()
                return

    def stop_sender(self):
        with self._audio_cond:
            self._sender_stop = True
            self._audio_cond.notify_all()

    def queue_depth(self):
        with self._audio_cond:
            return len(self._audio_q)

    def send_blocked_s(self):
        """現在sendallでブロックしている秒数 (していなければ0)。"""
        start, end = self.last_send_start_t, self.last_send_end_t
        if start is None:
            return 0.0
        if end is not None and end >= start:
            return 0.0
        return max(0.0, time.monotonic() - start)

    def stats(self):
        return {
            "sent_bytes": self.sent_bytes,
            "recv_bytes": self.recv_bytes,
            "sent_frames": {str(k): v
                            for k, v in self.sent_frames.items()},
            "recv_frames": {str(k): v
                            for k, v in self.recv_frames.items()},
            "send_errors": self.send_errors,
            "send": {"block_ms": self.send_block_ms.summary(),
                     "blocked_now_s": round(self.send_blocked_s(), 3)},
            "queue": {
                "depth": self.queue_depth(),
                "max_depth": self.queue_max_depth,
                "dropped_oldest": self.queue_dropped_oldest,
                "dropped_stale": self.queue_dropped_stale,
                "wait_ms": self.queue_wait_ms.summary(),
                "max_age_ms": self.max_audio_age_ms,
            },
            "recv_age": self.recv_age.summary(),
            "throughput": self.throughput.summary(),
            "last_recv_age_s": round(time.monotonic() - self.last_recv_t, 3)
            if self.last_recv_t else None,
            "last_audio_recv_age_s": round(
                time.monotonic() - self.last_audio_recv_t, 3)
            if self.last_audio_recv_t else None,
        }

    def recv_loop(self, on_audio, on_ctrl, on_close=None):
        """フレーム境界を読み、音声はpayload、ctrlはdictでコールバック。

        切断 (EOF/OSError) で on_close を1回呼んで return。
        不正フレーム/非dict ctrlはスキップ。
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
            # socket.close 等で recv が OSError を投げても静かに終了する
            # (musephone.common.framing.FrameChannel と同挙動)。
            try:
                return self.sock.recv(65536)
            except OSError:
                close_once()
                return None

        while True:
            while len(buf) < LEN.size:
                chunk = read_more()
                if chunk is None:
                    return
                if not chunk:
                    close_once()
                    return
                buf += chunk
            (flen,) = LEN.unpack(buf[:LEN.size])
            while len(buf) < LEN.size + flen:
                chunk = read_more()
                if chunk is None:
                    return
                if not chunk:
                    close_once()
                    return
                buf += chunk
            data, buf = buf[LEN.size:LEN.size + flen], buf[LEN.size + flen:]
            self.recv_bytes += LEN.size + flen
            try:
                ftype, seq, ts, payload = unpack_frame(data)
            except ValueError:
                continue
            now = time.monotonic()
            self.last_recv_t = now
            self.recv_frames[ftype] = self.recv_frames.get(ftype, 0) + 1
            key = "recv_audio" if ftype == TYPE_AUDIO else "recv_ctrl"
            self.throughput.add(self._rel(), key, LEN.size + flen)
            if ftype == TYPE_AUDIO:
                self.last_seq = seq
                self.last_audio_seq = seq
                self.last_audio_ts_ms = ts
                self.last_audio_recv_t = now
                self.recv_age.note(self._rel() * 1000.0, ts)
                on_audio(payload)
            elif ftype == TYPE_CTRL:
                try:
                    obj = json.loads(payload.decode())
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                on_ctrl(obj)
