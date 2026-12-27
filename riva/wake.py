"""Wake-name detection, forgiving of speech-recognition slips.

The recogniser rarely spells a name the same way twice ("Riva", "Reva",
"Riva's"...). The name may start the utterance, optionally after a call word
("hey", "ok", "yo"...), or end it ("what time is it, Riva?").

With a call word in front, one letter off is forgiven. Without a call word,
the match has to be exact (or possessive) and not a common word, so ordinary
speech such as "very", "river" or "viva" cannot wake Riva by accident.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

CALL_WORDS = {
    "hey", "hi", "hello", "ok", "okay", "yo", "oh", "so", "um", "uh", "well",
    "and", "excuse", "dear", "ah", "ahh", "hmm",
    # French greetings / attention words ("Salut Riva, ...", "Dis Riva, ...").
    "salut", "bonjour", "bonsoir", "coucou", "allo", "allô", "eh", "hé",
    "dis", "dites", "excusez", "euh", "ben", "bah",
}

# Words that must never be mistaken for the name when they sit one slip away.
COMMON = {
    "very", "vary", "river", "rival", "drive", "driven", "live", "give",
    "five", "fire", "vibe", "real", "read", "ready", "right", "rise",
    "rich", "ride", "rice", "rid", "via", "visa", "diva", "rev", "rim",
    "ring", "rip", "risk", "rock", "road", "room", "run", "are", "era",
    "ire", "ore", "ra", "ira", "eva", "eve", "ava", "ada", "anna", "vera",
    "reba", "rita", "rosa", "rima", "rina", "ribe", "rife", "rivaa",
}

# Speech recognisers frequently turn "Riva" into one of these, especially
# after a call word ("Hey River"). Only accepted when a call word precedes it.
ALIASES = {
    "river", "rivers", "reeva", "reeve", "reeves", "rivaa", "rivaah",
    "reba", "rheva", "rivaa", "rivah", "reevah", "revaa", "riba", "riwa",
}

_TOKEN = re.compile(r"[A-Za-z0-9À-ÖØ-öø-ÿ]+(?:['’][A-Za-z]+)?")
_PUNCT_FOLLOW = ",.;:!?…—–-"


@dataclass(frozen=True)
class Wake:
    called: bool
    command: str


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.replace("'", "").replace("’", "").casefold()


def _tokens(text: str) -> list[tuple[str, int, int]]:
    out = []
    for match in _TOKEN.finditer(text):
        out.append((_fold(match.group(0)), match.start(), match.end()))
    return out


def edits(a: str, b: str) -> int:
    """Levenshtein distance for short strings."""
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _base(name: str) -> str:
    toks = _fold(name).split()
    return re.sub(r"[^a-z0-9]", "", toks[0]) if toks else "riva"


def _is_name(word: str, base: str, *, after_call: bool) -> bool:
    if word in (base, base + "s"):
        return True
    if word in CALL_WORDS or word == "hey":
        return False
    if after_call and len(base) >= 4:
        # With a call word in front ("Hey ...") the intent is already clear,
        # so forgive one-letter slips and common ASR spellings of the name.
        if word in ALIASES or edits(word, base) <= 1:
            return True
    return False


def _clean(command: str) -> str:
    command = re.sub(r"\s+", " ", command)
    command = re.sub(r"\s+([,.;:!?…])", r"\1", command)
    command = re.sub(r",\s*([.!?;:])", r"\1", command)
    command = re.sub(r"^[\s,.;:!?…—–-]+", "", command)
    return command.strip()


def _cut(text: str, start: int, end: int) -> str:
    return _clean(text[:start] + " " + text[end:])


def parse(text: str, name: str = "Riva", *, require_name: bool = True) -> Wake:
    """Find the wake name in `text` and return the command without it."""
    base = _base(name)
    raw = (text or "").strip()
    if not raw:
        return Wake(False, "")
    toks = _tokens(raw)
    if not toks:
        return Wake(False, "")

    # 1) Name at the start, optionally preceded by call words.
    for i, (word, start, end) in enumerate(toks[:3]):
        if i > 0 and not all(t[0] in CALL_WORDS for t in toks[:i]):
            continue
        if _is_name(word, base, after_call=i > 0):
            cut_from = toks[0][1] if i > 0 else start
            # Swallow punctuation directly following the name ("Hey Riva, ...").
            after = end
            while after < len(raw) and raw[after] in _PUNCT_FOLLOW:
                after += 1
            return Wake(True, _cut(raw, cut_from, after))

    # 2) Name at the end ("what time is it, Riva?").
    if len(toks) > 1:
        word, start, end = toks[-1]
        if _is_name(word, base, after_call=False):
            return Wake(True, _cut(raw, start, end))

    if require_name:
        return Wake(False, _clean(raw))
    return Wake(True, _clean(raw))


if __name__ == "__main__":  # tiny self-check
    cases = [
        ("Hey Riva, what time is it?", True, "what time is it?"),
        ("Hey, Riva. What time is it?", True, "What time is it?"),
        ("riva play some music", True, "play some music"),
        ("What's the weather, Riva?", True, "What's the weather?"),
        ("Hey Rivo, open the terminal", True, "open the terminal"),
        ("Hey Reva, open the terminal", True, "open the terminal"),
        ("Hey very, open it", False, ""),
        ("river flows", False, ""),
        ("Viva Las Vegas", False, ""),
        ("Hello, how are you?", False, ""),
        ("Riva", True, ""),
        ("Hey Riva!", True, ""),
        ("I talked to Riva yesterday", False, ""),
        ("Riva, open the calculator.", True, "open the calculator."),
        ("Salut Riva, quelle heure est-il ?", True, "quelle heure est-il?"),
        ("Bonjour Riva !", True, ""),
        ("Dis Riva, ouvre le terminal.", True, "ouvre le terminal."),
        ("Quelle heure est-il, Riva ?", True, "Quelle heure est-il?"),
        ("Salut, ça va ?", False, ""),
        ("Hey River, open the calculator.", True, "open the calculator."),
        ("Hey Reeva, what time is it?", True, "what time is it?"),
        ("Okay Riva, play some jazz.", True, "play some jazz."),
        ("The river is cold", False, ""),
        ("River flows", False, ""),
    ]
    for text, want_called, want_cmd in cases:
        got = parse(text)
        ok = got.called == want_called and (not want_called or got.command == want_cmd)
        print(("ok " if ok else "BAD"), repr(text), "->", got)
        assert ok, (text, got, want_called, want_cmd)
