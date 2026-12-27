"""Speech recognition through BlackRiver's NPU worker (/v1/audio/transcriptions)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import uuid
import wave

from .config import Config


class ASRError(RuntimeError):
    pass


def pcm_to_wav(pcm: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def transcribe(cfg: Config, wav_bytes: bytes, *, timeout: float = 180.0) -> str:
    """Send a WAV clip to the NPU ASR and return the recognised text."""
    boundary = "----riva" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in (("model", cfg.asr_model), ("response_format", "json")):
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="utterance.wav"\r\nContent-Type: audio/wav\r\n\r\n'
        ).encode()
        + wav_bytes
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    req = urllib.request.Request(
        cfg.npu + "/audio/transcriptions",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", {}).get("message", detail)
        except Exception:
            pass
        raise ASRError(f"NPU ASR error {exc.code}: {str(detail)[:300]}") from None
    except urllib.error.URLError as exc:
        raise ASRError(f"NPU ASR unreachable: {exc.reason}") from None
    except Exception as exc:
        raise ASRError(f"NPU ASR failed: {exc}") from exc
    text = payload.get("text") if isinstance(payload, dict) else ""
    return str(text or "").strip()
