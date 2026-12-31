"""Download the Piper voice and the Whisper model once (then everything runs offline).

Usage:  python scripts/download_models.py [--voice en_US-amy-medium] [--whisper small.en]
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402

HF = "https://huggingface.co/rhasspy/piper-voices/resolve/main"


def voice_urls(voice: str) -> list[tuple[str, str]]:
    """Download links for a Piper voice (.onnx model + .onnx.json config)."""
    # en_US-amy-medium -> en/en_US/amy/medium/en_US-amy-medium.onnx
    lang_code, name, quality = voice.split("-", 2)
    family = lang_code.split("_")[0]
    base = f"{HF}/{family}/{lang_code}/{name}/{quality}/{voice}"
    return [(f"{base}.onnx?download=true", f"{voice}.onnx"), (f"{base}.onnx.json?download=true", f"{voice}.onnx.json")]


def download(url: str, dest: Path) -> None:
    """Download a file with retries; resumes a partial download. Skips it if already present."""
    if dest.exists() and dest.stat().st_size > 0:
        print(f"  ✓ {dest.name} already present")
        return
    print(f"  ↓ {dest.name}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, 6):
        have = tmp.stat().st_size if tmp.exists() else 0
        headers = {"User-Agent": "ai-caller-local/1.0"}
        if have:
            headers["Range"] = f"bytes={have}-"  # resume
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=120) as r:
                mode = "ab" if have and r.status == 206 else "wb"
                with tmp.open(mode) as f:
                    while chunk := r.read(1 << 16):
                        f.write(chunk)
            tmp.replace(dest)
            return
        except (TimeoutError, OSError) as e:
            wait = 5 * attempt
            print(f"    attempt {attempt} failed ({e}); retrying in {wait}s…", flush=True)
            time.sleep(wait)
    raise SystemExit(f"Could not download {dest.name}. Check your internet and run again (it resumes).")


def main() -> None:
    """Download the Piper voice and Whisper model so the agent can run offline."""
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default=Path(s.piper_voice).stem)
    ap.add_argument("--whisper", default=s.whisper_model)
    ap.add_argument("--skip-whisper", action="store_true")
    args = ap.parse_args()

    s.models_dir.mkdir(parents=True, exist_ok=True)
    print(f"Piper voice: {args.voice}")
    for url, fname in voice_urls(args.voice):
        download(url, s.models_dir / fname)

    if not args.skip_whisper:
        print(f"Whisper model: {args.whisper} (may take a minute)")
        from faster_whisper import WhisperModel

        WhisperModel(args.whisper, device="cpu", compute_type="int8", download_root=str(s.models_dir / "whisper"))
        print("  ✓ whisper ready")
    print("Done. Silero VAD ships inside faster-whisper, nothing else to download.")


if __name__ == "__main__":
    main()
