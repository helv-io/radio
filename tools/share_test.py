"""Share links: one public, read-only track per token, and nothing else."""
import os
import pathlib
import re
import sys
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["RADIO_DATA"] = str(tmp)
os.environ["RADIO_DEV_USER"] = ""      # no dev fallback: unauthenticated API calls must fail here
os.environ["RADIO_NODES"] = ""
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import audio, db, share  # noqa: E402
from app.main import app  # noqa: E402

# The Authelia bypass rule (docs/SHARING.md). Kept here so a route change that the rule doesn't cover fails CI.
AUTHELIA = [
    r"^/s/[A-Za-z0-9_-]{43}(/(audio\.mp3|audio\.flac|cover\.png|lyrics\.lrc|download\.mp3|download\.flac|peaks))?$",
    r"^/s/-/(share\.css|share\.js|fraunces\.woff2|jakarta\.woff2|icon\.svg|placeholder\.png)$",
]


def bypassed(path):
    return any(re.match(rx, path) for rx in AUTHELIA)


ADA = {"Remote-User": "ada"}
BOB = {"Remote-User": "bob"}


def add(user, tid, title, lrc=None):
    db.ensure_user(user)
    db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
             seconds,gen_seconds,bpm,keyscale,seed,hue,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          tid, user, title, "Jazz", "Cozy", "warm brushed trio", "[Verse 1]\nla la", 0, "{}", "gpu",
          "Maestro", 10, 1, 90, "C major", 1, 20, time.time())
    for kind, p in audio.track_paths(user, tid).items():
        p.write_bytes(f"{kind}-{tid}".encode())
    if lrc:
        audio.lrc_path(user, tid).write_text(lrc, encoding="utf-8")


