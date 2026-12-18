"""Unit and integration tests for safe meaningful filenames, per-author uniqueness, and backfill."""
import asyncio
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(tmp)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from mutagen.flac import FLAC  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402
from app import audio, backfill_filenames, db, filenames, scheduler  # noqa: E402

# ---- 1. Safe filename sanitization ----
assert filenames.track_stem("Midnight Velvet") == "midnight-velvet"
assert filenames.track_stem("Scolopendra’s Descent") == "scolopendras-descent"
assert filenames.track_stem("Grok’s Gasket Grease") == "groks-gasket-grease"
assert filenames.track_stem("Café São Paulo — Über & Rock") == "cafe-sao-paulo-uber-and-rock"
assert filenames.track_stem("Straße / Æther / Łódź / Øresund") == "strasse-aether-lodz-oresund"
assert filenames.track_stem("../../etc/passwd") == "etc-passwd"
assert filenames.track_stem('bad:name*with?"chars<>/\\|') == "bad-name-with-chars"
assert filenames.track_stem("  ...leading and trailing...  ") == "leading-and-trailing"
assert filenames.track_stem("🎵🔥✨") == "untitled"
assert filenames.track_stem("") == "untitled"
assert filenames.track_stem("CON") == "con-track"
assert filenames.track_stem("aux") == "aux-track"
assert filenames.track_stem("COM1") == "com1-track"
assert filenames.track_stem("LPT9") == "lpt9-track"
long_title = " ".join(["symphony"] * 20)
long_stem = filenames.track_stem(long_title)
assert len(long_stem) <= 80 and not long_stem.endswith("-") and long_stem.startswith("symphony-symphony"), long_stem

# Download filenames and Content-Disposition
assert filenames.download_filename("Grok’s Gasket Grease", "helvio", "mp3") == "helvio-groks-gasket-grease.mp3"
assert filenames.download_filename("Grok’s Gasket Grease", None, "flac") == "groks-gasket-grease.flac"
cd = filenames.content_disposition("helvio-groks-gasket-grease.mp3")
assert 'filename="helvio-groks-gasket-grease.mp3"' in cd and "filename*=UTF-8''helvio-groks-gasket-grease.mp3" in cd

# ---- 2. Disambiguation ----
taken = {"window-light", "window-light-2"}
t_new, s_new = filenames.disambiguate_title("Window Light", taken)
assert t_new == "Window Light (3)" and s_new == "window-light-3", (t_new, s_new)
print("sanitize ok")

# ---- 3. DB unique constraint per author (and same title allowed across authors) ----
db.conn()
db.ensure_user("ada")
db.ensure_user("bob")

