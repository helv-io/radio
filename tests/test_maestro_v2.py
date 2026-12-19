"""Comprehensive unit tests for Maestro v2:
- Smooth 15-minute weekday/weekend time-slot taste model & recency decay
- repeat event logging & replay deduplication
- Steer decay/TTL & removal of mood_read echo chamber
- Algorithmic exploration director (Home Base / Sideways Walk / Wild Leap + skip pressure)
- Structural title anti-repetition & expanded fallback pool
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import random
import sys
import tempfile
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("RADIO_DATA", tempfile.mkdtemp())
os.environ.setdefault("RADIO_NODES", "")

from app import db, maestro, scheduler  # noqa: E402
from app.config import settings  # noqa: E402

TZ = ZoneInfo(settings.tz)


def _add_track(user: str, tid: str, title: str, genre: str, mood: str, created: float,
               *, rating: int = 0, plays: int = 1, lyrics: str = "[Verse 1]\nCold brass on the porch\n\n[Chorus]\nLeave the light on"):
    db.ensure_user(user)
    db.ex("""INSERT OR REPLACE INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created,plays,rating)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, title, genre, mood, "Warm test track caption with clear groove, 100 BPM", lyrics,
          0, "{}", "gpu", "Maestro", 120, 5, 100, "C major", 1, 30, created, plays, rating)


def _clear_user(user: str):
    for tbl in ("tracks", "events", "plays"):
        db.ex(f"DELETE FROM {tbl} WHERE user=?", user)
    db.ex("DELETE FROM users WHERE name=?", user)


def test_time_slot_gaussian_and_day_affinity():
    # Circular 15-minute slot math across midnight
    assert maestro.slot_of(datetime(2026, 12, 15, 0, 0, tzinfo=TZ)) == 0
    assert maestro.slot_of(datetime(2026, 12, 15, 23, 45, tzinfo=TZ)) == 95
    assert maestro.slot_distance_minutes(95, 1) == 30.0  # 23:45 -> 00:15 is 30 min

    u = "t_timeslot"
    _clear_user(u)

    # Tuesday 9:00 AM likes Classical / Focus; Friday 10:30 PM likes Synthwave / Hype; Saturday 10:00 AM likes Bossa nova / Cozy
    tue_9am = datetime(2026, 12, 15, 9, 0, tzinfo=TZ)
    wed_9am = datetime(2026, 12, 16, 9, 0, tzinfo=TZ)
    fri_1030pm = datetime(2026, 12, 18, 22, 30, tzinfo=TZ)
    sat_10am = datetime(2026, 12, 19, 10, 0, tzinfo=TZ)

    _add_track(u, "ts1", "Morning Study", "Classical", "Focus", tue_9am.timestamp(), rating=1)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "like", None, "ts1", tue_9am.timestamp())

    _add_track(u, "ts2", "Midnight Arcade", "Synthwave", "Hype", fri_1030pm.timestamp(), rating=1)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "like", None, "ts2", fri_1030pm.timestamp())

    _add_track(u, "ts3", "Patio Breeze", "Bossa nova", "Cozy", sat_10am.timestamp(), rating=1)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "like", None, "ts3", sat_10am.timestamp())

    # Hard dislike on Tuesday morning should STILL stay avoided on Friday night
    _add_track(u, "ts4", "Foghorn Blues", "Sea Shanty", "Melancholy", tue_9am.timestamp(), rating=-1)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "dislike", None, "ts4", tue_9am.timestamp())

    # Evaluate next Tuesday 9:00 AM
    next_tue_9am = datetime(2026, 12, 22, 9, 0, tzinfo=TZ)
    land_tue, avoid_tue = maestro.taste_weights(u, now=next_tue_9am)
    land_tue_d = dict(land_tue)
    assert land_tue_d.get("Classical", 0) > land_tue_d.get("Synthwave", 0)
    assert land_tue_d.get("Classical", 0) > land_tue_d.get("Bossa nova", 0)
    assert "Sea Shanty" in dict(avoid_tue)

    # Exact-weekday boost: Tuesday 9 AM > Wednesday 9 AM for a Tuesday-liked track
    w_tue = maestro._time_slot_weight(tue_9am.timestamp(), next_tue_9am, sigma_min=75.0, halflife_days=30.0)
    w_wed = maestro._time_slot_weight(tue_9am.timestamp(), wed_9am, sigma_min=75.0, halflife_days=30.0)
    # Compare day affinity directly
    assert maestro._day_affinity(tue_9am, next_tue_9am) == 1.0
    assert maestro._day_affinity(tue_9am, wed_9am) == 0.8
    assert maestro._day_affinity(tue_9am, sat_10am) == 0.2
    assert w_tue > 0 and w_wed > 0

    # Evaluate next Friday 10:30 PM -> Synthwave wins, Classical drops out, Sea Shanty STILL avoided
    next_fri_1030pm = datetime(2026, 12, 25, 22, 30, tzinfo=TZ)
    land_fri, avoid_fri = maestro.taste_weights(u, now=next_fri_1030pm)
    land_fri_d = dict(land_fri)
    assert land_fri_d.get("Synthwave", 0) > land_fri_d.get("Classical", 0)
    assert "Sea Shanty" in dict(avoid_fri)

    # Brief shows contrasting time-slot context line
    brief_tue = maestro.taste_brief(u, {}, now=next_tue_9am)
    brief_fri = maestro.taste_brief(u, {}, now=next_fri_1030pm)
    assert "Time-slot taste for Tuesday 9:00 AM" in brief_tue
    assert "Classical" in brief_tue.split("Time-slot taste for", 1)[1].splitlines()[0]
    assert "Time-slot taste for Friday 10:30 PM" in brief_fri
    assert "Synthwave" in brief_fri.split("Time-slot taste for", 1)[1].splitlines()[0]

    # Recency decay: 60-day-old like decays to ~1/4 of a fresh like at the same weekday & hour
    old_tue = datetime(2026, 10, 20, 9, 0, tzinfo=TZ)
    w_old = maestro._time_slot_weight(old_tue.timestamp(), next_tue_9am, sigma_min=75.0, halflife_days=30.0)
    w_fresh = maestro._time_slot_weight(next_tue_9am.timestamp(), next_tue_9am, sigma_min=75.0, halflife_days=30.0)
    assert 0.2 < (w_old / w_fresh) < 0.3

    # Legacy fallback: track with rating=1 and plays=3 but NO events/plays rows still credits at tracks.created
    u2 = "t_legacy"
    _clear_user(u2)
    _add_track(u2, "leg1", "Old Vinyl", "Blues", "Cozy", next_tue_9am.timestamp(), rating=1, plays=3)
    land_leg, _ = maestro.taste_weights(u2, now=next_tue_9am)
    assert dict(land_leg)["Blues"] == 7  # +5 like + 2 replays
    _clear_user(u)
    _clear_user(u2)


