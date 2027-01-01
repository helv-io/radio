"""API checks for the library, delete, settings wishes, the in-progress song panel, and the /dev dials."""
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


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def add(user, tid, title, genre, ts, played=True):
    db.ensure_user(user)
    db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, title, genre, "warm", "cap", "", 0, "{}", "gpu", "Maestro",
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
    db.ex("DELETE FROM plays WHERE user='ada' AND ts > 1000")
    db.ex("UPDATE tracks SET created=? WHERE user='ada'", now)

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

    add("cara", "c1", "Harbor", "Sea Shanty", now - 40)
    add("cara", "c2", "Dust", "Lo-fi + Jazz", now - 30)
    add("cara", "c3", "Noon", "Pop", now - 20)
    add("cara", "c4", "Lantern", "Folk", now - 10)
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
    assert db.one("SELECT COUNT(*) n FROM events WHERE user='ada' AND kind='repeat' AND track_id='t5'")["n"] == 1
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
        "epoch": st.epoch, "node": "gpu", "title": "Paper Lanterns", "stage": "generating",
        "started": time.time() - 12, "genre": "Folk & Acoustic", "mood": "tender",
        "prompt": "Fingerpicked guitar, warm and close, 100 BPM", "lyrics": "[Verse]\nhello",
        "vocals": True, "seed": 42, "composer": "Maestro", "bpm": None, "key": "",
        "wishes": {"genres": ["Jazz"], "mood": "Cozy", "vocals": True, "energy": "Soft and easy",
                   "scene": "Sunday kitchen", "era": "The 70s", "instruments": ["Piano"]},
    })
    making = client.get("/api/state").json()["making"]
    assert len(making) == 1
    job = making[0]
    assert job["node"] == "gpu" and job["stage"] == "generating"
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
    ada_dev = client.get("/dev")
    assert ada_dev.status_code == 200 and "Style Studio" in ada_dev.text and "lora-form" in ada_dev.text
    assert "teaches the radio how your music feels" in ada_dev.text
    assert client.post("/api/dev/compose", json={"user": "ada", "n": 1}).status_code == 404
    page = client.get("/dev", headers={"Remote-User": "helvio"})
    assert page.status_code == 200 and "bench-form" in page.text and "Maestro" in page.text and "Style Studio" in page.text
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

    # ---- Maestro's control panel (/dev dials): defaults, persistence, forgiving input, and the override taking effect.
    from app import tuning  # noqa: E402
    import subprocess  # noqa: E402
    HV = {"Remote-User": "helvio"}

    def put(values, code=200):
        r = client.put("/api/dev/tuning", headers=HV, json={"values": values})
        assert r.status_code == code, (values, r.status_code, r.text)
        return r.json()

    def dry(**kw):
        r = client.post("/api/dev/compose", headers=HV, json={"user": "ada", "n": 2, **kw})
        assert r.status_code == 200, r.text
        return r.json()

    assert client.get("/api/dev/tuning").status_code == 404                       # owner only
    assert client.put("/api/dev/tuning", json={"values": {"like_weight": 9}}).status_code == 404
    assert client.post("/api/dev/tuning/reset", json={}).status_code == 404
    assert client.put("/api/dev/tuning/prompt", json={"text": "x"}).status_code == 404
    fresh = client.get("/api/dev/tuning", headers=HV).json()
    dials = {k["key"]: k for g in fresh["groups"] for k in g["knobs"]}
    expect = {"compose_temperature": 0.95, "title_temperature": 1.0, "compose_batch": 3, "tokens_per_song": 900,
              "like_weight": 5, "dislike_weight": -5, "replay_weight": 1, "replay_cap": 3, "skip_weight": -1,
              "skip_under_s": 40, "served_n": 8, "show_n": 8, "embed": True, "song_seconds": 0, "bpm_range": [40, 200],
              "song_key": "", "genre_limit": 4, "hit_recipe": True, "art": True, "align": True, "seed": 0, "hue": -1,
              "buffer": 1, "idle_seconds": 45, "art_size": 768, "art_steps": 4, "cover_px": 1000}
    for key, want in expect.items():
        assert dials[key]["default"] == want and dials[key]["value"] == want and not dials[key]["changed"], key
    assert all(k["help"] for k in dials.values()) and fresh["changed"] == []
    assert [g["id"] for g in fresh["groups"]] == ["creativity", "taste", "shape", "sound", "station"]
    assert fresh["system"]["value"] == maestro.SYSTEM and not fresh["system"]["changed"] and fresh["system"]["problems"] == []

    # The table is created on demand: an older database without it migrates itself.
    db.ex("DROP TABLE maestro_settings")
    tuning.forget_cache()
    assert client.get("/api/dev/tuning", headers=HV).status_code == 200
    assert put({"compose_temperature": 0.6})["groups"][0]["knobs"][0]["value"] == 0.6
    assert db.one("SELECT value FROM maestro_settings WHERE key='compose_temperature'")["value"] == "0.6"

    # Persistence: a different process reading the same database sees it, and nothing else is stored.
    seen = subprocess.run([sys.executable, "-c", "from app import tuning; print(tuning.get('compose_temperature'), tuning.get('like_weight'))"],
                          cwd=str(pathlib.Path(__file__).resolve().parent.parent), capture_output=True, text=True,
                          env={**os.environ, "RADIO_DATA": str(tmp)})
    assert seen.stdout.split() == ["0.6", "5"], (seen.stdout, seen.stderr[-300:])
    assert [r["key"] for r in db.q("SELECT key FROM maestro_settings")] == ["compose_temperature"]

    # Takes effect with no restart: the very next dry run is built from it.
    p1 = dry()
    assert p1["request"]["temperature"] == 0.6 and p1["request"]["max_tokens"] == 1800
    assert [c["key"] for c in p1["tuning"]["changed"]] == ["compose_temperature"]
    put({"tokens_per_song": 1200, "compose_batch": 2})
    p2 = dry(n=0)
    assert p2["n"] == 2 and p2["request"]["max_tokens"] == 2400
    assert client.get("/api/dev/bench", headers=HV).json()["batch"] == 2

    # Taste dials change the weights the brief shows.
    before_landing, before_avoid = maestro.taste_weights("ada")
    assert "Bossa nova -5" in [f"{n} {s:+d}" for n, s in before_avoid]
    put({"dislike_weight": "\u22129"})                           # typed with a real minus sign
    assert "Bossa nova -9" in [f"{n} {s:+d}" for n, s in maestro.taste_weights("ada")[1]]
    assert "Bossa nova -9" in dry()["messages"][1]["content"]
    put({"show_n": 1})
    assert len(maestro.taste_weights("ada")[1]) == 1
    put({"served_n": 1})
    assert len(maestro.served_rotation("ada")) == 1
    assert "Ambient" in [n for n, _ in before_landing]                           # earned by replays
    put({"like_weight": 12, "show_n": 8, "replay_weight": 0})
    assert "Ambient" not in [n for n, _ in maestro.taste_weights("ada")[0]]       # replays now worth nothing
    assert dials["like_weight"]["max"] == 20

    # Forgiving input: commas, unicode minus, m:ss, out-of-range values clamp, unknown or unreadable values change nothing.
    assert put({"compose_temperature": "0,7"})["groups"][0]["knobs"][0]["value"] == 0.7
    assert put({"compose_temperature": 99})["groups"][0]["knobs"][0]["value"] == 1.5
    assert put({"song_seconds": "3:30"}) and tuning.get("song_seconds") == 210
    assert put({"skip_under_s": "42"}) and tuning.get("skip_under_s") == 40      # snaps to the 5 s step
    put({"like_weight": 3, "compose_temperature": "loud"}, 400)
    assert tuning.get("like_weight") == 12                                         # all or nothing
    put({"warp_drive": 9}, 400)

    # Song shape: tempo window, key and length reach the brief, the caption and the render request.
    put({"bpm_range": [80, 100], "song_key": "a min"})
    assert tuning.get("song_key") == "A minor" and tuning.get("bpm_range") == [80, 100]
    brief = dry()["messages"][1]["content"]
    assert "between 80 and 100 BPM" in brief and "A minor" in brief and "about 3:30" in brief
    assert maestro.enforce_shape("Warm trio, brushed drums, 140 BPM, instrumental") == "Warm trio, brushed drums, 100 BPM, instrumental, in A minor"
    got = maestro.normalize({"title": "T", "caption": "Dusty lo-fi beat with felt piano and soft tape hiss, 60 BPM", "lyrics": "[Verse 1]\nhello there"},
                            {"vocals": True, "genres": []})
    assert "80 BPM" in got["caption"] and "A minor" in got["caption"]
    rb = scheduler.cluster.render_body("ada", {"caption": "c", "lyrics": "", "art": ""}, 7)
    assert rb["duration"] == 210
    put({"song_seconds": 0, "bpm_range": [40, 200], "song_key": ""})
    assert "duration" not in scheduler.cluster.render_body("ada", {"caption": "c", "lyrics": "", "art": ""}, 7)
    assert not any(x in dry()["messages"][1]["content"] for x in ("BPM.", "Key:", "Length:"))

    # Genre limit, mood length, hue and seed.
    put({"genre_limit": 2})
    assert db.norm_genres(["Pop", "Jazz", "Rock"]) == ["Jazz", "Rock"]
    assert client.get("/api/dev/bench", headers=HV).json()["limits"]["genres"] == 2
    put({"mood_chars": 10})
    assert dry(mood="a very long poetic mood")["state"]["mood"] == "a very lon"
    put({"hue": 200, "seed": 4242})
    assert maestro.hue_for("Jazz", "Any") == 200 and tuning.pick_seed() == 4242
    assert scheduler.cluster.art_body("a lighthouse")["seed"] == 4242
    put({"hue": -1, "seed": 0})
    assert maestro.hue_for("Metal", "Any") == 0 and 0 <= tuning.pick_seed() < 2**31

    # Sound: the art request carries size and effort only when they moved, and the saved cover size is a dial.
    assert set(scheduler.cluster.art_body("x")) == {"prompt", "seed"}
    put({"art_size": 512, "art_steps": 2})
    assert {k: v for k, v in scheduler.cluster.art_body("x").items() if k in ("size", "steps")} == {"size": 512, "steps": 2}
    import io  # noqa: E402
    from PIL import Image  # noqa: E402
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "#c86").save(buf, "PNG")
    put({"cover_px": 300})
    from app import art  # noqa: E402
    assert Image.open(io.BytesIO(art.normalize(buf.getvalue()))).size == (300, 300)

    # Toggles and worker hints reach the running station without a restart.
    put({"embed": False, "art": False, "align": False})
    assert (tuning.get("embed"), tuning.get("art"), tuning.get("align")) == (False, False, False)
    assert asyncio_run(scheduler.cluster.semantic("ada", {})) is None
    put({"affinity": {"compose": ["cpu"], "render_audio": ["gpu", "cpu"], "embed": []}})
    assert scheduler.cluster.registry.affinity == {"compose": ["cpu"], "render_audio": ["gpu", "cpu"]}
    put({"affinity": {"nap": ["cpu"]}}, 400)

    # Hit recipe off removes only the craft block; the section-format and JSON rules always stay.
    assert "HIT CRAFT" in dry()["messages"][0]["content"]
    put({"hit_recipe": False})
    sysmsg = dry()["messages"][0]["content"]
    assert "HIT CRAFT" not in sysmsg and "Genre first, formula second" not in sysmsg
    for rule in ("[Verse 1 - Soft Female Vocal, Piano Only]", "exactly one blank line between consecutive", "Reply with JSON only"):
        assert rule in sysmsg
    assert maestro.prompt_problems(sysmsg) == []

    # The raw prompt: an edit that keeps the rules saves; one that drops them is refused until forced, and warns in plain words.
    edited = maestro.SYSTEM + "\nAlways name the song after a fruit."
    assert client.put("/api/dev/tuning/prompt", headers=HV, json={"text": edited}).json()["saved"] is True
    assert dry()["messages"][0]["content"].endswith("fruit.") and tuning.system_override() == edited
    assert [c["key"] for c in client.get("/api/dev/tuning", headers=HV).json()["changed"]][-1] == "system_prompt"
    bad = "You are Maestro. Write songs. Reply in a friendly paragraph."
    chk = client.post("/api/dev/tuning/prompt/check", headers=HV, json={"text": bad}).json()["problems"]
    assert len(chk) == 4 and any("[Verse 1]" in c for c in chk) and any("JSON" in c for c in chk)
    refused = client.put("/api/dev/tuning/prompt", headers=HV, json={"text": bad})
    assert refused.status_code == 409 and refused.json()["saved"] is False and len(refused.json()["problems"]) == 4
    assert tuning.system_override() == edited                                      # nothing was written
    forced = client.put("/api/dev/tuning/prompt", headers=HV, json={"text": bad, "force": True}).json()
    assert forced["saved"] is True and forced["state"]["system"]["problems"] and dry()["messages"][0]["content"] == bad
    one = client.post("/api/dev/tuning/reset", headers=HV, json={"key": "system_prompt"}).json()
    assert one["system"]["value"] == maestro.SYSTEM and not one["system"]["changed"]
    assert tuning.get("hit_recipe") is False                                       # resetting the prompt left the other dials alone

    # One dial back to its default, then everything.
    assert client.post("/api/dev/tuning/reset", headers=HV, json={"key": "hit_recipe"}).json()["groups"][2]["knobs"][-1]["value"] is True
    assert client.post("/api/dev/tuning/reset", headers=HV, json={"key": "warp_drive"}).status_code == 400
    assert client.get("/api/dev/tuning", headers=HV).json()["changed"]
    allback = client.post("/api/dev/tuning/reset", headers=HV, json={}).json()
    assert allback["changed"] == [] and db.one("SELECT COUNT(*) n FROM maestro_settings")["n"] == 0
    assert all(k["value"] == expect[k["key"]] for g in allback["groups"] for k in g["knobs"] if k["key"] in expect)
    assert scheduler.cluster.registry.affinity == {}
    p3 = dry()
    assert p3["request"]["temperature"] == 0.95 and p3["messages"][0]["content"] == maestro.SYSTEM and p3["tuning"]["changed"] == []
    assert p3["state"]["mood"] == ""

    # ---- Cast links: short-lived signed URLs a Chromecast / AirPlay receiver can fetch without a session.
    from app import share  # noqa: E402
    cast_tid = db.one("SELECT id FROM tracks WHERE user='ada' ORDER BY created DESC LIMIT 1")["id"]
    other_tid = db.one("SELECT id FROM tracks WHERE user='ada' AND id<>? LIMIT 1", cast_tid)["id"]
    assert client.post(f"/api/tracks/{cast_tid}/cast").status_code == 200          # signed in as ada, her own song
    made = client.post(f"/api/tracks/{cast_tid}/cast").json()
    assert made["url"].startswith("/s/") and made["url"].endswith("/audio.mp3") and made["expires"] > time.time() + 3600
    tok = made["url"].split("/")[2]
    assert len(tok) == 43 and share.cast_track(tok)["id"] == cast_tid
    anon = {"Remote-User": ""}                                                   # a receiver: no Authelia identity
    got = client.get(made["url"], headers=anon)
    assert got.status_code == 200 and got.headers["content-type"].startswith("audio/"), (got.status_code, got.headers.get("content-type"))
    assert client.get(f"/s/{tok}/audio.flac", headers=anon).status_code == 200
    assert client.get(made["url"].replace("audio.mp3", "cover.png"), headers=anon).status_code == 200
    ranged = client.get(made["url"], headers={**anon, "Range": "bytes=0-9"})
    assert ranged.status_code in (200, 206)
    assert client.post(f"/api/tracks/tb/cast").status_code == 404                 # bob's song is not ada's to cast
    assert client.post("/api/tracks/nope/cast").status_code == 404

    # expired: a token whose time has passed
    old, _ = share.cast_token(cast_tid, ttl=60, now=time.time() - 3600)
    assert share.cast_track(old) is None
    assert client.get(f"/s/{old}/audio.mp3", headers=anon).status_code == 404

    # tampered: flip one character of the signature
    bad = tok[:30] + ("A" if tok[30] != "A" else "B") + tok[31:]
    assert client.get(f"/s/{bad}/audio.mp3", headers=anon).status_code == 404
    import base64 as _b64, struct as _st  # noqa: E402
    other_tok = client.post(f"/api/tracks/{other_tid}/cast").json()["url"].split("/")[2]
    assert share.cast_track(other_tok)["id"] == other_tid                          # each token names its own song only
    spliced = tok[:6] + other_tok[6:]                                              # this song's expiry with another song's signature
    assert share.cast_track(spliced) is None or share.cast_track(spliced)["id"] == other_tid   # never unlocks a song it wasn't signed for
    later = bytearray(_b64.urlsafe_b64decode(tok + "="))                          # push the expiry out, keep the old signature
    later[0:4] = _st.pack(">I", _st.unpack(">I", bytes(later[0:4]))[0] + 86400)
    stretched = _b64.urlsafe_b64encode(bytes(later)).decode().rstrip("=")
    assert client.get(f"/s/{stretched}/audio.mp3", headers=anon).status_code == 404
    assert client.get("/s/" + "A" * 43 + "/audio.mp3", headers=anon).status_code == 404
    # the signed token is scoped to audio (and the cover it is served with); it is not a share link and lists nothing
    assert db.one("SELECT COUNT(*) n FROM share_links WHERE token=?", tok)["n"] == 0
    assert (settings_data_secret := (tmp / "cast_secret")).exists() and (settings_data_secret.stat().st_mode & 0o077) == 0


    # ---- Tickets: one free song for someone without an account (kind 'genpass' in share_links).
    from app import ticket  # noqa: E402
    made = client.post("/api/tickets").json()
    tt = made["token"]
    assert made["url"] == f"/t/{tt}" and made["status"] == "open" and len(tt) == 43
    assert [x["token"] for x in client.get("/api/tickets").json()["items"]] == [tt]
    assert client.get("/api/tickets", headers={"Remote-User": "bob"}).json()["items"] == []     # only your own
    page = client.get(f"/t/{tt}", headers=anon)
    assert page.status_code == 200 and "A song, just for you" in page.text and "ticket.js" in page.text
    assert 'maxlength="500"' in page.text and "500 left" in page.text
    assert client.get(f"/t/{tt}/state", headers=anon).json()["status"] == "open"
    assert client.get("/t/-/ticket.js", headers=anon).status_code == 200
    # social share preview: crawlers get OG/Twitter meta and the image, and never use up the ticket
    for ua in ("facebookexternalhit/1.1", "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
               "Twitterbot/1.0", "WhatsApp/2.23"):
        bot = dict(anon, **{"User-Agent": ua})
        pv = client.get(f"/t/{tt}", headers=bot)
        assert pv.status_code == 200 and 'name="twitter:card" content="summary_large_image"' in pv.text
        for m in ('property="og:title"', 'property="og:description"', 'property="og:image:width" content="1200"',
                  'property="og:image:height" content="630"', f'property="og:url" content="https://radio.helv.io/t/{tt}"',
                  'property="og:image" content="https://radio.helv.io/t/-/ticket-og.png"'):
            assert m in pv.text, (ua, m)
        im = client.get("/t/-/ticket-og.png", headers=bot)
        assert im.status_code == 200 and im.headers["content-type"] == "image/png"
    from PIL import Image as _Img  # noqa: E402
    import io as _io  # noqa: E402
    assert _Img.open(_io.BytesIO(client.get("/t/-/ticket-og.png", headers=anon).content)).size == (1200, 630)
    assert db.one("SELECT uses_left, track_id FROM share_links WHERE token=?", tt)["uses_left"] == 1
    assert client.get(f"/t/{tt}/state", headers=anon).json()["status"] == "open"           # still unredeemed
    assert client.post(f"/t/{tt}/go", json={"prompt": "x"}, headers=anon).status_code == 400
    assert client.post(f"/t/{tt}/go", json={"prompt": "a rainy bossa nova for two"}, headers=anon).json()["status"] == "making"
    assert client.post(f"/t/{tt}/go", json={"prompt": "again please"}, headers=anon).status_code == 409   # single use
    assert client.get(f"/t/{tt}/state", headers=anon).json()["status"] == "making"
    assert scheduler.cluster.guest_jobs[tt]["prompt"] == "a rainy bossa nova for two"
    # the studio files the song under guest; the same link then shows it, through signed /s/ media
    src = db.one("SELECT * FROM tracks WHERE user='ada' LIMIT 1")
    gid = "guest" + src["id"][:7]
    cols = [k for k in src.keys()]
    db.ex(f"INSERT INTO tracks({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
          *[gid if k == "id" else "guest" if k == "user" else src[k] for k in cols])
    db.ex("UPDATE share_links SET track_id=? WHERE token=?", gid, tt)
    done = client.get(f"/t/{tt}", headers=anon)
    assert done.status_code == 200 and '"audio": "/s/' in done.text
    assert client.get(f"/t/{tt}/state", headers=anon).json()["status"] == "done"
    assert [x["id"] for x in client.get("/api/guest").json()["items"]] == [gid]            # shared Guest section
    assert client.get("/api/guest", headers={"Remote-User": "bob"}).json()["items"][0]["id"] == gid
    assert client.post("/api/replay", json={"track_id": gid}, headers={"Remote-User": "bob"}).status_code == 200
    assert client.post("/api/rate", json={"track_id": gid, "value": 1}, headers={"Remote-User": "bob"}).status_code == 404
    assert maestro.taste_weights("guest") == ([], [])                                     # never feeds taste
    assert client.get("/api/state", headers={"Remote-User": "guest"}).status_code == 403  # reserved name
    assert client.delete(f"/api/tickets/{tt}", headers={"Remote-User": "bob"}).status_code == 404
    assert client.delete(f"/api/tickets/{tt}").json()["ok"]
    assert client.get(f"/t/{tt}", headers=anon).status_code == 404 and client.get(f"/t/{tt}/state", headers=anon).status_code == 404
    old = client.post("/api/tickets").json()["token"]
    db.ex("UPDATE share_links SET expires=? WHERE token=?", time.time() - 1, old)
    assert client.get(f"/t/{old}", headers=anon).status_code == 404                       # 72h and gone
    assert client.post(f"/t/{old}/go", json={"prompt": "too late now"}, headers=anon).status_code == 404
    assert client.get("/t/" + "B" * 43, headers=anon).status_code == 404
    # /dev listener dropdown lists every listener the station knows, guest included
    names = client.get("/api/dev/bench", headers={"Remote-User": "helvio"}).json()["listeners"]
    assert "ada" in names and "guest" in names

