"""Deterministic lyric normalizer: clean characters, house [Section] layout, proper capitalization.

Every path that stores lyrics runs them through normalize_lyrics: Maestro plans (maestro.normalize, used by the
Vibe station, sub-stations, Singles, tickets and the /dev bench) and the final gate in scheduler.finish, right
before tagging and the database insert. So bad characters, collapsed one-line lyrics or poor capitalization
cannot reach the library, the synced LRC or the audio tags."""
from __future__ import annotations

import re

from . import maestro

_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\ufffd]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ESCAPED_NL = re.compile(r"(?<![=/])\\+(?:r\\+n|n|r(?![a-z]))")   # "=/riding" is a separator, not an escaped CR
_TAG_LINE = re.compile(r"^\[[^\[\]]*\]$")
# Separator/escape artifacts the writer put where a line break belongs, glued between two lyric clauses:
# any run that contains a backslash (\=  \/  =\  /\  \), "/=" or "=/" or "==", and an equals sign with a space
# beside it ("round = Riding"). A slash on its own (and/or, 24/7) and "+" (Ctrl+Z) are ordinary text and stay.
_SEP_ARTIFACT = re.compile(
    r"(?<=[\w,.!?'\u2019\"\u201d)])"
    r"(?:[ \t]*(?:[=/]*\\+[=/\\]*|/=+|=/+|={2,})[ \t]*|[ \t]+=+[ \t]*|[ \t]*=+[ \t]+)"
    r"(?=[\w'\"\u201c(])")
# An underscore glued between two words ("bland_salad") is a slipped space.
_WORD_UNDERSCORE = re.compile(r"(?<=[A-Za-z])_+(?=[A-Za-z])")
# Code-like brackets and angle brackets never belong in sung text.
_CODE_BRACKETS = re.compile(r"[{}<>]")
_INLINE_TAG = re.compile(r"\[[^\[\]\n]{1,80}\]")

# Proper nouns that must keep their capital wherever they appear in a sung line.
NAMES = {"jackie": "Jackie", "arthur": "Arthur", "alexa": "Alexa", "siri": "Siri", "grok": "Grok", "helvio": "Helvio"}
# Short all-caps words that are real acronyms or names, kept when an ALL CAPS line is turned into sentence case.
ACRONYMS = {"DJ", "TV", "USA", "UK", "AI", "CEO", "TSO", "OK", "GPS", "LED", "LEDS", "PM", "AM", "HR", "SQL", "RAM",
            "GPU", "CPU", "NAS", "IP", "HDMI", "USB", "PC", "LA", "NYC", "VIP", "DIY", "AC", "FM", "PA", "ID"}

_I = re.compile(r"(?<![A-Za-z'’])i(?![A-Za-z'’])|(?<![A-Za-z'’])i(?=['’](?:m|ll|ve|d)\b)")
_NAME_RE = re.compile(r"(?<![A-Za-z'’])(" + "|".join(NAMES) + r")(?![A-Za-z'’])", re.I)
_FIRST = re.compile(r"^(\W*)([a-z])")
_SENTENCE = re.compile(r"([.!?]\s+)([a-z])")


def clean_chars(text: str) -> str:
    """Real line breaks only: CRLF/CR, literal backslash-n (also double escaped), Unicode line separators.
    Drops invisible, zero-width and control characters."""
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    for _ in range(3):
        n = _ESCAPED_NL.sub("\n", t)
        if n == t:
            break
        t = n
    t = t.replace("\u2028", "\n").replace("\u2029", "\n\n").replace("\u00a0", " ")
    t = _INVISIBLE.sub("", t)
    return split_separators(_CONTROL.sub("", t))


def split_separators(t: str) -> str:
    r"""Separator and escape artifacts between lyric clauses (\=, /=, stray backslashes, spaced =) become real line
    breaks, a word_word underscore becomes a space, stray backslashes are dropped, and stray { } < > are removed
    from sung lines. [Section] tags are untouched."""
    t = _SEP_ARTIFACT.sub("\n", t)
    t = re.sub(r"[ \t]*\\+[ \t]*", " ", t)      # a backslash left at a line edge or beside punctuation
    t = _WORD_UNDERSCORE.sub(" ", t)
    out = []
    for line in t.split("\n"):
        if not _TAG_LINE.match(line.strip()):
            line = _CODE_BRACKETS.sub("", line)
        out.append(line.rstrip() if line.strip() else "")
    return "\n".join(out)


def _letters(s: str) -> str:
    return "".join(ch for ch in s if ch.isalpha())


def _split_collapsed(t: str) -> str:
    """A vocal lyric that came back as one long line (or with ' / ' or ' | ' between phrases) is split back into
    lines: before every inline [Tag], and at ' / ' or ' | ' separators."""
    lines = [l for l in t.split("\n") if l.strip()]
    longest = max((len(l) for l in lines), default=0)
    seps = len(re.findall(r"\s+[/|]\s+", t))
    if len(lines) >= 3 and longest <= 140 and seps < 3:
        return t
    if seps >= 3:
        t = re.sub(r"\s+[/|]\s+", "\n", t)
    # still collapsed: break after sentence punctuation that is followed by a new phrase
    if max((len(l) for l in t.split("\n")), default=0) > 140 or len([l for l in t.split("\n") if l.strip()]) < 3:
        t = "\n".join(re.sub(r"([.!?])\s+(?=[A-Z\"'(])", r"\1\n", l) for l in t.split("\n"))
    out = []
    for l in t.split("\n"):
        s = l.strip()
        if _TAG_LINE.match(s) or not _INLINE_TAG.search(s):
            out.append(s)
            continue
        parts = re.split(r"(\[[^\[\]\n]{1,80}\])", s)
        for p in parts:
            p = p.strip()
            if p:
                out.append(p)
    return "\n".join(out)


