"""Configuration for Riva, loaded from the environment with sane defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


DEFAULT_NPU_TTS_STYLE = (
    "Speak like a warm, close friend in a quiet room: natural, unhurried and "
    "conversational, with a soft smile in your voice."
)


@dataclass(frozen=True)
class Config:
    # BlackRiver Launcher services (OpenAI-compatible bases).
    gateway: str = "http://127.0.0.1:8740/v1"
    npu: str = "http://127.0.0.1:8742/v1"
    mcp: str = "http://127.0.0.1:8743/mcp"

    # Chat model routed by the gateway (abliterated Qwen4 MoE on the host GPU).
    model: str = "halogen-qwen4-35b-a3b-ht4-abliterated-fp8g"
    asr_model: str = "qwen3-asr-1.7b"
    name: str = "Riva"
    temperature: float = 0.7
    max_tokens: int = 420
    history_limit: int = 24

    # Speech synthesis. "kokoro" runs locally (fast, af_heart by default);
    # "npu" uses BlackRiver's Qwen3-TTS worker (slower because the NPU worker
    # swaps models with ASR on every turn).
    tts_engine: str = "kokoro"
    voice: str = ""
    voice_fr: str = ""
    npu_tts_model: str = "qwen3-tts-1.7b-customvoice"
    npu_tts_voice: str = "serena"
    npu_tts_style: str = DEFAULT_NPU_TTS_STYLE
    tts_speed: float = 1.0
    tts_volume: float = 1.0

    # Microphone / turn taking.
    audio_source: str = ""
    followup_seconds: float = 10.0

    # Paths.
    root: Path = field(default=ROOT)
    data_dir: Path = field(default_factory=lambda: Path.home() / ".local/share/riva")
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local/state/riva")
    runtime_dir: Path = field(default_factory=lambda: Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")))
    kokoro_model: Path = field(default_factory=lambda: ROOT / "models/kokoro/kokoro-v1.0.onnx")
    kokoro_voices: Path = field(default_factory=lambda: ROOT / "models/kokoro/voices-v1.0.bin")

    @classmethod
    def from_env(cls) -> "Config":
        home = Path.home()
        data_home = Path(_env("XDG_DATA_HOME", str(home / ".local/share")))
        state_home = Path(_env("XDG_STATE_HOME", str(home / ".local/state")))
        runtime = Path(_env("RIVA_RUNTIME_DIR", _env("XDG_RUNTIME_DIR", "/tmp")))
        root = Path(__file__).resolve().parent.parent
        kokoro_dir = Path(_env("RIVA_KOKORO_DIR", str(root / "models/kokoro")))
        return cls(
            gateway=_env("RIVA_GATEWAY", cls.gateway).rstrip("/"),
            npu=_env("RIVA_NPU", cls.npu).rstrip("/"),
            mcp=_env("RIVA_MCP", cls.mcp),
            model=_env("RIVA_MODEL", cls.model),
            asr_model=_env("RIVA_ASR", cls.asr_model),
            name=_env("RIVA_NAME", cls.name),
            temperature=_env_float("RIVA_TEMPERATURE", cls.temperature),
            max_tokens=_env_int("RIVA_MAX_TOKENS", cls.max_tokens),
            history_limit=_env_int("RIVA_HISTORY", cls.history_limit),
            tts_engine=_env("RIVA_TTS_ENGINE", cls.tts_engine).lower(),
            voice=_env("RIVA_VOICE", ""),
            voice_fr=_env("RIVA_VOICE_FR", ""),
            npu_tts_model=_env("RIVA_NPU_TTS_MODEL", cls.npu_tts_model),
            npu_tts_voice=_env("RIVA_NPU_VOICE", cls.npu_tts_voice),
            npu_tts_style=_env("RIVA_NPU_TTS_STYLE", cls.npu_tts_style),
            tts_speed=_env_float("RIVA_TTS_SPEED", cls.tts_speed),
            tts_volume=_env_float("RIVA_TTS_VOLUME", cls.tts_volume),
            audio_source=_env("RIVA_SOURCE", ""),
            followup_seconds=_env_float("RIVA_FOLLOWUP", cls.followup_seconds),
            root=root,
            data_dir=Path(_env("RIVA_DATA_DIR", str(data_home / "riva"))),
            state_dir=Path(_env("RIVA_STATE_DIR", str(state_home / "riva"))),
            runtime_dir=runtime,
            kokoro_model=Path(_env("RIVA_KOKORO_MODEL", str(kokoro_dir / "kokoro-v1.0.onnx"))),
            kokoro_voices=Path(_env("RIVA_KOKORO_VOICES", str(kokoro_dir / "voices-v1.0.bin"))),
        )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    @property
    def socket_path(self) -> Path:
        return self.runtime_dir / "riva.sock"

    @property
    def memory_path(self) -> Path:
        return self.data_dir / "memory.json"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "daemon.lock"

    @property
    def log_path(self) -> Path:
        return self.state_dir / "riva.log"

    @property
    def logo_path(self) -> Path:
        return self.root / "assets" / "riva-logo.png"

    @property
    def preferred_voice(self) -> str:
        if self.voice:
            return self.voice
        return "serena" if self.tts_engine == "npu" else "af_heart"

    @property
    def preferred_voice_fr(self) -> str:
        if self.voice_fr:
            return self.voice_fr
        return "ff_siwis"
