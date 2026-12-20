#!/usr/bin/env python3
"""VM -> Pi 直結TCP (SSH層なし)。後方互換シム。

実体は musephone.common.tunnel。phone-call 単体実行でも import できるよう
repo root を sys.path に追加する。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.tunnel import (  # noqa: E402,F401
    DEFAULT_PROXY_PORT,
    PI_HOST,
    connect_direct,
)