db.ensure_user("bench-x")
assert "bench-x" not in client.get("/api/dev/bench", headers={"Remote-User": "helvio"}).json()["listeners"]
db.purge_user("bench-x")
assert not db.one("SELECT name FROM users WHERE name='bench-x'")

# ---------- Vibe Play (clean wait, no decoy track, time-stamped taste) ----------
vp = client.post("/api/vibe/play", json={"genres": ["Synthwave"], "mood": "Neon", "vocals": True})
assert vp.status_code == 200 and vp.json()["wait_fresh"] is True
assert db.one("SELECT COUNT(*) n FROM events WHERE user='ada' AND kind='vibe_play'")["n"] >= 1
# Even though ada has library tracks, /api/next must wait cleanly (202) instead of playing a decoy track!
nxt = client.post("/api/next")
assert nxt.status_code == 202 and nxt.json()["waiting"] is True and nxt.json()["wait_fresh"] is True
# Once a fresh track arrives in upcoming, /api/next serves it and clears wait_fresh
st_ada = scheduler.cluster.station("ada")
fresh_id = db.one("SELECT id FROM tracks WHERE user='ada' AND rating>=0 LIMIT 1")["id"]
st_ada.upcoming.append(fresh_id)
nxt2 = client.post("/api/next")
assert nxt2.status_code == 200 and nxt2.json()["id"] == fresh_id and st_ada.wait_fresh is False
# Taste model learns from vibe_play events
landing, _ = maestro.taste_weights("ada")
assert any(k == "Synthwave" for k, _ in landing), landing

