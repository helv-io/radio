"""Local development: seed a few tracks from a sample FLAC so the UI has something to show."""
import json, sys, time, uuid, pathlib, os
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import audio, db
raw = pathlib.Path(sys.argv[1]).read_bytes()
user = os.environ.get("RADIO_DEV_USER", "helvio")
db.ensure_user(user, "Helvio Pedreschi")
songs = [
 ("Tea Gone Cold", "Bedroom pop", "cozy", 28, "Warm lo-fi bedroom pop, soft female vocal, dusty drums, mellow Rhodes, cozy late-night mood, 84 BPM", "[Verse 1 - Soft Female Vocal, Rhodes]\nTea gone cold beside the window\nCity humming soft and slow\n\n[Chorus - Stacked Harmonies]\nStay a while, the night is kind\nLeave the noisy world behind\n", 0),
 ("Saltwater Postcards", "Bossa nova", "sunny", 165, "Gentle bossa nova, nylon guitar, brushed drums, soft flute, warm male vocal, 118 BPM", "[Verse 1]\nPostcards from the shoreline\nInk run by the tide\n\n[Chorus]\nCarry me home on a saltwater song\n", 1),
 ("Lanterns Over Schuylkill", "Ambient", "dreamy", 210, "Soft ambient electronica, glowing pads, plucked arpeggios, instrumental, no vocals, 70 BPM", "[Intro]\n\n[Theme A]\n\n[Outro]", 0),
]
for title, genre, mood, hue, cap, lyr, rating in songs:
    tid = uuid.uuid4().hex[:12]
    inst = "instrumental" in cap
    prompt = json.dumps({"title": title, "genre": genre, "mood": mood, "caption": cap, "lyrics": lyr, "instrumental": inst,
        "composer": "Maestro Gpu", "listener_brief": "Listener: helvio. Genre picked: none.",
        "ace": {"engine": "ACE Music V1 Flash", "node": "cpu", "seed": 42, "plan": {"bpm": 96, "keyscale": "D major", "timesignature": 4}, "gen_seconds": 41.2}}, indent=1)
    t = {"id": tid, "user": user, "artist": user, "title": title, "genre": genre, "mood": mood, "caption": cap, "lyrics": lyr,
         "instrumental": inst, "prompt": prompt, "node": "cpu", "composer": "Maestro Gpu", "seconds": 33.0,
         "gen_seconds": 41.2, "bpm": 96, "keyscale": "D major", "seed": 42, "hue": hue, "created": time.time()}
    audio.finish(raw, t)
    db.ex("INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,rating) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          tid, user, title, t["filename"], genre, mood, cap, lyr, int(inst), prompt, "cpu", t["composer"], 33.0, 41.2, 96, "D major", 42, hue, t["created"], rating)
    print("seeded", tid, title)
