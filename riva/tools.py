"""Curated, safe actions Riva can take on the desktop.

Every action is a plain Python function with strict argument validation;
nothing is ever passed to a shell. The same functions are exposed to the
language model as OpenAI tool definitions and can be unit-tested offline.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import Config

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold()


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", _fold(text)) if w]


def gui_env() -> dict[str, str]:
    """Environment for desktop tools, even when started from a user service."""
    env = os.environ.copy()
    uid = os.getuid()
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    env.setdefault("XDG_RUNTIME_DIR", runtime)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    if "XDG_DATA_DIRS" not in env:
        env["XDG_DATA_DIRS"] = (
            f"{Path.home()}/.local/share:/usr/local/share:/usr/share"
        )
    return env


def apply_gui_env() -> None:
    """Fill missing desktop variables in this process (for GSettings, GIO...)."""
    for key, value in gui_env().items():
        if not os.environ.get(key):
            os.environ[key] = value


def _run(
    cmd: list[str], *, timeout: float = 10.0, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        env=env or gui_env(),
        check=False,
    )


def _short(text: str, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(text)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# installed applications
# ---------------------------------------------------------------------------

_APP_DIRS = (
    Path.home() / ".local/share/applications",
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
)


@dataclass
class AppEntry:
    desktop_id: str
    path: Path
    name: str
    names: tuple[str, ...]
    generic: str
    keywords: tuple[str, ...]
    exec_line: str
    score_hint: int = 0


def _parse_desktop(path: Path) -> AppEntry | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^\[Desktop Entry\]\s*$(.*?)(?=^\[|\Z)", raw, re.M | re.S)
    if not match:
        return None
    body = match.group(1)

    def get(key: str) -> str:
        m = re.search(rf"^{re.escape(key)}=(.*)$", body, re.M)
        return m.group(1).strip() if m else ""

    if get("Type") != "Application":
        return None
    if get("NoDisplay") == "true" or get("Hidden") == "true":
        return None
    name = get("Name")
    if not name:
        return None
    names = [name]
    for loc in ("fr", "en"):
        val = get(f"Name[{loc}]")
        if val and val not in names:
            names.append(val)
    generic = get("GenericName")
    generic_fr = get("GenericName[fr]")
    if generic_fr:
        generic = f"{generic} {generic_fr}".strip()
    keywords = tuple(k for k in get("Keywords").split(";") if k)
    exec_line = get("Exec")
    return AppEntry(
        desktop_id=path.name[: -len(".desktop")],
        path=path,
        name=name,
        names=tuple(names),
        generic=generic,
        keywords=keywords,
        exec_line=exec_line,
    )


# Friendly shortcuts for common requests whose desktop names are not obvious.
_APP_ALIASES: dict[str, str] = {
    "browser": "com.brave.Browser",
    "web browser": "com.brave.Browser",
    "internet": "com.brave.Browser",
    "web": "com.brave.Browser",
    "brave": "com.brave.Browser",
    "files": "org.gnome.Nautilus",
    "file manager": "org.gnome.Nautilus",
    "explorer": "org.gnome.Nautilus",
    "nautilus": "org.gnome.Nautilus",
    "calculator": "org.gnome.Calculator",
    "calc": "org.gnome.Calculator",
    "terminal": "org.gnome.Ptyxis",
    "console": "org.gnome.Ptyxis",
    "settings": "org.gnome.Settings",
    "system settings": "org.gnome.Settings",
    "text editor": "org.gnome.TextEditor",
    "editor": "org.gnome.TextEditor",
    "notes": "com.vixalien.sticky",
    "sticky notes": "com.vixalien.sticky",
    "music": "org.gnome.Rhythmbox3",
    "music player": "org.gnome.Rhythmbox3",
    "videos": "org.gnome.Showtime",
    "video player": "org.gnome.Showtime",
    "camera": "org.gnome.Snapshot",
    "images": "org.gnome.Loupe",
    "image viewer": "org.gnome.Loupe",
    "photos": "org.gnome.Loupe",
    "calendar": "org.gnome.Calendar",
    "clocks": "org.gnome.clocks",
    "software": "org.gnome.Software",
    "chatgpt": "chatgpt",
    "minecraft": "minecraft-launcher",
    "steam": "steam",
    "launcher": "blackriver-launcher",
    "blackriver": "blackriver-launcher",
    "workspace": "blackriver-workspace",
    "skyriver": "skyriver",
    "resources": "net.nokyan.Resources",
    "system monitor": "net.nokyan.Resources",
    "disks": "org.gnome.DiskUtility",
    "backups": "org.gnome.DejaDup",
    "logs": "org.gnome.Logs",
    "passwords": "org.gnome.seahorse.Application",
    "tweaks": "org.gnome.tweaks",
    "extension manager": "com.mattjakeman.ExtensionManager",
    "help": "org.gnome.Yelp",
    "unity hub": "unityhub",
}

_STOP = {"the", "a", "an", "app", "application", "program", "please", "open", "launch", "start", "my", "up", "me"}


class AppIndex:
    def __init__(self) -> None:
        self.entries: dict[str, AppEntry] = {}
        for directory in _APP_DIRS:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.desktop")):
                entry = _parse_desktop(path)
                if entry is None:
                    continue
                # User entries win; otherwise first seen (system before flatpak).
                self.entries.setdefault(entry.desktop_id, entry)
        # Some flatpak entries share ids with system ones; keep unique names map.
        self._exact: dict[str, str] = {}
        for entry in self.entries.values():
            for n in entry.names:
                self._exact.setdefault(_fold(n), entry.desktop_id)

    def candidates(self) -> list[str]:
        return sorted({e.name for e in self.entries.values()}, key=str.casefold)

    def resolve(self, query: str) -> AppEntry | None:
        raw = _fold(query).strip()
        if not raw:
            return None
        raw = re.sub(r"[.!?]+$", "", raw).strip()
        if raw in _APP_ALIASES and _APP_ALIASES[raw] in self.entries:
            return self.entries[_APP_ALIASES[raw]]
        if raw in self._exact:
            return self.entries[self._exact[raw]]
        # strip filler words
        qwords = [w for w in _words(raw) if w not in _STOP] or _words(raw)
        if not qwords:
            return None
        q = " ".join(qwords)
        if q in _APP_ALIASES and _APP_ALIASES[q] in self.entries:
            return self.entries[_APP_ALIASES[q]]

        best: tuple[float, AppEntry] | None = None
        for entry in self.entries.values():
            score = 0.0
            names = [_fold(n) for n in entry.names] + [_fold(entry.desktop_id.split(".")[-1])]
            for name in names:
                nwords = _words(name)
                if not nwords:
                    continue
                # keep meaningful words for multi-word names
                ncore = [w for w in nwords if w not in _STOP] or nwords
                if name == raw or " ".join(ncore) == q:
                    score = max(score, 120.0)
                elif name.startswith(raw) or " ".join(ncore).startswith(q):
                    score = max(score, 95.0)
                elif raw in name or q in " ".join(ncore):
                    score = max(score, 80.0)
                else:
                    overlap = len(set(qwords) & set(ncore))
                    if overlap:
                        score = max(score, 40.0 + 18.0 * overlap / max(len(qwords), len(ncore)) * 2 + 8.0 * overlap)
            for extra in (entry.generic, " ".join(entry.keywords)):
                ewords = set(_words(extra))
                if ewords and qwords and all(w in ewords for w in qwords):
                    score = max(score, 68.0 + 4.0 * len(qwords))
                elif qwords and set(qwords) <= ewords:
                    score = max(score, 60.0)
            # prefer exact short names in ties
            if best is None or score > best[0]:
                best = (score, entry)
        if best and best[0] >= 60.0:
            return best[1]
        return None

    def launch(self, entry: AppEntry) -> tuple[bool, str]:
        errors: list[str] = []
        # GIO launches asynchronously in-process and returns immediately.
        try:
            import gi

            from gi.repository import Gio

            try:
                from gi.repository import GioUnix

                info_cls = GioUnix.DesktopAppInfo
            except Exception:
                info_cls = Gio.DesktopAppInfo
            info = info_cls.new_from_filename(str(entry.path))
            if info is not None:
                info.launch([], None)
                return True, entry.name
            errors.append("GIO could not read the desktop entry")
        except Exception as exc:
            errors.append(str(exc)[:160])
        # Fallback: spawn detached so a launcher that waits cannot block us.
        for cmd in (["gtk-launch", entry.desktop_id], ["gio", "launch", str(entry.path)]):
            if not shutil.which(cmd[0]):
                continue
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=gui_env(),
                    start_new_session=True,
                )
            except OSError as exc:
                errors.append(str(exc)[:160])
                continue
            time.sleep(0.4)
            if proc.poll() is None or proc.returncode == 0:
                return True, entry.name
            errors.append(f"{cmd[0]} exited with {proc.returncode}")
        return False, "; ".join(e for e in errors if e) or "launch command failed"


_APP_INDEX: AppIndex | None = None


def app_index(refresh: bool = False) -> AppIndex:
    global _APP_INDEX
    if _APP_INDEX is None or refresh:
        _APP_INDEX = AppIndex()
    return _APP_INDEX


# ---------------------------------------------------------------------------
# wallpapers
# ---------------------------------------------------------------------------

_WALLPAPER_DIRS = (
    Path.home() / ".local/share/backgrounds",
    Path("/usr/share/backgrounds"),
    Path("/usr/share/gnome-background-properties"),
)
_IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
_WP_NOISE = {"wallpaper", "wallpapers", "background", "backgrounds", "4k", "8k", "uhd", "hd", "3840x2160", "jpg", "png", "img"}


def _friendly_wall(name: str) -> str:
    stem = name.rsplit(".", 1)[0]
    parts = re.split(r"[-_]+", stem)
    words: list[str] = []
    for part in parts:
        if any(ch.isdigit() for ch in part):
            continue
        if len(part) > 22:
            continue
        words.append(part)
    if not words:
        words = [w for w in re.split(r"[-_]+", stem) if not any(ch.isdigit() for ch in w)] or [stem]
    cleaned = [w for w in words if w.casefold() not in _WP_NOISE] or words
    title = " ".join(w.capitalize() for w in cleaned)
    title = title.replace("Ubuntu", "Ubuntu")
    return title


@dataclass
class Wallpaper:
    path: Path
    title: str
    tokens: frozenset[str]


def wallpapers() -> list[Wallpaper]:
    seen: set[Path] = set()
    out: list[Wallpaper] = []
    titles: set[str] = set()
    for directory in _WALLPAPER_DIRS:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix.lower() not in _IMG_EXT:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            title = _friendly_wall(path.name)
            toks = frozenset(w for w in _words(path.stem + " " + title) if w not in _WP_NOISE)
            # keep light/dark variants distinguishable
            for variant in ("light", "dark"):
                if variant in _words(path.stem) or variant in _words(title):
                    toks = toks | {variant}
            if title in titles:
                title = f"{title} ({path.suffix[1:].upper()})"
            titles.add(title)
            out.append(Wallpaper(path=path, title=title, tokens=toks))
    return out


def match_wallpaper(query: str) -> Wallpaper | None:
    q = _words(query)
    if not q:
        return None
    qset = set(q) - _WP_NOISE
    if not qset:
        qset = set(q)
    scored: list[tuple[float, int, Wallpaper]] = []
    for i, wp in enumerate(wallpapers()):
        t = set(wp.tokens)
        overlap = len(qset & t)
        if overlap == 0:
            # tolerate simple prefix ("space" vs "outerspace")
            overlap = sum(1 for w in qset if any(w in x or x in w for x in t if len(x) > 3))
        if overlap:
            score = overlap * 10.0 / len(qset)
            if qset <= t:
                score += 6.0
            scored.append((score, -len(t), wp))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][2]


# ---------------------------------------------------------------------------
# memory store
# ---------------------------------------------------------------------------


class Memory:
    def __init__(self, path: Path, limit: int = 80):
        self.path = path
        self.limit = limit

    def load(self) -> list[str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        facts = data.get("facts") if isinstance(data, dict) else data
        if not isinstance(facts, list):
            return []
        return [str(f).strip() for f in facts if str(f).strip()]

    def _save(self, facts: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"facts": facts}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def remember(self, fact: str) -> tuple[bool, str]:
        fact = _short(fact, 240)
        if not fact:
            return False, "Nothing to remember."
        facts = self.load()
        key = _fold(fact).strip(" .!?")
        for existing in facts:
            if _fold(existing).strip(" .!?") == key:
                return True, f"Already remembered: {existing}"
        facts.append(fact)
        if len(facts) > self.limit:
            facts = facts[-self.limit :]
        self._save(facts)
        return True, f"Remembered: {fact}"

    def forget(self, query: str) -> tuple[bool, str]:
        q = _fold(query).strip(" .!?")
        if not q:
            return False, "Say what to forget."
        facts = self.load()
        kept = [f for f in facts if q not in _fold(f)]
        removed = [f for f in facts if q in _fold(f)]
        if not removed:
            return False, f"Nothing remembered matches “{query}”."
        self._save(kept)
        return True, "Forgot: " + "; ".join(_short(r, 100) for r in removed[:3])


# ---------------------------------------------------------------------------
# Toolbox
# ---------------------------------------------------------------------------


@dataclass
class ToolOutcome:
    ok: bool
    message: str

    def for_model(self) -> str:
        return json.dumps({"ok": self.ok, "result": self.message}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# YouTube: newest upload of a channel
# ---------------------------------------------------------------------------

_YT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "CONSENT=YES+cb",
}


def _http_get(url: str, *, timeout: float = 12.0) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=_YT_HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(4_000_000)
            return int(response.status), raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""
    except Exception as exc:
        raise RuntimeError(f"network request failed: {_short(str(exc), 120)}") from exc


def _extract_channel_id(html: str) -> str | None:
    for pattern in (
        r'itemprop="identifier"\s+content="(UC[\w-]{22})"',
        r'"externalId":"(UC[\w-]{22})"',
        r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"',
    ):
        found = re.search(pattern, html)
        if found:
            return found.group(1)
    return None


def _resolve_channel_id(channel: str) -> str:
    raw = channel.strip()
    if re.fullmatch(r"UC[\w-]{22}", raw):
        return raw
    direct = re.search(r"/channel/(UC[\w-]{22})", raw)
    if direct:
        return direct.group(1)

    handle: str | None = None
    page_url: str | None = None
    if "youtube.com" in raw or raw.startswith("www."):
        url = raw if re.match(r"https?://", raw) else "https://" + raw
        parsed = urllib.parse.urlparse(url)
        path_match = re.match(r"^/(@[^/]+|[^/]+)", parsed.path or "")
        if path_match and path_match.group(1).startswith("@"):
            handle = path_match.group(1)
            page_url = f"https://www.youtube.com/{handle}"
        else:
            page_url = url
    elif raw.startswith("@") and len(raw) > 1:
        handle = raw.split("/")[0]
        page_url = f"https://www.youtube.com/{handle}"

    if page_url:
        status, html = _http_get(page_url)
        if status == 200:
            cid = _extract_channel_id(html)
            if cid:
                return cid

    if handle is None:
        guess = re.sub(r"[^\w.-]", "", raw.replace(" ", ""))
        if guess:
            status, html = _http_get(f"https://www.youtube.com/@{urllib.parse.quote(guess)}")
            if status == 200:
                cid = _extract_channel_id(html)
                if cid:
                    return cid

    # Last resort: YouTube search, first channel result.
    query = urllib.parse.quote_plus(raw)
    status, html = _http_get(f"https://www.youtube.com/results?search_query={query}")
    if status == 200:
        found = re.search(
            r'"channelRenderer":\{.{0,500}?"channelId":"(UC[\w-]{22})"',
            html,
            re.DOTALL,
        )
        if found:
            return found.group(1)
        # The page may carry the channel id in a canonical URL near the title.
        found = re.search(r'"canonicalBaseUrl":"/@[^"]+".{0,300}?"browseId":"(UC[\w-]{22})"', html, re.DOTALL)
        if found:
            return found.group(1)
    raise RuntimeError(f"could not find a YouTube channel named “{_short(raw, 60)}”")


def resolve_youtube_latest(channel: str) -> dict[str, str]:
    """Resolve a channel name/handle/URL to its newest full (non-Shorts) video."""
    if not (channel or "").strip():
        raise RuntimeError("Which YouTube channel should I check?")
    channel_id = _resolve_channel_id(channel)
    status, xml = _http_get(
        f"https://www.youtube.com/feeds/videos.xml?channel_id={urllib.parse.quote(channel_id)}"
    )
    if status != 200 or not xml:
        raise RuntimeError("YouTube did not return the channel feed")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise RuntimeError("YouTube returned an unreadable feed") from exc
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    channel_title = (root.findtext("a:title", default="", namespaces=ns) or "").strip()
    entries: list[dict[str, Any]] = []
    for entry in root.findall("a:entry", ns):
        title = (
            entry.findtext("a:title", default="", namespaces=ns)
            or entry.findtext("media:group/media:title", default="", namespaces=ns)
            or ""
        ).strip()
        link_el = entry.find("a:link[@rel='alternate']", ns)
        link = link_el.get("href") if link_el is not None else ""
        if not link:
            video_id = entry.findtext("yt:videoId", default="", namespaces=ns).strip()
            if video_id:
                link = f"https://www.youtube.com/watch?v={video_id}"
        if not title or not link:
            continue
        published = (entry.findtext("a:published", default="", namespaces=ns) or "").strip()
        entries.append({"title": title, "url": link, "published": published})
    if not entries:
        raise RuntimeError("that channel has no uploaded videos in its feed")
    entries.sort(key=lambda item: item["published"], reverse=True)
    # The feed mixes Shorts with regular uploads. "Latest video" means the
    # newest full video; fall back to Shorts for channels that only post them.
    regular = [item for item in entries if "/shorts/" not in item["url"]]
    latest = (regular or entries)[0]
    latest["channel"] = channel_title or channel
    latest["channel_id"] = channel_id
    return latest


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().casefold() in ("1", "true", "yes", "on")


class Toolbox:
    def __init__(
        self,
        cfg: Config,
        memory: Memory | None = None,
        on_timer: Callable[[int, str], tuple[bool, str]] | None = None,
        on_cancel_timers: Callable[[], int] | None = None,
    ):
        self.cfg = cfg
        self.memory = memory or Memory(cfg.memory_path)
        self.on_timer = on_timer
        self.on_cancel_timers = on_cancel_timers
        self.enabled = True

    # -- schemas -----------------------------------------------------------
    def schemas(self) -> list[dict[str, Any]]:
        wp_titles = [w.title for w in wallpapers()]
        wp_list = ", ".join(wp_titles[:24])
        apps = app_index().candidates()
        dirs = "home, documents, downloads, pictures, music, videos, desktop"
        defs: list[dict[str, Any]] = [
            {
                "name": "open_app",
                "description": (
                    "Open an installed desktop application. Use a plain app name such as "
                    "'calculator', 'files', 'terminal', 'browser' (Brave), 'settings', "
                    "'text editor', 'music', 'camera', 'chatgpt', 'minecraft', 'steam'. "
                    "Installed apps include: " + ", ".join(apps[:70])
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Name of the application to open."}
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "open_folder",
                "description": f"Open one of the user's standard folders in the file manager ({dirs}).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "place": {
                            "type": "string",
                            "description": "Which standard folder to open.",
                            "enum": ["home", "documents", "downloads", "pictures", "music", "videos", "desktop"],
                        }
                    },
                    "required": ["place"],
                },
            },
            {
                "name": "open_url",
                "description": (
                    "Open a web page in the default browser. Use a full http:// or https:// URL; "
                    "if the user names a site, use its normal https address (for example https://www.wikipedia.org). "
                    "Never invent URLs for things the user did not ask for."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Full http(s) URL to open."}
                    },
                    "required": ["url"],
                },
            },
            {
                "name": "open_youtube_latest",
                "description": (
                    "Open the newest uploaded video of a YouTube channel in the default browser. "
                    "It picks the channel's most recent regular upload (Shorts are used only "
                    "when the channel posts nothing else). Use this whenever the user asks to "
                    "open, play or show the latest, last or newest video/upload from a YouTube "
                    "channel; pass the channel name (for example 'MrBeast'), its @handle, or "
                    "its URL. Do not stop at opening the channel page."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "description": "YouTube channel name, @handle or channel URL.",
                        }
                    },
                    "required": ["channel"],
                },
            },
            {
                "name": "set_volume",
                "description": (
                    "Control the speaker volume. action='set' with level 0-100 sets it; "
                    "'up' or 'down' changes it by 10%; 'mute' and 'unmute' toggle mute."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["set", "up", "down", "mute", "unmute"]},
                        "level": {"type": "integer", "description": "Target volume 0-100 when action is 'set'."},
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "set_wallpaper",
                "description": (
                    "Change the desktop wallpaper. Match the user's description to one of the "
                    "available pictures. Available: " + wp_list
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string", "description": "Keywords describing the wanted wallpaper."}
                    },
                    "required": ["description"],
                },
            },
            {
                "name": "set_timer",
                "description": (
                    "Set a countdown timer. Convert the duration the user said into seconds "
                    "(for example five minutes is 300). When it finishes a chime plays and the label is announced."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "seconds": {"type": "integer", "description": "Duration in seconds (1 to 86400)."},
                        "label": {"type": "string", "description": "Short label such as 'pasta', 'tea' or 'timer'."},
                    },
                    "required": ["seconds", "label"],
                },
            },
            {
                "name": "cancel_timers",
                "description": "Cancel all running timers.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "read_screen",
                "description": (
                    "Look at the current screen and read the visible text (screenshot + OCR). "
                    "Use it to see what is displayed or to find the exact label of a button, "
                    "link, tab or title before clicking it. The screen is captured as the user sees it."
                ),
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "click",
                "description": (
                    "Click on the screen with the virtual mouse. Prefer 'target': exact visible "
                    "text of the thing to click (button, link, tab, menu item, video title) — Riva "
                    "finds that text on screen and clicks it. For a video thumbnail, target its "
                    "title text. Use x and y as percentages of the screen (0-100) only when there "
                    "is no text to find. If unsure what is visible, call read_screen first."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Visible text to find on screen and click.",
                        },
                        "x": {
                            "type": "number",
                            "description": "Horizontal position, 0 (left) to 100 (right).",
                        },
                        "y": {
                            "type": "number",
                            "description": "Vertical position, 0 (top) to 100 (bottom).",
                        },
                        "button": {
                            "type": "string",
                            "enum": ["left", "right", "middle"],
                            "description": "Mouse button, default left.",
                        },
                        "double": {
                            "type": "boolean",
                            "description": "True for a double-click.",
                        },
                    },
                },
            },
            {
                "name": "type_text",
                "description": (
                    "Type text with the virtual keyboard into whatever field is focused on screen. "
                    "Click the field first if needed. Keep it short (up to 500 characters) and "
                    "plain ASCII; accents are best-effort without accent marks."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Text to type."}
                    },
                    "required": ["text"],
                },
            },
            {
                "name": "press_key",
                "description": (
                    "Press one key or a keyboard shortcut with the virtual keyboard, for example "
                    "'Enter', 'Escape', 'Tab', 'Backspace', 'Up', 'F5', 'ctrl+l', 'ctrl+a', "
                    "'ctrl+shift+t', 'alt+tab' or 'super'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Key name or shortcut such as Enter or ctrl+l.",
                        }
                    },
                    "required": ["key"],
                },
            },
            {
                "name": "scroll",
                "description": (
                    "Scroll a list, page or panel. direction is up, down, left or right; "
                    "amount is the number of wheel notches (1-20, default 3). Give 'target' "
                    "with visible text inside the area to scroll (for example a row, title "
                    "or paragraph) so the pointer is moved over it first without clicking; "
                    "x and y percentages also work. If omitted it scrolls under the current "
                    "pointer."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "direction": {
                            "type": "string",
                            "enum": ["up", "down", "left", "right"],
                        },
                        "amount": {
                            "type": "integer",
                            "description": "Notches to scroll (default 3).",
                        },
                        "target": {
                            "type": "string",
                            "description": "Visible text inside the area to scroll.",
                        },
                        "x": {
                            "type": "number",
                            "description": "Horizontal position 0 (left) to 100 (right).",
                        },
                        "y": {
                            "type": "number",
                            "description": "Vertical position 0 (top) to 100 (bottom).",
                        },
                    },
                    "required": ["direction"],
                },
            },
            {
                "name": "remember",
                "description": (
                    "Save one durable fact about the user for future conversations, such as their name, "
                    "preferences, important people or ongoing plans. Use only for lasting facts, not small talk."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "fact": {"type": "string", "description": "A single short fact written in third person about the user."}
                    },
                    "required": ["fact"],
                },
            },
            {
                "name": "forget",
                "description": "Remove saved facts about the user that match a keyword or phrase.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Keyword identifying the fact(s) to forget."}
                    },
                    "required": ["query"],
                },
            },
        ]
        return [
            {"type": "function", "function": {**definition, "parameters": definition["parameters"]}}
            for definition in defs
        ]

    # -- dispatch ----------------------------------------------------------
    def dispatch(self, name: str, args: dict[str, Any]) -> ToolOutcome:
        fn = getattr(self, f"_tool_{name}", None)
        if fn is None:
            return ToolOutcome(False, f"I don't know how to do “{name}”.")
        try:
            return fn(args)
        except subprocess.TimeoutExpired:
            return ToolOutcome(False, "That took too long and did not finish.")
        except Exception as exc:  # never let a tool crash the conversation
            return ToolOutcome(False, f"That didn't work: {_short(str(exc), 160)}")

    # -- individual tools --------------------------------------------------
    def _tool_open_app(self, args: dict[str, Any]) -> ToolOutcome:
        name = _short(args.get("name", ""), 80)
        entry = app_index().resolve(name)
        if entry is None:
            sample = ", ".join(app_index().candidates()[:12])
            return ToolOutcome(False, f"No installed app matches “{name}”. Some apps available: {sample}.")
        ok, detail = app_index().launch(entry)
        if ok:
            return ToolOutcome(True, f"Opened {detail}.")
        return ToolOutcome(False, f"Could not open {entry.name}: {_short(detail, 140)}")

    def _tool_open_folder(self, args: dict[str, Any]) -> ToolOutcome:
        place = str(args.get("place", "")).lower().strip()
        home = Path.home()
        xdg_names = {
            "documents": "DOCUMENTS",
            "downloads": "DOWNLOAD",
            "pictures": "PICTURES",
            "music": "MUSIC",
            "videos": "VIDEOS",
            "desktop": "DESKTOP",
        }
        if place == "home":
            target = home
        elif place in xdg_names:
            target = _xdg_dir(xdg_names[place], home / place.capitalize())
        else:
            return ToolOutcome(False, f"Unknown folder “{place}”.")
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        proc = _run(["xdg-open", str(target)], timeout=10)
        if proc.returncode == 0:
            return ToolOutcome(True, f"Opened {target}.")
        return ToolOutcome(False, f"Could not open {target.name}: {_short(proc.stderr, 120)}")

    def _tool_open_url(self, args: dict[str, Any]) -> ToolOutcome:
        url = str(args.get("url", "")).strip()
        if len(url) > 2000 or re.search(r"\s", url):
            return ToolOutcome(False, "That does not look like a valid web address.")
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
            return ToolOutcome(False, "I can only open ordinary http or https web addresses.")
        proc = _run(["xdg-open", url], timeout=10)
        if proc.returncode == 0:
            return ToolOutcome(True, f"Opened {parsed.netloc}{parsed.path if parsed.path != '/' else ''} in the browser.")
        return ToolOutcome(False, f"The browser would not open that link: {_short(proc.stderr, 120)}")

    def _tool_open_youtube_latest(self, args: dict[str, Any]) -> ToolOutcome:
        channel = _short(args.get("channel", ""), 100).strip()
        if not channel:
            return ToolOutcome(False, "Which YouTube channel should I check?")
        try:
            latest = resolve_youtube_latest(channel)
        except RuntimeError as exc:
            return ToolOutcome(False, f"I couldn't find that channel's latest video: {exc}")
        proc = _run(["xdg-open", latest["url"]], timeout=10)
        if proc.returncode != 0:
            return ToolOutcome(
                False,
                f"I found the video but the browser would not open it: {_short(proc.stderr, 120)}",
            )
        return ToolOutcome(
            True,
            f"Opened the latest video from {latest['channel']}: "
            f"“{_short(latest['title'], 110)}” ({latest['url']}).",
        )

    def _tool_read_screen(self, args: dict[str, Any]) -> ToolOutcome:
        apply_gui_env()
        try:
            from . import screen

            _path, width, height, items = screen.look()
        except Exception as exc:
            return ToolOutcome(False, f"I couldn't look at the screen: {_short(str(exc), 180)}")
        if not items:
            return ToolOutcome(
                True, f"I looked at the screen ({width}×{height}) but found no readable text."
            )
        return ToolOutcome(
            True,
            f"Screen text ({width}×{height}), top to bottom:\n" + screen.format_items(items),
        )

    def _tool_click(self, args: dict[str, Any]) -> ToolOutcome:
        apply_gui_env()
        target = str(args.get("target") or "").strip()[:160]
        button = str(args.get("button") or "left").lower().strip()
        if button not in ("left", "right", "middle"):
            return ToolOutcome(False, "Mouse button must be left, right or middle.")
        count = 2 if _truthy(args.get("double")) else 1
        try:
            from . import pointer, screen

            if target:
                _path, width, height, items = screen.look()
                item = screen.find_text(items, target)
                if item is None:
                    visible = screen.format_items(items, 25)[:1200]
                    return ToolOutcome(
                        False,
                        f"I looked at the screen but couldn't find “{_short(target, 70)}”. "
                        f"Visible text:\n{visible}",
                    )
                pointer.click_at(
                    item.cx,
                    item.cy,
                    shot_size=(width, height),
                    button=button,
                    count=count,
                )
                x_pct = round(item.cx / max(1, width - 1) * 100)
                y_pct = round(item.cy / max(1, height - 1) * 100)
                return ToolOutcome(
                    True,
                    f"Clicked “{_short(item.text, 80)}” ({x_pct}% from left, {y_pct}% from top).",
                )
            if args.get("x") is None or args.get("y") is None:
                return ToolOutcome(
                    False,
                    "Give me the visible text to click with 'target', or both x and y percentages.",
                )
            try:
                x = float(args.get("x"))
                y = float(args.get("y"))
            except (TypeError, ValueError):
                return ToolOutcome(False, "x and y need to be numbers from 0 to 100.")
            if not (0.0 <= x <= 100.0 and 0.0 <= y <= 100.0):
                return ToolOutcome(False, "x and y need to be between 0 and 100 (percent of the screen).")
            pointer.click_percent(x, y, button=button, count=count)
            return ToolOutcome(
                True, f"Clicked at {x:g}% from left, {y:g}% from top."
            )
        except Exception as exc:
            return ToolOutcome(False, f"I couldn't click: {_short(str(exc), 180)}")

    def _tool_type_text(self, args: dict[str, Any]) -> ToolOutcome:
        apply_gui_env()
        text = str(args.get("text") or "")
        if not text.strip():
            return ToolOutcome(False, "There is no text to type.")
        try:
            from . import pointer

            typed = pointer.type_text(text)
        except Exception as exc:
            return ToolOutcome(False, f"I couldn't type that: {_short(str(exc), 180)}")
        if not typed:
            return ToolOutcome(False, "That text had no characters I can type on this keyboard.")
        return ToolOutcome(True, f"Typed: {_short(typed, 220)}")

    def _tool_press_key(self, args: dict[str, Any]) -> ToolOutcome:
        apply_gui_env()
        key = str(args.get("key") or "").strip()
        try:
            from . import pointer

            pressed = pointer.press_key(key)
        except Exception as exc:
            return ToolOutcome(False, f"I couldn't press that key: {_short(str(exc), 180)}")
        return ToolOutcome(True, f"Pressed {pressed}.")

    def _tool_scroll(self, args: dict[str, Any]) -> ToolOutcome:
        apply_gui_env()
        direction = str(args.get("direction") or "").lower().strip()
        if direction not in ("up", "down", "left", "right"):
            return ToolOutcome(False, "Direction must be up, down, left or right.")
        try:
            amount = int(args.get("amount", 3))
        except (TypeError, ValueError):
            return ToolOutcome(False, "Amount must be a whole number of notches.")
        target = str(args.get("target") or "").strip()[:160]
        try:
            from . import pointer

            spot = ""
            if target:
                from . import screen

                _path, width, height, items = screen.look()
                item = screen.find_text(items, target)
                if item is None:
                    visible = screen.format_items(items, 25)[:1200]
                    return ToolOutcome(
                        False,
                        f"I looked at the screen but couldn't find “{_short(target, 70)}” "
                        f"to scroll over. Visible text:\n{visible}",
                    )
                pointer.move_to(item.cx, item.cy, shot_size=(width, height))
                spot = f" over “{_short(item.text, 60)}”"
            elif args.get("x") is not None and args.get("y") is not None:
                try:
                    x = float(args.get("x"))
                    y = float(args.get("y"))
                except (TypeError, ValueError):
                    return ToolOutcome(False, "x and y need to be numbers from 0 to 100.")
                if not (0.0 <= x <= 100.0 and 0.0 <= y <= 100.0):
                    return ToolOutcome(
                        False, "x and y need to be between 0 and 100 (percent of the screen)."
                    )
                pointer.move_percent(x, y)
                spot = f" at {x:g}% from left, {y:g}% from top"
            pointer.scroll(direction, amount)
        except Exception as exc:
            return ToolOutcome(False, f"I couldn't scroll: {_short(str(exc), 180)}")
        return ToolOutcome(
            True,
            f"Scrolled {direction} {max(1, min(30, amount))} notches{spot}.",
        )

    def _volume_read(self) -> tuple[int, bool]:
        proc = _run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=4)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "wpctl get-volume failed")
        match = re.search(r"Volume:\s*([0-9.]+)", proc.stdout)
        level = int(round(float(match.group(1)) * 100)) if match else 0
        return level, "[MUTED]" in proc.stdout

    def _tool_set_volume(self, args: dict[str, Any]) -> ToolOutcome:
        action = str(args.get("action", "")).lower().strip()
        if action == "set":
            try:
                level = int(args.get("level"))
            except (TypeError, ValueError):
                return ToolOutcome(False, "Say which volume level from 0 to 100.")
            level = max(0, min(100, level))
            proc = _run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{level / 100:.2f}"], timeout=4)
        elif action in ("up", "down"):
            delta = "0.10" if action == "up" else "0.10-"
            proc = _run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", delta], timeout=4)
        elif action in ("mute", "unmute"):
            proc = _run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if action == "mute" else "0"], timeout=4)
        else:
            return ToolOutcome(False, f"Unknown volume action “{action}”.")
        if proc.returncode != 0:
            return ToolOutcome(False, f"Volume control failed: {_short(proc.stderr, 120)}")
        level, muted = self._volume_read()
        state = " (muted)" if muted and action not in ("unmute",) else ""
        return ToolOutcome(True, f"Volume is now {level}%{state}.")

    def _tool_set_wallpaper(self, args: dict[str, Any]) -> ToolOutcome:
        query = _short(args.get("description", ""), 80)
        wp = match_wallpaper(query)
        if wp is None:
            titles = ", ".join(w.title for w in wallpapers()[:18])
            return ToolOutcome(False, f"No wallpaper matches “{query}”. Available wallpapers include: {titles}.")
        uri = wp.path.as_uri()
        env = gui_env()
        for schema, key in (
            ("org.gnome.desktop.background", "picture-uri"),
            ("org.gnome.desktop.background", "picture-uri-dark"),
            ("org.gnome.desktop.screensaver", "picture-uri"),
        ):
            proc = _run(["gsettings", "set", schema, key, uri], timeout=6, env=env)
            if proc.returncode != 0:
                return ToolOutcome(False, f"Could not change the wallpaper: {_short(proc.stderr, 140)}")
        return ToolOutcome(True, f"Wallpaper changed to {wp.title}.")

    def _tool_set_timer(self, args: dict[str, Any]) -> ToolOutcome:
        try:
            seconds = int(args.get("seconds"))
        except (TypeError, ValueError):
            return ToolOutcome(False, "I need a duration in seconds for the timer.")
        if seconds < 1 or seconds > 86400:
            return ToolOutcome(False, "Timers can run from one second up to twenty-four hours.")
        label = _short(args.get("label") or "timer", 40).strip(" .!?") or "timer"
        if self.on_timer is None:
            return ToolOutcome(False, "Timers are not available right now.")
        ok, msg = self.on_timer(seconds, label)
        return ToolOutcome(ok, msg)

    def _tool_cancel_timers(self, args: dict[str, Any]) -> ToolOutcome:
        if self.on_cancel_timers is None:
            return ToolOutcome(False, "Timers are not available right now.")
        count = self.on_cancel_timers()
        if count:
            return ToolOutcome(True, f"Cancelled {count} timer{'s' if count != 1 else ''}.")
        return ToolOutcome(True, "There were no timers running.")

    def _tool_remember(self, args: dict[str, Any]) -> ToolOutcome:
        ok, msg = self.memory.remember(str(args.get("fact", "")))
        return ToolOutcome(ok, msg)

    def _tool_forget(self, args: dict[str, Any]) -> ToolOutcome:
        ok, msg = self.memory.forget(str(args.get("query", "")))
        return ToolOutcome(ok, msg)


def _xdg_dir(key: str, fallback: Path) -> Path:
    """Resolve an XDG user folder without relying on xdg-user-dir parsing."""
    if key == "DESKTOP":
        home = Path.home()
        for cand in (home / "Desktop", home / "Bureau"):
            if cand.exists():
                return cand
        return fallback
    if key in ("DOCUMENTS", "DOWNLOAD", "PICTURES", "MUSIC", "VIDEOS"):
        config = Path.home() / ".config/user-dirs.dirs"
        try:
            text = config.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        match = re.search(rf'^XDG_{key}_DIR="?([^"\n]+)"?', text, re.M)
        if match:
            value = match.group(1).replace("$HOME", str(Path.home()))
            path = Path(value)
            if path.exists():
                return path
    # English fallbacks matching this machine's home folders.
    aliases = {"DOWNLOAD": "Downloads", "DOCUMENTS": "Documents", "PICTURES": "Pictures", "MUSIC": "Music", "VIDEOS": "Videos"}
    path = Path.home() / aliases.get(key, key.capitalize())
    return path if path.exists() else fallback


if __name__ == "__main__":  # tiny self-check
    idx = app_index()
    print("apps:", len(idx.entries), "| sample:", idx.candidates()[:8])
    for q, want in [
        ("calculator", "org.gnome.Calculator"),
        ("open the calculator", "org.gnome.Calculator"),
        ("browser", "com.brave.Browser"),
        ("terminal", "org.gnome.Ptyxis"),
        ("files", "org.gnome.Nautilus"),
        ("settings", "org.gnome.Settings"),
        ("text editor", "org.gnome.TextEditor"),
    ]:
        got = idx.resolve(q)
        print("resolve", repr(q), "->", got.desktop_id if got else None)
        assert got is not None and got.desktop_id == want, (q, got)
    wps = wallpapers()
    print("wallpapers:", [w.title for w in wps][:10], "… total", len(wps))
    for q, token in [("space", "outerspace"), ("red autumn tree", "red"), ("raccoon", "raccoon"), ("coffee", "coffee")]:
        wp = match_wallpaper(q)
        print("wallpaper", repr(q), "->", wp.title if wp else None)
        assert wp is not None and token in wp.path.name.lower() + wp.title.lower(), (q, wp)
    print("ok")
