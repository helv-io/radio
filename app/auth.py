"""Sign-in: OpenID Connect against Authelia (authorization code + PKCE), the app's own signed session cookie,
and admin-made invite links that create the listener's account in lldap.

Two modes. With RADIO_OIDC_CLIENT_ID set (production) the app owns its login and every route outside PUBLIC needs
a session; identity headers are ignored. Without it (tests, local dev) the old header mode stays: Remote-User from
a trusted proxy, or RADIO_DEV_USER.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import db, og, share
from .config import settings

log = logging.getLogger("radio.auth")
router = APIRouter()

SESSION = "radio_session"
LOGIN = "radio_login"
SESSION_DAYS = 30
LOGIN_TTL = 600
INVITE_DAYS = (1, 3, 7)
INVITE_OPEN_CAP = 20
PUBLIC = ("/s/", "/t/", "/auth/", "/static/")
PUBLIC_EXACT = ("/healthz", "/sw.js", "/manifest.webmanifest")
RESERVED = {"guest", "admin", "administrator", "root", "lldap", "authelia", "owner", "radio", "system", "everybody"}
USERNAME = re.compile(r"^[a-z][a-z0-9._-]{2,31}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$")
STATIC = Path(__file__).parent / "static"
ASSETS = {"invite.js": (STATIC / "invite.js", "text/javascript; charset=utf-8"),
          "invite.css": (STATIC / "invite.css", "text/css; charset=utf-8"),
          "login.js": (STATIC / "login.js", "text/javascript; charset=utf-8"),
          "login.css": (STATIC / "login.css", "text/css; charset=utf-8")}


# ---------- settings ----------

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def oidc() -> bool:
    return bool(_env("RADIO_OIDC_CLIENT_ID"))


def public_url() -> str:
    return _env("RADIO_PUBLIC_URL", "https://radio.helv.io").rstrip("/")


def issuer() -> str:
    return _env("RADIO_OIDC_ISSUER", "https://auth.helv.io").rstrip("/")


def redirect_uri() -> str:
    return public_url() + "/auth/callback"


# ---------- signed cookies ----------

_key: dict = {}


def _secret() -> bytes:
    if "k" not in _key:
        p = settings.data / "session_secret"
        if not p.exists():
            settings.data.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(secrets.token_bytes(32))
            tmp.chmod(0o600)
            tmp.replace(p)
        _key["k"] = p.read_bytes()
    return _key["k"]


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(data: dict, purpose: str) -> str:
    body = _b64(json.dumps(data, separators=(",", ":")).encode())
    mac = hmac.new(_secret(), (purpose + "." + body).encode(), hashlib.sha256).digest()
    return body + "." + _b64(mac)


def unsign(value: str | None, purpose: str) -> dict | None:
    try:
        body, mac = (value or "").split(".", 1)
        want = hmac.new(_secret(), (purpose + "." + body).encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(mac), want):
            return None
        data = json.loads(_unb64(body))
    except Exception:
        return None
    if not isinstance(data, dict) or float(data.get("exp", 0)) <= time.time():
        return None
    return data


def session(request: Request) -> dict | None:
    return unsign(request.cookies.get(SESSION), "session")


def current_user(request: Request) -> tuple[str | None, str | None]:
    """(listener, display name) for this request, or (None, None)."""
    if oidc():
        s = session(request)
        return (s["u"], s.get("n")) if s else (None, None)
    return (request.headers.get(settings.user_header) or settings.dev_user or None,
            request.headers.get(settings.name_header))


def _cookie(resp: Response, name: str, value: str, max_age: int) -> None:
    resp.set_cookie(name, value, max_age=max_age, httponly=True, secure=True, samesite="lax", path="/")


# ---------- the gate ----------

# Shared stations: /stations/<id> and its read-only data, audio, covers and lyrics. Only GET is public (see gate).
PUBLIC_STATION = re.compile(r"^(?:/api)?/stations/[A-Za-z0-9_-]{1,64}(?:/(?:data|tracks|media/[A-Za-z0-9_.~-]+|lyrics/[A-Za-z0-9_-]+))?$")
PUBLIC_STATION_ASSET = re.compile(r"^/stations/-/[A-Za-z0-9_.-]+$")


def is_public(path: str) -> bool:
    return path in PUBLIC_EXACT or path.startswith(PUBLIC)


def is_public_station(path: str, method: str) -> bool:
    return method in ("GET", "HEAD") and bool(PUBLIC_STATION.match(path) or PUBLIC_STATION_ASSET.match(path))


PAIR_NEXT = re.compile(r"^/auth/pair(?:/[A-Za-z0-9_-]{43})?(?:\?code=[A-Z0-9-]{8,9})?$")


def safe_next(nxt: str | None) -> str:
    """Where to land after sign-in: a path on this app. Under /auth/ only the device-approval pages are allowed."""
    nxt = nxt or "/"
    if PAIR_NEXT.match(nxt):
        return nxt
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or nxt.startswith("/auth/"):
        return "/"
    return nxt


def quote_next(nxt: str) -> str:
    return urllib.parse.quote(safe_next(nxt), safe="")


async def gate(request: Request, call_next):
    """Every route outside PUBLIC needs a session: the API and media answer 401, pages go to the login."""
    if not oidc() or is_public(request.url.path) or is_public_station(request.url.path, request.method) or session(request):
        return await call_next(request)
    path = request.url.path
    if path.startswith(("/api/", "/media/")):
        return JSONResponse({"detail": "Sign in first"}, status_code=401)
    nxt = path + ("?" + request.url.query if request.url.query else "")
    return RedirectResponse("/auth/login?next=" + urllib.parse.quote(nxt, safe=""), status_code=302)


def loopback(request: Request) -> bool:
    """The container's own healthcheck: straight to the socket, no proxy in between."""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1") and "x-forwarded-for" not in request.headers


