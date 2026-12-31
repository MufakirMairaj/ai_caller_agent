"""faster-whisper speech-to-text (model loaded once at startup)."""

from __future__ import annotations

import re

import numpy as np
from loguru import logger

from app.config import Settings

# Common Whisper hallucinations on noise/silence.
_HALLUCINATIONS = re.compile(r"^(thanks for watching.*|you\.?|\.+|subtitles by.*|♪+|\[.*\]|\(.*\))$", re.I)


class WhisperSTT:
    def __init__(self, settings: Settings, product_names: list[str]) -> None:
        """Load the Whisper model and build a hint prompt from product names to improve recognition."""
        from faster_whisper import WhisperModel

        compute = "float16" if settings.whisper_device == "cuda" else "int8"
        logger.info("Loading faster-whisper '{}' on {} ({})", settings.whisper_model, settings.whisper_device, compute)
        self.model = WhisperModel(
            settings.whisper_model,
            device=settings.whisper_device,
            compute_type=compute,
            download_root=str(settings.models_dir / "whisper"),
        )
        # Product names bias recognition toward the catalog (prompt is capped at ~224 tokens).
        # Sizes add nothing, and sampling evenly keeps every category represented.
        words = list(dict.fromkeys(re.sub(r"\s*\d+\s*\w*$", "", n).strip() for n in product_names))
        step = max(1, len(words) // 45)
        self.initial_prompt = "A customer ordering by phone from a store: " + ", ".join(words[::step]) + "."
        self.english_only = settings.whisper_model.endswith(".en")

    def transcribe(self, audio: np.ndarray) -> str:
        """Turn recorded audio into text. Returns '' for silence, noise or Whisper's made-up phrases."""
        if audio is None or audio.size < 1600:  # < 0.1 s
            return ""
        audio = audio.astype(np.float32)
        peak = float(np.abs(audio).max())
        if 0.001 < peak < 0.5:  # phone lines are often quiet
            audio = audio * (0.9 / peak)
        segments, _info = self.model.transcribe(
            audio,
            language="en",
            beam_size=1,
            vad_filter=False,
            initial_prompt=self.initial_prompt,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        parts = []
        for seg in segments:
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            parts.append(seg.text.strip())
        text = " ".join(p for p in parts if p).strip()
        # On near-silence Whisper can repeat its prompt or invent a stock phrase.
        if _HALLUCINATIONS.match(text) or "ordering by phone" in text.lower():
            return ""
        return text
