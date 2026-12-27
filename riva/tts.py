"""Speech synthesis: voice selection, sentence streaming and playback.

The default engine is Kokoro-82M (ONNX) running locally in-process: it is fast
enough to keep up with a conversation and needs no NPU swap. BlackRiver's
Qwen3-TTS NPU endpoint remains available with RIVA_TTS_ENGINE=npu.
"""

from __future__ import annotations

import array
import io
import json
import math
import queue
import re
import subprocess
import threading
import urllib.error
import urllib.request
import wave
from typing import Any, Callable

from .config import Config


class TTSError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Language guess (English / French) for voice + phonemizer selection
# ---------------------------------------------------------------------------

_ACCENTS = re.compile(r"[àâäçéèêëîïôöùûüÿœæ]", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-zà-öø-ÿ']+", re.IGNORECASE)

_FR_WORDS = {
    "je", "tu", "il", "elle", "on", "nous", "vous", "ils", "elles", "me", "te",
    "se", "ce", "cette", "ces", "mon", "ma", "mes", "ton", "ta", "tes", "son",
    "sa", "ses", "le", "la", "les", "un", "une", "des", "du", "au", "aux", "et",
    "ou", "donc", "or", "ni", "car", "ne", "pas", "plus", "que", "qui", "quoi",
    "dans", "pour", "avec", "sur", "sous", "entre", "comme", "mais", "est",
    "suis", "es", "sommes", "etes", "sont", "etait", "etais", "sera", "serai",
    "ai", "as", "avons", "avez", "ont", "avait", "tres", "bien", "tout", "tous",
    "toute", "toutes", "chose", "choses", "tete", "salut", "bonjour", "bonsoir",
    "merci", "oui", "non", "va", "vais", "vas", "allons", "allez", "vont",
    "peux", "peut", "pouvons", "pouvez", "veux", "veut", "voulons", "voulez",
    "fais", "fait", "faire", "comment", "pourquoi", "quand", "aujourd", "hui",
    "demain", "hier", "matin", "soir", "nuit", "jour", "semaine", "content",
    "contente", "heureux", "heureuse", "alors", "encore", "deja", "jamais",
    "rien", "personne", "toujours", "ici", "voila", "parle", "parler", "dis",
    "dire", "besoin", "envie", "quelque", "aussi", "tres", "super", "minute",
    "heure", "heures", "temps", "vie", "monde", "merci", "pardon", "desole",
    "desolee", "accord", "entendu", "compris", "ouvre", "ouvrir", "ferme",
    "fermer", "mets", "mettre", "mets", "calcule", "volume", "musique", "minuteur",
}
_EN_WORDS = {
    "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "am", "be",
    "been", "being", "have", "has", "had", "do", "does", "did", "i", "you", "he",
    "she", "it", "we", "they", "me", "him", "her", "us", "them", "my", "your",
    "his", "its", "our", "their", "this", "that", "these", "those", "of", "in",
    "on", "at", "to", "for", "with", "from", "by", "about", "as", "not", "no",
    "yes", "hello", "hey", "hi", "thanks", "thank", "just", "before", "after",
    "what", "when", "where", "who", "how", "why", "there", "here", "all", "right",
    "morning", "evening", "night", "today", "tomorrow", "yesterday", "early",
    "late", "okay", "ok", "done", "sure", "well", "good", "great", "love",
    "sorry", "please", "can", "could", "would", "will", "should", "up", "down",
    "out", "off", "over", "under", "into", "open", "close", "set", "turn",
    "timer", "remember", "forget", "volume", "wallpaper", "folder", "minutes",
    "minute", "seconds", "second", "hours", "hour", "time", "today", "isn",
    "everything", "something", "anything", "nothing", "keeping", "awake",
}


def detect_language(text: str) -> str:
    """Return 'fr' or 'en' for a sentence (cheap, dependency-free heuristic)."""
    if _ACCENTS.search(text):
        return "fr"
    words = _WORD_RE.findall(text.lower())
    fr = sum(1 for w in words if w.strip("'") in _FR_WORDS)
    en = sum(1 for w in words if w.strip("'") in _EN_WORDS)
    return "fr" if fr > en else "en"


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

class KokoroEngine:
    name = "kokoro"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._kokoro = None
        self._voices: set[str] = set()

    def _load(self):
        if self._kokoro is not None:
            return self._kokoro
        if not self.cfg.kokoro_model.is_file() or not self.cfg.kokoro_voices.is_file():
            raise TTSError(
                "Kokoro model files are missing; expected "
                f"{self.cfg.kokoro_model} and {self.cfg.kokoro_voices}"
            )
        try:
            from kokoro_onnx import Kokoro
        except Exception as exc:
            raise TTSError(f"kokoro-onnx is not installed ({exc})") from exc
        self._kokoro = Kokoro(str(self.cfg.kokoro_model), str(self.cfg.kokoro_voices))
        try:
            self._voices = set(self._kokoro.get_voices())
        except Exception:
            self._voices = set()
        return self._kokoro

    def voice_for(self, lang: str) -> str:
        if lang == "fr":
            return self.cfg.voice_fr or "ff_siwis"
        return self.cfg.preferred_voice

    def lang_tag(self, lang: str, voice: str) -> str:
        if lang == "fr":
            return "fr-fr"
        if voice.startswith(("bf_", "bm_")):
            return "en-gb"
        return "en-us"

    def synthesize(self, text: str) -> tuple[bytes, int]:
        import numpy as np

        kokoro = self._load()
        lang = detect_language(text)
        voice = self.voice_for(lang)
        if self._voices and voice not in self._voices:
            raise TTSError(f"unknown Kokoro voice: {voice}")
        samples, sr = kokoro.create(
            text,
            voice=voice,
            speed=float(self.cfg.tts_speed),
            lang=self.lang_tag(lang, voice),
        )
        pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
        return pcm.tobytes(), int(sr)


class NpuTTSEngine:
    name = "npu"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def synthesize(self, text: str) -> tuple[bytes, int]:
        voice = self.cfg.voice or self.cfg.npu_tts_voice
        payload = {
            "model": self.cfg.npu_tts_model,
            "input": text,
            "voice": voice,
            "language": "auto",
            "response_format": "wav",
            "instructions": self.cfg.npu_tts_style,
        }
        req = urllib.request.Request(
            self.cfg.npu + "/audio/speech",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "audio/wav"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = resp.read()
        except urllib.error.HTTPError as exc:
            raise TTSError(f"NPU speech error {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}") from None
        except urllib.error.URLError as exc:
            raise TTSError(f"NPU speech unreachable: {exc.reason}") from None
        try:
            with wave.open(io.BytesIO(data), "rb") as wav:
                if wav.getsampwidth() != 2:
                    raise TTSError("NPU speech returned non-16-bit audio")
                frames = wav.readframes(wav.getnframes())
                channels = wav.getnchannels()
                sr = wav.getframerate()
                if channels > 1:
                    import numpy as np
                    arr = np.frombuffer(frames, dtype="<i2").reshape(-1, channels)
                    frames = arr[:, 0].astype("<i2").tobytes()
                return frames, sr
        except TTSError:
            raise
        except Exception as exc:
            raise TTSError(f"NPU speech returned unreadable audio: {exc}") from exc


def make_engine(cfg: Config):
    engine = (cfg.tts_engine or "kokoro").lower()
    if engine == "npu":
        return NpuTTSEngine(cfg)
    if engine in ("kokoro", "kokoro-onnx"):
        return KokoroEngine(cfg)
    raise TTSError(f"unknown speech engine: {cfg.tts_engine}")


# ---------------------------------------------------------------------------
# Sentence streaming
# ---------------------------------------------------------------------------

_TERMINATORS = ".!?…"
_CLOSERS = "\"'”’)]»"
_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "no"}


def clean_for_speech(text: str) -> str:
    """Strip formatting that should not be read out loud."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", text)
    text = re.sub(r"https?://\S+", "a link", text)
    text = text.replace("&", " and ")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"^\s{0,3}(?:#{1,6}|[-*+•]|\d+[.)])\s+", "", text, flags=re.M)
    text = text.replace("*", "").replace("_", " ").replace("#", "").replace("|", " ")
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _has_speech(text: str) -> bool:
    return bool(re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]", text))


class SentenceStream:
    """Split streamed model text into speakable sentences."""

    def __init__(self, max_len: int = 240):
        self.buf = ""
        self.max_len = max_len

    def _find_boundary(self, *, flush: bool) -> int | None:
        buf = self.buf
        n = len(buf)
        for i, ch in enumerate(buf):
            if ch == "\n":
                if buf[:i].strip():
                    return i + 1
                continue
            if ch in _TERMINATORS:
                j = i + 1
                while j < n and buf[j] in _CLOSERS:
                    j += 1
                if j == n and not flush:
                    # Need one more character to know whether this ends a sentence.
                    # A period at the very end of a delta is usually the end, but
                    # the next delta decides; flush handles the true ending.
                    continue
                if j == n and flush:
                    return j
                if j < n and (buf[j].isspace() or buf[j] in _CLOSERS):
                    if ch == ".":
                        word = re.search(r"([A-Za-z.]+)$", buf[:i])
                        if word and word.group(1).lower().strip(".") in _ABBREVIATIONS:
                            continue
                    return j
        return None

    def feed(self, delta: str, *, flush: bool = False) -> list[str]:
        self.buf += delta
        pieces: list[str] = []
        while True:
            cut = self._find_boundary(flush=flush)
            if cut is None:
                if len(self.buf) > self.max_len:
                    window = self.buf[: self.max_len]
                    soft = max(window.rfind(","), window.rfind(";"), window.rfind(":"), window.rfind(" "))
                    cut = soft + 1 if soft > 40 else self.max_len
                else:
                    break
            raw = self.buf[:cut]
            self.buf = self.buf[cut:].lstrip()
            clean = clean_for_speech(raw)
            if clean and _has_speech(clean):
                pieces.append(clean)
        if flush:
            raw = self.buf
            self.buf = ""
            clean = clean_for_speech(raw)
            if clean and _has_speech(clean):
                pieces.append(clean)
        return pieces


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def make_chime_pcm(sample_rate: int = 24000) -> bytes:
    """A soft two-note rising chime (E5 -> B5) as raw s16le mono."""
    out = array.array("h")
    for freq, dur, gain in ((659.25, 0.14, 0.20), (987.77, 0.30, 0.22)):
        n = int(sample_rate * dur)
        att = max(1, int(sample_rate * 0.012))
        for i in range(n):
            t = i / sample_rate
            env = min(1.0, i / att) * math.exp(-5.5 * t / dur)
            val = gain * env * (math.sin(2 * math.pi * freq * t) + 0.15 * math.sin(4 * math.pi * freq * t))
            out.append(int(max(-1.0, min(1.0, val)) * 32767))
        # tiny gap between notes
        out.extend([0] * int(sample_rate * 0.035))
    return out.tobytes()


class Speaker:
    """Two-stage speech pipeline: synthesize sentences ahead, play in order.

    Every utterance is a "turn": begin_turn() -> say()/pcm() -> end_turn().
    The end marker reaches the player only after all audio was played, so
    wait(turn_id) blocks exactly until the last sample has finished.
    """

    def __init__(
        self,
        cfg: Config,
        engine=None,
        on_play_start: Callable[[int, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ):
        self.cfg = cfg
        self.engine = engine or make_engine(cfg)
        self.on_play_start = on_play_start
        self.on_error = on_error
        self._synth_q: queue.Queue = queue.Queue()
        self._play_q: queue.Queue = queue.Queue()
        self._lock = threading.RLock()
        self._gen = 0
        self._next_turn = 0
        self._events: dict[int, threading.Event] = {}
        self._turn_gen: dict[int, int] = {}
        self._labels: dict[int, str] = {}
        self._proc: subprocess.Popen | None = None
        self._stopped = False
        self._threads: list[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        for name, target in (("riva-tts-synth", self._synth_loop), ("riva-tts-play", self._play_loop)):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self.interrupt()
        self._synth_q.put(None)
        self._play_q.put(None)
        for t in self._threads:
            t.join(timeout=2)

    # -- turn API ----------------------------------------------------------
    def begin_turn(self, label: str = "speech") -> int:
        with self._lock:
            self._next_turn += 1
            tid = self._next_turn
            self._events[tid] = threading.Event()
            self._turn_gen[tid] = self._gen
            self._labels[tid] = label
            return tid

    def say(self, tid: int, text: str) -> None:
        with self._lock:
            gen = self._turn_gen.get(tid)
        if gen is not None:
            self._synth_q.put(("say", gen, tid, text))

    def pcm(self, tid: int, data: bytes, sample_rate: int = 24000) -> None:
        with self._lock:
            gen = self._turn_gen.get(tid)
        if gen is not None and data:
            self._synth_q.put(("pcm", gen, tid, data, sample_rate))

    def end_turn(self, tid: int) -> threading.Event | None:
        with self._lock:
            gen = self._turn_gen.get(tid)
            ev = self._events.get(tid)
        if gen is None:
            return ev
        self._synth_q.put(("end", gen, tid))
        return ev

    def wait(self, tid: int, timeout: float | None = None) -> bool:
        with self._lock:
            ev = self._events.get(tid)
        if ev is None:
            return True
        return ev.wait(timeout)

    def interrupt(self) -> None:
        with self._lock:
            self._gen += 1
            events = list(self._events.values())
            self._events.clear()
            self._turn_gen.clear()
            self._labels.clear()
            proc = self._proc
            self._proc = None
        for ev in events:
            ev.set()
        self._drain(self._synth_q)
        self._drain(self._play_q)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    @staticmethod
    def _drain(q: queue.Queue) -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    # -- workers -----------------------------------------------------------
    def _error(self, message: str) -> None:
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                pass

    def _current(self, gen: int) -> bool:
        with self._lock:
            return gen == self._gen and not self._stopped

    def _synth_loop(self) -> None:
        while True:
            item = self._synth_q.get()
            if item is None:
                return
            kind, gen, tid = item[0], item[1], item[2]
            if not self._current(gen):
                continue
            if kind == "say":
                text = item[3]
                try:
                    data, sr = self.engine.synthesize(text)
                except Exception as exc:
                    self._error(f"speech synthesis failed: {exc}")
                    continue
                if self._current(gen) and data:
                    self._play_q.put(("audio", gen, tid, data, sr))
            elif kind == "pcm":
                if self._current(gen):
                    self._play_q.put(("audio", gen, tid, item[3], item[4]))
            elif kind == "end":
                if self._current(gen):
                    self._play_q.put(("end", gen, tid))

    def _play_loop(self) -> None:
        while True:
            item = self._play_q.get()
            if item is None:
                return
            kind, gen, tid = item[0], item[1], item[2]
            if not self._current(gen):
                continue
            if kind == "end":
                with self._lock:
                    ev = self._events.pop(tid, None)
                    self._turn_gen.pop(tid, None)
                    self._labels.pop(tid, None)
                if ev is not None:
                    ev.set()
                continue
            data, sr = item[3], item[4]
            with self._lock:
                label = self._labels.get(tid, "speech")
            if self.on_play_start is not None:
                try:
                    self.on_play_start(tid, label)
                except Exception:
                    pass
            self._play_pcm(gen, data, sr)

    def _play_pcm(self, gen: int, data: bytes, sr: int) -> None:
        if not data or not self._current(gen):
            return
        cmd = [
            "pw-play", "--raw", "--rate", str(sr), "--channels", "1",
            "--format", "s16", "--latency", "40ms",
        ]
        if abs(self.cfg.tts_volume - 1.0) > 1e-6:
            cmd += ["--volume", f"{self.cfg.tts_volume:.3f}"]
        cmd.append("-")
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, bufsize=0,
            )
        except FileNotFoundError:
            self._error("pw-play is not installed; cannot play speech")
            return
        except Exception as exc:
            self._error(f"playback failed: {exc}")
            return
        with self._lock:
            if gen != self._gen or self._stopped:
                try:
                    proc.terminate()
                except Exception:
                    pass
                return
            self._proc = proc
        try:
            view = memoryview(data)
            step = 8192
            for off in range(0, len(view), step):
                if not self._current(gen):
                    break
                proc.stdin.write(view[off:off + step])
            if self._current(gen):
                proc.stdin.close()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
