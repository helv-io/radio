"""Style Studio: per-user isolation, multi-file upload, personal-station privacy, and scheduler attach."""
import asyncio
import io
import json
import os
import pathlib
import subprocess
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
    "archive": b"",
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
        S["chunks"].setdefault(uid, {})[idx] = req.content or b""
        return httpx.Response(200, json={"ok": True})
    if path.startswith("/lora/upload/") and path.endswith("/commit") and method == "POST":
        uid = path.split("/")[3]
        user = (S["uploads"].get(uid) or {}).get("user") or "ada"
        job, lid = "job-" + user, "lora-" + user
        blob = b"".join(S["chunks"].get(uid, {}).get(k, b"") for k in sorted(S["chunks"].get(uid, {}), key=lambda x: int(x)))
        S["archive"] = blob
        S["jobs"][job] = {"status": "queued", "user": user, "lora_id": lid, "track_count": 5}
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


def make_tone(path: pathlib.Path, seconds: float, freq: int = 440) -> pathlib.Path:
    subprocess.check_call(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
         "-ar", "8000", "-ac", "1", str(path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def song_files(folder: pathlib.Path, n: int = 5, seconds: float = 21) -> list[tuple[str, bytes, str]]:
    out = []
    for i in range(n):
        path = make_tone(folder / f"song-{i + 1}.wav", seconds, 330 + i * 20)
        out.append((path.name, path.read_bytes(), "audio/wav"))
    return out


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
    assert page.status_code == 200 and "Style Studio" in page.text and "lora-form" in page.text
    assert "Attach to all my stations" not in page.text
    assert "Pick this style" in page.text or "pick this style" in page.text.lower()
    assert "teaches the radio how your music feels" in page.text
    assert "Each song must be at least 20 seconds long" in page.text
    assert "Drop several songs at once" in page.text
    assert "Warm 70s soul with live drums" in page.text
    assert "Only upload music you have the right to train on" in page.text
    assert "Maestro's control panel" in page.text
    missing_name = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "name": "", "style_hint": "Warm 70s soul", "rights": True,
    })
    assert missing_name.status_code == 400
    assert client.get("/api/dev/bench", headers=ADA).status_code == 404
    assert client.get("/api/dev/tuning", headers=ADA).status_code == 404
    studio = client.get("/api/dev/loras", headers=ADA).json()
    assert studio["user"] == "ada" and studio["owner"] is False
    assert studio["quota"]["max"] == 5
    owner = client.get("/api/dev/loras", headers=HV).json()
    assert owner["owner"] is True

    songs_dir = pathlib.Path(tempfile.mkdtemp())
    songs = song_files(songs_dir, 5, 21)
    short = make_tone(songs_dir / "short.wav", 5)
    ready()
    init = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "name": "Sunday soul",
        "style_hint": "Warm 70s soul with live drums", "target": "lm",
        "strength": 0.8, "rights": True, "apply": "selected",
        "station_ids": [ada_st["id"]],
    })
    assert init.status_code == 200, init.text
    uid = init.json()["upload_id"]
    # Too few tracks cannot start training.
    empty = client.post(f"/api/dev/loras/upload/{uid}/commit", headers=ADA, json={
        "apply": "selected", "station_ids": [ada_st["id"]],
    })
    assert empty.status_code == 400 and "Add songs first" in empty.json()["detail"]
    four = client.post(
        f"/api/dev/loras/upload/{uid}/tracks", headers=ADA,
        files=[("files", song) for song in songs[:4]],
    )
    assert four.status_code == 200, four.text
    few = client.post(f"/api/dev/loras/upload/{uid}/commit", headers=ADA, json={
        "apply": "selected", "station_ids": [ada_st["id"]],
    })
    assert few.status_code == 400 and "at least 5" in few.json()["detail"]
    bad_type = client.post(
        f"/api/dev/loras/upload/{uid}/tracks", headers=ADA,
        files=[("files", ("notes.txt", b"not audio", "text/plain"))],
    )
    assert bad_type.status_code == 400 and "not supported" in bad_type.json()["detail"]
    too_short = client.post(
        f"/api/dev/loras/upload/{uid}/tracks", headers=ADA,
        files=[("files", ("short.wav", short.read_bytes(), "audio/wav"))],
    )
    assert too_short.status_code == 400 and "at least 20 seconds" in too_short.json()["detail"]
    # Start a clean session after the rejected short file.
    init = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "name": "Sunday soul",
        "style_hint": "Warm 70s soul with live drums", "target": "lm",
        "strength": 0.8, "rights": True, "apply": "selected",
        "station_ids": [ada_st["id"]],
    })
    uid = init.json()["upload_id"]
    # Bob cannot add songs to Ada's upload.
    assert client.post(
        f"/api/dev/loras/upload/{uid}/tracks", headers=BOB,
        files=[("files", songs[0])],
    ).status_code == 404
    added = client.post(
        f"/api/dev/loras/upload/{uid}/tracks", headers=ADA,
        files=[("files", song) for song in songs],
    )
    assert added.status_code == 200, added.text
    assert added.json()["count"] == 5
    commit = client.post(f"/api/dev/loras/upload/{uid}/commit", headers=ADA, json={
        "apply": "selected", "station_ids": [ada_st["id"]],
    })
    assert commit.status_code == 200, commit.text
    packed = tarfile.open(fileobj=io.BytesIO(S["archive"]), mode="r:")
    names = packed.getnames()
    packed.close()
    assert len(names) == 5 and all(n.endswith(".wav") for n in names)
    assert any((v or {}).get("filename") == "tracks.tar" for v in S["uploads"].values())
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
    assert st["lora_id"] is None

    # Style is chosen only when creating a station. Training and /apply cannot attach or detach.
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=ADA, json={"all": True}).status_code == 400
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=ADA, json={"detach": True}).status_code == 400
    created = client.post("/api/stations", headers=ADA, json={
        "description": "Sunday soul station", "title": "Sunday soul", "lora_id": lid,
    })
    assert created.status_code == 200, created.text
    styled = created.json()["station"]
    assert styled["lora_id"] == lid and styled["private"] is True
    ada_st = styled

    # Personal style stations are not public and cannot be shared.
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

    # Ada cannot attach her style to Bob's station, or change a locked style after create.
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=ADA,
                       json={"apply": "selected", "station_ids": [bob_st["id"]]}).status_code == 400
    assert client.post(f"/api/dev/loras/{lid}/apply", headers=BOB, json={"all": True}).status_code == 404
    assert client.patch(f"/api/stations/{bob_st['id']}", headers=ADA, json={"lora_id": lid}).status_code == 404
    assert client.patch(f"/api/stations/{ada_st['id']}", headers=ADA, json={"lora_id": None}).status_code == 400
    patched = client.patch(f"/api/stations/{ada_st['id']}", headers=ADA, json={"private": False})
    assert patched.status_code == 400
    kept = db.sub_station("ada", ada_st["id"])
    assert kept["lora_id"] == lid and kept["private"] is True

    # render_body attaches the LoRA by (user, id), never a path.
    body = c.render_body("ada", {"caption": "c", "lyrics": "l", "station_id": ada_st["id"]}, 1)
    assert body["lora"] == {"id": lid, "user": "ada", "lm_scale": 0.8, "use_dit": False}  # dit_scale 0 (unused) is omitted: the worker rejects 0
    vibe = c.render_body("ada", {"caption": "c", "lyrics": "l"}, 1)
    assert "lora" not in vibe

    # Owner can mark rights-clean; Ada cannot. Privacy stays locked after create.
    assert client.post(f"/api/dev/loras/{lid}/rights", headers=ADA, json={"is_personal": False}).status_code == 404
    cleaned = client.post(f"/api/dev/loras/{lid}/rights", headers=HV, json={"is_personal": False})
    assert cleaned.status_code == 200 and cleaned.json()["lora"]["is_personal"] is False
    opened = client.patch(f"/api/stations/{ada_st['id']}", headers=ADA, json={"private": False})
    assert opened.status_code == 400
    assert db.sub_station("ada", ada_st["id"])["private"] is True

    # Quota: five LoRAs max.
    for i in range(4):
        db.insert_lora("ada", f"extra-{i}", name=f"Extra {i}", target="lm", lm_scale=1, dit_scale=0,
                       trigger="x", style_hint="style", job_id=f"j{i}", worker="gpu")
    assert db.lora_count("ada") == 5
    over = client.post("/api/dev/loras/upload/init", headers=ADA, json={
        "name": "Nope", "style_hint": "x", "rights": True,
    })
    assert over.status_code == 400

    gone = client.delete(f"/api/dev/loras/{lid}", headers=ADA)
    assert gone.status_code == 200
    assert db.lora("ada", lid) is None
    assert db.sub_station("ada", ada_st["id"])["lora_id"] is None
    assert any(p.endswith("/ada/" + lid) or p.endswith("/lora/ada/" + lid) for p in S["deleted"]) or \
        any("/lora/ada/" in p for p in S["deleted"])

print("lora ok")
