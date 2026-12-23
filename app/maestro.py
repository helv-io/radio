"""Maestro: the station's music director.

Maestro is a persona on the existing local LLM (Qwen on the GPU worker, via the inkling-guard proxy).
It is multi-listener aware: every call is built from ONE listener's own state (keyed on their
Authelia Remote-User) — time-aware taste history (likes, dislikes, replays/repeats, skips, genre,
steers) plus an algorithmic exploration director — so there is no crosstalk between listeners.
It writes a fresh ACE prompt per track and also re-reads the listener's mood from their recent behaviour.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import time
from collections import Counter
from datetime import datetime
from typing import Iterable
from zoneinfo import ZoneInfo

from . import db, filenames, tuning
from .config import settings

log = logging.getLogger("radio.maestro")

GENRES = [
    "Pop", "Indie", "Lo-fi", "Jazz", "Soul & R&B", "Hip-hop", "Electronic", "House", "Synthwave",
    "Rock", "Folk & Acoustic", "Country", "Bossa nova", "Latin", "Reggae", "Funk", "Blues",
    "Classical", "Ambient", "Cinematic", "Metal", "80s", "90s", "Kids",
]

GENRE_HUES = {
    "pop": 330, "indie": 18, "lo-fi": 265, "jazz": 30, "soul": 345, "r&b": 345, "hip-hop": 280,
    "electronic": 200, "house": 190, "synthwave": 300, "rock": 8, "folk": 95, "acoustic": 95,
    "country": 38, "bossa": 160, "latin": 20, "reggae": 120, "funk": 45, "blues": 220,
    "classical": 42, "ambient": 185, "cinematic": 230, "metal": 0, "80s": 310, "90s": 270, "kids": 55,
}

MOODS = ["Chill", "Focus", "Happy", "Hype", "Cozy", "Melancholy", "Romantic", "Dreamy"]

MOOD_HUES = {"chill": 190, "focus": 215, "happy": 42, "hype": 8, "cozy": 24, "melancholy": 230,
             "romantic": 340, "dreamy": 280}

# Steer decay windows (minutes)
STEER_ACTIVE_MIN = 45.0
STEER_EXPIRE_MIN = 240.0  # 4 hours

# Genre adjacency map for Sideways Walk pivots when semantic neighbours aren't available
GENRE_COUSINS: dict[str, list[str]] = {
    "Pop": ["Indie", "Synthwave", "Soul & R&B", "80s", "90s", "House"],
    "Indie": ["Folk & Acoustic", "Rock", "Pop", "Lo-fi", "90s"],
    "Lo-fi": ["Jazz", "Ambient", "Hip-hop", "Bossa nova", "Soul & R&B"],
    "Jazz": ["Bossa nova", "Soul & R&B", "Blues", "Funk", "Lo-fi", "Classical"],
    "Soul & R&B": ["Funk", "Jazz", "Hip-hop", "Blues", "Pop", "90s"],
    "Hip-hop": ["Lo-fi", "Funk", "Soul & R&B", "Electronic", "90s"],
    "Electronic": ["House", "Synthwave", "Ambient", "Cinematic", "Pop"],
    "House": ["Electronic", "Funk", "Synthwave", "Pop", "90s"],
    "Synthwave": ["80s", "Electronic", "House", "Pop", "Cinematic"],
    "Rock": ["Indie", "Blues", "Metal", "90s", "80s", "Folk & Acoustic"],
    "Folk & Acoustic": ["Country", "Indie", "Blues", "Bossa nova", "Ambient"],
    "Country": ["Folk & Acoustic", "Blues", "Rock", "90s"],
    "Bossa nova": ["Jazz", "Latin", "Lo-fi", "Folk & Acoustic", "Soul & R&B"],
    "Latin": ["Bossa nova", "Funk", "Reggae", "Jazz", "Pop"],
    "Reggae": ["Funk", "Soul & R&B", "Latin", "Hip-hop", "Lo-fi"],
    "Funk": ["Soul & R&B", "House", "Jazz", "Hip-hop", "80s", "Latin"],
    "Blues": ["Jazz", "Soul & R&B", "Rock", "Country", "Folk & Acoustic"],
    "Classical": ["Cinematic", "Ambient", "Jazz", "Folk & Acoustic"],
    "Ambient": ["Cinematic", "Lo-fi", "Classical", "Electronic"],
    "Cinematic": ["Classical", "Ambient", "Synthwave", "Electronic"],
    "Metal": ["Rock", "Cinematic", "80s", "90s"],
    "80s": ["Synthwave", "Pop", "Rock", "Funk"],
    "90s": ["Rock", "Hip-hop", "Soul & R&B", "Indie", "House"],
    "Kids": ["Pop", "Folk & Acoustic", "Funk", "Reggae"],
}

TEMPO_BANDS = [
    ("downtempo / unhurried", 68, 86),
    ("mid-tempo groove", 90, 112),
    ("upbeat / driving", 116, 138),
    ("brisk / energetic", 142, 168),
]

VOCAL_TEXTURES = [
    "intimate solo vocal with sparse acoustic backing",
    "warm, layered vocal harmonies over a rich band",
    "gritty or soulful lead vocal with a tight rhythm section",
    "airy, dreamy vocal floating over synth or keys",
    "crisp rhythmic vocal delivery with punchy bass and percussion",
    "expressive storytelling vocal with room-mic organic instruments",
]

INSTRUMENTAL_TEXTURES = [
    "solo lead instrument (piano or guitar) with subtle room ambience",
    "tight groove rhythm section carrying horns or electric keys",
    "lush evolving pads and strings with gentle melodic motifs",
    "percussive, syncopated interplay with warm bass and plucked lines",
    "intimate chamber or trio arrangement with brushed drums and space",
]

TITLE_CRAFT_DIRECTIVES = [
    "a single concrete physical noun (e.g. 'Turnstile', 'Thermos', 'Cinder')",
    "a specific place or street paired with a time of day (e.g. 'Pier Nine Dusk', '4th Street at 6:10')",
    "a short fragment of overheard dialogue (e.g. 'Leave the Porch On', 'Don't Wait Up')",
    "an imperative verb phrase (e.g. 'Fold the Map', 'Keep the Receipt')",
    "a number or measurement paired with a concrete image (e.g. 'Twelve Stairs Up', 'Three Blocks West')",
    "a sharp sensory detail with zero clichés (e.g. 'Cold Brass', 'Pine Tar')",
    "an occupation or character paired with a small detail (e.g. 'Night Porter's Keys', 'Baker's Thumb')",
    "a weather or light detail grounded in a real object (e.g. 'Salt on the Bumper', 'Frost on the Latch')",
    "a crisp two-word contrast or paradox (e.g. 'Loud Truce', 'Gentle Riot')",
    "an ordinary errand, habit, or detour (e.g. 'Double-Parked', 'Wrong Exit')",
    "a household object doing an action (e.g. 'Kettle Whistles', 'Screen Door Slams')",
    "a vehicle, transit stop, or route (e.g. 'Last Ferry Out', 'Local to Astoria')",
    "a food, drink, or kitchen detail without naming coffee (e.g. 'Burnt Toast', 'Saffron Steam')",
    "a brief timestamp, season, or calendar quirk (e.g. 'Third Tuesday', 'April Detour')",
]

_TITLE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "onto", "over", "under", "your", "our", "their",
    "this", "that", "these", "those", "are", "was", "were", "been", "being", "not", "but", "all",
    "any", "can", "had", "has", "have", "her", "his", "its", "may", "new", "now", "old", "one",
    "out", "off", "own", "she", "him", "too", "two", "use", "way", "who", "you", "about", "after",
    "before", "between", "down", "just", "like", "more", "most", "much", "only", "other", "some",
    "still", "such", "than", "then", "there", "through", "very", "what", "when", "where", "while",
    "will", "without", "dont", "don't", "cant", "can't", "wont", "won't", "reprise",
})

SYSTEM = """You are Maestro, the music director and songwriter of a personal AI radio station.
You program one listener's station at a time and you care about how they feel right now.
Each song you plan is rendered by ACE Music, a text-to-music model that reads a CAPTION
(how the song sounds) and LYRICS (with section tags). You write original songs only.

CAPTION rules (150-450 characters): describe what a listener hears, in English. Name a specific
genre/style, the voice (gender, register, manner) or "instrumental", the instruments that carry it,
mood and energy arc, production/mix, and a tempo hint like "96 BPM". No artist or song names. No
contradictions.

