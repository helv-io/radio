"""Maestro: the station's music director.

Maestro is a persona on the existing OpenBot LLM (Qwen on Supremacy, via the inkling-guard proxy).
It is multi-listener aware: every call is built from ONE listener's own state (keyed on their
Authelia Remote-User) — taste history (likes, dislikes, skips, genre, steers) plus a current mood —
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

from . import db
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

Make consecutive songs feel like a well-programmed radio show: coherent with the listener's taste and
mood but varied in tempo, voice and instrumentation, never repeating an earlier title.

Reply with JSON only: {"mood_read": str (1-3 words), "mood_reason": str (one short sentence, addressed
to the listener, warm, no technical words), "tracks": [{"title": str, "genre": str (2-4 words),
"mood": str (1-3 words), "hue": int 0-359 (a colour that fits the mood, for the cover art),
"art": str (the cover artwork: ONE concrete, evocative image in 15-40 words - subject, setting, light,
colours; warm, inviting and tasteful like a beautiful indie record sleeve; places, objects, nature, light,
animals or small distant figures, no close-up faces; never text, letters, titles, logos or signs),
"caption": str, "lyrics": str}]}"""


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


def _ago(ts: float) -> str:
    m = int((time.time() - ts) / 60)
    return f"{m} min ago" if m < 120 else f"{m // 60} h ago" if m < 2880 else f"{m // 1440} days ago"


def taste_brief(user: str, s: dict) -> str:
    likes = db.q("SELECT title, genre, caption FROM tracks WHERE user=? AND rating>0 ORDER BY created DESC LIMIT 12", user)
    replays = db.q("""SELECT title, genre, caption, plays FROM tracks
                      WHERE user=? AND plays>=2 AND rating>=0
                      ORDER BY plays DESC, created DESC LIMIT 8""", user)
    dislikes = db.q("SELECT title, genre, caption FROM tracks WHERE user=? AND rating<0 ORDER BY created DESC LIMIT 10", user)
    skips = db.q("""SELECT t.title, t.genre FROM events e JOIN tracks t ON t.id=e.track_id
                    WHERE e.user=? AND e.kind='skip' AND CAST(e.value AS REAL) < 40 ORDER BY e.ts DESC LIMIT 8""", user)
    steers = db.q("SELECT value, ts FROM events WHERE user=? AND kind='steer' ORDER BY ts DESC LIMIT 6", user)
    recent = db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT 30", user)
    now = datetime.now(ZoneInfo(settings.tz))
    lines = [f"Listener: {user}. Local time: {now:%A %-I:%M %p}."]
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
    if s.get("mood_read"):
        lines.append(f"Your last read of their mood: {s['mood_read']}.")
    if steers:
        lines.append("What the listener asked for, newest first (the newest one matters most; follow it closely):")
        lines += [f"- \"{x['value']}\" ({_ago(x['ts'])})" for x in steers]
    if likes:
        lines.append("Songs they LIKED (lean toward these qualities):")
        lines += [f"- {x['title']} [{x['genre']}]: {x['caption'][:180]}" for x in likes]
    if replays:
        lines.append("Favorites by repeat plays (they keep coming back to these — lean toward their genre, "
                     "mood, instrumentation and overall feel; more plays = stronger pull):")
        lines += [f"- {x['title']} [{x['genre']}] ({x['plays']} plays): {x['caption'][:180]}" for x in replays]
    if dislikes:
        lines.append("Songs they DISLIKED (avoid these qualities):")
        lines += [f"- {x['title']} [{x['genre']}]: {x['caption'][:180]}" for x in dislikes]
    if skips:
        lines.append("Skipped within seconds (mild dislike): " + "; ".join(f"{x['title']} [{x['genre']}]" for x in skips))
    if recent:
        lines.append("Already played, do not reuse these titles: " + "; ".join(x["title"] for x in recent))
    if not (likes or dislikes or steers or replays):
        lines.append("New listener with no history yet: start warm, friendly and broadly appealing.")
    return "\n".join(lines)


def messages(user: str, s: dict, n: int) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": taste_brief(user, s) + f"\n\nPlan the next {n} songs."},
    ]


def clean_title(t: str) -> str:
    t = re.sub(r"[\"“”]|^\s*\d+[.)-]\s*|\(feat\.?[^)]*\)", "", t or "").strip(" -–—.'")
    t = re.sub(r"\s+", " ", t)
    if t and (t.islower() or t.isupper()):
        t = t.title()
    return t[:70] or "Untitled"


def hue_for(genre: str, title: str, hue=None, mood: str = "") -> int:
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


def normalize(raw: dict, s: dict) -> dict | None:
    caption = re.sub(r"\s+", " ", str(raw.get("caption") or "")).strip().lstrip("-").strip()
    if len(caption) < 20:
        return None
    instrumental = not s.get("vocals", True)
    lyrics = str(raw.get("lyrics") or "").strip()
    if instrumental:
        lyrics = "\n\n".join(l.strip() for l in lyrics.splitlines() if l.strip().startswith("["))
        if "instrumental" not in caption.lower():
            caption += " Instrumental, no vocals."
    elif not re.search(r"^[^\[\n].+", lyrics, re.M):
        return None  # vocal song without any sung line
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
