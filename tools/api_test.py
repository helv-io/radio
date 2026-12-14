"""API checks for the library, delete, settings wishes, and the in-progress song panel."""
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

from app import audio, db, maestro, scheduler  # noqa: E402
from app.main import app, track_matches  # noqa: E402

assert track_matches("bosa", "Saltwater", "ada", "Bossa nova")
assert track_matches("lofi", "Lanterns", "ada", "Lo-fi")
assert track_matches("lo-fi", "Lanterns", "ada", "Lo-fi")
assert track_matches("salt bossa", "Saltwater Postcards", "ada", "Bossa nova")
assert not track_matches("salt jazz", "Saltwater Postcards", "ada", "Bossa nova")
assert not track_matches("zzzz", "Saltwater", "ada", "Bossa nova")
assert track_matches("ada", "Saltwater", "ada", "Jazz")
assert track_matches("   ", "Saltwater", "ada", "Jazz")

s = {"vocals": True, "genres": ["Jazz"], "genre": "Jazz", "mood": "Cozy",
     "energy": "Soft and easy", "scene": "Sunday kitchen", "era": "The 70s",
     "instruments": ["Piano", "Horns"], "hidden_ideas": ["rainy-day bossa nova"]}
wishes = maestro.listener_wishes(s)
assert any("Soft and easy" in line for line in wishes)
assert any("Sunday kitchen" in line for line in wishes)
assert any("The 70s" in line for line in wishes)
assert any("Piano" in line and "Horns" in line for line in wishes)
assert all("rainy-day" not in line for line in wishes)
assert maestro.listener_wishes({}) == []
cap = maestro.fallback(s, 1)[0]["caption"]
assert "Soft and easy" in cap and "Sunday kitchen" in cap and "Piano" in cap
cap_plain = maestro.fallback({"vocals": True, "genres": [], "genre": ""}, 1)[0]["caption"]
assert "Soft and easy" not in cap_plain


def add(user, tid, title, genre, ts, played=True):
    db.ensure_user(user)
    db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, title, genre, "warm", "cap", "", 0, "{}", "supremacy", "Maestro",
          10, 1, 90, "C major", 1, 20, ts)
    if played:
        db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", user, tid, ts, "fresh")
    for p in audio.track_paths(user, tid).values():
        p.write_bytes(b"x")


