"""Waveform sidecar: finish() writes peaks, the API serves them, a missing sidecar is filled on demand."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(tmp)
os.environ["RADIO_DEV_USER"] = "ada"
os.environ["RADIO_NODES"] = ""
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import audio, db  # noqa: E402
from app.main import app  # noqa: E402

raw = tmp / "tone.flac"
subprocess.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ac", "2", "-ar", "48000", str(raw)],
    check=True,
)
prompt = json.dumps({"caption": "test caption", "lyrics": "[Verse]\nla la la", "composer": "Maestro"})
t = {
    "id": "wavepeak0001", "user": "ada", "artist": "ada", "title": "Wave Peak", "genre": "Test", "mood": "calm",
    "caption": "test caption", "lyrics": "[Verse]\nla la la", "instrumental": False, "prompt": prompt, "node": "ci",
    "composer": "Maestro", "seconds": 2, "gen_seconds": 1, "bpm": 100, "keyscale": "C major", "seed": 1, "hue": 20,
    "created": time.time(),
}
db.ensure_user("ada", "Ada")
p = audio.finish(raw.read_bytes(), t)
db.ex(
    "INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,filename) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    t["id"], t["user"], t["title"], t["genre"], t["mood"], t["caption"], t["lyrics"], 0, prompt, "ci",
    t["composer"], 2, 1, 100, "C major", 1, 20, t["created"], t["filename"],
)

side = audio.peaks_path(t["user"], t["id"], t.get("filename"))
assert side.is_file(), "finish() should write a peaks sidecar"
peaks = json.loads(side.read_text(encoding="utf-8"))
assert isinstance(peaks, list) and len(peaks) == audio.PEAKS_N, peaks
assert all(isinstance(x, (int, float)) and 0 <= x <= 1 for x in peaks), peaks
assert max(peaks) > 0.5, peaks

# Older songs without a sidecar get one on first request, without touching playback.
side.unlink()
assert not side.exists()
filled = audio.ensure_peaks(t["user"], t["id"], t.get("filename"))
assert len(filled) == audio.PEAKS_N and side.is_file()

with TestClient(app) as client:
    r = client.get("/api/tracks/" + t["id"] + "/peaks")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == t["id"] and len(body["peaks"]) == audio.PEAKS_N
    assert client.get("/api/tracks/" + t["id"] + "/peaks", headers={"Remote-User": "mallory"}).status_code == 404
print("waveform ok")