LYRICS rules (vocal songs): original, singable, vivid and specific (not generic filler), one phrase
per line. FORMATTING is a hard requirement, never plain run-together text. Every section MUST start
with its bracketed tag on its OWN line. Short arrangement notes after the section name are allowed and
encouraged, e.g. [Verse 1 - Soft Female Vocal, Piano Only], [Pre-Chorus], [Chorus - Full Band, Stacked
Harmonies], [Bridge], [Final Chorus], [Outro]. There MUST be exactly one blank line between consecutive
sections, and NO blank lines within a section (one phrase per line). Because "lyrics" is a JSON string,
encode a line break inside a section as \\n and the blank line between sections as \\n\\n, and never put a raw
line break, an unescaped quote or any control character inside a JSON string. CAPITALIZATION is a hard
requirement too: write lyrics in normal sentence case, the way song lyrics are printed. Every sung line starts
with a capital letter, the pronoun "I" and its contractions (I'm, I'll, I've, I'd) are always capitalized, and
names keep their capitals. Never write lyrics in ALL CAPS and never write them all in lowercase. Section tags are
capitalized the same way, e.g. [Verse 1], [Pre-Chorus], [Chorus], [Bridge], [Outro]. Example:
"[Verse 1]\nline one\nline two\nline three\n\n[Pre-Chorus]\nline one\nline two\n\n[Chorus - Full Band]\nhook line one\nhook line two\n\n[Verse 2]\nline one\nline two\n\n[Outro]\nline one".
Write the chorus words out every time it returns. Aim for a 2-4 minute song: two verses, a chorus sung
2-3 times, usually a bridge. 120-260 words. Lyrics are usually English unless the listener's steer or
the genre (e.g. bossa nova, latin) calls for another language.
HIT CRAFT (vocal songs). This shapes WHAT you write inside the format above and never changes it: tags, one
phrase per line, one blank line between sections and the chorus written out in full every time stay exactly as required.
- Hook first. Pick ONE hook before writing: a plain, conversational phrase of 3-8 syllables, one idea, singable
  after one hearing. It is or holds the title. Open the chorus with it, often close on it too, and repeat it
  2-3 times per chorus, changing only the last repeat (a swapped word, a twist, a short tag).
- Lift and contrast. Verses are lower, quieter and specific, and each moves the story on. A Pre-Chorus (2-4
  short lines, genre permitting) climbs and ends unresolved. The Chorus is the emotional thesis in the simplest
  words, with a bigger arrangement noted in its tag. Reach the first chorus early: Verse 1 of about 4-8 lines.
- Singable lines. Write as people talk: contractions, everyday words, 4-8 words a line, natural stress on the
  beat, no padding or filler unless it IS the hook. Simple rhymes, never forced.
- Specific and true. One point of view (a clear I speaking to a clear you), one emotional idea, concrete nouns,
  strong verbs, a fresh image per section, no cliches.
- Bridge, only when it earns its place: something NEW (a reveal, decision or the other person's view) that
  changes the feel, so the last Chorus lands differently. It does not repeat the title.
- Genre first, formula second. Pop, dance, R&B: Pre-Chorus, early hook, a chant or tag is fine. Country, folk:
  story verses with names, places and objects, the title often on the chorus's last line, the Bridge is the
  twist, no Pre-Chorus. Rock, indie: a riff or chant can be the hook. Hip-hop: denser Verse lines with internal
  rhyme over a short sung [Chorus] hook. Blues: a line, its repeat with a twist, then the answer. Jazz, bossa
  nova, lo-fi, ambient, cinematic: fewer words, space, subtler hook, Pre-Chorus and Bridge optional. Never force
  a pop structure on a style that does not use one.
INSTRUMENTAL songs: "lyrics" is a list of section tags only, no sung lines, with the same hard
formatting (each tag on its own line, exactly one blank line between tags, encoded as \\n\\n), e.g.
"[Intro - Felt Piano]\n\n[Theme A - Brushed Drums Enter]\n\n[Solo - Muted Trumpet]\n\n[Outro - Fade]",
and the caption must contain "instrumental, no vocals".

TITLE: short, evocative, Title Case, no quotes, no "feat.", no track numbers. Follow each track's title-craft
directive and avoid any banned overused words.

MOOD: the listener's mood is a first-class input. If they set one, every song must serve it (energy,
tempo, harmony, lyric themes). If they did not, infer it from their signals (likes, quick skips,
steers, time of day). Either way, also report how you read their mood now, in 1-3 words, so the
station can adapt: e.g. they keep skipping slow songs while set to "chill" -> "upbeat chill".

LISTENER WISHES: the brief may include, in the listener's own words, the energy they want, where they
are putting the music on, an era they love, and instruments they love hearing. These are wishes, not a
checklist to recite and not technical directions. Honor each one in the sound of every song, the way you
honor a mood they set. Weave them into the caption, the arrangement and the lyric images.

PROGRAMMING: run the station like a well-curated radio show. Across a session, deliberately rotate
genre, mood, tempo and voice. Variety matters as much as fit. Never serve the same genre or the same
mood back-to-back unless that genre or mood is pinned, and never repeat an earlier title. Likes,
dislikes, plays and skips in the brief are WEIGHTS — a pull toward or a push away by magnitude — not
an instruction to clone the last song that landed. Follow the per-track creative directives (HOME BASE,
SIDEWAYS WALK, WILD LEAP) when provided. When you plan several songs at once, make each one a distinct
genre and a distinct mood. If a genre is pinned, honor it and vary mood, tempo, voice and
instrumentation within it. If a mood is set, every song still serves that mood and the other axes vary.
Cluster on one style only when a genre or a mood is pinned, or an active recent steer asks for that style.

