"""maestro.normalize keeps songs whose lyrics come back as a JSON list or object, in the [Section] format."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("RADIO_DATA", tempfile.mkdtemp())
from app import maestro

S = {"vocals": True, "genres": []}
CAP = "An upbeat synth pop song with a bright female vocal and driving drums."
want = "[Verse 1]\nline one\nline two\n\n[Chorus]\nhook one\nhook two"
cases = {
    "string": want,
    "lines": ["[Verse 1]", "line one", "line two", "", "[Chorus]", "hook one", "hook two"],
    "lines without blanks": ["[Verse 1]", "line one", "line two", "[Chorus]", "hook one", "hook two"],
    "sections": ["[Verse 1]\nline one\nline two", "[Chorus]\nhook one\nhook two"],
    "object": {"Verse 1": ["line one", "line two"], "[Chorus]": "hook one\nhook two"},
}
for name, lyr in cases.items():
    n = maestro.normalize({"title": "Neon Rain", "genre": "Synthwave Pop", "caption": CAP, "lyrics": lyr}, S)
    assert n, name
    assert n["lyrics"] == want, (name, n["lyrics"])
assert maestro.normalize({"title": "x", "caption": CAP, "lyrics": ["[Verse 1]", "[Chorus]"]}, S) is None
print("maestro lyrics normalize ok:", ", ".join(cases))