with TestClient(app) as client:
    add("ada", "t1", "Saltwater Postcards", "Bossa nova", 100)
    add("ada", "t2", "Kitchen Radio", "Jazz", 200)
    add("ada", "t3", "Window Light", "Lo-fi", 300)
    add("ada", "t4", "Paper Lanterns", "Folk", 400)
    add("ada", "t5", "Evening Tide", "Ambient", 500)
    add("bob", "tb", "Bob's Song", "Pop", 600)

    page = client.get("/api/history?limit=2&offset=0").json()
    assert page["total"] == 5 and page["limit"] == 2 and page["offset"] == 0
    assert [i["title"] for i in page["items"]] == ["Evening Tide", "Paper Lanterns"]
    assert "prompt" not in page["items"][0]
    older = client.get("/api/history?limit=2&offset=4").json()
    assert older["total"] == 5 and [i["title"] for i in older["items"]] == ["Saltwater Postcards"]
    found = client.get("/api/history", params={"q": "bosa"}).json()
    assert found["total"] == 1 and found["items"][0]["title"] == "Saltwater Postcards"
    assert client.get("/api/history", params={"q": "zzzz"}).json()["total"] == 0
    assert client.get("/api/history", headers={"Remote-User": "mallory"}).json()["total"] == 0

    st = scheduler.cluster.station("ada")
    st.upcoming.append("t3")
    st.current = "t3"
    assert client.delete("/api/tracks/t3", headers={"Remote-User": "mallory"}).status_code == 404
    assert audio.track_paths("ada", "t3")["mp3"].exists()
    assert client.delete("/api/tracks/tb").status_code == 404
    assert db.track("tb")["user"] == "bob"
    gone = client.delete("/api/tracks/t3")
    assert gone.status_code == 200 and gone.json()["ok"] is True
    assert db.track("t3") is None
    assert db.q("SELECT id FROM plays WHERE track_id=?", "t3") == []
    for p in audio.track_paths("ada", "t3").values():
        assert not p.exists()
    assert "t3" not in st.upcoming and st.current is None
    assert client.get("/api/history").json()["total"] == 4

    # Never-played tracks stay in the library; a song played twice shows up once, at its latest play.
    add("ada", "165184a11985", "Alexa Took Our Jobs", "Indie", 50, played=False)
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", "ada", "t1", 450, "replay")
    db.ex("UPDATE tracks SET plays=3 WHERE id=?", "t5")
    lib = client.get("/api/history?limit=20").json()
    assert lib["total"] == 5
    assert [i["id"] for i in lib["items"]] == ["t5", "t1", "t4", "t2", "165184a11985"]
    alexa = lib["items"][-1]
    assert alexa["title"] == "Alexa Took Our Jobs" and alexa["played_at"] is None and not alexa["source"]
    assert alexa["plays"] == 0 and "mp3" in alexa and "flac" in alexa
    salt = next(i for i in lib["items"] if i["id"] == "t1")
    assert salt["played_at"] == 450 and salt["source"] == "replay"
    assert next(i for i in lib["items"] if i["id"] == "t5")["plays"] == 3
    assert client.get("/api/history", params={"q": "alexa"}).json()["items"][0]["id"] == "165184a11985"
    assert client.get("/api/tracks/165184a11985/download?format=mp3").status_code == 200
    assert client.get("/api/tracks/165184a11985/download?format=flac").status_code == 200
    assert client.get("/api/tracks/165184a11985/lyrics.lrc").status_code == 200
    assert client.delete("/api/tracks/165184a11985").status_code == 200
    assert client.get("/api/history", params={"q": "alexa"}).json()["total"] == 0
    assert client.get("/api/history").json()["total"] == 4

    epoch = st.epoch
    saved = client.post("/api/settings", json={
        "energy": "  Soft and easy  ", "scene": "Sunday kitchen", "era": "The 70s",
        "instruments": ["Piano", "piano", "Horns"], "format": "flac",
        "genres": ["Jazz", "Bossa nova"], "vocals": False,
        "hidden_ideas": ["rainy-day bossa nova"],
    }).json()["settings"]
    assert saved["energy"] == "Soft and easy"
    assert saved["instruments"] == ["Piano", "Horns"]
    assert saved["format"] == "flac" and saved["vocals"] is False
    assert saved["genres"] == ["Jazz", "Bossa nova"]
    assert saved["hidden_ideas"] == ["rainy-day bossa nova"]
    assert st.epoch == epoch + 1
    state = client.get("/api/state").json()
    assert state["settings"]["scene"] == "Sunday kitchen"
    assert state["mp3_bitrate"] == "320k"
    text = maestro.taste_brief("ada", state["settings"])
    assert "Styles landing well" in text and "Ambient +2" in text and "mood warm +2" in text
    assert "Styles NOT landing" not in text and "Favorites by repeat plays" not in text
    assert "Songs they LIKED" not in text and "The genre above is pinned" in text
    served = text.split("Just served, back-to-back", 1)[1].split("Already played", 1)[0]
    assert served.index("Ambient") < served.index("Folk") < served.index("Jazz") < served.index("Bossa nova")
    db.ex("UPDATE tracks SET plays=9, rating=-1 WHERE id=?", "t1")
    db.ex("UPDATE tracks SET plays=1 WHERE id=?", "t2")
    weighed = maestro.taste_brief("ada", state["settings"])
    landing = weighed.split("Styles landing well", 1)[1].split("Styles NOT landing", 1)[0]
    avoid = weighed.split("Styles NOT landing", 1)[1].split("Just served", 1)[0]
    assert "Ambient +2" in landing and "Jazz" not in landing
    assert "Saltwater" not in landing and "Kitchen Radio" not in landing
    assert "Bossa nova -5" in avoid and "mood warm -3" in avoid
    bob = maestro.taste_brief("bob", {})
    assert "Favorites by repeat plays" not in bob and "Styles landing well" not in bob
    assert "New listener with no history yet" in bob and "Pop / warm" in bob
    assert "The genre is pinned" in maestro.messages("ada", state["settings"], 3)[1]["content"]
    assert "distinct genre and a distinct mood" in maestro.messages("bob", {}, 3)[1]["content"]
    assert "[Verse 1 - Soft Female Vocal, Piano Only]" in maestro.SYSTEM
    assert "exactly one blank line between consecutive" in maestro.SYSTEM

    add("cara", "c1", "Harbor", "Sea Shanty", 1)
    add("cara", "c2", "Dust", "Lo-fi + Jazz", 2)
    add("cara", "c3", "Noon", "Pop", 3)
    add("cara", "c4", "Lantern", "Folk", 4)
    db.ex("UPDATE tracks SET mood=?, rating=?, plays=? WHERE id=?", "Hype", -1, 9, "c1")
    db.ex("UPDATE tracks SET mood=?, rating=?, plays=? WHERE id=?", "Cozy", 1, 5, "c2")
    db.ex("UPDATE tracks SET mood=?, rating=?, plays=? WHERE id=?", "Happy", 0, 4, "c3")
    db.ex("UPDATE tracks SET mood=?, rating=?, plays=? WHERE id=?", "Melancholy", 0, 1, "c4")
    db.event("cara", "skip", "90", "c1")
    db.event("cara", "skip", "10", "c3")
    db.event("cara", "skip", "8", "c4")
    assert maestro.taste_weights("cara") == (
        [("Jazz", 8), ("Lo-fi", 8), ("mood Cozy", 8), ("mood Happy", 2), ("Pop", 2)],
        [("mood Hype", -5), ("Sea Shanty", -5), ("Folk", -1), ("mood Melancholy", -1)],
    )
    cara = maestro.taste_brief("cara", {})
    assert "Jazz +8, Lo-fi +8, mood Cozy +8, mood Happy +2, Pop +2" in cara
    assert "mood Hype -5, Sea Shanty -5, Folk -1, mood Melancholy -1" in cara
    flavor = cara.split("for flavor only", 1)[1].split("Just served", 1)[0]
    assert "Dust [Lo-fi + Jazz]" in flavor and "Harbor" not in flavor and "Noon" not in flavor
    just = cara.split("Just served, back-to-back", 1)[1].split("Already played", 1)[0]
    assert just.index("Folk / Melancholy") < just.index("Pop / Happy")
    assert just.index("Lo-fi + Jazz / Cozy") < just.index("Sea Shanty / Hype")
    assert "Go sideways" in cara
    both = maestro.messages("cara", {"genres": ["Jazz"], "mood": "Cozy"}, 2)[1]["content"]
    assert "Genre and mood are pinned" in both
    replayed = client.post("/api/replay", json={"track_id": "t5"}).json()
    assert replayed["plays"] == 4 and replayed["source"] == "replay"
    assert "Soft and easy" in text and "Sunday kitchen" in text and "The 70s" in text
    assert "Piano" in text and "Horns" in text
    assert "rainy-day bossa nova" not in text
    assert "INSTRUMENTAL" in text
    assert "Jazz" in text and "Bossa nova" in text
    capped = client.post("/api/settings", json={"instruments": ["A", "B", "C", "D", "E"]}).json()["settings"]
    assert capped["instruments"] == ["B", "C", "D", "E"]
    assert client.post("/api/settings", json={"format": "wav"}).json()["settings"]["format"] == "flac"

    client.post("/api/steer", json={"text": "more upbeat"})
    assert "more upbeat" in client.get("/api/steers").json()
    assert client.post("/api/steers/dismiss", json={"text": "more upbeat"}).json()["ok"] is True
    assert client.get("/api/steers").json() == []

    st.inflight.append({
        "epoch": st.epoch, "node": "supremacy", "title": "Paper Lanterns", "stage": "generating",
        "started": time.time() - 12, "genre": "Folk & Acoustic", "mood": "tender",
        "prompt": "Fingerpicked guitar, warm and close, 100 BPM", "lyrics": "[Verse]\nhello",
        "vocals": True, "seed": 42, "composer": "Maestro", "bpm": None, "key": "",
        "wishes": {"genres": ["Jazz"], "mood": "Cozy", "vocals": True, "energy": "Soft and easy",
                   "scene": "Sunday kitchen", "era": "The 70s", "instruments": ["Piano"]},
    })
    making = client.get("/api/state").json()["making"]
    assert len(making) == 1
    job = making[0]
    assert job["node"] == "supremacy" and job["stage"] == "generating"
    assert job["prompt"].startswith("Fingerpicked") and job["seed"] == 42
    assert job["vocals"] is True and job["mood"] == "tender" and job["genre"] == "Folk & Acoustic"
    assert job["wishes"]["energy"] == "Soft and easy" and job["wishes"]["instruments"] == ["Piano"]
    assert job["bpm"] is None and job["elapsed"] >= 12

    bare = client.get("/api/tracks/t1/lyrics.lrc")
    assert bare.status_code == 200 and bare.text == ""
    assert bare.headers["content-type"].startswith("text/plain")
    side = audio.lrc_path("ada", "t2")
    side.write_text("[00:01.50] Kitchen light\n[00:04.00] Stay\n", encoding="utf-8")
    got = client.get("/api/tracks/t2/lyrics.lrc")
    assert got.status_code == 200 and "Kitchen light" in got.text and "Stay" in got.text
    assert client.get("/api/tracks/t2/lyrics.lrc", headers={"Remote-User": "mallory"}).status_code == 404
    assert client.delete("/api/tracks/t2").status_code == 200
    assert not side.exists()

    nxt = client.post("/api/next")
    assert nxt.status_code == 200, nxt.text
    stj = client.get("/api/state").json()
    assert stj["current"]["id"] == nxt.json()["id"]
    assert isinstance(stj["started_at"], float) and 0 <= stj["elapsed"] < 5

print("api ok")
