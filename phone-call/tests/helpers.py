"""tests 共通ヘルパー: sys.path 追加・PCM 生成・共通 fake。"""
import math
import os
import struct
import sys
import threading

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_PHONE_CALL_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT_DIR = os.path.dirname(_PHONE_CALL_DIR)
sys.path.insert(0, _PHONE_CALL_DIR)
sys.path.insert(0, _REPO_ROOT_DIR)

_TIMEOUT = object()


class FakeLink:
    def __init__(self):
        self.ctrl = []

    def send_ctrl(self, obj):
        self.ctrl.append(obj)


def make_bridge(tmp, token="secret-token", **kw):
    import pi_bridge
    return pi_bridge.Bridge(link=FakeLink(), token=token, raw_dir=tmp, **kw)


def make_xml(items):
    """[(text, desc, (x1, y1, x2, y2)[, rid]), ...] -> uiautomator XML。"""
    out = ["<hierarchy>"]
    for item in items:
        text, desc, bounds = item[:3]
        rid = item[3] if len(item) > 3 else ""
        x1, y1, x2, y2 = bounds
        out.append(
            f'<node text="{text}" content-desc="{desc}" '
            f'resource-id="{rid}" '
            f'bounds="[{x1},{y1}][{x2},{y2}]" />')
    out.append("</hierarchy>")
    return "".join(out)


class FakeLive:
    def __init__(self, job=None, resumption_handle=None, gate=None,
                 on_close=None, recv_result=_TIMEOUT, recv_wait=0.02):
        self.job = job
        self.resumption_handle = resumption_handle
        self.sent_audio = []
        self.sent_turns = []
        self.close_info = None
        self.closed = False
        self.gate = gate
        self.on_close = on_close
        self.recv_result = recv_result
        self.recv_wait = recv_wait
        self.recv_entered = threading.Event()

    def connect(self, timeout=20):
        return {"setupComplete": {}}

    def send_audio(self, pcm):
        self.sent_audio.append(pcm)
        return True

    def send_client_turn(self, text):
        self.sent_turns.append(text)

    def recv_json(self, timeout=None):
        self.recv_entered.set()
        if self.gate is not None:
            self.gate.wait(2)
        else:
            threading.Event().wait(self.recv_wait)
        if self.recv_result is _TIMEOUT:
            raise TimeoutError
        return self.recv_result

    def close(self):
        self.closed = True
        if self.on_close is not None:
            self.on_close()


def tone_pcm(freq=400, amp=9000, frames=1):
    out = []
    for f in range(frames):
        for i in range(320):
            t = (f * 320 + i) / 16000
            out.append(int(amp * math.sin(2 * math.pi * freq * t)))
    return struct.pack(f"<{len(out)}h", *out)


def tone_pcm_seconds(seconds=1.0, freq=440, rate=16000, amp=10000):
    n = int(seconds * rate)
    return struct.pack(f"<{n}h",
                       *[int(amp * math.sin(2 * math.pi * freq * i / rate))
                         for i in range(n)])


def rms(pcm):
    n = len(pcm) // 2
    if n == 0:
        return 0
    s = struct.unpack(f"<{n}h", pcm[:n * 2])
    return math.sqrt(sum(x * x for x in s) / n)


def speech_like_pcm(amp=3000, frames=1):
    # 基本周波数150Hz+倍音の合成 (発話様、集中度は低め)
    out = []
    for f in range(frames):
        for i in range(320):
            t = (f * 320 + i) / 16000
            v = (math.sin(2 * math.pi * 150 * t)
                 + 0.6 * math.sin(2 * math.pi * 450 * t)
                 + 0.4 * math.sin(2 * math.pi * 900 * t)
                 + 0.3 * math.sin(2 * math.pi * 1200 * t))
            out.append(int(amp * v / 2.3))
    return struct.pack(f"<{len(out)}h", *out)
