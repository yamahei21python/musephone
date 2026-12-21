#!/usr/bin/env python3
"""観測面の拡充 (Pi側システム/Android/ネットワーク、純粋パーサ+集計)。

2026-12-20 本人指示「もっと様々な方面のログを残せるように」。
セッション中に5秒間隔でサンプリングし、構造化ログへemit、
サマリには min/max/avg/last の集計だけを載せる (肥大防止)。
秘密は扱わない (MACアドレスは末尾のみ、番号は扱わない)。
"""
import os
import re
import subprocess

from event_log import mask_phone_uuid


def parse_proc_stat_cpu(text):
    """'/proc/stat' の cpu 行 -> (busy, total) jiffies。"""
    for line in text.splitlines():
        if line.startswith("cpu "):
            vals = [int(x) for x in line.split()[1:]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return sum(vals) - idle, sum(vals)
    return None


def cpu_percent(prev, cur):
    if not prev or not cur:
        return None
    db, dt = cur[0] - prev[0], cur[1] - prev[1]
    if dt <= 0:
        return None
    return round(100.0 * db / dt, 1)


def parse_meminfo(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"(MemTotal|MemAvailable|SwapTotal|SwapFree):\s+(\d+)", line)
        if m:
            out[m.group(1)] = int(m.group(2)) // 1024  # MB
    return out


def parse_net_dev(text):
    """'/proc/net/dev' -> {iface: {rx_bytes, tx_bytes, rx_err, tx_err}}"""
    out = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        vals = rest.split()
        if len(vals) < 16:
            continue
        out[iface.strip()] = {
            "rx_bytes": int(vals[0]), "rx_err": int(vals[2]),
            "tx_bytes": int(vals[8]), "tx_err": int(vals[10])}
    return out


def parse_tcp_retrans(text):
    """'/proc/net/snmp' の Tcp: RetransSegs。"""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("Tcp:") and "RetransSegs" in line and i + 1 < len(lines):
            keys = line.split()[1:]
            vals = lines[i + 1].split()[1:]
            d = dict(zip(keys, vals))
            if "RetransSegs" in d:
                return int(d["RetransSegs"])
    return None


def parse_hcitool_lq(text):
    m = re.search(r"Link quality:\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def parse_hcitool_rssi(text):
    m = re.search(r"RSSI return value:\s*(-?\d+)", text or "")
    return int(m.group(1)) if m else None


def parse_audio_route(text):
    """dumpsys telecom から音声ルーティング状態を抽出する。"""
    if not text:
        return None
    m = re.search(r"CallAudioRouteStateMachine:\s*\n\s*Current state:\s*(\S+)",
                  text)
    if m:
        return m.group(1)
    m = re.search(r"Entering state (\w+Route)", text)
    return m.group(1) if m else None


_DISCONNECT_LINE_RE = re.compile(
    r"disconnect\s*(?:cause|reason)|disconnectcause", re.IGNORECASE)
_DISCONNECT_CODE_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})\b")
_NETWORK_TYPES = ("NR", "LTE", "HSPA+", "HSPA", "HSUPA", "HSDPA", "UMTS",
                  "WCDMA", "EDGE", "GPRS", "GSM", "CDMA", "EVDO")
_NETWORK_TYPE_RE = re.compile(
    r"\b(" + "|".join(re.escape(x) for x in _NETWORK_TYPES) + r")\b")


_EPOCH_S_MIN = 10 ** 9
_EPOCH_MS_MIN = 10 ** 12
_MAX_CALL_S = 24 * 3600
_REL_MAX_S = 3600
_MAC_RE = re.compile(
    r"(?i)(?<![0-9a-f])([0-9a-f]{2}([:_])[0-9a-f]{2}"
    r"(?:\2[0-9a-f]{2}){4})(?![0-9a-f])")


def _mask_mac(text):
    def repl(m):
        mac = m.group(1).upper()
        return "**:**:**:**:**:" + mac[-2:]
    return _MAC_RE.sub(repl, text)


def _mask_text(text):
    # 区切り/国際電話とUUIDは event_log と共有、MAC は専用マスク
    return mask_phone_uuid(_mask_mac(text))