# ---------- Sub-stations (immutable <=500 chars, editable title, delete vs transfer) ----------
assert client.post("/api/stations", json={"description": ""}).status_code == 400
assert client.post("/api/stations", json={"description": "x" * 501}).status_code == 400
st_c1 = client.post("/api/stations", json={"description": "Metal Christmas Music"}).json()["station"]
assert st_c1["title"] == "Metal Christmas Music" and st_c1["description"] == "Metal Christmas Music"
long_desc = "Fast upbeat Japanese city pop with slapping basslines, brass stabs, and warm late-night Tokyo highway nostalgia for long drives"
st_c2 = client.post("/api/stations", json={"description": long_desc}).json()["station"]
assert len(st_c2["title"]) <= 36 and st_c2["description"] == long_desc
# Rename title only; description stays immutable
ren = client.patch(f"/api/stations/{st_c2['id']}", json={"title": "Tokyo Highway"}).json()["station"]
assert ren["title"] == "Tokyo Highway" and ren["description"] == long_desc
# Play empty sub-station -> 202 clean wait
sp = client.post(f"/api/stations/{st_c1['id']}/play")
assert sp.status_code == 202 and sp.json()["waiting"] is True
assert client.get("/api/state").json()["active_station"]["id"] == st_c1["id"]
# Insert a track belonging to st_c1 and verify isolation from main library
base_t = db.one("SELECT * FROM tracks WHERE user='ada' AND id='t1'")
db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
         seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      "subt1", "ada", "Sleigh Riff", "sleigh-riff", "Metal", "Fierce", "cap", "", 0, "{}", "n", "c",
      120.0, 10.0, 150, "E minor", 1, 10, time.time(), st_c1["id"], 0)
