"""CI smoke test: make a short tone, run it through the real finishing pipeline, verify every tag."""
import json, os, pathlib, subprocess, sys, tempfile, time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(tmp)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import audio  # noqa: E402

raw = tmp / "tone.flac"
subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-ac", "2", "-ar", "48000", str(raw)], check=True)
prompt = json.dumps({"caption": "test caption", "lyrics": "[Verse]\nla la la", "composer": "Maestro"})
t = {"id": "smoketest01", "user": "ci-user", "artist": "ci-user", "title": "Smoke Signal", "genre": "Test", "mood": "calm",
     "caption": "test caption", "lyrics": "[Verse]\nla la la", "instrumental": False, "prompt": prompt, "node": "ci",
     "composer": "Maestro", "seconds": 3, "gen_seconds": 1, "bpm": 100, "keyscale": "C major", "seed": 1, "hue": 20,
     "created": time.time()}
p = audio.finish(raw.read_bytes(), t)
for f in ("mp3", "flac"):
    tags = audio.read_tags(p[f])
    assert tags["title"] == "Smoke Signal" and tags["artist"] == "ci-user", tags
    assert tags["prompt"] == prompt, tags
    assert "la la la" in tags["lyrics"], tags
print("smoke ok")
