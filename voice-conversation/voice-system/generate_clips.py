#!/usr/bin/env python3
"""Batched aizuchi/filler clip generation (requirements v1.3, F15).

Reads clips-lines.txt (category<TAB>text per line), joins all lines into
ONE TTS request (the free-tier-friendly batching pattern), then splits
the returned audio on silence with ffmpeg and maps segments back to
lines in order. If the segment count does not match the line count it
refuses to guess and reports the mismatch.

Usage:
  generate_clips.py --dry-run   # print the plan, no API call
  generate_clips.py             # generate into ./clips + manifest.json
"""
import json
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from gemini_tts import synthesize, write_wav  # noqa: E402


def load_lines():
    lines = []
    with open(os.path.join(BASE, "clips-lines.txt"), "r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.rstrip("\n")
            if not raw.strip():
                continue
            if "\t" not in raw:
                raise SystemExit(f"clips-lines.txt: line lacks a TAB separator: {raw!r}")
            category, text = raw.split("\t", 1)
            lines.append((category.strip(), text.strip()))
    return lines


def silence_splits(wav_path, min_silence=0.45):
    """Return [(start, end), ...] speech segments via ffmpeg silencedetect."""
    proc = subprocess.run(
        ["ffmpeg", "-i", wav_path, "-af",
         f"silencedetect=noise=-40dB:d={min_silence}", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    log = proc.stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log)
    if not m:
        raise SystemExit("could not read the WAV duration from ffmpeg output; is the file valid?")
    duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    segments = []
    cursor = 0.0
    for i, s in enumerate(starts):
        if s - cursor > 0.15:
            segments.append((cursor, s))
        cursor = ends[i] if i < len(ends) else s
    if duration - cursor > 0.15:
        segments.append((cursor, duration))
    return segments


def main():
    lines = load_lines()
    dry = "--dry-run" in sys.argv
    joined = "\n".join(text for _cat, text in lines)
    print(f"plan: {len(lines)} lines in 1 TTS request ({len(joined)} chars)")
    for cat, text in lines:
        print(f"  [{cat}] {text}")
    if dry:
        return
    with open(os.path.join(BASE, "live_config.json"), "r", encoding="utf-8") as fh:
        voice = json.load(fh).get("voice_name") or "Kore"
    pcm = synthesize(joined, voice)
    os.makedirs(os.path.join(BASE, "clips"), exist_ok=True)
    joined_wav = os.path.join(BASE, "clips", "_joined.wav")
    write_wav(joined_wav, pcm)
    # 0.35s measured on the first real generation (2026-10-29, voice Kore):
    # inter-line pauses run ~0.3-0.4s, so the 0.45s default merged the
    # shortest line (「うん」) into its neighbour (9 segments for 10 lines),
    # while 0.25s split inside a line. 0.35s gave exactly 10.
    segments = silence_splits(joined_wav, min_silence=0.35)
    print(f"segments detected: {len(segments)} (lines: {len(lines)})")
    if len(segments) != len(lines):
        raise SystemExit("segment/line mismatch; refusing to map. "
                         "Adjust the lines or split per-line instead.")
    manifest = {"voice": voice, "clips": []}
    counters = {}
    for (cat, text), (start, end) in zip(lines, segments):
        counters[cat] = counters.get(cat, 0) + 1
        name = f"{cat}-{counters[cat]}.wav"
        out = os.path.join(BASE, "clips", name)
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(start), "-to", str(end),
             "-i", joined_wav, out],
            capture_output=True, check=True,
        )
        manifest["clips"].append({"file": name, "category": cat, "text": text})
    with open(os.path.join(BASE, "clips", "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    print(f"wrote {len(manifest['clips'])} clips + manifest.json")


if __name__ == "__main__":
    main()
