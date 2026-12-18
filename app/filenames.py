"""Safe, meaningful, portable filenames and per-author uniqueness helpers.

Every track lives under /data/tracks/<safe_user>/<filename>.{flac,mp3,png,lrc}, where
<filename> is a lowercase ASCII kebab-case stem derived from the track title and unique
per author (enforced by a SQLite UNIQUE index on (user, filename)).
"""
from __future__ import annotations

import re
import unicodedata
import urllib.parse

# Non-decomposing Latin letters that NFKD leaves as non-ASCII.
_TRANSLIT = str.maketrans({
    "ß": "ss", "ẞ": "ss",
    "æ": "ae", "Æ": "ae",
    "œ": "oe", "Œ": "oe",
    "ø": "o", "Ø": "o",
    "ł": "l", "Ł": "l",
    "đ": "d", "Đ": "d",
    "ð": "d", "Ð": "d",
    "þ": "th", "Þ": "th",
    "&": " and ",
})

# Apostrophes / single quotes are dropped so "Grok’s Gasket" -> "groks-gasket".
_APOSTROPHES = re.compile(r"['’‘ʼ\x60´]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")

# Windows / POSIX reserved device names (case-insensitive, with or without extension).
_RESERVED = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def _clip(stem: str, max_len: int) -> str:
    if len(stem) <= max_len:
        return stem
    cut = stem[:max_len].rstrip("-")
    if "-" in cut and cut.rfind("-") >= max_len // 2:
        cut = cut[:cut.rfind("-")].rstrip("-")
    return cut or stem[:max_len].rstrip("-")


def safe_segment(text: str, *, max_len: int = 80, fallback: str = "untitled") -> str:
    """Turn arbitrary text into a strictly portable lowercase ASCII filename stem [a-z0-9-]."""
    s = str(text or "").strip()
    s = _APOSTROPHES.sub("", s)
    s = s.translate(_TRANSLIT)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()
    s = _NON_ALNUM.sub("-", s).strip("-")
    s = _clip(s, max_len)
    if not s:
        s = fallback
    if s in _RESERVED:
        suffix = "-track" if fallback == "untitled" else f"-{fallback}"
        s = _clip(s, max(1, max_len - len(suffix))) + suffix
    return s


def safe_user(user: str) -> str:
    """Safe directory name for a listener/author."""
    return safe_segment(user, max_len=64, fallback="user")


def track_stem(title: str) -> str:
    """Canonical safe filename stem for a track title."""
    return safe_segment(title, max_len=80, fallback="untitled")


def disambiguate_title(title: str, taken_stems: set[str], *, max_title_len: int = 70) -> tuple[str, str]:
    """Return a (title, stem) pair whose stem is not in taken_stems.

    If track_stem(title) is already free, returns (title, stem) unchanged.
    Otherwise appends ' (2)', ' (3)', ... until the resulting stem is unused.
    """
    base = (title or "").strip() or "Untitled"
    stem = track_stem(base)
    if stem not in taken_stems:
        return base, stem
    n = 2
    while True:
        suffix = f" ({n})"
        cand_title = base[:max(1, max_title_len - len(suffix))].rstrip() + suffix
        cand_stem = track_stem(cand_title)
        if cand_stem not in taken_stems:
            return cand_title, cand_stem
        n += 1


def download_filename(title: str, author: str | None, ext: str, *, stem: str | None = None) -> str:
    """Safe, meaningful ASCII download filename for Content-Disposition."""
    clean_ext = re.sub(r"[^a-z0-9]", "", (ext or "").lower()) or "bin"
    s = safe_segment(stem, max_len=80, fallback="untitled") if stem else track_stem(title)
    if author:
        return f"{safe_user(author)}-{s}.{clean_ext}"
    return f"{s}.{clean_ext}"


def content_disposition(filename: str) -> str:
    """RFC 6266 / 5987 Content-Disposition header for an already-safe ASCII filename."""
    clean = re.sub(r'[^A-Za-z0-9._-]', "-", filename).strip(".-") or "track"
    return f'attachment; filename="{clean}"; filename*=UTF-8\'\'{urllib.parse.quote(clean)}'
