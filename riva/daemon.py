"""Riva's resident daemon: voice loop, timers, memory and a Unix socket API.

The daemon owns the microphone, speech, language model and actions. The GTK
window (and the `riva ask` CLI) are thin clients speaking newline-delimited
JSON over `$XDG_RUNTIME_DIR/riva.sock`.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__, asr, wake
from .agent import Agent
from .audio import SAMPLE_RATE, Microphone, boost_pcm
from .client import Gateway
from .config import Config
from .tools import Memory, Toolbox, apply_gui_env, gui_env
from .tts import Speaker, make_chime_pcm

log = logging.getLogger("riva")

CHIME_RATE = 24000


class DaemonBusy(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Unix-socket helpers (also used by the CLI and UI)
# ---------------------------------------------------------------------------


def connect_socket(cfg: Config, timeout: float = 3.0) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(cfg.socket_path))
    return sock


def is_running(cfg: Config) -> bool:
    try:
        sock = connect_socket(cfg, timeout=1.0)
    except OSError:
        return False
    try:
        send_message(sock, {"type": "ping"})
        sock.settimeout(0.4)
        buf = b""
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return False
            if not chunk:
                return False
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "pong":
                    return True
        return False
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def send_message(sock: socket.socket, obj: dict[str, Any]) -> None:
    sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def _start_with_systemd(cfg: Config, wait: float) -> bool:
    """Prefer the installed user service so the daemon stays supervised."""
    unit = Path.home() / ".config" / "systemd" / "user" / "riva.service"
    if not unit.is_file():
        return False
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        subprocess.run(
            [systemctl, "--user", "start", "riva.service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(5.0, wait),
            env=gui_env(),
            check=False,
        )
    except Exception:
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if is_running(cfg):
            return True
        time.sleep(0.2)
    return False


def ensure_daemon(cfg: Config, wait: float = 8.0) -> bool:
    """Return True if a daemon is reachable, starting one detached if needed."""
    if is_running(cfg):
        return True
    cfg.ensure_dirs()
    if _start_with_systemd(cfg, wait):
        return True
    env = gui_env()
    root = str(cfg.root)
    old_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = root + (os.pathsep + old_pythonpath if old_pythonpath else "")
    try:
        subprocess.Popen(
            [os.path.abspath(sys.executable), "-m", "riva.daemon"],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except Exception:
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if is_running(cfg):
            return True
    return False


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


@dataclass
class _Client:
    sock: socket.socket
    lock: threading.Lock = field(default_factory=threading.Lock)


def _configure_logging(cfg: Config) -> None:
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        fh = logging.FileHandler(cfg.log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass
    if os.environ.get("RIVA_LOG_STDERR") == "1":
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)
    log.propagate = False


class RivaDaemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.ensure_dirs()
        apply_gui_env()
        self._lock_fd = open(cfg.lock_path, "w")
        try:
            fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_fd.close()
            raise DaemonBusy("another Riva daemon is already running") from None
        _configure_logging(cfg)
        self.log = log
        self.version = __version__
        self.name = cfg.name

        self.settings_path = cfg.state_dir / "settings.json"
        self.settings = self._load_settings()

        self.gateway = Gateway(cfg.gateway)
        self.memory = Memory(cfg.memory_path)
        self.toolbox = Toolbox(
            cfg,
            memory=self.memory,
            on_timer=self._schedule_timer,
            on_cancel_timers=self._cancel_timers,
        )
        self.toolbox.enabled = bool(self.settings.get("actions_enabled", True))
        self.speaker = Speaker(cfg, on_error=self._speaker_error)
        self.agent = Agent(cfg, self.gateway, self.toolbox, self.speaker, emit=self._agent_event)

        self.state = "starting"
        self._state_lock = threading.RLock()
        self._awake_until = 0.0
        self._turn_lock = threading.Lock()
        self._stop = threading.Event()
        self._shutdown_done = False

        self._segment_q: "queue.Queue[bytes]" = queue.Queue()
        self._typed_q: "queue.Queue[str | None]" = queue.Queue()
        self.mic = Microphone(cfg, on_segment=self._segment_q.put, on_error=self._mic_error)

        self._timers: list[threading.Timer] = []
        self._timers_lock = threading.Lock()

        self._clients: dict[socket.socket, _Client] = {}
        self._clients_lock = threading.RLock()
        self.transcript: deque[dict[str, Any]] = deque(maxlen=80)
        self._server_sock: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._last_error = ("", 0.0)

    # -- settings ----------------------------------------------------------
    def _load_settings(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {"mic_enabled": True, "actions_enabled": True}
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in defaults:
                    if isinstance(data.get(key), bool):
                        defaults[key] = data[key]
        except (OSError, ValueError):
            pass
        return defaults

    def _save_settings(self) -> None:
        try:
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.settings, indent=1), encoding="utf-8")
            os.replace(tmp, self.settings_path)
        except OSError as exc:
            self.log.warning("could not save settings: %s", exc)

    # -- socket ------------------------------------------------------------
    def _bind_socket(self) -> None:
        path = self.cfg.socket_path
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        sock.listen(16)
        sock.settimeout(0.5)
        self._server_sock = sock

    def _send(self, client: _Client, obj: dict[str, Any]) -> bool:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with client.lock:
            try:
                client.sock.sendall(data)
                return True
            except OSError:
                return False

    def _broadcast(self, obj: dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._clients_lock:
            clients = list(self._clients.values())
        dead: list[_Client] = []
        for client in clients:
            with client.lock:
                try:
                    client.sock.sendall(data)
                except OSError:
                    dead.append(client)
        if dead:
            with self._clients_lock:
                for client in dead:
                    self._clients.pop(client.sock, None)
                    try:
                        client.sock.close()
                    except OSError:
                        pass

    def _hello(self) -> dict[str, Any]:
        with self._state_lock:
            state = self.state
        return {
            "type": "hello",
            "name": self.name,
            "version": self.version,
            "state": state,
            "mic_enabled": not self.mic.paused,
            "actions_enabled": bool(self.toolbox.enabled),
            "transcript": list(self.transcript),
        }

    def _accept_loop(self) -> None:
        sock = self._server_sock
        assert sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(None)
            client = _Client(conn)
            with self._clients_lock:
                self._clients[conn] = client
            self._send(client, self._hello())
            t = threading.Thread(
                target=self._client_loop, args=(client,), name="riva-client", daemon=True
            )
            t.start()

    def _client_loop(self, client: _Client) -> None:
        buf = b""
        sock = client.sock
        try:
            while not self._stop.is_set():
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        self._handle_command(client, msg)
        finally:
            with self._clients_lock:
                self._clients.pop(sock, None)
            try:
                sock.close()
            except OSError:
                pass

    def _handle_command(self, client: _Client, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "ping":
            self._send(client, {"type": "pong"})
        elif kind == "hello" or kind == "get_state":
            self._send(client, self._hello())
        elif kind == "say":
            text = str(msg.get("text") or "").strip()
            if text:
                if self.state in ("thinking", "speaking"):
                    self.agent.interrupt()
                self._typed_q.put(text)
        elif kind == "interrupt":
            self.agent.interrupt()
        elif kind == "set_mic":
            self.set_mic(bool(msg.get("enabled")))
        elif kind == "set_actions":
            self.set_actions(bool(msg.get("enabled")))
        elif kind == "clear_history":
            self.agent.clear_history()
            self.transcript.clear()
            self._broadcast({"type": "cleared"})

    # -- state -------------------------------------------------------------
    def _idle_state(self) -> str:
        if self.mic.paused:
            return "paused"
        if time.monotonic() < self._awake_until:
            return "listening"
        return "standby"

    def _set_state(self, state: str) -> None:
        with self._state_lock:
            if self.state == state:
                return
            self.state = state
        self._broadcast({"type": "state", "state": state})

    def _idle_transition(self) -> None:
        self._set_state(self._idle_state())

    def _expire_awake(self) -> None:
        if self._awake_until and time.monotonic() >= self._awake_until:
            self._awake_until = 0.0
            with self._state_lock:
                if self.state == "listening":
                    self._set_state(self._idle_state())

    # -- public controls (used by socket commands) -------------------------
    def set_mic(self, enabled: bool) -> None:
        self.settings["mic_enabled"] = bool(enabled)
        self._save_settings()
        self.mic.set_paused(not enabled)
        if not enabled:
            self._awake_until = 0.0
        self._broadcast(
            {
                "type": "settings",
                "mic_enabled": bool(enabled),
                "actions_enabled": bool(self.toolbox.enabled),
            }
        )
        with self._state_lock:
            busy = self.state in ("thinking", "speaking")
        if not busy:
            self._idle_transition()

    def set_actions(self, enabled: bool) -> None:
        self.settings["actions_enabled"] = bool(enabled)
        self.toolbox.enabled = bool(enabled)
        self._save_settings()
        self._broadcast(
            {
                "type": "settings",
                "mic_enabled": not self.mic.paused,
                "actions_enabled": bool(enabled),
            }
        )

    # -- agent / speaker / mic events -------------------------------------
    def _agent_event(self, kind: str, **data: Any) -> None:
        if kind == "assistant_start" or kind == "assistant_delta":
            with self._state_lock:
                if self.state == "thinking":
                    self._set_state("speaking")
        self._broadcast({"type": kind, **data})
        if kind == "user":
            self._append_transcript("user", str(data.get("text", "")))
        elif kind == "assistant_final":
            text = str(data.get("text", "")).strip()
            if text:
                self._append_transcript("riva", text)
        elif kind == "error":
            self.log.warning("agent error: %s", data.get("message"))

    def _append_transcript(self, who: str, text: str) -> None:
        entry = {"who": who, "text": text, "ts": time.time()}
        with self._state_lock:
            self.transcript.append(entry)

    def _speaker_error(self, message: str) -> None:
        self.log.warning("speaker: %s", message)
        self._emit_error(message)

    def _mic_error(self, message: str) -> None:
        self.log.warning("microphone: %s", message)
        self._emit_error(message)

    def _emit_error(self, message: str) -> None:
        now = time.monotonic()
        last, when = self._last_error
        if message == last and now - when < 10.0:
            return
        self._last_error = (message, now)
        self._broadcast({"type": "error", "message": message})

    # -- timers ------------------------------------------------------------
    def _schedule_timer(self, seconds: int, label: str) -> tuple[bool, str]:
        timer = threading.Timer(float(seconds), self._timer_fired, args=(label,))
        timer.daemon = True
        with self._timers_lock:
            self._timers.append(timer)
        timer.start()
        m, s = divmod(int(seconds), 60)
        pretty = (f"{m} min" + (f" {s} s" if s else "")) if m else f"{s} s"
        return True, f"Timer started for {pretty} (label: {label})."

    def _cancel_timers(self) -> int:
        with self._timers_lock:
            timers = list(self._timers)
            self._timers.clear()
        count = 0
        for timer in timers:
            if timer.is_alive():
                timer.cancel()
                count += 1
        return count

    def _timer_fired(self, label: str) -> None:
        current = threading.current_thread()
        with self._timers_lock:
            self._timers = [t for t in self._timers if t is not current]
        threading.Thread(
            target=self._announce_timer, args=(label,), name="riva-timer", daemon=True
        ).start()

    def _announce_timer(self, label: str) -> None:
        with self._turn_lock:
            if self._stop.is_set():
                return
            self.mic.hold(True)
            label = (label or "timer").strip()
            if label.casefold() in ("timer", "the timer", "minuteur", "le minuteur", "countdown"):
                msg = "Your timer is done."
            else:
                msg = f"Your {label} timer is done."
            try:
                self._notify("Timer", msg)
                self._set_state("speaking")
                self.agent.emit("assistant_start")
                self.agent.emit("assistant_delta", text=msg)
                self.agent.emit("assistant_final", text=msg)
                tid = self.speaker.begin_turn("timer")
                self.speaker.pcm(tid, make_chime_pcm(CHIME_RATE), CHIME_RATE)
                self.speaker.say(tid, msg)
                ev = self.speaker.end_turn(tid)
                if ev is not None and not self._stop.is_set():
                    ev.wait(timeout=120)
            finally:
                time.sleep(0.3)
                self.mic.hold(False)
                self._idle_transition()

    def _notify(self, title: str, body: str, *, icon: str = "riva") -> None:
        exe = None
        for candidate in ("notify-send",):
            from shutil import which

            exe = which(candidate)
            if exe:
                break
        if not exe:
            return
        try:
            subprocess.run(
                [exe, "-a", self.name, "-i", icon, f"{self.name} — {title}", body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                env=gui_env(),
                check=False,
            )
        except Exception:
            pass

    # -- voice loop --------------------------------------------------------
    def _ear_loop(self) -> None:
        while not self._stop.is_set():
            try:
                segment = self._segment_q.get(timeout=0.25)
            except queue.Empty:
                self._expire_awake()
                continue
            if self._stop.is_set():
                break
            if self.mic.muted:
                continue
            self._process_segment(segment)

    def _process_segment(self, segment: bytes) -> None:
        self.mic.hold(True)
        duration = len(segment) / 2 / SAMPLE_RATE
        try:
            wav = asr.pcm_to_wav(boost_pcm(segment), SAMPLE_RATE)
            text = asr.transcribe(self.cfg, wav).strip()
        except asr.ASRError as exc:
            self.log.warning("ASR failed: %s", exc)
            self._emit_error(str(exc))
            self.mic.hold(False)
            self._idle_transition()
            time.sleep(0.6)
            return
        except Exception as exc:
            self.log.warning("ASR crashed: %s", exc)
            self._emit_error("speech recognition failed")
            self.mic.hold(False)
            self._idle_transition()
            return
        if not text:
            self.log.info("speech %.2fs, but the recogniser heard no words", duration)
            self.mic.hold(False)
            self._idle_transition()
            return
        self.log.info("heard (%.2fs): %s", duration, text)
        result = wake.parse(text, self.cfg.name)
        awake = time.monotonic() < self._awake_until
        if awake:
            command = result.command if result.called else text
        elif result.called:
            command = result.command
        else:
            # Ordinary conversation not addressed to Riva.
            self.log.info("ignored (wake word %r not heard)", self.cfg.name)
            self.mic.hold(False)
            self._idle_transition()
            return
        command = (command or "").strip()
        if not command:
            self._wake_ack()
            return
        self._respond(command, source="voice", voice_turn=True)

    def _wake_ack(self) -> None:
        with self._turn_lock:
            if self._stop.is_set():
                self.mic.hold(False)
                return
            self.mic.hold(True)
            self._awake_until = time.monotonic() + self.cfg.followup_seconds
            self._set_state("speaking")
            try:
                tid = self.speaker.begin_turn("chime")
                self.speaker.pcm(tid, make_chime_pcm(CHIME_RATE), CHIME_RATE)
                ev = self.speaker.end_turn(tid)
                if ev is not None:
                    ev.wait(timeout=10)
            finally:
                time.sleep(0.3)
                self.mic.hold(False)
                self._idle_transition()

    def _respond(self, text: str, *, source: str, voice_turn: bool) -> None:
        with self._turn_lock:
            if self._stop.is_set():
                self.mic.hold(False)
                return
            self.mic.hold(True)
            try:
                self._set_state("thinking")
                self.agent.respond(text, source=source)
            finally:
                if voice_turn:
                    self._awake_until = time.monotonic() + self.cfg.followup_seconds
                time.sleep(0.3)
                self.mic.hold(False)
                self._idle_transition()

    def _typed_loop(self) -> None:
        while not self._stop.is_set():
            try:
                text = self._typed_q.get(timeout=0.25)
            except queue.Empty:
                continue
            if text is None:
                break
            try:
                self._respond(text, source="ui", voice_turn=False)
            except Exception:
                self.log.error("typed response crashed: %s", traceback.format_exc())

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self.log.info("starting %s %s", self.name, self.version)
        self.speaker.start()
        self._bind_socket()
        self.mic.set_paused(not bool(self.settings.get("mic_enabled", True)))
        for name, target in (
            ("riva-accept", self._accept_loop),
            ("riva-ear", self._ear_loop),
            ("riva-typed", self._typed_loop),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        self.mic.start()
        self._set_state(self._idle_state())
        self.log.info("ready on %s", self.cfg.socket_path)

    def stop(self) -> None:
        self._stop.set()

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._stop.set()
        self.log.info("shutting down")
        sock = self._server_sock
        self._server_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            try:
                client.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.sock.close()
            except OSError:
                pass
        self._timers_cancel_all()
        self.agent.interrupt()
        self.mic.stop()
        self._typed_q.put(None)
        self.speaker.stop()
        try:
            self.cfg.socket_path.unlink()
        except OSError:
            pass
        try:
            fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._lock_fd.close()
        except OSError:
            pass
        self.log.info("stopped")

    def _timers_cancel_all(self) -> None:
        with self._timers_lock:
            timers = list(self._timers)
            self._timers.clear()
        for timer in timers:
            timer.cancel()

    def run(self) -> int:
        self.start()
        try:
            while not self._stop.wait(0.5):
                pass
        finally:
            self.shutdown()
        return 0


def _main(argv: list[str] | None = None) -> int:
    cfg = Config.from_env()
    try:
        daemon = RivaDaemon(cfg)
    except DaemonBusy as exc:
        print(f"riva: {exc}", flush=True)
        return 2

    def _stop(signum: int, frame: Any) -> None:
        daemon.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return daemon.run()


if __name__ == "__main__":
    raise SystemExit(_main())
