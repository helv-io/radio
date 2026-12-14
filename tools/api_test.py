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
from app.main import app, listen_window, track_matches  # noqa: E402

assert track_matches("bosa", "Saltwater", "ada", "Bossa nova")
assert track_matches("lofi", "Lanterns", "ada", "Lo-fi")
assert track_matches("lo-fi", "Lanterns", "ada", "Lo-fi")
assert track_matches("salt bossa", "Saltwater Postcards", "ada", "Bossa nova")
assert not track_matches("salt jazz", "Saltwater Postcards", "ada", "Bossa nova")
assert not track_matches("zzzz", "Saltwater", "ada", "Bossa nova")
assert track_matches("ada", "Saltwater", "ada", "Jazz")
assert track_matches("   ", "Saltwater", "ada", "Jazz")
assert track_matches("silver", "Paper Boats", "ada", "Jazz", "dancing in the silver light", "")
assert track_matches("sunday", "Paper Boats", "ada", "Jazz", "", "a slow sunday")
assert not track_matches("sunday", "Paper Boats", "ada", "Jazz")
assert track_matches("cozy", "Paper Boats", "ada", "Jazz", "", "", "Cozy evening")
assert listen_window(0, 0) == (0.0, -3 * 86400)
monday = 4 * 86400
assert listen_window(monday, 0) == (monday, monday)
assert listen_window(1800, 60)[0] == -3600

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

    page = client.get("/api/library?limit=2&offset=0").json()
    assert page["total"] == 5 and page["limit"] == 2 and page["offset"] == 0
    assert [i["title"] for i in page["items"]] == ["Evening Tide", "Paper Lanterns"]
    assert "prompt" not in page["items"][0] and "lyrics" not in page["items"][0]
    older = client.get("/api/library?limit=2&offset=4").json()
    assert older["total"] == 5 and [i["title"] for i in older["items"]] == ["Saltwater Postcards"]
    found = client.get("/api/library", params={"q": "bosa"}).json()
    assert found["total"] == 1 and found["items"][0]["title"] == "Saltwater Postcards"
    assert client.get("/api/library", params={"q": "zzzz"}).json()["total"] == 0
    assert client.get("/api/library", headers={"Remote-User": "mallory"}).json()["total"] == 0
    empty_facets = client.get("/api/library/facets", headers={"Remote-User": "mallory"}).json()
    assert empty_facets["genres"] == [] and empty_facets["moods"] == []
    assert empty_facets["bpm"] is None and empty_facets["seconds"] is None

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
    assert client.get("/api/library").json()["total"] == 4

    # Never-played tracks stay in the library; a song played twice shows up once, at its latest play.
    # Newest means when the song was added, not when it last played (that's History).
    add("ada", "165184a11985", "Alexa Took Our Jobs", "Indie", 50, played=False)
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", "ada", "t1", 450, "replay")
    db.ex("UPDATE tracks SET plays=3 WHERE id=?", "t5")
    lib = client.get("/api/library?limit=20").json()
    assert lib["total"] == 5
    assert [i["id"] for i in lib["items"]] == ["t5", "t4", "t2", "t1", "165184a11985"]
    alexa = lib["items"][-1]
    assert alexa["title"] == "Alexa Took Our Jobs" and alexa["played_at"] is None and not alexa["source"]
    assert alexa["plays"] == 0 and "mp3" in alexa and "flac" in alexa
    salt = next(i for i in lib["items"] if i["id"] == "t1")
    assert salt["played_at"] == 450 and salt["source"] == "replay"
    assert next(i for i in lib["items"] if i["id"] == "t5")["plays"] == 3
    assert client.get("/api/library", params={"q": "alexa"}).json()["items"][0]["id"] == "165184a11985"
    assert client.get("/api/tracks/165184a11985/download?format=mp3").status_code == 200
    assert client.get("/api/tracks/165184a11985/download?format=flac").status_code == 200
    assert client.get("/api/tracks/165184a11985/lyrics.lrc").status_code == 200
    assert client.delete("/api/tracks/165184a11985").status_code == 200
    assert client.get("/api/library", params={"q": "alexa"}).json()["total"] == 0
    assert client.get("/api/library").json()["total"] == 4

    az = client.get("/api/library", params={"sort": "az", "limit": 10}).json()
    assert [i["title"] for i in az["items"]] == ["Evening Tide", "Kitchen Radio", "Paper Lanterns", "Saltwater Postcards"]
    oldest = client.get("/api/library", params={"sort": "oldest", "limit": 10}).json()
    assert [i["id"] for i in oldest["items"]] == ["t1", "t2", "t4", "t5"]
    assert client.get("/api/library", params={"sort": "plays", "limit": 1}).json()["items"][0]["id"] == "t5"
    assert client.get("/api/library", params={"sort": "nope"}).json()["items"][0]["id"] == "t5"

    add("ada", "tf", "Paper Boats", "Soul + Jazz", 600, played=False)
    db.ex("""UPDATE tracks SET lyrics=?, caption=?, bpm=?, seconds=?, mood=?, instrumental=?, rating=?
             WHERE id=?""",
          "dancing in the silver light", "a slow sunday rain", 128, 200, "Cozy", 1, 1, "tf")
    assert client.get("/api/library", params={"q": "silver"}).json()["items"][0]["id"] == "tf"
    assert client.get("/api/library", params={"q": "sunday rain"}).json()["items"][0]["id"] == "tf"
    soul = client.get("/api/library", params={"genres": "Soul"}).json()
    assert [i["id"] for i in soul["items"]] == ["tf"]
    jazz = client.get("/api/library", params=[("genres", "Jazz"), ("genres", "Folk")]).json()
    assert {i["id"] for i in jazz["items"]} == {"tf", "t2", "t4"}
    assert client.get("/api/library", params={"moods": "Cozy"}).json()["items"][0]["id"] == "tf"
    assert client.get("/api/library", params={"bpm_min": 124, "bpm_max": 124}).json()["items"][0]["id"] == "tf"
    assert client.get("/api/library", params={"bpm_min": 100, "bpm_max": 110}).json()["total"] == 0
    assert {i["id"] for i in client.get("/api/library", params={"bpm_min": 93, "bpm_max": 93}).json()["items"]} == {"t1", "t2", "t4", "t5"}
    assert client.get("/api/library", params={"dur_min": 180, "dur_max": 220}).json()["items"][0]["id"] == "tf"
    assert "tf" not in {i["id"] for i in client.get("/api/library", params={"dur_min": 0, "dur_max": 20}).json()["items"]}
    assert client.get("/api/library", params={"voice": "instrumental"}).json()["items"][0]["id"] == "tf"
    assert "tf" not in {i["id"] for i in client.get("/api/library", params={"voice": "vocals"}).json()["items"]}
    assert client.get("/api/library", params={"rating": "liked"}).json()["items"][0]["id"] == "tf"
    assert client.get("/api/library", params={"rating": "unrated"}).json()["total"] == 4
    assert client.get("/api/library", params={"rating": "disliked"}).json()["total"] == 0
    assert client.get("/api/library", params={"sort": "longest", "limit": 1}).json()["items"][0]["id"] == "tf"
    assert client.get("/api/library", params={"sort": "bpm", "limit": 1}).json()["items"][0]["id"] == "tf"
    facets = client.get("/api/library/facets").json()
    assert "Soul" in facets["genres"] and "Jazz" in facets["genres"] and "Lo-fi" not in facets["genres"]
    assert facets["genres"] == sorted(facets["genres"], key=str.lower)
    assert "Cozy" in facets["moods"] and "warm" in facets["moods"]
    assert facets["bpm"] == {"min": 90, "max": 128}
    assert facets["seconds"]["min"] == 10 and facets["seconds"]["max"] == 200
    db.ex("UPDATE tracks SET bpm=NULL WHERE id=?", "t1")
    by_bpm = client.get("/api/library", params={"sort": "bpm", "limit": 10}).json()
    assert by_bpm["items"][-1]["id"] == "t1"
    assert "t1" not in {i["id"] for i in client.get("/api/library", params={"bpm_min": 80, "bpm_max": 140}).json()["items"]}
    db.ex("UPDATE tracks SET bpm=90 WHERE id=?", "t1")
    assert client.delete("/api/tracks/tf").status_code == 200
    assert client.get("/api/library").json()["total"] == 4

    hist = client.get("/api/history?limit=3&offset=0").json()
    assert hist["total"] == 5 and hist["limit"] == 3
    assert [(i["id"], i["source"]) for i in hist["items"]] == [("t5", "fresh"), ("t1", "replay"), ("t4", "fresh")]
    assert all(i["play_id"] and i["played_at"] for i in hist["items"])
    assert "lyrics" not in hist["items"][0]
    older_plays = client.get("/api/history?limit=2&offset=3").json()
    assert [(i["id"], i["source"]) for i in older_plays["items"]] == [("t2", "fresh"), ("t1", "fresh")]
    assert client.get("/api/history", headers={"Remote-User": "mallory"}).json()["total"] == 0
    now = time.time()
    today_start, week_start = listen_window(now, 0)
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", "ada", "t4", today_start + 30, "fresh")
    if today_start - 60 >= week_start:
        db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", "ada", "t2", today_start - 60, "replay")
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", "ada", "t5", week_start - 3600, "fresh")
    counted = client.get("/api/history", params={"tz": 0, "limit": 1}).json()
    expect_today = 1
    expect_week = 1 + (1 if today_start - 60 >= week_start else 0)
    assert counted["today"] == expect_today and counted["week"] == expect_week
    assert counted["week"] >= counted["today"]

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
    # Hit craft augments the section format and never replaces it.
    assert "HIT CRAFT" in maestro.SYSTEM and "Genre first, formula second" in maestro.SYSTEM
    assert "chorus written out in full every time" in maestro.SYSTEM and "Reply with JSON only" in maestro.SYSTEM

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

    # Maestro's bench. Dry-run calls maestro.messages and compose_body, and writes nothing.
    ada_settings = db.one("SELECT settings FROM users WHERE name=?", "ada")["settings"]
    n_tracks = db.one("SELECT COUNT(*) n FROM tracks")["n"]
    n_events = db.one("SELECT COUNT(*) n FROM events")["n"]
    epoch, prompts = st.epoch, list(st.prompts)
    assert client.get("/").text.find('id="play"') > 0
    assert client.get("/dev").status_code == 404
    assert client.post("/api/dev/compose", json={"user": "ada", "n": 1}).status_code == 404
    page = client.get("/dev", headers={"Remote-User": "helvio"})
    assert page.status_code == 200 and "bench-form" in page.text and "Maestro" in page.text
    bench = client.get("/api/dev/bench", headers={"Remote-User": "helvio"}).json()
    assert bench["you"] == "helvio" and bench["batch"] == 3 and bench["composer"] is None
    assert "Jazz" in bench["genres"] and "Cozy" in bench["moods"]

    dry = client.post("/api/dev/compose", headers={"Remote-User": "helvio"}, json={
        "user": "ada", "genres": ["Jazz", "Bossa nova"], "mood": "Cozy", "steer": "more brushes",
        "vocals": False, "energy": "Soft and easy", "scene": "Sunday kitchen", "era": "The 70s",
        "instruments": ["Piano", "Horns"], "n": 2,
    })
    assert dry.status_code == 200, dry.text
    plan = dry.json()
    assert plan["dry_run"] is True and plan["saved"] is False and plan["user"] == "ada" and plan["n"] == 2
    assert plan["tracks"] == [] and plan["plan"] is None and plan["raw"] == "" and plan["composer"] is None
    assert plan["messages"][0]["content"] == maestro.SYSTEM
    assert "[Verse 1 - Soft Female Vocal, Piano Only]" in plan["messages"][0]["content"]
    user_prompt = plan["messages"][1]["content"]
    assert user_prompt.startswith(plan["clock"]["line"])
    assert "more brushes" in user_prompt and "INSTRUMENTAL" in user_prompt
    assert "Soft and easy" in user_prompt and "Piano" in user_prompt and "The 70s" in user_prompt
    assert "Plan the next 2 songs" in user_prompt and "Genre and mood are pinned" in user_prompt
    body = scheduler.compose_body(plan["messages"], plan["n"])
    assert plan["request"] == {"temperature": body["temperature"], "max_tokens": body["max_tokens"],
                                "response_format": body["response_format"]}
    assert plan["request"]["temperature"] == 0.95 and plan["request"]["max_tokens"] == 1800
    landing, avoid = maestro.taste_weights("ada")
    assert [r["line"] for r in plan["weights"]["landing"]] == [f"{name} {score:+d}" for name, score in landing]
    assert [r["line"] for r in plan["weights"]["avoid"]] == [f"{name} {score:+d}" for name, score in avoid]
    assert plan["served"] == maestro.served_rotation("ada") and plan["served"]
    assert plan["stand_in"] and plan["stand_in"][0]["instrumental"] and plan["stand_in"][0]["fallback"]
    assert db.one("SELECT settings FROM users WHERE name=?", "ada")["settings"] == ada_settings
    assert db.one("SELECT COUNT(*) n FROM tracks")["n"] == n_tracks
    assert db.one("SELECT COUNT(*) n FROM events")["n"] == n_events
    assert not db.q("SELECT value FROM events WHERE user=? AND kind='steer' AND value=?", "ada", "more brushes")
    assert st.epoch == epoch and list(st.prompts) == prompts

    wide = client.post("/api/dev/compose", headers={"Remote-User": "helvio"}, json={"user": "helvio", "n": 99}).json()
    assert wide["n"] == 6 and "Plan the next 6 songs" in wide["messages"][1]["content"]
    assert "New listener with no history yet" in wide["messages"][1]["content"]
    assert db.user_settings("helvio")["genres"] == [] and db.user_settings("helvio")["mood"] == ""
    assert client.post("/api/dev/compose", headers={"Remote-User": "helvio"}, json={"user": "bad name"}).status_code == 400
    assert client.post("/api/dev/render", headers={"Remote-User": "helvio"}, json={"plan": "nope", "index": 0}).status_code == 404
    token = scheduler.cluster.stash_plan("ada", [{
        "title": "Bench Only", "genre": "Jazz", "mood": "Cozy",
        "caption": "A warm brushed jazz trio, late and close, instrumental, no vocals, 90 BPM",
        "lyrics": "[Intro]\n\n[Theme]", "hue": 30, "instrumental": True, "art": "A quiet kitchen at dusk",
    }])
    assert client.post("/api/dev/render", json={"plan": token, "index": 0}).status_code == 404
    assert client.post("/api/dev/render", headers={"Remote-User": "helvio"}, json={"plan": token, "index": 3}).status_code == 404
    busy = client.post("/api/dev/render", headers={"Remote-User": "helvio"}, json={"plan": token, "index": 0})
    assert busy.status_code == 409, busy.text
    assert not db.q("SELECT title FROM tracks WHERE title=?", "Bench Only")
    assert db.one("SELECT COUNT(*) n FROM tracks")["n"] == n_tracks

print("api ok")