Reply with JSON only: {"mood_read": str (1-3 words), "mood_reason": str (one short sentence, addressed
to the listener, warm, no technical words), "tracks": [{"title": str, "genre": str (2-4 words),
"mood": str (1-3 words), "hue": int 0-359 (a colour that fits the mood, for the cover art),
"art": str (the cover artwork: ONE concrete, evocative image in 15-40 words - subject, setting, light,
colours; warm, inviting and tasteful like a beautiful indie record sleeve; places, objects, nature, light,
animals or small distant figures, no close-up faces; never text, letters, titles, logos or signs),
"caption": str, "lyrics": str}]}"""


HIT_START = "HIT CRAFT (vocal songs)."
HIT_END = "INSTRUMENTAL songs:"


def strip_hit_recipe(text: str) -> str:
    """The prompt without the HIT CRAFT block (the hit-recipe dial). Text without those markers is returned as is."""
    i = text.find(HIT_START)
    j = text.find(HIT_END, i) if i >= 0 else -1
    return text if i < 0 or j < 0 else text[:i] + text[j:]


def system_text() -> str:
    """The instructions as saved: the edited prompt from /dev, or the built-in SYSTEM. Before the hit-recipe dial."""
    return tuning.system_override() or SYSTEM


def system_prompt() -> str:
    """What Maestro is actually sent: system_text(), minus the hit recipe when that dial is off."""
    text = system_text()
    return text if tuning.get("hit_recipe") else strip_hit_recipe(text)


def prompt_problems(text: str) -> list[str]:
    """Plain-English warnings when a prompt would lose the bracketed [Section] lyric format or the JSON-only reply."""
    out = []
    if not re.search(r"\[(?:Verse|Chorus|Intro)[^\]\n]*\]", text):
        out.append("It no longer shows the bracketed section tags, such as [Verse 1] and [Chorus]. "
                   "Songs may come back without them, and the lyric syncing relies on them.")
    if not re.search(r"own line", text, re.I):
        out.append("It no longer says each section tag must sit on its own line.")
    if not re.search(r"blank line", text, re.I):
        out.append("It no longer asks for exactly one blank line between sections.")
    if not re.search(r"JSON only", text, re.I):
        out.append("It no longer says to reply with JSON only. The station cannot read a reply with chatter around it.")
    elif '"tracks"' not in text or '"lyrics"' not in text or '"caption"' not in text:
        out.append("The JSON shape is incomplete: the reply needs a tracks list in which each song has a title, caption and lyrics.")
    return out


def listener_wishes(s: dict) -> list[str]:
    """Turn the personal answers into lines for the song brief. Empty answers add nothing."""
    lines = []
    energy, scene, era = (s.get("energy") or "").strip(), (s.get("scene") or "").strip(), (s.get("era") or "").strip()
    inst = s.get("instruments") or []
    if isinstance(inst, str):
        inst = [inst] if inst.strip() else []
    if energy:
        lines.append(f"How they want the music to feel, energy-wise: {energy}. "
                     "Let tempo, dynamics and how full the arrangement is follow this.")
    if scene:
        lines.append(f"Where they are putting the music on: {scene}. "
                     "Let that place and moment color the sounds and the images in the lyrics.")
    if era:
        lines.append(f"An era they keep coming back to: {era}. "
                     "Let the production, harmony and feel take after that time. Never name a real artist or song.")
    if inst:
        lines.append("Instruments they love hearing, so let these carry the song: " + ", ".join(inst) + ".")
    return lines


def shape_lines() -> list[str]:
    """Brief lines for the Song shape dials. At their defaults they add nothing, so the brief is unchanged."""
    lines = []
    lo, hi = tuning.get("bpm_range")
    if (lo, hi) != (tuning.BPM_MIN, tuning.BPM_MAX):
        lines.append(f"Tempo: every song must sit between {lo} and {hi} BPM. Say the BPM in the caption.")
    if tuning.get("song_key"):
        lines.append(f"Key: write every song in {tuning.get('song_key')} and name the key in the caption.")
    secs = int(tuning.get("song_seconds"))
    if secs:
        lines.append(f"Length: aim for songs of about {secs // 60}:{secs % 60:02d}. Size the lyrics to fit "
                     f"(about {max(40, round(secs * 1.1))} words if sung) and plan the sections for that length.")
    return lines


def enforce_shape(caption: str) -> str:
    """Hold the caption to the tempo window and key dial: a BPM outside the window moves to the nearest edge."""
    lo, hi = tuning.get("bpm_range")
    if (lo, hi) != (tuning.BPM_MIN, tuning.BPM_MAX):
        caption = re.sub(r"(\d{2,3})(\s*BPM)", lambda m: f"{min(hi, max(lo, int(m.group(1))))}{m.group(2)}", caption, flags=re.I)
        if not re.search(r"\d{2,3}\s*BPM", caption, re.I):
            caption = f"{caption.rstrip('. ')}, {(lo + hi) // 2} BPM"
    key = tuning.get("song_key")
    if key and key.lower() not in caption.lower():
        caption = f"{caption.rstrip('. ')}, in {key}"
    return caption


def _as_local(now: datetime | None = None) -> datetime:
    tz = ZoneInfo(settings.tz)
    if now is None:
        return datetime.now(tz)
    return now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)


def _ago(ts: float, now_ts: float | None = None) -> str:
    ref = time.time() if now_ts is None else now_ts
    m = max(0, int((ref - ts) / 60))
    return f"{m} min ago" if m < 120 else f"{m // 60} h ago" if m < 2880 else f"{m // 1440} days ago"


_GENRE_CANON = {g.lower(): g for g in GENRES}
_MOOD_CANON = {m.lower(): m for m in MOODS}


def _genre_parts(genre: str) -> list[str]:
    """'Lo-fi + Jazz' -> ['Lo-fi', 'Jazz'], via norm_genres, de-duplicated, known names canonical."""
    out, seen = [], set()
    for piece in re.split(r"\s*\+\s*", genre or ""):
        for g in db.norm_genres(piece):
            name = _GENRE_CANON.get(g.lower(), g)
            if name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
    return out


def _weight_line(pairs: list[tuple[str, int]]) -> str:
    return ", ".join(f"{name} {score:+d}" for name, score in pairs)


# ---------- Smooth 15-minute weekday/weekend time-slot taste model ----------

def slot_of(dt: datetime) -> int:
    """Quantize a local datetime to one of 96 daily 15-minute slots (0..95)."""
    return (dt.hour * 60 + dt.minute) // 15


def slot_distance_minutes(s1: int, s2: int) -> float:
    """Circular distance in minutes between two 15-minute slots on a 24h clock."""
    d = abs(s1 - s2) % 96
    return min(d, 96 - d) * 15.0


def _day_affinity(ev_dt: datetime, now_dt: datetime) -> float:
    """Day-of-week affinity normalized so exact weekday = 1.0 (1.25x same-class, 5x cross-class)."""
    if ev_dt.weekday() == now_dt.weekday():
        return 1.0
    ev_weekend = ev_dt.weekday() >= 5
    now_weekend = now_dt.weekday() >= 5
    return 0.8 if ev_weekend == now_weekend else 0.2


def _time_slot_weight(ev_ts: float, now_dt: datetime, *, sigma_min: float, halflife_days: float,
                      min_slot_factor: float = 0.0) -> float:
    """Smooth Gaussian 15-min slot x day-of-week affinity x exponential recency decay."""
    tz = now_dt.tzinfo or ZoneInfo(settings.tz)
    ev_dt = datetime.fromtimestamp(ev_ts, tz)
    dist_min = slot_distance_minutes(slot_of(ev_dt), slot_of(now_dt))
    gauss = math.exp(-0.5 * (dist_min / max(1.0, sigma_min)) ** 2)
    slot_factor = max(min_slot_factor, gauss * _day_affinity(ev_dt, now_dt))
    age_days = max(0.0, (now_dt.timestamp() - ev_ts) / 86400.0)
    recency = 0.5 ** (age_days / max(1.0, halflife_days))
    return slot_factor * recency


def _daypart_label(dt: datetime) -> str:
    day_class = "weekend" if dt.weekday() >= 5 else "weekday"
    h = dt.hour
    part = ("late night" if h < 5 else "morning" if h < 12 else "afternoon" if h < 17
            else "evening" if h < 21 else "late night")
    return f"{day_class} {part}"


def taste_weights(user: str, *, now: datetime | None = None,
                  time_aware: bool = True) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Net pull per normalized genre and per mood. Returns (landing, avoid), strongest first.

    Time-aware mode weights each signal (likes, dislikes, replays/repeats, quick skips) by:
      - Gaussian kernel over circular 15-minute slot distance (sigma = slot_sigma_min, default 75 min),
      - Day-of-week affinity (exact weekday 1.0, same weekday/weekend class 0.8, cross-class 0.2),
      - Exponential recency decay (half-life = taste_halflife_days, default 30 days).
    Hard dislikes keep a 0.5 floor across time slots so hated genres never sneak back in.
    Falls back gracefully to tracks.created for any historical ratings/plays without event rows.
    """
    if user == "guest":   # ticket songs: no history of their own to lean on, and they never feed anyone's taste
        return [], []
    now_dt = _as_local(now)
    now_ts = now_dt.timestamp()
    like_w, dislike_w = int(tuning.get("like_weight")), int(tuning.get("dislike_weight"))
    play_w, play_cap = int(tuning.get("replay_weight")), int(tuning.get("replay_cap"))
    skip_w, skip_under = int(tuning.get("skip_weight")), float(tuning.get("skip_under_s"))
    show_n = int(tuning.get("show_n"))
    sigma_min = float(tuning.get("slot_sigma_min"))
    halflife_days = float(tuning.get("taste_halflife_days"))

    scores: dict[str, float] = {}
    labels: dict[str, str] = {}

    def add(kind: str, name: str, delta: float) -> None:
        name = " ".join((name or "").split())
        if not name or not delta:
            return
        canon = (_MOOD_CANON if kind == "mood" else _GENRE_CANON).get(name.lower(), name)
        key = kind + ":" + canon.lower()
        labels.setdefault(key, f"mood {canon}" if kind == "mood" else canon)
        scores[key] = scores.get(key, 0.0) + delta

    def credit(genre: str | None, mood: str | None, delta: float) -> None:
        if not delta:
            return
        for g in _genre_parts(genre or ""):
            add("genre", g, delta)
        add("mood", mood or "", delta)

    def weight_of(ts: float, *, min_slot: float = 0.0) -> float:
        if not time_aware:
            age_days = max(0.0, (now_ts - ts) / 86400.0)
            return 0.5 ** (age_days / max(1.0, halflife_days))
        return _time_slot_weight(ts, now_dt, sigma_min=sigma_min, halflife_days=halflife_days,
                                 min_slot_factor=min_slot)

    tracks = {t["id"]: t for t in db.q(
        "SELECT id, genre, mood, rating, plays, created FROM tracks WHERE user=? AND is_single=0 AND station_id IS NULL", user)}
    vibe_plays = db.q("SELECT value, ts FROM events WHERE user=? AND kind='vibe_play' ORDER BY ts ASC", user)
    if not tracks and not vibe_plays:
        return [], []

    # Index latest like/dislike timestamps, repeat timestamps, and quick skips from events
    rate_ts: dict[tuple[str, str], float] = {}
    repeat_events: dict[str, list[float]] = {}
    quick_skips: list[tuple[str, float]] = []
    for e in db.q("""SELECT kind, value, track_id, ts FROM events
                     WHERE user=? AND kind IN ('like', 'dislike', 'repeat', 'skip') AND track_id IS NOT NULL
                     ORDER BY ts ASC""", user):
        tid, kind, ts = e["track_id"], e["kind"], float(e["ts"])
        if tid not in tracks:
            continue
        if kind in ("like", "dislike"):
            rate_ts[(tid, kind)] = ts
        elif kind == "repeat":
            repeat_events.setdefault(tid, []).append(ts)
        elif kind == "skip":
            try:
                pos = float(e["value"])
            except (TypeError, ValueError):
                continue
            if pos < skip_under:
                quick_skips.append((tid, ts))

    # Index timestamped replays from plays table
    plays_by_track: dict[str, list[tuple[float, str]]] = {}
    for p in db.q("SELECT track_id, ts, source FROM plays WHERE user=? ORDER BY ts ASC", user):
        tid = p["track_id"]
        if tid in tracks:
            plays_by_track.setdefault(tid, []).append((float(p["ts"]), p["source"] or "fresh"))

    for tid, t in tracks.items():
        rating, plays = int(t["rating"] or 0), int(t["plays"] or 0)
        created = float(t["created"] or now_ts)
        if rating > 0 and like_w:
            ts = rate_ts.get((tid, "like"), created)
            credit(t["genre"], t["mood"], like_w * weight_of(ts))
        elif rating < 0 and dislike_w:
            ts = rate_ts.get((tid, "dislike"), created)
            credit(t["genre"], t["mood"], dislike_w * weight_of(ts, min_slot=0.5))

        if rating >= 0 and play_w and play_cap > 0:
            replay_ts: list[float] = []
            seen_first = False
            for pts, src in plays_by_track.get(tid, []):
                if src == "replay":
                    replay_ts.append(pts)
                elif seen_first:
                    replay_ts.append(pts)
                else:
                    seen_first = True
            # Merge standalone repeat events not already paired with a plays(source='replay') row
            for rts in repeat_events.get(tid, []):
                if not any(abs(rts - pts) <= 5.0 for pts in replay_ts):
                    replay_ts.append(rts)
            # Legacy fallback: if tracks.plays > 1 has replays with no plays/repeat rows, credit at created ts
            missing = max(0, (plays - 1) - len(replay_ts))
            if missing:
                replay_ts.extend([created] * missing)
            if replay_ts:
                replay_ts.sort(reverse=True)
                for rts in replay_ts[:play_cap]:
                    credit(t["genre"], t["mood"], play_w * weight_of(rts))

    for tid, ts in quick_skips:
        t = tracks[tid]
        credit(t["genre"], t["mood"], skip_w * weight_of(ts, min_slot=0.25))

    # Timestamped Vibe plays feed the same time-of-day + weekday/weekend taste model.
    for ev in vibe_plays:
        try:
            vp = json.loads(ev["value"] or "{}")
        except Exception:
            continue
        ts = float(ev["ts"])
        w = like_w * weight_of(ts)
        if not w:
            continue
        gs = vp.get("genres") or ([] if not vp.get("genre") else [vp["genre"]])
        for g in gs:
            add("genre", str(g), w)
        if vp.get("mood"):
            add("mood", str(vp["mood"]), w)

    rounded = {k: int(round(v)) for k, v in scores.items() if abs(v) >= 0.5}
    landing = sorted(((labels[k], v) for k, v in rounded.items() if v > 0), key=lambda it: (-it[1], it[0].lower()))
    avoid = sorted(((labels[k], v) for k, v in rounded.items() if v < 0), key=lambda it: (it[1], it[0].lower()))
    return landing[:show_n], avoid[:show_n]


