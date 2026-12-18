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
assert p["mp3"].name == "smoke-signal.mp3" and p["flac"].name == "smoke-signal.flac" and p["cover"].name == "smoke-signal.png", p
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
t2 = dict(t, id="smoketest02", title="Smoke Signal Art", filename="", cover_prompt=pr, cover_engine=art.ENGINE)
p2 = audio.finish(raw.read_bytes(), t2, cover)
assert p2["cover"].read_bytes() == cover
assert FLAC(p2["flac"]).pictures[0].data == cover
assert ID3(p2["mp3"]).getall("APIC")[0].data == cover
assert FLAC(p2["flac"])["COVER_PROMPT"][0] == pr
print("art ok")

# A vocal render that arrives with LRC gets a sidecar plus embedded SYLT / Vorbis LYRICS.
lrc = "[ti:Smoke Signal]\n[ar:ci-user]\n[by:Maestro]\n[00:00.50] la la la\n[00:01.25] again\n"
assert audio.parse_lrc("[length:0:03]\n[offset:+1000]\n[00:00.50][00:02.00] hello\n") == [(1500, "hello"), (3000, "hello")]
t3 = dict(t, id="smoketest03", title="Smoke Signal Synced", filename="")
p3 = audio.finish(raw.read_bytes(), t3, None, lrc)
assert p3["mp3"].name == "smoke-signal-synced.mp3", p3
assert audio.lrc_path("ci-user", "smoketest03", t3["filename"]).read_text(encoding="utf-8") == lrc
assert FLAC(p3["flac"])["LYRICS"][0] == lrc
assert FLAC(p3["flac"])["UNSYNCEDLYRICS"][0] == t["lyrics"]
sylt = ID3(p3["mp3"]).getall("SYLT")[0]
assert sylt.lang == "eng" and sylt.format == 2 and sylt.type == 1
assert sylt.text == [("la la la", 500), ("again", 1250)]
assert ID3(p3["mp3"]).getall("USLT")[0].text == t["lyrics"]
assert "[00:" not in audio.read_tags(p3["flac"])["lyrics"]
assert not ID3(p["mp3"]).getall("SYLT")
ti = dict(t, id="smoketest04", title="Smoke Signal Instrumental", filename="", instrumental=True, lyrics="")
pi = audio.finish(raw.read_bytes(), ti, lrc_text=lrc)
assert pi["mp3"].name == "smoke-signal-instrumental.mp3", pi
assert not audio.lrc_path("ci-user", "smoketest04", ti["filename"]).exists()
assert not ID3(audio.track_paths("ci-user", "smoketest04", ti["filename"])["mp3"]).getall("SYLT")
print("lrc ok")
