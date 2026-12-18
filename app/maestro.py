"""Maestro: the station's music director.

Maestro is a persona on the existing OpenBot LLM (Qwen on the GPU worker, via the inkling-guard proxy).
It is multi-listener aware: every call is built from ONE listener's own state (keyed on their
Authelia Remote-User) — taste history (likes, dislikes, plays, skips, genre, steers) plus a current mood —
so there is no crosstalk between listeners. It writes a fresh ACE prompt per track and also
re-reads the listener's mood from their recent behaviour.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import logging

from . import db, tuning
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
encode a line break inside a section as \\n and the blank line between sections as \\n\\n. Example:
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

TITLE: short, evocative, Title Case, no quotes, no "feat.", no track numbers.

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
an instruction to clone the last song that landed. When you plan several songs at once, make each one
a distinct genre and a distinct mood. If a genre is pinned, honor it and vary mood, tempo, voice and
instrumentation within it. If a mood is set, every song still serves that mood and the other axes vary.
Cluster on one style only when a genre or a mood is pinned, or a recent steer asks for that style.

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


def _ago(ts: float) -> str:
    m = int((time.time() - ts) / 60)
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


def taste_weights(user: str) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Net pull per normalized genre and per mood. Returns (landing, avoid), strongest first.

    Defaults: like +5, dislike -5. Each replay after the first play is +1, and only 3 of those
    count, so one song on repeat tops out at +3 and stays below a like. The first play is the
    station serving the song, so it adds nothing; replays of a disliked track add nothing too.
    A skip under 40 seconds is -1. A blend credits each genre with the track's full score.
    Moods use the same numbers and are labeled "mood ...". The strongest 8 of each side.
    Every number is a dial on /dev (tuning.py) and is read here on each call.
    """
    if user == "guest":   # ticket songs: no history of their own to lean on, and they never feed anyone's taste
        return [], []
    like_w, dislike_w = int(tuning.get("like_weight")), int(tuning.get("dislike_weight"))
    play_w, play_cap = int(tuning.get("replay_weight")), int(tuning.get("replay_cap"))
    skip_w, skip_under = int(tuning.get("skip_weight")), float(tuning.get("skip_under_s"))
    show_n = int(tuning.get("show_n"))
    scores: dict[str, int] = {}
    labels: dict[str, str] = {}

    def add(kind: str, name: str, delta: int) -> None:
        name = " ".join((name or "").split())
        if not name or not delta:
            return
        canon = (_MOOD_CANON if kind == "mood" else _GENRE_CANON).get(name.lower(), name)
        key = kind + ":" + canon.lower()
        labels.setdefault(key, f"mood {canon}" if kind == "mood" else canon)
        scores[key] = scores.get(key, 0) + delta

    def credit(genre: str | None, mood: str | None, delta: int) -> None:
        if not delta:
            return
        for g in _genre_parts(genre or ""):
            add("genre", g, delta)
        add("mood", mood or "", delta)

    for t in db.q("SELECT genre, mood, rating, plays FROM tracks WHERE user=?", user):
        rating, plays = int(t["rating"] or 0), int(t["plays"] or 0)
        delta = like_w if rating > 0 else dislike_w if rating < 0 else 0
        if rating >= 0 and plays > 1:
            delta += play_w * min(plays - 1, play_cap)
        credit(t["genre"], t["mood"], delta)
    for t in db.q("""SELECT t.genre, t.mood FROM events e JOIN tracks t ON t.id=e.track_id
                     WHERE e.user=? AND t.user=e.user AND e.kind='skip' AND CAST(e.value AS REAL) < ?""",
                  user, skip_under):
        credit(t["genre"], t["mood"], skip_w)
    landing = sorted(((labels[k], v) for k, v in scores.items() if v > 0), key=lambda it: (-it[1], it[0].lower()))
    avoid = sorted(((labels[k], v) for k, v in scores.items() if v < 0), key=lambda it: (it[1], it[0].lower()))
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
    for t in db.q("SELECT genre, mood FROM tracks WHERE user=? ORDER BY created DESC LIMIT ?", user, int(tuning.get("served_n"))):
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


