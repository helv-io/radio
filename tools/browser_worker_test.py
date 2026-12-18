"""Unit and integration tests for opt-in WebGPU browser workers."""
from __future__ import annotations

import asyncio
import io
from PIL import Image  # noqa: E402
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

from app import audio, browser_worker, db, filenames, main, scheduler, tuning  # noqa: E402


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



def make_test_png(size: int = 512) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (42, 120, 196)).save(buf, "PNG")
    return buf.getvalue()


def encode_multipart(fields: dict[str, str], files: dict[str, tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = "----RadioBrowserWorkerTestBoundary7MA4YWxkTrZu0gW"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    for k, (fname, ctype, data) in files.items():
        head = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        parts.append(head + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"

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
        assert job["id"] and job["prompt"] and 60 <= job["audio_duration"] <= 240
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


        # 10. 3-stage sequential pipeline: Stage 1 compose -> Stage 2 audio + Stage 3 cover art (multipart)
        st.prompts.clear()
        st.upcoming.clear()
        st.backoff_until = 0
        r = client.post(
            "/api/browser-worker/register",
            json={
                "worker_id": "bw_alice_3stage",
                "label": "Browser (WebGPU)",
                "gpu": "16GB Desktop GPU",
                "ready": True,
                "capabilities": ["compose", "render_art", "render_audio", "align_lyrics"],
            },
            headers=_headers("alice"),
        )
        assert r.status_code == 200
        assert sorted(r.json()["worker"]["capabilities"]) == ["align_lyrics", "compose", "render_art", "render_audio"]

        # With server Maestro offline and no queued spec, claim returns kind == "compose"
        r = client.post(
            "/api/browser-worker/claim",
            json={"worker_id": "bw_alice_3stage", "supports_compose": True, "supports_art": True, "supports_align": True},
            headers=_headers("alice"),
        )
        assert r.status_code == 200, r.text
        cjob = r.json()["job"]
        assert cjob is not None and cjob["kind"] == "compose"
        assert cjob["text_model"] == browser_worker.BROWSER_TEXT_MODEL_ID
        assert cjob["text_dtype"] == "q4f16"
        assert isinstance(cjob["messages"], list) and len(cjob["messages"]) >= 2
        assert "[Verse 1]" in cjob["messages"][0]["content"]

        # Invalid JSON rejected with 400
        r_inv = client.post(
            f"/api/browser-worker/jobs/{cjob['id']}/composed",
            json={"worker_id": "bw_alice_3stage", "content": "not json at all"},
            headers=_headers("alice"),
        )
        assert r_inv.status_code == 400

        # Valid Maestro JSON (wrapped in <think> + fence) -> normalized [Section] lyrics, art_prompt, unique title
        raw_llm = (
            "<think>planning a cozy song</think>\n```json\n"
            + json.dumps({
                "tracks": [{
                    "title": "Copper Lanterns",
                    "genre": "Indie",
                    "mood": "Cozy",
                    "caption": "Warm indie folk with fingerpicked acoustic guitar, brushed drums, intimate vocals, 92 BPM",
                    "lyrics": "[Verse 1]\nCopper lanterns on the porch tonight\nRain taps gentle on the window pane\n\n[Chorus]\nStay a while until the morning light\nWe will hum along the quiet rain",
                    "instrumental": False,
                    "art": "warm copper lanterns glowing on a rainy wooden porch at dusk, album cover with text",
                }]
            })
            + "\n```"
        )
        r_comp = client.post(
            f"/api/browser-worker/jobs/{cjob['id']}/composed",
            json={"worker_id": "bw_alice_3stage", "content": raw_llm, "model": "Qwen3-4B-Instruct-2507 (WebGPU)", "supports_art": True, "supports_align": True},
            headers=_headers("alice"),
        )
        assert r_comp.status_code == 200, r_comp.text
        rjob = r_comp.json()["job"]
        assert rjob["kind"] == "render"
        assert rjob["title"] == "Copper Lanterns"
        assert "[Verse 1]\n" in rjob["lyrics"] and "\n\n[Chorus]\n" in rjob["lyrics"]
        assert rjob["need_art"] is True
        assert rjob["need_align"] is True
        assert rjob["align_model"] == browser_worker.BROWSER_ALIGN_MODEL_ID
        assert rjob["art_prompt"] and "album cover" not in rjob["art_prompt"].lower() and "text" not in rjob["art_prompt"].lower()

        # Upload multipart WAV + real PNG cover + browser-synced LRC -> sidecar .lrc, FLAC LYRICS, MP3 SYLT
        sample_lrc = (
            "[ti:Copper Lanterns]\n"
            "[length:00:01]\n"
            "[by:radio.helv.io browser-worker]\n"
            "[00:00.10] Copper lanterns on the porch tonight\n"
            "[00:00.60] Rain taps gentle on the window pane\n"
        )
        mp_body, mp_ctype = encode_multipart(
            fields={
                "worker_id": "bw_alice_3stage",
                "gen_seconds": "11.2",
                "model": browser_worker.BROWSER_ENGINE,
                "art_seconds": "6.8",
                "art_model": browser_worker.BROWSER_ART_ENGINE,
                "lrc": sample_lrc,
                "align_seconds": "2.4",
                "align_model": browser_worker.BROWSER_ALIGN_ENGINE,
            },
            files={
                "audio": ("track.wav", "audio/wav", make_float32_wav(seconds=1.1)),
                "cover": ("cover.png", "image/png", make_test_png(512)),
            },
        )
        r_mp = client.post(
            f"/api/browser-worker/jobs/{rjob['id']}/upload",
            content=mp_body,
            headers={**_headers("alice"), "Content-Type": mp_ctype},
        )
        assert r_mp.status_code == 200, r_mp.text
        tid_art = r_mp.json()["track_id"]
        t_art = db.track(tid_art)
        assert t_art is not None and t_art["filename"] == "copper-lanterns"
        p_art = audio.track_paths("alice", tid_art, t_art["filename"])
        assert p_art["cover"].is_file()
        assert Image.open(p_art["cover"]).size == (1000, 1000)
        f_art = FLAC(p_art["flac"])
        assert f_art.get("COVER_ENGINE") == [browser_worker.BROWSER_ART_ENGINE]
        assert len(f_art.pictures) == 1
        m_art = ID3(p_art["mp3"])
        assert m_art.getall("APIC")
        lrc_path = p_art["flac"].with_suffix(".lrc")
        assert lrc_path.is_file()
        assert "[00:00.10] Copper lanterns on the porch tonight" in lrc_path.read_text(encoding="utf-8")
        assert f_art.get("LYRICS") and "[00:00.10]" in f_art["LYRICS"][0]
        assert m_art.getall("SYLT")

        # 11. Duplicate title disambiguation + graceful fallback when cover PNG is corrupt
        st.upcoming.clear()
        r_c2 = client.post(
            "/api/browser-worker/claim",
            json={"worker_id": "bw_alice_3stage", "supports_compose": True, "supports_art": True},
            headers=_headers("alice"),
        )
        cjob2 = r_c2.json()["job"]
        assert cjob2["kind"] == "compose"
        r_comp2 = client.post(
            f"/api/browser-worker/jobs/{cjob2['id']}/composed",
            json={"worker_id": "bw_alice_3stage", "content": raw_llm, "supports_art": True},
            headers=_headers("alice"),
        )
        assert r_comp2.status_code == 200, r_comp2.text
        rjob2 = r_comp2.json()["job"]
        assert rjob2["title"] != "Copper Lanterns", f"Expected unique title, got {rjob2['title']!r}"

        # Corrupt cover bytes + invalid LRC must NOT fail the audio upload (graceful fallback)
        mp_bad_cover, mp_bad_ctype = encode_multipart(
            fields={"worker_id": "bw_alice_3stage", "gen_seconds": "9.5", "lrc": "no timestamps here"},
            files={
                "audio": ("track.wav", "audio/wav", make_float32_wav(seconds=1.0)),
                "cover": ("cover.png", "image/png", b"not-a-valid-png"),
            },
        )
        r_fb = client.post(
            f"/api/browser-worker/jobs/{rjob2['id']}/upload",
            content=mp_bad_cover,
            headers={**_headers("alice"), "Content-Type": mp_bad_ctype},
        )
        assert r_fb.status_code == 200, r_fb.text
        t_fb = db.track(r_fb.json()["track_id"])
        assert t_fb is not None and t_fb["filename"] != t_art["filename"]
        p_fb = audio.track_paths("alice", t_fb["id"], t_fb["filename"])
        assert p_fb["flac"].is_file() and p_fb["mp3"].is_file() and p_fb["cover"].is_file()

        # 12. When st.prompts already has a composed spec, claim skips Stage 1 and returns kind == "render"
        st.upcoming.clear()
        st.prompts.append({
            "title": "Precomposed Song",
            "genre": "Jazz",
            "mood": "Chill",
            "caption": "Soft late-night piano trio with upright bass and brushed snare, 84 BPM",
            "lyrics": "",
            "instrumental": True,
            "hue": 30,
            "epoch": st.epoch,
            "composer": "Maestro",
        })
        r_skip = client.post(
            "/api/browser-worker/claim",
            json={"worker_id": "bw_alice_3stage", "supports_compose": True, "supports_art": True},
            headers=_headers("alice"),
        )
        assert r_skip.status_code == 200
        sjob = r_skip.json()["job"]
        assert sjob is not None and sjob["kind"] == "render" and sjob["title"] == "Precomposed Song"
        assert sjob["need_align"] is False  # instrumental track skips Stage 4

        # 13. 100% Local: no cluster worker (compose, render_audio, render_art, align_lyrics) gets this listener's songs
        calls = {"ask_maestro": 0, "paint": 0, "align": 0, "produce": 0}
        orig = {k: getattr(c, k) for k in ("ask_maestro", "paint", "align", "produce")}

        async def spy_ask_maestro(messages, n):
            calls["ask_maestro"] += 1
            raise RuntimeError("cluster compose must not be called")

        async def spy_paint(spec, w=None):
            calls["paint"] += 1
            return None

        async def spy_align(spec, raw, user, with_worker=False):
            calls["align"] += 1
            return (None, None) if with_worker else None

        async def spy_produce(st_, lease, job):
            calls["produce"] += 1
            lease.release()

        c.ask_maestro, c.paint, c.align, c.produce = spy_ask_maestro, spy_paint, spy_align, spy_produce
        real_create_task = scheduler.asyncio.create_task

        def sync_create_task(coro):
            coro.close()   # record scheduling decisions without needing a running loop here
            class _Done:
                def add_done_callback(self, cb):
                    pass

                def cancel(self):
                    pass
            return _Done()

        scheduler.asyncio.create_task = sync_create_task
        try:
            # Cluster workers for every capability online.
            studio = c.nodes[0]
            studio.healthy = True
            studio.caps = {"render_audio", "compose", "render_art", "align_lyrics", "embed"}
            studio.cooldown.clear()
            assert c.pick_node() is not None and c.composer_node() is not None
            assert c.registry.route("render_art") is not None and c.registry.route("align_lyrics") is not None

            st.prompts.clear()
            st.upcoming.clear()
            st.inflight.clear()
            st.backoff_until = 0
            st.playing, st.last_seen = True, time.time()
            r = client.post(
                "/api/browser-worker/register",
                json={"worker_id": "bw_alice_local", "capabilities": ["compose", "render_audio", "render_art", "align_lyrics"],
                      "local_only": True},
                headers=_headers("alice"),
            )
            assert r.status_code == 200 and r.json()["worker"]["local_only"] is True
            s_alice = client.get("/api/state", headers=_headers("alice")).json()
            assert any(n.get("kind") == "browser" and n.get("local_only") is True for n in s_alice["nodes"])

            # Station loop skips alice even though the cluster render worker is free.
            c.schedule()
            assert calls["produce"] == 0, "cluster render dispatched for a 100% Local listener"
            assert not st.inflight

            # Other listeners are unaffected: bob's station is still scheduled on the cluster.
            client.post("/api/heartbeat", json={"playing": True}, headers=_headers("bob"))
            stb = c.station("bob")
            stb.playing, stb.last_seen = True, time.time()
            c.schedule()
            assert stb.inflight and not stb.inflight[-1].get("browser_job_id"), "bob should still be scheduled on the cluster"
            stb.inflight.clear()
            stb.playing = False
            studio.inflight.clear()
            calls["produce"] = 0

            # Claim hands alice a full local compose job although the cluster composer is online.
            r = client.post(
                "/api/browser-worker/claim",
                json={"worker_id": "bw_alice_local", "supports_compose": True, "supports_art": True,
                      "supports_align": True, "local_only": True},
                headers=_headers("alice"),
            )
            assert r.status_code == 200, r.text
            lj = r.json()["job"]
            assert lj is not None and lj["kind"] == "compose", lj
            assert calls["ask_maestro"] == 0

            # Stage 1 failure with fallback=True is rejected, never handed to the cluster composer.
            r = client.post(
                f"/api/browser-worker/jobs/{lj['id']}/composed",
                json={"worker_id": "bw_alice_local", "fallback": True, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            assert r.status_code == 400, r.text
            assert calls["ask_maestro"] == 0
            r = client.post(
                f"/api/browser-worker/jobs/{lj['id']}/fail",
                json={"worker_id": "bw_alice_local", "error": "Stage 1 failed"},
                headers=_headers("alice"),
            )
            assert r.status_code == 200
            assert not st.inflight

            # Compose locally, then render: browser is asked for art even though a cluster art worker is online.
            st.prompts.clear()
            st.backoff_until = 0
            r = client.post(
                "/api/browser-worker/claim",
                json={"worker_id": "bw_alice_local", "supports_compose": True, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            lj = r.json()["job"]
            assert lj is not None and lj["kind"] == "compose"
            r = client.post(
                f"/api/browser-worker/jobs/{lj['id']}/composed",
                json={"worker_id": "bw_alice_local", "content": raw_llm, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            assert r.status_code == 200, r.text
            rj = r.json()["job"]
            assert rj["kind"] == "render" and rj["need_art"] is True and rj["need_align"] is True

            # Upload without cover/LRC: no cluster paint or align; procedural cover, unsynced lyrics.
            mp_local, mp_local_ct = encode_multipart(
                fields={"worker_id": "bw_alice_local", "gen_seconds": "8.0", "local_only": "1"},
                files={"audio": ("track.wav", "audio/wav", make_float32_wav(seconds=1.0))},
            )
            r = client.post(
                f"/api/browser-worker/jobs/{rj['id']}/upload",
                content=mp_local,
                headers={**_headers("alice"), "Content-Type": mp_local_ct},
            )
            assert r.status_code == 200, r.text
            t_local = db.track(r.json()["track_id"])
            assert t_local is not None and t_local["node"].startswith("browser:")
            p_local = audio.track_paths("alice", t_local["id"], t_local["filename"])
            assert p_local["cover"].is_file()
            assert not p_local["flac"].with_suffix(".lrc").exists()
            assert calls["paint"] == 0 and calls["align"] == 0 and calls["ask_maestro"] == 0

            # Uploaded browser art + LRC are kept as-is.
            st.upcoming.clear()
            st.backoff_until = 0
            r = client.post(
                "/api/browser-worker/claim",
                json={"worker_id": "bw_alice_local", "supports_compose": True, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            lj2 = r.json()["job"]
            assert lj2 is not None and lj2["kind"] == "compose"
            r = client.post(
                f"/api/browser-worker/jobs/{lj2['id']}/composed",
                json={"worker_id": "bw_alice_local", "content": raw_llm, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            rj2 = r.json()["job"]
            mp_full, mp_full_ct = encode_multipart(
                fields={"worker_id": "bw_alice_local", "lrc": sample_lrc, "align_model": browser_worker.BROWSER_ALIGN_ENGINE},
                files={
                    "audio": ("track.wav", "audio/wav", make_float32_wav(seconds=1.0)),
                    "cover": ("cover.png", "image/png", make_test_png(256)),
                },
            )
            r = client.post(
                f"/api/browser-worker/jobs/{rj2['id']}/upload",
                content=mp_full,
                headers={**_headers("alice"), "Content-Type": mp_full_ct},
            )
            assert r.status_code == 200, r.text
            t_full = db.track(r.json()["track_id"])
            p_full = audio.track_paths("alice", t_full["id"], t_full["filename"])
            assert p_full["flac"].with_suffix(".lrc").is_file()
            assert FLAC(p_full["flac"]).get("COVER_ENGINE") == [browser_worker.BROWSER_ART_ENGINE]
            assert calls["paint"] == 0 and calls["align"] == 0

            # 100% Local with Stage 1 off: local stand-in plan, never the cluster composer.
            st.prompts.clear()
            st.upcoming.clear()
            st.backoff_until = 0
            r = client.post(
                "/api/browser-worker/claim",
                json={"worker_id": "bw_alice_local", "supports_compose": False, "supports_art": True, "supports_align": True},
                headers=_headers("alice"),
            )
            lj3 = r.json()["job"]
            assert lj3 is not None and lj3["kind"] == "render", lj3
            assert calls["ask_maestro"] == 0
            client.post(
                f"/api/browser-worker/jobs/{lj3['id']}/fail",
                json={"worker_id": "bw_alice_local", "error": "test cleanup"},
                headers=_headers("alice"),
            )

            # Turning 100% Local off (heartbeat) restores normal cluster priority.
            r = client.post(
                "/api/browser-worker/heartbeat",
                json={"worker_id": "bw_alice_local", "local_only": False},
                headers=_headers("alice"),
            )
            assert r.status_code == 200 and r.json()["worker"]["local_only"] is False
            assert not c.user_local_only("alice")
            st.backoff_until = 0
            r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_local"}, headers=_headers("alice"))
            assert r.status_code == 200 and r.json()["job"] is None, "browser should defer to the online studio again"
            client.post("/api/browser-worker/unregister", json={"worker_id": "bw_alice_local"}, headers=_headers("alice"))
            studio.healthy = False
            st.prompts.clear()
            st.inflight.clear()
            st.upcoming.clear()
        finally:
            scheduler.asyncio.create_task = real_create_task
            for k, v in orig.items():
                setattr(c, k, v)

        # 14. Browser LRC arrives CRLF-normalized by multipart/form-data: it must still be saved (regression: 500 "LRC sidecar missing")
        client.post("/api/browser-worker/unregister", json={"worker_id": "bw_alice_3stage"}, headers=_headers("alice"))
        client.post(
            "/api/browser-worker/register",
            json={"worker_id": "bw_alice_crlf", "capabilities": ["compose", "render_audio", "render_art", "align_lyrics"]},
            headers=_headers("alice"),
        )
        st.prompts.clear()
        st.upcoming.clear()
        st.inflight.clear()
        st.backoff_until = 0
        st.prompts.append({
            "title": "Carriage Return Song", "genre": "Folk", "mood": "Cozy",
            "caption": "Warm acoustic folk with fingerpicked guitar and soft vocals, 90 BPM",
            "lyrics": "[Verse 1]\nCopper lanterns on the porch tonight\nRain taps gentle on the window pane",
            "instrumental": False, "hue": 30, "epoch": st.epoch, "composer": "Maestro",
        })
        r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_crlf"}, headers=_headers("alice"))
        cj = r.json()["job"]
        assert cj is not None and cj["kind"] == "render", cj
        crlf_lrc = sample_lrc.replace("\r\n", "\n").replace("\n", "\r\n")
        assert "\r\n" in crlf_lrc
        mp_crlf, mp_crlf_ct = encode_multipart(
            fields={"worker_id": "bw_alice_crlf", "lrc": crlf_lrc, "align_model": browser_worker.BROWSER_ALIGN_ENGINE},
            files={"audio": ("track.wav", "audio/wav", make_float32_wav(seconds=1.0))},
        )
        r = client.post(
            f"/api/browser-worker/jobs/{cj['id']}/upload",
            content=mp_crlf,
            headers={**_headers("alice"), "Content-Type": mp_crlf_ct},
        )
        assert r.status_code == 200, r.text
        t_crlf = db.track(r.json()["track_id"])
        p_crlf = audio.track_paths("alice", t_crlf["id"], t_crlf["filename"])
        side = p_crlf["flac"].with_suffix(".lrc")
        assert side.is_file()
        assert b"\r" not in side.read_bytes()
        assert "[00:00.10] Copper lanterns on the porch tonight" in side.read_text(encoding="utf-8")
        assert ID3(p_crlf["mp3"]).getall("SYLT")
        client.post("/api/browser-worker/unregister", json={"worker_id": "bw_alice_crlf"}, headers=_headers("alice"))
        st.prompts.clear()
        st.upcoming.clear()

        # 15. Dynamic duration: song_seconds == 0 -> natural length from the song (never stuck at 60 s);
        #     song_seconds > 0 -> exactly that length (capped at 240 s).
        vocal = {
            "title": "Long Road Home", "caption": "Warm indie folk with fingerpicked guitar, soft vocals, 92 BPM",
            "lyrics": "\n\n".join(
                f"[{tag}]\n" + "\n".join(f"Walking down the long road home tonight number {i}" for i in range(6))
                for tag in ("Verse 1", "Chorus", "Verse 2", "Chorus", "Bridge", "Final Chorus", "Outro")
            ),
            "instrumental": False,
        }
        short_vocal = {"title": "Tiny", "caption": "Pop, 120 BPM", "lyrics": "[Verse 1]\nHello there my friend", "instrumental": False}
        instr = {"title": "Drift", "caption": "Ambient instrumental, no vocals, 70 BPM",
                 "lyrics": "[Intro]\n\n[Theme A]\n\n[Theme B]\n\n[Outro]", "instrumental": True}
        assert tuning.get("song_seconds") == 0
        d_vocal = browser_worker.browser_song_seconds(vocal, 12345, 0)
        assert 150 <= d_vocal <= 240, d_vocal
        assert browser_worker.browser_song_seconds(short_vocal, 1, 0) >= 100
        d_instr = browser_worker.browser_song_seconds(instr, 99, 0)
        assert 90 <= d_instr <= 200, d_instr
        assert browser_worker.browser_song_seconds(vocal, 12345, 0) == d_vocal   # deterministic per seed
        spread = {browser_worker.browser_song_seconds(vocal, sd, 0) for sd in range(40)}
        assert len(spread) >= 5, spread   # natural variation across songs
        assert browser_worker.browser_song_seconds(vocal, 5, 150) == 150
        assert browser_worker.browser_song_seconds(vocal, 5, 300) == 240

        client.post(
            "/api/browser-worker/register",
            json={"worker_id": "bw_alice_dur", "capabilities": ["render_audio"]},
            headers=_headers("alice"),
        )
        try:
            for dial, check in ((0, lambda d: 100 <= d <= 240 and d != 60), (150, lambda d: d == 150)):
                tuning.set_many({"song_seconds": dial})
                st.prompts.clear()
                st.upcoming.clear()
                st.inflight.clear()
                st.backoff_until = 0
                st.prompts.append({**vocal, "genre": "Indie", "mood": "Cozy", "hue": 20, "epoch": st.epoch, "composer": "Maestro"})
                r = client.post("/api/browser-worker/claim", json={"worker_id": "bw_alice_dur"}, headers=_headers("alice"))
                dj = r.json()["job"]
                assert dj is not None and dj["kind"] == "render", dj
                assert check(dj["audio_duration"]), (dial, dj["audio_duration"])
                client.post(
                    f"/api/browser-worker/jobs/{dj['id']}/fail",
                    json={"worker_id": "bw_alice_dur", "error": "test cleanup"},
                    headers=_headers("alice"),
                )
        finally:
            tuning.set_many({"song_seconds": 0})
            client.post("/api/browser-worker/unregister", json={"worker_id": "bw_alice_dur"}, headers=_headers("alice"))
            st.prompts.clear()
            st.inflight.clear()
            st.backoff_until = 0

    print("browser_worker ok")


def test_browser_worker():
    run_all()


if __name__ == "__main__":
    run_all()
