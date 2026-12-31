"""Piper TTS wrapper (voice loaded once). Synthesizes one sentence at a time."""

from __future__ import annotations

import re

import numpy as np
from loguru import logger

from app.config import Settings

_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def clean_for_speech(text: str) -> str:
    """Remove emojis/markdown and fix symbols so the text sounds right when spoken."""
    t = _EMOJI.sub("", text)
    t = re.sub(r"[*_#`>|~\[\]{}]", "", t)
    t = t.replace("&", " and ").replace("%", " percent").replace("Rs.", "rupees").replace("PKR", "rupees")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)  # 1,200 -> 1200
    t = re.sub(r"\s+", " ", t)
    return t.strip()


class PiperTTS:
    def __init__(self, settings: Settings) -> None:
        """Load the Piper voice and do one warm-up synthesis so the first reply isn't slow."""
        from piper import PiperVoice
        from piper.config import SynthesisConfig

        path = settings.piper_voice_path
        if not path.exists():
            raise FileNotFoundError(f"Piper voice not found: {path}. Run: python scripts/download_models.py")
        logger.info("Loading Piper voice {}", path.name)
        self.voice = PiperVoice.load(path, use_cuda=False)
        self.sample_rate = self.voice.config.sample_rate
        self.syn_config = SynthesisConfig(length_scale=settings.piper_length_scale)
        self.synthesize("Hello.")  # the first synthesis is slow; don't make the caller wait for it

    def synthesize(self, text: str) -> np.ndarray:
        """Turn text into audio (float32 samples at `self.sample_rate`)."""
        text = clean_for_speech(text)
        if not text:
            return np.zeros(0, dtype=np.float32)
        chunks = [c.audio_float_array for c in self.voice.synthesize(text, syn_config=self.syn_config)]
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(chunks).astype(np.float32)


class SentenceSplitter:
    """Accumulates streamed text and yields complete sentences."""

    _END = re.compile(r"(.+?[.!?])(\s+|$)", re.S)

    def __init__(self, min_chars: int = 12) -> None:
        """Start with an empty text buffer."""
        self.buf = ""
        self.min_chars = min_chars

    def feed(self, delta: str) -> list[str]:
        """Add new streamed text and return any sentences that are now complete.

        Very short sentences ('Sure!') are joined with the next one.
        """
        self.buf += delta
        out: list[str] = []
        while True:
            m = self._END.match(self.buf)
            # Need trailing whitespace to be sure the sentence ended ("Rs. 12.5" etc).
            if not m or not m.group(2):
                break
            sentence = m.group(1).strip()
            if len(sentence) < self.min_chars and len(self.buf) > len(m.group(0)):
                # Merge very short fragments ("Sure!") with the next sentence.
                nxt = self._END.match(self.buf[len(m.group(0)):])
                if nxt and nxt.group(2):
                    sentence = sentence + " " + nxt.group(1).strip()
                    self.buf = self.buf[len(m.group(0)) + len(nxt.group(0)):]
                    out.append(sentence)
                    continue
                break
            self.buf = self.buf[len(m.group(0)):]
            out.append(sentence)
        return out

    def flush(self) -> list[str]:
        """Return whatever text is left (end of the reply) and empty the buffer."""
        rest = self.buf.strip()
        self.buf = ""
        return [rest] if rest else []
