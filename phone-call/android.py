"""Android ADB 制御: 通話状態取得と通話中音量制御 (反響対策)。

pi_bridge.py から分離した Android 責務モジュール (stdlib のみ)。
音量制御の実測コメントは元の pi_bridge.py からそのまま移設。
"""
import re
import threading
import time

import android_control

CALL_STATE_IDLE = 0
CALL_STATE_RINGING = 1
CALL_STATE_OFFHOOK = 2


def call_state():
    try:
        out = android_control.adb_exec(
            "shell", "dumpsys", "telephony.registry",
            timeout=5, text=True).stdout
    except Exception:
        return None
    states = [int(x) for x in re.findall(r"mCallState=(\d+)", out)]
    return max(states) if states else None


# --- 通話中音量制御 (反響対策、2026-12-20) ---
# 本人フィードバック: 自分の声だけが反響して聞こえる (AI音声は反響なし)。
# settings DB書き換えはAudioService実音量に効かず、cmd media_session
# volumeもAppOps不具合で弾かれるため、通話中の音量キー (keyevent 25) が
# 残る手段。job=10実測 (応答なし発信): 音量キー6回で
# STREAM_BLUETOOTH_SCO bt_sco 15->9 (1回=1段)、VOICE_CALLは不変。
# つまり通話中キーはSCOストリームを操作する。SCOはMin0/Max15。
# 目標値は6にする (2026-12-20 job=11で見直し): 下限1まで下げたら
# 相手音声RMSが最大151でゲート閾値450に届かず会話不成立 (反響は
# 消えた)。音量15のjob=9では発話RMS数千 (p95約5800) で会話成立・
# 反響あり。Androidの音量カーブを1段約2〜2.5dBと推定すると、
# 15->6は約18〜22dB低下 (振幅約0.08〜0.13倍) で、発話RMSは
# 数百程度まで落ちるが、ゲート閾値を180へ下げ+AGC最大10倍
# (audio_input.py) と合わせれば第一声を拾える見込み。録音
# (test-call4/job=9) を0.09倍にスケールした事前検証でも、呼出音では
# 解放されず発話で解放された。目標5 (約0.06倍) では同検証で
# 解放されなかったため6を採用。反響が残れば5、ゲート不発なら
# 7へ段階調整する。
# 回数はbeforeスナップショットの現在値から目標値までの差分で決め、
# 現在値が目標未満 (job=11後の1等) なら音量キー上げ (keyevent 24)
# で戻す。現在値不明時は、まず下げ15回で最小0へ頭打ちさせてから
# 上げ目標値回で確定させる。
# Pi側wpctl sink 0.5はjob=10でAndroid側への同期が確認できず、AI音声を
# 相手へ小さくするだけなので外した (2026-12-20)。
VOLUME_UP_KEYEVENT = 24
VOLUME_DOWN_KEYEVENT = 25
SCO_VOLUME_TARGET_INDEX = 6
SCO_VOLUME_MAX_PRESSES = 15  # Max15->Min0 の全段数 (現在値不明時の上限)


def parse_stream_volumes(text):
    """dumpsys audio から対象ストリームの実音量を抽出する (純粋パーサ)。

    戻り値: {stream: {"min": int, "max": int,
                      "current": {device: index}, "devices": str}}
    """
    wanted = ("STREAM_VOICE_CALL", "STREAM_BLUETOOTH_SCO")
    out = {}
    current_stream = None
    for line in (text or "").splitlines():
        if line.startswith("- "):
            # "- VOLUME GROUP ..." 等の見出しでもセクションを閉じる
            # (閉じないと後続のMin/Max/Currentで上書きされる)
            current_stream = None
        m = re.match(r"- (STREAM_\w+)(?: \(aliased.*\))?:\s*$", line)
        if m:
            current_stream = m.group(1) if m.group(1) in wanted else None
            if current_stream and current_stream not in out:
                out[current_stream] = {"current": {}}
            elif current_stream:
                current_stream = None  # 2回目以降 (VOLUME GROUP等) は無視
            continue
        if current_stream is None:
            continue
        s = line.strip()
        m = re.match(r"(Min|Max):\s*(\d+)", s)
        if m:
            out[current_stream][m.group(1).lower()] = int(m.group(2))
            continue
        if s.startswith("Current:"):
            out[current_stream]["current"] = {
                dev: int(idx) for _num, dev, idx in
                re.findall(r"(\d+) \(([^)]+)\):\s*(\d+)", s)}
            continue
        if s.startswith("Devices:"):
            out[current_stream]["devices"] = s[len("Devices:"):].strip()
    return out


def sco_current_value(volumes):
    """volumes スナップショットの STREAM_BLUETOOTH_SCO bt_sco 現在値。

    読めなければ None。
    """
    try:
        sco = (volumes or {}).get("STREAM_BLUETOOTH_SCO") or {}
        current = (sco.get("current") or {}).get("bt_sco")
        return int(current) if current is not None else None
    except Exception:
        return None


