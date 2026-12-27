"""Minimal OpenAI-compatible client for BlackRiver's gateway (stdlib only).

Streaming chat completions are read as server-sent events. The gateway takes
care of loading the model on first use, GPU leases and idle unloading.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Iterator


class GatewayError(RuntimeError):
    def __init__(self, status: int, body: str):
        detail = body
        try:
            parsed = json.loads(body)
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                detail = err.get("message") or body
        except Exception:
            pass
        super().__init__(f"gateway error {status}: {detail[:400]}")
        self.status = status
        self.body = body


class Gateway:
    def __init__(self, base: str, timeout: float = 600.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _open(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        accept: str = "application/json",
        timeout: float | None = None,
    ):
        data = None
        headers = {"Accept": accept}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            raise GatewayError(exc.code, exc.read().decode("utf-8", "replace")) from None
        except urllib.error.URLError as exc:
            raise GatewayError(0, f"cannot reach {self.base}: {exc.reason}") from None

    def models(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        with self._open("GET", "/models", timeout=timeout) as resp:
            return json.load(resp).get("data", [])

    def is_loaded(self, model: str, timeout: float = 2.0) -> bool | None:
        """True/False if the gateway answers, None if it cannot be reached."""
        try:
            for item in self.models(timeout=timeout):
                if item.get("id") == model:
                    return bool(item.get("loaded"))
            return False
        except Exception:
            return None

    def stream_chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        stop: list[str] | None = None,
        reasoning_effort: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield deltas: 'text', 'reasoning', 'tool_calls' (raw list), 'finish_reason'."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stop:
            payload["stop"] = stop
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if extra:
            payload.update(extra)

        with self._open(
            "POST", "/chat/completions", payload, accept="text/event-stream"
        ) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                out: dict[str, Any] = {}
                if delta.get("content"):
                    out["text"] = delta["content"]
                if delta.get("reasoning_content"):
                    out["reasoning"] = delta["reasoning_content"]
                if delta.get("tool_calls"):
                    out["tool_calls"] = delta["tool_calls"]
                if choice.get("finish_reason"):
                    out["finish_reason"] = choice["finish_reason"]
                if out:
                    yield out

    def chat(self, model: str, messages: list[dict[str, Any]], **kw) -> str:
        return "".join(d.get("text", "") for d in self.stream_chat(model, messages, **kw))
