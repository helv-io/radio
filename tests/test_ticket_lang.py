"""Ticket Lyrics / Subtitles: redemption validation, pipeline, and instrumental ignore."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(_TMP)
os.environ["RADIO_DEV_USER"] = "ada"
os.environ["RADIO_WORKERS"] = "gpu=http://gpu:8765, cpu=http://cpu:8765"
os.environ["RADIO_WORKER_TOKEN"] = "shared-token"
os.environ["RADIO_ALIGN"] = "1"
os.environ["RADIO_ART"] = "0"
os.environ.pop("RADIO_NODES", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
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
ANON = {"Remote-User": ""}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def flac():
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-ac", "2",
         "-ar", "48000", "-f", "flac", "-"],
        capture_output=True, check=True).stdout


def _mint(client: TestClient) -> str:
    made = client.post("/api/tickets")
    assert made.status_code == 200, made.text
    return made.json()["token"]


def test_ticket_page_has_lyrics_and_subtitles_pickers(client):
    token = _mint(client)
    page = client.get(f"/t/{token}", headers=ANON)
    assert page.status_code == 200
    html = page.text
    assert 'id="ticket-lyrics"' in html and 'id="ticket-subs"' in html
    assert ">Lyrics<" in html and ">Subtitles<" in html
    assert "<select" not in html.split('id="ticket-form"')[1].split("</form>")[0]
    assert 'data-ticket-vocals="0"' in html and "Instrumental" in html
    js = (ROOT / "app/static/ticket.js").read_text()
    assert "FLAG_SVG" in js and "mountLangDrop" in js
    assert "subtitle_language: picked.subtitle" in js
    assert "Choose Lyrics before adding Subtitles." in js
    assert "Subtitles language must differ from Lyrics language." in js
    assert 'id="ticket-lang-pair"' in html
    assert "setLangPairVisible" in js
    assert 'maxlength="500"' in html and "500 left" in html
    assert "(500 - t.value.length)" in js


def test_ticket_redeem_optional_languages_omitted(client):
    token = _mint(client)
    go = client.post(f"/t/{token}/go", json={"prompt": "a rainy bossa nova for two"}, headers=ANON)
    assert go.status_code == 200, go.text
    job = scheduler.cluster.guest_jobs[token]
    assert job["prompt"] == "a rainy bossa nova for two"
    assert job.get("language") in (None, "") and job.get("subtitle_language") in (None, "")


def test_ticket_redeem_lyrics_and_subtitles(client):
    token = _mint(client)
    go = client.post(f"/t/{token}/go", json={
        "prompt": "A Portuguese kitchen song with English subtitles",
        "vocals": True, "language": "pt", "subtitle_language": "en",
    }, headers=ANON)
    assert go.status_code == 200, go.text
    job = scheduler.cluster.guest_jobs[token]
    assert job["language"] == "pt" and job["subtitle_language"] == "en"
    assert job.get("vocals") is True


def test_ticket_subtitles_without_lyrics_rejected(client):
    token = _mint(client)
    bad = client.post(f"/t/{token}/go", json={
        "prompt": "Night songs please", "subtitle_language": "en",
    }, headers=ANON)
    assert bad.status_code == 400, bad.text
    assert "Lyrics" in (bad.json().get("detail") or "")
    assert client.get(f"/t/{token}/state", headers=ANON).json()["status"] == "open"
    assert db.one("SELECT uses_left FROM share_links WHERE token=?", token)["uses_left"] == 1


def test_ticket_identical_languages_rejected(client):
    token = _mint(client)
    same = client.post(f"/t/{token}/go", json={
        "prompt": "Night songs please", "language": "en", "subtitle_language": "en",
    }, headers=ANON)
    assert same.status_code == 400, same.text
    assert "differ" in (same.json().get("detail") or "").lower()
    assert client.get(f"/t/{token}/state", headers=ANON).json()["status"] == "open"


def test_ticket_unknown_language_rejected(client):
    token = _mint(client)
    bad = client.post(f"/t/{token}/go", json={"prompt": "Night songs please", "language": "fr"}, headers=ANON)
    assert bad.status_code == 400, bad.text
    assert client.get(f"/t/{token}/state", headers=ANON).json()["status"] == "open"


def test_ticket_instrumental_ignores_languages(client):
    token = _mint(client)
    go = client.post(f"/t/{token}/go", json={
        "prompt": "An instrumental kitchen groove",
        "vocals": False, "language": "pt", "subtitle_language": "en",
    }, headers=ANON)
    assert go.status_code == 200, go.text
    job = scheduler.cluster.guest_jobs[token]
    assert job.get("vocals") is False
    assert job.get("language") in (None, "") and job.get("subtitle_language") in (None, "")


def test_ticket_instrumental_ignores_invalid_language_pair(client):
    token = _mint(client)
    go = client.post(f"/t/{token}/go", json={
        "prompt": "An instrumental kitchen groove",
        "vocals": False, "language": "en", "subtitle_language": "en",
    }, headers=ANON)
    assert go.status_code == 200, go.text
    job = scheduler.cluster.guest_jobs[token]
    assert job.get("language") in (None, "") and job.get("subtitle_language") in (None, "")


def test_maestro_ticket_language_brief():
    db.ensure_user("guest", "Guest")
    s = db.user_settings("guest")
    plain = maestro.messages("guest", s, 1, steer="A kitchen song at dawn")
    assert "Lyrics language" not in plain[1]["content"]
    forced = maestro.messages("guest", s, 1, steer="A kitchen song at dawn", language="pt")
    assert "Brazilian Portuguese" in forced[1]["content"]
    inst = dict(s, vocals=False)
    hidden = maestro.messages("guest", inst, 1, steer="A kitchen groove", language="pt")
    assert "Lyrics language" not in hidden[1]["content"]


def _handler(store, flac_bytes):
    async def handler(req: httpx.Request) -> httpx.Response:
        host, path, method = req.url.host, req.url.path, req.method
        if path == "/health":
            caps = ["compose", "render_audio"] if host == "gpu" else ["align_lyrics"]
            return httpx.Response(200, json={"node": host, "protocol": 1, "capabilities": caps, "contended": False})
        body = json.loads(req.content or b"{}") if method == "POST" else {}
        if host == "gpu" and path == "/compose":
            store["compose"].append(body)
            user = (body.get("messages") or [{}])[-1].get("content") or ""
            if "Translate these song lyrics" in user:
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"subtitles": SUBS})}}]})
            plan = PLAN
            if "instrumental only" in user.lower() or "INSTRUMENTAL only" in user:
                plan = {"tracks": [{
                    "title": "Kitchen Groove", "genre": "Folk", "mood": "Warm",
                    "art": "a sunlit kitchen", "caption": "Warm folk groove, instrumental, no vocals, 90 BPM",
                    "lyrics": "",
                }]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(plan)}}]})
        if host == "gpu" and path == "/generate":
            job = "j%d" % (len(store["jobs"]) + 1)
            store["jobs"][job] = body.get("meta") or {}
            store["files"].add(f"/files/{job}.flac")
            return httpx.Response(202, json={"job": job, "status": "queued"})
        if host == "gpu" and path.startswith("/jobs/"):
            job = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"job": job, "status": "done", "result": {
                "job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
                "plan": {"bpm": 90, "keyscale": "C major"}, "seed": 5}})
        if host == "gpu" and path == "/jobs":
            jobs = []
            for job, meta in store["jobs"].items():
                jobs.append({"job": job, "status": "done", "meta": meta, "result": {
                    "job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
                    "plan": {"bpm": 90, "keyscale": "C major"}, "seed": 5}})
            return httpx.Response(200, json={"jobs": jobs})
        if host == "gpu" and path.endswith(".flac") and method == "GET":
            return httpx.Response(200, content=flac_bytes)
        if host == "cpu" and path == "/align":
            store["align"].append(body)
            assert base64.b64decode(body["audio_b64"]) == flac_bytes
            return httpx.Response(200, json={"text": "[00:00.40] Luz da cozinha ao amanhecer\n",
                                             "aligner": "fake", "coverage": 1.0, "seconds": 0.1, "node": "cpu"})
        if method == "DELETE":
            store["files"].discard(path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "not found"})
    return handler


async def _run_guest(token, prompt, vocals, language, subtitle, store, flac_bytes):
    db.conn()
    db.ensure_user("ada")
    db.ensure_user("guest", "Guest")
    now = time.time()
    db.ex("""INSERT OR REPLACE INTO share_links(token, kind, track_id, created_by, created, expires, uses_left)
             VALUES(?,?,NULL,?,?,?,0)""", token, "genpass", "ada", now, now + 3600)
    prev = scheduler.cluster
    cl = scheduler.Cluster(transport=httpx.MockTransport(_handler(store, flac_bytes)))
    scheduler.cluster = cl
    await cl.poll_once(adopt=False)
    cl.guest_ask(token, prompt, vocals, language, subtitle)
    node = cl.registry.by_name("gpu")
    await cl._guest_render(token, scheduler.Lease(node, "render_audio", "generating"))
    job = cl.guest_jobs[token]
    await cl.client.aclose()
    scheduler.cluster = prev
    return job


def test_ticket_pipeline_lyrics_and_subtitles(flac):
    store = {"compose": [], "align": [], "jobs": {}, "files": set()}
    token = "T" * 43
    job = asyncio.run(_run_guest(
        token, "A Portuguese kitchen song with English subtitles", True, "pt", "en", store, flac))
    assert job["status"] == "done", job
    brief = (store["compose"][0].get("messages") or [{}])[-1].get("content") or ""
    assert "Brazilian Portuguese" in brief
    assert any("Translate these song lyrics" in ((c.get("messages") or [{}])[-1].get("content") or "")
               for c in store["compose"])
    row = db.track(job["track_id"])
    assert row["user"] == "guest"
    assert row["language"] == "pt" and row["subtitle_language"] == "en"
    assert row["subtitles"] == SUBS
    assert store["align"] and store["align"][-1]["language"] == "pt"


def test_ticket_pipeline_instrumental_ignores_languages(flac):
    store = {"compose": [], "align": [], "jobs": {}, "files": set()}
    token = "I" * 43
    job = asyncio.run(_run_guest(
        token, "An instrumental kitchen groove", False, "pt", "en", store, flac))
    brief = (store["compose"][0].get("messages") or [{}])[-1].get("content") or ""
    assert "Lyrics language" not in brief
    if job["status"] == "done":
        row = db.track(job["track_id"])
        assert row.get("language") in (None, "") and row.get("subtitle_language") in (None, "")
        assert not (row.get("subtitles") or "").strip()
