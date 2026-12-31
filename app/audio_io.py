"""Microphone capture (16 kHz mono, 512-sample frames) and interruptible speaker playback."""

from __future__ import annotations

import queue
import threading

import numpy as np
import sounddevice as sd
from loguru import logger

from app.vad import FRAME, SAMPLE_RATE


def list_devices() -> str:
    """Text list of all microphones and speakers on this computer."""
    return str(sd.query_devices())


def _resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """Change audio from one sample rate to another (simple linear interpolation)."""
    if src == dst or x.size == 0:
        return x.astype(np.float32)
    n = int(round(x.size * dst / src))
    return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


class EchoCanceller:
    """WebRTC echo cancellation: removes the agent's own voice from the microphone.

    The speaker hands every chunk it plays to `push_reference`; the microphone runs
    every captured 10 ms frame through `process`. Render and capture are paired in
    the mic thread, so the echo canceller always sees them in lockstep.
    """

    STEP = SAMPLE_RATE // 100  # WebRTC works on 10 ms frames

    def __init__(self, delay_ms: int = 60) -> None:
        """Set up the WebRTC audio processor (echo cancel, noise suppression, high-pass filter)."""
        from livekit import rtc

        self._rtc = rtc
        self._apm = rtc.AudioProcessingModule(
            echo_cancellation=True, noise_suppression=True, high_pass_filter=True
        )
        self._delay_ms = delay_ms
        self._ref = np.zeros(0, dtype=np.float32)
        self._lock = threading.Lock()
        self._mic_rest = np.zeros(0, dtype=np.float32)
        self._silence = np.zeros(self.STEP, dtype=np.int16).tobytes()

    def set_delay(self, delay_ms: int) -> None:
        """Set the expected delay (ms) between the speaker playing and the mic hearing it."""
        self._delay_ms = max(0, int(delay_ms))

    def push_reference(self, audio_16k: np.ndarray) -> None:
        """Give the canceller the audio being played, so it knows what echo to remove."""
        with self._lock:
            self._ref = np.concatenate([self._ref, audio_16k.astype(np.float32)])[-SAMPLE_RATE * 5:]

    def clear_reference(self) -> None:
        """Forget the played audio (e.g. playback was stopped)."""
        with self._lock:
            self._ref = np.zeros(0, dtype=np.float32)

    def _frame(self, x: np.ndarray):
        """Convert a float audio chunk into a WebRTC 16-bit AudioFrame."""
        data = (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
        return self._rtc.AudioFrame(data, SAMPLE_RATE, 1, self.STEP)

    def process(self, mic_16k: np.ndarray) -> np.ndarray:
        """Remove the agent's own voice (echo) from a chunk of mic audio and return the cleaned audio."""
        buf = np.concatenate([self._mic_rest, mic_16k])
        out = []
        n = buf.size // self.STEP * self.STEP
        for i in range(0, n, self.STEP):
            with self._lock:
                ref, self._ref = self._ref[: self.STEP], self._ref[self.STEP:]
            if ref.size < self.STEP:
                ref = np.pad(ref, (0, self.STEP - ref.size))
            self._apm.process_reverse_stream(self._frame(ref))
            self._apm.set_stream_delay_ms(self._delay_ms)
            frame = self._frame(buf[i:i + self.STEP])
            self._apm.process_stream(frame)
            out.append(np.frombuffer(bytes(frame.data), dtype=np.int16).astype(np.float32) / 32768)
        self._mic_rest = buf[n:]
        return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)


def make_echo_canceller() -> EchoCanceller | None:
    """Create an EchoCanceller, or return None if it isn't available on this system."""
    try:
        return EchoCanceller()
    except Exception as e:  # package missing or no build for this platform
        logger.warning("Echo cancellation unavailable ({}). Use headphones for barge-in.", e)
        return None