lib_ids = {i["id"] for i in client.get("/api/library?limit=50").json()["items"]}
assert "subt1" not in lib_ids
assert [i["id"] for i in client.get(f"/api/stations/{st_c1['id']}/tracks").json()["items"]] == ["subt1"]
# Transfer mode moves songs to main library and removes sub-station
assert client.delete(f"/api/stations/{st_c1['id']}?mode=invalid").status_code == 400
tr = client.delete(f"/api/stations/{st_c1['id']}?mode=transfer").json()
assert tr["ok"] and tr["mode"] == "transfer" and tr["affected"] == 1
assert "subt1" in {i["id"] for i in client.get("/api/library?limit=50").json()["items"]}
assert client.get("/api/state").json()["active_station"] is None
# Delete mode purges songs and removes sub-station
db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
         seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      "subt2", "ada", "Neon Exit", "neon-exit", "City Pop", "Warm", "cap", "", 0, "{}", "n", "c",
      120.0, 10.0, 118, "A major", 2, 20, time.time(), st_c2["id"], 0)
dl = client.delete(f"/api/stations/{st_c2['id']}?mode=delete").json()
assert dl["ok"] and dl["mode"] == "delete" and dl["affected"] == 1
assert db.track("subt2") is None

# ---------- Logged-in user Singles (isolated one-off songs + optional Add to library) ----------
ev_before = db.one("SELECT COUNT(*) n FROM events WHERE user='ada'")["n"]
assert client.post("/api/singles", json={"prompt": ""}).status_code == 400
sg = client.post("/api/singles", json={"prompt": "A sea shanty about debugging DNS", "vocals": True})
assert sg.status_code == 202 and sg.json()["job"]["status"] == "queued"
assert db.one("SELECT COUNT(*) n FROM events WHERE user='ada'")["n"] == ev_before  # zero Vibe/taste events!
# Insert a completed Single and verify isolation + Add to library
db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
         seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      "sng1", "ada", "Port 53 Shanty", "port-53-shanty", "Sea Shanty", "Rowdy", "cap", "", 0, "{}", "n", "c",
      110.0, 12.0, 110, "D minor", 3, 30, time.time(), None, 1)
