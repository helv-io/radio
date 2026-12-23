"""Atomic song generation: in-flight songs leave no traces when they can no longer exist.

Covers station/user deletion mid-pipeline, cancellation and shutdown, tagging/write/DB rollback,
orphaned worker jobs for a deleted station, and startup cleanup of staging leftovers.
Workers are simulated with httpx.MockTransport.
"""
from __future__ import annotations

import asyncio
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
    "RADIO_ART": "1",
    "RADIO_ALIGN": "1",
    "RADIO_EMBED": "0",
})
os.environ.pop("RADIO_NODES", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from app import audio, db, scheduler  # noqa: E402
from app.config import settings  # noqa: E402

FLAC = subprocess.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-ac", "2",
     "-ar", "48000", "-f", "flac", "-"],
    capture_output=True, check=True).stdout
buf = io.BytesIO()
Image.new("RGB", (512, 512), (20, 140, 200)).save(buf, "PNG")
PNG = buf.getvalue()
LYRICS = "[Verse 1]\nKitchen light at dawn\nSlow coffee on\n\n[Chorus]\nStay a while"
PLAN = {"tracks": [{"title": "Kitchen Light", "genre": "Lo-fi", "mood": "Cozy", "art": "a sunlit kitchen window",
                    "caption": "Warm lo-fi beat with dusty drums, mellow Rhodes and a soft female vocal, 84 BPM",
                    "lyrics": LYRICS}]}

S = {"jobs": {}, "files": set(), "deleted": [], "render_delay": 0.4, "compose_hook": None, "align_hook": None,
     "render_hook": None}


def reset_worker():
    S["jobs"] = {}
    S["files"] = set()
    S["deleted"] = []
    S["compose_hook"] = None
    S["align_hook"] = None
    S["render_hook"] = None