def taste_brief(user: str, s: dict, *, steer: str | None = None, now: datetime | None = None,
                semantic: dict | None = None) -> str:
    likes = db.q("""SELECT title, genre, caption FROM tracks
                    WHERE user=? AND rating>0 ORDER BY created DESC LIMIT 2""", user)
    steers = db.q("SELECT value, ts FROM events WHERE user=? AND kind='steer' ORDER BY ts DESC LIMIT 6", user)
    fresh = " ".join((steer or "").split())[:300]
    if fresh:
        # A bench can try a newest ask without writing an event. Same line shape as a saved steer.
        steers = [{"value": fresh, "ts": time.time()}, *steers][:6]
    recent = db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT 200", user)
    now = now or datetime.now(ZoneInfo(settings.tz))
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
    if s.get("mood_read"):
        lines.append(f"Your last read of their mood: {s['mood_read']}.")
    if steers:
        lines.append("What the listener asked for, newest first (the newest one matters most; follow it closely):")
        lines += [f"- \"{x['value']}\" ({_ago(x['ts'])})" for x in steers]
    landing, avoid = taste_weights(user)
    if landing:
        lines.append("Styles landing well (reach for these more — bigger number = stronger pull): "
                     + _weight_line(landing) + ".")
    if avoid:
        lines.append("Styles NOT landing (pull back / avoid — bigger = stronger push-away): "
                     + _weight_line(avoid) + ".")
    lines += semantic_lines(semantic)
    if likes:
        lines.append("A couple of songs they liked, for flavor only — do not clone them:")
        lines += [f"- {x['title']} [{x['genre']}]: {x['caption'][:180]}" for x in likes]
    served_bits = served_rotation(user)
    if served_bits:
        lines.append("Just served, back-to-back (do NOT serve these same genres/moods again right now — "
                     "rotate to a different corner of their taste): " + "; ".join(served_bits) + ".")
    if recent:
        titles_str = "; ".join(x["title"] for x in recent)[:3000]
        lines.append("Already in this listener's library, NEVER reuse any of these titles (same names are forbidden per author): " + titles_str)
    if gs and s.get("mood"):
        lines.append("Genre and mood are both pinned: honor both in every song, and vary tempo, voice "
                     "and instrumentation from song to song.")
    elif gs:
        lines.append("The genre above is pinned: honor it, and vary mood, tempo, voice and instrumentation "
                     "within it. Do not repeat the same mood back-to-back unless a recent steer asks for it.")
    elif s.get("mood"):
        lines.append("No genre is pinned. Rotate genre, tempo, voice and instrumentation, and keep serving "
                     "the mood they set. The weights are a pull toward or a push away by magnitude, not an "
                     "instruction to clone the last song that landed.")
    else:
        lines.append("No genre or mood is pinned. Go sideways: rotate genre, mood, tempo and voice. "
                     "The weights are a pull toward or a push away by magnitude, not an instruction to clone "
                     "the last song that landed. Variety matters as much as fit.")
    if not (landing or avoid or steers):
        lines.append("New listener with no history yet: start warm, friendly and broadly appealing.")
    return "\n".join(lines)


def messages(user: str, s: dict, n: int, *, steer: str | None = None, now: datetime | None = None,
             semantic: dict | None = None) -> list[dict]:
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
               f"Do not cluster on one style unless the newest steer asks for it.")
    return [
        {"role": "system", "content": system_prompt()},
        {"role": "user", "content": taste_brief(user, s, steer=steer, now=now, semantic=semantic) + ask},
    ]



