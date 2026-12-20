#!/usr/bin/env python3
"""中継停滞の切り分け計装と自動判定 (VM/Pi共通)。

2026-12-21 計測結論: LINEテストの停滞は帯域飽和ではなく
約195秒間 Pi->VM 方向が実質停止し一括流入する形だった。
帯域を増やす前に「どこで止まったか」を残すため、以下を記録する。

- 方向別スループット時系列 (1秒バケット、audio/ctrl別)
- 送信キュー滞留・古い音声フレーム破棄・sendallブロック時間
- 受信側の相対キューイング遅延 (送信tsと到着時刻の差の最小値基準)
- TCP_INFO (rtt/cwnd/unacked/retrans/total_retrans) と
  SIOCOUTQ (カーネル送信キュー未送信バイト) / FIONREAD
- Tailscale経路状態 (DERP中継か直結か、切替イベント)。
  IP・ホスト名は記録しない (relay名と種別のみ)。
- summary判定: 回線/経路/TCP/BT/Live/ゲートのどこが怪しいかを
  根拠付きで提示し、次に直すべき箇所を1つ挙げる。

stdlibのみ。秘密・個人情報は扱わない。
"""
import json
import os
import socket
import struct
import subprocess
import time

from metrics import Distribution

# ---- 設定 (環境変数で上書き可) ----

def _env_int(name, default, lo, hi):
    try:
        v = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def opus_bitrate(external=False):
    """Opusビットレート。電話16kbps、LINE(external)既定12kbps。

    根拠: 2026-12-21計測で中継は約30-33kbps/方向、LINE VoIPと
    合算しても名目128kbps未満で、停滞は帯域飽和ではなかった。
    よって大幅な低ビットレート化は音質を落とすだけ。ただしLINEは
    VoIPと回線を共有するため保険として12kbps (約4kbps削減)。
    SCOは8kHz狭帯域で12kbps Opus VoIPでも実用上問題ない。
    """
    if external:
        return _env_int("MUSEPHONE_OPUS_BITRATE_EXTERNAL", 12000,
                        6000, 32000)
    return _env_int("MUSEPHONE_OPUS_BITRATE", 16000, 6000, 32000)


def audio_max_age_ms():
    """送信キューで保持する音声の最大年齢。これより古いものは捨てる。"""
    return _env_int("MUSEPHONE_AUDIO_MAX_AGE_MS", 1500, 200, 10000)


def recv_stale_ms():
    """受信側で破棄する相対キューイング遅延の閾値。"""
    return _env_int("MUSEPHONE_RECV_STALE_MS", 2000, 300, 30000)


# ---- 方向別スループット時系列 ----

class ThroughputSeries:
    """1秒バケットの送受信バイト数 (audio/ctrl別)。"""

    KEYS = ("sent_audio", "sent_ctrl", "recv_audio", "recv_ctrl")

    def __init__(self, max_buckets=900):
        self.max_buckets = max_buckets
        self.buckets = {}

    def add(self, t, key, nbytes):
        if key not in self.KEYS or not nbytes:
            return
        b = int(t)
        bk = self.buckets.get(b)
        if bk is None:
            if len(self.buckets) >= self.max_buckets:
                return
            bk = {k: 0 for k in self.KEYS}
            self.buckets[b] = bk
        bk[key] += int(nbytes)

    def summary(self):
        series = []
        totals = {k: 0 for k in self.KEYS}
        peak = {k: 0 for k in self.KEYS}
        for b in sorted(self.buckets):
            bk = self.buckets[b]
            row = {"t": b}
            for k in self.KEYS:
                row[k + "_bps"] = bk[k] * 8
                totals[k] += bk[k]
                peak[k] = max(peak[k], bk[k] * 8)
            series.append(row)
        return {"series_1s": series, "total_bytes": totals,
                "peak_bps": peak}


# ---- 音声レベル分布 ----

