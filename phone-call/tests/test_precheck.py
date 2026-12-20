"""precheck.run_precheck のテスト (deps注入、実BT操作なし)。"""
import unittest

import helpers  # noqa: F401
from precheck import run_precheck


class FakeTiming:
    def __init__(self):
        self.marks = []

    def mark(self, name, when):
        self.marks.append((name, when))


class FakeElog:
    def __init__(self):
        self.events = []

    def emit(self, event, data=None):
        self.events.append((event, data))


class FakeLink:
    def __init__(self):
        self.ctrl = []

    def send_ctrl(self, obj):
        self.ctrl.append(obj)


class FakeBridge:
    def __init__(self):
        self.timing = FakeTiming()
        self.elog = FakeElog()
        self.link = FakeLink()
        self.nodes = None
        self.profile_switched = False

    def now(self):
        return 1.5

    def try_profile_switch(self):
        self.profile_switched = True


def make_deps(profile_after="audio-gateway", call_state_val=0,
              reset_ok=True, connected=True, residual_after=False):
    state = {"profile": "headset-head-unit"}
    log_lines = []
    reset_calls = []

    class FakeResetter:
        def __init__(self, *a, **kw):
            self.args = a
            self.kw = kw

        def reset(self, card_id, sink, source):
            reset_calls.append((card_id, sink, source))
            return {"residual_before": False, "action": "reset",
                    "ok": reset_ok}

    class FakeNodes:
        def __init__(self, sink, source, seen, card_id):
            self.sink = sink
            self.source = source
            self.seen = seen
            self.card_id = card_id

    deps = {
        "bluez_nodes": lambda: ("sink1", "source1",
                                [{"name": "sink1"}, {"name": "source1"}],
                                "card1"),
        "call_state": lambda: call_state_val,
        "card_profile": lambda: ("card1", state["profile"]),
        "bt_connected": lambda: connected,
        "has_sco_nodes": lambda sink, source: (
            residual_after if sink is not None else False),
        "BtResetter": FakeResetter,
        "connected_mac": lambda: "AA:BB:CC:DD:EE:FF",
        "bt_disconnect": lambda mac: True,
        "set_discoverable_pairable": lambda: True,
        "xperia_tap_connect": lambda: True,
        "recover_controller": lambda: True,
        "BluezNodes": FakeNodes,
        "log": lambda *a: log_lines.append(a),
    }
    return deps, state, log_lines, reset_calls


class TestRunPrecheck(unittest.TestCase):
    def test_ok_path_emits_and_sends_ctrl(self):
        deps, state, logs, resets = make_deps()
        bridge = FakeBridge()
        state["profile"] = "audio-gateway"
        run_precheck(bridge, deps)
        self.assertEqual(len(resets), 1)
        self.assertEqual(bridge.nodes, None)
        self.assertFalse(bridge.profile_switched)
        result = bridge.link.ctrl[-1]
        self.assertEqual(result["event"], "precheck_result")
        self.assertTrue(result["ok"])
        self.assertEqual(result["card_profile"], "audio-gateway")
        self.assertEqual(result["volume_control"],
                         "in_call_keyevent_to_target6")
        self.assertEqual([e[0] for e in bridge.elog.events],
                         ["bt_reset", "precheck"])
        self.assertEqual([m[0] for m in bridge.timing.marks],
                         ["precheck_start", "precheck_end"])

    def test_call_active_skips_reset_and_fails(self):
        deps, state, logs, resets = make_deps(call_state_val=2,
                                              connected=True)
        deps["has_sco_nodes"] = lambda sink, source: True
        bridge = FakeBridge()
        run_precheck(bridge, deps)
        self.assertEqual(resets, [])
        result = bridge.link.ctrl[-1]
        self.assertFalse(result["ok"])
        self.assertEqual(result["bt_reset"],
                         {"residual_before": True,
                          "action": "none", "ok": False})
        self.assertEqual(result["call_state"], 2)

    def test_profile_switched_to_audio_gateway(self):
        deps, state, logs, resets = make_deps()

        def switch_cb():
            bridge.profile_switched = True
            state["profile"] = "audio-gateway"
        bridge = FakeBridge()
        bridge.try_profile_switch = switch_cb
        run_precheck(bridge, deps)
        self.assertIsNotNone(bridge.nodes)
        self.assertTrue(bridge.profile_switched)
        result = bridge.link.ctrl[-1]
        self.assertEqual(result["card_profile"], "audio-gateway")
        self.assertTrue(result["ok"])

    def test_reset_failure_or_residual_fails(self):
        deps, state, logs, resets = make_deps(reset_ok=False)
        state["profile"] = "audio-gateway"
        bridge = FakeBridge()
        run_precheck(bridge, deps)
        result = bridge.link.ctrl[-1]
        self.assertFalse(result["ok"])
        self.assertFalse(result["bt_reset"]["ok"])

        deps2, state2, _, _ = make_deps(residual_after=True)
        state2["profile"] = "audio-gateway"
        bridge2 = FakeBridge()
        run_precheck(bridge2, deps2)
        result2 = bridge2.link.ctrl[-1]
        self.assertFalse(result2["ok"])
        self.assertTrue(result2["residual_nodes"])

    def test_call_active_does_not_switch_profile(self):
        deps, state, logs, resets = make_deps(call_state_val=2)
        deps["has_sco_nodes"] = lambda sink, source: True
        bridge = FakeBridge()
        run_precheck(bridge, deps)
        self.assertFalse(bridge.profile_switched)
        self.assertIsNone(bridge.nodes)
        result = bridge.link.ctrl[-1]
        self.assertFalse(result["ok"])
        self.assertEqual(result["call_state"], 2)
        self.assertEqual(result["card_profile"], "headset-head-unit")

    def test_bluez_mac_masked_in_outputs(self):
        import json
        deps, state, logs, resets = make_deps()
        state["profile"] = "audio-gateway"
        raw = "3C_38_F4_16_85_69"
        sink = f"bluez_output.{raw}.1"
        source = f"bluez_input.{raw}.0"
        deps["bluez_nodes"] = lambda: (
            sink, source, [(sink, "Audio/Sink", "audio-gateway")], "card1")

        class MaskResetter:
            def __init__(self, *a, **kw):
                pass

            def reset(self, card_id, s, src):
                return {"residual_before": False, "action": "bt_reconnect",
                        "ok": True, "sink": s, "source": src}
        deps["BtResetter"] = MaskResetter
        bridge = FakeBridge()
        run_precheck(bridge, deps)
        dump = json.dumps(
            [bridge.link.ctrl, bridge.elog.events,
             [[str(x) for x in line] for line in logs]],
            ensure_ascii=False, default=str)
        self.assertNotIn(raw, dump)
        self.assertIn("XX_XX_XX_XX_85_69", dump)


if __name__ == "__main__":
    unittest.main()