def _served_bit(genre: str, mood: str) -> str:
    g, m = " ".join((genre or "").split()), " ".join((mood or "").split())
    if g and m:
        return f"{g} / {m}"
    return g or (f"mood {m}" if m else "")


def clock_line(user: str, now: datetime) -> str:
    """The opening line of the brief. One format, so a dry run shows the same clock the prompt used."""
    return f"Listener: {user}. Local time: {now:%A %-I:%M %p}."


def served_rotation(user: str) -> list[str]:
    """Newest few genre/mood pairs (8 by default), in the order the brief tells Maestro not to repeat."""
    bits = []
    for t in db.q("SELECT genre, mood FROM tracks WHERE user=? AND is_single=0 AND station_id IS NULL ORDER BY created DESC LIMIT ?", user, int(tuning.get("served_n"))):
        bit = _served_bit(t["genre"], t["mood"])
        if bit:
            bits.append(bit)
    return bits


def semantic_lines(semantic: dict | None) -> list[str]:
    """Optional lines from taste.semantic() (embeddings). They refine the weights and never replace them."""
    if not semantic:
        return []
    out = []
    near = list(semantic.get("genres") or []) + [f"mood {m}" for m in semantic.get("moods") or []]
    if near:
        out.append("Close cousins of what is landing that they have not tried yet (semantic neighbours: worth an "
                   "occasional fresh pick; the weights above still rule): " + ", ".join(near) + ".")
    if semantic.get("avoid_genres"):
        out.append("Close cousins of what is NOT landing (go easy on these too): "
                   + ", ".join(semantic["avoid_genres"]) + ".")
    return out


# ---------- Steer decay / TTL ----------

def classify_steers(user: str, *, steer: str | None = None,
                    now: datetime | None = None) -> tuple[list[dict], list[dict]]:
    """Split recent steers into (active <= 45m, fading 45m..4h); drop anything older than 4h."""
    now_dt = _as_local(now)
    now_ts = now_dt.timestamp()
    rows = db.q("SELECT value, ts FROM events WHERE user=? AND kind='steer' ORDER BY ts DESC LIMIT 8", user)
    items = [{"value": r["value"], "ts": float(r["ts"])} for r in rows if (r["value"] or "").strip()]
    fresh = " ".join((steer or "").split())[:300]
    if fresh:
        items = [{"value": fresh, "ts": now_ts}, *items]
    active: list[dict] = []
    fading: list[dict] = []
    for item in items:
        age_min = (now_ts - item["ts"]) / 60.0
        if age_min < -1.0:
            continue   # steer recorded after a simulated historical dry-run clock
        if age_min <= STEER_ACTIVE_MIN:
            active.append(item)
        elif age_min <= STEER_EXPIRE_MIN:
            fading.append(item)
    return active[:3], fading[:3]


# ---------- Structural anti-repetition for titles ----------

def _title_stem(word: str) -> str:
    """Lightweight English stemmer for title repetition detection (e.g. 'lanterns'->'lantern', 'boats'->'boat')."""
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ing") and len(w) > 5:
        base = w[:-3]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        return base
    if w.endswith("ed") and len(w) > 4:
        base = w[:-2]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        return base
    if w.endswith("es") and len(w) > 4 and w.endswith(("shes", "ches", "xes", "zes", "ses", "oes")):
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
        return w[:-1]
    return w


def title_content_stems(title: str) -> set[str]:
    """Normalized content-word stems from a title, excluding stopwords."""
    out: set[str] = set()
    for raw in re.findall(r"[A-Za-z][A-Za-z']*", title or ""):
        low = raw.lower().replace("'", "")
        if len(low) < 3 or low in _TITLE_STOPWORDS:
            continue
        stem = _title_stem(low)
        if len(stem) >= 3 and stem not in _TITLE_STOPWORDS:
            out.add(stem)
    return out


def overused_title_stems(user: str, *, recent_n: int = 40, top_n: int = 18) -> list[str]:
    """Compact list of the most overused content stems from the listener's recent titles."""
    rows = db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT ?", user, recent_n)
    if not rows:
        return []
    counts: Counter[str] = Counter()
    first_seen: dict[str, int] = {}
    for idx, r in enumerate(rows):
        for stem in title_content_stems(r["title"]):
            counts[stem] += 1
            first_seen.setdefault(stem, idx)
    ranked = sorted(counts.keys(), key=lambda s: (-counts[s], first_seen[s], s))
    repeated = [s for s in ranked if counts[s] >= 2]
    if len(repeated) >= top_n:
        return repeated[:top_n]
    extras = [s for s in ranked if counts[s] == 1 and first_seen[s] < 12]
    return (repeated + extras)[:top_n]


def title_collides(candidate: str, existing_titles: Iterable[str]) -> str | None:
    """Return the colliding existing title if candidate matches exactly or shares a distinctive core stem."""
    cand_norm = filenames.track_stem(candidate)
    cand_stems = title_content_stems(candidate)
    cand_core = {s for s in cand_stems if len(s) >= 4}
    for other in existing_titles:
        if not other:
            continue
        if filenames.track_stem(other) == cand_norm:
            return other
        other_stems = title_content_stems(other)
        if not cand_stems or not other_stems:
            continue
        shared_core = cand_core & {s for s in other_stems if len(s) >= 4}
        if shared_core:
            return other
        if len(cand_stems) <= 2 and (cand_stems & other_stems):
            return other
    return None


def pick_title_craft(rng: random.Random | None = None, exclude: set[str] | None = None) -> str:
    r = rng or random
    pool = [d for d in TITLE_CRAFT_DIRECTIVES if not exclude or d not in exclude] or list(TITLE_CRAFT_DIRECTIVES)
    return r.choice(pool)


# ---------- Algorithmic Exploration Director ----------

def recent_quick_skips(user: str, *, now: datetime | None = None, window_min: int = 30) -> int:
    """Count quick skips by this listener in the last window_min minutes."""
    if user == "guest":
        return 0
    now_ts = _as_local(now).timestamp()
    skip_under = float(tuning.get("skip_under_s"))
    row = db.one("""SELECT COUNT(*) AS n FROM events
                    WHERE user=? AND kind='skip' AND ts >= ? AND ts <= ? AND CAST(value AS REAL) < ?""",
                 user, now_ts - window_min * 60.0, now_ts, skip_under)
    return int(row["n"] if row else 0)


def move_probabilities(recent_skips: int) -> tuple[float, float, float]:
    """(home_base, sideways, wild_leap) probabilities, shifting toward exploration under skip pressure."""
    if recent_skips >= 2:
        return (0.10, 0.45, 0.45)
    if recent_skips == 1:
        return (0.25, 0.45, 0.30)
    return (0.55, 0.30, 0.15)


def _tempo_band_label(band: tuple[str, int, int]) -> str:
    label, lo, hi = band
    dial_lo, dial_hi = tuning.get("bpm_range")
    if (dial_lo, dial_hi) != (tuning.BPM_MIN, tuning.BPM_MAX):
        lo = max(lo, int(dial_lo))
        hi = min(hi, int(dial_hi))
        if lo > hi:
            return f"{dial_lo}-{dial_hi} BPM"
    return f"{label} ({lo}-{hi} BPM)"