def test_repeat_events_and_dedup():
    u = "t_repeat"
    _clear_user(u)
    now = datetime(2026, 12, 18, 20, 0, tzinfo=TZ)
    _add_track(u, "r1", "Porch Steps", "Funk", "Happy", now.timestamp() - 3600, rating=0, plays=1)
    # Paired plays(source='replay') + events(kind='repeat') within 5s must count ONCE, not twice
    db.ex("INSERT INTO plays(user,track_id,ts,source) VALUES(?,?,?,?)", u, "r1", now.timestamp() - 60, "replay")
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "repeat", None, "r1", now.timestamp() - 59)
    # Standalone repeat event at another timestamp counts as a second replay
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "repeat", None, "r1", now.timestamp() - 10)
    land, _ = maestro.taste_weights(u, now=now)
    assert dict(land)["Funk"] == 2
    _clear_user(u)


def test_steer_decay_ttl_and_no_mood_read_echo():
    u = "t_steer"
    _clear_user(u)
    now = datetime(2026, 12, 18, 15, 0, tzinfo=TZ)
    now_ts = now.timestamp()
    db.ensure_user(u)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "steer", "fresh brass funk", None, now_ts - 15 * 60)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "steer", "fading morning jazz", None, now_ts - 110 * 60)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "steer", "expired festive breakroom", None, now_ts - 300 * 60)

    active, fading = maestro.classify_steers(u, now=now)
    assert [x["value"] for x in active] == ["fresh brass funk"]
    assert [x["value"] for x in fading] == ["fading morning jazz"]

    brief = maestro.taste_brief(u, {"mood_read": "festive breakroom loop"}, now=now)
    assert "Active listener request" in brief and "fresh brass funk" in brief
    assert "fading background context" in brief and "fading morning jazz" in brief
    assert "expired festive breakroom" not in brief
    assert "festive breakroom loop" not in brief
    assert "Your last read of their mood" not in brief
    _clear_user(u)


