#!/usr/bin/env python3
"""PCM -> WAV wrapping, in one place.

Ported from kaiwa's server/lib/wav.js. The 44-byte RIFF header is easy to
get subtly wrong (ByteRate / BlockAlign are the two fields people typo),
and it had been hand-written with struct.pack in several scripts here.
Anything that writes a WAV should call this module.

    from wav_lib import pcm_to_wav
    with open("out.wav", "wb") as fh:
        fh.write(pcm_to_wav(pcm_bytes, 24000))

The throwaway probes under live-test/ keep their inline version on
purpose: they are single-file diagnostics copied to a VM shell, and
giving them an import would break that property.
"""
import struct

DEFAULT_RATE = 24000          # Gemini TTS / Live output: 24 kHz, 16 bit, mono
BITS = 16
CHANNELS = 1

# RIFF / WAVE / fmt (16) / PCM(1) / mono(1) / rate / byte-rate / align /
# bits / data / size. "<" = no padding, so this is exactly 44 bytes.
_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")


def pcm_to_wav(pcm, sample_rate=DEFAULT_RATE):
    """Wrap raw little-endian 16-bit mono PCM in a WAV container."""
    pcm = bytes(pcm)
    data_size = len(pcm)
    block_align = CHANNELS * BITS // 8
    header = _HEADER.pack(
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, CHANNELS,
        sample_rate, sample_rate * block_align, block_align, BITS,
        b"data", data_size,
    )
    return header + pcm


def wav_header(sample_rate=DEFAULT_RATE, data_size=0):
    """Header only, for callers that stream the PCM afterwards."""
    block_align = CHANNELS * BITS // 8
    return _HEADER.pack(
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, CHANNELS,
        sample_rate, sample_rate * block_align, block_align, BITS,
        b"data", data_size,
    )


if __name__ == "__main__":
    import sys
    # pcm_to_wav.py in.raw out.wav [rate]  — the operator's one-liner.
    if len(sys.argv) < 3:
        raise SystemExit("usage: wav_lib.py in.raw out.wav [sample_rate]")
    rate = int(sys.argv[3]) if len(sys.argv) > 3 else DEFAULT_RATE
    with open(sys.argv[1], "rb") as src:
        data = src.read()
    with open(sys.argv[2], "wb") as dst:
        dst.write(pcm_to_wav(data, rate))
    print(f"wrote {sys.argv[2]}: {len(data)} bytes PCM @ {rate} Hz")