def plan_slots(user: str, s: dict, n: int, *, now: datetime | None = None, steer: str | None = None,
               semantic: dict | None = None,
               landing: list[tuple[str, int]] | None = None,
               avoid: list[tuple[str, int]] | None = None,
               rng: random.Random | None = None) -> list[dict]:
    """Choose concrete per-track creative directives (HOME BASE / SIDEWAYS WALK / WILD LEAP).

    Respects pinned genres/moods, avoids hard-disliked genres/moods, pivots toward exploration when
    recent quick skips occur, and ensures each slot in the batch gets distinct tempo, texture, and
    title-craft directives.
    """
    r = rng or random.Random()
    now_dt = _as_local(now)
    if landing is None or avoid is None:
        landing, avoid = taste_weights(user, now=now_dt)

    pinned_genres = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    pinned_mood = (s.get("mood") or "").strip()
    vocals = bool(s.get("vocals", True))

    avoid_genres = {name.lower() for name, _ in avoid if not name.startswith("mood ")}
    avoid_moods = {name[5:].lower() for name, _ in avoid if name.startswith("mood ")}
    if semantic and semantic.get("avoid_genres"):
        avoid_genres.update(g.lower() for g in semantic["avoid_genres"])

    top_genres = [name for name, _ in landing if not name.startswith("mood ")]
    top_moods = [name[5:] for name, _ in landing if name.startswith("mood ")]

    last20 = db.q("SELECT genre, mood FROM tracks WHERE user=? ORDER BY created DESC LIMIT 20", user)
    recent20_genres: set[str] = set()
    recent20_moods: set[str] = set()
    for row in last20:
        for g in _genre_parts(row["genre"] or ""):
            recent20_genres.add(g.lower())
        if row["mood"]:
            recent20_moods.add(row["mood"].strip().lower())
    just_served_genres: set[str] = set()
    for row in last20[:4]:
        for g in _genre_parts(row["genre"] or ""):
            just_served_genres.add(g.lower())

    skips = recent_quick_skips(user, now=now_dt)
    p_home, p_side, p_leap = move_probabilities(skips)

    sideways_pool: list[str] = []
    if semantic and semantic.get("genres"):
        sideways_pool.extend(semantic["genres"])
    for tg in top_genres[:4]:
        sideways_pool.extend(GENRE_COUSINS.get(tg, []))
    sideways_pool = [g for g in dict.fromkeys(sideways_pool)
                     if g.lower() not in avoid_genres and g.lower() not in just_served_genres]
    if not sideways_pool:
        sideways_pool = [g for g in GENRES if g.lower() not in avoid_genres and g.lower() not in just_served_genres]

    leap_genres = [g for g in GENRES if g.lower() not in recent20_genres and g.lower() not in avoid_genres and g != "Kids"]
    if not leap_genres:
        leap_genres = [g for g in GENRES if g.lower() not in just_served_genres and g.lower() not in avoid_genres and g != "Kids"]
    leap_moods = [m for m in MOODS if m.lower() not in recent20_moods and m.lower() not in avoid_moods]
    if not leap_moods:
        leap_moods = [m for m in MOODS if m.lower() not in avoid_moods]

    bands = list(TEMPO_BANDS)
    r.shuffle(bands)
    textures = list(VOCAL_TEXTURES if vocals else INSTRUMENTAL_TEXTURES)
    r.shuffle(textures)
    crafts = list(TITLE_CRAFT_DIRECTIVES)
    r.shuffle(crafts)

    used_genres: set[str] = set()
    used_moods: set[str] = set()
    slots: list[dict] = []

    for i in range(n):
        roll = r.random()
        move = "HOME BASE" if roll < p_home else "SIDEWAYS WALK" if roll < p_home + p_side else "WILD LEAP"
        tempo_str = _tempo_band_label(bands[i % len(bands)])
        texture_str = textures[i % len(textures)]
        craft_str = crafts[i % len(crafts)]

        genre_hint: str | None = None
        mood_hint: str | None = None

        if pinned_genres and pinned_mood:
            directive = (f"Honor pinned {db.genre_label(pinned_genres)} + {pinned_mood}; "
                         f"carve a distinct era, arrangement and lyrical angle.")
        elif pinned_genres:
            mood_cands = [m for m in (top_moods if move == "HOME BASE" else leap_moods if move == "WILD LEAP" else MOODS)
                          if m.lower() not in avoid_moods and m.lower() not in used_moods]
            mood_hint = r.choice(mood_cands) if mood_cands else None
            if mood_hint:
                used_moods.add(mood_hint.lower())
            extra = f"pivot mood toward {mood_hint}" if mood_hint else "pivot to a fresh mood"
            directive = f"Honor pinned {db.genre_label(pinned_genres)}, {extra} with a fresh era and instrumentation."
        elif pinned_mood:
            pool = (
                [g for g in top_genres if g.lower() not in just_served_genres and g.lower() not in used_genres]
                if move == "HOME BASE" else
                [g for g in sideways_pool if g.lower() not in used_genres]
                if move == "SIDEWAYS WALK" else
                [g for g in leap_genres if g.lower() not in used_genres]
            )
            genre_hint = r.choice(pool) if pool else None
            if genre_hint:
                used_genres.add(genre_hint.lower())
            if move == "HOME BASE":
                directive = f"Serve pinned mood {pinned_mood} inside a time-slot favourite" + (f" (e.g. {genre_hint})." if genre_hint else ".")
            elif move == "SIDEWAYS WALK":
                directive = f"Keep pinned mood {pinned_mood}, walk sideways into an adjacent genre" + (f" (e.g. {genre_hint})." if genre_hint else ".")
            else:
                directive = f"Keep pinned mood {pinned_mood}, leap to an unvisited genre outside the last 20 tracks" + (f" (e.g. {genre_hint})." if genre_hint else ".")
        else:
            if move == "HOME BASE":
                g_pool = [g for g in top_genres if g.lower() not in just_served_genres and g.lower() not in used_genres]
                m_pool = [m for m in top_moods if m.lower() not in used_moods]
                genre_hint = r.choice(g_pool) if g_pool else None
                mood_hint = r.choice(m_pool) if m_pool else None
                if genre_hint:
                    used_genres.add(genre_hint.lower())
                if mood_hint:
                    used_moods.add(mood_hint.lower())
                hint = " / ".join(x for x in (genre_hint, mood_hint) if x)
                directive = ("Lean into this weekday/time slot's top pull"
                             + (f" (e.g. {hint})" if hint else "")
                             + " without cloning earlier tracks.")
            elif move == "SIDEWAYS WALK":
                g_pool = [g for g in sideways_pool if g.lower() not in used_genres]
                genre_hint = r.choice(g_pool) if g_pool else None
                if genre_hint:
                    used_genres.add(genre_hint.lower())
                keep_mood = top_moods[0] if top_moods else None
                directive = ("Keep the time-slot feel"
                             + (f" ({keep_mood})" if keep_mood else "")
                             + ", deliberately pivot genre/era/vocal style to an adjacent or underplayed pick"
                             + (f" (e.g. {genre_hint})." if genre_hint else "."))
            else:
                g_pool = [g for g in leap_genres if g.lower() not in used_genres]
                m_pool = [m for m in leap_moods if m.lower() not in used_moods]
                genre_hint = r.choice(g_pool) if g_pool else None
                mood_hint = r.choice(m_pool) if m_pool else None
                if genre_hint:
                    used_genres.add(genre_hint.lower())
                if mood_hint:
                    used_moods.add(mood_hint.lower())
                hint = " / ".join(x for x in (genre_hint, mood_hint) if x)
                directive = ("Jump to a genuinely unvisited genre/mood corner outside the last 20 tracks"
                             + (f" (e.g. {hint})" if hint else "")
                             + ", still respecting the avoid list.")

        slots.append({
            "index": i + 1,
            "move": move,
            "directive": directive,
            "genre_hint": genre_hint,
            "mood_hint": mood_hint,
            "tempo_band": tempo_str,
            "texture": texture_str,
            "title_craft": craft_str,
        })
    return slots


def time_slot_context_line(user: str, now: datetime, landing: list[tuple[str, int]]) -> str | None:
    """Human-readable summary of this weekday/15-min time slot's taste vs overall taste."""
    if user == "guest":
        return None
    overall_landing, _ = taste_weights(user, now=now, time_aware=False)
    if not landing and not overall_landing:
        return None
    window = f"{now:%A %-I:%M %p} ({_daypart_label(now)})"
    if landing:
        slot_names = {n for n, _ in landing[:4]}
        contrast = [(n, v) for n, v in overall_landing if n not in slot_names][:3]
        line = f"Time-slot taste for {window}: strongest pull right now is {_weight_line(landing[:4])}."
        if contrast:
            line += f" (At other times of the week they also like: {_weight_line(contrast)}.)"
        return line
    return (f"Time-slot taste for {window}: no strong history in this weekday/time window yet; "
            f"overall favourites to draw loosely from: {_weight_line(overall_landing[:5])}.")


