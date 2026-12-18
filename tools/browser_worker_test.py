"""Unit and integration tests for opt-in WebGPU browser workers."""
from __future__ import annotations

import asyncio
import json
import math
import os
import struct
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate data dir and workers before importing app modules.
_TMP = tempfile.TemporaryDirectory(prefix="radio-bw-test-")
os.environ["RADIO_DATA"] = _TMP.name
os.environ["RADIO_WORKERS"] = "studio=http://127.0.0.1:9"
os.environ["RADIO_DEV_USER"] = ""

from fastapi.testclient import TestClient  # noqa: E402
from mutagen.flac import FLAC  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402

from app import audio, browser_worker, db, main, scheduler  # noqa: E402


def make_float32_wav(seconds: float = 1.0, sample_rate: int = 48000, channels: int = 2) -> bytes:
    """Build a valid IEEE 32-bit float WAV (matching Diffusers.js RawAudio.toBlob())."""
    num_frames = int(seconds * sample_rate)
    samples = bytearray()
    for i in range(num_frames):
        val = 0.25 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)
        for _ in range(channels):
            samples += struct.pack("<f", val)
    data_size = len(samples)
    byte_rate = sample_rate * channels * 4
    block_align = channels * 4
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, channels, sample_rate, byte_rate, block_align, 32)
    data_chunk = struct.pack("<4sI", b"data", data_size) + bytes(samples)
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


def _headers(user: str) -> dict[str, str]:
    return {"Remote-User": user, "Remote-Name": user.title()}


