"""Look at the screen: portal screenshot + lightweight local OCR.

Screenshots go through the desktop's standard ``org.freedesktop.portal.Screenshot``
interface (no extra permissions, works under Wayland). The temporary picture is
moved into Riva's cache and read with RapidOCR (ONNX, CPU). Text lines are
returned with bounding boxes so Riva can click on visible words.
"""

from __future__ import annotations

import os
import re
import shutil
import unicodedata
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path

CACHE_PATH = Path.home() / ".cache" / "riva" / "screen.png"


class ScreenError(RuntimeError):
    """Raised when the screen cannot be captured or read."""


@dataclass
class OcrItem:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    score: float

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def height(self) -> float:
        return max(1.0, self.y1 - self.y0)


def _ensure_env() -> None:
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")


def capture_screen(timeout: float = 12.0) -> Path:
    """Take a screenshot through the desktop portal and return the PNG path."""
    _ensure_env()
    try:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib
    except Exception as exc:  # pragma: no cover - host dependent
        raise ScreenError(f"GIO is not available for screenshots ({exc})") from exc

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as exc:
        raise ScreenError(f"cannot reach the session bus ({exc})") from exc

    token = "riva" + uuid.uuid4().hex[:10]
    own = bus.get_unique_name() or ":1.0"
    sender = own.lstrip(":").replace(".", "_")
    expected = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    state: dict[str, object] = {"handle": expected}

    def on_response(conn, sender_name, path, iface, signal_name, params):
        if path != state.get("handle"):
            return
        try:
            code, results = params.unpack()
        except Exception:
            return
        state["code"] = code
        state["results"] = results
        loop.quit()

    loop = GLib.MainLoop()
    sub = bus.signal_subscribe(
        None,
        "org.freedesktop.portal.Request",
        "Response",
        None,
        None,
        Gio.DBusSignalFlags.NONE,
        on_response,
    )
    timed_out = {"value": False}

    def on_timeout():
        timed_out["value"] = True
        loop.quit()
        return False

    timeout_id = GLib.timeout_add_seconds(max(1, int(round(timeout))), on_timeout)
    try:
        options = {
            "handle_token": GLib.Variant("s", token),
            "interactive": GLib.Variant("b", False),
        }
        try:
            ret = bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.Screenshot",
                "Screenshot",
                GLib.Variant("(sa{sv})", ("", options)),
                None,
                Gio.DBusCallFlags.NONE,
                6000,
                None,
            )
        except Exception as exc:
            raise ScreenError(f"the screenshot portal refused the request ({exc})") from exc
        handle = ret.unpack()[0] if ret is not None else ""
        if handle:
            state["handle"] = handle
        loop.run()
    finally:
        GLib.source_remove(timeout_id)
        bus.signal_unsubscribe(sub)

    if timed_out["value"] or "code" not in state:
        raise ScreenError("the screenshot took too long to arrive.")
    code = state.get("code")
    if code != 0:
        raise ScreenError("the screenshot request was cancelled or refused.")
    results = state.get("results") or {}
    uri = results.get("uri") if isinstance(results, dict) else None
    if not uri:
        raise ScreenError("the screenshot portal did not return a file.")
    parsed = urllib.parse.urlparse(str(uri))
    if parsed.scheme != "file":
        raise ScreenError("the screenshot portal returned an unexpected location.")
    source = Path(urllib.parse.unquote(parsed.path))
    if not source.exists():
        raise ScreenError("the screenshot file is missing.")

    # Keep the generated screenshot inside Riva's cache rather than Pictures.
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        if source.resolve() != CACHE_PATH.resolve():
            shutil.move(str(source), str(CACHE_PATH))
    except Exception:
        try:
            shutil.copyfile(source, CACHE_PATH)
            source.unlink(missing_ok=True)
        except Exception as exc:
            raise ScreenError(f"could not save the screenshot ({exc})") from exc
    return CACHE_PATH


_OCR_ENGINE = None


