#!/usr/bin/env python3
"""回線観測 (VM側): TCPソケット統計 (ss -ti)・秒次帯域・ping RTT/loss。

純粋パーサ+集計クラス+実行ヘルパ。stdlibのみ。
観測専用で通話挙動には影響しない。ss が無い環境でも例外を投げない。
"""
import re
import subprocess
import threading

from metrics import Distribution
from observability import SeriesStats

_SS_KEYS = ("rtt_ms", "rttvar_ms", "cwnd", "retrans", "bytes_acked",
            "bytes_received", "unacked", "sendq", "recvq")


def _match(pattern, text, cast):
    m = re.search(pattern, text or "")
    if not m:
        return None
    try:
        return cast(m.group(1))
    except (TypeError, ValueError):
        return None


def _parse_ss_block(block):
    """ss -tin の1ソケット分の詳細行 -> dict (見つからないキーはNone)。"""
    out = {
        "rtt_ms": None, "rttvar_ms": None, "cwnd": None, "retrans": None,
        "bytes_acked": None, "bytes_received": None, "unacked": None,
        "sendq": None, "recvq": None,
    }
    m = re.search(r"rtt:([\d.]+)/([\d.]+)", block)
    if m:
        try:
            out["rtt_ms"] = float(m.group(1))
            out["rttvar_ms"] = float(m.group(2))
        except ValueError:
            pass
    out["cwnd"] = _match(r"cwnd:(\d+)", block, int)
    # retrans:A/B の A (現在再送中) を取る
    out["retrans"] = _match(r"retrans:(\d+)/\d+", block, int)
    out["bytes_acked"] = _match(r"bytes_acked:(\d+)", block, int)
    out["bytes_received"] = _match(r"bytes_received:(\d+)", block, int)
    out["unacked"] = _match(r"unacked:(\d+)", block, int)
    out["sendq"] = _match(r"sendq:(\d+)", block, int)
    out["recvq"] = _match(r"recvq:(\d+)", block, int)
    if all(out[k] is None for k in _SS_KEYS):
        return None
    return out


def _ss_blocks(text):
    """ss -tin 出力をソケットごとの詳細ブロックへ分割する。"""
    blocks, cur = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0].isspace():
            cur.append(line)
        else:
            if cur:
                blocks.append("\n".join(cur))
                cur = []
            # 詳細が非インデントで来るサンプルにも対応
            if re.search(r"(rtt:|cwnd:|retrans:|bytes_)", line):
                blocks.append(line)
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def parse_ss_ti(text):
    """ss -tin 出力 -> 最初の有効なソケットの統計dict。無効ならNone。"""
    if not text or not text.strip():
        return None
    for block in _ss_blocks(text):
        out = _parse_ss_block(block)
        if out is not None:
            return out
    return None


def run_ss_ti(host, port=None, timeout=3):
    """ss -tin dst host を実行して parse_ss_ti 結果を返す。失敗はNone。"""
    cmd = ["ss", "-tin", "dst", host]
    if port is not None:
        cmd += ["dport", "=", f":{port}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout)
    except Exception:
        return None
    return parse_ss_ti(getattr(res, "stdout", "") or "")


class ByteRateTracker:
    """累計送受信バイト数から秒次帯域 (bps) を計算して集計する。"""

    def __init__(self, min_interval_s=0.25):
        self.min_interval_s = min_interval_s
        self.stats = SeriesStats()
        self._prev_t = None
        self._prev_sent = None
        self._prev_recv = None

    def note(self, t_s, sent_total, recv_total):
        if sent_total is None or recv_total is None:
            return
        if self._prev_t is None:
            self._prev_t = t_s
            self._prev_sent = sent_total
            self._prev_recv = recv_total
            return
        dt = t_s - self._prev_t
        if dt < self.min_interval_s:
            return
        ds = sent_total - self._prev_sent
        dr = recv_total - self._prev_recv
        if ds < 0:
            ds = 0
        if dr < 0:
            dr = 0
        self.stats.add("sent_bps", round(ds / dt, 1))
        self.stats.add("recv_bps", round(dr / dt, 1))
        self._prev_t = t_s
        self._prev_sent = sent_total
        self._prev_recv = recv_total

    def summary(self):
        s = self.stats.summary()
        empty = {"n": 0, "min": None, "max": None, "avg": None,
                 "last": None}
        return {"sent_bps": s.get("sent_bps", dict(empty)),
                "recv_bps": s.get("recv_bps", dict(empty))}


class PingTracker:
    """ping送信/ pong受信から RTT と loss を集計する。"""

    def __init__(self, pending_max_age_s=60.0):
        self.sent = 0
        self.received = 0
        self.rtt_ms = Distribution()
        self.pending_max_age_s = pending_max_age_s
        self._pending = {}  # vm_send_wall -> 受信済みか
        self._lock = threading.Lock()

    def _prune_locked(self, now_wall):
        cutoff = now_wall - self.pending_max_age_s
        for key in [k for k in self._pending if k < cutoff]:
            del self._pending[key]

    def note_ping(self, sent_wall):
        with self._lock:
            self._prune_locked(sent_wall)
            self.sent += 1
            self._pending[sent_wall] = False

    def discard_ping(self, sent_wall):
        """送信に失敗したpingのpendingを除去し、送信数を戻す。

        pong受信済みのキーは再送の記録を壊さないよう送信数を変えない。
        未知のキーは無視 (冪等)。
        """
        with self._lock:
            was_received = self._pending.pop(sent_wall, None)
            if was_received is None:
                return
            if not was_received and self.sent > 0:
                self.sent -= 1

    def note_pong(self, sent_wall, now_wall):
        with self._lock:
            if sent_wall not in self._pending:
                return
            if self._pending[sent_wall]:
                return  # 重複pong無視
            self._pending[sent_wall] = True
            self.received += 1
            rtt = (now_wall - sent_wall) * 1000.0
            self.rtt_ms.add(max(0.0, rtt))

    def summary(self):
        with self._lock:
            if self.sent == 0:
                return None
            lost = self.sent - self.received
            loss_pct = round(100.0 * lost / self.sent, 1)
            if self.rtt_ms.vals:
                d = self.rtt_ms.summary()
                rtt = {"n": d["count"], "min": d["min"], "max": d["max"],
                       "avg": d["mean"], "p50": d["p50"], "p95": d["p95"]}
            else:
                rtt = {"n": 0, "min": None, "max": None, "avg": None,
                       "p50": None, "p95": None}
            return {"sent": self.sent, "received": self.received,
                    "lost": lost, "loss_pct": loss_pct, "rtt_ms": rtt}
