"""Lyric safeguards: clean characters, multi-line [Section] layout, capitalized line starts, lenient JSON parsing."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("RADIO_DATA", tempfile.mkdtemp())
from app import lyricfix, maestro, scheduler

N = lyricfix.normalize_lyrics
S = {"vocals": True, "genres": []}
CAP = "An upbeat synth pop song with a bright female vocal and driving drums."
FENCE = chr(96) * 3

# --- real patterns found in the library audit ---
# Paper Lanterns / Midnight Coffee: a literal backslash-n glued a section tag to the next sung line
assert N("[Verse 2 - Guitar and Bass]\\nWind might blow, rain might fall\nBut we will not let it stall") == \
    "[Verse 2 - Guitar and Bass]\nWind might blow, rain might fall\nBut we will not let it stall"
# double-escaped line breaks
assert N("[Verse 1]\\\\nline one\\\\nline two\\\\n\\\\n[Chorus]\\\\nhook") == "[Verse 1]\nLine one\nLine two\n\n[Chorus]\nHook"
# Homelab Heist: section tags missing their closing bracket (in the stored prompt)
assert N("[Verse 1\nI bought the GPU\n\n[Pre-Chorus\nThe cloud said\n\n[Chorus\nOh") == \
    "[Verse 1]\nI bought the GPU\n\n[Pre-Chorus]\nThe cloud said\n\n[Chorus]\nOh"
# Neon Dreams: a stray carriage return
assert N("[Verse 2 - Driving Beat]\r\nRewind the tape") == "[Verse 2 - Driving Beat]\nRewind the tape"
# Alexa Took Our Jobs, Arthur's Floor is Lava, Sunbeam Hold...: lowercase line starts and a lowercase name
assert N("[Verse 1]\nI used to wake up early, coffee in my hand\npunch the clock at nine\n\n[Verse 3]\n\"your call is important\" on rewind") == \
    "[Verse 1]\nI used to wake up early, coffee in my hand\nPunch the clock at nine\n\n[Verse 3]\n\"Your call is important\" on rewind"
assert N("[Verse 1]\njackie set the gym up high\ni think i'll stay, i'd go, i've seen it") == \
    "[Verse 1]\nJackie set the gym up high\nI think I'll stay, I'd go, I've seen it"
# invisible / control characters and zero-width spaces
assert N("[Verse 1]\nNeon\u200b dreams\x00 in purple\ufeff haze\nLine two\nLine three") == "[Verse 1]\nNeon dreams in purple haze\nLine two\nLine three"
# section tag case
assert N("[verse 1]\nA line\n\n[CHORUS]\nB line\n\n[pre-chorus]\nC line\n\n[Pre-chorus]\nD") == \
    "[Verse 1]\nA line\n\n[Chorus]\nB line\n\n[Pre-Chorus]\nC line\n\n[Pre-Chorus]\nD"
assert N("[FINAL CHORUS - Full Band]\nHook") == "[Final Chorus - Full Band]\nHook"
# ALL CAPS lines become sentence case, acronyms stay
assert N("[Chorus]\nHELLO WORLD, IT'S ME\nDJ IS ON TV OK\nVLOOKUP!") == "[Chorus]\nHello world, it's me\nDJ is on TV OK\nVLOOKUP!"
# collapsed one-line "sausage" lyrics are split back into lines
assert N("[Verse 1] / line one / line two / line three / [Chorus] / hook one / hook two") == \
    "[Verse 1]\nLine one\nLine two\nLine three\n\n[Chorus]\nHook one\nHook two"
assert N("[Verse 1] The moon is rising over the sea. I walk along the shore alone tonight. The wind is cold. [Chorus] Hold on to the light. Stay with me. We are not alone.") == \
    "[Verse 1]\nThe moon is rising over the sea.\nI walk along the shore alone tonight.\nThe wind is cold.\n\n[Chorus]\nHold on to the light.\nStay with me.\nWe are not alone."
assert lyricfix.is_collapsed("[Verse 1] " + "one long run of words with no line breaks at all " * 4)
assert not lyricfix.is_collapsed(N("[Verse 1]\nOne\nTwo\n\n[Chorus]\nThree"))
# idempotent, and good lyrics are left alone
good_l = "[Verse 1 - Soft]\nRain taps hard on the window pane\nThe city sleeps, I'm here alone again\n\n[Chorus]\nNeon rain is falling down\n\n[Outro - Fade]\nStill"
assert N(good_l) == good_l and N(N(good_l)) == good_l
# proper nouns, acronyms and artistic mid-line lowercase after an ellipsis survive
keep = "[Bridge]\nJust love... and a little bit of funk...\nTSO style in the breakroom air\nGrok's in the cloud"
assert N(keep) == keep
# instrumentals: tags only
assert N("[intro]\n\n[theme a]\n\n[outro - fade]", instrumental=True) == "[Intro]\n\n[Theme A]\n\n[Outro - fade]"
print("normalize_lyrics ok")

# --- synced LRC: timestamps never move, literal \n split keeps the same timestamp, capitalization follows the lyrics ---
lyr = N("[Verse 1]\npunch the clock at nine\n\n[Verse 2 - Guitar]\nwind might blow")
lrc = "[ti:X]\n[00:13.60] punch the clock at nine\n[01:20.48] [Verse 2 - Guitar]\\nwind might blow\n[01:25.44]\n"
assert lyricfix.normalize_lrc(lrc, lyr) == \
    "[ti:X]\n[00:13.60] Punch the clock at nine\n[01:20.48] [Verse 2 - Guitar]\n[01:20.48] Wind might blow\n[01:25.44]\n"
assert lyricfix.normalize_lrc(lyricfix.normalize_lrc(lrc, lyr), lyr) == lyricfix.normalize_lrc(lrc, lyr)
print("normalize_lrc ok")

# --- separator / escape artifacts between lyric clauses (Eagles Over Valley Forge: a literal backslash-equals
# glued two chorus lines together and reached the library, the LRC and the audio tags) ---
BS = chr(92)
assert N("[Chorus - Strings Enter]\nEagles over Valley Forge they circle round and round" + BS + "=riding every current that could ever hold them up\nSame wind") == \
    "[Chorus - Strings Enter]\nEagles over Valley Forge they circle round and round\nRiding every current that could ever hold them up\nSame wind"
for sep in (BS + "=", BS + "/", "=" + BS, "/" + BS, BS, "/=", "=/", "==", " " + BS + "= ", " = "):
    got = N("[Chorus]\nThey circle round and round" + sep + "riding every current\nSame wind\nLast line")
    assert got == "[Chorus]\nThey circle round and round\nRiding every current\nSame wind\nLast line", (sep, got)
# ordinary text is left alone: a slash inside a word, a plus sign, apostrophes, hyphens
keep2 = "[Verse 1]\nYou and/or me, 24/7\nCtrl+Z won't save us now\nIt's a well-known fact"
assert N(keep2) == keep2, N(keep2)
# an underscore glued between two words is a slipped space; code-like brackets are dropped from sung lines
assert N("[Verse 2]\nHe's eating bland_salad alone at his desk\nLine {two} <three>\nLine four") == \
    "[Verse 2]\nHe's eating bland salad alone at his desk\nLine two three\nLine four"
assert N(N("[Chorus]\nRound and round" + BS + "=riding")) == N("[Chorus]\nRound and round" + BS + "=riding")
# synced LRC: the glued line is split, both halves keep that line's timestamp, capitalization follows the lyrics
lyr = N("[Chorus]\nEagles over Valley Forge they circle round and round" + BS + "=riding every current")
lrc = "[ti:X]\n[00:41.24] Eagles over Valley Forge they circle round and round" + BS + "=riding every current\n"
assert lyricfix.normalize_lrc(lrc, lyr) == \
    "[ti:X]\n[00:41.24] Eagles over Valley Forge they circle round and round\n[00:41.24] Riding every current\n", lyricfix.normalize_lrc(lrc, lyr)
print("separator artifacts ok")

# --- lenient JSON parsing of Maestro replies: never lose the line breaks ---
lyr = "[Verse 1]\nLine one\nLine two\n\n[Chorus]\nHook line\nHook two"
good = json.dumps({"tracks": [{"title": "T", "caption": CAP, "lyrics": lyr}]})
want = lyr
cases = {
    "good": good,
    "raw newlines inside the string": good.replace("\\n", "\n"),
    "raw tabs inside the string": good.replace("Line two", "Line\ttwo"),
    "trailing comma": good[:-1] + ",}",
    "curly quote delimiters": good.replace(chr(34), chr(0x201C)),
    "cut off at the end": good[:-4],
    "code fence": FENCE + "json\n" + good + "\n" + FENCE,
}
for name, c in cases.items():
    specs, _ = maestro.parse(c, S)
    assert specs, name
    got = specs[0]["lyrics"]
    assert got.count("\n") >= 5, (name, got)
    if name != "raw tabs inside the string":
        assert got == want, (name, got)
# an invalid backslash escape (\=) inside the lyrics string used to throw the whole reply away
for label, raw in (("double escaped", good.replace("Line one", "round and round" + BS + BS + "=riding every current")),
                   ("single backslash", good.replace("Line one", "round and round" + BS + "=riding every current"))):
    specs, _ = maestro.parse(raw, S)
    assert specs and specs[0]["lyrics"] == "[Verse 1]\nRound and round\nRiding every current\nLine two\n\n[Chorus]\nHook line\nHook two", (label, specs)
    print("invalid escape ok:", label)
# unescaped quotes inside lyrics: repaired or rejected, never collapsed into one line
q = good.replace("Line one", 'she said "hi"')
try:
    specs, _ = maestro.parse(q, S)
    assert not specs or specs[0]["lyrics"].count("\n") >= 4, specs
except json.JSONDecodeError:
    pass
print("lenient JSON parse ok:", ", ".join(cases))

# --- every plan path goes through normalize(): Maestro plans are capitalized and clean ---
n = maestro.normalize({"title": "T", "caption": CAP, "lyrics": "[verse 1]\\npunch the clock\nnow there's a cylinder\nshe says hi\n\n[chorus]\nALEXA TOOK OUR JOBS"}, S)
assert n["lyrics"] == "[Verse 1]\nPunch the clock\nNow there's a cylinder\nShe says hi\n\n[Chorus]\nAlexa took our jobs", n["lyrics"]
# final gate before render/align/save
sp = {"title": "T", "lyrics": "punch the clock\ni know", "instrumental": False}
scheduler.guard_lyrics(sp)
assert sp["lyrics"] == "Punch the clock\nI know", sp
assert "sentence case" in maestro.SYSTEM and "capital letter" in maestro.SYSTEM
print("plan paths and final gate ok")
