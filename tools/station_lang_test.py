"""Station Lyrics / Subtitles: API validation, Maestro language briefs, line-aligned subtitles."""
import asyncio
import json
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

from app import db, maestro, scheduler  # noqa: E402
from app.main import app  # noqa: E402

LYRICS = "[Verse 1]\nKitchen light at dawn\nSlow coffee on\n\n[Chorus]\nStay a while\nLeave the night behind"
SUBS = "[Verse 1]\nLuz da cozinha ao amanhecer\nCafé lento no ar\n\n[Chorus]\nFica um pouco\nDeixa a noite lá fora"

# ---------- language helpers ----------
assert db.norm_lang(None) is None and db.norm_lang("") is None and db.norm_lang("EN") == "en"
try:
    db.norm_lang("fr")
    raise SystemExit("unknown language should fail")
except ValueError:
    pass
assert db.station_langs(None, None) == (None, None)
assert db.station_langs("pt", "en") == ("pt", "en")
try:
    db.station_langs(None, "en")
    raise SystemExit("subtitle without language should fail")
except ValueError:
    pass
try:
    db.station_langs("en", "en")
    raise SystemExit("same Lyrics and Subtitles language should fail")
except ValueError as e:
    assert "differ" in str(e).lower()

# ---------- Maestro briefs: unset language is a no-op ----------
plain = {"title": "Night Kitchen", "description": "Warm late-night songs"}
base = maestro.sub_station_messages(plain, 2)
assert "Lyrics language" not in base[1]["content"]
assert "Brazilian Portuguese" not in base[1]["content"]
forced = maestro.sub_station_messages({**plain, "language": "pt"}, 2)
assert "Brazilian Portuguese" in forced[1]["content"]
assert "EVERY song title" in forced[1]["content"]
assert "[Verse 1]" in forced[1]["content"] and "blank line" in forced[1]["content"]
zh = maestro.sub_station_messages({**plain, "language": "zh"}, 1)
assert "Simplified" in zh[1]["content"]
inst_brief = maestro.sub_station_messages({**plain, "vocals": False, "language": "it", "subtitle": "en"}, 1)
assert "instrumental only" in inst_brief[1]["content"]
assert "Lyrics language" not in inst_brief[1]["content"]
# unset vs explicit empty language: same brief
empty = maestro.sub_station_messages({**plain, "language": None, "subtitle": None}, 2)
assert empty[1]["content"] == base[1]["content"]

# ---------- line-by-line alignment ----------
assert maestro.align_subtitles(LYRICS, SUBS) == SUBS
quirky = "Verse 1:\nLuz da cozinha ao amanhecer\nCafé lento no ar\n\nChorus:\nFica um pouco\nDeixa a noite lá fora"
aligned = maestro.align_subtitles(LYRICS, quirky)
assert aligned.splitlines()[0] == "[Verse 1]"
assert "Luz da cozinha ao amanhecer" in aligned
assert aligned.count("\n") == LYRICS.count("\n")
assert maestro.align_subtitles(LYRICS, "") == ""
assert maestro.align_subtitles(LYRICS, {"subtitles": SUBS}) == SUBS
parsed = maestro.parse_subtitles(json.dumps({"subtitles": SUBS}), LYRICS)
assert parsed == SUBS
# same language copies cleanly
assert maestro.align_subtitles(LYRICS, LYRICS) == LYRICS
print("maestro language + alignment ok")

