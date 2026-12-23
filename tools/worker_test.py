"""Capability scheduler tests: registry routing, the parallel art + audio pipeline, the semantic taste hints,
graceful degradation and pre-capability (v1.6) workers. Workers are simulated with httpx.MockTransport."""
import asyncio
import base64
import hashlib
import io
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
    "RADIO_WORKER_TOKEN_CPU": "cpu-token",
    "RADIO_AFFINITY": "render_art=cpu",
})
os.environ.pop("RADIO_NODES", None)
os.environ.pop("RADIO_COMPOSER_NODE", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from app import audio, db, maestro, scheduler, taste, workers  # noqa: E402
from app.config import settings  # noqa: E402

# ---------------------------------------------------------------- registry unit checks
assert workers.parse_workers(" a=http://a:1/ ,b=http://b:2,,bad") == [("a", "http://a:1"), ("b", "http://b:2")]
assert workers.parse_affinity("compose=gpu,render_art=cpu|gpu,teleport=x") == {
    "compose": ["gpu"], "render_art": ["cpu", "gpu"]}
assert workers.token_for("cpu", "d", {"RADIO_WORKER_TOKEN_CPU": "y"}) == "y"
assert workers.token_for("gpu-2", "d", {"RADIO_WORKER_TOKEN_GPU_2": "g"}) == "g"
assert workers.token_for("other", "d", {}) == "d"
assert workers.caps_from_health({"shared_gpu": True, "art": True}) == {"compose", "render_audio", "render_art"}
assert workers.caps_from_health({"capabilities": ["embed", "nope"]}) == {"embed"}
assert settings.workers == (("gpu", "http://gpu:8765"), ("cpu", "http://cpu:8765"))
assert dict(settings.affinity) == {"render_art": ["cpu"]}

reg = workers.Registry([("a", "http://a"), ("b", "http://b")], "t", {"render_art": ["b"]}, env={})
a, b = reg.workers
a.learn({"capabilities": ["render_art", "render_audio", "compose"], "contended": True}, True)
b.learn({"capabilities": ["render_art"]}, True)
assert reg.pick("render_art") is b, "affinity wins"
assert reg.pick("render_audio") is None, "a lent GPU takes no render"
assert reg.route("compose") is a, "route ignores a lent GPU only for picking a free slot"
assert a.available("render_art"), "art does not need the GPU to itself"
b.begin("render_art")
assert reg.pick("render_art") is a and reg.route("render_art") is a
a.begin("render_art")
assert reg.pick("render_art") is None and reg.route("render_art") is b, "least loaded, then affinity"
b.cool("render_art", 60)
assert reg.route("render_art") is a
b.learn(None, False)
assert not reg.online("embed") and reg.advertising("render_art") == [a]
old = workers.Registry([("old", "http://o"), ("new", "http://n")], "", {}, env={})
old.workers[0].learn({"shared_gpu": True, "art": True}, True)
old.workers[1].learn({"capabilities": ["render_art"]}, True)
assert old.route("render_art").name == "new", "a protocol worker outranks a legacy one"
assert old.route("render_audio").name == "old"
print("registry ok")

# ---------------------------------------------------------------- simulated workers
proc = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-ac", "2",
                       "-ar", "48000", "-f", "flac", "-"], capture_output=True, check=True)
FLAC = proc.stdout
buf = io.BytesIO()
Image.new("RGB", (512, 512), (20, 140, 200)).save(buf, "PNG")
PNG = buf.getvalue()
LYRICS = "[Verse 1]\nKitchen light at dawn\nSlow coffee on\n\n[Chorus]\nStay a while"
PLAN = {"tracks": [{"title": "Kitchen Light", "genre": "Lo-fi", "mood": "Cozy", "art": "a sunlit kitchen window",
                    "caption": "Warm lo-fi beat with dusty drums, mellow Rhodes and a soft female vocal, 84 BPM",
                    "lyrics": LYRICS}]}

