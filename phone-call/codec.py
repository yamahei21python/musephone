"""Opus コーデック (libopus ctypes バックエンド + PCM モック)

relay.py から切り出し。挙動・メソッド・引数・bitrate既定は不変。
- macOS/Linux 両対応: ライブラリ探索は環境変数 MUSEPHONE_OPUS_LIB →
  ctypes.util.find_library("opus") → 候補名の順。
- ライブラリ解決は OpusCodec インスタンス生成時のみ行う (import 副作用なし)。
"""
import ctypes
import ctypes.util
import os

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 320
BITRATE = 24000

LIB_ENV_VAR = "MUSEPHONE_OPUS_LIB"
LIB_CANDIDATES = ("libopus.so.0", "libopus.so", "libopus.0.dylib", "libopus.dylib")


def resolve_opus_library():
    """libopus を解決して CDLL を返す。

    優先順位:
      1. 環境変数 MUSEPHONE_OPUS_LIB
      2. ctypes.util.find_library("opus")
      3. 既知の候補名 (LIB_CANDIDATES) を順に
    全滅時は試した名前を列挙した RuntimeError。
    """
    tried = []
    env_name = os.environ.get(LIB_ENV_VAR)
    if env_name:
        tried.append(env_name)
        try:
            return ctypes.CDLL(env_name)
        except OSError:
            pass
    found = ctypes.util.find_library("opus")
    if found:
        tried.append(found)
        try:
            return ctypes.CDLL(found)
        except OSError:
            pass
    for name in LIB_CANDIDATES:
        tried.append(name)
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise RuntimeError(
        "libopus が見つからない (試した名前: " + ", ".join(tried) + ")。"
        f"環境変数 {LIB_ENV_VAR} でパスを指定するか libopus をインストールせよ"
    )


def opus_available():
    """libopus をロードできるか判定 (テストの skip ガード用)。"""
    try:
        resolve_opus_library()
        return True
    except (OSError, RuntimeError):
        return False


class OpusCodec:
    """libopus を ctypes で直接呼ぶ。VM/Pi 双方に libopus.so.0 があれば動く。"""

    def __init__(self, bitrate=BITRATE):
        self.lib = resolve_opus_library()
        lib = self.lib
        lib.opus_encoder_create.restype = ctypes.c_void_p
        lib.opus_decoder_create.restype = ctypes.c_void_p
        err = ctypes.c_int(0)
        # OPUS_APPLICATION_VOIP = 2048, channels=1
        self.enc = lib.opus_encoder_create(SAMPLE_RATE, 1, 2048, ctypes.byref(err))
        if err.value != 0 or not self.enc:
            raise RuntimeError(f"opus_encoder_create failed: {err.value}")
        self.dec = lib.opus_decoder_create(SAMPLE_RATE, 1, ctypes.byref(err))
        if err.value != 0 or not self.dec:
            raise RuntimeError(f"opus_decoder_create failed: {err.value}")
        self.bitrate = bitrate
        # OPUS_SET_BITRATE = 4002
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4002, bitrate)
        # OPUS_SET_INBAND_FEC = 4012, OPUS_SET_PACKET_LOSS_PERC = 4014
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4012, 1)
        lib.opus_encoder_ctl(ctypes.c_void_p(self.enc), 4014, 10)

    def set_bitrate(self, bitrate):
        """エンコーダのビットレートを途中で変更する (LINE切替用)。"""
        bitrate = max(6000, min(32000, int(bitrate)))
        self.lib.opus_encoder_ctl(
            ctypes.c_void_p(self.enc), 4002, bitrate)
        self.bitrate = bitrate
        return bitrate

    def encode(self, pcm: bytes) -> bytes:
        """PCM s16le 20ms (640byte) -> Opusフレーム"""
        assert len(pcm) == FRAME_SAMPLES * 2, len(pcm)
        out = ctypes.create_string_buffer(4000)
        n = self.lib.opus_encode(ctypes.c_void_p(self.enc),
                                 ctypes.c_char_p(pcm), FRAME_SAMPLES,
                                 out, 4000)
        if n < 0:
            raise RuntimeError(f"opus_encode failed: {n}")
        return out.raw[:n]

    def decode(self, payload):
        """Opusフレーム -> PCM s16le 20ms。payload=None は PLC 補完。"""
        out = ctypes.create_string_buffer(FRAME_SAMPLES * 2)
        if payload is None:
            n = self.lib.opus_decode(ctypes.c_void_p(self.dec), None, 0,
                                     ctypes.cast(out, ctypes.POINTER(ctypes.c_int16)),
                                     FRAME_SAMPLES, 0)
        else:
            n = self.lib.opus_decode(ctypes.c_void_p(self.dec),
                                     ctypes.c_char_p(payload), len(payload),
                                     ctypes.cast(out, ctypes.POINTER(ctypes.c_int16)),
                                     FRAME_SAMPLES, 0)
        if n < 0:
            raise RuntimeError(f"opus_decode failed: {n}")
        return out.raw[:n * 2]

    def close(self):
        self.lib.opus_encoder_destroy(ctypes.c_void_p(self.enc))
        self.lib.opus_decoder_destroy(ctypes.c_void_p(self.dec))


class PcmMockCodec:
    """libopus が無い環境用。PCMをそのまま運ぶ (帯域超過するので本番不可)。"""

    bitrate = None

    def set_bitrate(self, bitrate):
        self.bitrate = bitrate
        return bitrate

    def encode(self, pcm):
        return pcm

    def decode(self, payload):
        if payload is None:
            return b"\x00" * FRAME_SAMPLES * 2
        return payload

    def close(self):
        pass


def make_codec():
    try:
        return OpusCodec()
    except (OSError, RuntimeError):
        return PcmMockCodec()
