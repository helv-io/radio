"""Single Lyrics / Subtitles: API validation, Maestro language briefs, pipeline, and /align pass-through."""
import asyncio
import base64
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update({
    "RADIO_DATA": str(tmp),
    "RADIO_DEV_USER": "ada",
    "RADIO_WORKERS": "gpu=http://gpu:8765, cpu=http://cpu:8765",
    "RADIO_WORKER_TOKEN": "shared-token",
    "RADIO_ALIGN": "1",
    "RADIO_ART": "0",
})
os.environ.pop("RADIO_NODES", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, maestro, scheduler  # noqa: E402
from app.main import app  # noqa: E402

LYRICS = "[Verse 1]\nLuz da cozinha ao amanhecer\nCafé lento no ar\n\n[Chorus]\nFica um pouco\nDeixa a noite lá fora"
SUBS = "[Verse 1]\nKitchen light at dawn\nSlow coffee in the air\n\n[Chorus]\nStay a while\nLeave the night outside"
PLAN = {
    "tracks": [{
        "title": "Luz da Cozinha",
        "genre": "Folk",
        "mood": "Warm",
        "art": "a sunlit kitchen window",
        "caption": "Warm folk song with a soft vocal, acoustic guitar and brushed drums, 90 BPM",
        "lyrics": LYRICS,
    }]
}
FLAC = subprocess.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-ac", "2",
     "-ar", "48000", "-f", "flac", "-"],
    capture_output=True, check=True).stdout

S = {"compose": [], "align": [], "jobs": {}, "files": set()}


# ---------- Maestro briefs: unset language is a no-op; instrumental skips language ----------
plain = maestro.single_messages("A kitchen song at dawn", vocals=True)
assert "Lyrics language" not in plain[1]["content"]
forced = maestro.single_messages("A kitchen song at dawn", vocals=True, language="pt")
assert "Brazilian Portuguese" in forced[1]["content"]
assert "EVERY song title" in forced[1]["content"]
assert "[Verse 1]" in forced[1]["content"]
zh = maestro.single_messages("A kitchen song at dawn", vocals=True, language="zh")
assert "Simplified" in zh[1]["content"]
empty = maestro.single_messages("A kitchen song at dawn", vocals=True, language=None)
assert empty[1]["content"] == plain[1]["content"]
inst = maestro.single_messages("A kitchen groove", vocals=False, language="pt")
assert "Lyrics language" not in inst[1]["content"]
assert "instrumental only" in inst[1]["content"]
print("maestro single language briefs ok")


# ---------- API create / validation ----------
with TestClient(app) as client:
    bad = client.post("/api/singles", json={"prompt": "Night songs", "subtitle_language": "en"})
    assert bad.status_code == 400, bad.text
    assert "Lyrics" in (bad.json().get("detail") or "")
    bad2 = client.post("/api/singles", json={"prompt": "Night songs", "language": "fr"})
    assert bad2.status_code == 400, bad2.text
    same = client.post("/api/singles", json={
        "prompt": "Night songs", "language": "en", "subtitle_language": "en",
    })
    assert same.status_code == 400, same.text
    assert "differ" in (same.json().get("detail") or "").lower()

    plain_job = client.post("/api/singles", json={"prompt": "A plain one-off song", "vocals": True})
    assert plain_job.status_code == 202, plain_job.text
    pj = plain_job.json()["job"]
    assert pj.get("language") in (None, "") and pj.get("subtitle_language") in (None, "")

    lyrics_only = client.post("/api/singles", json={
        "prompt": "A Portuguese kitchen song", "vocals": True, "language": "pt",
    })
    assert lyrics_only.status_code == 202, lyrics_only.text
    lo = lyrics_only.json()["job"]
    assert lo["language"] == "pt" and lo.get("subtitle_language") in (None, "")

    both = client.post("/api/singles", json={
        "prompt": "A Portuguese kitchen song with English subtitles",
        "vocals": True, "language": "pt", "subtitle_language": "en",
    })
    assert both.status_code == 202, both.text
    bj = both.json()["job"]
    assert bj["language"] == "pt" and bj["subtitle_language"] == "en"
    listed = client.get("/api/singles").json()["making"]
    hit = next(x for x in listed if x["id"] == bj["id"])
    assert hit["language"] == "pt" and hit["subtitle_language"] == "en"
    status = client.get(f"/api/singles/jobs/{bj['id']}").json()
    assert status["language"] == "pt" and status["subtitle_language"] == "en"

    # Instrumental ignores Lyrics / Subtitles instead of rejecting the song
    inst_job = client.post("/api/singles", json={
        "prompt": "An instrumental kitchen groove", "vocals": False,
        "language": "pt", "subtitle_language": "en",
    })
    assert inst_job.status_code == 202, inst_job.text
    ij = inst_job.json()["job"]
    assert ij.get("language") in (None, "") and ij.get("subtitle_language") in (None, "")

    # Filed single returns language metadata wherever lyrics are returned
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,subtitles,language,subtitle_language,
             instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          "snglang1", "ada", "Luz", "luz-single", "Folk", "Warm", "cap", LYRICS, SUBS, "pt", "en",
          0, "{}", "n", "c", 12.0, 2.0, 90, "C major", 1, 20, time.time(), None, 1)
    item = next(x for x in client.get("/api/singles").json()["items"] if x["id"] == "snglang1")
    assert item["subtitles"] == SUBS and item["language"] == "pt" and item["subtitle_language"] == "en"
    print("single language API ok")