def run_all() -> None:
    with TestClient(main.app) as client:
        c = scheduler.cluster
        assert c is not None
        # Ensure primary studio worker is offline.
        for w in c.nodes:
            w.healthy = False

        # 1. Auth enforcement: unauthenticated -> 401, guest -> 403, invalid id -> 400
        r = client.post("/api/browser-worker/register", json={"worker_id": "bw_test_0001"})
        assert r.status_code == 401, r.text
        r = client.post("/api/browser-worker/register", json={"worker_id": "bw_test_0001"}, headers=_headers("guest"))
        assert r.status_code == 403, r.text
        r = client.post("/api/browser-worker/register", json={"worker_id": "bad id!"}, headers=_headers("alice"))
        assert r.status_code == 400, r.text

        # 2. Scheduler offline state + browser worker clearing it
        r = client.post("/api/heartbeat", json={"playing": True}, headers=_headers("alice"))
        assert r.status_code == 200
        c.schedule()
        st = c.station("alice")
        assert st.error == c.OFFLINE, f"Expected offline error, got: {st.error!r}"

        r = client.post(
            "/api/browser-worker/register",
            json={"worker_id": "bw_alice_001", "label": "Browser (WebGPU)", "gpu": "Test GPU", "phase": "loading", "ready": False},
            headers=_headers("alice"),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["worker"]["kind"] == "browser"
        assert body["worker"]["online"] is True
        assert body["worker"]["capabilities"] == ["render_audio"]
        assert st.error == "", "Registering browser worker should clear OFFLINE error"

        c.schedule()
        assert st.error == "", "Scheduler should keep OFFLINE cleared while browser worker is online"

        # Appears in /api/state for alice, not for bob
        s_alice = client.get("/api/state", headers=_headers("alice")).json()
        assert any(n.get("kind") == "browser" and n["name"] == "Browser (WebGPU)" for n in s_alice["nodes"])
        s_bob = client.get("/api/state", headers=_headers("bob")).json()
        assert not any(n.get("kind") == "browser" for n in s_bob["nodes"])

        # Cross-user ownership enforcement
        r = client.post("/api/browser-worker/heartbeat", json={"worker_id": "bw_alice_001", "phase": "idle"}, headers=_headers("bob"))
        assert r.status_code == 403
        r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("bob"))
        assert r.status_code == 403
        r = client.post("/api/browser-worker/unregister", json={"worker_id": "bw_alice_001"}, headers=_headers("bob"))
        assert r.status_code == 403

        # 3. Heartbeat updates state
        r = client.post(
            "/api/browser-worker/heartbeat",
            json={"worker_id": "bw_alice_001", "phase": "idle", "ready": True, "progress": 1.0},
            headers=_headers("alice"),
        )
        assert r.status_code == 200
        assert r.json()["worker"]["ready"] is True

        # 4. Claiming a job when active and primary studio offline
        r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        assert r.status_code == 200, r.text
        job = r.json()["job"]
        assert job is not None, "Expected a claimed job"
        assert job["id"] and job["prompt"] and job["audio_duration"] == 60
        assert len(st.inflight) == 1
        # Idempotent re-claim returns the same job
        r2 = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        assert r2.status_code == 200 and r2.json()["job"]["id"] == job["id"]

        # 5. Failure reporting requeues spec and clears inflight
        r = client.post(
            f"/api/browser-worker/jobs/{job['id']}/fail",
            json={"worker_id": "bw_alice_001", "error": "WebGPU OOM"},
            headers=_headers("alice"),
        )
        assert r.status_code == 200
        assert len(st.inflight) == 0
        assert len(st.prompts) >= 1, "Failed job spec should be returned to st.prompts"
        assert c.browser_workers["bw_alice_001"].fails == 1

        # Clear backoff so we can claim again immediately
        st.backoff_until = 0
        r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        assert r.status_code == 200
        job2 = r.json()["job"]
        assert job2 is not None and job2["title"] == job["title"]

        # Corrupt audio upload -> 400 and requeues spec
        r_bad = client.post(
            f"/api/browser-worker/jobs/{job2['id']}/upload?worker_id=bw_alice_001",
            content=b"not a wav file",
            headers={**_headers("alice"), "Content-Type": "audio/wav"},
        )
        assert r_bad.status_code == 400
        assert len(st.inflight) == 0
        assert len(st.prompts) >= 1

        # 6. Valid WAV upload -> full server post-processing pipeline
        r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        job3 = r.json()["job"]
        assert job3 is not None
        wav_bytes = make_float32_wav(seconds=1.2)
        r_up = client.post(
            f"/api/browser-worker/jobs/{job3['id']}/upload?worker_id=bw_alice_001&gen_seconds=14.5",
            content=wav_bytes,
            headers={**_headers("alice"), "Content-Type": "audio/wav"},
        )
        assert r_up.status_code == 200, r_up.text
        up = r_up.json()
        tid = up["track_id"]
        assert tid and up["title"] == job3["title"]
        assert tid in st.upcoming
        assert len(st.inflight) == 0

        # Verify DB row + files + tags
        track = db.track(tid)
        assert track is not None
        assert track["user"] == "alice"
        assert track["node"].startswith("browser:")
        assert abs(float(track["seconds"]) - 1.2) < 0.15
        assert abs(float(track["gen_seconds"]) - 14.5) < 0.1
        assert track["filename"] and track["filename"] != tid, f"Expected meaningful filename, got {track['filename']!r}"
        paths = audio.track_paths("alice", tid, track["filename"])
        assert paths["flac"].stem == track["filename"]
        assert paths["flac"].is_file() and paths["mp3"].is_file() and paths["cover"].is_file()
        flac_tags = FLAC(paths["flac"])
        assert flac_tags.get("TITLE") == [job3["title"]]
        assert flac_tags.get("ENGINE") == [browser_worker.BROWSER_ENGINE]
        mp3_tags = ID3(paths["mp3"])
        assert str(mp3_tags["TIT2"]) == job3["title"]

        # 7. Primary worker online -> browser worker defers to primary studio
        c.nodes[0].healthy = True
        c.nodes[0].caps = {"render_audio"}
        st.upcoming.clear()
        r_defer = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        assert r_defer.status_code == 200 and r_defer.json()["job"] is None
        c.nodes[0].healthy = False

        # 8. TTL expiry prunes worker, releases job, and restores OFFLINE error
        r_j4 = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_001"}, headers=_headers("alice"))
        job4 = r_j4.json()["job"]
        assert job4 is not None
        c.browser_workers["bw_alice_001"].last_seen = time.time() - (browser_worker.BROWSER_WORKER_TTL + 5)
        c.schedule()
        assert "bw_alice_001" not in c.browser_workers
        assert job4["id"] not in c.browser_jobs
        assert len(st.inflight) == 0
        assert st.error == c.OFFLINE

        # 9. Unregister via text/plain body (navigator.sendBeacon)
        client.post("/api/browser-worker/register", json={"worker_id": "bw_alice_002"}, headers=_headers("alice"))
        assert "bw_alice_002" in c.browser_workers
        r_unreg = client.post(
            "/api/browser-worker/unregister",
            content=json.dumps({"worker_id": "bw_alice_002"}),
            headers={**_headers("alice"), "Content-Type": "text/plain"},
        )
        assert r_unreg.status_code == 200 and r_unreg.json()["removed"] is True
        assert "bw_alice_002" not in c.browser_workers

    print("browser_worker ok")


def test_browser_worker():
    run_all()


if __name__ == "__main__":
    run_all()