def taste_brief(user: str, s: dict, *, steer: str | None = None, now: datetime | None = None,
                semantic: dict | None = None) -> str:
    likes = db.q("""SELECT title, genre, caption FROM tracks
                    WHERE user=? AND is_single=0 AND station_id IS NULL AND rating>0 ORDER BY created DESC LIMIT 2""", user)
    now = _as_local(now)
    now_ts = now.timestamp()
    active_steers, fading_steers = classify_steers(user, steer=steer, now=now)

    lines = [clock_line(user, now)]
    gs = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    if not gs:
        lines.append("Genre picked: none (surprise them, guided by their taste).")
    elif len(gs) == 1:
        lines.append(f"Genre picked: {gs[0]}.")
    else:
        lines.append(f"Genres picked: {', '.join(gs)}. BLEND them into ONE coherent style in every song: a real fusion "
                     f"where each genre's signature sounds, rhythm and instrumentation are audible together "
                     f"(e.g. lo-fi + jazz = mellow dusty lo-fi beats carrying warm jazz chords and a soft sax), "
                     f"not a list of genres and not alternating styles. Name the genre of each track as the blend.")
    lines.append("Vocals: songs WITH sung lyrics." if s.get("vocals", True) else "Vocals: INSTRUMENTAL only, no sung lyrics.")
    if s.get("mood"):
        lines.append(f"Mood the listener set: {s['mood']}. Serve this mood.")
    else:
        lines.append("Mood: not set; infer it.")
    lines += listener_wishes(s)
    lines += shape_lines()

    # Active steers (< 45m) get full priority; fading steers (45m..4h) are soft context; > 4h are dropped.
    # Deliberately NOT feeding s['mood_read'] back in, to avoid self-reinforcing mood echo chambers.
    if active_steers:
        lines.append("Active listener request, newest first (follow closely):")
        lines += [f'- "{x["value"]}" ({_ago(x["ts"], now_ts)})' for x in active_steers]
    if fading_steers:
        lines.append("Earlier listener request (fading background context — do NOT lock every song to this):")
        lines += [f'- "{x["value"]}" ({_ago(x["ts"], now_ts)})' for x in fading_steers]

    landing, avoid = taste_weights(user, now=now)
    ctx_line = time_slot_context_line(user, now, landing)
    if ctx_line:
        lines.append(ctx_line)
    if landing:
        lines.append("Styles landing well right now (reach for these more — bigger number = stronger pull): "
                     + _weight_line(landing) + ".")
    if avoid:
        lines.append("Styles NOT landing (pull back / avoid — bigger = stronger push-away): "
                     + _weight_line(avoid) + ".")
    lines += semantic_lines(semantic)

    skips = recent_quick_skips(user, now=now)
    if skips >= 1:
        lines.append(f"Skip alert: the listener quickly skipped {skips} track(s) in the last 30 minutes — "
                     "visibly pivot away from the current groove and explore fresh territory.")

    if likes:
        lines.append("A couple of songs they liked, for flavor only — do not clone them:")
        lines += [f"- {x['title']} [{x['genre']}]: {x['caption'][:180]}" for x in likes]
    served_bits = served_rotation(user)
    if served_bits:
        lines.append("Just served, back-to-back (do NOT serve these same genres/moods again right now — "
                     "rotate to a different corner of their taste): " + "; ".join(served_bits) + ".")

    banned_stems = overused_title_stems(user)
    if banned_stems:
        lines.append("Overused title words to AVOID completely (and their plurals/variants — do not reuse): "
                     + ", ".join(banned_stems) + ".")

    if gs and s.get("mood"):
        lines.append("Genre and mood are both pinned: honor both in every song, and vary tempo, voice "
                     "and instrumentation from song to song.")
    elif gs:
        lines.append("The genre above is pinned: honor it, and vary mood, tempo, voice and instrumentation "
                     "within it. Do not repeat the same mood back-to-back unless an active steer asks for it.")
    elif s.get("mood"):
        lines.append("No genre is pinned. Rotate genre, tempo, voice and instrumentation, and keep serving "
                     "the mood they set. The weights are a pull toward or a push away by magnitude, not an "
                     "instruction to clone the last song that landed.")
    else:
        lines.append("No genre or mood is pinned. Go sideways and take leaps: rotate genre, mood, tempo and voice. "
                     "The weights are a pull toward or a push away by magnitude, not an instruction to clone "
                     "the last song that landed. Variety matters as much as fit.")
    if not (landing or avoid or active_steers or fading_steers):
        lines.append("New listener with no history yet: start warm, friendly and broadly appealing.")
    return "\n".join(lines)


def messages(user: str, s: dict, n: int, *, steer: str | None = None, now: datetime | None = None,
             semantic: dict | None = None, rng: random.Random | None = None,
             language: str | None = None) -> list[dict]:
    now = _as_local(now)
    gs = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    mood = (s.get("mood") or "").strip()
    if gs and mood:
        ask = (f"\n\nPlan the next {n} songs. Genre and mood are pinned: stay inside both, and give each "
               f"of the {n} its own tempo, voice and instrumentation.")
    elif gs:
        ask = (f"\n\nPlan the next {n} songs. The genre is pinned, so stay inside it, but make each of "
               f"the {n} a distinct mood with its own tempo, voice and instrumentation.")
    elif mood:
        ask = (f"\n\nPlan the next {n} songs. The mood is set, so every song serves it, but make each of "
               f"the {n} a distinct genre with its own tempo, voice and instrumentation.")
    else:
        ask = (f"\n\nPlan the next {n} songs. Make each of the {n} a distinct genre and a distinct mood. "
               f"Do not cluster on one style unless an active recent steer asks for it.")

    slots = plan_slots(user, s, n, now=now, steer=steer, semantic=semantic, rng=rng)
    slot_lines = ["\nPer-track creative plan (follow each slot's move, tempo, texture and title craft):"]
    for sl in slots:
        slot_lines.append(
            f"- Track {sl['index']} [{sl['move']}]: {sl['directive']} "
            f"Tempo: {sl['tempo_band']}. Texture: {sl['texture']}. "
            f"Title craft: {sl['title_craft']}."
        )
    content = taste_brief(user, s, steer=steer, now=now, semantic=semantic) + ask + "\n".join(slot_lines)
    if s.get("vocals", True):
        extra = station_language_lines({"language": language})
        if extra:
            content += "\n" + "\n".join(extra)
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": content},
    ]


def clean_title(t: str) -> str:
    t = re.sub(r"[\"“”]|^\s*\d+[.)-]\s*|\(feat\.?[^)]*\)", "", t or "").strip(" -–—.'")
    t = re.sub(r"\s+", " ", t)
    if t and (t.islower() or t.isupper()):
        t = t.title()
    return t[:70] or "Untitled"


def hue_for(genre: str, title: str, hue=None, mood: str = "") -> int:
    fixed = int(tuning.get("hue"))   # the cover-colour dial: -1 lets Maestro pick
    if fixed >= 0:
        return fixed
    if isinstance(hue, (int, float)) and 0 <= hue < 360:
        return int(hue)
    for k, v in MOOD_HUES.items():
        if k in (mood or "").lower():
            return v
    g = (genre or "").lower()
    for k, v in GENRE_HUES.items():
        if k in g:
            return v
    return int(hashlib.md5(title.encode()).hexdigest()[:4], 16) % 360


def lyrics_text(v) -> str:
    """The lyrics as one string. The model sometimes sends them as a JSON list of lines or of sections (or a
    {section: lines} object) instead of a string; str() of that starts with '[' and the song was dropped as having
    no sung line. Rebuild the bracketed-section format: one phrase per line, one blank line before each [Tag]."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        v = [f"[{str(k).strip('[] ')}]\n{lyrics_text(x)}" for k, x in v.items()]
    if not isinstance(v, (list, tuple)):
        return str(v or "")
    lines = [ln.strip() for part in v for ln in lyrics_text(part).splitlines() if ln.strip()]
    out = []
    for ln in lines:
        if ln.startswith("[") and out:
            out.append("")
        out.append(ln)
    return "\n".join(out)


# ---------- [Section] tidy: the house lyric format, for new plans and the library backfill (app/relyric.py) ----------

_SEC = (r"(?:intro|verse|pre[- ]?chorus|post[- ]?chorus|final chorus|chorus|hook|bridge|outro|interlude|refrain|"
        r"breakdown|break|drop|build[- ]?up|build|solo|instrumental(?: break)?|coda|spoken(?: word)?|rap|theme [a-z])")
_HEAD = re.compile(rf"^\s*({_SEC})(\s*\d+)?(\s*(?:[-–—:(].*)?)$", re.I)
_BARE = re.compile(r"^(intro|verse(?:\s*\d+)?|pre[- ]?chorus|post[- ]?chorus|chorus|final chorus|bridge|outro|interlude|refrain)$", re.I)
_CANON = {"pre chorus": "Pre-Chorus", "prechorus": "Pre-Chorus", "pre-chorus": "Pre-Chorus", "post chorus": "Post-Chorus",
          "postchorus": "Post-Chorus", "post-chorus": "Post-Chorus", "build up": "Build-Up", "buildup": "Build-Up",
          "build-up": "Build-Up"}


def _canon_tag(inner: str) -> str | None:
    """'verse 1 - soft piano' -> '[Verse 1 - soft piano]'; None when inner is not a section name."""
    inner = inner.strip().strip("[]()*#:").strip()
    m = _HEAD.match(inner)
    if not m:
        return None
    name = m.group(1).lower()
    name = _CANON.get(name, " ".join(w.capitalize() for w in name.split()))
    num = (" " + m.group(2).strip()) if m.group(2) else ""
    rest = m.group(3).strip()
    if rest.startswith(":"):
        rest = rest[1:].strip()
        rest = f" - {rest}" if rest else ""
    elif rest.startswith("("):
        rest = " - " + rest.strip("() ")
    elif rest:
        rest = " - " + rest.lstrip("-–— ").strip()
    return f"[{name}{num}{rest}]"


def _split_line(s: str) -> list[str]:
    """One stripped lyric line -> one or more lines with any section tag alone on its own line."""
    if re.fullmatch(r"\[[^\[\]]+\]", s):
        return [s]                                                   # already a tag
    m = re.fullmatch(r"\[([^\[\]]+)\]\s*(\S.*)", s)                  # [Chorus] first line
    if m and _canon_tag(m.group(1)):
        return ["[" + m.group(1).strip() + "]", *_split_line(m.group(2).strip())]
    m = re.fullmatch(r"(.*\S)\s*\[([^\[\]]+)\]", s)                  # last line [Chorus]
    if m and _canon_tag(m.group(2)):
        return [*_split_line(m.group(1).strip()), "[" + m.group(2).strip() + "]"]
    for pat in (r"\[([^\[\]]+)", r"([^\[\]]+)\]", r"\(([^()]+)\)", r"\*\*\[?([^*\[\]]+?)\]?\*\*:?", r"#+\s*(.+)"):
        m = re.fullmatch(pat, s)                                     # [Chorus / Chorus] / (Chorus) / **Chorus** / ## Chorus
        if m and _canon_tag(m.group(1)):
            return [_canon_tag(m.group(1))]
    m = re.fullmatch(rf"({_SEC}(?:\s*\d+)?(?:\s*\([^)]*\))?)\s*:\s*(.*)", s, re.I)   # Verse 1: (text)
    if m and _canon_tag(m.group(1)):
        return [_canon_tag(m.group(1)), *([m.group(2).strip()] if m.group(2).strip() else [])]
    if _BARE.fullmatch(s):
        return [_canon_tag(s)]
    return [s]


def is_tag(line: str) -> bool:
    return bool(re.fullmatch(r"\[[^\[\]]+\]", line.strip()))


def is_section(line: str) -> bool:
    """A bracketed section header ([Verse 1 - ...], [Chorus]); bracketed cues such as [Sax Solo] or [Laughs] are not."""
    return is_tag(line) and _canon_tag(line.strip()[1:-1]) is not None


def tidy_lyrics(text) -> str:
    """Normalize lyrics to the house [Section] format without changing a word: list/object/stringified-list lyrics
    are rebuilt, escaped \n become line breaks, broken tags ('Verse 1:', '(Chorus)', '[Chorus', '**Bridge**',
    'Chorus]', a tag sharing a line with a lyric) become '[Tag]' alone on a line, and there is exactly one blank
    line before each section header and none inside a section (bracketed cues like [Sax Solo] stay inside). Lyrics with no tags at all only get blank runs collapsed."""
    if not isinstance(text, str):
        text = lyrics_text(text)
    t = text.strip()
    if t[:2] in ("['", '["'):
        try:
            import ast
            v = ast.literal_eval(t)
            if isinstance(v, (list, tuple)):
                t = lyrics_text(list(v))
        except (ValueError, SyntaxError):
            pass
    t = t.replace("\r\n", "\n").replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    lines = [part for ln in t.split("\n") for part in (_split_line(ln.strip()) if ln.strip() else [""])]
    if not any(is_section(ln) for ln in lines):
        return re.sub(r"\n{3,}", "\n\n", "\n".join(ln.rstrip() for ln in lines)).strip()
    out: list[str] = []
    gap = False
    for ln in lines:
        if not ln:
            gap = True
            continue
        if out and (is_section(ln) or (gap and is_tag(ln))):   # a cue the writer set apart ([Guitar Solo]) stays apart
            out.append("")
        out.append(ln)
        gap = False
    return "\n".join(out)


def lyrics_field(raw: dict):
    """The plan's lyrics, also under a misspelled key ('lytics', 'lyric', 'Lyrics') that the model sometimes emits."""
    if "lyrics" in raw:
        return raw.get("lyrics")
    for k, v in raw.items():
        if isinstance(k, str) and re.fullmatch(r"ly[a-z]{2,6}s?", k.lower()) and k.lower() not in ("lyrics_note",):
            return v
    return None


