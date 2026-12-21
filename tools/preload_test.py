"""Checks for /api/peek: it tells the player what plays next without playing it, and /api/next then plays that song."""
import os
import pathlib
import sys
import tempfile

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(tmp)
os.environ["RADIO_DEV_USER"] = "ada"
os.environ["RADIO_NODES"] = ""
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import audio, db, scheduler  # noqa: E402
from app.main import app  # noqa: E402


def add(user, tid, title, ts, station_id=None, rating=0, plays=1):
    db.ensure_user(user)
    db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,rating,plays)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, title, "Jazz", "warm", "cap", "", 0, "{}", "gpu", "Maestro", 100, 1, 90, "C major", 1, 20,
          ts, station_id, rating, plays)
    for p in audio.track_paths(user, tid).values():
        p.write_bytes(b"x")
    if plays:
        db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", user, tid, ts, "fresh")


def plays_of(tid):
    return db.track(tid)["plays"]


def play_rows():
    return len(db.q("SELECT 1 FROM plays"))


with TestClient(app) as client:
    for i in range(6):
        add("ada", f"m{i}", f"Main {i}", 100 + i)
    c = scheduler.cluster
    st = c.station("ada")
    st.current = "m0"

    # A fresh queued song is what peek names, and peeking leaves the queue, plays and history alone.
    st.upcoming.append("m5")
    before = (play_rows(), plays_of("m5"), list(st.upcoming))
    for _ in range(3):
        p = client.get("/api/peek").json()
        assert p["id"] == "m5" and p["source"] == "fresh", p
    assert (play_rows(), plays_of("m5"), list(st.upcoming)) == before
    n = client.post("/api/next").json()
    assert n["id"] == "m5" and plays_of("m5") == before[1] + 1

    # Queue dry: the replay is picked once, held, and /api/next plays exactly that song.
    st.upcoming.clear()
    before = play_rows()
    picks = {client.get("/api/peek").json()["id"] for _ in range(8)}
    assert len(picks) == 1, picks
    held = picks.pop()
    assert held != st.current
    assert play_rows() == before and st.peeked == held
    n = client.post("/api/next").json()
    assert n["id"] == held and n["source"] == "replay", n
    assert st.peeked is None

    # A held replay that was deleted (or disliked) is dropped and another song is chosen.
    st.upcoming.clear()
    held = client.get("/api/peek").json()["id"]
    db.ex("UPDATE tracks SET rating=-1 WHERE id=?", held)
    p = client.get("/api/peek").json()
    assert p["id"] != held, p
    n = client.post("/api/next").json()
    assert n["id"] == p["id"] and n["id"] != held
    db.ex("UPDATE tracks SET rating=0 WHERE id=?", held)

    # A fresh song that finishes recording after a replay was held takes priority, in peek and in next.
    st.upcoming.clear()
    held = client.get("/api/peek").json()["id"]
    fresh = next(f"m{i}" for i in range(6) if f"m{i}" not in (held, st.current))
    st.upcoming.append(fresh)
    assert client.get("/api/peek").json()["id"] == fresh
    assert client.post("/api/next").json()["id"] == fresh

    # Waiting for a fresh song (Vibe Play): nothing to preload yet.
    st.wait_fresh = True
    st.upcoming.clear()
    assert client.get("/api/peek").json() is None
    assert client.post("/api/next").status_code == 202
    st.wait_fresh = False

    # Singles and other stations' songs in the queue are skipped by peek just as /api/next skips them.
    add("ada", "s1", "A Single", 300)
    db.ex("UPDATE tracks SET is_single=1 WHERE id='s1'")
    st.upcoming.extend(["s1", "m2"])
    assert client.get("/api/peek").json()["id"] == "m2"
    assert client.post("/api/next").json()["id"] == "m2"

print("preload_test ok")