class Microphone:
    """Pushes 512-sample float32 frames at 16 kHz into a queue.

    If the device can't open at 16 kHz, it opens at its native rate and resamples.
    """

    def __init__(self, device: int | None = None, aec: EchoCanceller | None = None) -> None:
        """Remember the device; the stream itself is opened by `start`."""
        self.device = device
        self.aec = aec
        self.latency = 0.0
        self.frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=2000)
        self._pending = np.zeros(0, dtype=np.float32)
        self._stream: sd.InputStream | None = None
        self._rate = SAMPLE_RATE
        self.muted = threading.Event()  # set -> frames are dropped (agent speaking)

    def _callback(self, indata, _frames, _time, status) -> None:
        """Called by the sound card with new mic audio: resample, remove echo, cut into frames, queue them.

        Audio is dropped while the mic is muted.
        """
        if status:
            logger.debug("mic status: {}", status)
        if self.muted.is_set():
            return
        audio = indata[:, 0].astype(np.float32)
        if self._rate != SAMPLE_RATE:
            audio = _resample(audio, self._rate, SAMPLE_RATE)
        if self.aec is not None:
            audio = self.aec.process(audio)
        self._pending = np.concatenate([self._pending, audio])
        while self._pending.size >= FRAME:
            frame, self._pending = self._pending[:FRAME], self._pending[FRAME:]
            try:
                self.frames.put_nowait(frame)
            except queue.Full:
                pass

    def start(self) -> None:
        """Open the microphone at 16 kHz (or its own rate + resampling) and start recording."""
        try:
            self._rate = SAMPLE_RATE
            self._stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=FRAME,
                device=self.device, callback=self._callback,
            )
        except Exception as e:
            info = sd.query_devices(self.device, "input")
            self._rate = int(info["default_samplerate"])
            logger.warning("Mic can't do 16 kHz ({}); using {} Hz + resampling", e, self._rate)
            self._stream = sd.InputStream(
                samplerate=self._rate, channels=1, dtype="float32",
                device=self.device, callback=self._callback,
            )
        self._stream.start()
        self.latency = float(self._stream.latency)

    def stop(self) -> None:
        """Stop recording and close the microphone."""
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def clear(self) -> None:
        """Throw away any audio frames waiting in the queue."""
        self._pending = np.zeros(0, dtype=np.float32)
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                break

    def read(self, timeout: float = 0.1) -> np.ndarray | None:
        """Get the next audio frame, or None if none arrives within `timeout` seconds."""
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            return None


class Speaker:
    """Blocking, interruptible playback. Call `play` from a worker thread."""

    def __init__(self, device: int | None = None, aec: EchoCanceller | None = None) -> None:
        """Remember the output device and echo canceller."""
        self.device = device
        self.aec = aec
        self.latency = 0.0
        self._stop = threading.Event()

    def stop(self) -> None:
        """Ask the current playback to stop as soon as possible."""
        self._stop.set()

    def play(self, audio: np.ndarray, sample_rate: int) -> bool:
        """Returns False if playback was interrupted."""
        self._stop.clear()
        if audio.size == 0:
            return True
        audio = np.clip(audio.astype(np.float32), -1.0, 1.0)
        chunk = max(256, sample_rate // 20)  # 50 ms
        try:
            sd.check_output_settings(device=self.device, samplerate=sample_rate, channels=1, dtype="float32")
        except Exception:  # e.g. Bluetooth or virtual-cable devices with a fixed rate
            native = int(sd.query_devices(self.device, "output")["default_samplerate"])
            audio, sample_rate = _resample(audio, sample_rate, native), native
            chunk = max(256, sample_rate // 20)
        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32", device=self.device) as out:
            self.latency = float(out.latency)
            for i in range(0, audio.size, chunk):
                if self._stop.is_set():
                    if self.aec is not None:
                        self.aec.clear_reference()
                    return False
                piece = audio[i:i + chunk]
                if self.aec is not None:  # tell the echo canceller exactly what is being played
                    self.aec.push_reference(_resample(piece, sample_rate, SAMPLE_RATE))
                out.write(piece.reshape(-1, 1))
        return not self._stop.is_set()
