"""Maestro's control panel: every tunable in one place, its plain-English notes, and the live overrides.

Defaults come from the environment/config (and the numbers that used to be constants in maestro.py, taste.py and
scheduler.py). An override lives in the maestro_settings table in radio.db, so it survives a restart, and every
reader below calls get() at the moment it needs the value: a change takes effect on the very next plan or song, with
no restart. Setting a knob back to its default deletes the override, so the default (and a changed env var) flows
through again. Created on first start (CREATE TABLE IF NOT EXISTS), so an existing database migrates in place.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass

from . import db
from .config import settings

log = logging.getLogger("radio.tuning")

SYSTEM_KEY = "system_prompt"
CAPABILITIES = [  # capability -> plain label, in pipeline order
    ("compose", "Writing the song plan"),
    ("render_audio", "Recording the music"),
    ("render_art", "Painting the cover"),
    ("align_lyrics", "Syncing the lyrics"),
    ("embed", "Taste hints (embeddings)"),
]
BPM_MIN, BPM_MAX = 40, 200
KEY_ROOTS = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
GROUPS = [
    ("creativity", "Creativity", "How adventurous Maestro is, and how many songs it plans at once."),
    ("taste", "Taste engine", "How your likes, dislikes, replays and skips steer what Maestro writes next."),
    ("shape", "Song shape", "How long, how fast, what key, and how Maestro structures a song."),
    ("sound", "Sound and placement", "Cover art, repeatability, and which machine does which job."),
    ("station", "Station rhythm", "How far ahead the station works, and when it rests."),
]


@dataclass(frozen=True)
class Knob:
    key: str
    group: str
    label: str
    kind: str                     # number | toggle | range | key | affinity
    default: object               # a value, or a callable giving one (read when asked, so env/config changes show)
    help: str
    up: str = ""
    down: str = ""
    lo: float = 0
    hi: float = 0
    step: float = 1
    unit: str = ""
    fmt: str = ""                 # "" | "seconds" (m:ss) | "signed" | "hue" | "seed"
    off: float | None = None      # value that means "automatic" (0 for length, -1 for hue); the UI shows a switch
    off_label: str = ""
    on_label: str = ""
    start: float | None = None    # where the dial lands when switched from automatic to a value

    def base(self):
        return self.default() if callable(self.default) else self.default


KNOBS: list[Knob] = [
    # ---- Creativity
    Knob("compose_temperature", "creativity", "Boldness when writing songs", "number", 0.95,
         "How adventurous Maestro is when it plans a batch of songs.",
         "Wilder ideas and more surprising lyrics, but more messy or off-format replies.",
         "Safer, more predictable songs, but they start to sound alike.", 0.2, 1.5, 0.05),
    Knob("title_temperature", "creativity", "Boldness when renaming a song", "number", 1.0,
         "How inventive Maestro is when a title is already taken and it has to think of a new one.",
         "Stranger, more one-of-a-kind titles.", "Plainer titles that may collide again.", 0.2, 1.5, 0.05),
    Knob("compose_batch", "creativity", "Songs planned at a time", "number", lambda: settings.compose_batch,
         "How many songs Maestro plans in one go. Each one is a different genre and mood.",
         "More variety per request, but a longer wait and a bigger reply that can get cut off.",
         "Quicker plans, but Maestro is asked more often.", 1, 8, 1),
    Knob("tokens_per_song", "creativity", "Room to write each song", "number", 900,
         "How much space Maestro gets for each song in a plan (about 4 letters per unit).",
         "Longer lyrics fit, at the cost of a slower, bulkier reply.",
         "Quicker, but long songs can get cut off and then the whole plan is thrown away.", 400, 2000, 50),
    # ---- Taste engine
    Knob("like_weight", "taste", "A like is worth", "number", 5,
         "How hard a liked song pulls Maestro toward its genre and mood.",
         "Likes dominate the brief; the station repeats what you liked.",
         "Likes matter less, so more variety gets through.", 0, 20, 1, fmt="signed"),
    Knob("dislike_weight", "taste", "A dislike is worth", "number", -5,
         "How hard a disliked song pushes Maestro away from its genre and mood.",
         "Closer to zero: the dislike barely registers.",
         "More negative: Maestro steers firmly away from anything like it.", -20, 0, 1, fmt="signed"),
    Knob("replay_weight", "taste", "Each replay is worth", "number", 1,
         "A song you play again is quietly a favourite. This is the credit for each replay after the first play.",
         "Replays count for more, and can rival a like.", "Replays barely count.", 0, 5, 1, fmt="signed"),
    Knob("replay_cap", "taste", "Replays that count", "number", 3,
         "The most replays that earn credit, so one song on repeat can never outweigh a like.",
         "A song on repeat keeps climbing.", "Credit stops sooner.", 0, 10, 1),
    Knob("skip_weight", "taste", "A quick skip is worth", "number", -1,
         "The nudge away from a style when you skip it almost at once.",
         "Closer to zero: skips are forgiven.", "More negative: Maestro learns from skips faster.", -5, 0, 1, fmt="signed"),
    Knob("skip_under_s", "taste", "A skip is quick under", "number", 40,
         "How soon you have to skip for it to count as a quick skip.",
         "More skips count as a rejection.", "Only an instant skip counts.", 5, 120, 5, unit="s"),
    Knob("slot_sigma_min", "taste", "Time-of-day smoothing window", "number", 75,
         "How wide the 15-minute time-of-day bell curve is when weighting what lands at this hour.",
         "Wider window blends more of the day together.",
         "Tighter window keeps mornings, afternoons and late nights sharper.", 15, 240, 15, unit="min"),
    Knob("taste_halflife_days", "taste", "Taste memory half-life", "number", 30,
         "How many days it takes for older likes, replays and skips to carry half as much weight.",
         "Older favourites stay strong longer.",
         "Maestro adapts faster to what you are into lately.", 7, 180, 7, unit="d"),
    Knob("served_n", "taste", "Recent songs Maestro must not repeat", "number", 8,
         "How many of the latest genre-and-mood pairs the brief tells Maestro to rotate away from.",
         "More variety before a style comes back.", "Styles may return sooner.", 0, 20, 1),
    Knob("show_n", "taste", "Taste lines shown to Maestro", "number", 8,
         "How many of your strongest likes (and, separately, dislikes) Maestro is shown.",
         "A fuller picture of your taste, with a longer brief.", "Only the strongest few steer it.", 1, 20, 1),
    Knob("embed", "taste", "Look-alike hints", "toggle", lambda: bool(settings.embed),
         "Lets Maestro hear about styles that are close cousins of what you like (for example chillhop when you like lo-fi), using the embeddings worker.",
         "On: occasional fresh picks nearby.", "Off: Maestro only knows the exact genres you have rated."),
    Knob("semantic_genres", "taste", "Look-alike genres suggested", "number", 3,
         "How many close-cousin genres the hint may suggest.", "More ideas to try.", "Fewer suggestions.", 0, 6, 1),
    Knob("semantic_moods", "taste", "Look-alike moods suggested", "number", 2,
         "How many close-cousin moods the hint may suggest.", "More ideas to try.", "Fewer suggestions.", 0, 6, 1),
    Knob("semantic_avoid", "taste", "Look-alikes to steer away from", "number", 2,
         "How many cousins of what is NOT landing get flagged as things to go easy on.",
         "More warnings.", "Fewer warnings.", 0, 6, 1),
    # ---- Song shape
    Knob("song_seconds", "shape", "Song length", "number", 0,
         "How long each song should run. Left alone, the music model decides, usually 2 to 4 minutes. Maestro is also told the target so the lyrics fit.",
         "Longer songs take longer to record and use more of the GPU.",
         "Shorter songs finish sooner; very short ones feel clipped.", 30, 300, 5, fmt="seconds",
         off=0, off_label="Let the model decide", on_label="Set a length", start=180),
    Knob("bpm_range", "shape", "Tempo range", "range", [BPM_MIN, BPM_MAX],
         "Keeps every song's tempo (beats per minute) inside this window. Maestro is told, and any tempo it names outside the window is moved to the nearest edge. The full width means no limit.",
         "Pull the right end down for gentler songs.", "Pull the left end up for livelier songs.",
         BPM_MIN, BPM_MAX, 1, unit="BPM"),
    Knob("song_key", "shape", "Musical key", "key", "",
         "Asks for every song to be in one key. Leave it on Any key and Maestro chooses what suits the song.",
         "A fixed key gives the station a more consistent sound.", "Any key gives more variety."),
    Knob("genre_limit", "shape", "Genres that can be blended", "number", db.MAX_GENRES,
         "The most genres a listener can combine into one blended style.",
         "Wilder fusions, but the blend gets muddy.", "Tighter, cleaner blends.", 1, 8, 1),
    Knob("mood_chars", "shape", "Longest mood description", "number", 40,
         "How many characters a typed-in mood may have before it is trimmed.",
         "Room for a poetic mood.", "Short, punchy moods only.", 10, 80, 5, unit="letters"),
    Knob("hit_recipe", "shape", "Hit-song recipe", "toggle", True,
         "A page of songwriting craft in Maestro's instructions: hook first, a lift into the chorus, singable lines, genre-aware structure. The section tags and JSON rules always stay.",
         "On: tighter, catchier songs.", "Off: looser, freer writing."),
    # ---- Sound and placement
    Knob("art", "sound", "Cover art", "toggle", lambda: bool(settings.art),
         "Paints an AI cover for each song on an art worker.",
         "On: every song gets its own cover.", "Off: songs get a plain gradient cover and finish sooner."),
    Knob("align", "sound", "Synced lyrics", "toggle", lambda: bool(settings.align),
         "Times each lyric line to the music so the words follow along as it plays.",
         "On: the lyrics scroll in time.", "Off: lyrics show as plain text."),
    Knob("art_size", "sound", "Cover painting size", "number", 768,
         "The size, in pixels, at which a cover is painted. It is then resized to the cover size below. The art worker has to understand this setting, so older workers ignore it.",
         "Sharper covers, painted more slowly.", "Quicker, softer covers.", 256, 1024, 64, unit="px"),
    Knob("art_steps", "sound", "Cover painting effort", "number", 4,
         "How many passes the painter makes. Same worker note as above.",
         "A little more detail, a lot more time.", "Faster, rougher covers.", 1, 12, 1),
    Knob("cover_px", "sound", "Saved cover size", "number", 1000,
         "The size of the cover saved in the song file and shown in the player.",
         "Bigger files and a crisper cover.", "Smaller files.", 300, 2000, 50, unit="px"),
    Knob("seed", "sound", "Repeatable randomness", "number", 0,
         "Normally every song and cover starts from a fresh random number. Fix it and the same plan renders the same way, which makes comparing two settings fair.",
         "", "", 1, 2147483647, 1, fmt="seed", off=0, off_label="Fresh every time", on_label="Fix it", start=1234),
    Knob("hue", "sound", "Cover colour", "number", -1,
         "Normally Maestro picks a colour to suit each song's mood. Choose one to give the whole station a single colour.",
         "", "", 0, 359, 1, fmt="hue", off=-1, off_label="Maestro picks", on_label="One colour", start=24),
    Knob("affinity", "sound", "Who does which job", "affinity", lambda: {k: list(v) for k, v in settings.affinity},
         "Which machine you would like for each job. These are hints: if it is busy or offline, any other healthy worker with the skill still takes the job."),
    # ---- Station rhythm
    Knob("buffer", "station", "Songs kept ready ahead", "number", lambda: settings.buffer,
         "How many finished songs wait behind the one that is playing.",
         "Fewer pauses, but more recording for songs you may never hear.", "Less waste, with a chance of a short wait.", 0, 3, 1),
    Knob("idle_seconds", "station", "Rest after you stop listening", "number", lambda: settings.idle_seconds,
         "How long the station keeps making songs after you stop listening.",
         "Songs are ready when you come back.", "The GPU is freed sooner.", 15, 300, 5, unit="s"),
]
BY_KEY = {k.key: k for k in KNOBS}

_lock = threading.RLock()
_cache: dict[str, object] | None = None


# ---------- storage ----------
def _ensure() -> None:
    db.ex("CREATE TABLE IF NOT EXISTS maestro_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL)")


def _load() -> dict[str, object]:
    global _cache
    with _lock:
        if _cache is None:
            try:
                _ensure()
                _cache = {r["key"]: json.loads(r["value"]) for r in db.q("SELECT key, value FROM maestro_settings")}
            except Exception as e:     # a broken row or database must never stop the station: fall back to defaults
                log.warning("maestro settings unreadable, using defaults: %s", e)
                return {}
        return _cache


def forget_cache() -> None:
    global _cache
    with _lock:
        _cache = None


def _store(key: str, value) -> None:
    _ensure()
    db.ex("INSERT INTO maestro_settings(key, value, updated) VALUES(?,?,?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
          key, json.dumps(value), time.time())


def _drop(key: str) -> None:
    _ensure()
    db.ex("DELETE FROM maestro_settings WHERE key=?", key)


# ---------- reading ----------
def default(key: str):
    return BY_KEY[key].base()


def get(key: str):
    """The live value: the override if one is saved, else the default. Cheap; call it where the value is used."""
    k = BY_KEY[key]
    over = _load().get(key)
    if over is not None:
        try:
            return coerce(k, over)
        except ValueError:
            pass
    return k.base()


def changed(key: str) -> bool:
    return key in _load() and get(key) != default(key)


def system_override() -> str:
    v = _load().get(SYSTEM_KEY)
    return v if isinstance(v, str) and v.strip() else ""


def affinity() -> dict[str, list[str]]:
    return {cap: list(names) for cap, names in get("affinity").items() if names}


def pick_seed() -> int:
    fixed = int(get("seed"))
    return fixed if fixed > 0 else random.randint(0, 2**31 - 1)


# ---------- writing ----------
_NUM = re.compile(r"[-+]?\d*[.,]?\d+")


def _number(raw) -> float:
    if isinstance(raw, bool):
        raise ValueError("That is not a number.")
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip().replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    m = re.fullmatch(r"(\d+)\s*(?::|m|min)\s*(\d{1,2})\s*s?", text, re.I)   # 3:30, 3m30
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = _NUM.search(text)
    if not m:
        raise ValueError("I couldn't read " + repr(str(raw)[:20]) + " as a number.")
    return float(m.group(0).replace(",", "."))


def parse_key(raw) -> str:
    """'a min', 'F# major', 'Bb', 'c' -> 'A minor', 'F# major', 'Bb major', 'C major'. 'any' or empty -> ''."""
    text = str(raw or "").strip().replace("\u266f", "#").replace("\u266d", "b")
    if not text or text.lower() in ("any", "none", "auto", "any key"):
        return ""
    m = re.fullmatch(r"([A-Ga-g])\s*([#b]?)\s*(maj(?:or)?|min(?:or)?|m|M)?", text)
    if not m:
        raise ValueError("I couldn't read " + repr(text[:20]) + " as a key. Try A minor or F# major.")
    root = m.group(1).upper() + m.group(2)
    mode = (m.group(3) or "major")
    minor = mode.lower().startswith("min") or mode == "m"
    return root + (" minor" if minor else " major")


def coerce(k: Knob, raw):
    """Turn what the page (or a hand-written request) sent into a valid value, clamped into range."""
    if k.kind == "toggle":
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "on", "yes")
        return bool(raw)
    if k.kind == "number":
        n = _number(raw)
        if k.off is not None and n == k.off:
            return type(k.base())(k.off) if not isinstance(k.base(), float) else float(k.off)
        n = min(k.hi, max(k.lo, n))
        n = k.lo + round((n - k.lo) / k.step) * k.step
        n = min(k.hi, max(k.lo, n))
        is_int = isinstance(k.base(), int) and not isinstance(k.base(), bool)
        return int(round(n)) if is_int else round(n, 4)
    if k.kind == "range":
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise ValueError("A tempo range needs a low and a high number.")
        lo, hi = sorted((int(round(min(k.hi, max(k.lo, _number(x))))) for x in raw))
        return [lo, hi]
    if k.kind == "key":
        return parse_key(raw)
    if k.kind == "affinity":
        if not isinstance(raw, dict):
            raise ValueError("Worker hints need a job-to-machine list.")
        out = {}
        valid = {c for c, _ in CAPABILITIES}
        for cap, names in raw.items():
            if cap not in valid:
                raise ValueError("Unknown job " + repr(str(cap)[:30]) + ".")
            if isinstance(names, str):
                names = [names]
            clean = list(dict.fromkeys(" ".join(str(n).split())[:40] for n in names or [] if str(n).strip()))
            if clean:
                out[cap] = clean
        return out
    raise ValueError("Unknown knob type")


def set_many(values: dict) -> dict:
    """Validate everything first, then write: a bad value means nothing is saved. Returns the stored values."""
    clean = {}
    for key, raw in values.items():
        if key not in BY_KEY:
            raise KeyError(key)
        k = BY_KEY[key]
        try:
            clean[key] = coerce(k, raw)
        except ValueError as e:
            raise ValueError(f"{k.label}: {e}") from None
    with _lock:
        for key, val in clean.items():
            if val == default(key):
                _drop(key)
            else:
                _store(key, val)
        forget_cache()
    return clean


def reset(key: str | None = None) -> None:
    """One knob back to its default, or (key None) every knob and the raw prompt."""
    with _lock:
        _ensure()
        if key is None:
            db.ex("DELETE FROM maestro_settings")
        elif key == SYSTEM_KEY or key in BY_KEY:
            _drop(key)
        else:
            raise KeyError(key)
        forget_cache()


def set_system(text: str) -> None:
    """Save the raw SYSTEM prompt; text equal to the built-in one (or empty) removes the override."""
    from . import maestro
    text = (text or "").replace("\r\n", "\n").strip()
    with _lock:
        if not text or text == maestro.SYSTEM.strip():
            _drop(SYSTEM_KEY)
        else:
            _store(SYSTEM_KEY, text)
        forget_cache()


# ---------- what the page shows ----------
def _plain(k: Knob) -> dict:
    d = {"key": k.key, "group": k.group, "label": k.label, "kind": k.kind, "help": k.help, "up": k.up, "down": k.down,
         "value": get(k.key), "default": k.base(), "changed": changed(k.key)}
    if k.kind == "number" or k.kind == "range":
        d.update(min=k.lo, max=k.hi, step=k.step, unit=k.unit, fmt=k.fmt)
    if k.off is not None:
        d.update(off=k.off, off_label=k.off_label, on_label=k.on_label, start=k.start)
    if k.kind == "key":
        d["roots"] = KEY_ROOTS
    if k.kind == "affinity":
        d["jobs"] = [{"cap": c, "label": label} for c, label in CAPABILITIES]
    return d


def state(workers: list[dict] | None = None) -> dict:
    from . import maestro
    sysvalue = maestro.system_text()
    return {
        "groups": [{"id": gid, "title": title, "intro": intro,
                    "knobs": [_plain(k) for k in KNOBS if k.group == gid]} for gid, title, intro in GROUPS],
        "system": {"default": maestro.SYSTEM, "value": sysvalue, "changed": bool(system_override()),
                   "problems": maestro.prompt_problems(sysvalue)},
        "changed": changed_list(),
        "workers": workers or [],
    }


def changed_list() -> list[dict]:
    out = [{"key": k.key, "label": k.label, "value": get(k.key), "default": k.base()} for k in KNOBS if changed(k.key)]
    if system_override():
        out.append({"key": SYSTEM_KEY, "label": "Maestro's raw instructions", "value": "edited", "default": "built in"})
    return out