def insert_track(tid: str, user: str, title: str, filename: str, created: float):
    db.ex(
        """INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,
           node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        tid, user, title, filename, "Jazz", "Cozy", "cap", "[Verse]\nhello", 0,
        json.dumps({"title": title}), "n", "Maestro", 30.0, 2.0, 90, "C major", 1, 20, created,
    )

insert_track("t-ada-1", "ada", "Window Light", "window-light", 1000.0)
# Same title for a different author is allowed
insert_track("t-bob-1", "bob", "Window Light", "window-light", 1001.0)
# Same normalized filename for the same author MUST be rejected by SQLite UNIQUE index
try:
    insert_track("t-ada-dup", "ada", "window light!", "window-light", 1002.0)
    raise AssertionError("Expected IntegrityError for duplicate (user, filename)")
except sqlite3.IntegrityError:
    pass
print("db unique ok")

# ---- 4. Scheduler dedupe_titles enforces normalized filename uniqueness ----
cl = scheduler.Cluster()
specs = [
    {"title": "WINDOW   LIGHT!", "genre": "Jazz", "caption": "warm keys", "lyrics": ""},
    {"title": "Window Light (Reprise)", "genre": "Jazz", "caption": "warm keys", "lyrics": ""},
    {"title": "Window Light (Reprise)", "genre": "Jazz", "caption": "warm keys", "lyrics": ""},
]
out = asyncio.run(cl.dedupe_titles("ada", specs, comp=None))
stems = [filenames.track_stem(s["title"]) for s in out]
assert "window-light" not in stems, stems
assert len(set(stems)) == len(stems), stems
print("dedupe ok")

# ---- 5. Backfill migration: legacy <id>.* files, historical duplicates, tag update, idempotency ----
raw = tmp / "tone.flac"
subprocess.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ac", "2", "-ar", "48000", str(raw)],
    check=True,
)
mig_dir = tmp / "mig"
mig_dir.mkdir()
old_data = os.environ["RADIO_DATA"]
# Build a legacy DB (no filename column) with duplicates for ada + same title for bob
mig_db = mig_dir / "radio.db"
con = sqlite3.connect(mig_db)
con.executescript("""
CREATE TABLE tracks (
  id TEXT PRIMARY KEY, user TEXT NOT NULL, title TEXT NOT NULL, genre TEXT, mood TEXT,
  caption TEXT NOT NULL, lyrics TEXT NOT NULL DEFAULT '', instrumental INTEGER NOT NULL DEFAULT 0,
  prompt TEXT NOT NULL, node TEXT, composer TEXT, seconds REAL, gen_seconds REAL,
  bpm INTEGER, keyscale TEXT, seed INTEGER, hue INTEGER, created REAL NOT NULL,
  plays INTEGER NOT NULL DEFAULT 0, rating INTEGER NOT NULL DEFAULT 0
);
""")

def make_legacy_track(tid: str, user: str, title: str, created: float, with_lrc: bool = True):
    d = mig_dir / "tracks" / user
    d.mkdir(parents=True, exist_ok=True)
    # Use audio.finish on a temporary stem == tid by setting filename=tid
    p_flac = d / f"{tid}.flac"
    p_mp3 = d / f"{tid}.mp3"
    p_png = d / f"{tid}.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-c:a", "flac", str(p_flac)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-c:a", "libmp3lame", "-b:a", "128k", str(p_mp3)], check=True)
    p_png.write_bytes(audio.cover_png(20, 1, size=64))
    tdict = {
        "id": tid, "user": user, "artist": user, "title": title, "genre": "Lo-Fi", "mood": "Cozy",
        "caption": "cap", "lyrics": "[Verse]\nhi", "instrumental": False,
        "prompt": json.dumps({"title": title}), "created": created, "hue": 20, "seed": 1,
    }
    audio.tag({"flac": p_flac, "mp3": p_mp3, "cover": p_png}, tdict, p_png.read_bytes())
    if with_lrc:
        (d / f"{tid}.lrc").write_text("[00:00.50] hi\n", encoding="utf-8")
    con.execute(
        "INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (tid, user, title, "Lo-Fi", "Cozy", "cap", "[Verse]\nhi", 0, json.dumps({"title": title}), created),
    )

make_legacy_track("aaaa11111111", "ada", "Window Light", 100.0)
make_legacy_track("bbbb22222222", "ada", "Window Light", 200.0)
make_legacy_track("cccc33333333", "ada", "Grok’s Gasket Grease", 300.0, with_lrc=False)
make_legacy_track("dddd44444444", "bob", "Window Light", 150.0)
con.commit()
con.close()

# Dry run touches nothing
dry = backfill_filenames.run(apply=False, backup=False, data_dir=mig_dir)
assert dry["scanned"] == 4 and dry["tracks_updated"] == 4 and len(dry["disambiguated"]) == 1, dry
assert (mig_dir / "tracks" / "ada" / "aaaa11111111.mp3").is_file()

# Apply migration
res = backfill_filenames.run(apply=True, backup=False, data_dir=mig_dir)
assert res["scanned"] == 4 and res["tracks_updated"] == 4 and res["files_renamed"] == 15, res
assert len(res["disambiguated"]) == 1 and res["disambiguated"][0]["new_title"] == "Window Light (2)"
assert (mig_dir / "tracks" / "ada" / "window-light.mp3").is_file()
assert (mig_dir / "tracks" / "ada" / "window-light.lrc").is_file()
assert (mig_dir / "tracks" / "ada" / "window-light-2.flac").is_file()
assert (mig_dir / "tracks" / "ada" / "groks-gasket-grease.mp3").is_file()
assert (mig_dir / "tracks" / "bob" / "window-light.mp3").is_file()
assert not (mig_dir / "tracks" / "ada" / "aaaa11111111.mp3").exists()
# Disambiguated audio files were retagged with the new title
assert FLAC(mig_dir / "tracks" / "ada" / "window-light-2.flac")["TITLE"] == ["Window Light (2)"]
assert str(ID3(mig_dir / "tracks" / "ada" / "window-light-2.mp3")["TIT2"]) == "Window Light (2)"

# Idempotency: second run does nothing
res2 = backfill_filenames.run(apply=True, backup=False, data_dir=mig_dir)
assert res2["tracks_updated"] == 0 and res2["files_renamed"] == 0 and not res2["disambiguated"], res2
print("backfill ok")