# ---------- API create / update / validation ----------
with TestClient(app) as client:
    bad = client.post("/api/stations", json={"description": "Night songs", "subtitle": "en"})
    assert bad.status_code == 400, bad.text
    bad2 = client.post("/api/stations", json={"description": "Night songs", "language": "fr"})
    assert bad2.status_code == 400, bad2.text
    same_create = client.post("/api/stations", json={
        "description": "Night songs", "language": "en", "subtitle": "en",
    })
    assert same_create.status_code == 400, same_create.text
    assert "differ" in (same_create.json().get("detail") or "").lower()
    plain_st = client.post("/api/stations", json={"description": "Plain station"}).json()["station"]
    assert plain_st.get("language") in (None, "") and plain_st.get("subtitle") in (None, "")
    st = client.post("/api/stations", json={
        "description": "Kitchen songs for two languages",
        "title": "Kitchen",
        "language": "pt",
        "subtitle": "en",
    }).json()["station"]
    assert st["language"] == "pt" and st["subtitle"] == "en"
    listed = client.get("/api/stations").json()["items"]
    hit = next(x for x in listed if x["id"] == st["id"])
    assert hit["language"] == "pt" and hit["subtitle"] == "en"
    detail = client.get(f"/api/stations/{st['id']}").json()["station"]
    assert detail["language"] == "pt" and detail["subtitle"] == "en"
    state = client.get("/api/state").json()
    assert any(x["id"] == st["id"] and x["language"] == "pt" for x in state["sub_stations"])

    # subtitle without language on edit is rejected
    rej = client.patch(f"/api/stations/{plain_st['id']}", json={"subtitle": "es"})
    assert rej.status_code == 400, rej.text
    # clearing language also clears subtitle
    cleared = client.patch(f"/api/stations/{st['id']}", json={"language": None}).json()["station"]
    assert cleared["language"] in (None, "") and cleared["subtitle"] in (None, "")
    saved = client.patch(f"/api/stations/{st['id']}", json={"language": "it", "subtitle": "en", "title": "Cucina"}).json()["station"]
    assert saved["title"] == "Cucina" and saved["language"] == "it" and saved["subtitle"] == "en"
    same_update = client.patch(f"/api/stations/{st['id']}", json={"language": "en", "subtitle": "en"})
    assert same_update.status_code == 400, same_update.text
    assert "differ" in (same_update.json().get("detail") or "").lower()
    # changing Lyrics to the current Subtitles language is also rejected
    collide = client.patch(f"/api/stations/{st['id']}", json={"language": "en"})
    assert collide.status_code == 400, collide.text
    still = client.get(f"/api/stations/{st['id']}").json()["station"]
    assert still["language"] == "it" and still["subtitle"] == "en"
    # rename-only PATCH still works
    renamed = client.patch(f"/api/stations/{plain_st['id']}", json={"title": "Still Plain"}).json()["station"]
    assert renamed["title"] == "Still Plain" and renamed.get("language") in (None, "")
    # Instrumental stations ignore Lyrics / Subtitles instead of storing them
    inst = client.post("/api/stations", json={
        "description": "Late night synthwave instrumentals",
        "title": "Night Drive",
        "vocals": False,
        "language": "it",
        "subtitle": "en",
    }).json()["station"]
    assert inst["vocals"] is False
    assert inst.get("language") in (None, "") and inst.get("subtitle") in (None, "")
    flipped = client.patch(f"/api/stations/{st['id']}", json={
        "vocals": False, "language": "pt", "subtitle": "en",
    }).json()["station"]
    assert flipped["vocals"] is False
    assert flipped.get("language") in (None, "") and flipped.get("subtitle") in (None, "")
    restored = client.patch(f"/api/stations/{st['id']}", json={
        "vocals": True, "language": "it", "subtitle": "en",
    }).json()["station"]
    assert restored["vocals"] is True and restored["language"] == "it" and restored["subtitle"] == "en"

    # track record returns subtitles wherever lyrics are returned
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,subtitles,language,subtitle_language,
             instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          "langtrk1", "ada", "Luz", "luz", "Folk", "Warm", "cap", LYRICS, SUBS, "pt", "en",
          0, "{}", "n", "c", 12.0, 2.0, 90, "C major", 1, 20, time.time(), st["id"], 0)
    item = client.get(f"/api/stations/{st['id']}/tracks").json()["items"][0]
    assert item["subtitles"] == SUBS and item["language"] == "pt" and item["subtitle_language"] == "en"
    pub = client.get(f"/stations/{st['id']}/data").json()
    assert pub["tracks"][0]["subtitles"] == SUBS
    print("station language API ok")

# ---------- scheduler stamps language and persists aligned subtitles ----------
class FakeComp:
    name = "gpu"
    label = "gpu"


async def fake_ask(messages, n):
    user = messages[-1]["content"]
    if "Translate these song lyrics" in user:
        return json.dumps({"subtitles": SUBS})
    raise AssertionError("unexpected compose call")


async def run_attach():
    cl = scheduler.Cluster()
    cl.ask_maestro = fake_ask  # type: ignore[method-assign]
    specs = [{"title": "Luz", "lyrics": LYRICS, "instrumental": False}]
    out = await cl.attach_station_language(specs, {"language": "pt", "subtitle": "en"}, FakeComp())
    assert out[0]["language"] == "pt" and out[0]["subtitle_language"] == "en"
    assert out[0]["subtitles"] == SUBS
    same = await cl.attach_station_language(
        [{"title": "Same", "lyrics": LYRICS, "instrumental": False}],
        {"language": "en", "subtitle": "en"}, FakeComp())
    assert same[0]["subtitles"] == LYRICS
    none = await cl.attach_station_language(
        [{"title": "Plain", "lyrics": LYRICS, "instrumental": False}],
        {"language": None, "subtitle": None}, FakeComp())
    assert "subtitles" not in none[0] or not none[0].get("subtitles")
    skipped = await cl.attach_station_language(
        [{"title": "Night Drive", "lyrics": LYRICS, "instrumental": True}],
        {"language": "it", "subtitle": "en", "vocals": False}, FakeComp())
    assert skipped[0].get("language") in (None, "") and skipped[0].get("subtitle_language") in (None, "")
    assert not skipped[0].get("subtitles")
    # worker payload stays caption + lyrics; no invented language field
    body = cl.render_body("ada", {"caption": "Warm folk song with a soft vocal, 90 BPM", "lyrics": LYRICS}, 7)
    assert "language" not in body and "vocal_language" not in body
    print("scheduler language attach ok")

asyncio.run(run_attach())

# HTML uses Lyrics / Subtitles and custom dropdown hosts, not a native select
html = (pathlib.Path(__file__).resolve().parent.parent / "app/static/index.html").read_text()
assert 'id="station-lyrics"' in html and 'id="station-subs"' in html
assert ">Lyrics<" in html and ">Subtitles<" in html
assert "<select" not in html.split('id="station-form"')[1].split("</form>")[0]
js = (pathlib.Path(__file__).resolve().parent.parent / "app/static/app.js").read_text()
assert "FLAG_SVG" in js and "mountLangDrop" in js
assert "exclude: () => lyrics.getValue()" in js
assert "subs.getValue() === lang" in js
assert 'id="station-lang-pair"' in html and 'id="station-edit-lang-pair"' in html
assert "data-station-vocals" in html and "data-station-edit-vocals" in html
assert "syncStationLangs" in js and "syncStationEditLangs" in js
assert "setLangPairVisible" in js
assert "S.stationVocals ? stationLangPayload(createLangs)" in js
assert "S.stationEditVocals ? stationLangPayload(editLangs)" in js
print("station lang ui ok")
