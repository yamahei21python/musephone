#!/usr/bin/env python3
"""Pi⇔VM フレーミング送受信の単一実装。

audio_relay.pack_frame 形式 (長さプレフィックス+フレーム) を Pi側
(pi_bridge.Link) と VM側 (test_call.Orchestrator) で共用する。
実体は musephone.common.framing。stdlib のみ。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.framing import (  # noqa: F401 (再エクスポート)
    FrameChannel,
    TYPE_AUDIO,
    TYPE_BYE,
    TYPE_CTRL,
    pack_frame,
    unpack_frame,
    LEN,
)

BATCH_FRAMES = 5  # 100msバッチ (20msフレーム×5)
