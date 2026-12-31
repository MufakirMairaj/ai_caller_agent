"""Silero VAD (ONNX) streaming wrapper + utterance segmenter.

Deviation from spec: instead of `silero-vad` via PyTorch (a ~700 MB dependency), this uses
the same Silero VAD v6 model shipped as ONNX inside faster-whisper, run with onnxruntime.
Same model, same accuracy, much smaller install.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
FRAME = 512  # 32 ms at 16 kHz (Silero's required window)
CONTEXT = 64


def _model_path() -> Path:
    """Location of the Silero VAD model file bundled with faster-whisper."""
    from faster_whisper.utils import get_assets_path

    return Path(get_assets_path()) / "silero_vad_v6.onnx"


class SileroVAD:
    def __init__(self, threshold: float = 0.5) -> None:
        """Load the Silero voice-activity model with onnxruntime."""
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self.session = ort.InferenceSession(
            str(_model_path()), providers=["CPUExecutionProvider"], sess_options=opts
        )
        self.threshold = threshold
        self.reset()

    def reset(self) -> None:
        """Clear the model's memory before a new piece of audio."""
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._ctx = np.zeros(CONTEXT, dtype=np.float32)

    def prob(self, frame: np.ndarray) -> float:
        """Speech probability for exactly one 512-sample float32 frame."""
        frame = np.asarray(frame, dtype=np.float32).reshape(-1)
        if frame.shape[0] != FRAME:
            raise ValueError(f"frame must be {FRAME} samples")
        x = np.concatenate([self._ctx, frame])[None, :]
        out, self._h, self._c = self.session.run(None, {"input": x, "h": self._h, "c": self._c})
        self._ctx = frame[-CONTEXT:].copy()
        return float(np.asarray(out).reshape(-1)[0])

    def is_speech(self, frame: np.ndarray) -> bool:
        """True if this frame probably contains speech."""
        return self.prob(frame) >= self.threshold


@dataclass
class SegmenterEvent:
    kind: str  # "start" | "end"
    audio: np.ndarray | None = None


class UtteranceSegmenter:
    """Turns a stream of frames into utterances: start after ~96 ms of speech,
    end after `end_silence_ms` of silence."""

    def __init__(
        self,
        vad: SileroVAD,
        end_silence_ms: int = 700,
        start_frames: int = 3,
        preroll_ms: int = 300,
        min_speech_ms: int = 250,
        max_utterance_sec: float = 30.0,
    ) -> None:
        """Convert the time settings (ms) into frame counts and reset."""
        self.vad = vad
        fms = FRAME / SAMPLE_RATE * 1000
        self.end_frames = max(1, int(end_silence_ms / fms))
        self.tail_frames = max(1, int(300 / fms))
        self.start_frames = start_frames
        self.min_frames = max(1, int(min_speech_ms / fms))
        self.max_frames = int(max_utterance_sec * 1000 / fms)
        self.preroll: collections.deque[np.ndarray] = collections.deque(maxlen=max(1, int(preroll_ms / fms)))
        self.reset()

    min_rms = 0.0  # raised while the agent talks, so faint leftover echo can't count as speech

    def reset(self) -> None:
        """Forget any partial utterance and start fresh."""
        self.vad.reset()
        self.preroll.clear()
        self.in_speech = False
        self.buf: list[np.ndarray] = []
        self.speech_run = 0
        self.silence_run = 0
        self.speech_frames = 0

    def feed(self, frame: np.ndarray) -> SegmenterEvent | None:
        """Feed one audio frame.

        Returns a 'start' event when speech begins, an 'end' event (with the audio)
        when the caller stops talking, or None otherwise. 'end' has audio=None if it was too short.
        """
        speech = self.vad.is_speech(frame)
        if speech and self.min_rms and float(np.sqrt(np.mean(frame**2))) < self.min_rms:
            speech = False
        if not self.in_speech:
            self.preroll.append(frame)
            self.speech_run = self.speech_run + 1 if speech else 0
            if self.speech_run >= self.start_frames:
                self.in_speech = True
                self.buf = list(self.preroll)
                self.speech_frames = self.speech_run
                self.silence_run = 0
                return SegmenterEvent("start")
            return None
        self.buf.append(frame)
        if speech:
            self.speech_frames += 1
            self.silence_run = 0
        else:
            self.silence_run += 1
        if self.silence_run >= self.end_frames or len(self.buf) >= self.max_frames:
            # Keep ~300 ms after the last word; the long wait itself is just silence, and
            # sending it to Whisper only slows it down and invites made-up words.
            keep = len(self.buf) - max(0, self.silence_run - self.tail_frames)
            audio = np.concatenate(self.buf[:keep])
            enough = self.speech_frames >= self.min_frames
            self.reset()
            return SegmenterEvent("end", audio if enough else None)
        return None