# ---------- OpenID Connect ----------

_disco: dict = {}


async def discovery() -> dict:
    if not _disco or _disco.get("_at", 0) < time.time() - 3600:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(issuer() + "/.well-known/openid-configuration")
            r.raise_for_status()
            _disco.clear()
            _disco.update(r.json(), _at=time.time())
    return _disco


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def _claims(id_token: str) -> dict:
    """The ID token came straight from the token endpoint over TLS, so (OIDC Core 3.1.3.7) the signature check is
    optional; issuer, audience, expiry and nonce are still checked by the caller."""
    try:
        return json.loads(_unb64(id_token.split(".")[1]))
    except Exception:
        raise HTTPException(502, "Authelia sent an ID token that doesn't parse")


def _note(status: int, title: str, text: str, link: str = "/auth/login", label: str = "Try again") -> Response:
    body = (f'<section class="card note"><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>'
            f'<p><a class="go" href="{html.escape(link, quote=True)}">{html.escape(label)}</a></p></section>')
    return share._page(status, title, body)


LOGIN_PAGE = """<section class="card login">
<div class="login-main">
<h1>Welcome</h1>
<a class="go big" id="login-oidc" href="/auth/oidc?next=__NEXT__" autofocus><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M12.6 3a1 1 0 0 1 1-1H19a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2h-5.4a1 1 0 1 1 0-2H19V4h-5.4a1 1 0 0 1-1-1zm-1.3 4.3a1 1 0 0 1 1.4 0l4 4a1 1 0 0 1 0 1.4l-4 4a1 1 0 1 1-1.4-1.4l2.3-2.3H4a1 1 0 1 1 0-2h9.6l-2.3-2.3a1 1 0 0 1 0-1.4z"/></svg>Login with OIDC</a>
</div>
<div class="login-qr" id="login-qr">
<div class="qr" id="qr" aria-live="polite"><div class="qr-wait"></div></div>
<p class="qr-title"><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M7 2h10a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2zm0 3v13h10V5zm4 14.2h2a.8.8 0 0 1 0 1.6h-2a.8.8 0 0 1 0-1.6z"/></svg>Or use your phone</p>
<p class="qr-code" id="qr-code"></p>
<p class="qr-entry" id="qr-entry"></p>
<p class="qr-msg" id="qr-msg" role="status" aria-live="polite"></p>
<button class="ghost" id="qr-new" type="button" hidden><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M12 5a7 7 0 1 0 6.7 9 1 1 0 1 1 1.9.6A9 9 0 1 1 17 6.3V4a1 1 0 1 1 2 0v5a1 1 0 0 1-1 1h-5a1 1 0 1 1 0-2h2.6A7 7 0 0 0 12 5z"/></svg>New code</button>
</div>
</section>"""


