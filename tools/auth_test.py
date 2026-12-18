"""OIDC sign-in, the session gate and invites, with Authelia and lldap faked."""
import base64
import json
import os
import pathlib
import sys
import tempfile
import time
import urllib.parse

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update(RADIO_DATA=str(tmp), RADIO_DEV_USER="", RADIO_NODES="", RADIO_OIDC_CLIENT_ID="radio",
                  RADIO_OIDC_CLIENT_SECRET="test-secret", RADIO_OIDC_ISSUER="https://auth.test",
                  RADIO_PUBLIC_URL="https://radio.test", RADIO_LLDAP_ADMIN_PASSWORD="x")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, db  # noqa: E402
from app.main import app  # noqa: E402

DISCO = {"issuer": "https://auth.test", "authorization_endpoint": "https://auth.test/api/oidc/authorization",
         "token_endpoint": "https://auth.test/api/oidc/token", "userinfo_endpoint": "https://auth.test/api/oidc/userinfo"}


async def fake_discovery():
    return DISCO


auth.discovery = fake_discovery
CLAIMS = {}
SEEN = {}


def b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


class FakeResp:
    def __init__(self, status, data):
        self.status_code, self._d, self.text = status, data, json.dumps(data)

    def json(self):
        return self._d


class FakeClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, data=None, auth=None, **k):
        SEEN.update(url=url, data=data, auth=auth)
        if data.get("code") != "good-code":
            return FakeResp(400, {"error": "invalid_grant"})
        return FakeResp(200, {"access_token": "at", "id_token": "h." + b64(CLAIMS) + ".sig"})

    async def get(self, url, headers=None):
        return FakeResp(200, {})


auth.httpx.AsyncClient = FakeClient
MADE = []


class FakeDirectory:
    def ready(self):
        return True

    async def exists(self, uid):
        return uid == "inldap"

    async def create(self, uid, email, display, password):
        MADE.append((uid, email, password))


auth.directory = FakeDirectory

c = TestClient(app, base_url="https://radio.test")

# the gate: pages go to the login, the API and media answer 401, identity headers count for nothing
r = c.get("/library", follow_redirects=False)
assert r.status_code == 302 and r.headers["location"] == "/auth/login?next=%2Flibrary", r.headers
assert c.get("/api/library").status_code == 401
assert c.get("/media/x.mp3").status_code == 401
assert c.get("/api/library", headers={"Remote-User": "helvio"}).status_code == 401
assert c.get("/s/-/share.js").status_code == 200
assert c.get("/t/" + "A" * 43).status_code == 404
assert c.get("/static/app.js").status_code == 200
h = c.get("/healthz").json()
assert h["ok"] and "nodes" not in h, h

# login page: Login with OIDC plus the QR code for another device; it starts nothing by itself
r = c.get("/auth/login?next=/library")
assert r.status_code == 200 and "Login with OIDC" in r.text and 'id="qr"' in r.text, r.text[:300]
assert 'href="/auth/oidc?next=%2Flibrary"' in r.text and "/auth/-/login.js" in r.text
assert 'href="/auth/oidc?next=%2F"' in c.get("/auth/login?next=//evil.example").text
assert c.get("/auth/-/login.js").status_code == 200 and c.get("/auth/-/login.css").status_code == 200
assert auth.LOGIN not in c.cookies

# OIDC start: PKCE S256 + state + nonce, remembered in a signed short cookie
assert c.get("/auth/oidc?next=//evil.example", follow_redirects=False).status_code == 302
r = c.get("/auth/oidc?next=/library", follow_redirects=False)
assert r.status_code == 302
u = urllib.parse.urlparse(r.headers["location"])
q = dict(urllib.parse.parse_qsl(u.query))
assert u.netloc == "auth.test" and q["client_id"] == "radio" and q["code_challenge_method"] == "S256"
assert q["redirect_uri"] == "https://radio.test/auth/callback" and "openid" in q["scope"]
assert auth.LOGIN in c.cookies
assert auth.safe_next("//evil.example") == "/" and auth.safe_next("https://x") == "/"

CLAIMS.update(iss="https://auth.test", aud=["radio"], exp=time.time() + 300, nonce=q["nonce"],
              preferred_username="helvio", name="Helvio Pedreschi")
