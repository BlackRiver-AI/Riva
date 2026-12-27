"""Riva's desktop window: a quiet, warm companion panel (GTK 4 + libadwaita).

The window is a thin client of the resident daemon over a Unix socket. It
shows Riva's logo, live status, the conversation, and lets the user type,
pause listening, allow or block actions, and interrupt speech.
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import __version__  # noqa: E402
from .config import Config  # noqa: E402
from .daemon import connect_socket, ensure_daemon, send_message  # noqa: E402
from .tools import gui_env  # noqa: E402

APP_ID = "io.riva.Riva"
DESKTOP_FILE = "io.riva.Riva.desktop"

STATE_LABELS = {
    "standby": "Listening for “{name}”",
    "listening": "I'm listening",
    "thinking": "Thinking…",
    "speaking": "Speaking…",
    "paused": "Microphone paused",
    "starting": "Waking up…",
    "disconnected": "Connecting…",
}
ACTIVE_STATES = {"standby", "listening", "thinking", "speaking"}

CSS = """
.hero { padding: 2px 0 0 0; }
.status-pill {
    background-color: alpha(@window_fg_color, 0.07);
    border-radius: 999px;
    padding: 7px 16px;
}
.status-label { font-weight: 600; }
.dot { min-width: 9px; min-height: 9px; border-radius: 999px; }
.dot-standby { background-color: #57e389; }
.dot-listening { background-color: #57e389; }
.dot-speaking { background-color: #ff8f6b; }
.dot-thinking { background-color: #f8e45c; }
.dot-paused { background-color: #9a9996; }
.dot-starting { background-color: #f8e45c; }
.dot-disconnected { background-color: #9a9996; }

.transcript {
    background-color: alpha(@window_fg_color, 0.035);
    border: 1px solid alpha(@window_fg_color, 0.07);
    border-radius: 20px;
}
list.transcript-list { background: transparent; }
list.transcript-list > row { background: transparent; padding: 0; }
.bubble-user {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
    border-radius: 18px 18px 4px 18px;
    padding: 9px 14px;
}
.bubble-riva {
    background-color: alpha(@window_fg_color, 0.09);
    color: @window_fg_color;
    border-radius: 18px 18px 18px 4px;
    padding: 9px 14px;
}
.tool-line {
    color: alpha(@window_fg_color, 0.56);
    font-size: 0.86em;
}
.tool-line-error { color: #e56b6f; }
.placeholder {
    color: alpha(@window_fg_color, 0.52);
    font-size: 0.96em;
}
.composer-entry {
    border-radius: 999px;
    padding: 9px 16px;
}
.send-button {
    border-radius: 999px;
    padding: 9px 18px;
    font-weight: 600;
}
.control-button {
    border-radius: 999px;
    padding: 7px 15px;
}
.control-button:checked {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
}
.stop-button {
    min-width: 36px;
    min-height: 36px;
    padding: 0;
    border-radius: 999px;
}
"""


def _icon_button_content(icon_name: str, text: str) -> Gtk.Box:
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    icon = Gtk.Image.new_from_icon_name(icon_name)
    box.append(icon)
    box.append(Gtk.Label(label=text))
    return box


class RivaWindow(Adw.ApplicationWindow):
    def __init__(self, app: "RivaUI", cfg: Config):
        super().__init__(application=app)
        self.cfg = cfg
        self.app = app
        self.set_title(cfg.name)
        self.set_default_size(470, 730)
        self.set_size_request(380, 560)

        self._sock: socket.socket | None = None
        self._sock_lock = threading.RLock()
        self._stop = threading.Event()
        self._state = "disconnected"
        self._mic_enabled = False
        self._actions_enabled = True
        self._updating_controls = False
        self._phase = 0.0
        self._stream_label: Gtk.Label | None = None
        self._stream_text = ""
        self._placeholder_row: Gtk.ListBoxRow | None = None
        self._closed_notified = False

        self._build_ui()
        self._install_css()
        self._set_state("disconnected")
        self._tick_id = GLib.timeout_add(80, self._tick)
        self.connect("close-request", self._on_close_request)
        app.connect("shutdown", self._on_shutdown)

        self._net_thread = threading.Thread(
            target=self._network_loop, name="riva-ui-net", daemon=True
        )
        self._net_thread.start()

        shot_path = os.environ.get("RIVA_UI_SCREENSHOT")
        if shot_path:
            try:
                delay = int(os.environ.get("RIVA_UI_SCREENSHOT_DELAY", "1400"))
            except ValueError:
                delay = 1400
            GLib.timeout_add(delay, self._debug_screenshot, shot_path)

    # -- construction ------------------------------------------------------
    def _install_css(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=self.cfg.name))
        menu = Gio.Menu()
        menu.append("Clear conversation", "app.clear")
        menu.append("About Riva", "app.about")
        menu.append("Quit", "app.quit")
        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_menu_model(menu)
        menu_button.set_tooltip_text("Menu")
        menu_button.set_primary(True)
        header.pack_end(menu_button)
        toolbar.add_top_bar(header)

        # ---- content -----------------------------------------------------
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_start(18)
        content.set_margin_end(18)
        content.set_margin_top(4)
        content.set_margin_bottom(16)

        # hero: logo + status pill
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero.add_css_class("hero")
        logo_path = self.cfg.logo_path
        if logo_path.is_file():
            picture = Gtk.Picture.new_for_filename(str(logo_path))
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_size_request(104, 104)
            picture.set_halign(Gtk.Align.CENTER)
            self.logo = picture
            hero.append(picture)
        else:
            self.logo = None
        pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        pill.add_css_class("status-pill")
        pill.set_halign(Gtk.Align.CENTER)
        self.dot = Gtk.Box()
        self.dot.add_css_class("dot")
        self.dot.add_css_class("dot-disconnected")
        self.dot.set_valign(Gtk.Align.CENTER)
        self.status_label = Gtk.Label(label="Connecting…")
        self.status_label.add_css_class("status-label")
        pill.append(self.dot)
        pill.append(self.status_label)
        hero.append(pill)
        content.append(hero)

        # transcript
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.add_css_class("transcript")
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_min_content_height(260)
        self.listbox = Gtk.ListBox()
        self.listbox.add_css_class("transcript-list")
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.set_valign(Gtk.Align.START)
        self.listbox.set_margin_top(14)
        self.listbox.set_margin_bottom(14)
        self.listbox.set_margin_start(12)
        self.listbox.set_margin_end(12)
        self.scrolled.set_child(self.listbox)
        content.append(self.scrolled)
        self._show_placeholder()

        # composer
        composer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.entry = Gtk.Entry()
        self.entry.add_css_class("composer-entry")
        self.entry.set_placeholder_text("Write to Riva…")
        self.entry.set_hexpand(True)
        self.entry.connect("activate", self._on_entry_activate)
        self.send_button = Gtk.Button(label="Send")
        self.send_button.add_css_class("send-button")
        self.send_button.add_css_class("suggested-action")
        self.send_button.connect("clicked", self._on_entry_activate)
        composer.append(self.entry)
        composer.append(self.send_button)
        content.append(composer)

        # controls
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        controls.set_halign(Gtk.Align.CENTER)
        self.listen_button = Gtk.ToggleButton()
        self.listen_button.add_css_class("control-button")
        self.listen_button.set_child(_icon_button_content("audio-input-microphone-symbolic", "Listen"))
        self.listen_button.set_tooltip_text("Listen for “Hey Riva” with the microphone")
        self.listen_button.connect("toggled", self._on_listen_toggled)
        self.actions_button = Gtk.ToggleButton()
        self.actions_button.add_css_class("control-button")
        self.actions_button.set_child(_icon_button_content("system-run-symbolic", "Actions"))
        self.actions_button.set_tooltip_text(
            "Let Riva open apps, change volume or wallpaper, set timers and remember things"
        )
        self.actions_button.connect("toggled", self._on_actions_toggled)
        self.stop_button = Gtk.Button()
        self.stop_button.add_css_class("stop-button")
        self.stop_button.add_css_class("flat")
        self.stop_button.set_icon_name("media-playback-stop-symbolic")
        self.stop_button.set_tooltip_text("Interrupt Riva (Esc)")
        self.stop_button.connect("clicked", lambda *_: self._send({"type": "interrupt"}))
        self.stop_button.set_visible(False)
        controls.append(self.listen_button)
        controls.append(self.actions_button)
        controls.append(self.stop_button)
        content.append(controls)

        toolbar.set_content(content)

        self.toast = Adw.ToastOverlay()
        self.toast.set_child(toolbar)
        self.set_content(self.toast)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key)

    # -- development helper ------------------------------------------------
    def _debug_screenshot(self, path: str) -> bool:
        """Render this window to a PNG without needing a screen-capture portal."""
        try:
            import gi as _gi

            try:
                _gi.require_version("Graphene", "1.0")
            except ValueError:
                pass
            from gi.repository import Graphene

            widget = self.get_content()
            width, height = widget.get_width(), widget.get_height()
            paintable = Gtk.WidgetPaintable.new(widget)
            snapshot = Gtk.Snapshot.new()
            paintable.snapshot(snapshot, width, height)
            node = snapshot.to_node()
            native = self.get_native()
            renderer = native.get_renderer() if native is not None else None
            if renderer is None or node is None:
                raise RuntimeError("no renderer or scene graph")
            rect = Graphene.Rect()
            rect.init(0, 0, width, height)
            texture = renderer.render_texture(node, rect)
            texture.save_to_png(path)
            Path(path).with_suffix(".ok").write_text("ok", encoding="utf-8")
        except Exception as exc:
            try:
                Path(path).with_suffix(".err").write_text(repr(exc), encoding="utf-8")
            except OSError:
                pass
        if os.environ.get("RIVA_UI_QUIT_AFTER_SHOT") == "1":
            self.app.quit()
        return False

    # -- transcript helpers ------------------------------------------------
    def _scroll_bottom(self) -> None:
        def _do() -> bool:
            adj = self.scrolled.get_vadjustment()
            adj.set_value(adj.get_upper() - adj.get_page_size())
            return False

        GLib.idle_add(_do)

    def _show_placeholder(self) -> None:
        if self._placeholder_row is not None:
            return
        label = Gtk.Label()
        label.add_css_class("placeholder")
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_justify(Gtk.Justification.CENTER)
        label.set_max_width_chars(34)
        label.set_text(f"Say “Hey {self.cfg.name}” or write below.")
        label.set_margin_top(36)
        label.set_margin_bottom(12)
        label.set_halign(Gtk.Align.CENTER)
        row = Gtk.ListBoxRow()
        row.set_activatable(False)
        row.set_selectable(False)
        row.set_focusable(False)
        row.set_child(label)
        self.listbox.append(row)
        self._placeholder_row = row

    def _drop_placeholder(self) -> None:
        if self._placeholder_row is not None:
            self.listbox.remove(self._placeholder_row)
            self._placeholder_row = None

    def _append_row(self, child: Gtk.Widget) -> None:
        self._drop_placeholder()
        row = Gtk.ListBoxRow()
        row.set_activatable(False)
        row.set_selectable(False)
        row.set_focusable(False)
        row.set_child(child)
        self.listbox.append(row)
        self._scroll_bottom()

    def _bubble(self, text: str, who: str) -> Gtk.Label:
        label = Gtk.Label()
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(42)
        label.set_xalign(0.0 if who == "riva" else 1.0)
        label.set_halign(Gtk.Align.START if who == "riva" else Gtk.Align.END)
        label.add_css_class("bubble-riva" if who == "riva" else "bubble-user")
        label.set_text(text)
        return label

    def _add_message(self, who: str, text: str) -> None:
        if not text.strip():
            return
        self._append_row(self._bubble(text, who))

    def _add_tool_line(self, text: str, ok: bool = True) -> None:
        if not text.strip():
            return
        label = Gtk.Label(label=text)
        label.add_css_class("tool-line")
        if not ok:
            label.add_css_class("tool-line-error")
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(52)
        label.set_justify(Gtk.Justification.CENTER)
        label.set_halign(Gtk.Align.CENTER)
        self._append_row(label)

    def _rebuild_transcript(self, entries: list[dict[str, Any]]) -> None:
        while True:
            row = self.listbox.get_row_at_index(0)
            if row is None:
                break
            self.listbox.remove(row)
        self._placeholder_row = None
        self._stream_label = None
        self._stream_text = ""
        for entry in entries:
            self._add_message(str(entry.get("who", "riva")), str(entry.get("text", "")))
        if self._placeholder_row is None and self.listbox.get_row_at_index(0) is None:
            self._show_placeholder()
        self._scroll_bottom()

    def _clear_transcript(self) -> None:
        self._rebuild_transcript([])

    # -- status ------------------------------------------------------------
    def _set_state(self, state: str) -> None:
        if state not in STATE_LABELS:
            state = "disconnected"
        self._state = state
        text = STATE_LABELS[state].format(name=self.cfg.name)
        self.status_label.set_text(text)
        for cls in list(self.dot.get_css_classes()):
            if cls.startswith("dot-"):
                self.dot.remove_css_class(cls)
        self.dot.add_css_class(f"dot-{state}")
        busy = state in ("thinking", "speaking")
        self.stop_button.set_visible(busy)
        # While connected, show controls in an honest state.
        self._sync_controls()

    def _sync_controls(self) -> None:
        self._updating_controls = True
        try:
            self.listen_button.set_active(bool(self._mic_enabled))
            self.actions_button.set_active(bool(self._actions_enabled))
            self.entry.set_sensitive(self._sock is not None)
            self.send_button.set_sensitive(self._sock is not None)
        finally:
            self._updating_controls = False

    def _show_toast(self, message: str) -> None:
        text = " ".join(str(message).split())
        if len(text) > 180:
            text = text[:177].rstrip() + "…"
        toast = Adw.Toast.new(text or "Something went wrong.")
        toast.set_timeout(4)
        self.toast.add_toast(toast)

    def _tick(self) -> bool:
        self._phase += 0.085
        active = self._state in ACTIVE_STATES
        if active:
            pulse = 0.5 + 0.5 * math.sin(self._phase)
            self.dot.set_opacity(0.55 + 0.45 * pulse)
            if self.logo is not None:
                self.logo.set_opacity(0.94 + 0.06 * pulse)
        else:
            self.dot.set_opacity(0.8)
            if self.logo is not None:
                self.logo.set_opacity(0.96)
        return True

    # -- network -----------------------------------------------------------
    def _network_loop(self) -> None:
        first = True
        while not self._stop.is_set():
            try:
                sock = connect_socket(self.cfg, timeout=1.5)
            except OSError:
                GLib.idle_add(self._on_disconnected)
                if first:
                    first = False
                    try:
                        ensure_daemon(self.cfg, wait=6.0)
                    except Exception:
                        pass
                self._stop.wait(0.4)
                continue
            first = False
            sock.settimeout(None)
            with self._sock_lock:
                self._sock = sock
            buf = b""
            try:
                while not self._stop.is_set():
                    chunk = sock.recv(8192)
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
                            GLib.idle_add(self._handle_event, msg)
            except OSError:
                pass
            finally:
                with self._sock_lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except OSError:
                    pass
            GLib.idle_add(self._on_disconnected)
            self._stop.wait(0.4)

    def _on_disconnected(self) -> bool:
        self._set_state("disconnected")
        return False

    def _send(self, obj: dict[str, Any]) -> bool:
        with self._sock_lock:
            sock = self._sock
            if sock is None:
                return False
            try:
                send_message(sock, obj)
                return True
            except OSError:
                return False

    def _handle_event(self, msg: dict[str, Any]) -> bool:
        kind = msg.get("type")
        if kind == "hello":
            self._mic_enabled = bool(msg.get("mic_enabled", False))
            self._actions_enabled = bool(msg.get("actions_enabled", True))
            self._rebuild_transcript(list(msg.get("transcript") or []))
            self._set_state(str(msg.get("state", "standby")))
        elif kind == "state":
            self._set_state(str(msg.get("state", "standby")))
        elif kind == "settings":
            self._mic_enabled = bool(msg.get("mic_enabled", False))
            self._actions_enabled = bool(msg.get("actions_enabled", True))
            self._sync_controls()
        elif kind == "user":
            self._add_message("user", str(msg.get("text", "")))
        elif kind == "assistant_start":
            self._stream_text = ""
            self._stream_label = self._bubble("", "riva")
            self._append_row(self._stream_label)
        elif kind == "assistant_delta":
            text = str(msg.get("text", ""))
            if self._stream_label is None:
                self._stream_label = self._bubble("", "riva")
                self._append_row(self._stream_label)
            self._stream_text += text
            self._stream_label.set_text(self._stream_text)
            self._scroll_bottom()
        elif kind == "assistant_final":
            text = str(msg.get("text", ""))
            if self._stream_label is not None:
                self._stream_label.set_text(text)
                self._stream_label = None
                self._stream_text = ""
                self._scroll_bottom()
            elif text.strip():
                self._add_message("riva", text)
        elif kind == "tool":
            self._add_tool_line(str(msg.get("message", "")), bool(msg.get("ok", True)))
        elif kind == "error":
            self._show_toast(str(msg.get("message", "Something went wrong.")))
        elif kind == "cleared":
            self._clear_transcript()
        return False

    # -- user controls -----------------------------------------------------
    def _on_entry_activate(self, *_args: Any) -> None:
        text = self.entry.get_text().strip()
        if not text:
            return
        if self._sock is None:
            self._show_toast("Still connecting to Riva…")
            return
        if self._send({"type": "say", "text": text}):
            self.entry.set_text("")
        else:
            self._show_toast("Lost connection to Riva.")

    def _on_listen_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_controls:
            return
        enabled = button.get_active()
        if not self._send({"type": "set_mic", "enabled": enabled}):
            self._show_toast("Riva is not connected.")
            self._sync_controls()

    def _on_actions_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_controls:
            return
        enabled = button.get_active()
        if not self._send({"type": "set_actions", "enabled": enabled}):
            self._show_toast("Riva is not connected.")
            self._sync_controls()

    def _on_key_pressed(
        self, _controller: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: int
    ) -> bool:
        if keyval == Gdk.KEY_Escape and self._state in ("thinking", "speaking"):
            self._send({"type": "interrupt"})
            return True
        return False

    def _on_close_request(self, *_args: Any) -> bool:
        if not self._closed_notified and self._mic_enabled and self._state != "paused":
            self._closed_notified = True
            try:
                subprocess.Popen(
                    [
                        "notify-send", "-a", self.cfg.name, "-i", "riva",
                        self.cfg.name,
                        f"Still listening for “Hey {self.cfg.name}” in the background. Open Riva again to see the chat.",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=gui_env(),
                    start_new_session=True,
                )
            except Exception:
                pass
        return False

    def _on_shutdown(self, *_args: Any) -> None:
        self._stop.set()
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class RivaUI(Adw.Application):
    def __init__(self, cfg: Config):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.cfg = cfg
        GLib.set_application_name(cfg.name)
        GLib.set_prgname(APP_ID)

    def do_activate(self) -> None:
        window = self.get_active_window()
        if window is None:
            window = RivaWindow(self, self.cfg)
            self._install_actions()
        window.present()

    def _install_actions(self) -> None:
        if self.lookup_action("about") is not None:
            return
        for name, handler in (
            ("about", self._about),
            ("clear", self._clear),
            ("quit", lambda *_: self.quit()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)

    def _about(self, *_args: Any) -> None:
        window = self.get_active_window()
        dialog = Adw.AboutDialog(
            application_name=self.cfg.name,
            application_icon="riva",
            developer_name="Riva contributors",
            version=__version__,
            comments=(
                "A warm voice companion for Linux. Riva listens, talks and lends a hand "
                "using the local models served by BlackRiver Launcher."
            ),
            license_type=Gtk.License.MIT_X11,
            copyright="© 2026 Riva contributors",
        )
        dialog.present(window)

    def _clear(self, *_args: Any) -> None:
        window = self.get_active_window()
        if isinstance(window, RivaWindow):
            if not window._send({"type": "clear_history"}):
                window._show_toast("Riva is not connected.")


def main(argv: list[str] | None = None) -> int:
    cfg = Config.from_env()
    app = RivaUI(cfg)
    return app.run(argv if argv is not None else [])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[:1]))
