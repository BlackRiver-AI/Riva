"""Virtual mouse and keyboard Riva can use to operate the desktop.

The events are injected through a temporary ``/dev/uinput`` device created with
``evdev``. Each action opens the device, performs a short gesture and removes
the device again, so nothing stays registered when Riva is idle. No shell or
system daemon is involved; the user needs read/write access to ``/dev/uinput``
(which udev grants on this machine through the seat ACL).
"""

from __future__ import annotations

import re
import subprocess
import time
import unicodedata
from functools import lru_cache

VENDOR = 0x1D6B  # Linux Foundation
_POINTER_PRODUCT = 0x1041
_KEYBOARD_PRODUCT = 0x1042


class PointerError(RuntimeError):
    """Raised when the virtual input device cannot be used."""


# ---------------------------------------------------------------------------
# screen geometry
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def screen_size() -> tuple[int, int]:
    """Logical size of the X/Wayland desktop (the space uinput maps into)."""
    try:
        proc = subprocess.run(
            ["xrandr", "--current"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
        match = re.search(r"current\s+(\d+)\s*x\s*(\d+)", proc.stdout or "")
        if match:
            width, height = int(match.group(1)), int(match.group(2))
            if width > 0 and height > 0:
                return width, height
    except (OSError, subprocess.SubprocessError):
        pass
    return 1920, 1200


# ---------------------------------------------------------------------------
# evdev imports (lazy so Riva starts fast)
# ---------------------------------------------------------------------------


def _evdev():
    try:
        from evdev import AbsInfo, UInput, ecodes as e
    except Exception as exc:  # pragma: no cover - depends on the host
        raise PointerError(f"evdev is not available ({exc})") from exc
    return AbsInfo, UInput, e


def _open_error(exc: Exception) -> PointerError:
    return PointerError(
        "I cannot use the virtual mouse/keyboard because /dev/uinput is not "
        f"writable ({exc})."
    )


# ---------------------------------------------------------------------------
# pointer
# ---------------------------------------------------------------------------


_BUTTONS = {"left": "BTN_LEFT", "right": "BTN_RIGHT", "middle": "BTN_MIDDLE"}


def _clamp(value: int, low: int, high: int) -> int:
    return low if value < low else high if value > high else value


def _abs_coords(
    x: float,
    y: float,
    *,
    shot_size: tuple[int, int] | None,
    screen: tuple[int, int] | None,
) -> tuple[int, int, int, int]:
    dev_w, dev_h = screen or screen_size()
    dev_w = max(2, dev_w)
    dev_h = max(2, dev_h)
    if shot_size:
        sw, sh = shot_size
        ax = int(round(x * (dev_w - 1) / max(1, sw - 1)))
        ay = int(round(y * (dev_h - 1) / max(1, sh - 1)))
    else:
        ax = int(round(x))
        ay = int(round(y))
    return _clamp(ax, 0, dev_w - 1), _clamp(ay, 0, dev_h - 1), dev_w, dev_h


def _open_pointer(ax: int, ay: int, dev_w: int, dev_h: int):
    """Create the absolute virtual pointer and glide it to (ax, ay)."""
    AbsInfo, UInput, e = _evdev()
    cap = {
        e.EV_ABS: [
            (e.ABS_X, AbsInfo(value=0, min=0, max=dev_w - 1, fuzz=0, flat=0, resolution=0)),
            (e.ABS_Y, AbsInfo(value=0, min=0, max=dev_h - 1, fuzz=0, flat=0, resolution=0)),
        ],
        e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
        e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
    }
    try:
        ui = UInput(
            cap,
            name="Riva Virtual Pointer",
            bustype=e.BUS_USB,
            vendor=VENDOR,
            product=_POINTER_PRODUCT,
            version=1,
            input_props=[e.INPUT_PROP_POINTER],
        )
    except Exception as exc:
        raise _open_error(exc) from exc
    try:
        time.sleep(0.12)
        # Glide to the target so the compositor sees a normal pointer motion.
        steps = 6
        for step in range(1, steps + 1):
            ui.write(e.EV_ABS, e.ABS_X, int(round(ax * step / steps)))
            ui.write(e.EV_ABS, e.ABS_Y, int(round(ay * step / steps)))
            ui.syn()
            time.sleep(0.012)
        time.sleep(0.09)
    except Exception:
        ui.close()
        raise
    return ui, e


def move_to(
    x: float,
    y: float,
    *,
    shot_size: tuple[int, int] | None = None,
    screen: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Move the pointer to (x, y) without clicking; same coordinates as click_at."""
    ax, ay, dev_w, dev_h = _abs_coords(x, y, shot_size=shot_size, screen=screen)
    ui, _e = _open_pointer(ax, ay, dev_w, dev_h)
    try:
        time.sleep(0.10)
    finally:
        ui.close()
    return ax, ay


def move_percent(x_percent: float, y_percent: float) -> tuple[int, int]:
    """Move the pointer to percentages (0-100) of the screen without clicking."""
    dev_w, dev_h = screen_size()
    ax = int(round(_clamp_float(x_percent) / 100.0 * (dev_w - 1)))
    ay = int(round(_clamp_float(y_percent) / 100.0 * (dev_h - 1)))
    move_to(ax, ay, screen=(dev_w, dev_h))
    return ax, ay


def click_at(
    x: float,
    y: float,
    *,
    shot_size: tuple[int, int] | None = None,
    screen: tuple[int, int] | None = None,
    button: str = "left",
    count: int = 1,
) -> tuple[int, int]:
    """Click at (x, y) given in screenshot pixels (if shot_size) or device px.

    Returns the device coordinates that were clicked.
    """
    if button not in _BUTTONS:
        raise PointerError("Unknown mouse button.")
    ax, ay, dev_w, dev_h = _abs_coords(x, y, shot_size=shot_size, screen=screen)
    ui, e = _open_pointer(ax, ay, dev_w, dev_h)
    try:
        btn = getattr(e, _BUTTONS[button])
        for i in range(max(1, count)):
            ui.write(e.EV_KEY, btn, 1)
            ui.syn()
            time.sleep(0.06)
            ui.write(e.EV_KEY, btn, 0)
            ui.syn()
            if i + 1 < count:
                time.sleep(0.08)
        time.sleep(0.10)
    finally:
        ui.close()
    return ax, ay


def click_percent(
    x_percent: float, y_percent: float, *, button: str = "left", count: int = 1
) -> tuple[int, int]:
    """Click at percentages (0-100) of the screen."""
    x_percent = _clamp_float(x_percent)
    y_percent = _clamp_float(y_percent)
    dev_w, dev_h = screen_size()
    ax = int(round(x_percent / 100.0 * (dev_w - 1)))
    ay = int(round(y_percent / 100.0 * (dev_h - 1)))
    click_at(ax, ay, screen=(dev_w, dev_h), button=button, count=count)
    return ax, ay


def _clamp_float(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def scroll(direction: str, amount: int = 3) -> None:
    """Scroll at the current pointer location using wheel events."""
    _, UInput, e = _evdev()
    amount = max(1, min(30, int(amount)))
    direction = direction.casefold().strip()
    if direction in ("up", "down"):
        # evdev: REL_WHEEL +1 scrolls the content down (adjustment increases).
        axis, sign = e.REL_WHEEL, -1 if direction == "up" else 1
    elif direction in ("left", "right"):
        axis, sign = e.REL_HWHEEL, -1 if direction == "left" else 1
    else:
        raise PointerError("Scroll direction must be up, down, left or right.")
    cap = {
        e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL],
        e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
    }
    try:
        ui = UInput(
            cap,
            name="Riva Virtual Wheel",
            bustype=e.BUS_USB,
            vendor=VENDOR,
            product=_POINTER_PRODUCT + 10,
            version=1,
            input_props=[e.INPUT_PROP_POINTER],
        )
    except Exception as exc:
        raise _open_error(exc) from exc
    try:
        time.sleep(0.15)
        for _ in range(amount):
            ui.write(e.EV_REL, axis, sign)
            ui.syn()
            time.sleep(0.035)
        time.sleep(0.12)
    finally:
        ui.close()


# ---------------------------------------------------------------------------
# keyboard
# ---------------------------------------------------------------------------

_SHIFT_SYMBOLS = {
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
    "_": "-",
    "+": "=",
    "{": "[",
    "}": "]",
    "|": "\\",
    ":": ";",
    '"': "'",
    "<": ",",
    ">": ".",
    "?": "/",
    "~": "`",
}

_PUNCT_KEYS = {
    "-": "KEY_MINUS",
    "=": "KEY_EQUAL",
    "[": "KEY_LEFTBRACE",
    "]": "KEY_RIGHTBRACE",
    "\\": "KEY_BACKSLASH",
    ";": "KEY_SEMICOLON",
    "'": "KEY_APOSTROPHE",
    "`": "KEY_GRAVE",
    ",": "KEY_COMMA",
    ".": "KEY_DOT",
    "/": "KEY_SLASH",
    " ": "KEY_SPACE",
    "\n": "KEY_ENTER",
    "\r": "KEY_ENTER",
    "\t": "KEY_TAB",
}

_NAV_KEYS = {
    "enter": "KEY_ENTER",
    "return": "KEY_ENTER",
    "esc": "KEY_ESC",
    "escape": "KEY_ESC",
    "tab": "KEY_TAB",
    "space": "KEY_SPACE",
    "backspace": "KEY_BACKSPACE",
    "delete": "KEY_DELETE",
    "del": "KEY_DELETE",
    "insert": "KEY_INSERT",
    "ins": "KEY_INSERT",
    "home": "KEY_HOME",
    "end": "KEY_END",
    "pageup": "KEY_PAGEUP",
    "pgup": "KEY_PAGEUP",
    "pagedown": "KEY_PAGEDOWN",
    "pgdn": "KEY_PAGEDOWN",
    "up": "KEY_UP",
    "down": "KEY_DOWN",
    "left": "KEY_LEFT",
    "right": "KEY_RIGHT",
    "menu": "KEY_COMPOSE",
    "print": "KEY_SYSRQ",
    "minus": "KEY_MINUS",
    "equal": "KEY_EQUAL",
    "comma": "KEY_COMMA",
    "period": "KEY_DOT",
    "dot": "KEY_DOT",
    "slash": "KEY_SLASH",
    "backslash": "KEY_BACKSLASH",
    "semicolon": "KEY_SEMICOLON",
    "apostrophe": "KEY_APOSTROPHE",
    "grave": "KEY_GRAVE",
    "bracketleft": "KEY_LEFTBRACE",
    "bracketright": "KEY_RIGHTBRACE",
}

_MODIFIERS = {
    "ctrl": "KEY_LEFTCTRL",
    "control": "KEY_LEFTCTRL",
    "shift": "KEY_LEFTSHIFT",
    "alt": "KEY_LEFTALT",
    "option": "KEY_LEFTALT",
    "super": "KEY_LEFTMETA",
    "meta": "KEY_LEFTMETA",
    "win": "KEY_LEFTMETA",
    "cmd": "KEY_LEFTMETA",
    "capslock": "KEY_CAPSLOCK",
}

_MOD_ORDER = ["KEY_LEFTCTRL", "KEY_LEFTSHIFT", "KEY_LEFTALT", "KEY_LEFTMETA"]


def _ecode(e, name: str) -> int:
    code = getattr(e, name, None)
    if code is None:
        raise PointerError(f"Unsupported key {name}.")
    return code


def _char_key(ch: str, e) -> tuple[int, bool] | None:
    """Return (evdev keycode, needs_shift) for one ASCII character."""
    if "a" <= ch <= "z":
        return _ecode(e, "KEY_" + ch.upper()), False
    if "A" <= ch <= "Z":
        return _ecode(e, "KEY_" + ch), True
    if "0" <= ch <= "9":
        return _ecode(e, "KEY_" + ch), False
    if ch in _SHIFT_SYMBOLS:
        return _char_key(_SHIFT_SYMBOLS[ch], e)[0], True
    if ch in _PUNCT_KEYS:
        return _ecode(e, _PUNCT_KEYS[ch]), False
    return None


def _normalize_text(text: str) -> str:
    """Make text typable on a US keyboard (plain ASCII, accents folded)."""
    replacements = {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2026": "...",
        "\u00a0": " ",
        "\u0153": "oe",
        "\u0152": "OE",
        "\u00e6": "ae",
        "\u00c6": "AE",
        "\u00df": "ss",
        "\u00ab": '"',
        "\u00bb": '"',
        "\u20ac": "EUR",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKD", text)
    out: list[str] = []
    for ch in text:
        if unicodedata.combining(ch):
            continue
        if ch in ("\n", "\t", "\r") or 32 <= ord(ch) < 127:
            out.append(ch)
    return "".join(out)


def _all_keycodes(e) -> list[int]:
    names = set(_MODIFIERS.values()) | set(_NAV_KEYS.values())
    names |= {f"KEY_{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    names |= {f"KEY_{d}" for d in "0123456789"}
    names |= {
        "KEY_MINUS",
        "KEY_EQUAL",
        "KEY_LEFTBRACE",
        "KEY_RIGHTBRACE",
        "KEY_BACKSLASH",
        "KEY_SEMICOLON",
        "KEY_APOSTROPHE",
        "KEY_GRAVE",
        "KEY_COMMA",
        "KEY_DOT",
        "KEY_SLASH",
        "KEY_SPACE",
        "KEY_LEFTCTRL",
        "KEY_LEFTSHIFT",
        "KEY_LEFTALT",
        "KEY_LEFTMETA",
    }
    names |= {f"KEY_F{i}" for i in range(1, 13)}
    return sorted({getattr(e, n) for n in names if hasattr(e, n)})


def _keyboard(e, name: str):
    _, UInput, _e = _evdev()
    cap = {e.EV_KEY: _all_keycodes(e)}
    try:
        ui = UInput(
            cap,
            name=name,
            bustype=e.BUS_USB,
            vendor=VENDOR,
            product=_KEYBOARD_PRODUCT,
            version=1,
        )
    except Exception as exc:
        raise _open_error(exc) from exc
    time.sleep(0.15)
    return ui


def _tap(ui, e, keycode: int, hold: float = 0.014, after: float = 0.014) -> None:
    ui.write(e.EV_KEY, keycode, 1)
    ui.syn()
    time.sleep(hold)
    ui.write(e.EV_KEY, keycode, 0)
    ui.syn()
    time.sleep(after)


def type_text(text: str) -> str:
    """Type plain ASCII text into the focused window; returns what was typed."""
    clean = _normalize_text(text or "")
    if not clean:
        raise PointerError("There is nothing typable in that text.")
    if len(clean) > 500:
        clean = clean[:500]
    _, UInput, e = _evdev()
    ui = _keyboard(e, "Riva Virtual Keyboard")
    typed: list[str] = []
    try:
        shift = _ecode(e, "KEY_LEFTSHIFT")
        for ch in clean:
            found = _char_key(ch, e)
            if found is None:
                continue
            key, needs_shift = found
            if needs_shift:
                ui.write(e.EV_KEY, shift, 1)
                ui.syn()
            _tap(ui, e, key, hold=0.012, after=0.012)
            if needs_shift:
                ui.write(e.EV_KEY, shift, 0)
                ui.syn()
                time.sleep(0.012)
            typed.append(ch)
        time.sleep(0.12)
    finally:
        ui.close()
    return "".join(typed)


def _resolve_token(token: str, e) -> tuple[int, bool, bool]:
    """Return (keycode, needs_shift, is_modifier) for a key token."""
    low = token.casefold().strip()
    if low in _MODIFIERS:
        return _ecode(e, _MODIFIERS[low]), False, True
    if low in _NAV_KEYS:
        return _ecode(e, _NAV_KEYS[low]), False, False
    if re.fullmatch(r"f([1-9]|1[0-2])", low):
        return _ecode(e, "KEY_F" + low[1:]), False, False
    if len(token) == 1:
        found = _char_key(token, e)
        if found:
            return found[0], found[1], False
    if len(low) == 1:
        found = _char_key(low, e)
        if found:
            return found[0], found[1], False
    raise PointerError(f"I don't know the key “{token}”.")


def press_key(spec: str) -> str:
    """Press a key or key combination such as Enter, Escape or ctrl+l."""
    spec = (spec or "").strip()
    if not spec:
        raise PointerError("Tell me which key to press.")
    tokens = [t for t in re.split(r"\s*\+\s*|\s+", spec) if t]
    if not tokens:
        raise PointerError("Tell me which key to press.")
    _, UInput, e = _evdev()
    mods: list[int] = []
    key: int | None = None
    for token in tokens:
        code, needs_shift, is_mod = _resolve_token(token, e)
        if is_mod:
            if code not in mods:
                mods.append(code)
        elif needs_shift:
            shift = _ecode(e, "KEY_LEFTSHIFT")
            if shift not in mods:
                mods.append(shift)
            key = code
        else:
            key = code
    if key is None:
        # Only modifiers were given: tap the last one (e.g. "super" opens overview).
        key = mods.pop()
        mods = []
    ordered = [m for m in _MOD_ORDER if m in mods] + [m for m in mods if m not in _MOD_ORDER]
    ui = _keyboard(e, "Riva Virtual Keyboard")
    try:
        for mod in ordered:
            ui.write(e.EV_KEY, mod, 1)
        if ordered:
            ui.syn()
            time.sleep(0.02)
        _tap(ui, e, key, hold=0.025, after=0.02)
        for mod in reversed(ordered):
            ui.write(e.EV_KEY, mod, 0)
        if ordered:
            ui.syn()
        time.sleep(0.12)
    finally:
        ui.close()
    return "+".join([t.casefold() for t in tokens])
