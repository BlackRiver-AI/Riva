"""The conversational agent: history, streaming speech and tool calls."""

from __future__ import annotations

import json
import re
import sys
import threading
import traceback
from collections import deque
from typing import Any, Callable

from . import clock
from .client import Gateway
from .config import Config
from .persona import Persona
from .tools import Toolbox
from .tts import SentenceStream, Speaker

Emit = Callable[..., None]


# Some local models occasionally print tool calls into the answer text instead
# of returning native `tool_calls`. These helpers keep that markup out of the
# spoken reply and turn it back into real tool calls.
_RAW_TOOL_STARTS = ("<tool_call>", "<|tool_call|>", "<function=")
_RAW_TOOL_ENDS = {
    "<tool_call>": "</tool_call>",
    "<|tool_call|>": "<|/tool_call|>",
    "<function=": "</function>",
}
_RAW_TOOL_CALL_RE = re.compile(
    r"<tool_call\b[^>]*>(.*?)</tool_call\s*>", re.DOTALL | re.IGNORECASE
)
_RAW_PIPE_CALL_RE = re.compile(
    r"<\|tool_call\|>(.*?)<\|/tool_call\|>", re.DOTALL | re.IGNORECASE
)
_RAW_FUNCTION_RE = re.compile(
    r"<function\s*=\s*([A-Za-z_][\w.-]*)\s*>(.*?)</function\s*>",
    re.DOTALL | re.IGNORECASE,
)
_RAW_PARAM_RE = re.compile(
    r"<parameter\s*=\s*([A-Za-z_][\w.-]*)\s*>(.*?)</parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
_RAW_PARAM_ATTR_RE = re.compile(
    r"<parameter\s+name\s*=\s*[\"']([A-Za-z_][\w.-]*)[\"']\s*>(.*?)</parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)


class _RawToolFilter:
    """Strip raw tool-call blocks from streamed text and collect them."""

    def __init__(self) -> None:
        self.pending = ""
        self.blocks: list[str] = []
        self._in_block = False
        self._block = ""
        self._end = ""

    def _hold_back(self) -> int:
        keep = 0
        low = self.pending.lower()
        for start in _RAW_TOOL_STARTS:
            low_start = start.lower()
            for size in range(min(len(low), len(low_start) - 1), 0, -1):
                if low.endswith(low_start[:size]):
                    keep = max(keep, size)
                    break
        return keep

    def feed(self, chunk: str) -> str:
        self.pending += chunk or ""
        out: list[str] = []
        while self.pending:
            if self._in_block:
                idx = self.pending.lower().find(self._end)
                if idx < 0:
                    hold = 0
                    low = self.pending.lower()
                    for size in range(min(len(low), len(self._end) - 1), 0, -1):
                        if low.endswith(self._end[:size]):
                            hold = size
                            break
                    cut = len(self.pending) - hold
                    if cut > 0:
                        self._block += self.pending[:cut]
                        self.pending = self.pending[cut:]
                    break
                self._block += self.pending[: idx + len(self._end)]
                self.pending = self.pending[idx + len(self._end) :]
                self.blocks.append(self._block)
                self._block = ""
                self._end = ""
                self._in_block = False
                continue

            low = self.pending.lower()
            best_idx, best_start = -1, ""
            for start in _RAW_TOOL_STARTS:
                idx = low.find(start.lower())
                if idx >= 0 and (best_idx < 0 or idx < best_idx):
                    best_idx, best_start = idx, start
            if best_idx >= 0:
                out.append(self.pending[:best_idx])
                length = len(best_start)
                self._block = self.pending[best_idx : best_idx + length]
                self.pending = self.pending[best_idx + length :]
                self._end = _RAW_TOOL_ENDS[best_start]
                self._in_block = True
                continue

            hold = self._hold_back()
            if hold:
                out.append(self.pending[:-hold])
                self.pending = self.pending[-hold:]
            else:
                out.append(self.pending)
                self.pending = ""
            break
        return "".join(out)

    def finish(self) -> str:
        if self._in_block:
            remainder = self._block + self.pending
            if remainder.strip():
                self.blocks.append(remainder)
            self._block = ""
            self.pending = ""
            self._end = ""
            self._in_block = False
            return ""
        tail = self.pending
        self.pending = ""
        return tail


def _coerce_param(raw: str) -> Any:
    text = raw.strip()
    if text in ("true", "false", "null"):
        try:
            return json.loads(text)
        except Exception:
            return text
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except Exception:
            return text
    if re.fullmatch(r"-?\d+\.\d+", text):
        try:
            return float(text)
        except Exception:
            return text
    if text[:1] in "{[":
        try:
            return json.loads(text)
        except Exception:
            pass
    return text


def _parse_function_call(name: str, body: str) -> dict[str, str] | None:
    params: dict[str, Any] = {}
    for match in _RAW_PARAM_RE.finditer(body or ""):
        params[match.group(1)] = _coerce_param(match.group(2))
    for match in _RAW_PARAM_ATTR_RE.finditer(body or ""):
        key = match.group(1)
        if key not in params:
            params[key] = _coerce_param(match.group(2))
    if not params and (body or "").strip():
        trimmed = body.strip()
        if trimmed[:1] in "{[":
            try:
                loaded = json.loads(trimmed)
                if isinstance(loaded, dict):
                    params = loaded
            except Exception:
                pass
    if not name:
        return None
    return {
        "id": "",
        "name": name,
        "arguments": json.dumps(params, ensure_ascii=False),
    }


def _tool_from_json(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name") or item.get("tool") or ""
    args = item.get("arguments")
    if args is None:
        args = item.get("parameters")
    if args is None:
        args = item.get("input")
    fn = item.get("function")
    if isinstance(fn, dict):
        name = name or fn.get("name") or ""
        if args is None and fn.get("arguments") is not None:
            args = fn.get("arguments")
    if not name:
        return None
    if args is None:
        raw_args = "{}"
    elif isinstance(args, str):
        raw_args = args
    else:
        raw_args = json.dumps(args, ensure_ascii=False)
    return {"id": str(item.get("id") or ""), "name": str(name), "arguments": raw_args}


def _parse_raw_tool_calls(blocks: list[str]) -> list[dict[str, str]]:
    """Parse tool-call markup found in model text into native-shaped calls."""
    calls: list[dict[str, str]] = []
    decoder = json.JSONDecoder()

    def parse_json_blob(text: str) -> None:
        pos = 0
        while pos < len(text):
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos >= len(text) or text[pos] not in "{[":
                break
            try:
                obj, end = decoder.raw_decode(text, pos)
            except Exception:
                break
            pos = end
            if isinstance(obj, list):
                for item in obj:
                    call = _tool_from_json(item)
                    if call:
                        calls.append(call)
            else:
                call = _tool_from_json(obj)
                if call:
                    calls.append(call)

    for raw in blocks:
        block = (raw or "").strip()
        if not block:
            continue
        inner = None
        match = _RAW_TOOL_CALL_RE.search(block)
        if match:
            inner = match.group(1).strip()
        else:
            match = _RAW_PIPE_CALL_RE.search(block)
            if match:
                inner = match.group(1).strip()
        if inner:
            before = len(calls)
            if inner[:1] in "{[":
                parse_json_blob(inner)
            if len(calls) == before:
                for fn in _RAW_FUNCTION_RE.finditer(inner):
                    call = _parse_function_call(fn.group(1), fn.group(2))
                    if call:
                        calls.append(call)
            continue
        if block[:1] == "{" or block[:1] == "[":
            parse_json_blob(block)
            continue
        for fn in _RAW_FUNCTION_RE.finditer(block):
            call = _parse_function_call(fn.group(1), fn.group(2))
            if call:
                calls.append(call)
    return calls


class Agent:
    def __init__(
        self,
        cfg: Config,
        gateway: Gateway,
        toolbox: Toolbox,
        speaker: Speaker,
        emit: Emit | None = None,
    ):
        self.cfg = cfg
        self.gateway = gateway
        self.toolbox = toolbox
        self.speaker = speaker
        self.persona = Persona(name=cfg.name)
        self._emit_cb = emit
        max_turns = max(3, cfg.history_limit // 2)
        self.turns: deque[list[dict[str, Any]]] = deque(maxlen=max_turns)
        self._cancel = threading.Event()
        self._lock = threading.Lock()

    # -- events ------------------------------------------------------------
    def emit(self, kind: str, **data: Any) -> None:
        if self._emit_cb is not None:
            try:
                self._emit_cb(kind, **data)
            except Exception:
                pass

    # -- control -----------------------------------------------------------
    def interrupt(self) -> None:
        self._cancel.set()
        self.speaker.interrupt()

    def clear_history(self) -> None:
        self.turns.clear()

    # -- prompt ------------------------------------------------------------
    def _system_prompt(self) -> str:
        return self.persona.system_prompt(
            self.toolbox.memory.load(), actions_enabled=self.toolbox.enabled
        )

    def _messages(self, turn_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt()}
        ]
        for turn in self.turns:
            messages.extend(turn)
        messages.extend(turn_msgs)
        return messages

    # -- model pass --------------------------------------------------------
    def _model_pass(
        self, messages: list[dict[str, Any]], *, allow_tools: bool
    ) -> tuple[str, list[dict[str, Any]]]:
        tools = self.toolbox.schemas() if (allow_tools and self.toolbox.enabled) else None
        speaker = self.speaker
        turn_id = speaker.begin_turn("reply")
        splitter = SentenceStream()
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        bubble_open = False
        raw_filter = _RawToolFilter()

        def handle_text(chunk: str) -> None:
            nonlocal bubble_open
            if not chunk:
                return
            if not bubble_open:
                bubble_open = True
                self.emit("assistant_start")
            content_parts.append(chunk)
            self.emit("assistant_delta", text=chunk)
            for sentence in splitter.feed(chunk):
                speaker.say(turn_id, sentence)

        try:
            for delta in self.gateway.stream_chat(
                self.cfg.model,
                messages,
                temperature=self.cfg.temperature,
                max_tokens=self.cfg.max_tokens,
                tools=tools,
            ):
                if self._cancel.is_set():
                    break
                if "text" in delta:
                    handle_text(raw_filter.feed(str(delta["text"])))
                if "tool_calls" in delta:
                    for tc in delta["tool_calls"] or []:
                        idx = int(tc.get("index", 0) or 0)
                        slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            name = str(fn["name"])
                            # Some servers repeat the full name; only append real fragments.
                            if not slot["name"] or not slot["name"].endswith(name):
                                slot["name"] += name
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])
            tail = raw_filter.finish()
            if not self._cancel.is_set():
                handle_text(tail)
                for sentence in splitter.feed("", flush=True):
                    if not bubble_open:
                        bubble_open = True
                        self.emit("assistant_start")
                    speaker.say(turn_id, sentence)
        finally:
            ev = speaker.end_turn(turn_id)
            if ev is not None:
                ev.wait(timeout=180)

        text = re.sub(r"\n{2,}", "\n", "".join(content_parts)).strip()
        if bubble_open:
            self.emit("assistant_final", text=text)
        ordered = [calls[i] for i in sorted(calls)]
        if allow_tools and not ordered:
            ordered = _parse_raw_tool_calls(raw_filter.blocks)
        return text, ordered

    # -- one user message --------------------------------------------------
    def _arguments(self, raw: str) -> tuple[dict[str, Any] | None, str | None]:
        raw = (raw or "").strip()
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"invalid JSON arguments: {exc.msg}"
        if not isinstance(parsed, dict):
            return None, "arguments must be a JSON object"
        return parsed, None

    def _run_tools(
        self, tool_calls: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Execute calls; return assistant tool_calls, tool replies and overall success."""
        assistant_calls: list[dict[str, Any]] = []
        tool_messages: list[dict[str, Any]] = []
        all_ok = True
        for i, call in enumerate(tool_calls):
            name = (call.get("name") or "").strip()
            raw_args = call.get("arguments") or "{}"
            call_id = call.get("id") or f"call_riva_{i}"
            args, error = self._arguments(raw_args)
            if args is None:
                ok, message = False, f"Could not run {name or 'tool'}: {error}"
                self.emit("tool", name=name or "unknown", ok=False, message=message)
            elif not name:
                ok, message = False, "The tool call had no name."
                self.emit("tool", name="unknown", ok=False, message=message)
            elif not self.toolbox.enabled:
                ok, message = False, "Actions are switched off right now."
                self.emit("tool", name=name, ok=False, message=message)
            else:
                self.emit("tool_start", name=name, args=args)
                outcome = self.toolbox.dispatch(name, args)
                ok, message = outcome.ok, outcome.message
                self.emit("tool", name=name, ok=ok, message=message)
            all_ok = all_ok and ok
            assistant_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": raw_args if error is None else "{}",
                    },
                }
            )
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(
                        {"ok": ok, "result": message}, ensure_ascii=False
                    ),
                }
            )
        return assistant_calls, tool_messages, all_ok

    def respond(self, user_text: str, *, source: str = "ui") -> str:
        """Answer one user message. Blocks until the reply finished playing."""
        with self._lock:
            self._cancel.clear()
            user_text = (user_text or "").strip()
            if not user_text:
                return ""
            self.emit("user", text=user_text, source=source)
            turn_msgs: list[dict[str, Any]] = [
                {"role": "user", "content": f"[{clock.moment()}.]\n{user_text}"}
            ]
            final_text = ""
            try:
                for step in range(5):
                    if self._cancel.is_set():
                        break
                    allow_tools = step < 4
                    text, tool_calls = self._model_pass(
                        self._messages(turn_msgs), allow_tools=allow_tools
                    )
                    if self._cancel.is_set():
                        if text:
                            final_text = text
                            turn_msgs.append({"role": "assistant", "content": text})
                        break
                    if tool_calls and allow_tools:
                        calls, tool_msgs, _ = self._run_tools(tool_calls)
                        turn_msgs.append(
                            {
                                "role": "assistant",
                                "content": text or "",
                                "tool_calls": calls,
                            }
                        )
                        turn_msgs.extend(tool_msgs)
                        # The loop asks the model for its spoken follow-up.
                        if self._cancel.is_set():
                            break
                        continue
                    final_text = text
                    if text:
                        turn_msgs.append({"role": "assistant", "content": text})
                    break

                if not final_text and not self._cancel.is_set():
                    # Guarantee a spoken answer if the model produced nothing.
                    had_tool = any(m.get("role") == "tool" for m in turn_msgs)
                    if had_tool:
                        final_text = "All done."
                    else:
                        final_text = "Hmm, I'm not sure what to say to that."
                    final_text = self._speak_fallback(final_text)
                    turn_msgs.append({"role": "assistant", "content": final_text})
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                self.emit("error", message=str(exc)[:300])
                if not self._cancel.is_set():
                    final_text = self._speak_fallback(
                        "Sorry, something went wrong on my end. Try me again in a moment."
                    )
                    turn_msgs.append({"role": "assistant", "content": final_text})

            self.turns.append(turn_msgs)
            return final_text

    def _speak_fallback(self, text: str) -> str:
        if self._cancel.is_set():
            return text
        tid = self.speaker.begin_turn("reply")
        self.emit("assistant_start")
        self.emit("assistant_delta", text=text)
        self.speaker.say(tid, text)
        ev = self.speaker.end_turn(tid)
        if ev is not None:
            ev.wait(timeout=120)
        self.emit("assistant_final", text=text)
        return text


if __name__ == "__main__":
    # Offline check with a scripted fake gateway and fake speaker engine.
    from .tools import Memory, Toolbox

    class FakeGateway:
        def __init__(self):
            self.calls = 0

        def stream_chat(self, model, messages, **kw):
            self.calls += 1
            if self.calls == 1:
                yield {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "set_volume", "arguments": ""}}]}
                yield {"tool_calls": [{"index": 0, "function": {"arguments": '{"action": "mute"}'}}]}
                yield {"finish_reason": "tool_calls"}
            else:
                assert any(m.get("role") == "tool" for m in messages)
                yield {"text": "Done, "}
                yield {"text": "muted."}
                yield {"finish_reason": "stop"}

    class FakeEngine:
        def __init__(self):
            self.spoken = []

        def synthesize(self, text):
            self.spoken.append(text)
            return b"\x00\x00" * 2400, 24000

    import tempfile, os
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp(prefix="riva-agent-test-"))
    cfg = Config(data_dir=tmp / "data", state_dir=tmp / "state")
    cfg.ensure_dirs()
    engine = FakeEngine()
    speaker = Speaker(cfg, engine=engine)
    speaker._play_pcm = lambda gen, data, sr: None  # type: ignore
    speaker.start()
    events = []
    tb = Toolbox(cfg, memory=Memory(tmp / "mem.json"))
    tb.dispatch = lambda name, args: type("O", (), {"ok": True, "message": f"fake {name}"})()  # type: ignore
    agent = Agent(cfg, FakeGateway(), tb, speaker, emit=lambda kind, **d: events.append((kind, d)))  # type: ignore
    reply = agent.respond("mute please")
    print("events:", [e[0] for e in events])
    print("reply:", reply, "| spoken:", engine.spoken)
    assert reply == "Done, muted."
    assert engine.spoken == ["Done, muted."]
    assert len(agent.turns) == 1 and any(m.get("role") == "tool" for m in agent.turns[0])

    # Model that prints a tool call in its text instead of native tool_calls.
    class RawGateway:
        def __init__(self):
            self.calls = 0

        def stream_chat(self, model, messages, **kw):
            self.calls += 1
            if self.calls == 1:
                for piece in (
                    "<tool_call>\n<function=scroll>\n",
                    "<parameter=target>\nROW 05\n</parameter>\n",
                    "<parameter=amount>\n5\n</parameter>\n</function>\n</tool_call>",
                ):
                    yield {"text": piece}
            else:
                assert any(m.get("role") == "tool" for m in messages)
                yield {"text": "Scrolled."}

    seen = []
    engine.spoken.clear()
    raw_events = []

    def fake_dispatch(name, args):
        seen.append((name, args))
        return type("O", (), {"ok": True, "message": "fake"})()  # type: ignore

    tb.dispatch = fake_dispatch  # type: ignore
    raw_agent = Agent(
        cfg, RawGateway(), tb, speaker,
        emit=lambda kind, **d: raw_events.append((kind, d)),  # type: ignore
    )
    raw_reply = raw_agent.respond("scroll down")
    assert seen == [("scroll", {"target": "ROW 05", "amount": 5})], seen
    assert raw_reply == "Scrolled.", raw_reply
    assert engine.spoken == ["Scrolled."], engine.spoken
    leaked = [
        d.get("text", "") for kind, d in raw_events
        if kind in ("assistant_delta", "assistant_final") and "tool_call" in d.get("text", "")
    ]
    assert not leaked, leaked
    speaker.stop()
    print("raw tool-call fallback ok")
    print("agent ok")