def test_exploration_director_and_skip_pressure():
    u = "t_director"
    _clear_user(u)
    now = datetime(2026, 12, 18, 18, 0, tzinfo=TZ)
    now_ts = now.timestamp()

    # Seed 20 recent tracks in Jazz/Lo-fi and a hard dislike in Metal
    for i in range(20):
        g = "Jazz" if i % 2 == 0 else "Lo-fi"
        _add_track(u, f"d{i}", f"Track {i}", g, "Cozy", now_ts - (20 - i) * 600, rating=1 if i == 19 else 0)
    _add_track(u, "d_hate", "Iron Scream", "Metal", "Hype", now_ts - 36000, rating=-1)

    # Check base distribution (~55 / 30 / 15) over 1000 single-slot draws
    rng = random.Random(42)
    counts = Counter(maestro.plan_slots(u, {}, 1, now=now, rng=rng)[0]["move"] for _ in range(1000))
    assert 480 <= counts["HOME BASE"] <= 620, counts
    assert 240 <= counts["SIDEWAYS WALK"] <= 360, counts
    assert 100 <= counts["WILD LEAP"] <= 210, counts

    # Check Wild Leap never picks recent-20 genres (Jazz, Lo-fi) or avoided genre (Metal)
    for _ in range(100):
        slots = maestro.plan_slots(u, {}, 3, now=now, rng=rng)
        assert len({sl["tempo_band"] for sl in slots}) == 3
        assert len({sl["texture"] for sl in slots}) == 3
        assert len({sl["title_craft"] for sl in slots}) == 3
        for sl in slots:
            assert (sl["genre_hint"] or "").lower() != "metal"
            if sl["move"] == "WILD LEAP" and sl["genre_hint"]:
                assert sl["genre_hint"].lower() not in {"jazz", "lo-fi", "metal"}

    # Add 2 quick skips in the last 30 minutes -> skip pressure shifts heavily away from HOME BASE
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "skip", "12", "d19", now_ts - 300)
    db.ex("INSERT INTO events(user,kind,value,track_id,ts) VALUES(?,?,?,?,?)", u, "skip", "8", "d18", now_ts - 120)
    assert maestro.recent_quick_skips(u, now=now) == 2
    counts_skip = Counter(maestro.plan_slots(u, {}, 1, now=now, rng=rng)[0]["move"] for _ in range(1000))
    assert counts_skip["HOME BASE"] < 160, counts_skip
    assert counts_skip["WILD LEAP"] > 380, counts_skip

    brief_skip = maestro.taste_brief(u, {}, now=now)
    assert "Skip alert:" in brief_skip

    # Pinned genre & mood are honored in messages()
    msg_pin = maestro.messages(u, {"genres": ["Rock"], "mood": "Happy"}, 3, now=now, rng=rng)[1]["content"]
    assert "Track 1 [" in msg_pin and "Track 3 [" in msg_pin
    assert "Honor pinned Rock + Happy" in msg_pin
    _clear_user(u)


def test_title_anti_repetition_and_fallback():
    u = "t_titles"
    _clear_user(u)
    now_ts = datetime(2026, 12, 18, 12, 0, tzinfo=TZ).timestamp()
    repetitive = [
        "Crescendo Coffee", "Paper Boats", "Breakroom Carol", "Morning Coffee",
        "Paper Lanterns", "Coffee Stains", "Window Light", "Breakroom Blues",
    ]
    for i, title in enumerate(repetitive):
        _add_track(u, f"tt{i}", title, "Jazz", "Cozy", now_ts - (len(repetitive) - i) * 60)

    # 200-title wall is gone; compact overused stem ban list is present
    brief = maestro.taste_brief(u, {}, now=datetime(2026, 12, 18, 12, 5, tzinfo=TZ))
    assert "Already in this listener's library" not in brief
    assert "Overused title words to AVOID" in brief
    stems = maestro.overused_title_stems(u)
    for w in ("coffee", "paper", "breakroom"):
        assert w in stems, stems

    # Stem collision detector catches permutations & shared core nouns
    assert maestro.title_collides("Coffee and Crescendo", repetitive) == "Crescendo Coffee"
    assert maestro.title_collides("Paper Cranes", repetitive) == "Paper Boats"
    assert maestro.title_collides("The Breakroom Waltz", repetitive) == "Breakroom Carol"
    assert maestro.title_collides("window-light!", repetitive) == "Window Light"
    assert maestro.title_collides("Turnstile", repetitive) is None
    assert maestro.title_collides("Cold Brass", repetitive) is None

    # scheduler.dedupe_titles catches stem collisions even without a live composer
    cl = scheduler.Cluster()
    specs = [
        {"title": "Paper Cranes", "genre": "Jazz", "caption": "Warm trio", "lyrics": "[Chorus]\nCold brass on the porch\nTurnstile clicks at dawn"},
        {"title": "Coffee and Crescendo", "genre": "Indie", "caption": "Bright guitar", "lyrics": "[Chorus]\nTwelve stairs up the hall\nFold the map tonight"},
    ]
    out = asyncio.run(cl.dedupe_titles(u, specs, comp=None))
    assert out[0]["title"] != "Paper Cranes" and not maestro.title_collides(out[0]["title"], repetitive)
    assert out[1]["title"] != "Coffee and Crescendo" and not maestro.title_collides(out[1]["title"], repetitive)

    # Fallback pool is expanded and non-repeating
    assert len(maestro.FALLBACK_TITLES) >= 50
    fb = maestro.fallback({}, 10, user=u, rng=random.Random(7))
    fb_titles = [x["title"] for x in fb]
    assert len(set(fb_titles)) == 10
    for t in fb_titles:
        assert not maestro.title_collides(t, repetitive), t
    _clear_user(u)


def run_all():
    test_time_slot_gaussian_and_day_affinity()
    test_repeat_events_and_dedup()
    test_steer_decay_ttl_and_no_mood_read_echo()
    test_exploration_director_and_skip_pressure()
    test_title_anti_repetition_and_fallback()
    print("maestro v2 tests ok (5 suites)")


if __name__ == "__main__":
    run_all()