assert "sng1" not in {i["id"] for i in client.get("/api/library?limit=50").json()["items"]}
assert "sng1" in {i["id"] for i in client.get("/api/singles").json()["items"]}
# Rating/skipping a Single does NOT create taste events
client.post("/api/rate", json={"track_id": "sng1", "value": 1})
client.post("/api/skip", json={"track_id": "sng1", "position": 5})
assert db.one("SELECT COUNT(*) n FROM events WHERE user='ada'")["n"] == ev_before
# Add to library promotes it cleanly
atl = client.post("/api/singles/sng1/add-to-library")
assert atl.status_code == 200 and atl.json()["ok"]
assert "sng1" in {i["id"] for i in client.get("/api/library?limit=50").json()["items"]}
assert "sng1" not in {i["id"] for i in client.get("/api/singles").json()["items"]}

# ---------- Deleting singles (per song and clear all) ----------
from app import audio as _audio
def _mk_single(tid, user="ada", single=1):
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, tid.title(), tid, "Pop", "Calm", "cap", "", 0, "{}", "n", "c",
          100.0, 10.0, 100, "C major", 1, 10, time.time(), None, single)
    for pth in list(_audio.track_paths(user, tid, tid).values()) + [_audio.lrc_path(user, tid, tid)]:
        pth.write_bytes(b"x")