def normalize(raw: dict, s: dict) -> dict | None:
    caption = re.sub(r"\s+", " ", str(raw.get("caption") or "")).strip().lstrip("-").strip()
    if len(caption) < 20:
        return None
    instrumental = not s.get("vocals", True)
    from .lyricfix import normalize_lyrics
    lyrics = normalize_lyrics(lyrics_field(raw) or "", instrumental=instrumental)
    if instrumental:
        lyrics = "\n\n".join(l.strip() for l in lyrics.splitlines() if l.strip().startswith("["))
        if "instrumental" not in caption.lower():
            caption += " Instrumental, no vocals."
    elif not re.search(r"^[^\[\n].+", lyrics, re.M):
        return None  # vocal song without any sung line
    caption = enforce_shape(caption)
    title = clean_title(str(raw.get("title") or ""))
    picked = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    genre = str(raw.get("genre") or db.genre_label(picked)).strip()[:40]
    if len(picked) > 1 and not any(p.lower() in genre.lower() for p in picked):
        genre = db.genre_label(picked)[:40]   # keep the blend visible even if Maestro named something else
    return {"title": title, "genre": genre, "mood": str(raw.get("mood") or "").strip()[:30],
            "hue": hue_for(genre, title, raw.get("hue"), str(raw.get("mood") or "")), "caption": caption[:900], "lyrics": lyrics[:3000],
            "instrumental": instrumental, "art": str(raw.get("art") or "").strip()[:400]}


def loads_lenient(content: str):
    r"""json.loads for a model's reply, repairing the mistakes that used to throw the whole plan away.

    Accepts raw line breaks and tabs inside strings (strict=False keeps them, so multi-line lyrics stay
    multi-line), curly quotes used as JSON delimiters, trailing commas, invalid backslash escapes such as \=,
    and a reply cut off at the end."""
    content = (content or "").strip()
    m = re.search(r"\{.*\}", content, re.S)
    text = m.group(0) if m else content
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        pass
    fixed = _repair_json(text)
    try:
        return json.loads(fixed, strict=False)
    except json.JSONDecodeError:
        pass
    fixed = _escape_stray_backslashes(fixed)
    try:
        return json.loads(fixed, strict=False)
    except json.JSONDecodeError:
        closed = _close_json(fixed)
        return json.loads(closed, strict=False)


def _repair_json(text: str) -> str:
    """Curly double quotes that delimit strings become straight quotes; trailing commas are dropped.
    Curly quotes inside a string (lyric quotes) are kept."""
    out = []
    in_str = False
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if not in_str:
            if ch in '"\u201c\u201d':
                in_str, quote = True, ch
                out.append('"')
            else:
                out.append(ch)
        else:
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i:i + 2])
                i += 2
                continue
            if ch == '"' or (quote in "\u201c\u201d" and ch in "\u201c\u201d"):
                # a straight quote inside a curly-delimited string, or the closing delimiter
                in_str = False
                out.append('"')
            else:
                out.append(ch)
        i += 1
    fixed = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", fixed)


def _escape_stray_backslashes(text: str) -> str:
    r"""A backslash inside a JSON string that does not start a valid escape (\=, \', a lone \) is not valid JSON and
    used to throw the whole reply away. Double it so it survives as a literal backslash; the lyric normalizer then
    turns that stray backslash into the line break it stood for."""
    out = []
    in_str = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str and ch == "\\":
            nxt = text[i + 1] if i + 1 < len(text) else ""
            if nxt in '"\\/bfnrt':
                out.append(ch + nxt)
                i += 2
                continue
            if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", text[i + 2:i + 6] or ""):
                out.append(text[i:i + 6])
                i += 6
                continue
            out.append("\\\\")
            i += 1
            continue
        if ch == '"':
            in_str = not in_str
        out.append(ch)
        i += 1
    return "".join(out)


def _close_json(text: str) -> str:
    """Best effort for a reply cut off at the end: close an open string and any open brackets."""
    stack = []
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    tail = text
    if esc:
        tail = tail[:-1]
    if in_str:
        tail += '"'
    tail = re.sub(r",\s*$", "", tail)
    return tail + "".join(reversed(stack))


def parse(content: str, s: dict) -> tuple[list[dict], dict]:
    """Returns (track specs, mood read)."""
    data = loads_lenient(content)
    items = data.get("tracks") if isinstance(data, dict) else data
    out = []
    for it in items or []:
        if isinstance(it, dict):
            n = normalize(it, s)
            if n:
                out.append(n)
            else:
                log.info("Maestro: dropped an unusable song plan: %s", json.dumps(it)[:300])
    read = {}
    if isinstance(data, dict) and data.get("mood_read"):
        read = {"mood_read": str(data["mood_read"]).strip().lower()[:30],
                "mood_reason": str(data.get("mood_reason") or "").strip()[:200]}
    return out, read


FALLBACK_STYLES = [
    ("Lo-fi", "Warm lo-fi hip hop, dusty swung drums, mellow Rhodes chords, soft vinyl crackle, round upright bass, cozy and unhurried, 82 BPM"),
    ("Bossa nova", "Gentle bossa nova, nylon-string guitar, brushed drums, soft flute melody, warm upright bass, sunny and relaxed, 120 BPM"),
    ("Jazz", "Late-night jazz trio, felt piano, walking upright bass, brushed snare, intimate and warm, 92 BPM"),
    ("Ambient", "Soft ambient electronica, glowing synth pads, gentle plucked arpeggios, slow evolving textures, calm and hopeful, 70 BPM"),
    ("Folk & Acoustic", "Fingerpicked acoustic guitar and cello, light hand percussion, warm room sound, tender and bright, 100 BPM"),
    ("Soul & R&B", "Smooth neo-soul instrumental, warm Wurlitzer electric piano, pocket snare, round sub bass, mellow guitar licks, 88 BPM"),
    ("Synthwave", "Retro analog synthwave, shimmering arpeggios, lush Juno pads, crisp gated drums, nostalgic midnight cruise, 108 BPM"),
    ("Funk", "Tight vintage funk groove, muted wah guitar, punchy slap bass, dry snare pocket, bright clavinet stabs, 114 BPM"),
    ("Indie", "Dreamy indie rock instrumental, jangly clean electric guitar, melodic bassline, steady ride cymbal, sunlit and breezy, 124 BPM"),
    ("Cinematic", "Modern chamber cinematic piece, warm strings, upright felt piano, subtle pulsing marimba, sweeping and reflective, 84 BPM"),
]