def _engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as exc:  # pragma: no cover - optional dependency
            raise ScreenError(
                f"screen reading is not installed ({exc}); install rapidocr-onnxruntime"
            ) from exc
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def read_image(path: Path) -> list[OcrItem]:
    """Run OCR on an image and return recognised lines sorted for reading."""
    try:
        result, _elapsed = _engine()(str(path))
    except ScreenError:
        raise
    except Exception as exc:
        raise ScreenError(f"OCR failed ({exc})") from exc
    items: list[OcrItem] = []
    for row in result or []:
        try:
            box, text, score = row[0], str(row[1]).strip(), float(row[2])
        except Exception:
            continue
        if not text or score < 0.35:
            continue
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except Exception:
            continue
        item = OcrItem(text, min(xs), min(ys), max(xs), max(ys), score)
        if item.x1 - item.x0 < 2 or item.y1 - item.y0 < 2:
            continue
        items.append(item)
    return _reading_order(items)


def _reading_order(items: list[OcrItem]) -> list[OcrItem]:
    rows: list[dict[str, object]] = []
    for item in sorted(items, key=lambda it: (it.cy, it.x0)):
        for row in rows:
            height = float(row["height"])  # type: ignore[arg-type]
            center = float(row["y"])  # type: ignore[arg-type]
            if abs(item.cy - center) <= max(10.0, 0.55 * min(item.height, height)):
                row["items"].append(item)  # type: ignore[union-attr]
                row_items = row["items"]
                row["y"] = sum(i.cy for i in row_items) / len(row_items)  # type: ignore[union-attr]
                row["height"] = min(height, item.height)
                break
        else:
            rows.append({"y": item.cy, "height": item.height, "items": [item]})
    ordered: list[OcrItem] = []
    for row in sorted(rows, key=lambda r: float(r["y"])):  # type: ignore[arg-type]
        ordered.extend(sorted(row["items"], key=lambda it: it.x0))  # type: ignore[arg-type]
    return ordered


def format_items(items: list[OcrItem], limit: int = 70) -> str:
    """Compact reading-order text list for the model."""
    lines: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = re.sub(r"\s+", " ", item.text).strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        lines.append(text)
        if len(lines) >= limit:
            break
    if not lines:
        return "(no readable text on screen)"
    suffix = "\n… more text on screen" if len(seen) > 0 and len(items) > limit else ""
    return "\n".join(lines) + suffix


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def find_text(items: list[OcrItem], target: str) -> OcrItem | None:
    """Best OCR line matching visible text the user asked to click."""
    query = _norm(target)
    if not query:
        return None
    q_tokens = query.split()
    total_len = sum(len(t) for t in q_tokens) or 1
    best: OcrItem | None = None
    best_score = 0.0
    for item in items:
        norm = _norm(item.text)
        if not norm:
            continue
        score = 0.0
        if query in norm:
            score = 10.0 + len(query) / max(len(norm), 1)
            if norm == query:
                score += 2.0
        else:
            n_tokens = set(norm.split())
            matched: list[str] = []
            for token in q_tokens:
                if token in n_tokens:
                    matched.append(token)
                elif len(token) >= 4 and any(
                    (len(n) >= 3 and (token in n or n in token)) for n in n_tokens
                ):
                    matched.append(token)
            if matched:
                coverage = sum(len(t) for t in matched) / total_len
                if len(matched) == len(q_tokens):
                    score = 6.0 + coverage
                elif coverage >= 0.6:
                    score = 4.0 + coverage
        if score > best_score:
            best, best_score = item, score
    if best is None or best_score <= 0.0:
        return None
    return best


def look() -> tuple[Path, int, int, list[OcrItem]]:
    """Capture the screen and OCR it. Returns (path, width, height, items)."""
    path = capture_screen()
    try:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
    except Exception as exc:
        raise ScreenError(f"could not read the screenshot ({exc})") from exc
    items = read_image(path)
    return path, width, height, items
