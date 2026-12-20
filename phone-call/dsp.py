"""dsp シム。実体は musephone.common.dsp。既存 import 互換のため再エクスポート。"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from musephone.common.dsp import *  # noqa: F401,F403
from musephone.common.dsp import (  # noqa: F401
    SAMPLE_RATE,
    FRAME_MS,
    FRAME_DURATION_S,
    FRAME_SAMPLES,
    TONE_RMS_MIN,
    TONE_CREST_MAX,
    TONE_CONC_MIN,
    TONE_FREQ_BANDS,
    spectral_concentration,
    is_tone_frame,
    resample_24k_to_16k,
    pcm_samples,
    frame_rms,
    dither_frame,
)