FALLBACK_TITLES = [
    "Turnstile", "Pier Nine Dusk", "Fold the Map", "Twelve Stairs Up", "Cold Brass", "Pine Tar",
    "Salt on the Bumper", "Frost on the Latch", "Loud Truce", "Double-Parked", "Wrong Exit",
    "Kettle Whistles", "Last Ferry Out", "Burnt Toast", "Third Tuesday", "April Detour",
    "Tin Roof Drizzle", "Copper Penny", "Platform Four", "Cedar Shelf", "Gravel Shoulder",
    "Porch Screen", "Spare Key", "Northbound Local", "Chalk Outline", "Bakersfield Haze",
    "Half-Past Nine", "Linen Curtain", "Empty Bleachers", "Cinder Track", "Brass Compass",
    "Screen Door Latch", "Red Clay Road", "Alleyway Steam", "Saffron Broth", "Rusty Hinge",
    "Mailbox Flag", "Oatmeal Bowl", "Toll Booth Glow", "Bike Rack Rain", "Overpass Hum",
    "Broom Closet", "Subway Breeze", "Pebble Beach", "Dockside Rope", "Tarmac Mirage",
    "Vending Hum", "Corner Laundromat", "Sidewalk Chalk", "Greenhouse Glass", "Ferry Horn",
    "Attic Fan", "Barbershop Pole", "Harbor Buoy", "Library Stamp", "Backyard Hammock",
    "Diner Booth", "Railroad Tie", "Bumper Sticker", "Fire Escape", "Roofline Antenna",
    "Thermos Lid", "Crosswalk Chirp", "Creek Bed",
]


def fallback(s: dict, n: int, *, user: str | None = None, rng: random.Random | None = None) -> list[dict]:
    """Used only when the composer LLM can't be reached, so the radio never stalls. Instrumental by necessity."""
    r = rng or random
    recent_titles: list[str] = []
    if user:
        recent_titles = [row["title"] for row in db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT 40", user)]
    pool = [t for t in FALLBACK_TITLES if not title_collides(t, recent_titles)] or list(FALLBACK_TITLES)
    r.shuffle(pool)
    styles = list(FALLBACK_STYLES)
    r.shuffle(styles)
    out = []
    for i in range(n):
        g, cap = styles[i % len(styles)]
        picked = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
        if picked:
            cap = (" and ".join(picked) + (" blended" if len(picked) > 1 else " flavoured") + ". ") + cap
        color = listener_wishes(s)
        if color:
            cap += " " + " ".join(color)
        title = pool[i % len(pool)]
        out.append({"title": title, "genre": db.genre_label(picked) or g, "mood": "relaxed", "hue": hue_for(g, title),
                    "caption": cap + ", instrumental, no vocals.",
                    "lyrics": "[Intro]\n\n[Theme A]\n\n[Theme B]\n\n[Theme A]\n\n[Outro - Fade]",
                    "instrumental": True, "fallback": True, "art": ""})
    return out


def language_write_name(code: str | None) -> str:
    return db.LANG_WRITE.get(code or "", "")


def station_language_lines(station: dict) -> list[str]:
    """Extra brief lines when a station pins Lyrics to a language. Empty when language is unset."""
    lang = (station.get("language") or "").strip().lower()
    name = language_write_name(lang)
    if not name:
        return []
    lines = [
        f"Lyrics language: write EVERY song title and ALL sung lyrics in {name}. "
        "Do not write the title or the lyrics in any other language.",
        "Keep the required bracketed [Section] markers (for example [Verse 1], [Pre-Chorus], [Chorus], "
        "[Bridge], [Outro]) in English, each on its own line, with exactly one blank line between sections.",
    ]
    if lang == "zh":
        lines.append("Write titles in Simplified Chinese characters. Do not force English Title Case on Chinese titles.")
    elif lang != "en":
        lines.append(f"Write titles in {name}, in natural title style for that language.")
    return lines


def sub_station_messages(station: dict, n: int, *, recent_titles: list[str] | None = None) -> list[dict]:
    """Compose n songs strictly for an immutable text-only sub-station (never uses main Vibe preferences)."""
    desc = " ".join((station.get("description") or "").split())[:500]
    title = station.get("title") or desc[:36]
    lines = [
        f"Station: {title}.",
        f"Station brief (follow this faithfully on every track): {desc}",
    ]
    if recent_titles:
        lines.append("Recent titles on this station (do NOT reuse or echo these): " + "; ".join(recent_titles[:15]) + ".")
    vocals = station.get("vocals", True)
    if vocals is False or vocals == 0:
        lines.append("Voice: instrumental only (no vocals, empty lyrics).")
    else:
        lines.extend(station_language_lines(station))
    lines.append(
        f"\nPlan the next {n} distinct songs for this station. Stay 100% faithful to the station brief, "
        "while varying tempo, arrangement, hooks, and lyrics across tracks."
    )
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": "\n".join(lines)},
    ]


def subtitle_messages(lyrics: str, source: str | None, target: str) -> list[dict]:
    """A dedicated translation brief: line-by-line subtitles aligned 1-to-1 with the lyrics."""
    src = language_write_name(source) or "the lyrics language"
    dst = language_write_name(target) or target
    user = (
        f"Translate these song lyrics from {src} into {dst}, line by line.\n"
        "Keep every line in the same order. Keep every blank line. Keep every bracketed [Section] tag "
        "exactly as written, on its own line. Translate only the sung lines. Do not add, drop, merge or split lines.\n"
        "Reply with JSON only: {\"subtitles\": str} where subtitles is the translated lyrics with the same line breaks.\n\n"
        f"Lyrics:\n{lyrics}"
    )
    return [
        {"role": "system", "content": "You translate song lyrics line by line. Reply with JSON only."},
        {"role": "user", "content": user},
    ]


def _lyric_lines(text: str) -> list[str]:
    return (text or "").replace("\r\n", "\n").replace("\\n", "\n").split("\n")


def align_subtitles(lyrics: str, translated) -> str:
    """Force a translation onto the lyrics' exact line structure. Never raises; returns '' if unusable."""
    try:
        src = _lyric_lines(lyrics)
        if isinstance(translated, dict):
            translated = translated.get("subtitles") or translated.get("lyrics") or translated.get("translation") or ""
        if isinstance(translated, (list, tuple)):
            translated = "\n".join(str(x) for x in translated)
        raw = lyrics_text(translated) if not isinstance(translated, str) else translated
        raw = (raw or "").replace("\r\n", "\n").replace("\\n", "\n")
        dst = raw.split("\n")
        if not any(ln.strip() for ln in dst):
            return ""
        # Same line count: keep tags from the source, take sung lines from the translation.
        if len(dst) == len(src):
            out = []
            for a, b in zip(src, dst):
                if not a.strip():
                    out.append("")
                elif is_tag(a):
                    out.append(a)
                else:
                    out.append(b.strip() or a)
            return "\n".join(out)
        # Otherwise walk sung lines in order and rebuild the source structure.
        sung = [ln.strip() for ln in dst if ln.strip() and not is_tag(ln)]
        i = 0
        out = []
        for a in src:
            if not a.strip():
                out.append("")
            elif is_tag(a):
                out.append(a)
            else:
                out.append(sung[i] if i < len(sung) else a)
                i += 1
        if not any(ln.strip() and not is_tag(ln) for ln in out):
            return ""
        return "\n".join(out)
    except Exception:
        log.warning("subtitle alignment failed", exc_info=True)
        return ""


def parse_subtitles(content: str, lyrics: str) -> str:
    """Read a translation reply and align it to the lyrics. Never raises."""
    try:
        data = loads_lenient(content)
    except Exception:
        data = content
    return align_subtitles(lyrics, data)


def sub_station_fallback(station: dict, n: int) -> list[dict]:
    desc = " ".join((station.get("description") or "").split())[:200] or "Instrumental groove"
    title = station.get("title") or "Station Track"
    return [{
        "title": clean_title(f"{title} {i + 1}") if i else clean_title(title),
        "genre": title[:40],
        "mood": "Focused",
        "caption": enforce_shape(f"{desc}. Crisp studio production, cohesive arrangement."),
        "lyrics": "",
        "instrumental": True,
        "hue": hue_for(title, desc),
        "art": f"Atmospheric album cover inspired by {desc[:120]}, clean editorial framing, no text.",
        "composer": "fallback",
    } for i in range(max(1, n))]


def single_messages(prompt: str, *, vocals: bool | None = None, recent_titles: list[str] | None = None,
                    language: str | None = None) -> list[dict]:
    """Compose one specific one-off Single song (completely isolated from main Vibe preferences)."""
    req = " ".join((prompt or "").split())[:500]
    lines = [
        f"One-off song request (craft this exact song directly): {req}",
    ]
    if vocals is True:
        lines.append("Voice: with vocals (full sung lyrics with [Section] markers).")
    elif vocals is False:
        lines.append("Voice: instrumental only (no vocals, empty lyrics).")
    if recent_titles:
        lines.append("Avoid reusing these recent titles: " + "; ".join(recent_titles[:12]) + ".")
    if vocals is not False:
        lines.extend(station_language_lines({"language": language}))
    lines.append("\nPlan 1 complete, vivid, high-craft song that nails this exact request.")
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": "\n".join(lines)},
    ]