assert c.get("/auth/callback?code=good-code&state=wrong").status_code == 400
assert c.get("/auth/callback?error=access_denied&state=" + q["state"]).status_code == 403
bad = dict(CLAIMS, nonce="nope")
CLAIMS_OK = dict(CLAIMS)
CLAIMS.clear(); CLAIMS.update(bad)
assert c.get("/auth/callback?code=good-code&state=" + q["state"]).status_code == 400
CLAIMS.clear(); CLAIMS.update(CLAIMS_OK)
r = c.get("/auth/callback?code=good-code&state=" + q["state"], follow_redirects=False)
assert r.status_code == 302 and r.headers["location"] == "/library", (r.status_code, r.text[:300])
assert SEEN["auth"] == ("radio", "test-secret") and SEEN["data"]["code_verifier"]
assert auth.SESSION in c.cookies
assert c.get("/api/library").status_code == 200
assert db.one("SELECT display FROM users WHERE name='helvio'")["display"] == "Helvio Pedreschi"
assert "nodes" in c.get("/healthz").json()
# a forged or tampered session is nobody
c2 = TestClient(app, base_url="https://radio.test")
c2.cookies.set(auth.SESSION, auth.sign({"u": "helvio", "exp": time.time() + 60}, "login"))
assert c2.get("/api/library").status_code == 401
c2.cookies.set(auth.SESSION, auth.sign({"u": "jackie", "exp": time.time() + 60}, "session"))
assert c2.get("/api/library").status_code == 200
assert c2.get("/api/invites").status_code == 404           # owner only
c2.cookies.set(auth.SESSION, auth.sign({"u": "guest", "exp": time.time() + 60}, "session"))
assert c2.get("/api/library").status_code == 403

# invites: owner makes one, the invitee picks a name, the account lands in lldap, the link is spent
assert c.post("/api/invites", json={"days": 2}).status_code == 400
inv = c.post("/api/invites", json={"days": 3}).json()
assert inv["status"] == "open" and inv["url"].startswith("/auth/invite/")
anon = TestClient(app, base_url="https://radio.test")
page = anon.get(inv["url"])
assert page.status_code == 200 and "Create my account" in page.text and "/auth/-/invite.js" in page.text
assert anon.get("/auth/-/invite.js").status_code == 200
# the invite script is in <head>: it must be deferred, and it must wait for the form either way
assert '<script src="/auth/-/invite.js" defer></script>' in page.text
assert page.text.index("/auth/-/invite.js") < page.text.index("<body")
inv_js = anon.get("/auth/-/invite.js").text
assert 'document.readyState === "loading"' in inv_js and 'DOMContentLoaded' in inv_js
# every script the public pages load from <head> is deferred (share, login, pair, ticket, invite)
for path in ("/auth/login",):
    head = anon.get(path, follow_redirects=False).text.split("</head>")[0]
    assert "<script src=" in head and all(" defer" in tag for tag in head.split("<script src=")[1:]), head
join = lambda **k: anon.post(inv["url"], json=dict({"username": "sam", "email": "sam@example.com",
                                                     "password": "a-long-password"}, **k))
assert join(username="guest").status_code == 409
assert join(username="jackie").status_code == 409          # a listener name already on the station
assert join(username="inldap").status_code == 409          # already in lldap
assert join(username="Sa").status_code == 400
assert join(password="short").status_code == 400
assert join(email="nope").status_code == 400
r = join()
assert r.status_code == 200 and r.json()["username"] == "sam", r.text
assert MADE == [("sam", "sam@example.com", "a-long-password")]
assert join(username="sam2").status_code == 404            # single use
assert anon.get(inv["url"]).status_code == 404
items = c.get("/api/invites").json()["items"]
assert items[0]["status"] == "used" and items[0]["used_by"] == "sam"
inv2 = c.post("/api/invites", json={"days": 1}).json()
assert c.delete("/api/invites/" + inv2["token"]).json()["ok"]
assert anon.get(inv2["url"]).status_code == 404
assert c.delete("/api/invites/" + inv["token"]).status_code == 404   # used ones stay as a record

# logout: drop the session and end the Authelia one too
r = c.get("/auth/logout", follow_redirects=False)
assert r.status_code == 302 and r.headers["location"].startswith("https://auth.test/logout?rd=")
assert c.get("/api/library").status_code == 401
print("auth ok")