S = {"online": {"gpu": True, "cpu": True}, "legacy": False, "events": [], "compose_msgs": [],
     "auth": {}, "render_delay": 4.0, "art_delay": 1.5, "jobs": {}}


def ev(name):
    S["events"].append((name, time.monotonic()))


def at(name):
    return next(t for n, t in S["events"] if n == name)


def vec(text):
    h = hashlib.sha256(text.lower().encode()).digest()
    v = [b / 255 - 0.5 for b in h[:16]]
    for key, dim in (("lo-fi", 0), ("jazz", 1), ("cozy", 2), ("chill", 2), ("metal", 3)):
        if key in text.lower():
            v[dim] += 3
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


async def handler(req: httpx.Request) -> httpx.Response:
    host, path, method = req.url.host, req.url.path, req.method
    if not S["online"].get(host):
        raise httpx.ConnectError("unreachable", request=req)
    S["auth"].setdefault(host, set()).add(req.headers.get("authorization"))
    if path == "/health":
        if S["legacy"] and host == "gpu":
            return httpx.Response(200, json={"node": host, "version": "1.6.0", "shared_gpu": True, "art": True})
        caps = ["compose", "render_audio"] if host == "gpu" else ["align_lyrics", "embed", "render_art"]
        return httpx.Response(200, json={"node": host, "host": host, "protocol": 1, "capabilities": caps,
                                         "contended": False, "gpu": {"name": host.upper()}})
    body = json.loads(req.content or b"{}") if method == "POST" else {}
    if host == "gpu":
        if path == "/compose":
            S["compose_msgs"].append(body["messages"])
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(PLAN)}}]})
        if path == "/generate":
            ev("generate_post")
            S["render_body"] = body
            job = "j%d" % len(S["jobs"])
            S["jobs"][job] = time.monotonic() + S["render_delay"]
            return httpx.Response(202, json={"job": job, "status": "queued"})
        if path.startswith("/jobs/"):
            job = path.rsplit("/", 1)[-1]
            if time.monotonic() < S["jobs"][job]:
                return httpx.Response(200, json={"job": job, "status": "running"})
            ev("render_done")
            res = {"job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.2,
                   "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5}
            if S["legacy"]:
                res["lrc"] = {"text": "[00:00.50] legacy synced line\n"}
                if "art" in S["render_body"]:
                    res["cover"] = {"file": f"/files/{job}.png", "seconds": 2.0, "prompt": "p", "seed": 1}
            return httpx.Response(200, json={"job": job, "status": "done", "result": res})
        if path == "/jobs":
            return httpx.Response(200, json={"jobs": []})
        if path.endswith(".flac") and method == "GET":
            ev("audio_fetched")
            return httpx.Response(200, content=FLAC)
        if path.endswith(".png") and method == "GET":
            return httpx.Response(200, content=PNG)
        if method == "DELETE":
            return httpx.Response(200, json={"ok": True})
    if host == "cpu":
        if path == "/art":
            ev("art_start")
            await asyncio.sleep(S["art_delay"])
            ev("art_end")
            return httpx.Response(200, json={"file": "/files/art-1.png", "seconds": S["art_delay"], "backend": "gpu",
                                             "seed": body["seed"], "prompt": body["prompt"], "size": 512,
                                             "engine": "SDXL-Turbo fp16 (diffusers)"})
        if path.endswith(".png") and method == "GET":
            return httpx.Response(200, content=PNG)
        if path == "/align":
            ev("align_start")
            S["render_slot_at_align"] = cl.registry.by_name("gpu").inflight.get("render_audio", 0)
            S["align_body"] = body
            assert base64.b64decode(body["audio_b64"]) == FLAC and body["lyrics"] == LYRICS
            assert "language" in body and body["language"] is None, body
            return httpx.Response(200, json={"text": "[ti:Kitchen Light]\n[00:00.40] kitchen light at dawn\n[00:01.20] slow coffee on\n",
                                             "aligner": "fake", "coverage": 1.0, "seconds": 0.2, "node": "cpu"})
        if path == "/embed":
            S["embedded"] = S.get("embedded", 0) + len(body["texts"])
            return httpx.Response(200, json={"model": "fake-bge", "dim": 16, "vectors": [vec(t) for t in body["texts"]]})
        if method == "DELETE":
            return httpx.Response(200, json={"ok": True})
    return httpx.Response(404, json={"error": "not found"})


def seed_taste(user):
    db.ensure_user(user)
    now = time.time()
    rows = [("t-a", "Lo-fi", "Cozy", 1, 3), ("t-b", "Chillhop", "Chill", 1, 1), ("t-c", "Metal", "Hype", -1, 0)]
    for tid, g, m, rating, plays in rows:
        db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
                 seconds,gen_seconds,bpm,keyscale,seed,hue,created,plays,rating) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              tid, user, tid.upper(), g, m, "a caption long enough", "", 1, "{}", "gpu", "Maestro", 100, 50,
              90, "C major", 1, 30, now, plays, rating)


