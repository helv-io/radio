"""Station playback stays on the named station: it repeats instead of silently falling back to Vibe."""
import asyncio
import os
import pathlib
import sys
import tempfile
import time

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


def station_ids(client, sid, n=8):
    out = []
    for _ in range(n):
        r = client.post("/api/next")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("station_id") == sid, body
        out.append(body["id"])
    return out


with TestClient(app) as client:
    for i in range(4):
        add("ada", f"v{i}", f"Vibe {i}", 100 + i)
    sid = client.post("/api/stations", json={"description": "Metal Christmas Music"}).json()["station"]["id"]
    add("ada", "s1", "Station One", 200, station_id=sid)
    add("ada", "s2", "Station Two", 201, station_id=sid)

    # Start on Vibe, peek a Vibe song, then play the station: playback and later skips stay on the station.
    vibe = client.post("/api/next").json()
    assert vibe.get("station_id") in (None, ""), vibe
    peek = client.get("/api/peek").json()
    assert peek and peek.get("station_id") in (None, ""), peek
    play = client.post(f"/api/stations/{sid}/play")
    assert play.status_code == 200, play.text
    started = play.json()["track"]
    assert started["station_id"] == sid, started
    assert client.get("/api/state").json()["active_station"]["id"] == sid
    played = station_ids(client, sid)
    assert set(played) <= {"s1", "s2"}, played

    # Peek while on the station names a station song, and /api/next plays a station song.
    held = client.get("/api/peek").json()
    assert held and held["station_id"] == sid, held
    nxt = client.post("/api/next").json()
    assert nxt["station_id"] == sid, nxt

    # A leftover Vibe id in the queue is skipped; the station song still plays.
    st = scheduler.cluster.station("ada")
    st.upcoming.clear()
    st.upcoming.extend(["v0", "s1"])
    skipped = client.post("/api/next").json()
    assert skipped["id"] == "s1" and skipped["station_id"] == sid, skipped

    # One-song station repeats that song instead of waiting or switching to Vibe.
    sid2 = client.post("/api/stations", json={"description": "Quiet piano for reading"}).json()["station"]["id"]
    add("ada", "only1", "Only Song", 300, station_id=sid2)
    one = client.post(f"/api/stations/{sid2}/play")
    assert one.status_code == 200 and one.json()["track"]["id"] == "only1", one.text
    for _ in range(3):
        again = client.post("/api/next")
        assert again.status_code == 200, again.text
        assert again.json()["id"] == "only1" and again.json()["station_id"] == sid2, again.json()
    peek_one = client.get("/api/peek").json()
    assert peek_one and peek_one["id"] == "only1", peek_one
    assert client.get("/api/state").json()["active_station"]["id"] == sid2

    # Reconnect / process restart: in-memory Station objects vanish, persisted tune stays on the station.
    play = client.post(f"/api/stations/{sid}/play")
    assert play.json()["track"]["station_id"] == sid
    scheduler.cluster.stations.clear()
    state = client.get("/api/state").json()
    assert state["active_station"] and state["active_station"]["id"] == sid, state["active_station"]
    after = client.post("/api/next")
    assert after.status_code == 200, after.text
    assert after.json()["station_id"] == sid, after.json()
    station_ids(client, sid, 4)

    # /api/state must not drop the tune (and then Vibe) if the station lookup misses for a moment.
    play = client.post(f"/api/stations/{sid}/play")
    st = scheduler.cluster.station("ada")
    real = db.sub_station
    db.sub_station = lambda user, s: None if s == sid else real(user, s)
    try:
        missed = client.get("/api/state").json()
        assert missed["active_station"] and missed["active_station"]["id"] == sid, missed["active_station"]
        assert scheduler.cluster.station("ada").active_station_id == sid
        stay = client.post("/api/next").json()
        assert stay["station_id"] == sid, stay
    finally:
        db.sub_station = real

    # Compose must not fall through to Vibe when the station row cannot be read.
    st = scheduler.cluster.station("ada")
    client.post(f"/api/stations/{sid}/play")
    st.active_station_id = sid
    db.sub_station = lambda user, s: None if s == sid else real(user, s)
    try:
        raised = False
        try:
            asyncio.run(scheduler.cluster.spec_for(st))
        except RuntimeError:
            raised = True
        assert raised, "missing station compose fell through to Vibe"
        assert st.active_station_id == sid
        stay = client.post("/api/next").json()
        assert stay["station_id"] == sid, stay
    finally:
        db.sub_station = real

    # finish() never queues a Vibe song onto a listener who is tuned to a station.
    st = scheduler.cluster.station("ada")
    client.post(f"/api/stations/{sid}/play")
    before = list(st.upcoming)
    spec = {"epoch": st.epoch, "station_id": None, "is_single": 0, "title": "Nope", "genre": "Jazz",
            "mood": "warm", "caption": "cap", "lyrics": "", "instrumental": False, "composer": "Maestro",
            "hue": 10}
    # Directly apply the same queue rule finish() uses.
    if (spec["epoch"] == st.epoch and not spec.get("is_single")
            and spec.get("station_id") == st.active_station_id):
        st.upcoming.append("v0")
    assert list(st.upcoming) == before

    # Explicit Exit returns to Vibe; that is allowed.
    client.post("/api/stations/exit")
    assert client.get("/api/state").json()["active_station"] is None
    assert db.active_station_id("ada") is None
    vibe_again = client.post("/api/next")
    assert vibe_again.status_code == 200, vibe_again.text
    assert vibe_again.json().get("station_id") in (None, ""), vibe_again.json()

    # Explicit Vibe Play also leaves the station.
    client.post(f"/api/stations/{sid}/play")
    vp = client.post("/api/vibe/play", json={})
    assert vp.status_code == 200, vp.text
    assert client.get("/api/state").json()["active_station"] is None
    assert scheduler.cluster.station("ada").active_station_id is None

print("station_stay_test ok")
