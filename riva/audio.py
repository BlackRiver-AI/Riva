"""Microphone capture through PipeWire, with adaptive voice-activity detection.

`pw-record` streams raw 16 kHz mono s16le PCM. Frames of 20 ms are scanned by
a small energy VAD whose noise floor adapts to the room, so no external audio
library is required. Detected utterances are passed as raw PCM to a callback.
"""

from __future__ import annotations

import array
import math
import subprocess
import threading
import time
from collections import deque
from typing import Callable

from .config import Config

SAMPLE_RATE = 16000
FRAME_SAMPLES = 320  # 20 ms
FRAME_BYTES = FRAME_SAMPLES * 2


def _median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def frame_rms(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / len(samples))


class VAD:
    """Energy voice detector returning complete utterances (raw s16le PCM).

    The thresholds sit close to the measured room noise floor so normal and
    soft speech at a distance is picked up. Short-window smoothing (5 frames =
    100 ms) rejects isolated clicks; a false trigger only costs a cheap ASR
    call, while a missed utterance would mean Riva ignores the user.
    """

    WINDOW = 5  # frames averaged for the energy envelope
    END_SILENCE = 32  # 0.64 s below the low threshold ends the utterance
    KEEP_TAIL = 8  # 0.16 s of silence kept at the end
    MIN_FRAMES = 12  # 0.24 s minimum utterance
    MIN_VOICED = 6
    MAX_FRAMES = 750  # 15 s hard limit

    def __init__(self) -> None:
        self.noise: float | None = None
        self._cal: deque[float] = deque(maxlen=20)
        self._energy: deque[float] = deque(maxlen=self.WINDOW)
        self._reset_speech()

    def _reset_speech(self) -> None:
        self.in_speech = False
        self.ring: deque[tuple[bytes, float]] = deque(maxlen=25)
        self.buf: list[bytes] = []
        self.buf_rms: list[float] = []
        self.above = 0
        self.silence = 0

    def reset(self) -> None:
        """Forget ongoing speech and calibration (after a pause)."""
        self.noise = None
        self._cal.clear()
        self._energy.clear()
        self._reset_speech()

    def _thresholds(self) -> tuple[float, float]:
        noise = self.noise if self.noise is not None else 400.0
        high = max(noise * 1.18, noise + 110.0, 400.0)
        low = max(noise * 1.05, noise + 30.0, 280.0)
        return high, low

    def feed(self, frame: bytes, rms: float) -> bytes | None:
        if self.noise is None:
            # Calibrate on the median of the first 0.4 s of frames.
            self._cal.append(rms)
            self.ring.clear()
            self._energy.append(rms * rms)
            if len(self._cal) >= 20:
                self.noise = max(60.0, _median(list(self._cal)))
            return None

        self._energy.append(rms * rms)
        smooth = math.sqrt(sum(self._energy) / len(self._energy))
        high, low = self._thresholds()

        if not self.in_speech:
            # Track slow drift of the room noise, but never adapt to speech
            # that is already above the detection threshold.
            if 30.0 < rms and smooth < self.noise * 1.10 - 8.0:
                self.noise = 0.995 * self.noise + 0.005 * rms
                high, low = self._thresholds()
            self.ring.append((frame, rms))
            if smooth > high:
                self.above += 1
            else:
                self.above = 0
            if self.above >= 2:
                self.in_speech = True
                self.buf = [f for f, _ in self.ring]
                self.buf_rms = [r for _, r in self.ring]
                self.silence = 0
            return None

        # In speech: collect frames until a clear pause.
        self.buf.append(frame)
        self.buf_rms.append(rms)
        if smooth > low:
            self.silence = 0
        else:
            self.silence += 1
        frames = len(self.buf)

        def finish(cut: int) -> bytes | None:
            seg_frames = self.buf[: max(0, frames - cut)]
            seg_rms = self.buf_rms[: len(seg_frames)]
            voiced = sum(1 for r in seg_rms if r > low)
            self._reset_speech()
            if len(seg_frames) >= self.MIN_FRAMES and voiced >= self.MIN_VOICED:
                return b"".join(seg_frames)
            return None

        if frames >= self.MAX_FRAMES:
            return finish(0)
        if self.silence >= self.END_SILENCE:
            return finish(max(0, self.silence - self.KEEP_TAIL))
        return None


def boost_pcm(pcm: bytes, target_rms: float = 3000.0, max_gain: float = 6.0) -> bytes:
    """Gently raise quiet speech before ASR; leave normal-level audio alone."""
    if not pcm:
        return pcm
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return pcm
    peak = max(max(samples), -min(samples))
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    if peak <= 0 or rms <= 0:
        return pcm
    if rms >= target_rms * 0.7:
        return pcm
    gain = min(max_gain, 30000.0 / peak, target_rms / rms)
    if gain <= 1.05:
        return pcm
    out = array.array("h", (max(-32768, min(32767, int(x * gain))) for x in samples))
    return out.tobytes()