class LevelStats:
    """フレームRMSの分布と無音/発話比率。"""

    def __init__(self, silence_rms=60.0, speech_rms=300.0):
        self.silence_rms = silence_rms
        self.speech_rms = speech_rms
        self.dist = Distribution()
        self.frames = 0
        self.silence = 0
        self.speech = 0

    def add(self, rms):
        if rms is None:
            return
        self.frames += 1
        self.dist.add(rms)
        if rms < self.silence_rms:
            self.silence += 1
        if rms >= self.speech_rms:
            self.speech += 1

    def summary(self):
        n = self.frames or 1
        return {"frames": self.frames, "rms": self.dist.summary(),
                "silence_ratio": round(self.silence / n, 3),
                "speech_ratio": round(self.speech / n, 3)}


# ---- 受信側キューイング遅延推定 ----

class FrameAgeEstimator:
    """送信ts (送信側セッション相対ms) と受信到着時刻から遅延を推定。

    両側の時計・基点は異なるため絶対年齢は分からない。
    (到着ms - ts) の最小値を基準とし、そこからの超過分を
    キューイング遅延とみなす。停滞後に一括流入した古いフレームは
    超過分が大きくなる。
    """

    def __init__(self):
        self._baseline = None
        self.excess = Distribution()
        self.last_excess_ms = None
        self.max_excess_ms = 0.0

    def note(self, arrival_ms, sender_ts_ms):
        if sender_ts_ms is None:
            return None
        delta = arrival_ms - sender_ts_ms
        if self._baseline is None or delta < self._baseline:
            self._baseline = delta
        excess = max(0.0, delta - self._baseline)
        self.last_excess_ms = round(excess, 1)
        self.max_excess_ms = max(self.max_excess_ms, excess)
        self.excess.add(excess)
        return excess

    def summary(self):
        return {"queueing_delay_ms": self.excess.summary(),
                "last_excess_ms": self.last_excess_ms,
                "max_excess_ms": round(self.max_excess_ms, 1)}


# ---- TCPソケット統計 ----

# Linux struct tcp_info 先頭部分 (kernel 4.x以降で安定している範囲)。
# 取得できた長さの範囲だけ読む。
# 先頭は __u8 x8 (state/ca_state/retransmits/probes/backoff/options/
# wscale/app_limited) なので最初の __u32 (tcpi_rto) は offset 8。
# 2026-12-21: 旧表は __u32 群が一律 +8 ずれていて、rtt_us (本来68) の
# 位置76で snd_ssthresh (=2147483647) を読み rtt_ms=2147483.65 という
# 異常値になっていた。arm64/x86_64 共通レイアウトでアーキテクチャ差ではない。
_TCP_INFO_FIELDS = [
    # (offset, format, name)
    (0, "B", "state"),
    (8, "I", "rto_us"),
    (12, "I", "ato_us"),
    (16, "I", "snd_mss"),
    (20, "I", "rcv_mss"),
    (24, "I", "unacked"),
    (28, "I", "sacked"),
    (32, "I", "lost"),
    (36, "I", "retrans"),
    (40, "I", "fackets"),
    (44, "I", "last_data_sent_ms"),
    (48, "I", "last_ack_sent_ms"),
    (52, "I", "last_data_recv_ms"),
    (56, "I", "last_ack_recv_ms"),
    (60, "I", "pmtu"),
    (64, "I", "rcv_ssthresh"),
    (68, "I", "rtt_us"),
    (72, "I", "rttvar_us"),
    (76, "I", "snd_ssthresh"),
    (80, "I", "snd_cwnd"),
    (84, "I", "advmss"),
    (88, "I", "reordering"),
    (92, "I", "rcv_rtt_us"),
    (96, "I", "rcv_space"),
    (100, "I", "total_retrans"),
    (104, "Q", "pacing_rate_bps"),
    (112, "Q", "max_pacing_rate_bps"),
    (120, "Q", "bytes_acked"),
    (128, "Q", "bytes_received"),
    (136, "I", "segs_out"),
    (140, "I", "segs_in"),
    (144, "I", "notsent_bytes"),
    (148, "I", "min_rtt_us"),
    (152, "I", "data_segs_in"),
    (156, "I", "data_segs_out"),
    (160, "Q", "delivery_rate_bps"),
]


