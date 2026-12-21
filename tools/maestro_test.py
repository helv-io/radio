"""maestro.normalize keeps songs whose lyrics come back as a JSON list or object, in the [Section] format."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("RADIO_DATA", tempfile.mkdtemp())
from app import maestro

S = {"vocals": True, "genres": []}
CAP = "An upbeat synth pop song with a bright female vocal and driving drums."
want = "[Verse 1]\nLine one\nLine two\n\n[Chorus]\nHook one\nHook two"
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

# tidy_lyrics: broken [Section] notation -> house format, words untouched
T = maestro.tidy_lyrics
assert T("[Verse 1\nA\nB\n\n[Chorus\nC") == "[Verse 1]\nA\nB\n\n[Chorus]\nC"
assert T("Verse 1:\nA\n(Chorus)\nB\n**Bridge**\nC\nOutro]\nD") == "[Verse 1]\nA\n\n[Chorus]\nB\n\n[Bridge]\nC\n\n[Outro]\nD"
assert T("[Verse 1 - Soft] Rain taps\nShadows\n\n\n[Chorus]\n\nHook") == "[Verse 1 - Soft]\nRain taps\nShadows\n\n[Chorus]\nHook"
assert T("[Verse 2 - Guitar]\\nWind might blow") == "[Verse 2 - Guitar]\nWind might blow"
assert T("['[Verse 1]', 'a', '[Chorus]', 'c']") == "[Verse 1]\na\n\n[Chorus]\nc"
assert T("[Pre-chorus]\nx\n[chorus]\ny") == "[Pre-chorus]\nx\n\n[chorus]\ny"   # correct tags are left as written
assert T("just words\n\n\nmore words") == "just words\n\nmore words"
assert T(want) == want and T(T("Verse 1:\nA\n(Chorus)\nB")) == T("Verse 1:\nA\n(Chorus)\nB")
assert maestro.normalize({"title": "x", "caption": CAP, "lytics": "[Verse 1]\nline"}, S)["lyrics"] == "[Verse 1]\nLine"
from app import relyric
assert relyric.tidy_lrc("[ti:X]\n[00:01.00] (Chorus)\n[00:02.50] hook line\n[00:03.00][Chorus") == \
    "[ti:X]\n[00:01.00] [Chorus]\n[00:02.50] hook line\n[00:03.00] [Chorus]"
assert T("[Bridge - Instrumental Break]\n[Sax Solo, Mellow]\n\n[Chorus]\nhook\n[Laughs]\nOkay") == \
    "[Bridge - Instrumental Break]\n[Sax Solo, Mellow]\n\n[Chorus]\nhook\n[Laughs]\nOkay"
assert T("[Verse 1]\nla\n\n[Guitar Solo - Bright]\n\n[Chorus]\nhook") == "[Verse 1]\nla\n\n[Guitar Solo - Bright]\n\n[Chorus]\nhook"
print("tidy_lyrics ok")

from tests.test_maestro_v2 import run_all as _run_v2
_run_v2()