def _mask_tree(obj):
    if isinstance(obj, dict):
        return {k: _mask_tree(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_mask_tree(v) for v in obj]
    if isinstance(obj, str):
        return _mask_text(obj)
    return obj


def _infer_ts_unit(start, end):
    """時刻値の単位を推定する。判別不能は None。"""
    if start >= _EPOCH_MS_MIN and end >= _EPOCH_MS_MIN:
        return "ms"
    if _EPOCH_S_MIN <= start < _EPOCH_MS_MIN and \
            _EPOCH_S_MIN <= end < _EPOCH_MS_MIN:
        return "s"
    if start < _EPOCH_S_MIN and end < _EPOCH_S_MIN:
        return "relative"
    return None


def _call_duration_seconds(text):
    """connectTime と切断/終了時刻から通話秒数を計算できる場合だけ返す。

    時刻値の単位を明示的に判定する:
      epoch ms (>=1e12) -> ms、epoch s (1e9..1e12) -> s、
      それ未満の相対値 -> 秒 (差分>3600は判別不能で None)。
    単位が混在/負/非現実的な長さは None。
    """
    m_c = re.search(r"connectTime\s*[=:]\s*(\d+)", text or "")
    if not m_c:
        return None
    m_e = re.search(
        r"(?:disconnectTime|endTime|hangupTime)\s*[=:]\s*(\d+)", text)
    if not m_e:
        return None
    start, end = int(m_c.group(1)), int(m_e.group(1))
    diff = end - start
    if diff < 0:
        return None
    unit = _infer_ts_unit(start, end)
    if unit is None:
        return None
    if unit == "ms":
        dur = diff / 1000.0
    else:
        if unit == "relative" and diff > _REL_MAX_S:
            return None
        dur = float(diff)
    if dur > _MAX_CALL_S:
        return None
    return round(dur, 1)


def parse_telecom_end(text):
    """'dumpsys telecom' から通話終了の手がかりを抽出する (純粋パーサ)。

    端末により出力形式が異なるため寛容な正規表現で拾う。取得できない
    項目は None / 空リスト。秘密情報 (番号等) は使わない。
    """
    text = text or ""
    states = []
    for st in re.findall(r"\bstate=([A-Z_]+)", text):
        if st not in states:
            states.append(st)
    disconnect_causes = []
    for line in text.splitlines():
        if not _DISCONNECT_LINE_RE.search(line):
            continue
        codes = _DISCONNECT_CODE_RE.findall(line)
        entries = [c for c in codes if not c.startswith("DISCONNECT")]
        if not entries:
            entries = [_mask_text(line.strip())[:160]]
        for e in entries:
            if e not in disconnect_causes:
                disconnect_causes.append(e)
        if len(disconnect_causes) >= 20:
            break
    return {
        "states": states,
        "disconnect_causes": disconnect_causes,
        "call_duration": _call_duration_seconds(text),
        "audio_route": parse_audio_route(text),
    }


def parse_telephony_signal(text):
    """'dumpsys telephony.registry' から電波状態と通話状態を抽出する。"""
    text = text or ""
    m = re.search(r"\blevel=(\d+)", text)
    level = int(m.group(1)) if m else None
    m = re.search(r"(-?\d+)\s*dBm", text)
    dbm = int(m.group(1)) if m else None
    m = re.search(r"\basu=(\d+)", text)
    asu = int(m.group(1)) if m else None
    network_type = None
    for line in text.splitlines():
        if "mServiceState" in line:
            mt = _NETWORK_TYPE_RE.search(line)
            if mt:
                network_type = mt.group(1)
                break
    if network_type is None:
        m = re.search(r"mNetworkType=(\w+)", text)
        if m:
            network_type = m.group(1)
    m = re.search(r"mCallState=(\d+)", text)
    call_state = int(m.group(1)) if m else None
    return {"level": level, "dbm": dbm, "asu": asu,
            "network_type": network_type, "call_state": call_state}


def parse_bt_profile_state(text):
    """dumpsys bluetooth_manager 等からHFP接続状態らしい行を抽出。"""
    if not text:
        return None
    hits = []
    for line in text.splitlines():
        low = line.lower()
        if ("headset" in low or "hfp" in low) and \
                any(w in low for w in ("connected", "state", "audio")):
            hits.append(_mask_text(line.strip())[:160])
        if len(hits) >= 5:
            break
    return hits or None


class SeriesStats:
    """数値系列の min/max/avg/last 集計 (全点は保持しない)。"""

    def __init__(self):
        self.data = {}

    def add(self, name, value):
        if value is None:
            return
        d = self.data.setdefault(name, {"n": 0, "sum": 0.0, "min": None,
                                        "max": None, "last": None})
        d["n"] += 1
        d["sum"] += float(value)
        d["min"] = value if d["min"] is None else min(d["min"], value)
        d["max"] = value if d["max"] is None else max(d["max"], value)
        d["last"] = value

    def summary(self):
        return {k: {"n": d["n"], "min": d["min"], "max": d["max"],
                    "avg": round(d["sum"] / d["n"], 2) if d["n"] else None,
                    "last": d["last"]}
                for k, d in self.data.items()}


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _run(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout
    except Exception:
        return ""


class SystemSampler:
    """Pi側システム状態の定期サンプリング (5秒間隔想定)。"""

    def __init__(self, get_mac=None):
        self.get_mac = get_mac
        self.stats = SeriesStats()
        self._prev_cpu = None
        self._prev_net = None
        self._prev_retrans = None
        self.samples = 0
        self.service_states = {}
        self.android_snapshots = []
        self.telephony = None
        self.call_end_snapshots = []

    def sample(self):
        self.samples += 1
        cur_cpu = parse_proc_stat_cpu(_read("/proc/stat"))
        cpu = cpu_percent(self._prev_cpu, cur_cpu)
        self._prev_cpu = cur_cpu
        mem = parse_meminfo(_read("/proc/meminfo"))
        temp = None
        raw = _read("/sys/class/thermal/thermal_zone0/temp").strip()
        if raw.isdigit():
            temp = round(int(raw) / 1000.0, 1)
        load1 = None
        try:
            load1 = os.getloadavg()[0]
        except OSError:
            pass
        net = parse_net_dev(_read("/proc/net/dev"))
        net_delta = {}
        if self._prev_net:
            for iface in ("usb0", "wlan0", "eth0"):
                if iface in net and iface in self._prev_net:
                    net_delta[iface] = {
                        k: net[iface][k] - self._prev_net[iface][k]
                        for k in ("rx_bytes", "tx_bytes",
                                  "rx_err", "tx_err")}
        self._prev_net = net
        retrans = parse_tcp_retrans(_read("/proc/net/snmp"))
        retrans_delta = None
        if retrans is not None and self._prev_retrans is not None:
            retrans_delta = retrans - self._prev_retrans
        if retrans is not None:
            self._prev_retrans = retrans
        bt_lq = bt_rssi = None
        mac = self.get_mac() if self.get_mac else None
        if mac:
            bt_lq = parse_hcitool_lq(_run(["hcitool", "lq", mac]))
            bt_rssi = parse_hcitool_rssi(_run(["hcitool", "rssi", mac]))
        snap = {"cpu_pct": cpu, "mem_avail_mb": mem.get("MemAvailable"),
                "mem_total_mb": mem.get("MemTotal"), "temp_c": temp,
                "load1": load1, "bt_link_quality": bt_lq,
                "bt_rssi": bt_rssi, "net_delta": net_delta,
                "tcp_retrans_delta": retrans_delta}
        for name in ("cpu_pct", "mem_avail_mb", "temp_c", "load1",
                     "bt_link_quality", "bt_rssi", "tcp_retrans_delta"):
            self.stats.add(name, snap[name])
        for iface, d in net_delta.items():
            self.stats.add(f"net_{iface}_rx_bytes", d["rx_bytes"])
            self.stats.add(f"net_{iface}_tx_bytes", d["tx_bytes"])
        return snap

    def service_snapshot(self, when):
        """PipeWire/WirePlumber/bridge の稼働状態。"""
        states = {}
        for svc in ("pipewire", "wireplumber", "musephone-bridge"):
            out = _run(["systemctl", "--user", "is-active", svc],
                       timeout=5).strip()
            states[svc] = out or "unknown"
        self.service_states[when] = states
        return states

    def android_snapshot(self, when):
        """Android側の音声ルーティング/BTプロファイル状態 (adb)。"""
        telecom = _run(["adb", "shell", "dumpsys", "telecom"], timeout=10)
        bt = _run(["adb", "shell", "dumpsys", "bluetooth_manager"],
                  timeout=10)
        snap = {"when": when, "audio_route": parse_audio_route(telecom),
                "bt_profile": parse_bt_profile_state(bt)}
        if len(self.android_snapshots) < 20:
            self.android_snapshots.append(snap)
        return snap

    def telephony_snapshot(self):
        """Android側の電波状態/通話状態 (dumpsys telephony.registry)。"""
        out = _run(["adb", "shell", "dumpsys", "telephony.registry"],
                   timeout=5)
        snap = parse_telephony_signal(out)
        self.stats.add("signal_level", snap.get("level"))
        self.stats.add("signal_asu", snap.get("asu"))
        self.telephony = snap
        return snap

    def call_end_snapshot(self, when):
        """通話終了理由の手がかり (dumpsys telecom)。上限10件保持。"""
        out = _run(["adb", "shell", "dumpsys", "telecom"], timeout=10)
        parsed = parse_telecom_end(out)
        snap = {"when": when, **parsed}
        if len(self.call_end_snapshots) < 10:
            self.call_end_snapshots.append(snap)
        return snap

    def summary(self):
        return {
            "samples": self.samples, "series": self.stats.summary(),
            "service_states": _mask_tree(self.service_states),
            "android_snapshots": _mask_tree(self.android_snapshots),
            "telephony": _mask_tree(self.telephony),
            "call_end_snapshots": _mask_tree(self.call_end_snapshots),
        }