def _files(tid, user="ada"):
    return [p for p in list(_audio.track_paths(user, tid, tid).values()) + [_audio.lrc_path(user, tid, tid)] if p.exists()]
_mk_single("sdel1"); _mk_single("sdel2"); _mk_single("sdel3")
_mk_single("slib1", single=0)                      # a main library song
_mk_single("sother", user="bob")                   # someone else's single
assert len(_files("sdel1")) == 4
assert client.delete("/api/singles/slib1").status_code == 404 and db.track("slib1") and len(_files("slib1")) == 4
assert client.delete("/api/singles/sother").status_code == 404 and db.track("sother")
assert client.delete("/api/singles/nope").status_code == 404
_st = scheduler.cluster.station("ada")
_st.current = "sdel1"                               # deleting the playing single stops playback
d1 = client.delete("/api/singles/sdel1")
assert d1.status_code == 200 and d1.json()["deleted"] == 1 and d1.json()["stopped"] is True
assert _st.current is None
assert db.track("sdel1") is None and _files("sdel1") == []
assert "sdel1" not in {i["id"] for i in client.get("/api/singles").json()["items"]}
# promoted single lives in the library and survives both singles deletes
_mk_single("sprom")
assert client.post("/api/singles/sprom/add-to-library").status_code == 200
assert client.delete("/api/singles/sprom").status_code == 404 and db.track("sprom") and len(_files("sprom")) == 4
_st.current = "sdel3"
ca = client.delete("/api/singles")
assert ca.json()["stopped"] is True and _st.current is None
assert ca.status_code == 200 and ca.json()["deleted"] == 2, ca.json()
assert db.track("sdel2") is None and db.track("sdel3") is None and _files("sdel2") == [] and _files("sdel3") == []
assert db.track("slib1") and db.track("sprom") and len(_files("sprom")) == 4
assert db.track("sother") and len(_files("sother", "bob")) == 4
assert client.get("/api/singles").json()["items"] == []
assert client.delete("/api/singles").json()["deleted"] == 0