def android_audio_volumes(run=None):
    """dumpsys audio の実音量スナップショット (失敗時は error)。"""
    try:
        if run is None:
            r = android_control.adb_exec(
                "shell", "dumpsys", "audio", timeout=15, text=True)
        else:
            r = run(["adb", "shell", "dumpsys", "audio"],
                    capture_output=True, text=True, timeout=15)
        return parse_stream_volumes(r.stdout)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def send_volume_keys(plan, run=None,
                     sleep=time.sleep, interval_s=0.05):
    """音量キー計画 [(keyevent, 回数), ...] を順に送る。rc のリスト。"""
    rcs = []
    total = sum(n for _k, n in plan)
    sent = 0
    for keyevent, presses in plan:
        for _ in range(presses):
            if run is None:
                r = android_control.adb_exec(
                    "shell", "input", "keyevent", str(keyevent),
                    timeout=10, text=True)
            else:
                r = run(["adb", "shell", "input", "keyevent",
                         str(keyevent)],
                        capture_output=True, text=True, timeout=10)
            rcs.append(r.returncode)
            sent += 1
            if sent < total:
                sleep(interval_s)
    return rcs


def send_volume_down(presses=SCO_VOLUME_MAX_PRESSES, run=None,
                     sleep=time.sleep, interval_s=0.05):
    """音量キー (VOLUME_DOWN) を presses 回送る。戻り値: rc のリスト。"""
    return send_volume_keys([(VOLUME_DOWN_KEYEVENT, presses)],
                            run=run, sleep=sleep, interval_s=interval_s)


def volume_key_plan(before, target=SCO_VOLUME_TARGET_INDEX):
    """beforeスナップショットから目標値targetへ合わせるキー計画。

    STREAM_BLUETOOTH_SCO bt_sco現在値が読めれば差分だけ下げる/上げる
    (現在値が目標未満なら VOLUME_UP で戻す)。読めなければ下げ15回で
    最小0へ頭打ちさせてから上げtarget回で確定させる。
    戻り値: [(keyevent, 回数), ...] (回数0の段は含めない)。
    """
    current = sco_current_value(before)
    if current is None:
        plan = [(VOLUME_DOWN_KEYEVENT, SCO_VOLUME_MAX_PRESSES),
                (VOLUME_UP_KEYEVENT, target)]
    else:
        diff = current - target
        if diff > 0:
            plan = [(VOLUME_DOWN_KEYEVENT,
                     min(SCO_VOLUME_MAX_PRESSES, diff))]
        elif diff < 0:
            plan = [(VOLUME_UP_KEYEVENT,
                     min(SCO_VOLUME_MAX_PRESSES, -diff))]
        else:
            plan = []
    # 回数0の段は送信計画に含めない
    return [(k, n) for k, n in plan if n > 0]


def hangup(log=None):
    """通話終了キー (keyevent 6) を送る。"""
    try:
        android_control.send_keyevent(6)
        if log:
            log("hangup sent")
    except Exception as e:
        if log:
            log("hangup error", e)


def hangup_line(log=None):
    """LINEアプリを force-stop して通話を確実に終了する (LINE VoIP用)。"""
    try:
        android_control.force_stop("jp.naver.line.android")
        if log:
            log("line hangup sent")
    except Exception as e:
        if log:
            log("line hangup error", e)


def ensure_hangup(dialed, call_state, hangup_fn, log=None):
    """発信済みで通話が残っていれば必ず切断する (放置通話防止)。"""
    if not dialed:
        return
    state = call_state()
    if state != CALL_STATE_IDLE:
        if log:
            log("ensure_hangup: call_state=", state)
        hangup_fn()


def android_snapshot_async(bridge, when):
    """Android状態スナップショットを別スレッドで記録する (本番経路のみ)。"""
    if not bridge.capture_btmon:
        return  # 本番経路のみ (テスト/デバッグではadbを叩かない)
    def _go():
        try:
            snap = bridge.sampler.android_snapshot(when)
            bridge.elog.emit("android_snapshot", snap)
        except Exception as e:
            bridge._err("android_snapshot_error", e)
    threading.Thread(target=_go, daemon=True).start()


def volume_control_should_run(dialed, state, have_fresh_nodes, already_done):
    """音量制御の発火判定 (純粋ロジック)。

    通話中 (state==2=offhook) かつ発信後に現れたSCOノードで
    recorder/player起動済みのときだけ1回。通話外で音量キーを送ると
    MUSIC音量が下がるだけなので、条件を満たすまで送らない。
    """
    return bool(dialed and state == CALL_STATE_OFFHOOK and have_fresh_nodes
                and not already_done)
