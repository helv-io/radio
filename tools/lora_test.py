"""LoRA Studio: per-user isolation, chunked upload, personal-station privacy, and scheduler attach."""
import asyncio
import io
import json
import os
import pathlib
import sys
import tarfile
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update({
    "RADIO_DATA": str(tmp),
    "RADIO_DEV_USER": "",
    "RADIO_WORKERS": "gpu=http://gpu:8765",
    "RADIO_WORKER_TOKEN": "shared-token",
})
os.environ.pop("RADIO_NODES", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, lora, scheduler, workers  # noqa: E402
from app.main import app  # noqa: E402

ADA = {"Remote-User": "ada"}
BOB = {"Remote-User": "bob"}
HV = {"Remote-User": "helvio"}

S = {
    "uploads": {},
    "jobs": {},
    "chunks": {},
    "deleted": [],
    "generate": [],
    "phase": "idle",
    "active_lora": None,
    "train_done": False,
}


async def handler(req: httpx.Request) -> httpx.Response:
    path, method = req.url.path, req.method
    if path == "/health":
        return httpx.Response(200, json={
            "node": "gpu", "host": "gpu", "protocol": 1,
            "capabilities": ["compose", "render_audio"],
            "phase": S["phase"], "active_lora": S["active_lora"],
            "gpu": {"name": "GPU"},
        })
    if path == "/lora/upload/init" and method == "POST":
        body = json.loads(req.content or b"{}")
        uid = "up-" + body.get("user", "x")
        S["uploads"][uid] = body
        S["chunks"][uid] = {}
        return httpx.Response(200, json={"upload_id": uid, "chunk_size": 8 * 1024 * 1024})
    if path.startswith("/lora/upload/") and "/chunk/" in path and method == "PUT":
        parts = path.split("/")
        uid, idx = parts[3], parts[5]
        S["chunks"].setdefault(uid, {})[idx] = len(req.content or b"")
        return httpx.Response(200, json={"ok": True})
    if path.startswith("/lora/upload/") and path.endswith("/commit") and method == "POST":
        uid = path.split("/")[3]
        user = (S["uploads"].get(uid) or {}).get("user") or "ada"
        job, lid = "job-" + user, "lora-" + user
        S["jobs"][job] = {"status": "queued", "user": user, "lora_id": lid, "track_count": 3}
        return httpx.Response(200, json={"job_id": job, "lora_id": lid})
    if path.startswith("/lora/jobs/") and method == "GET":
        job = path.rsplit("/", 1)[-1]
        rec = S["jobs"].get(job)
        if not rec:
            return httpx.Response(404, json={"error": "missing"})
        if S["train_done"]:
            rec = dict(rec, status="done")
        return httpx.Response(200, json=rec)
    if path.startswith("/lora/") and method == "DELETE":
        S["deleted"].append(path)
        return httpx.Response(200, json={"ok": True})
    if path == "/generate" and method == "POST":
        S["generate"].append(json.loads(req.content or b"{}"))
        return httpx.Response(202, json={"job": "g1", "status": "queued"})
    if path == "/jobs" or path.startswith("/jobs/"):
        return httpx.Response(200, json={"jobs": [], "status": "running"})
    if path == "/compose":
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
    return httpx.Response(404, json={"error": path})


def archive_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = b"RIFF" + b"\x00" * 64
        info = tarfile.TarInfo("song.wav")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# Registry parses active_lora and treats training as busy.
w = workers.Worker("gpu", "http://gpu")
w.learn({"capabilities": ["render_audio"], "phase": "training",
         "active_lora": {"id": "lora-ada", "user": "ada"}}, True)
assert w.active_lora == {"id": "lora-ada", "user": "ada"}
assert w.training() and not w.available("render_audio")
w.learn({"capabilities": ["render_audio"], "phase": "idle", "active_lora": None}, True)
assert w.active_lora is None and w.available("render_audio")
assert workers.parse_active_lora("abc") == {"id": "abc", "user": ""}
print("health parse ok")

with TestClient(app) as client:
    db.ensure_user("ada", "Ada")
    db.ensure_user("bob", "Bob")
    db.ensure_user("helvio", "Helvio")
    ada_st = db.create_sub_station("ada", "Late night soul")
    bob_st = db.create_sub_station("bob", "Bob piano")
    c = scheduler.cluster
    if c.health_task:
        c.health_task.cancel()
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10)

    def ready():
        asyncio.run(c.poll_once(adopt=False))
        assert c.registry.online("render_audio"), "mock GPU worker should be online"

    # /dev is for any signed-in listener; Maestro APIs stay owner-only.
    assert client.get("/dev").status_code == 401
    page = client.get("/dev", headers=ADA)
    assert page.status_code == 200 and "LoRA Studio" in page.text and "lora-form" in page.text
    assert "teaches the radio your musical style from example tracks" in page.text
    assert "About 20 to 50 tracks works well" in page.text
    assert "Warm 70s soul with live drums" in page.text
    assert "Only upload music you have the right to train on" in page.text
    assert "Maestro's control panel" in page.text
    bad = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "filename": "notes.txt", "size": 12, "name": "Nope",
        "style_hint": "Warm 70s soul", "rights": True,
    })
    assert bad.status_code == 400 and "not an audio archive" in bad.json()["detail"]
    assert client.get("/api/dev/bench", headers=ADA).status_code == 404
    assert client.get("/api/dev/tuning", headers=ADA).status_code == 404
    studio = client.get("/api/dev/loras", headers=ADA).json()
    assert studio["user"] == "ada" and studio["owner"] is False
    assert studio["quota"]["max"] == 5
    owner = client.get("/api/dev/loras", headers=HV).json()
    assert owner["owner"] is True

    blob = archive_bytes()
    ready()
    init = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "filename": "records.tar", "size": len(blob), "name": "Sunday soul",
        "style_hint": "Warm 70s soul with live drums", "target": "lm",
        "strength": 0.8, "rights": True, "apply": "selected",
        "station_ids": [ada_st["id"]],
    })
    assert init.status_code == 200, init.text
    uid = init.json()["upload_id"]
    # Bob cannot push chunks into Ada's upload.
    assert client.put(f"/api/dev/loras/upload/{uid}/chunk/0", headers=BOB, content=blob).status_code == 404
    put = client.put(f"/api/dev/loras/upload/{uid}/chunk/0", headers=ADA, content=blob)
    assert put.status_code == 200, put.text
    commit = client.post(f"/api/dev/loras/upload/{uid}/commit", headers=ADA, json={
        "apply": "selected", "station_ids": [ada_st["id"]],
    })
    assert commit.status_code == 200, commit.text
    lid = commit.json()["lora"]["id"]
    assert lid == "lora-ada"
    assert db.lora("ada", lid)["status"] == "queued"
    assert db.lora("bob", lid) is None
    assert client.get(f"/api/dev/loras/{lid}", headers=BOB).status_code == 404
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=BOB, json={"all": True}).status_code == 404
    assert client.delete(f"/api/dev/loras/{lid}", headers=BOB).status_code == 404

    S["train_done"] = True
    ready()
    asyncio.run(lora.poll_jobs(c))
    row = db.lora("ada", lid)
    assert row["status"] == "done" and row["is_personal"] is True
    st = db.sub_station("ada", ada_st["id"])
    assert st["lora_id"] == lid and st["private"] is True

    # Personal LoRA stations are not public and cannot be shared.
    guest = TestClient(app)
    assert guest.get(f"/stations/{ada_st['id']}", follow_redirects=False).status_code in (302, 404)
    signed_bob = client.get(f"/stations/{ada_st['id']}", headers=BOB, follow_redirects=False)
    assert signed_bob.status_code == 404
    assert client.get(f"/stations/{ada_st['id']}/data").status_code == 404
    db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          "adasoul", "ada", "Soul", "soul", "Soul", "Warm", "cap", "[Verse 1]\nHi", 0, "{}", "gpu", "c",
          10.0, 1.0, 90, "C major", 1, 10, time.time(), ada_st["id"], 0)
    share = client.post("/api/tracks/adasoul/share", headers=ADA, json={})
    assert share.status_code == 403, share.text

    # Ada cannot attach her LoRA to Bob's station, or patch Bob's station.
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=ADA,
                       json={"apply": "selected", "station_ids": [bob_st["id"]]}).status_code == 404
    assert client.patch(f"/api/stations/{bob_st['id']}", headers=ADA, json={"lora_id": lid}).status_code == 404
    patched = client.patch(f"/api/stations/{ada_st['id']}", headers=ADA, json={"private": False})
    assert patched.status_code == 400

    # render_body attaches the LoRA by (user, id), never a path.
    body = c.render_body("ada", {"caption": "c", "lyrics": "l", "station_id": ada_st["id"]}, 1)
    assert body["lora"] == {"id": lid, "user": "ada", "lm_scale": 0.8, "dit_scale": 0.0, "use_dit": False}
    vibe = c.render_body("ada", {"caption": "c", "lyrics": "l"}, 1)
    assert "lora" not in vibe

    # Owner can mark rights-clean; Ada cannot.
    assert client.post(f"/api/dev/loras/{lid}/rights", headers=ADA, json={"is_personal": False}).status_code == 404
    cleaned = client.post(f"/api/dev/loras/{lid}/rights", headers=HV, json={"is_personal": False})
    assert cleaned.status_code == 200 and cleaned.json()["lora"]["is_personal"] is False
    opened = client.patch(f"/api/stations/{ada_st['id']}", headers=ADA, json={"private": False})
    assert opened.status_code == 200 and opened.json()["station"]["private"] is False

    # Quota: five LoRAs max.
    for i in range(4):
        db.insert_lora("ada", f"extra-{i}", name=f"Extra {i}", target="lm", lm_scale=1, dit_scale=0,
                       trigger="x", style_hint="style", job_id=f"j{i}", worker="gpu")
    assert db.lora_count("ada") == 5
    over = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "filename": "more.tar", "size": 12, "name": "Nope", "style_hint": "x", "rights": True,
    })
    assert over.status_code == 400

    gone = client.delete(f"/api/dev/loras/{lid}", headers=ADA)
    assert gone.status_code == 200
    assert db.lora("ada", lid) is None
    assert db.sub_station("ada", ada_st["id"])["lora_id"] is None
    assert any(p.endswith("/ada/" + lid) or p.endswith("/lora/ada/" + lid) for p in S["deleted"]) or \
        any("/lora/ada/" in p for p in S["deleted"])

print("lora ok")