class Microphone:
    """Background capture thread.

    muted when either the user paused listening (`paused`) or Riva is busy
    talking/thinking (`hold`). While muted the stream is still drained so the
    PipeWire buffer never goes stale.
    """

    def __init__(
        self,
        cfg: Config,
        on_segment: Callable[[bytes], None],
        on_error: Callable[[str], None] | None = None,
    ):
        self.cfg = cfg
        self.on_segment = on_segment
        self.on_error = on_error
        self.vad = VAD()
        self._lock = threading.RLock()
        self._paused = False  # user turned the microphone off
        self._hold = False  # Riva is processing or speaking
        self._stopped = False
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._was_muted = True
        self._skip = 0
        self._last_error = ""

    # -- controls ----------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="riva-mic", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.5)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def hold(self, on: bool) -> None:
        """Internal mute while Riva thinks/speaks (does not change user setting)."""
        with self._lock:
            self._hold = bool(on)

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._paused or self._hold or self._stopped

    # -- capture loop ------------------------------------------------------
    def _command(self) -> list[str]:
        cmd = [
            "pw-record",
            "--raw",
            "--rate",
            str(SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
        ]
        if self.cfg.audio_source:
            cmd += ["--target", self.cfg.audio_source]
        cmd.append("-")
        return cmd

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen(
            self._command(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

    def _report(self, message: str) -> None:
        if message != self._last_error:
            self._last_error = message
            if self.on_error is not None:
                try:
                    self.on_error(message)
                except Exception:
                    pass

    def _run(self) -> None:
        backoff = 0.4
        while True:
            with self._lock:
                if self._stopped:
                    return
            try:
                proc = self._spawn()
            except FileNotFoundError:
                self._report("pw-record is not installed; voice input is unavailable")
                return
            except Exception as exc:
                self._report(f"microphone could not start: {exc}")
                time.sleep(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
                continue
            with self._lock:
                self._proc = proc
            backoff = 0.4
            self.vad.reset()
            self._was_muted = True
            try:
                stdout = proc.stdout
                assert stdout is not None
                while True:
                    chunk = stdout.read(FRAME_BYTES)
                    if not chunk:
                        break
                    if len(chunk) < FRAME_BYTES:
                        continue
                    with self._lock:
                        muted = self._paused or self._hold or self._stopped
                    if muted:
                        if not self._was_muted:
                            self.vad._reset_speech()
                        self._was_muted = True
                        continue
                    if self._was_muted:
                        # Fresh start after a pause: drop leftover echo audio,
                        # but keep the learned noise floor so a user who starts
                        # speaking right away is not mistaken for room noise.
                        self._was_muted = False
                        self.vad._reset_speech()
                        self.vad._energy.clear()
                        if self.vad.noise is None:
                            self.vad._cal.clear()
                        self._skip = 12
                    if self._skip > 0:
                        self._skip -= 1
                        continue
                    rms = frame_rms(chunk)
                    segment = self.vad.feed(chunk, rms)
                    if segment:
                        try:
                            self.on_segment(segment)
                        except Exception:
                            pass
            except Exception as exc:
                self._report(f"microphone read failed: {exc}")
            finally:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                try:
                    err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                except Exception:
                    err = ""
                try:
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            with self._lock:
                if self._stopped:
                    return
            if err:
                self._report(f"microphone stopped: {err[:200]}")
            else:
                self._report("microphone stream ended; retrying")
            time.sleep(0.8)


if __name__ == "__main__":  # tiny self-check
    # VAD: silence -> voiced tone -> silence should yield one segment.
    import io

    def tone(seconds: float, freq: float = 300.0, amp: float = 6000.0) -> bytes:
        out = array.array("h")
        for i in range(int(seconds * SAMPLE_RATE)):
            out.append(int(amp * math.sin(2 * math.pi * freq * i / SAMPLE_RATE)))
        return out.tobytes()

    def quiet(seconds: float, amp: float = 380.0) -> bytes:
        out = array.array("h")
        for i in range(int(seconds * SAMPLE_RATE)):
            out.append(int(amp * math.sin(2 * math.pi * 60 * i / SAMPLE_RATE)))
        return out.tobytes()

    vad = VAD()
    audio = quiet(0.5) + tone(0.8) + quiet(1.0) + tone(0.1) + quiet(0.6)
    segments = []
    for off in range(0, len(audio) - FRAME_BYTES + 1, FRAME_BYTES):
        frame = audio[off : off + FRAME_BYTES]
        seg = vad.feed(frame, frame_rms(frame))
        if seg:
            segments.append(seg)
    print("noise floor", round(vad.noise or 0), "segments", len(segments), "lengths", [len(s) / 2 / SAMPLE_RATE for s in segments])
    assert len(segments) == 1, len(segments)
    dur = len(segments[0]) / 2 / SAMPLE_RATE
    assert 0.9 < dur < 1.6, dur
    print("vad ok")
