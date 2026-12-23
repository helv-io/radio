"""POST /align carries the track/station lyrics language so non-English songs get accurate LRC timestamps."""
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
    "RADIO_WORKERS": "gpu=http://gpu:8765, cpu=http://cpu:8765",
    "RADIO_WORKER_TOKEN": "shared-token",
    "RADIO_ALIGN": "1",
    "RADIO_ART": "0",
})
os.environ.pop("RADIO_NODES", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app import db, scheduler  # noqa: E402

LYRICS = "[Verse 1]\nLuz da cozinha ao amanhecer\nCafé lento no ar"
FLAC = subprocess.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-ac", "2",
     "-ar", "48000", "-f", "flac", "-"],
    capture_output=True, check=True).stdout

S = {"align": [], "jobs": []}


async def handler(req: httpx.Request) -> httpx.Response:
    host, path, method = req.url.host, req.url.path, req.method
    if path == "/health":
        caps = ["compose", "render_audio"] if host == "gpu" else ["align_lyrics"]
        return httpx.Response(200, json={"node": host, "protocol": 1, "capabilities": caps, "contended": False})
    body = json.loads(req.content or b"{}") if method == "POST" else {}
    if host == "cpu" and path == "/align":
        S["align"].append(body)
        assert base64.b64decode(body["audio_b64"]) == FLAC
        return httpx.Response(200, json={"text": "[00:00.40] Luz da cozinha ao amanhecer\n",
                                         "aligner": "fake", "coverage": 1.0, "seconds": 0.1, "node": "cpu"})
    if host == "gpu" and path == "/jobs":
        return httpx.Response(200, json={"jobs": S["jobs"]})
    if host == "gpu" and path.endswith(".flac") and method == "GET":
        return httpx.Response(200, content=FLAC)
    if method == "DELETE":
        return httpx.Response(200, json={"ok": True})
    return httpx.Response(404, json={"error": "not found"})


def spec(**extra):
    base = {"title": "Luz", "genre": "Folk", "mood": "Warm", "caption": "Warm folk song with a soft vocal",
            "lyrics": LYRICS, "instrumental": False, "composer": "Maestro", "hue": 20, "epoch": 0}
    base.update(extra)
    return base


async def main():
    db.conn()
    db.ensure_user("ada")
    cl = scheduler.Cluster(transport=httpx.MockTransport(handler))
    scheduler.cluster = cl
    await cl.poll_once(adopt=False)

    # language helpers: known ISO-639-1 codes pass, unset/unknown become None
    assert scheduler.Cluster.known_language("PT") == "pt"
    assert scheduler.Cluster.known_language(None) is None
    assert scheduler.Cluster.known_language("") is None
    assert scheduler.Cluster.known_language("fr") is None
    print("language helpers ok")

    # align_body: set vs unset
    body_pt = cl.align_body(spec(language="pt"), FLAC, "ada")
    assert body_pt["language"] == "pt" and body_pt["lyrics"] == LYRICS and body_pt["artist"] == "ada"
    body_none = cl.align_body(spec(), FLAC, "ada")
    assert "language" in body_none and body_none["language"] is None
    body_empty = cl.align_body(spec(language=""), FLAC, "ada")
    assert body_empty["language"] is None
    print("align_body ok")

    # live align() posts the spec language
    S["align"].clear()
    text = await cl.align(spec(language="es"), FLAC, "ada")
    assert text and S["align"][-1]["language"] == "es"
    S["align"].clear()
    text = await cl.align(spec(), FLAC, "ada")
    assert text and S["align"][-1]["language"] is None
    print("align() payload ok")

    # named station fallback when the spec has no language of its own
    st = db.create_sub_station("ada", "Portuguese kitchen songs", "Kitchen", "pt", "en")
    S["align"].clear()
    await cl.align(spec(station_id=st["id"]), FLAC, "ada")
    assert S["align"][-1]["language"] == "pt"
    print("station fallback ok")

    # filed track row: a re-align spec that only has the track id still sends the stored language
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,subtitles,language,subtitle_language,
             instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          "langtrk1", "ada", "Luz", "luz", "Folk", "Warm", "cap", LYRICS, "", "it", None,
          0, "{}", "gpu", "Maestro", 12.0, 2.0, 90, "C major", 1, 20, time.time(), st["id"], 0)
    assert cl.align_language({"id": "langtrk1", "lyrics": LYRICS}, "ada") == "it"
    S["align"].clear()
    await cl.align({"id": "langtrk1", "title": "Luz", "lyrics": LYRICS, "instrumental": False}, FLAC, "ada")
    assert S["align"][-1]["language"] == "it"
    print("track row re-align ok")

    # adopted orphan job: meta.spec carries the language stamped at compose time
    adopted = spec(language="zh", station_id=st["id"], epoch=0)
    S["jobs"] = [{
        "job": "orphan-zh", "status": "done",
        "meta": {"user": "ada", "spec": adopted},
        "result": {"job": "orphan-zh", "file": "/files/orphan-zh.flac", "seconds": 2, "gen_seconds": 1.0,
                   "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5},
    }]
    S["align"].clear()
    gpu = cl.registry.by_name("gpu")
    await cl.adopt(gpu)
    assert S["align"] and S["align"][-1]["language"] == "zh", S["align"]
    newest = db.one("SELECT language FROM tracks WHERE user=? ORDER BY created DESC LIMIT 1", "ada")
    assert newest["language"] == "zh", newest
    print("adopted orphan language ok")

    await cl.client.aclose()


asyncio.run(main())
print("align language ok")
