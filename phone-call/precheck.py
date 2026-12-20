"""発信前 precheck 手順 (BT再接続・プロファイル寄せ・result 組み立て)。

pi_bridge.Bridge.on_ctrl の cmd=="precheck" から呼ばれる。
テストが pi_bridge.call_state / pi_bridge.go_home を patch するため、
依存関数はすべて呼び出し時に pi_bridge 側から注入する。
BTリセット自体は bt_control.BtControl (再利用モジュール) 経由で実行する。
"""
from bt_control import BtControl
from bt import mask_bluez as _mask_bluez_fallback
import android


def run_precheck(bridge, deps):
    """precheck 本体。timing.mark("precheck_start") 以降を実行する。

    deps は pi_bridge の globals()。テストの mock.patch.object(pi_bridge,
    "call_state", ...) 等が呼び出し時に反映されるよう、毎回辞書から解決する。
    go_home と go_home イベント emit は pi_bridge.run_precheck 側で行う
    (テストが pi_bridge.py ソースに "when": "precheck_start" を要求)。
    """
    bluez_nodes = deps["bluez_nodes"]
    call_state = deps["call_state"]
    card_profile = deps["card_profile"]
    bt_connected = deps["bt_connected"]
    has_sco_nodes = deps["has_sco_nodes"]
    resetter_cls = deps["BtResetter"]
    connected_mac = deps["connected_mac"]
    bt_disconnect = deps["bt_disconnect"]
    set_discoverable_pairable = deps["set_discoverable_pairable"]
    xperia_tap_connect = deps["xperia_tap_connect"]
    recover_controller = deps["recover_controller"]
    nodes_cls = deps["BluezNodes"]
    log = deps["log"]
    mask = deps.get("mask_bluez") or _mask_bluez_fallback
    bridge.timing.mark("precheck_start", bridge.now())
    sink, source, seen, card_id = bluez_nodes()
    state = call_state()
    # eSCO競合対策: 通話前は毎回BT完全切断→Xperia発再接続で
    # ACLを張り直す (BtResetter)。残存ノードが無くてもSCOが
    # 開かないことがあるため残存検出時に限らない
    # (2026-12-20 store-call-3)。通話中 (state!=0) は切らない。
    # リセット失敗時は発信中止 (fail-safe)。
    reset = {"residual_before": has_sco_nodes(sink, source),
             "action": "none", "ok": state == android.CALL_STATE_IDLE}
    if state == android.CALL_STATE_IDLE:
        reset = BtControl(
            get_mac=connected_mac, disconnect=bt_disconnect,
            set_discoverable=set_discoverable_pairable,
            tap_connect=xperia_tap_connect, is_connected=bt_connected,
            get_nodes=bluez_nodes, get_profile=card_profile,
            recover=recover_controller,
            resetter_cls=resetter_cls).reset(card_id, sink, source)
        reset = mask(reset)
        log("precheck bt_reset:", reset)
        bridge.elog.emit("bt_reset", reset)
        sink, source, seen, card_id = bluez_nodes()
    # SCO対策: 発信前にプロファイルをaudio-gatewayへ寄せる
    # (通話中はeSCO競合を踏むため idle 時のみ)
    _, profile = card_profile()
    if (state == android.CALL_STATE_IDLE and card_id is not None
            and profile != "audio-gateway"):
        log("precheck: profile", profile, "-> set audio-gateway")
        bridge.nodes = nodes_cls(sink, source, seen, card_id)
        bridge.try_profile_switch()
        _, profile = card_profile()
        sink, source, seen, card_id = bluez_nodes()
    # 反響対策の音量制御は通話開始後 (offhook+SCO確定) に行う。
    # settings値書き換えは実音量に効かないと実測で判明したため
    # precheckでの最小化処理は廃止した (2026-12-20)。
    result = {"event": "precheck_result",
              "volume_control": "in_call_keyevent_to_target6",
              "bt_connected": bt_connected(),
              "card_present": card_id is not None,
              "card_profile": profile,
              "call_state": state,
              "nodes": mask(seen),
              "bt_reset": mask(reset),
              "residual_nodes": has_sco_nodes(sink, source)}
    result["ok"] = bool(result["bt_connected"]
                        and result["card_present"]
                        and result["card_profile"] == "audio-gateway"
                        and result["call_state"] == android.CALL_STATE_IDLE
                        and reset["ok"]
                        and not result["residual_nodes"])
    bridge.timing.mark("precheck_end", bridge.now())
    log("precheck:", result)
    bridge.elog.emit("precheck", result)
    bridge.link.send_ctrl(result)