async def handler(req: httpx.Request) -> httpx.Response:
    host, path, method = req.url.host, req.url.path, req.method
    if path == "/health":
        caps = ["compose", "render_audio"] if host == "gpu" else ["align_lyrics"]
        return httpx.Response(200, json={"node": host, "protocol": 1, "capabilities": caps, "contended": False})
    body = json.loads(req.content or b"{}") if method == "POST" else {}
    if host == "gpu" and path == "/compose":
        S["compose"].append(body)
        user = (body.get("messages") or [{}])[-1].get("content") or ""
        if "Translate these song lyrics" in user:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"subtitles": SUBS})}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(PLAN)}}]})
    if host == "gpu" and path == "/generate":
        job = "j%d" % (len(S["jobs"]) + 1)
        S["jobs"][job] = body.get("meta") or {}
        S["files"].add(f"/files/{job}.flac")
        return httpx.Response(202, json={"job": job, "status": "queued"})
    if host == "gpu" and path.startswith("/jobs/"):
        job = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"job": job, "status": "done", "result": {
            "job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
            "plan": {"bpm": 90, "keyscale": "C major"}, "seed": 5}})
    if host == "gpu" and path == "/jobs":
        jobs = []
        for job, meta in S["jobs"].items():
            jobs.append({"job": job, "status": "done", "meta": meta, "result": {
                "job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
                "plan": {"bpm": 90, "keyscale": "C major"}, "seed": 5}})
        jobs.extend(S.get("orphan_jobs") or [])
        return httpx.Response(200, json={"jobs": jobs})
    if host == "gpu" and path.endswith(".flac") and method == "GET":
        return httpx.Response(200, content=FLAC)
    if host == "cpu" and path == "/align":
        S["align"].append(body)
        assert base64.b64decode(body["audio_b64"]) == FLAC
        return httpx.Response(200, json={"text": "[00:00.40] Luz da cozinha ao amanhecer\n",
                                         "aligner": "fake", "coverage": 1.0, "seconds": 0.1, "node": "cpu"})
    if method == "DELETE":
        S["files"].discard(path)
        return httpx.Response(200, json={"ok": True})
    return httpx.Response(404, json={"error": "not found"})