async def main():
    global cl
    db.conn()
    seed_taste("ada")
    cl = scheduler.Cluster(transport=httpx.MockTransport(handler))
    scheduler.cluster = cl
    await cl.poll_once()
    sup, cpu = cl.registry.by_name("gpu"), cl.registry.by_name("cpu")
    assert sup.caps == {"compose", "render_audio"} and cpu.caps == {"align_lyrics", "embed", "render_art"}
    assert S["auth"]["gpu"] == {"Bearer shared-token"} and S["auth"]["cpu"] == {"Bearer cpu-token"}
    assert cl.registry.summary()["render_art"] == ["cpu"] and cl.registry.summary()["compose"] == ["gpu"]

    # ---- display names: the UI shows the node name each worker reports (RADIO_NODE on its host), routing keeps keys
    assert sup.public()["name"] == "gpu" and cl.registry.label("cpu") == "cpu"
    sup.learn({"node": "gpu-box-a", "protocol": 1, "capabilities": ["compose", "render_audio"]}, True)
    cpu.learn({"node": "cpu-box-b", "protocol": 1, "capabilities": ["align_lyrics", "embed", "render_art"]}, True)
    assert sup.public()["name"] == "gpu-box-a" and sup.name == "gpu"
    assert cl.registry.label("cpu") == "cpu-box-b" and cl.registry.label("elsewhere") == "elsewhere"
    assert workers.credit_display(cl.registry.relabel("Maestro Gpu")) == "Maestro Gpu-box-a"  # reported name, capitalized
    assert workers.credit_display(cl.registry.relabel("Maestro on gpu")) == "Maestro Gpu-box-a"  # older stored credit
    cpu.learn(None, False)
    assert cpu.label == "cpu-box-b", "an offline worker keeps the name it reported"
    await cl.poll_once()

    # ---- the full pipeline: compose on gpu, audio || art, align on cpu after the render slot is free
    st = cl.station("ada")
    lease = scheduler.Lease(sup, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": sup.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    await cl.produce(st, lease, job)
    assert not st.error, st.error
    assert len(st.upcoming) == 1, st.upcoming
    tid = st.upcoming[0]
    t = db.track(tid)
    assert t["title"] == "Kitchen Light" and t["node"] == "gpu"
    prompt = json.loads(t["prompt"])
    pipe = prompt["pipeline"]
    assert pipe["render_audio"] == "gpu" and pipe["render_art"] == "cpu" and pipe["align_lyrics"] == "cpu", pipe
    assert pipe["wall_seconds"] and pipe["audio_seconds"], pipe
    assert prompt["art"]["engine"] == "SDXL-Turbo fp16 (diffusers)" and prompt["art"]["node"] == "cpu"
    # art ran while the audio was rendering, not after it
    assert at("art_start") < at("render_done") and at("art_end") < at("render_done"), S["events"]
    assert at("art_start") - at("generate_post") < 0.5, "art must be dispatched with the render"
    # the render worker was released before lyrics alignment started
    assert at("align_start") > at("audio_fetched") and S["render_slot_at_align"] == 0
    assert S["render_body"]["align"] is False and "art" not in S["render_body"]
    assert not sup.busy and not cpu.busy and sup.jobs == 1
    paths = audio.track_paths("ada", tid)
    cover = Image.open(paths["cover"])
    assert cover.size == (1000, 1000) and cover.getpixel((500, 500))[2] > 150, "the cpu cover, not the gradient"
    assert "Kitchen light at dawn" in audio.lrc_path("ada", tid).read_text()
    # embeddings refined the brief (Chillhop +5 pulls toward Lo-fi's neighbours; Metal -5 pushes away)
    brief = S["compose_msgs"][-1][1]["content"]
    assert "Close cousins of what is landing" in brief, brief
    print("  " + next(ln for ln in brief.splitlines() if ln.startswith("Close cousins of what is landing")))
    assert "Lo-fi +" in brief, "numeric weights stay"
    assert db.one("SELECT COUNT(*) n FROM embeddings")["n"] == S["embedded"] > 0
    print("pipeline ok")

    # ---- cpu offline: songs still get made (gradient cover, unsynced), semantic hints come from the cache
    S["online"]["cpu"] = False
    await cl.poll_once()
    assert cl.pool_online() and not cl.registry.online("render_art")
    sem = await cl.semantic("ada", db.user_settings("ada"))
    assert sem and sem["genres"], "cached vectors keep the hint alive"
    st.upcoming.clear()
    lease = scheduler.Lease(sup, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": sup.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    S["render_delay"] = 0.5
    await cl.produce(st, lease, job)
    assert not st.error and len(st.upcoming) == 1, st.error
    t2 = db.track(st.upcoming[0])
    p2 = json.loads(t2["prompt"])
    assert "art" not in p2 and p2["pipeline"]["render_art"] is None and p2["pipeline"]["align_lyrics"] is None
    assert not audio.lrc_path("ada", t2["id"]).exists()
    print("cpu offline ok")

    # ---- gpu offline: no crash, the station says so and keeps serving the library
    S["online"]["gpu"] = False
    await cl.poll_once()
    st.playing, st.last_seen = True, time.time()
    cl.schedule()
    assert st.error == cl.OFFLINE and not st.inflight
    try:
        cl.begin_render("ada", PLAN["tracks"][0])
        raise AssertionError("begin_render should refuse with no render worker")
    except scheduler.StudioBusy:
        pass
    track, source = cl.next_track(st)
    assert track and source in ("fresh", "replay")
    assert cl.composer_node() is None
    S["online"]["gpu"] = True
    await cl.poll_once()
    cl.schedule()
    assert st.error == "", "message clears when the studio is back"
    for tk in list(cl.tasks):
        tk.cancel()
    await asyncio.gather(*cl.tasks, return_exceptions=True)
    for w in cl.registry.workers:
        w.inflight.clear()
    st.inflight.clear()
    st.playing = False
    print("gpu offline ok")

    # ---- a pre-capability (v1.6) gpu and no art worker: the worker bundles cover and LRC as before
    S["legacy"] = True
    await cl.poll_once()
    assert sup.legacy and sup.caps == {"compose", "render_audio", "render_art"}
    st.upcoming.clear()
    lease = scheduler.Lease(sup, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": sup.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    await cl.produce(st, lease, job)
    assert "art" in S["render_body"], "bundled art for a legacy worker without a separate painter"
    t3 = db.track(st.upcoming[0])
    p3 = json.loads(t3["prompt"])
    assert p3["pipeline"]["align_lyrics"] == "gpu" and "Legacy synced line" in audio.lrc_path("ada", t3["id"]).read_text()
    assert p3["art"]["node"] == "gpu"
    print("legacy worker ok")
    await cl.client.aclose()


asyncio.run(main())
print("workers ok")