BROWSER_SYSTEM = """You are Maestro, music director and songwriter of a personal AI radio station.
Plan ONE original song for ACE Music. Reply with JSON only, no markdown or chatter:
{"mood_read":"1-3 words","tracks":[{"title":"Title Case","genre":"...","mood":"...","caption":"...","lyrics":"...","instrumental":false,"art":"...","hue":200}]}

CAPTION (150-400 chars, English): specific genre/style, voice (gender/register/manner) or "instrumental, no vocals", lead instruments, mood/energy arc, mix feel, and tempo like "96 BPM". No artist or song names.
LYRICS (vocal): original, singable, vivid, 120-240 words, one phrase per line. Hard formatting: every section starts with a bracketed tag on its OWN line ([Verse 1], [Pre-Chorus], [Chorus], [Verse 2], [Bridge], [Outro]) with exactly one blank line (\\n\\n) between sections and single \\n inside sections. Write out the full chorus every time.
INSTRUMENTAL: set "instrumental": true, caption includes "instrumental, no vocals", lyrics contains only bracketed section tags separated by \\n\\n.
ART: one concrete visual scene for square album art, no text/words/logos.
TITLE: short, evocative, Title Case, no quotes or "feat."."""


def browser_messages(user: str, s: dict, *, now: datetime | None = None) -> list[dict]:
    """Compact Maestro prompt for browser WebGPU Stage 1 (~450-550 tokens) to keep ONNX prefill buffers
    well below WebGPU/Vulkan limits while preserving every house lyric and taste rule."""
    now = now or datetime.now(ZoneInfo(settings.tz))
    lines = [clock_line(user, now)]
    gs = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    lines.append("Pinned genre: " + (", ".join(gs) if gs else "any (rotate)") + ".")
    lines.append("Mood: " + (s.get("mood") or "infer from taste") + ".")
    lines.append("Vocals: " + ("sung" if s.get("vocals", True) else "instrumental only") + ".")
    if s.get("mood_read"):
        lines.append(f"Last mood read: {s['mood_read']}.")
    lines += listener_wishes(s)
    lines += shape_lines()
    steers = db.q("SELECT value FROM events WHERE user=? AND kind='steer' ORDER BY ts DESC LIMIT 3", user)
    if steers:
        lines.append("Listener requests (newest first): " + "; ".join(f'"{x["value"][:80]}"' for x in steers))
    landing, avoid = taste_weights(user)
    if landing:
        lines.append("Landing well: " + _weight_line(landing[:4]) + ".")
    if avoid:
        lines.append("Avoid: " + _weight_line(avoid[:4]) + ".")
    served = served_rotation(user)[:4]
    if served:
        lines.append("Just served (rotate away): " + "; ".join(served) + ".")
    recent = db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT 20", user)
    if recent:
        lines.append("Never reuse titles: " + "; ".join(x["title"] for x in recent)[:350])
    lines.append("Plan 1 song now as JSON only.")
    return [
        {"role": "system", "content": BROWSER_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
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
    lyrics = tidy_lyrics(lyrics_field(raw) or "")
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


def parse(content: str, s: dict) -> tuple[list[dict], dict]:
    """Returns (track specs, mood read)."""
    content = content.strip()
    m = re.search(r"\{.*\}", content, re.S)
    data = json.loads(m.group(0) if m else content)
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
]


def fallback(s: dict, n: int) -> list[dict]:
    """Used only when OpenBot can't be reached, so the radio never stalls. Instrumental by necessity."""
    out = []
    for _ in range(n):
        g, cap = random.choice(FALLBACK_STYLES)
        picked = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
        if picked:
            cap = (" and ".join(picked) + (" blended" if len(picked) > 1 else " flavoured") + ". ") + cap
        color = listener_wishes(s)
        if color:
            cap += " " + " ".join(color)
        title = random.choice(["Window Light", "Slow Sunday", "Paper Lanterns", "Soft Focus", "Evening Tide",
                               "Kitchen Radio", "Warm Static", "Golden Hour Drive", "Quiet Harbour"])
        out.append({"title": title, "genre": db.genre_label(picked) or g, "mood": "relaxed", "hue": hue_for(g, title),
                    "caption": cap + ", instrumental, no vocals.",
                    "lyrics": "[Intro]\n\n[Theme A]\n\n[Theme B]\n\n[Theme A]\n\n[Outro - Fade]",
                    "instrumental": True, "fallback": True, "art": ""})
    return out
