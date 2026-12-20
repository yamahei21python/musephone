"""Pi向けSSHコマンドの組み立て (後方互換シム)。

実体は musephone.common.ssh。phone-call 単体実行でも import できるよう
repo root を sys.path に追加する。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.ssh import (  # noqa: E402,F401
    PI_DEFAULT_HOST,
    PI_DEFAULT_USER,
    ssh_base,
)