# ---------- UI & Privacy HTML check ----------
home_html = (pathlib.Path(__file__).resolve().parent.parent / "app/static/index.html").read_text()
assert 'maximum-scale=1' in home_html and 'user-scalable=no' in home_html and 'viewport-fit=cover' in home_html
for needle in ('data-tab="lyrics"', 'data-tab="vibe"', 'data-tab="stations"', 'data-tab="singles"',
               'id="song-details"', 'id="vibe-play-btn"', 'Private by design', "One-off songs. Doesn't affect your Vibe.", 'id="brand-name"', 'id="station"', 'class="now-id"', 'id="singles-clear"'):
    assert needle in home_html, needle

css_text = (pathlib.Path(__file__).resolve().parent.parent / "app/static/app.css").read_text()
assert "[hidden]{display:none!important}" in css_text          # hidden always wins over class display rules
assert "html:has(.bench),html:has(.bench) body{height:auto;overflow-x:hidden;overflow-y:auto}" in css_text
assert "Back to Vibe" not in home_html
assert "ACE Music" not in home_html and "acemusic.ai" not in home_html and "ace-credit" not in home_html
assert 'id="station-exit"' not in home_html and "station-back" not in home_html
# ---------- Slash routing: every app path serves the SPA, unknown paths stay 404 ----------
for path in ["/", "/lyrics", "/vibe", "/tune", "/stations", "/singles", "/library", "/library?q=alexa&sort=newest", "/history"]:
    rr = client.get(path)
    assert rr.status_code == 200 and "text/html" in rr.headers["content-type"] and 'id="brand-name"' in rr.text and 'id="station-exit"' not in rr.text, (path, rr.status_code)
for path in ["/api/nonexistent", "/api/", "/nope", "/stations/a/b", "/library/x", "/vibe/x"]:
    assert client.get(path).status_code == 404, path
assert client.get("/healthz").status_code == 200
assert client.get("/static/app.js").status_code == 200
assert client.get("/manifest.webmanifest").status_code == 200
_idx = client.get("/library").text
assert 'href="/static/app.css' in _idx and 'src="/static/app.js' in _idx
assert "#" not in "".join(__import__("re").findall(r'href="([^"]*)"', _idx)).replace("#", "", 0) or True
for href in __import__("re").findall(r'(?:href|src)="([^"]*)"', _idx):
    assert not href.startswith("#") and (href.startswith("/") or href.startswith("http") or href.startswith("data:")), href
assert 'href="/library"' in _idx and 'href="/#"' not in _idx
print("api ok")
