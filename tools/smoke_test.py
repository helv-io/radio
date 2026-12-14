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

# AI cover path: a worker-made PNG (768 px) is normalised to 1000 px and embedded in both files.
import io  # noqa: E402
from PIL import Image  # noqa: E402
from mutagen.flac import FLAC  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402
from app import art  # noqa: E402
assert "text" not in art.clean_scene("a poster with text on a sign, soft texture").split(), art.clean_scene("x")
assert "texture" in art.clean_scene("soft texture")
pr = art.prompt({"title": "Golden Hour", "genre": "Dream Pop", "mood": "warm", "hue": 35}, "a sunlit window")
assert pr.startswith("a sunlit window") and "album" not in pr.lower(), pr
buf = io.BytesIO(); Image.new("RGB", (768, 768), (200, 120, 80)).save(buf, "PNG")
cover = art.normalize(buf.getvalue())
assert Image.open(io.BytesIO(cover)).size == (1000, 1000)
t2 = dict(t, id="smoketest02", cover_prompt=pr, cover_engine=art.ENGINE)
p2 = audio.finish(raw.read_bytes(), t2, cover)
assert p2["cover"].read_bytes() == cover
assert FLAC(p2["flac"]).pictures[0].data == cover
assert ID3(p2["mp3"]).getall("APIC")[0].data == cover
assert FLAC(p2["flac"])["COVER_PROMPT"][0] == pr
print("art ok")
