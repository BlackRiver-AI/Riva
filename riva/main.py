"""Riva's command line: desktop window, daemon, terminal chat and helpers.

With no arguments `riva` opens the desktop window. Everything else is a
subcommand: `daemon`, `ask`, `say`, `chat`, `transcribe`, `status`, `doctor`,
`mic`, `actions`, `clear`, `install` and `uninstall`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config


class CliError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Socket client helpers
# ---------------------------------------------------------------------------


class _Conn:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = b""

    def send(self, obj: dict[str, Any]) -> None:
        self.sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def recv(self, timeout: float = 1.0) -> dict[str, Any] | None:
        self.sock.settimeout(timeout)
        while b"\n" not in self.buf:
            try:
                chunk = self.sock.recv(8192)
            except socket.timeout:
                return None
            except OSError as exc:
                return {"type": "_eof", "error": str(exc)}
            if not chunk:
                return {"type": "_eof"}
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        line = line.strip()
        if not line:
            return {}
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return {}
        return msg if isinstance(msg, dict) else {}

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _open(cfg: Config, *, start: bool = True) -> tuple[_Conn, dict[str, Any]] | tuple[None, None]:
    from .daemon import connect_socket, ensure_daemon

    sock: socket.socket | None = None
    try:
        sock = connect_socket(cfg, timeout=1.2)
    except OSError:
        if not start:
            return None, None
        if not ensure_daemon(cfg, wait=15.0):
            raise CliError(
                "Riva's daemon is not running and could not be started. "
                "Check `riva doctor` or `journalctl --user -u riva.service`."
            )
        try:
            sock = connect_socket(cfg, timeout=2.5)
        except OSError as exc:
            raise CliError(f"could not connect to Riva's socket: {exc}") from None
    conn = _Conn(sock)
    hello = conn.recv(3.0)
    if not hello or hello.get("type") != "hello":
        conn.close()
        raise CliError("Riva's daemon sent an unexpected greeting.")
    return conn, hello


def _peer_pid(sock: socket.socket) -> int | None:
    try:
        size = struct.calcsize("3i")
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
        pid, _uid, _gid = struct.unpack("3i", raw)
        return int(pid) or None
    except Exception:
        return None


def _run_turn(
    conn: _Conn,
    text: str,
    *,
    stream: bool,
    timeout: float = 180.0,
    quiet_tools: bool = False,
) -> tuple[str, str]:
    """Send `say` and wait for the reply. Returns (final_text, streamed_text)."""
    conn.send({"type": "say", "text": text})
    deadline = time.monotonic() + timeout
    final: str | None = None
    last_error = ""
    streamed_parts: list[str] = []
    sent_user = False
    final_seen_at: float | None = None

    while time.monotonic() < deadline:
        wait = 0.5
        if final_seen_at is not None:
            wait = 0.25
        msg = conn.recv(timeout=wait)
        if msg is None:
            if final_seen_at is not None and time.monotonic() - final_seen_at > 2.0:
                break
            continue
        kind = msg.get("type")
        if kind == "_eof":
            raise CliError("Riva's daemon closed the connection.")
        if kind == "user":
            if msg.get("text") == text:
                sent_user = True
            continue
        if not sent_user:
            # Events from a previous voice turn or a timer; not ours yet.
            continue
        if kind == "state":
            state = msg.get("state")
            if final_seen_at is not None and state not in ("thinking", "speaking"):
                break
        elif kind == "assistant_delta":
            chunk = str(msg.get("text", ""))
            if chunk:
                streamed_parts.append(chunk)
                if stream:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
        elif kind == "assistant_final":
            final = str(msg.get("text", ""))
            if final_seen_at is None:
                final_seen_at = time.monotonic()
        elif kind == "tool":
            if not quiet_tools:
                ok = bool(msg.get("ok", True))
                print(
                    f"  · {msg.get('message', '')}" if ok else f"  ! {msg.get('message', '')}",
                    file=sys.stderr,
                    flush=True,
                )
        elif kind == "error":
            last_error = str(msg.get("message", "Something went wrong."))
            print(f"riva: {last_error}", file=sys.stderr, flush=True)

    if final is None:
        if not sent_user:
            raise CliError("Timed out waiting for Riva to pick up the message.")
        raise CliError(last_error or f"Timed out after {timeout:.0f} s waiting for Riva's reply.")

    streamed = "".join(streamed_parts)
    if stream and not streamed and final:
        sys.stdout.write(final)
        sys.stdout.flush()
        streamed = final
    return final, streamed


def _change_setting(cfg: Config, which: str, action: str) -> int:
    table = {
        "mic": ("set_mic", "mic_enabled", "Microphone"),
        "actions": ("set_actions", "actions_enabled", "Computer actions"),
    }
    cmd, key, label = table[which]
    conn, hello = _open(cfg, start=True)
    assert conn is not None and hello is not None
    try:
        if action == "status":
            value = bool(hello.get(key, False))
            print(f"{label}: {'on' if value else 'off'}")
            return 0
        current = bool(hello.get(key, False))
        desired = (not current) if action == "toggle" else action == "on"
        conn.send({"type": cmd, "enabled": desired})
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            msg = conn.recv(0.5)
            if msg is None:
                continue
            if msg.get("type") == "settings":
                value = bool(msg.get(key, False))
                print(f"{label}: {'on' if value else 'off'}")
                return 0
            if msg.get("type") == "_eof":
                break
        raise CliError("Riva did not confirm the change.")
    finally:
        conn.close()


def _clear_history(cfg: Config) -> int:
    conn, _hello = _open(cfg, start=True)
    assert conn is not None
    try:
        conn.send({"type": "clear_history"})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            msg = conn.recv(0.5)
            if msg is None:
                continue
            if msg.get("type") == "cleared":
                print("Conversation cleared.")
                return 0
            if msg.get("type") == "_eof":
                break
        print("Cleared (no confirmation from daemon).")
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _run_ui(cfg: Config) -> int:
    from .tools import apply_gui_env

    apply_gui_env()
    from .ui import main as ui_main

    return ui_main(sys.argv[:1])


def _cmd_ask(cfg: Config, args: argparse.Namespace) -> int:
    text = " ".join(args.text).strip()
    conn, _hello = _open(cfg, start=True)
    assert conn is not None
    try:
        final, _ = _run_turn(
            conn, text, stream=False, timeout=args.timeout, quiet_tools=args.quiet
        )
        print(final)
    finally:
        conn.close()
    return 0


def _cmd_say(cfg: Config, args: argparse.Namespace) -> int:
    text = " ".join(args.text).strip()
    conn, _hello = _open(cfg, start=True)
    assert conn is not None
    try:
        _final, _streamed = _run_turn(
            conn, text, stream=True, timeout=args.timeout, quiet_tools=args.quiet
        )
        print()
    finally:
        conn.close()
    return 0


def _cmd_chat(cfg: Config, args: argparse.Namespace) -> int:
    print(f"{cfg.name} {__version__} — terminal chat. /help for commands, /quit to leave.")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.startswith("/"):
            parts = line[1:].split()
            verb = parts[0] if parts else ""
            rest = parts[1:] if len(parts) > 1 else []
            try:
                if verb in ("quit", "exit", "q"):
                    break
                if verb == "help":
                    print("  /mic [on|off|toggle]  /actions [on|off|toggle]  /clear  /quit")
                elif verb in ("mic", "actions"):
                    _change_setting(cfg, verb, rest[0] if rest else "status")
                elif verb == "clear":
                    _clear_history(cfg)
                else:
                    print("  Unknown command. Try /help.", file=sys.stderr)
            except CliError as exc:
                print(f"riva: {exc}", file=sys.stderr)
            continue
        conn = None
        try:
            conn, _hello = _open(cfg, start=True)
            assert conn is not None
            print("riva> ", end="", flush=True)
            _run_turn(conn, line, stream=True, timeout=args.timeout)
            print()
        except CliError as exc:
            print(f"\nriva: {exc}", file=sys.stderr)
        finally:
            if conn is not None:
                conn.close()
    return 0


def _cmd_transcribe(cfg: Config, args: argparse.Namespace) -> int:
    from . import asr

    path = Path(args.file)
    if not path.is_file():
        raise CliError(f"audio file not found: {path}")
    wav: bytes | None = None
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
                "-ar", "16000", "-ac", "1", "-f", "wav", "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout[:4] == b"RIFF":
            wav = proc.stdout
    if wav is None:
        if path.suffix.lower() == ".wav":
            wav = path.read_bytes()
        else:
            raise CliError("ffmpeg is needed to convert non-WAV audio files.")
    try:
        text = asr.transcribe(cfg, wav, timeout=180.0)
    except asr.ASRError as exc:
        raise CliError(str(exc)) from None
    print(text)
    return 0


def _service_state(cfg: Config) -> dict[str, Any]:
    from .install import install_paths

    unit = install_paths(cfg).unit_file
    info: dict[str, Any] = {"installed": unit.exists(), "active": None, "enabled": None}
    if not shutil.which("systemctl"):
        return info
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "riva.service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=5, check=False,
        )
        info["active"] = proc.stdout.strip() or "unknown"
    except Exception:
        pass
    if info["installed"]:
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "is-enabled", "riva.service"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=5, check=False,
            )
            info["enabled"] = proc.stdout.strip() or "unknown"
        except Exception:
            pass
    return info


def _gateway_model(cfg: Config, timeout: float = 2.0) -> tuple[dict[str, Any] | None, str]:
    from .client import Gateway, GatewayError

    try:
        models = Gateway(cfg.gateway).models(timeout=timeout)
    except GatewayError as exc:
        return None, str(exc)
    for item in models:
        if isinstance(item, dict) and item.get("id") == cfg.model:
            return item, ""
    return None, f"model {cfg.model} is not listed by {cfg.gateway}"


def _status_data(cfg: Config) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": __version__,
        "socket": str(cfg.socket_path),
        "daemon": {"running": False, "pid": None, "state": None, "mic_enabled": None, "actions_enabled": None},
        "service": _service_state(cfg),
        "model": {"id": cfg.model, "loaded": None},
    }
    try:
        conn, hello = _open(cfg, start=False)
    except CliError:
        conn, hello = None, None
    if conn is not None and hello is not None:
        data["daemon"] = {
            "running": True,
            "pid": _peer_pid(conn.sock),
            "state": hello.get("state"),
            "mic_enabled": hello.get("mic_enabled"),
            "actions_enabled": hello.get("actions_enabled"),
        }
        conn.close()
    item, _err = _gateway_model(cfg, timeout=1.5)
    data["model"]["loaded"] = bool(item.get("loaded")) if item else None
    return data


def _cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    data = _status_data(cfg)
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    d = data["daemon"]
    svc = data["service"]
    print(f"Riva {__version__}")
    if d["running"]:
        pid = f" (pid {d['pid']})" if d["pid"] else ""
        mic = "on" if d["mic_enabled"] else "off"
        actions = "on" if d["actions_enabled"] else "off"
        print(f"  daemon     running{pid}, state {d['state']}")
        print(f"  settings   microphone {mic}, actions {actions}")
    else:
        print("  daemon     not running")
        print("             start it with `systemctl --user start riva.service` or `riva ui`")
    if svc["installed"]:
        print(f"  service    riva.service {svc['active'] or 'unknown'} / {svc['enabled'] or 'unknown'}")
    else:
        print("  service    not installed (run `riva install`)")
    loaded = data["model"]["loaded"]
    state = "loaded" if loaded else ("idle (loads on first request)" if loaded is False else "gateway unreachable")
    print(f"  chat       {cfg.model} — {state}")
    print(f"  voice      {cfg.tts_engine}: {cfg.preferred_voice} (EN), {cfg.preferred_voice_fr} (FR)")
    print(f"  socket     {data['socket']}")
    return 0


def _cmd_doctor(cfg: Config, _args: argparse.Namespace) -> int:
    from . import asr as _asr  # noqa: F401  (import check)
    from .client import Gateway, GatewayError
    from .install import ICON_SIZES, install_paths

    lines: list[tuple[str, str]] = []  # ("ok"|"warn"|"fail", text)

    def add(level: str, text: str) -> None:
        lines.append((level, text))

    # -- local runtime ------------------------------------------------------
    venv_py = cfg.root / ".venv" / "bin" / "python"
    add("ok" if venv_py.exists() else "warn", f"project {cfg.root} (venv: {'yes' if venv_py.exists() else 'system python'})")
    if cfg.tts_engine == "kokoro":
        missing = [str(p) for p in (cfg.kokoro_model, cfg.kokoro_voices) if not p.is_file()]
        if missing:
            add("fail", "Kokoro voice files missing: " + ", ".join(missing))
        else:
            try:
                from .tts import make_engine

                engine = make_engine(cfg)
                t0 = time.monotonic()
                pcm, sr = engine.synthesize("Riva is ready when you are.")
                dt = time.monotonic() - t0
                if pcm and sr > 0:
                    say = len(pcm) / 2 / sr
                    add(
                        "ok",
                        f"voice engine Kokoro (local ONNX): {cfg.preferred_voice} EN / "
                        f"{cfg.preferred_voice_fr} FR; test line {say:.2f} s synthesized in {dt:.2f} s",
                    )
                else:
                    add("fail", "Kokoro synthesized no audio")
            except Exception as exc:
                add("fail", f"Kokoro voice engine failed: {exc}")
    else:
        add("ok", f"voice engine {cfg.tts_engine} (worker {cfg.npu_tts_model}, voice {cfg.npu_tts_voice})")

    # -- BlackRiver gateway -------------------------------------------------
    try:
        models = Gateway(cfg.gateway).models(timeout=3.0)
        listed = [m for m in models if isinstance(m, dict)]
        mine = next((m for m in listed if m.get("id") == cfg.model), None)
        up = ", ".join(m.get("id", "?") for m in listed if m.get("loaded")) or "none loaded"
        if mine is None:
            add("fail", f"gateway {cfg.gateway} is up but does not offer {cfg.model}")
        elif mine.get("loaded"):
            add("ok", f"gateway {cfg.gateway}: chat model {cfg.model} is loaded")
        else:
            add("warn", f"gateway {cfg.gateway}: {cfg.model} is idle (loads automatically on first request)")
        if listed:
            add("ok", f"gateway answers /models ({len(listed)} listed; loaded now: {up})")
    except GatewayError as exc:
        add("fail", f"gateway unreachable: {exc}")

    # -- NPU worker (ASR) ---------------------------------------------------
    import urllib.request

    try:
        with urllib.request.urlopen(cfg.npu.rstrip("/") + "/models", timeout=3.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        items = payload.get("data") if isinstance(payload, dict) else []
        items = items if isinstance(items, list) else []
        found = next((m for m in items if isinstance(m, dict) and m.get("id") == cfg.asr_model), None)
        if found is None:
            add("fail", f"NPU worker {cfg.npu} is up but does not list {cfg.asr_model}")
        else:
            state = "warm" if found.get("loaded") else "loaded on demand"
            add("ok", f"NPU worker {cfg.npu}: ASR model {cfg.asr_model} available ({state})")
    except Exception as exc:
        add("fail", f"NPU worker unreachable at {cfg.npu}: {exc}")

    # -- audio tools and devices -------------------------------------------
    missing_tools = [t for t in ("pw-record", "pw-play", "wpctl") if not shutil.which(t)]
    if missing_tools:
        add("fail", "missing audio tools: " + ", ".join(missing_tools))
    else:
        add("ok", "PipeWire tools present (pw-record, pw-play, wpctl)")
        try:
            proc = subprocess.run(
                ["wpctl", "status"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8, check=False,
            )
            section: str | None = None
            default_sink = default_source = ""
            for raw_line in proc.stdout.splitlines():
                if "Sinks:" in raw_line:
                    section = "sinks"
                    continue
                if "Sources:" in raw_line:
                    section = "sources"
                    continue
                if any(tag in raw_line for tag in ("Filters:", "Streams:", "Clients:", "Devices:", "Servers:")):
                    section = None
                    continue
                if section and "*" in raw_line:
                    cleaned = re.sub(r"^[│├└─\s*]+", "", raw_line).strip()
                    if section == "sinks" and not default_sink:
                        default_sink = cleaned
                    elif section == "sources" and not default_source:
                        default_source = cleaned
            if default_sink:
                add("ok", f"default speaker: {default_sink[:80]}")
            else:
                add("warn", "no default audio output found")
            if default_source:
                add("ok", f"default microphone: {default_source[:80]}")
            else:
                add("warn", "no default microphone found")
        except Exception as exc:
            add("warn", f"could not read wpctl status: {exc}")

    # -- desktop control (screen reading + virtual mouse/keyboard) --------
    control_mods = ("evdev", "rapidocr_onnxruntime", "PIL")
    missing_mods = [name for name in control_mods if importlib.util.find_spec(name) is None]
    if missing_mods:
        add(
            "warn",
            "screen reading / clicking incomplete: missing Python package(s) "
            + ", ".join(missing_mods),
        )
    else:
        add("ok", "desktop control packages present (evdev, RapidOCR, Pillow)")
    uinput = Path("/dev/uinput")
    if uinput.exists() and os.access(uinput, os.W_OK):
        add("ok", "/dev/uinput is writable: virtual mouse and keyboard available")
    else:
        add(
            "warn",
            "/dev/uinput is not writable: clicking, typing and scrolling will not work",
        )
    missing_desktop = [t for t in ("xdg-open", "xrandr") if not shutil.which(t)]
    if missing_desktop:
        add("warn", "missing desktop helpers: " + ", ".join(missing_desktop))
    else:
        add("ok", "desktop helpers present (xdg-open, xrandr)")

    # -- daemon + service ---------------------------------------------------
    paths = install_paths(cfg)
    try:
        conn, hello = _open(cfg, start=False)
    except CliError:
        conn, hello = None, None
    if conn is not None and hello is not None:
        pid = _peer_pid(conn.sock)
        add(
            "ok",
            f"daemon running (pid {pid or '?'}) on {cfg.socket_path}: state {hello.get('state')}, "
            f"mic {'on' if hello.get('mic_enabled') else 'off'}, "
            f"actions {'on' if hello.get('actions_enabled') else 'off'}",
        )
        conn.close()
    else:
        add("warn", f"daemon not running (socket {cfg.socket_path})")
    svc = _service_state(cfg)
    if svc["installed"]:
        if svc["active"] == "active":
            add("ok", f"systemd user service riva.service active ({svc['enabled'] or 'unknown'})")
        else:
            add("warn", f"systemd user service riva.service is {svc['active'] or 'unknown'}")
    else:
        add("warn", "systemd user service not installed (run `riva install`)")

    # -- desktop integration ------------------------------------------------
    missing: list[str] = []
    if not (paths.launcher.is_file() and os.access(paths.launcher, os.X_OK)):
        missing.append("launcher")
    if not paths.desktop_file.is_file():
        missing.append("desktop entry")
    if not (paths.icons_dir / "256x256" / "apps" / "riva.png").is_file():
        missing.append("icons")
    if not paths.autostart_file.is_file():
        missing.append("autostart")
    if missing:
        add("warn", "desktop integration incomplete (missing: " + ", ".join(missing) + "; run `riva install`)")
    else:
        add("ok", f"desktop integration installed (launcher {paths.launcher}, menu entry, "
                  f"{len(ICON_SIZES)} icon sizes, autostart)")

    # -- print --------------------------------------------------------------
    symbols = {"ok": "✓", "warn": "!", "fail": "✗"}
    print(f"Riva {__version__} doctor")
    for level, text in lines:
        print(f"  {symbols[level]} {text}")
    fails = sum(1 for level, _ in lines if level == "fail")
    warns = sum(1 for level, _ in lines if level == "warn")
    oks = sum(1 for level, _ in lines if level == "ok")
    print(f"{oks} ok, {warns} warning{'s' if warns != 1 else ''}, {fails} failed")
    if fails:
        print("Some checks failed. Riva needs the BlackRiver Launcher services on 127.0.0.1:8740/8742.")
        return 1
    return 0


def _cmd_install(cfg: Config, args: argparse.Namespace) -> int:
    from .install import InstallError, install

    try:
        notes = install(
            cfg,
            autostart=not args.no_autostart,
            service=not args.no_service,
            start=not args.no_start,
        )
    except InstallError as exc:
        raise CliError(str(exc)) from None
    for line in notes:
        print(line)
    return 0


def _cmd_uninstall(cfg: Config, args: argparse.Namespace) -> int:
    from .install import uninstall

    for line in uninstall(cfg):
        print(line)
    if args.purge:
        for path in (cfg.data_dir, cfg.state_dir):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
                print(f"removed  {path}")
        try:
            cfg.socket_path.unlink()
        except OSError:
            pass
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="riva",
        description=(
            "Riva — a warm voice companion for Linux powered by BlackRiver Launcher's "
            "local engines. Run without arguments to open the desktop window."
        ),
    )
    parser.add_argument("--version", action="version", version=f"Riva {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    p = sub.add_parser("ui", help="open the desktop window (default)")
    p.set_defaults(func=lambda cfg, args: _run_ui(cfg))

    p = sub.add_parser("daemon", help="run the resident voice daemon in the foreground")
    p.set_defaults(func=lambda cfg, args: _run_daemon())

    p = sub.add_parser("ask", help="ask one thing and print only the reply")
    p.add_argument("text", nargs="+", help="what to say to Riva")
    p.add_argument("-t", "--timeout", type=float, default=180.0, help="seconds to wait (default 180)")
    p.add_argument("-q", "--quiet", action="store_true", help="do not print action notices")
    p.set_defaults(func=_cmd_ask)

    p = sub.add_parser("say", help="ask one thing and stream the reply to the terminal")
    p.add_argument("text", nargs="+", help="what to say to Riva")
    p.add_argument("-t", "--timeout", type=float, default=180.0, help="seconds to wait (default 180)")
    p.add_argument("-q", "--quiet", action="store_true", help="do not print action notices")
    p.set_defaults(func=_cmd_say)

    p = sub.add_parser("chat", help="interactive terminal chat with the resident Riva")
    p.add_argument("-t", "--timeout", type=float, default=180.0, help="seconds to wait per reply")
    p.set_defaults(func=_cmd_chat)

    p = sub.add_parser("transcribe", help="transcribe an audio file with the NPU speech recogniser")
    p.add_argument("file", help="audio file (anything ffmpeg reads, or a 16 kHz WAV)")
    p.set_defaults(func=_cmd_transcribe)

    p = sub.add_parser("status", help="show daemon, voice, model and service status")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_status)

    p = sub.add_parser("doctor", help="check every dependency Riva uses")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("mic", help="turn microphone listening on, off, or toggle it")
    p.add_argument("action", nargs="?", default="status", choices=("on", "off", "toggle", "status"))
    p.set_defaults(func=lambda cfg, args: _change_setting(cfg, "mic", args.action))

    p = sub.add_parser("actions", help="allow or block desktop actions (apps, volume, timers...)")
    p.add_argument("action", nargs="?", default="status", choices=("on", "off", "toggle", "status"))
    p.set_defaults(func=lambda cfg, args: _change_setting(cfg, "actions", args.action))

    p = sub.add_parser("clear", help="clear the conversation memory (not saved facts)")
    p.set_defaults(func=lambda cfg, args: _clear_history(cfg))

    p = sub.add_parser("install", help="install the launcher, icon, app menu entry, autostart and service")
    p.add_argument("--no-autostart", action="store_true", help="do not open the window at login")
    p.add_argument("--no-service", action="store_true", help="do not create the systemd user service")
    p.add_argument("--no-start", action="store_true", help="enable the service but do not start it now")
    p.set_defaults(func=_cmd_install)

    p = sub.add_parser("uninstall", help="remove the desktop integration and stop the service")
    p.add_argument("--purge", action="store_true", help="also delete settings, memory and logs")
    p.set_defaults(func=_cmd_uninstall)

    return parser


def _run_daemon() -> int:
    from .daemon import _main as daemon_main

    return daemon_main([])


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    if not raw:
        raw = ["ui"]
    args = parser.parse_args(raw)
    cfg = Config.from_env()
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    try:
        return int(func(cfg, args) or 0)
    except CliError as exc:
        print(f"riva: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