with TestClient(app) as c:
    add("ada", "t-ada-1", "Paper Boats", "[00:01.00]la la\n")
    add("ada", "t-ada-2", "Secret Second Song")
    add("bob", "t-bob-1", "Bob's Private Song")

    # Minting needs the Authelia identity and ownership.
    assert c.post("/api/tracks/t-ada-1/share", json={}).status_code == 401
    assert c.post("/api/tracks/t-ada-1/share", headers=BOB, json={}).status_code == 404
    r = c.post("/api/tracks/t-ada-1/share", headers=ADA, json={})
    assert r.status_code == 200, r.text
    link = r.json()
    tok = link["token"]
    assert link["url"] == "/s/" + tok and link["expires"] is None and link["kind"] == "song"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", tok)
    assert c.post("/api/tracks/t-ada-1/share", headers=ADA).json()["token"] == tok, "same link every ask"
    assert bypassed("/s/" + tok)

    # Unguessable: 256-bit, URL-safe, no repeats.
    toks = {share.new_token() for _ in range(2000)}
    assert len(toks) == 2000 and all(re.fullmatch(r"[A-Za-z0-9_-]{43}", t) for t in toks)

    # The page: public, one song, no way into the station.
    page = c.get("/s/" + tok)
    assert page.status_code == 200
    body = page.text
    assert "Paper Boats" in body and body.count("</script>") == 2
    assert "Secret Second Song" not in body and "Bob" not in body
    assert "/api/" not in body and "/media/" not in body and "/static/" not in body
    assert "t-ada-1" not in body, "track id is never exposed"
    assert '"ada"' not in body and "Remote-User" not in body, "no listener identity"
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert "noindex" in page.headers["x-robots-tag"]
    for url in re.findall(r'(?:src|href)="(/[^"]*)"', body) + re.findall(r'"(/s/[^"]+)"', body):
        assert bypassed(url), url

    # Media for that one track, token-scoped.
    assert c.get(f"/s/{tok}/audio.mp3").content == b"mp3-t-ada-1"
    assert c.get(f"/s/{tok}/audio.flac").content == b"flac-t-ada-1"
    assert c.get(f"/s/{tok}/cover.png").content == b"cover-t-ada-1"
    assert c.get(f"/s/{tok}/lyrics.lrc").text == "[00:01.00]la la\n"
    peaks = c.get(f"/s/{tok}/peaks")
    assert peaks.status_code == 200 and "peaks" in peaks.json() and "id" not in peaks.json()
    assert "t-ada-1" not in peaks.text
    assert bypassed(f"/s/{tok}/peaks")
    dl = c.get(f"/s/{tok}/download.mp3")
    assert dl.status_code == 200 and "attachment" in dl.headers["content-disposition"]
    assert "ada" not in dl.headers["content-disposition"]
    rng = c.get(f"/s/{tok}/audio.mp3", headers={"Range": "bytes=0-2"})
    assert rng.status_code == 206 and rng.content == b"mp3"

    # No id substitution, no other files, no traversal.
    for bad in [f"/s/{tok}/t-ada-2.mp3", f"/s/{tok}/t-bob-1.mp3", f"/s/{tok}/audio.wav", f"/s/{tok}/radio.db",
                f"/s/{tok}/..%2F..%2Fradio.db", f"/s/{tok}/%2e%2e", f"/s/{tok}/cover.png/x",
                "/s/-/app.js", "/s/-/..%2Fapp.js", "/s/-/%2e%2e%2fmain.py", "/s/-/index.html"]:
        assert c.get(bad).status_code == 404, bad
    for bad in ["/s/" + "A" * 43, "/s/" + tok[:-1], "/s/" + tok + "A", "/s/" + tok[:40] + "...",
                "/s/t-ada-1", "/s/-", "/s/"]:
        assert c.get(bad).status_code == 404, bad
        assert c.get(bad + "/audio.mp3").status_code == 404, bad
    # A forged Remote-User header buys nothing on the public routes.
    assert c.get("/s/" + "B" * 43, headers=ADA).status_code == 404
    assert c.get("/s/" + "B" * 43 + "/audio.mp3", headers=ADA).status_code == 404
    # The token is not a credential anywhere else.
    assert c.get("/api/library", params={"token": tok}).status_code == 401
    assert c.get("/media/t-ada-1.mp3", headers={"Authorization": "Bearer " + tok}).status_code == 401
    assert c.post("/api/steer", json={"text": tok}).status_code == 401

    # Assets the page needs, fixed names only.
    for name in share.ASSETS:
        assert c.get("/s/-/" + name).status_code == 200, name
        assert bypassed("/s/-/" + name), name

    # The Authelia rule itself: only share paths, nothing a traversal can turn into the app.
    for p in ["/", "/api/state", "/api/library", "/media/x.mp3", "/static/app.js", "/dev", "/s/",
              f"/s/{tok}/../../api/state", f"/s/{tok}/%2e%2e/api/state", "/s/-/../static/app.js",
              f"/s/{tok}?x=/api", f"/s/{tok}/audio.mp3/../../api", f"/s/{tok}/", "/s/" + tok + "\n/api"]:
        assert not bypassed(p), p

    # Expiry: a dated link stops working, with a friendly page.
    other = c.post("/api/tracks/t-ada-2/share", headers=ADA, json={"days": 3}).json()
    assert other["expires"] and other["token"] != tok
    assert c.get(other["url"]).status_code == 200
    db.ex("UPDATE share_links SET expires=? WHERE token=?", time.time() - 1, other["token"])
    gone = c.get(other["url"])
    assert gone.status_code == 410 and "expired" in gone.text and "Secret Second Song" not in gone.text
    assert c.get(other["url"] + "/audio.mp3").status_code == 404
    assert c.post("/api/tracks/t-ada-2/share", headers=ADA, json={}).json()["token"] != other["token"]

    # Reserved kind is not served as a song.
    db.ex("INSERT INTO share_links(token,kind,track_id,created_by,created) VALUES(?,?,?,?,?)",
          "G" * 43, "genpass", "t-bob-1", "bob", time.time())
    assert c.get("/s/" + "G" * 43).status_code == 404
    assert c.get("/s/" + "G" * 43 + "/audio.mp3").status_code == 404

    # Revoke, then delete: the link dies with the song.
    assert c.delete("/api/tracks/t-ada-1/share", headers=BOB).status_code == 404
    assert c.delete("/api/tracks/t-ada-1/share", headers=ADA).json()["revoked"] == 1
    assert c.get("/s/" + tok).status_code == 404
    again = c.post("/api/tracks/t-ada-1/share", headers=ADA).json()["token"]
    assert c.delete("/api/tracks/t-ada-1", headers=ADA).status_code == 200
    assert c.get("/s/" + again).status_code == 404
    assert not db.q("SELECT * FROM share_links WHERE track_id='t-ada-1'")

print("share ok")