def parse_tcp_info(raw):
    """TCP_INFOバイト列 -> dict。短い場合は読める範囲だけ。"""
    if not raw:
        return None
    out = {}
    for offset, fmt, name in _TCP_INFO_FIELDS:
        # "=" = ネイティブバイトオーダー・標準サイズ・アライメントなし。
        # TCP_INFOはホストバイトオーダーで返る。アーキテクチャ間の
        # アライメント差を持ち込まないため "@" は使わない。
        size = struct.calcsize("=" + fmt)
        if offset + size > len(raw):
            continue
        out[name] = struct.unpack_from("=" + fmt, raw, offset)[0]
    if "rtt_us" in out:
        out["rtt_ms"] = round(out["rtt_us"] / 1000.0, 2)
    if "rttvar_us" in out:
        out["rttvar_ms"] = round(out["rttvar_us"] / 1000.0, 2)
    return out or None


def _ioctl_int(sock, request):
    try:
        import array
        import fcntl
        buf = array.array("i", [0])
        fcntl.ioctl(sock.fileno(), request, buf, True)
        return int(buf[0])
    except Exception:
        return None


def tcp_snapshot(sock):
    """接続済みソケットのTCP統計。失敗項目はNone/欠落。例外なし。"""
    if sock is None:
        return None
    out = {}
    try:
        raw = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 256)
        info = parse_tcp_info(raw)
        if info:
            out.update(info)
    except (OSError, AttributeError):
        pass
    # SIOCOUTQ=0x5411 未送信+未ACK、SIOCOUTQNSD=0x894B 未送信のみ、
    # FIONREAD=0x541B 受信キュー
    out["sendq_bytes"] = _ioctl_int(sock, 0x5411)
    out["unsent_bytes"] = _ioctl_int(sock, 0x894B)
    out["recvq_bytes"] = _ioctl_int(sock, 0x541B)
    try:
        out["sndbuf"] = sock.getsockopt(socket.SOL_SOCKET,
                                        socket.SO_SNDBUF)
        out["rcvbuf"] = sock.getsockopt(socket.SOL_SOCKET,
                                        socket.SO_RCVBUF)
    except OSError:
        pass
    return out or None


class TcpStatsTracker:
    """TCP_INFOサンプルの分布と再送率集計。"""

    def __init__(self):
        self.samples = 0
        self.rtt_ms = Distribution()
        self.cwnd = Distribution()
        self.unacked = Distribution()
        self.unsent = Distribution()
        self.sendq = Distribution()
        self.first = None
        self.last = None
        self.max_retrans = 0

    def note(self, snap):
        if not snap:
            return
        self.samples += 1
        if self.first is None:
            self.first = snap
        self.last = snap
        self.rtt_ms.add(snap.get("rtt_ms"))
        self.cwnd.add(snap.get("snd_cwnd"))
        self.unacked.add(snap.get("unacked"))
        self.unsent.add(snap.get("unsent_bytes"))
        self.sendq.add(snap.get("sendq_bytes"))
        self.max_retrans = max(self.max_retrans,
                               snap.get("retrans") or 0)

    def retrans_rate(self):
        """total_retrans増分 / data_segs_out増分。分母0はNone。"""
        if not self.first or not self.last:
            return None
        d_retrans = (self.last.get("total_retrans") or 0) - \
            (self.first.get("total_retrans") or 0)
        d_segs = (self.last.get("data_segs_out") or 0) - \
            (self.first.get("data_segs_out") or 0)
        if d_segs <= 0:
            return None
        return round(max(0, d_retrans) / d_segs, 4)

    def summary(self):
        return {
            "samples": self.samples,
            "rtt_ms": self.rtt_ms.summary(),
            "cwnd": self.cwnd.summary(),
            "unacked": self.unacked.summary(),
            "unsent_bytes": self.unsent.summary(),
            "sendq_bytes": self.sendq.summary(),
            "max_retrans_inflight": self.max_retrans,
            "retrans_rate": self.retrans_rate(),
            "last": self.last,
        }