def _login_assets(page: Response) -> Response:
    doc = page.body.decode().replace(
        '<script src="/s/-/share.js" defer></script>',
        '<link rel="stylesheet" href="/t/-/ticket.css">\n<link rel="stylesheet" href="/auth/-/login.css">\n'
        '<script src="/s/-/share.js" defer></script>\n<script src="/auth/-/login.js" defer></script>')
    return Response(doc, status_code=page.status_code, media_type="text/html; charset=utf-8",
                    headers={k: v for k, v in page.headers.items() if k.lower() not in ("content-length", "content-type")})


@router.get("/auth/login")
async def login(request: Request, next: str = "/"):
    """The login screen: Login with OIDC, or a QR code a signed-in phone approves."""
    nxt = safe_next(next)
    if not oidc() or session(request):
        return RedirectResponse(nxt, status_code=302)
    body = LOGIN_PAGE.replace("__NEXT__", html.escape(urllib.parse.quote(nxt, safe=""), quote=True))
    page = _login_assets(share._page(200, "Sign in", body, {"next": nxt}, site_meta("/auth/login")))
    page.headers["Cache-Control"] = "no-store"
    return page


@router.get("/auth/oidc")
async def oidc_start(request: Request, next: str = "/"):
    nxt = safe_next(next)
    if not oidc() or session(request):
        return RedirectResponse(nxt, status_code=302)
    try:
        d = await discovery()
    except Exception as e:
        log.warning("oidc discovery failed: %s", e)
        return _note(503, "Sign-in is unavailable", "The sign-in service didn't answer. Try again in a minute.")
    verifier, challenge = _pkce()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    q = {"response_type": "code", "client_id": _env("RADIO_OIDC_CLIENT_ID"), "redirect_uri": redirect_uri(),
         "scope": "openid profile email groups", "state": state, "nonce": nonce,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    resp = RedirectResponse(d["authorization_endpoint"] + "?" + urllib.parse.urlencode(q), status_code=302)
    _cookie(resp, LOGIN, sign({"s": state, "n": nonce, "v": verifier, "next": nxt,
                               "exp": time.time() + LOGIN_TTL}, "login"), LOGIN_TTL)
    return resp


@router.get("/auth/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if not oidc():
        return RedirectResponse("/", status_code=302)
    pending = unsign(request.cookies.get(LOGIN), "login")
    if error:
        return _note(403, "Sign-in didn't go through", "The sign-in was cancelled or not allowed.")
    if not pending or not code or not hmac.compare_digest(pending["s"], state or ""):
        return _note(400, "That sign-in link went stale", "It took too long or came from another tab. Start again.")
    try:
        d = await discovery()
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(d["token_endpoint"],
                             data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
                                   "code_verifier": pending["v"]},
                             auth=(_env("RADIO_OIDC_CLIENT_ID"), _env("RADIO_OIDC_CLIENT_SECRET")))
        if r.status_code != 200:
            log.warning("oidc token exchange: HTTP %s %s", r.status_code, r.text[:200])
            return _note(502, "Sign-in didn't go through", "The sign-in service turned the login down. Try again.")
        tok = r.json()
    except Exception as e:
        log.warning("oidc token exchange failed: %s", e)
        return _note(503, "Sign-in is unavailable", "The sign-in service didn't answer. Try again in a minute.")
    c = _claims(tok.get("id_token", ""))
    aud = c.get("aud") if isinstance(c.get("aud"), list) else [c.get("aud")]
    if (c.get("iss") != d.get("issuer", issuer()) or _env("RADIO_OIDC_CLIENT_ID") not in aud
            or float(c.get("exp", 0)) <= time.time() or not hmac.compare_digest(str(c.get("nonce", "")), pending["n"])):
        return _note(400, "Sign-in didn't go through", "The sign-in answer didn't check out. Start again.")
    user = c.get("preferred_username") or ""
    name = c.get("name") or user
    if (not user or user.lower() == "guest") and tok.get("access_token"):
        async with httpx.AsyncClient(timeout=10) as hc:
            ui = (await hc.get(d["userinfo_endpoint"],
                               headers={"Authorization": "Bearer " + tok["access_token"]})).json()
        user, name = ui.get("preferred_username") or user, ui.get("name") or name
    if not user or user.lower() == "guest":
        return _note(403, "That account can't sign in here", "Ask for an invite with a listener name.")
    db.ensure_user(user, name)
    resp = RedirectResponse(pending.get("next") or "/", status_code=302)
    _cookie(resp, SESSION, sign({"u": user, "n": name, "exp": time.time() + SESSION_DAYS * 86400}, "session"),
            SESSION_DAYS * 86400)
    resp.delete_cookie(LOGIN, path="/")
    log.info("signed in: %s", user)
    return resp


@router.get("/auth/logout")
def logout():
    to = (issuer() + "/logout?rd=" + urllib.parse.quote(public_url() + "/", safe="")) if oidc() else "/"
    resp = RedirectResponse(to, status_code=302)
    resp.delete_cookie(SESSION, path="/")
    return resp


# ---------- lldap ----------

class Directory:
    """lldap: GraphQL for the account, then the LDAP Password Modify extended operation for its password (lldap's
    passwords are OPAQUE, so GraphQL can't set them)."""

    def __init__(self):
        self.http = _env("RADIO_LLDAP_URL", "http://lldap:17170").rstrip("/")
        self.ldap = _env("RADIO_LLDAP_LDAP", "ldap://lldap:389")
        self.base = _env("RADIO_LLDAP_BASE_DN", "dc=example,dc=com")
        self.admin = _env("RADIO_LLDAP_ADMIN_USER", "admin")
        self.password = _env("RADIO_LLDAP_ADMIN_PASSWORD")
        self.groups = [g.strip() for g in _env("RADIO_LLDAP_GROUPS").split(",") if g.strip()]

    def ready(self) -> bool:
        return bool(self.password)

    async def _gql(self, c: httpx.AsyncClient, tok: str, query: str, variables: dict) -> dict:
        r = await c.post(self.http + "/api/graphql", json={"query": query, "variables": variables},
                         headers={"Authorization": "Bearer " + tok})
        r.raise_for_status()
        out = r.json()
        if out.get("errors"):
            raise RuntimeError("; ".join(e.get("message", "") for e in out["errors"]))
        return out["data"]

    async def _token(self, c: httpx.AsyncClient) -> str:
        r = await c.post(self.http + "/auth/simple/login", json={"username": self.admin, "password": self.password})
        r.raise_for_status()
        return r.json()["token"]

    def _set_password(self, uid: str, password: str) -> None:
        import ldap3
        u = urllib.parse.urlparse(self.ldap)
        srv = ldap3.Server(u.hostname, port=u.port or 389, use_ssl=u.scheme == "ldaps", connect_timeout=10)
        with ldap3.Connection(srv, user=f"uid={self.admin},ou=people,{self.base}", password=self.password,
                              auto_bind=True, receive_timeout=10) as conn:
            if not conn.extend.standard.modify_password(user=f"uid={uid},ou=people,{self.base}",
                                                        new_password=password):
                raise RuntimeError("password modify refused: " + str(conn.result.get("description")))

    async def exists(self, uid: str) -> bool:
        async with httpx.AsyncClient(timeout=15) as c:
            tok = await self._token(c)
            d = await self._gql(c, tok, "query{users{id}}", {})
        return any(u["id"].lower() == uid.lower() for u in d["users"])

    async def create(self, uid: str, email: str, display: str, password: str) -> None:
        async with httpx.AsyncClient(timeout=15) as c:
            tok = await self._token(c)
            await self._gql(c, tok, "mutation($u:CreateUserInput!){createUser(user:$u){id}}",
                            {"u": {"id": uid, "email": email, "displayName": display}})
            try:
                await asyncio.to_thread(self._set_password, uid, password)
                if self.groups:
                    d = await self._gql(c, tok, "query{groups{id displayName}}", {})
                    ids = {g["displayName"]: g["id"] for g in d["groups"]}
                    for g in self.groups:
                        if g in ids:
                            await self._gql(c, tok, "mutation($u:String!,$g:Int!){addUserToGroup(userId:$u,groupId:$g){ok}}",
                                            {"u": uid, "g": ids[g]})
            except Exception:
                await self._gql(c, tok, "mutation($u:String!){deleteUser(userId:$u){ok}}", {"u": uid})
                raise

    async def delete(self, uid: str) -> None:
        async with httpx.AsyncClient(timeout=15) as c:
            tok = await self._token(c)
            await self._gql(c, tok, "mutation($u:String!){deleteUser(userId:$u){ok}}", {"u": uid})


directory = Directory


# ---------- invites ----------

def _invite(token: str) -> dict | None:
    if not isinstance(token, str) or not share._TOKEN.match(token):
        return None
    row = db.one("SELECT * FROM invites WHERE token=?", token)
    if not row or row["used_at"] or (row["expires"] or 0) <= time.time():
        return None
    return row


def invite_url(token: str) -> str:
    return f"/auth/invite/{token}"


def invite_json(r: dict) -> dict:
    now = time.time()
    st = "used" if r["used_at"] else ("expired" if r["expires"] <= now else "open")
    return {"token": r["token"], "url": invite_url(r["token"]), "created": r["created"], "expires": r["expires"],
            "status": st, "used_by": r["used_by"] or ""}


def mint_invite(by: str, days: int) -> dict:
    if days not in INVITE_DAYS:
        raise HTTPException(400, "Pick 1, 3 or 7 days")
    now = time.time()
    live = db.one("SELECT COUNT(*) AS n FROM invites WHERE used_at IS NULL AND expires>?", now)
    if live and live["n"] >= INVITE_OPEN_CAP:
        raise HTTPException(429, f"There are already {INVITE_OPEN_CAP} open invites. Revoke one first.")
    token = share.new_token()
    db.ex("INSERT INTO invites(token, created_by, created, expires) VALUES(?,?,?,?)", token, by, now, now + days * 86400)
    return db.one("SELECT * FROM invites WHERE token=?", token)


def list_invites() -> list[dict]:
    """Open invites, plus the ones used in the last week so the admin sees who joined."""
    rows = db.q("SELECT * FROM invites WHERE (used_at IS NULL AND expires>?) OR used_at>? ORDER BY created DESC",
                time.time(), time.time() - 7 * 86400)
    return [invite_json(r) for r in rows]


def revoke_invite(token: str) -> bool:
    row = db.one("SELECT token FROM invites WHERE token=? AND used_at IS NULL", token)
    if not row:
        return False
    db.ex("DELETE FROM invites WHERE token=?", token)
    return True


def _claim(token: str, uid: str) -> bool:
    with db._lock:
        cur = db.conn().execute("UPDATE invites SET used_by=?, used_at=? WHERE token=? AND used_at IS NULL AND expires>?",
                                (uid, time.time(), token, time.time()))
        return cur.rowcount == 1


def _unclaim(token: str) -> None:
    db.ex("UPDATE invites SET used_by=NULL, used_at=NULL WHERE token=?", token)


INVITE_FORM = """<section class="card ticket invite">
<h1>Your own station</h1>
<p class="lead">You're invited to __STATION__. Pick a name and a password, then sign in.</p>
<form id="invite-form" class="ticket-form invite-form" autocomplete="on" novalidate>
<label class="inv-field"><span>Listener name</span><input id="inv-user" name="username" autocomplete="username" autocapitalize="none" spellcheck="false" maxlength="32" required placeholder="lowercase, like sam or sam.lee"></label>
<label class="inv-field"><span>Email</span><input id="inv-email" name="email" type="email" autocomplete="email" maxlength="254" required placeholder="for sign-in codes and resets"></label>
<label class="inv-field"><span>Password</span><input id="inv-pass" name="password" type="password" autocomplete="new-password" minlength="12" maxlength="128" required placeholder="12 characters or more"></label>
<label class="inv-field"><span>Password again</span><input id="inv-pass2" name="password2" type="password" autocomplete="new-password" maxlength="128" required></label>
<div class="ticket-row"><span class="hint" id="inv-hint">This invite works once and expires __EXPIRES__.</span>
<button class="go" id="inv-go" type="submit"><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M12 2.5a4.75 4.75 0 1 1 0 9.5 4.75 4.75 0 0 1 0-9.5zM4 20.2c0-3.6 3.6-6.2 8-6.2s8 2.6 8 6.2c0 .7-.5 1.3-1.2 1.3H5.2c-.7 0-1.2-.6-1.2-1.3z"/></svg>Create my account</button></div>
</form>
<div id="inv-done" class="inv-done" hidden><p class="lead">You're all set, <b id="inv-name"></b>. Sign in with your new name and password.</p><a class="go" href="/auth/login"><svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M10.6 5.3a1 1 0 0 1 1.4 0l5.99 6a1 1 0 0 1 0 1.4L12 18.7a1 1 0 1 1-1.4-1.4l4.3-4.3H4a1 1 0 1 1 0-2h10.9l-4.3-4.3a1 1 0 0 1 0-1.4z"/></svg>Sign in</a></div>
</section>"""


def _expires_phrase(ts: float) -> str:
    h = int((ts - time.time()) // 3600)
    if h >= 48:
        return f"in {h // 24} days"
    return f"in {h} hours" if h >= 1 else "within the hour"


@router.get("/auth/-/site-og.png")
def site_og():
    return Response(og.site_card(), media_type="image/png", headers=dict(share.PUBLIC_HEADERS, **PNG_HEADERS))


@router.get("/auth/-/invite-og.png")
def invite_og(by: str = "", exp: str = ""):
    """Invite preview picture. Only a first name and an expiry phrase, both cleaned; never the token."""
    by = re.sub(r"[^\w .'-]", "", by)[:40]
    exp = exp if re.fullmatch(r"(in \d+ (days|hours)|within the hour)", exp or "") else ""
    return Response(og.invite_card(by, exp), media_type="image/png", headers=dict(share.PUBLIC_HEADERS, **PNG_HEADERS))


@router.get("/auth/-/{name}")
def auth_asset(name: str):
    hit = ASSETS.get(name)
    if not hit or not hit[0].is_file():
        raise HTTPException(404)
    return FileResponse(hit[0], media_type=hit[1], headers=dict(share.PUBLIC_HEADERS, **{"Cache-Control": "no-cache"}))


@router.get("/auth/invite/{token}")
def invite_page(token: str):
    if not _invite(token):
        page = _note(404, "This invite isn't valid", "It may have been used, expired or taken back. "
                     "Ask whoever sent it for a new one.", "/", "Go to the station")
        return _with_meta(page, invite_meta(token, None))
    row = db.one("SELECT * FROM invites WHERE token=?", token)
    body = (INVITE_FORM.replace("__STATION__", html.escape(settings.station_name))
            .replace("__EXPIRES__", html.escape(_expires_phrase(db.one("SELECT expires FROM invites WHERE token=?", token)["expires"]))))
    page = share._page(200, "You're invited", body, None, invite_meta(token, row))
    doc = page.body.decode().replace(
        '<script src="/s/-/share.js" defer></script>',
        '<link rel="stylesheet" href="/t/-/ticket.css">\n<link rel="stylesheet" href="/auth/-/invite.css">\n'
        '<script src="/auth/-/invite.js" defer></script>')
    return Response(doc, status_code=200, media_type="text/html; charset=utf-8",
                    headers={k: v for k, v in page.headers.items() if k.lower() not in ("content-length", "content-type")})


class Join(BaseModel):
    username: str
    email: str
    password: str


@router.post("/auth/invite/{token}")
async def invite_join(token: str, b: Join):
    if not _invite(token):
        raise HTTPException(404, "This invite isn't valid anymore.")
    uid = (b.username or "").strip().lower()
    email = (b.email or "").strip()
    if not USERNAME.match(uid):
        raise HTTPException(400, "Use 3 to 32 lowercase letters, numbers, dots, dashes or underscores, starting with a letter.")
    if uid in RESERVED or db.one("SELECT name FROM users WHERE lower(name)=?", uid):
        raise HTTPException(409, "That name is taken. Try another.")
    if not EMAIL.match(email):
        raise HTTPException(400, "That email doesn't look right.")
    if not 12 <= len(b.password or "") <= 128:
        raise HTTPException(400, "Use a password of 12 characters or more.")
    d = directory()
    if not d.ready():
        raise HTTPException(503, "Invites aren't set up on this station yet.")
    try:
        if await d.exists(uid):
            raise HTTPException(409, "That name is taken. Try another.")
    except HTTPException:
        raise
    except Exception as e:
        log.warning("lldap lookup failed: %s", e)
        raise HTTPException(503, "The account service didn't answer. Try again in a minute.")
    if not _claim(token, uid):
        raise HTTPException(409, "This invite has just been used.")
    try:
        await d.create(uid, email, uid, b.password)
    except Exception as e:
        _unclaim(token)
        log.warning("lldap create %s failed: %s", uid, e)
        msg = str(e).lower()
        if "email" in msg and ("unique" in msg or "exists" in msg):
            raise HTTPException(409, "That email already has an account here.")
        raise HTTPException(502, "Couldn't create the account. Try again in a minute.")
    db.ensure_user(uid, uid)
    log.info("invite %s… used by %s", token[:6], uid)
    return {"ok": True, "username": uid, "login": "/auth/login"}


# ---------- link previews ----------

PNG_HEADERS = {"Cache-Control": "public, max-age=3600"}


def site_meta(path: str = "/") -> dict:
    """Preview for the station itself: home, sign-in and the TV sign-in pages."""
    base = public_url()
    return og.meta(settings.station_name, "Original songs written and recorded for you, shaped by what you like.",
                   base + path, f"{base}/auth/-/site-og.png")


def _who(name: str) -> str:
    u = db.one("SELECT display FROM users WHERE name=?", name) if name else None
    disp = (u or {}).get("display") or name or ""
    return disp.split()[0] if disp.split() else ""


def invite_meta(token: str, row: dict | None) -> dict:
    base = public_url()
    if row:
        who = _who(row["created_by"])
        exp = _expires_phrase(row["expires"])
        title = f"{who} invited you to {settings.station_name}" if who else f"You're invited to {settings.station_name}"
        desc = f"Pick a listener name and password to get a station of your own. This invite expires {exp}."
        img = f"{base}/auth/-/invite-og.png?" + urllib.parse.urlencode({"by": who, "exp": exp})
    else:
        title = f"You're invited to {settings.station_name}"
        desc = "This invite isn't valid anymore. Ask whoever sent it for a new one."
        img = f"{base}/auth/-/invite-og.png"
    # og:url without the token: the preview never repeats the invite's secret.
    return og.meta(title, desc, f"{base}/auth/invite", img, alt=title)


def _with_meta(page: Response, m: dict) -> Response:
    doc = page.body.decode()
    doc = doc.replace("<title>", og.meta_html(m) + "<title>", 1)
    return Response(doc, status_code=page.status_code, media_type="text/html; charset=utf-8",
                    headers={k: v for k, v in page.headers.items() if k.lower() not in ("content-length", "content-type")})
