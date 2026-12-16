"""Sign in with another device: QR pairing, approval by a signed-in phone, deny, expiry, single use, rate limits."""
import os
import pathlib
import re
import sys
import tempfile
import time

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update(RADIO_DATA=str(tmp), RADIO_DEV_USER="", RADIO_NODES="", RADIO_OIDC_CLIENT_ID="radio",
                  RADIO_OIDC_CLIENT_SECRET="test-secret", RADIO_OIDC_ISSUER="https://auth.test",
                  RADIO_PUBLIC_URL="https://radio.test")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, db, pair  # noqa: E402
from app.main import app  # noqa: E402

TV = {"User-Agent": "Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit/537.36 Chrome/94 Safari/537.36 WebAppManager"}


def fresh():
    return TestClient(app, base_url="https://radio.test")


def signed_in(user="helvio", name="Helvio"):
    c = fresh()
    c.cookies.set(auth.SESSION, auth.sign({"u": user, "n": name, "exp": time.time() + 600}, "session"))
    return c


def start(tv):
    r = tv.post("/auth/pair/start", headers=TV)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["qr"].startswith("<svg") and d["entry"] == "radio.test/auth/pair"
    assert re.fullmatch(r"[2-9A-HJ-NP-Z]{%d}-[2-9A-HJ-NP-Z]{%d}" % (4, 4), d["code"]), d["code"]
    assert pair.PAIR in tv.cookies
    scan = db.one("SELECT id FROM pairings ORDER BY created DESC")["id"]
    return d, scan


async def fake_discovery():
    return {"issuer": "https://auth.test", "authorization_endpoint": "https://auth.test/api/oidc/authorization"}


auth.discovery = fake_discovery

TOKENS = []
_real = pair.secrets.token_urlsafe


def spy(n=32):
    t = _real(n)
    TOKENS.append(t)
    return t


pair.secrets.token_urlsafe = spy

# approve: TV waits, phone approves, TV gets a session for the phone's user
tv, phone = fresh(), signed_in("jackie", "Jackie")
d, _ = start(tv)
scan = TOKENS[-2]
assert tv.get("/auth/pair/status").json()["status"] == "pending"
assert tv.get("/api/library").status_code == 401
r = phone.get("/auth/pair/" + scan)
assert r.status_code == 200 and "Sign in this LG TV?" in r.text and "Jackie" in r.text, r.text[:400]
r = phone.post("/auth/pair/decide", json={"pair": scan, "approve": True})
assert r.status_code == 200 and r.json()["status"] == "approved", r.text
r = tv.get("/auth/pair/status")
assert r.json()["status"] == "approved" and auth.SESSION in tv.cookies
assert tv.get("/api/library").status_code == 200
assert tv.get("/api/library").status_code == 200
assert tv.get("/auth/pair/status").json()["status"] == "expired"      # single use
other = fresh()
other.cookies.set(pair.PAIR, tv.cookies.get(pair.PAIR) or "x")
assert phone.post("/auth/pair/decide", json={"pair": scan, "approve": True}).status_code == 410
assert phone.get("/auth/pair/" + scan).status_code == 410

# the short code path
tv = fresh()
d, _ = start(tv)
r = phone.get("/auth/pair?code=" + d["code"].lower())
assert r.status_code == 200 and "Sign in this LG TV?" in r.text
assert phone.post("/auth/pair/decide", json={"pair": "code:" + d["code"], "approve": True}).status_code == 200
assert tv.get("/auth/pair/status").json()["status"] == "approved"

# deny
tv = fresh()
d, _ = start(tv)
scan = TOKENS[-2]
assert phone.post("/auth/pair/decide", json={"pair": scan, "approve": False}).json()["status"] == "denied"
assert tv.get("/auth/pair/status").json()["status"] == "denied"
assert tv.get("/api/library").status_code == 401
assert phone.post("/auth/pair/decide", json={"pair": scan, "approve": True}).status_code == 410

# expiry
tv = fresh()
d, _ = start(tv)
scan = TOKENS[-2]
db.ex("UPDATE pairings SET expires=? WHERE id=?", time.time() - 1, pair._hash(scan))
assert phone.get("/auth/pair/" + scan).status_code == 410
assert phone.post("/auth/pair/decide", json={"pair": scan, "approve": True}).status_code == 410
assert tv.get("/auth/pair/status").json()["status"] == "expired"

# an unsigned phone is sent through OIDC first and comes back to the approve screen
tv = fresh()
d, _ = start(tv)
scan = TOKENS[-2]
anon = fresh()
r = anon.get("/auth/pair/" + scan, follow_redirects=False)
assert r.status_code == 302 and r.headers["location"] == "/auth/oidc?next=%2Fauth%2Fpair%2F" + scan, (r.status_code, r.headers.get("location"))
r = anon.get("/auth/pair", follow_redirects=False)
assert r.status_code == 302 and r.headers["location"] == "/auth/oidc?next=%2Fauth%2Fpair"
r = anon.get("/auth/oidc?next=/auth/pair/" + scan, follow_redirects=False)
assert r.status_code == 302 and "auth.test" in r.headers["location"]
assert auth.unsign(anon.cookies.get(auth.LOGIN), "login")["next"] == "/auth/pair/" + scan
assert anon.post("/auth/pair/decide", json={"pair": scan, "approve": True}).status_code == 401
assert auth.safe_next("/auth/logout") == "/" and auth.safe_next("/auth/pair/../x") == "/"
assert auth.safe_next("/auth/pair/" + scan) == "/auth/pair/" + scan

# a phone can't approve someone else's pairing by guessing: bad tokens are just gone
assert phone.get("/auth/pair/" + "A" * 43).status_code == 410
assert fresh().get("/auth/pair/status").json()["status"] == "expired"

# only the waiting screen's secret can claim the session
tv = fresh()
d, _ = start(tv)
scan = TOKENS[-2]
phone.post("/auth/pair/decide", json={"pair": scan, "approve": True})
thief = fresh()
thief.cookies.set(pair.PAIR, scan)
assert thief.get("/auth/pair/status").json()["status"] == "expired"
assert tv.get("/auth/pair/status").json()["status"] == "approved"

# secrets are stored hashed only
cols = db.q("SELECT * FROM pairings")
assert all(scan not in str(dict(c)) for c in cols)

# rate limit on code lookups
pair._hits.clear()
guesser = signed_in()
codes = [guesser.get("/auth/pair?code=2222-222" + ch).status_code for ch in "23456789ABC"]
assert codes[-1] == 429, codes
assert guesser.get("/auth/pair").status_code == 200      # the entry form itself isn't a lookup

# cross-site starts refused
x = fresh()
assert x.post("/auth/pair/start", headers={"Origin": "https://evil.example"}).status_code == 403

# public paths stay public
assert anon.get("/s/-/share.js").status_code == 200
assert anon.get("/t/" + "A" * 43).status_code == 404
# code lookups are limited per visitor even when the proxy address rotates (Cloudflare edge addresses)
pair._hits.clear()
g = signed_in()
sts = [g.get("/auth/pair?code=ZZZZ-ZZZ" + ch, headers={"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": f"104.28.1.{i}"}).status_code
       for i, ch in enumerate("23456789ABC")]
assert sts[-1] == 429 and sts[0] == 410, sts
print("pair ok")