async def handler(req: httpx.Request) -> httpx.Response:
    host, path, method = req.url.host, req.url.path, req.method
    if path == "/health":
        caps = ["compose", "render_audio"] if host == "gpu" else ["align_lyrics", "render_art"]
        return httpx.Response(200, json={"node": host, "protocol": 1, "capabilities": caps, "contended": False})
    body = json.loads(req.content or b"{}") if method == "POST" else {}
    if host == "gpu":
        if path == "/compose":
            if S["compose_hook"]:
                S["compose_hook"]()
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(PLAN)}}]})
        if path == "/generate":
            job = "j%d" % (len(S["jobs"]) + 1)
            S["jobs"][job] = time.monotonic() + S["render_delay"]
            S["files"].add(f"/files/{job}.flac")
            if S["render_hook"]:
                S["render_hook"]()
            return httpx.Response(202, json={"job": job, "status": "queued"})
        if path.startswith("/jobs/"):
            job = path.rsplit("/", 1)[-1]
            if time.monotonic() < S["jobs"].get(job, 0):
                return httpx.Response(200, json={"job": job, "status": "running"})
            return httpx.Response(200, json={"job": job, "status": "done", "result": {
                "job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
                "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5}})
        if path == "/jobs":
            jobs = []
            for job, ready in S["jobs"].items():
                done = time.monotonic() >= ready
                rec = {"job": job, "status": "done" if done else "running",
                       "meta": S.get("job_meta", {}).get(job) or {}}
                if done:
                    rec["result"] = {"job": job, "file": f"/files/{job}.flac", "seconds": 2, "gen_seconds": 1.0,
                                     "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5}
                jobs.append(rec)
            jobs.extend(S.get("orphan_jobs") or [])
            return httpx.Response(200, json={"jobs": jobs})
        if path.endswith(".flac") and method == "GET":
            return httpx.Response(200, content=FLAC)
        if method == "DELETE":
            S["deleted"].append(path)
            S["files"].discard(path)
            return httpx.Response(200, json={"ok": True})
    if host == "cpu":
        if path == "/art":
            S["files"].add("/files/art-1.png")
            return httpx.Response(200, json={"file": "/files/art-1.png", "seconds": 0.1, "backend": "cpu",
                                             "seed": body.get("seed"), "prompt": body.get("prompt"), "size": 512,
                                             "engine": "SDXL-Turbo fp16 (diffusers)"})
        if path.endswith(".png") and method == "GET":
            return httpx.Response(200, content=PNG)
        if path == "/align":
            if S["align_hook"]:
                S["align_hook"]()
            return httpx.Response(200, json={"text": "[00:00.40] kitchen light at dawn\n",
                                             "aligner": "fake", "coverage": 1.0, "seconds": 0.1, "node": "cpu"})
        if method == "DELETE":
            S["deleted"].append(path)
            S["files"].discard(path)
            return httpx.Response(200, json={"ok": True})
    return httpx.Response(404, json={"error": "not found"})


def library_files(user: str) -> list[pathlib.Path]:
    d = settings.data / "tracks" / audio.safe(user)
    if not d.is_dir():
        return []
    return sorted(p for p in d.rglob("*") if p.is_file())


def staging_leftovers() -> list[pathlib.Path]:
    root = settings.data / "tracks"
    if not root.is_dir():
        return []
    out = []
    for p in root.rglob("*"):
        if not p.is_file() and not p.is_dir():
            continue
        if p.is_dir() and p.name == audio.STAGING_DIRNAME and not any(p.iterdir()):
            continue
        if audio.STAGING_DIRNAME in p.parts or p.name.endswith(".raw.flac") or p.name.endswith(".peaks.tmp"):
            out.append(p)
    return out


def track_count(user: str) -> int:
    row = db.one("SELECT COUNT(*) n FROM tracks WHERE user=?", user)
    return int(row["n"] if row else 0)


def assert_clean(user: str, *, before_tracks: int, before_files: list[pathlib.Path]):
    assert track_count(user) == before_tracks, (track_count(user), before_tracks, db.q("SELECT id, title FROM tracks WHERE user=?", user))
    assert library_files(user) == before_files, library_files(user)
    assert not staging_leftovers(), staging_leftovers()
    assert not S["files"], S["files"]


async def boot():
    db.conn()
    cl = scheduler.Cluster(transport=httpx.MockTransport(handler))
    scheduler.cluster = cl
    await cl.poll_once(adopt=False)
    return cl


async def produce_one(cl: scheduler.Cluster, user: str):
    st = cl.station(user)
    node = cl.registry.by_name("gpu")
    lease = scheduler.Lease(node, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    await cl.produce(st, lease, job)
    return st


def setup_station(user: str) -> dict:
    db.ensure_user(user)
    return db.create_sub_station(user, "late night kitchen songs", "Kitchen")


async def test_happy_path(cl):
    reset_worker()
    user = "happy"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before = track_count(user)
    await produce_one(cl, user)
    assert not st.error, st.error
    assert track_count(user) == before + 1
    tid = st.upcoming[0]
    paths = audio.track_paths(user, tid)
    assert paths["flac"].is_file() and paths["mp3"].is_file() and paths["cover"].is_file()
    assert audio.peaks_path(user, tid).is_file()
    assert not staging_leftovers()
    print("happy path ok")


async def test_station_deleted_after_compose(cl):
    reset_worker()
    user = "st-compose"
    row = setup_station(user)
    st = cl.station(user)
    cl.play_sub_station(st, row["id"], fresh=True)
    before_tracks, before_files = track_count(user), library_files(user)

    def gone():
        db.ex("DELETE FROM sub_stations WHERE user=? AND id=?", user, row["id"])

    S["compose_hook"] = gone
    await produce_one(cl, user)
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("station deleted after compose ok")


async def test_station_deleted_after_render(cl):
    reset_worker()
    user = "st-render"
    row = setup_station(user)
    st = cl.station(user)
    cl.play_sub_station(st, row["id"], fresh=True)
    before_tracks, before_files = track_count(user), library_files(user)
    S["render_delay"] = 0.8

    def gone():
        db.ex("DELETE FROM sub_stations WHERE user=? AND id=?", user, row["id"])

    S["align_hook"] = gone
    await produce_one(cl, user)
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("station deleted after render ok")


async def test_station_deleted_before_commit(cl):
    reset_worker()
    user = "st-commit"
    row = setup_station(user)
    st = cl.station(user)
    cl.play_sub_station(st, row["id"], fresh=True)
    before_tracks, before_files = track_count(user), library_files(user)
    real = audio._write_finished

    def wrapped(*a, **k):
        out = real(*a, **k)
        db.ex("DELETE FROM sub_stations WHERE user=? AND id=?", user, row["id"])
        return out

    audio._write_finished = wrapped
    try:
        await produce_one(cl, user)
    finally:
        audio._write_finished = real
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("station deleted before commit ok")


async def test_user_deleted_mid_generation(cl):
    reset_worker()
    user = "gone-user"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    S["render_delay"] = 0.8

    def gone():
        db.purge_user(user)

    S["align_hook"] = gone
    await produce_one(cl, user)
    assert track_count(user) == 0
    assert library_files(user) == []
    assert not staging_leftovers()
    assert not S["files"], S["files"]
    print("user deleted mid-generation ok")


async def test_cancelled_mid_generation(cl):
    reset_worker()
    user = "cancel-user"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before_tracks, before_files = track_count(user), library_files(user)
    S["render_delay"] = 8.0
    node = cl.registry.by_name("gpu")
    lease = scheduler.Lease(node, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    task = asyncio.create_task(cl.produce(st, lease, job))
    await asyncio.sleep(0.4)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    assert any(p.endswith(".flac") for p in S["deleted"]), S["deleted"]
    print("cancelled mid-generation ok")


async def test_shutdown_mid_generation(cl):
    reset_worker()
    user = "shutdown-user"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before_tracks, before_files = track_count(user), library_files(user)
    S["render_delay"] = 8.0
    node = cl.registry.by_name("gpu")
    lease = scheduler.Lease(node, "render_audio", "waiting")
    job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
    st.inflight.append(job)
    task = asyncio.create_task(cl.produce(st, lease, job))
    cl.tasks.add(task)
    await asyncio.sleep(0.4)
    await cl.shutdown()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
    assert track_count(user) == before_tracks
    assert library_files(user) == before_files
    assert not staging_leftovers()
    print("shutdown mid-generation ok")


async def test_tag_failure_rolls_back(cl):
    reset_worker()
    user = "tag-fail"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before_tracks, before_files = track_count(user), library_files(user)
    real = audio.tag

    def boom(*a, **k):
        raise RuntimeError("tag failed")

    audio.tag = boom
    try:
        await produce_one(cl, user)
    finally:
        audio.tag = real
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("tag failure rollback ok")


async def test_write_failure_rolls_back(cl):
    reset_worker()
    user = "write-fail"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before_tracks, before_files = track_count(user), library_files(user)
    real = audio.commit_staged

    def boom(staged, dest):
        dest["flac"].parent.mkdir(parents=True, exist_ok=True)
        dest["flac"].write_bytes(b"partial")
        raise RuntimeError("disk full")

    audio.commit_staged = boom
    try:
        await produce_one(cl, user)
    finally:
        audio.commit_staged = real
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("write failure rollback ok")


async def test_db_insert_failure_rolls_back(cl):
    reset_worker()
    user = "db-fail"
    db.ensure_user(user)
    st = cl.station(user)
    cl.play_vibe(st)
    before_tracks, before_files = track_count(user), library_files(user)
    real = db.ex

    def wrapped(sql, *args):
        if isinstance(sql, str) and sql.strip().upper().startswith("INSERT INTO TRACKS"):
            raise RuntimeError("db insert failed")
        return real(sql, *args)

    db.ex = wrapped
    try:
        await produce_one(cl, user)
    finally:
        db.ex = real
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    print("db insert failure rollback ok")


async def test_adopt_deleted_station(cl):
    reset_worker()
    user = "adopt-gone"
    row = setup_station(user)
    spec = {"title": "Kitchen Light", "genre": "Lo-fi", "mood": "Cozy", "caption": PLAN["tracks"][0]["caption"],
            "lyrics": LYRICS, "instrumental": False, "composer": "Maestro", "hue": 20, "epoch": 0,
            "station_id": row["id"], "is_single": 0}
    db.ex("DELETE FROM sub_stations WHERE user=? AND id=?", user, row["id"])
    S["orphan_jobs"] = [{
        "job": "orphan-gone", "status": "done",
        "meta": {"user": user, "spec": spec},
        "result": {"job": "orphan-gone", "file": "/files/orphan-gone.flac", "seconds": 2, "gen_seconds": 1.0,
                   "plan": {"bpm": 84, "keyscale": "D minor"}, "seed": 5},
    }]
    S["files"].add("/files/orphan-gone.flac")
    before_tracks, before_files = track_count(user), library_files(user)
    gpu = cl.registry.by_name("gpu")
    await cl.adopt(gpu)
    S["orphan_jobs"] = []
    assert_clean(user, before_tracks=before_tracks, before_files=before_files)
    assert "/files/orphan-gone.flac" in S["deleted"], S["deleted"]
    print("adopt deleted station ok")


def test_startup_sweep():
    root = settings.data / "tracks"
    user_dir = root / "sweep-user"
    user_dir.mkdir(parents=True, exist_ok=True)
    leftover_raw = user_dir / "half-done.raw.flac"
    leftover_peaks = user_dir / "half-done.peaks.tmp"
    leftover_raw.write_bytes(b"raw")
    leftover_peaks.write_text("[]", encoding="utf-8")
    stage = audio.staging_root() / "crash-stage"
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "song.flac").write_bytes(b"flac")
    (stage / "song.raw.flac").write_bytes(b"raw")
    kept = user_dir / "kept-song.flac"
    kept.write_bytes(b"keep")
    audio.sweep_generation_leftovers()
    assert not leftover_raw.exists()
    assert not leftover_peaks.exists()
    assert not audio.staging_root().exists()
    assert kept.is_file()
    kept.unlink()
    print("startup sweep ok")


async def main():
    test_startup_sweep()
    cl = await boot()
    await test_happy_path(cl)
    await test_station_deleted_after_compose(cl)
    await test_station_deleted_after_render(cl)
    await test_station_deleted_before_commit(cl)
    await test_user_deleted_mid_generation(cl)
    await test_cancelled_mid_generation(cl)
    await test_shutdown_mid_generation(cl)
    # shutdown closes the HTTP client; remaining tests need a live cluster
    cl = await boot()
    await cl.poll_once(adopt=False)
    await test_tag_failure_rolls_back(cl)
    await test_write_failure_rolls_back(cl)
    await test_db_insert_failure_rolls_back(cl)
    await test_adopt_deleted_station(cl)
    await cl.client.aclose()


asyncio.run(main())
print("atomic generation ok")
