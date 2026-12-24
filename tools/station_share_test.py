"""Shared stations: signed-out visitors can open /stations/<id> and play its existing songs, but can never
create songs or change stations. Runs with sign-in (OIDC) turned on, so requests without a session are guests."""
import os
import sys
import tempfile
import time
import pathlib

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update(RADIO_DATA=str(tmp), RADIO_DEV_USER="", RADIO_NODES="", RADIO_OIDC_CLIENT_ID="radio",
                  RADIO_OIDC_CLIENT_SECRET="test-secret", RADIO_OIDC_ISSUER="https://auth.test")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from app import auth, db, scheduler  # noqa: E402
from app.main import app  # noqa: E402

with TestClient(app) as client:
    db.ensure_user("ada", "Ada")
    db.ensure_user("bob", "Bob")
    st = db.create_sub_station("ada", "Metal Christmas Music")
    empty = db.create_sub_station("ada", "Quiet piano for reading")
    sid = st["id"]

    def add(tid, station, single=0, user="ada"):
        db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
                 seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              tid, user, tid, tid, "Metal", "Festive", "cap", "[Verse 1]\nSnow", 0, "{}", "n", "c",
              100.0, 10.0, 100, "C major", 1, 10, time.time(), station, single)
    add("pubsong1", sid)
    add("pubsong2", sid)
    add("ad单single".replace("单", ""), None, single=1)
    add("adalib", None)

    guest = TestClient(app)   # no session cookie

    # Page: guest gets the public read-only page, not a login redirect
    r = guest.get(f"/stations/{sid}", follow_redirects=False)
    assert r.status_code == 200 and "station-data" in r.text and "Metal Christmas Music" in r.text, r.status_code
    assert "pubsong1" in r.text and "adasingle" not in r.text and "adalib" not in r.text
    for ctl in ("Rename", "Delete", "Make single", "Create"):
        assert ctl not in r.text, ctl
    r = guest.get(f"/stations/{empty['id']}", follow_redirects=False)
    assert r.status_code == 200 and "No songs in this station yet." in r.text

    # Data
    for path in (f"/stations/{sid}/data", f"/api/stations/{sid}", f"/api/stations/{sid}/tracks"):
        r = guest.get(path)
        assert r.status_code == 200, (path, r.status_code)
        ids = {t["id"] for t in r.json()["tracks"] if "tracks" in r.json()} or {t["id"] for t in r.json().get("items", [])}
        assert ids == {"pubsong1", "pubsong2"}, (path, ids)
    assert guest.get("/stations/-/station.js").status_code == 200
    assert guest.get("/stations/-/station.css").status_code == 200
    assert guest.get(f"/stations/{sid}/lyrics/pubsong1").status_code == 200
    # songs outside the station are not reachable through it
    assert guest.get(f"/stations/{sid}/media/adasingle.mp3").status_code == 404
    assert guest.get(f"/stations/{sid}/lyrics/adalib").status_code == 404
    assert guest.get("/stations/doesnotexist", follow_redirects=False).status_code in (302, 404)

    # Station lists stay private
    assert guest.get("/api/stations").status_code == 401
    assert guest.get("/stations", follow_redirects=False).status_code == 302

    # Guests can never trigger generation or change stations
    before_tracks = db.one("SELECT COUNT(*) n FROM tracks")["n"]
    calls = []
    c = scheduler.cluster
    for name in ("kick", "play_sub_station", "play_vibe", "single_ask"):
        if hasattr(c, name):
            orig = getattr(c, name)
            setattr(c, name, (lambda n, o: (lambda *a, **k: (calls.append(n), o(*a, **k))[1]))(name, orig))
    for method, path in (("POST", f"/api/stations/{sid}/play"), ("POST", "/api/next"), ("POST", "/api/vibe/play"),
                         ("POST", "/api/singles"), ("POST", "/api/stations"), ("POST", "/api/stations/exit"),
                         ("PATCH", f"/api/stations/{sid}"), ("DELETE", f"/api/stations/{sid}?mode=delete"),
                         ("POST", f"/stations/{sid}"), ("DELETE", f"/stations/{sid}")):
        r = guest.request(method, path, follow_redirects=False, json={"description": "x", "title": "x", "prompt": "x"})
        assert r.status_code in (302, 401, 403, 404, 405), (method, path, r.status_code)   # 302: sent to sign-in
    assert calls == [], calls
    assert db.one("SELECT COUNT(*) n FROM tracks")["n"] == before_tracks
    assert db.sub_station("ada", sid) and db.sub_station("ada", sid)["title"] == "Metal Christmas Music"

    # Owner still gets the app on their station URL; another signed-in user gets the public page
    owner = TestClient(app)
    owner.cookies.set(auth.SESSION, auth.sign({"u": "ada", "exp": time.time() + 600}, "session"))
    r = owner.get(f"/stations/{sid}")
    assert r.status_code == 200 and 'id="brand-name"' in r.text and 'id="station-exit"' not in r.text and "station-data" not in r.text
    other = TestClient(app)
    other.cookies.set(auth.SESSION, auth.sign({"u": "bob", "exp": time.time() + 600}, "session"))
    r = other.get(f"/stations/{sid}")
    assert r.status_code == 200 and "station-data" in r.text
    assert other.patch(f"/api/stations/{sid}", json={"title": "hijack"}).status_code == 404
    assert db.sub_station("ada", sid)["title"] == "Metal Christmas Music"

print("station share ok")