def _sentence_case(s: str) -> str:
    words = s.split(" ")
    res = []
    for w in words:
        core = re.sub(r"[^A-Za-z]", "", w)
        if core in ACRONYMS:
            res.append(w)
        else:
            res.append(w.lower())
    s = " ".join(res)
    s = re.sub(r"(?<![A-Za-z'’])i(['’](?:m|ll|ve|d))?(?![A-Za-z'’])", lambda m: "I" + (m.group(1) or "").lower(), s)
    s = _FIRST.sub(lambda m: m.group(1) + m.group(2).upper(), s)
    return _SENTENCE.sub(lambda m: m.group(1) + m.group(2).upper(), s)


def fix_line_case(line: str) -> str:
    s = line
    letters = _letters(s)
    words = re.findall(r"[A-Za-z]+", s)
    upper = sum(1 for ch in letters if ch.isupper())
    if len(letters) >= 6 and len(words) >= 2 and upper >= 0.8 * len(letters):
        s = _sentence_case(s)
    s = _I.sub(lambda m: "I" + m.group(0)[1:], s)
    s = _NAME_RE.sub(lambda m: NAMES[m.group(1).lower()], s)
    return _FIRST.sub(lambda m: m.group(1) + m.group(2).upper(), s)


def fix_tag_case(line: str) -> str:
    """'[verse 1 - soft piano]' -> '[Verse 1 - soft piano]'; '[CHORUS]' -> '[Chorus]'; cues get a capital first letter."""
    s = line.strip()
    inner = s[1:-1]
    canon = maestro._canon_tag(inner)
    if canon:
        m = re.match(r"^\[([^\]]*?)(\s+-\s+.*)?\]$", canon)
        head, rest = m.group(1), m.group(2) or ""
        head = "-".join(w[:1].upper() + w[1:].lower() if w.isupper() or w.islower() or w[:1].islower() else w
                        for w in head.split("-"))
        head = " ".join(w[:1].upper() + w[1:] for w in head.split(" "))
        return f"[{head}{rest}]"
    inner = inner.strip()
    if inner[:1].islower():
        inner = inner[:1].upper() + inner[1:]
    return "[" + inner + "]"


def normalize_lyrics(text, instrumental: bool = False) -> str:
    if not isinstance(text, str):
        text = maestro.lyrics_text(text)
    if not text or not text.strip():
        return ""
    t = clean_chars(text)
    if not instrumental:
        t = _split_collapsed(t)
    t = maestro.tidy_lyrics(t)
    out = []
    for l in t.split("\n"):
        s = l.strip()
        if not s:
            out.append("")
        elif _TAG_LINE.match(s):
            out.append(fix_tag_case(s))
        elif instrumental:
            out.append(s)
        else:
            out.append(fix_line_case(s))
    return "\n".join(out).strip()


def is_collapsed(lyrics: str, instrumental: bool = False) -> bool:
    """True when a vocal lyric still has no usable line structure (fewer than 3 sung lines or a very long line)."""
    if instrumental:
        return False
    lines = [l.strip() for l in (lyrics or "").split("\n") if l.strip()]
    sung = [l for l in lines if not _TAG_LINE.match(l)]
    return any(len(l) > 140 for l in lines) or (len(sung) < 3 and sum(len(l) for l in sung) > 140)


_STAMPED = re.compile(r"^((?:\[\d{1,3}:\d{1,2}(?:\.\d{1,3})?\])+)")


def normalize_lrc(text: str, lyrics: str | None = None) -> str:
    """Clean a synced LRC without moving any timestamp: literal \\n inside a timed line becomes separate lines that
    share that line's timestamp, characters are cleaned, section tags get their proper case, and each sung line
    takes the capitalization of the matching line in the normalized lyrics (or the same line-case rules)."""
    if not text:
        return text
    by_lower: dict[str, str] = {}
    if lyrics:
        for l in lyrics.split("\n"):
            s = l.strip()
            if s:
                by_lower.setdefault(s.lower(), s)
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        m = _STAMPED.match(raw)
        if not m:
            out.append(raw)
            continue
        stamps = m.group(1)
        body = raw[m.end():]
        pieces = [p.strip() for p in clean_chars(body).split("\n")]
        pieces = [p for p in pieces if p] or [""]
        for p in pieces:
            if not p:
                out.append(raw)
            elif _TAG_LINE.match(p):
                out.append(f"{stamps} {fix_tag_case(p)}")
            else:
                fixed = by_lower.get(p.lower()) or fix_line_case(_INVISIBLE.sub("", p))
                out.append(f"{stamps} {fixed}")
    return "\n".join(out)
