"""Audio check: list devices, record 3 seconds, play it back, then speak a Piper test line.

Usage:
    python scripts/test_audio.py --list
    python scripts/test_audio.py [--input 1] [--output 3] [--seconds 3] [--no-tts]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import sounddevice as sd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> None:
    """Audio test: list devices, record a few seconds, play it back, then speak a test line."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--input", type=int, default=None)
    ap.add_argument("--output", type=int, default=None)
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--no-tts", action="store_true")
    args = ap.parse_args()

    print(sd.query_devices())
    print(f"\nDefault input/output: {sd.default.device}")
    if args.list:
        return

    sr = 16000
    print(f"\n🎤 Recording {args.seconds:.0f} s — say something…")
    rec = sd.rec(int(args.seconds * sr), samplerate=sr, channels=1, dtype="float32", device=args.input)
    sd.wait()
    level = float(np.sqrt(np.mean(rec**2)))
    print(f"   RMS level: {level:.4f}  {'(very quiet — check mic/permissions!)' if level < 0.002 else '(ok)'}")
    print("🔊 Playing back…")
    sd.play(rec, sr, device=args.output)
    sd.wait()

    if not args.no_tts:
        from app.config import get_settings
        from app.audio_io import Speaker
        from app.tts import PiperTTS

        s = get_settings()
        try:
            tts = PiperTTS(s)
        except FileNotFoundError as e:
            print(f"Skipping TTS: {e}")
            return
        line = f"Hello! Thank you for calling {s.store_name}. How are you doing today?"
        print(f"🗣  {line}")
        Speaker(args.output).play(tts.synthesize(line), tts.sample_rate)
    print("Done.")


if __name__ == "__main__":
    main()