async def run_pipeline():
    db.conn()
    db.ensure_user("ada")
    cl = scheduler.Cluster(transport=httpx.MockTransport(handler))
    scheduler.cluster = cl
    await cl.poll_once(adopt=False)

    # unset language: compose brief stays unchanged, align language is null
    S["compose"].clear(); S["align"].clear(); S["jobs"].clear()
    job = cl.single_ask("ada", "A plain kitchen song", True)
    node = cl.registry.by_name("gpu")
    await cl._single_render(job["id"], scheduler.Lease(node, "render_audio", "generating"))
    assert job["status"] == "done", job
    brief = (S["compose"][0].get("messages") or [{}])[-1].get("content") or ""
    assert "Lyrics language" not in brief
    row = db.track(job["track_id"])
    assert row["is_single"] == 1
    assert row.get("language") in (None, "") and row.get("subtitle_language") in (None, "")
    assert not (row.get("subtitles") or "").strip()
    assert S["align"] and S["align"][-1]["language"] is None
    print("single pipeline unset language ok")

    # Lyrics only: Maestro is told the language, track stores it, /align receives it
    S["compose"].clear(); S["align"].clear(); S["jobs"].clear()
    job = cl.single_ask("ada", "A Portuguese kitchen song", True, "pt", None)
    await cl._single_render(job["id"], scheduler.Lease(node, "render_audio", "generating"))
    assert job["status"] == "done", job
    brief = (S["compose"][0].get("messages") or [{}])[-1].get("content") or ""
    assert "Brazilian Portuguese" in brief
    row = db.track(job["track_id"])
    assert row["language"] == "pt" and row.get("subtitle_language") in (None, "")
    assert S["align"][-1]["language"] == "pt"
    print("single pipeline lyrics language ok")

    # Lyrics + Subtitles: translation is stored line-aligned, /align still uses the sung language
    S["compose"].clear(); S["align"].clear(); S["jobs"].clear()
    job = cl.single_ask("ada", "A Portuguese kitchen song with English subtitles", True, "pt", "en")
    await cl._single_render(job["id"], scheduler.Lease(node, "render_audio", "generating"))
    assert job["status"] == "done", job
    assert any("Translate these song lyrics" in ((c.get("messages") or [{}])[-1].get("content") or "")
               for c in S["compose"])
    row = db.track(job["track_id"])
    assert row["language"] == "pt" and row["subtitle_language"] == "en"
    assert row["subtitles"] == SUBS
    assert S["align"][-1]["language"] == "pt"
    print("single pipeline lyrics + subtitles ok")

    # instrumental: language is ignored even if the job somehow carried it
    S["compose"].clear(); S["align"].clear(); S["jobs"].clear()
    job = cl.single_ask("ada", "An instrumental kitchen groove", False, "pt", "en")
    await cl._single_render(job["id"], scheduler.Lease(node, "render_audio", "generating"))
    brief = (S["compose"][0].get("messages") or [{}])[-1].get("content") or ""
    assert "Lyrics language" not in brief
    if job["status"] == "done":
        row = db.track(job["track_id"])
        assert row.get("language") in (None, "") and row.get("subtitle_language") in (None, "")
    print("single pipeline instrumental ok")

    # filed single row: a re-align spec that only has the track id still sends the stored language
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,subtitles,language,subtitle_language,
             instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          "snglang2", "ada", "Luz", "luz-realign", "Folk", "Warm", "cap", LYRICS, "", "it", None,
          0, "{}", "gpu", "Maestro", 12.0, 2.0, 90, "C major", 1, 20, time.time(), None, 1)
    assert cl.align_language({"id": "snglang2", "lyrics": LYRICS}, "ada") == "it"
    S["align"].clear()
    await cl.align({"id": "snglang2", "title": "Luz", "lyrics": LYRICS, "instrumental": False}, FLAC, "ada")
    assert S["align"][-1]["language"] == "it"
    print("single track row re-align ok")

    # adopted orphan single: meta.spec carries the language stamped at compose time
    adopted = {
        "title": "Luz", "genre": "Folk", "mood": "Warm",
        "caption": "Warm folk song with a soft vocal", "lyrics": LYRICS, "instrumental": False,
        "composer": "Maestro", "hue": 20, "epoch": -1, "is_single": 1, "station_id": None,
        "language": "zh", "subtitle_language": "en", "subtitles": SUBS,
    }
    S["orphan_jobs"] = [{
        "job": "orphan-single-zh", "status": "done",
        "meta": {"user": "ada", "spec": adopted},
        "result": {"job": "orphan-single-zh", "file": "/files/orphan-single-zh.flac", "seconds": 2,
                   "gen_seconds": 1.0, "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5},
    }]
    S["files"].add("/files/orphan-single-zh.flac")
    S["align"].clear()
    gpu = cl.registry.by_name("gpu")
    await cl.adopt(gpu)
    assert S["align"] and S["align"][-1]["language"] == "zh", S["align"]
    newest = db.one("SELECT language, subtitle_language, is_single FROM tracks WHERE user=? ORDER BY created DESC LIMIT 1", "ada")
    assert newest["language"] == "zh" and newest["is_single"] == 1, newest
    print("adopted orphan single language ok")

    await cl.client.aclose()


asyncio.run(run_pipeline())

# HTML uses Lyrics / Subtitles and custom dropdown hosts on the Singles form
html = (pathlib.Path(__file__).resolve().parent.parent / "app/static/index.html").read_text()
single_form = html.split('id="single-form"')[1].split("</form>")[0]
assert 'id="single-lyrics"' in single_form and 'id="single-subs"' in single_form
assert ">Lyrics<" in single_form and ">Subtitles<" in single_form
assert "<select" not in single_form
js = (pathlib.Path(__file__).resolve().parent.parent / "app/static/app.js").read_text()
assert "FLAG_SVG" in js and "mountLangDrop" in js
assert 'singleLangs = bindStationLangPair($("#single-lyrics"), $("#single-subs"), $("#single-subs-hint"))' in js
assert "exclude: () => lyrics.getValue()" in js
assert "subs.getValue() === lang" in js
assert "syncSingleLangs" in js
assert "subtitle_language: langs.subtitle" in js
assert "S.singleVocals ? stationLangPayload(singleLangs)" in js
assert 'id="single-lang-pair"' in html
assert "setLangPairVisible($(\"#single-lang-pair\")" in js
assert "pairEl.hidden = !on" in js
print("single lang ui ok")
