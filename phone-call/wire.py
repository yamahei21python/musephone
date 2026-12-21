#!/usr/bin/env python3
"""Pi⇔VM フレーミング送受信の互換シム。

実体は musephone.common.framing（フレーム形式・FrameChannel・計装）。
このファイルは従来の import 名を維持するための再エクスポートのみを持つ。

2026-12-21 中継停滞対策（実体側の docstring 参照）:
- 音声は有界キュー経由で別スレッド送信し、古い音声バッチは破棄する。
- ctrl はキューを迂回して直接送る。
- stats() で送受信・キュー・スループットを取得できる。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.framing import (  # noqa: F401 再エクスポート
    FrameChannel,
    LEN,
    MAGIC,
    SNDBUF_BYTES,
    TYPE_AUDIO,
    TYPE_BYE,
    TYPE_CTRL,
    VERSION,
    pack_frame,
    unpack_frame,
)

BATCH_FRAMES = 5  # 100msバッチ (20msフレーム×5)