# ---- Tailscale経路 (DERP/直結) ----

def parse_tailscale_status(text):
    """`tailscale status --json` -> 経路要約 (IP/ホスト名は含めない)。

    Peerごとに relay (DERPリージョン名、直結なら空) / active /
    tx・rxバイト / ハンドシェイク経過を取る。Selfのrelayも取る。
    """
    try:
        data = json.loads(text or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    now = time.time()

    def _peer(p):
        handshake_age = None
        hs = p.get("LastHandshake")
        if isinstance(hs, str) and hs and not hs.startswith("0001"):
            try:
                # RFC3339 (例 2026-12-20T15:00:00+09:00 / Z)
                hs2 = hs.replace("Z", "+00:00")
                from datetime import datetime
                handshake_age = round(
                    now - datetime.fromisoformat(hs2).timestamp(), 1)
            except (ValueError, OverflowError):
                handshake_age = None
        relay = p.get("Relay") or ""
        return {
            "relay": relay or None,
            "path": "derp" if relay else "direct_or_unknown",
            "active": bool(p.get("Active")),
            "online": bool(p.get("Online")),
            "tx_bytes": p.get("TxBytes"),
            "rx_bytes": p.get("RxBytes"),
            "handshake_age_s": handshake_age,
            "cur_addr_present": bool(p.get("CurAddr")),
        }

    peers = []
    peer_map = data.get("Peer") or {}
    if isinstance(peer_map, dict):
        for p in peer_map.values():
            if isinstance(p, dict):
                peers.append(_peer(p))
    # active優先、次にtx量順。相手特定はしない (全peer要約のみ)
    peers.sort(key=lambda p: (not p["active"],
                              -(p["tx_bytes"] or 0)))
    self_info = data.get("Self") or {}
    return {
        "backend_state": data.get("BackendState"),
        "self_relay": (self_info.get("Relay") or None)
        if isinstance(self_info, dict) else None,
        "peers": peers[:8],
        "active_path": next((p["path"] for p in peers if p["active"]),
                            None),
        "active_relay": next((p["relay"] for p in peers if p["active"]),
                             None),
    }


def tailscale_status(runner=None, timeout=5):
    """tailscale status --json を実行して要約。失敗はNone。"""
    run = runner or (lambda: subprocess.run(
        ["tailscale", "status", "--json"], capture_output=True,
        text=True, timeout=timeout).stdout)
    try:
        return parse_tailscale_status(run())
    except Exception:
        return None


class PathTracker:
    """経路状態の変化 (DERP/直結切替、relay変更) をイベント化する。"""

    def __init__(self):
        self.last_key = None
        self.transitions = []
        self.samples = 0
        self.derp_samples = 0
        self.last = None

    def note(self, t, status):
        """変化があれば transition dict、なければNone。"""
        if not status:
            return None
        self.samples += 1
        self.last = status
        if status.get("active_path") == "derp":
            self.derp_samples += 1
        key = (status.get("active_path"), status.get("active_relay"),
               status.get("backend_state"))
        if self.last_key is None:
            self.last_key = key
            return None
        if key == self.last_key:
            return None
        tr = {"t_s": round(t, 3),
              "from": {"path": self.last_key[0], "relay": self.last_key[1]},
              "to": {"path": key[0], "relay": key[1]}}
        self.last_key = key
        if len(self.transitions) < 100:
            self.transitions.append(tr)
        return tr

    def summary(self):
        return {"samples": self.samples,
                "derp_ratio": round(self.derp_samples / self.samples, 3)
                if self.samples else None,
                "transitions": self.transitions,
                "last": self.last}


def route_snapshot(runner=None):
    """デフォルトルートのIF名とIF状態 (IPは記録しない)。"""
    run = runner or (lambda cmd: subprocess.run(
        cmd, capture_output=True, text=True, timeout=5).stdout)
    out = {"default_dev": None, "ifaces": {}}
    try:
        routes = json.loads(run(["ip", "-j", "route", "show", "default"])
                            or "[]")
        for r in routes:
            if isinstance(r, dict) and r.get("dev"):
                out["default_dev"] = r["dev"]
                break
    except Exception:
        pass
    try:
        links = json.loads(run(["ip", "-j", "link", "show"]) or "[]")
        for link in links:
            if not isinstance(link, dict):
                continue
            name = link.get("ifname")
            if name in ("usb0", "wlan0", "eth0", "tailscale0"):
                out["ifaces"][name] = {
                    "state": link.get("operstate"),
                    "mtu": link.get("mtu"),
                }
    except Exception:
        pass
    return out


# ---- 停滞検出 ----

class StallDetector:
    """受信途絶・送信ブロックを検出してイベント化 (レート制限付き)。"""

    def __init__(self, recv_gap_s=2.0, cooldown_s=10.0):
        self.recv_gap_s = recv_gap_s
        self.cooldown_s = cooldown_s
        self._last_emit = None
        self.stalls = []

    def check(self, t, last_recv_t, send_blocked_s=None,
              queue_depth=None, dropped=None):
        """停滞条件を満たしクールダウン外なら stall dict を返す。"""
        reasons = []
        recv_gap = None
        if last_recv_t is not None:
            recv_gap = t - last_recv_t
            if recv_gap >= self.recv_gap_s:
                reasons.append("recv_gap")
        if send_blocked_s is not None and send_blocked_s >= 1.0:
            reasons.append("send_blocked")
        if not reasons:
            return None
        if self._last_emit is not None and \
                t - self._last_emit < self.cooldown_s:
            return None
        self._last_emit = t
        stall = {"t_s": round(t, 3), "reasons": reasons,
                 "recv_gap_s": round(recv_gap, 3)
                 if recv_gap is not None else None,
                 "send_blocked_s": round(send_blocked_s, 3)
                 if send_blocked_s is not None else None,
                 "queue_depth": queue_depth, "dropped_total": dropped}
        if len(self.stalls) < 100:
            self.stalls.append(stall)
        return stall

    def summary(self):
        return {"stall_count": len(self.stalls), "stalls": self.stalls}


# ---- 自動判定 ----

def _num(d, *keys):
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur if isinstance(cur, (int, float)) else None


def diagnose(summary):
    """summary dict から停滞箇所を判定し次手を提示する。

    戻り値: {"mode", "verdicts": [{area,status,evidence,next_action}],
             "primary_next_fix": {...}|None, "headline": str}
    status: culprit (主因候補) / suspect (疑い) / ok / unknown
    """
    s = summary or {}
    mode = s.get("mode") or ("line" if s.get("external") else "phone")
    relay = s.get("relay") or {}
    vm = relay.get("vm") or {}
    pi = relay.get("pi") or (s.get("pi_metrics") or {}).get("relay") or {}
    pi_m = s.get("pi_metrics") or {}
    obs = (pi_m.get("observability") or {}).get("series") or {}
    verdicts = []

    def add(area, status, evidence, next_action):
        verdicts.append({"area": area, "status": status,
                         "evidence": evidence,
                         "next_action": next_action})

    # --- 経路/TCP (中継停滞) ---
    ev, score = [], 0
    for side_name, side in (("Pi", pi), ("VM", vm)):
        q = side.get("queue") or {}
        dropped = (q.get("dropped_oldest") or 0) + \
            (q.get("dropped_stale") or 0)
        if dropped:
            ev.append(f"{side_name}送信キュー破棄{dropped}バッチ")
            score += 2
        block_max = _num(side, "send", "block_ms", "max")
        if block_max is not None and block_max >= 1000:
            ev.append(f"{side_name} sendall最大ブロック"
                      f"{block_max / 1000:.1f}秒")
            score += 2
        elif block_max is not None and block_max >= 200:
            ev.append(f"{side_name} sendall最大ブロック{block_max:.0f}ms")
            score += 1
        qdelay = _num(side, "recv_age", "max_excess_ms")
        if qdelay is not None and qdelay >= 2000:
            ev.append(f"{side_name}受信キューイング遅延最大"
                      f"{qdelay / 1000:.1f}秒")
            score += 2
        tcp = side.get("tcp") or {}
        rate = tcp.get("retrans_rate")
        if rate is not None and rate >= 0.02:
            ev.append(f"{side_name} TCP再送率{rate:.1%}")
            score += 2
        elif rate is not None and rate >= 0.005:
            ev.append(f"{side_name} TCP再送率{rate:.1%}")
            score += 1
        unsent_max = _num(tcp, "unsent_bytes", "max")
        if unsent_max is not None and unsent_max >= 65536:
            ev.append(f"{side_name}カーネル未送信最大{unsent_max}B")
            score += 1
        stalls = _num(side, "stalls", "stall_count")
        if stalls:
            ev.append(f"{side_name}停滞検出{stalls}回")
            score += 1
    ping_max = _num(s, "ping", "rtt_ms", "max")
    if ping_max is not None and ping_max >= 5000:
        ev.append(f"ping RTT最大{ping_max / 1000:.1f}秒")
        score += 2
    elif ping_max is not None and ping_max >= 1000:
        ev.append(f"ping RTT最大{ping_max:.0f}ms")
        score += 1
    path = pi.get("path") or {}
    if path.get("transitions"):
        ev.append(f"経路切替{len(path['transitions'])}回"
                  f"({path['transitions']})")
        score += 1
    if path.get("derp_ratio") is not None and path["derp_ratio"] >= 0.5:
        ev.append(f"DERP中継比率{path['derp_ratio']:.0%}")
        score += 1
    if score >= 3:
        add("経路/TCP", "culprit", ev,
            "DERP/直結と再送の時系列を確認し、経路変更"
            "(直結化・別回線)を優先。帯域増強より先に経路停止の"
            "発生時刻とpath_state/relay_diagを突き合わせる")
    elif score >= 1:
        add("経路/TCP", "suspect", ev,
            "次回テストでstall時刻前後のpath_state・TCP再送・"
            "未送信キューを確認")
    elif ev or vm or pi:
        add("経路/TCP", "ok", ev or ["停滞指標なし"], "対応不要")
    else:
        add("経路/TCP", "unknown", ["中継計装データなし"],
            "relay計装入りの版で再テスト")

    # --- 回線 (Pi上り) ---
    ev = []
    tx_max = _num(obs, "net_usb0_tx_bytes", "max")
    route = pi.get("route") or {}
    if route.get("default_dev"):
        ev.append(f"デフォルトIF={route['default_dev']}")
    if mode == "line":
        ev.append("LINEはVoIPと中継が同一回線を共有")
    retrans_delta_max = _num(obs, "tcp_retrans_delta", "max")
    if retrans_delta_max is not None and retrans_delta_max >= 50:
        ev.append(f"Pi全体TCP再送増分最大{retrans_delta_max}/5秒")
        add("回線", "suspect", ev,
            "上り実効とRTT安定性の良い回線へ切替えて比較")
    elif ev:
        add("回線", "ok", ev, "対応不要")
    else:
        add("回線", "unknown", ["回線データなし"], "次回計測で確認")

    # --- BT/SCO ---
    ev, score = [], 0
    rec_gap = _num(pi_m, "rec_frame_interval", "max_gap_ms")
    if rec_gap is not None and rec_gap >= 1000:
        ev.append(f"SCO録音フレーム間隔最大{rec_gap / 1000:.1f}秒")
        score += 2
    elif rec_gap is not None and rec_gap >= 200:
        ev.append(f"SCO録音フレーム間隔最大{rec_gap:.0f}ms")
        score += 1
    lq_min = _num(obs, "bt_link_quality", "min")
    if lq_min is not None and lq_min < 200:
        ev.append(f"BTリンク品質最小{lq_min}")
        score += 1
    rssi_min = _num(obs, "bt_rssi", "min")
    if rssi_min is not None and rssi_min < -80:
        ev.append(f"BT RSSI最小{rssi_min}")
        score += 1
    if s.get("failure_reason") == "sco_timeout":
        ev.append("SCOノード出現タイムアウト")
        score += 2
    cpu_max = _num(obs, "cpu_pct", "max")
    if cpu_max is not None and cpu_max >= 90:
        ev.append(f"Pi CPU最大{cpu_max}%")
        score += 1
    temp_max = _num(obs, "temp_c", "max")
    if temp_max is not None and temp_max >= 80:
        ev.append(f"Pi温度最大{temp_max}℃")
        score += 1
    if score >= 2:
        add("BT/SCO・Pi", "suspect", ev,
            "BT距離・干渉・Pi負荷を確認。SCO出現と録音間隔の"
            "時系列をrelay停滞時刻と比較")
    elif ev or pi_m:
        add("BT/SCO・Pi", "ok", ev or ["異常指標なし"], "対応不要")
    else:
        add("BT/SCO・Pi", "unknown", ["Pi計測なし"], "次回計測で確認")

    # --- Live ---
    ev, score = [], 0
    disconnects = s.get("live_disconnects") or []
    if disconnects:
        ev.append(f"Live切断{len(disconnects)}回")
        score += 1 if len(disconnects) == 1 else 2
    lat_p95 = _num(s, "turns", "response_latency_ms", "p95")
    if lat_p95 is not None and lat_p95 >= 3000:
        ev.append(f"Live応答遅延p95 {lat_p95 / 1000:.1f}秒")
        score += 1
    if score >= 2:
        add("Live", "suspect", ev,
            "Live切断時刻と中継停滞時刻を突き合わせ、"
            "中継起因かLive起因か分離")
    elif ev or s.get("live_events"):
        add("Live", "ok", ev or ["切断なし"], "対応不要")
    else:
        add("Live", "unknown", ["Live計測なし"], "次回計測で確認")

    # --- ゲート/音声レベル ---
    ev, score = [], 0
    gate = s.get("gate") or {}
    user_frames = s.get("user_frames") or 0
    if user_frames and not gate.get("released") and \
            not s.get("conversation_established"):
        ev.append(f"相手フレーム{user_frames}受信もゲート未解放")
        score += 2
    rms_p50 = _num(s, "levels", "user", "rms", "p50")
    rms_max = _num(s, "levels", "user", "rms", "max")
    if rms_max is not None and user_frames and rms_max < 300:
        ev.append(f"相手RMS最大{rms_max}と小さい")
        score += 1
    if gate.get("released_at_s") is not None:
        ev.append(f"ゲート解放{gate['released_at_s']}秒"
                  f"({gate.get('reason')})")
    if rms_p50 is not None:
        ev.append(f"相手RMS p50={rms_p50}")
    if score >= 2:
        # 中継停滞が主因ならゲートは結果であって原因ではない
        relay_culprit = any(v["area"] == "経路/TCP" and
                            v["status"] == "culprit" for v in verdicts)
        add("ゲート/音声レベル",
            "suspect" if relay_culprit else "culprit", ev,
            "中継停滞を直してから再判定" if relay_culprit else
            "ゲート閾値・入力ゲイン・相手音量を確認")
    elif ev:
        add("ゲート/音声レベル", "ok", ev, "対応不要")
    else:
        add("ゲート/音声レベル", "unknown", ["計測なし"],
            "次回計測で確認")

    order = {"culprit": 0, "suspect": 1, "unknown": 2, "ok": 3}
    ranked = sorted(verdicts, key=lambda v: order[v["status"]])
    primary = None
    if ranked and ranked[0]["status"] in ("culprit", "suspect"):
        primary = {"area": ranked[0]["area"],
                   "action": ranked[0]["next_action"],
                   "evidence": ranked[0]["evidence"]}
    headline = (f"主因候補: {primary['area']} — {primary['action']}"
                if primary else "停滞箇所の異常指標なし")
    return {"mode": mode, "verdicts": verdicts,
            "primary_next_fix": primary, "headline": headline}
