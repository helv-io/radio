"""Sign in with another device: the login page shows a QR code, a phone that is already signed in scans it and
approves, and the waiting screen gets its own session for that phone's user (device-authorization style).

The waiting screen holds a long random device secret in an HttpOnly cookie; the QR carries a 256-bit scan token.
Both are stored hashed. A short typeable code (8 characters, about 40 bits) is the fallback for a phone that can't
scan; looking codes up is rate-limited per visitor (and overall). A pairing lives PAIR_TTL seconds, is approved or denied once,
and is claimed once by the waiting screen, which then gets the usual 30-day session.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import io
import logging
import re
import secrets
import time

import segno
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import auth, db, share
from .config import settings

log = logging.getLogger("radio.auth")
router = APIRouter()

PAIR = "radio_pair"
PAIR_TTL = 300
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"   # no 0/O or 1/I, easy to type from the couch
CODE_LEN = 8
SCAN = re.compile(r"^[A-Za-z0-9_-]{43}$")

# Rate limits: (hits allowed, window seconds). In memory; the app runs as one process.
LIMITS = {"start_ip": (20, 600), "poll_ip": (400, 600), "lookup_ip": (10, 600), "decide_ip": (20, 600), "live": (300, 0),
          "lookup_all": (60, 600)}   # typed-code lookups across all addresses, so no address trick gets around it
_hits: dict[tuple[str, str], list[float]] = {}


def _hash(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def client_ip(request: Request) -> str:
    """The visitor's address. Behind the Cloudflare tunnel every visitor shows up as a rotating Cloudflare edge
    address, so Cloudflare's own header comes first, then the proxy headers."""
    for h in ("cf-connecting-ip", "x-real-ip"):
        v = request.headers.get(h, "").strip()
        if v:
            return v[:64]
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return request.client.host if request.client else "?"


def limit(kind: str, key: str) -> None:
    n, window = LIMITS[kind]
    now = time.time()
    if len(_hits) > 5000:
        for k in [k for k, v in _hits.items() if not v or v[-1] < now - 600]:
            _hits.pop(k, None)
    hits = [t for t in _hits.get((kind, key), []) if t > now - window]
    if len(hits) >= n:
        _hits[(kind, key)] = hits
        raise HTTPException(429, "Too many tries. Wait a few minutes.")
    hits.append(now)
    _hits[(kind, key)] = hits


def device_label(ua: str) -> str:
    ua = ua or ""
    if re.search(r"Web0S|WebOS", ua, re.I):
        return "LG TV"
    if re.search(r"BRAVIA", ua, re.I):
        return "Sony TV"
    if re.search(r"Tizen", ua, re.I):
        return "Samsung TV"
    if re.search(r"AFT[A-Z]*|Fire ?TV", ua):
        return "Fire TV"
    if re.search(r"Android TV|GoogleTV|SMART-TV|SmartTV|TV Safari|HbbTV|VIDAA", ua, re.I):
        return "TV"
    if re.search(r"CrKey", ua):
        return "Chromecast"
    if re.search(r"iPhone", ua):
        return "iPhone"
    if re.search(r"iPad", ua):
        return "iPad"
    if re.search(r"Android", ua):
        return "Android phone"
    if re.search(r"Macintosh|Mac OS X", ua):
        return "Mac"
    if re.search(r"Windows", ua):
        return "Windows PC"
    if re.search(r"Linux|X11", ua):
        return "Linux computer"
    return "browser"


def pretty(code: str) -> str:
    return code[:4] + "-" + code[4:]


def norm_code(code: str) -> str:
    c = re.sub(r"[^A-Za-z0-9]", "", code or "").upper().replace("O", "0").replace("I", "1")
    return c if len(c) == CODE_LEN and all(ch in ALPHABET for ch in c) else ""


def _sweep() -> None:
    db.ex("DELETE FROM pairings WHERE expires < ?", time.time() - 3600)


def _by_scan(token: str) -> dict | None:
    if not SCAN.match(token or ""):
        return None
    return db.one("SELECT * FROM pairings WHERE id=?", _hash(token))


def _live(row: dict | None) -> bool:
    return bool(row) and row["expires"] > time.time()


def _approver(request: Request) -> tuple[str, str] | None:
    """The signed-in listener on the approving device, or None."""
    user, name = auth.current_user(request)
    if not user or user.lower() == "guest":
        return None
    return user, name or user


def _same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != auth.public_url() and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Cross-site request refused")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Cross-site request refused")


# ---------- the waiting screen ----------

@router.post("/auth/pair/start")
def pair_start(request: Request):
    if not auth.oidc():
        raise HTTPException(404)
    _same_origin(request)
    limit("start_ip", client_ip(request))
    _sweep()
    live = db.one("SELECT COUNT(*) AS n FROM pairings WHERE status='pending' AND expires>?", time.time())["n"]
    if live >= LIMITS["live"][0]:
        raise HTTPException(429, "Too many sign-ins waiting. Try again in a few minutes.")
    old = request.cookies.get(PAIR)
    if old:
        db.ex("DELETE FROM pairings WHERE secret_hash=? AND status='pending'", _hash(old))
    scan, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    for _ in range(20):
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
        if not db.one("SELECT id FROM pairings WHERE code_hash=?", _hash(code)):
            break
    now = time.time()
    db.ex("INSERT INTO pairings(id, secret_hash, code_hash, device, created, expires) VALUES(?,?,?,?,?,?)",
          _hash(scan), _hash(secret), _hash(code), device_label(request.headers.get("user-agent", "")), now, now + PAIR_TTL)
    url = auth.public_url() + "/auth/pair/" + scan
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=10, border=2, dark="#1a120e", light="#ffffff",
                                    xmldecl=False, svgns=True, omitsize=True)
    svg = buf.getvalue().decode()
    svg = svg.replace("<svg ", '<svg width="100%" height="100%" role="img" aria-label="QR code to sign in with your phone" ', 1)
    host = auth.public_url().split("://", 1)[-1]
    resp = JSONResponse({"qr": svg, "code": pretty(code), "entry": host + "/auth/pair", "expires_in": PAIR_TTL},
                        headers={"Cache-Control": "no-store"})
    auth._cookie(resp, PAIR, secret, PAIR_TTL + 60)
    return resp


@router.get("/auth/pair/status")
def pair_status(request: Request):
    if not auth.oidc():
        raise HTTPException(404)
    limit("poll_ip", client_ip(request))
    secret = request.cookies.get(PAIR) or ""
    row = db.one("SELECT * FROM pairings WHERE secret_hash=?", _hash(secret)) if secret else None
    headers = {"Cache-Control": "no-store"}
    if not row:
        return JSONResponse({"status": "expired"}, headers=headers)
    if row["status"] == "approved":
        with db._lock:
            cur = db.conn().execute("UPDATE pairings SET status='used' WHERE id=? AND status='approved' AND expires>?",
                                    (row["id"], time.time()))
            claimed = cur.rowcount == 1
        if claimed:
            resp = JSONResponse({"status": "approved"}, headers=headers)
            auth._cookie(resp, auth.SESSION,
                         auth.sign({"u": row["user"], "n": row["name"] or row["user"],
                                    "exp": time.time() + auth.SESSION_DAYS * 86400}, "session"),
                         auth.SESSION_DAYS * 86400)
            resp.delete_cookie(PAIR, path="/")
            log.info("signed in by device approval: %s (%s)", row["user"], row["device"])
            return resp
        row = db.one("SELECT * FROM pairings WHERE id=?", row["id"]) or row
    if row["status"] == "denied":
        resp = JSONResponse({"status": "denied"}, headers=headers)
        resp.delete_cookie(PAIR, path="/")
        return resp
    if row["status"] != "pending" or not _live(row):
        resp = JSONResponse({"status": "expired"}, headers=headers)
        resp.delete_cookie(PAIR, path="/")
        return resp
    return JSONResponse({"status": "pending", "expires_in": max(0, int(row["expires"] - time.time()))}, headers=headers)


# ---------- the approving phone ----------

def _page(status: int, title: str, body: str) -> Response:
    from . import auth
    page = share._page(status, title, body, None, auth.site_meta("/auth/pair"))
    doc = page.body.decode().replace(
        '<script src="/s/-/share.js" defer></script>',
        '<link rel="stylesheet" href="/t/-/ticket.css">\n<link rel="stylesheet" href="/auth/-/login.css">\n'
        '<script src="/s/-/share.js" defer></script>\n<script src="/auth/-/login.js" defer></script>')
    return Response(doc, status_code=status, media_type="text/html; charset=utf-8",
                    headers={k: v for k, v in page.headers.items() if k.lower() not in ("content-length", "content-type")})


CHECK = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M9.6 17.6 4 12l1.4-1.4 4.2 4.2 9-9L20 7.2z"/></svg>'
CROSS = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="m12 10.6 5.3-5.3 1.4 1.4-5.3 5.3 5.3 5.3-1.4 1.4-5.3-5.3-5.3 5.3-1.4-1.4 5.3-5.3-5.3-5.3L6.7 5.3z"/></svg>'
PHONE = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><path d="M7 2h10a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2zm0 3v13h10V5zm4 14.2h2a.8.8 0 0 1 0 1.6h-2a.8.8 0 0 1 0-1.6z"/></svg>'


def _gone(row: dict | None) -> Response:
    if row and row["status"] in ("approved", "used"):
        return _page(410, "Already approved", '<section class="card note"><h1>Already approved</h1>'
                     '<p>That screen is signing in.</p></section>')
    if row and row["status"] == "denied":
        return _page(410, "Sign-in denied", '<section class="card note"><h1>Sign-in denied</h1>'
                     '<p>That screen wasn\'t signed in.</p></section>')
    return _page(410, "That code expired", '<section class="card note"><h1>That code expired</h1>'
                 '<p>Get a new QR code on the other screen and scan it again.</p></section>')


def _approve_page(row: dict, who: tuple[str, str], key: str) -> Response:
    dev = html.escape(row["device"] or "device")
    body = f"""<section class="card ticket approve" data-pair="{html.escape(key, quote=True)}">
<h1>Sign in this {dev}?</h1>
<p class="lead">It will be signed in as <b>{html.escape(who[1])}</b>.</p>
<div class="approve-row">
<button class="go" id="pair-approve" type="button">{CHECK}Approve</button>
<button class="ghost" id="pair-deny" type="button">{CROSS}Deny</button>
</div>
<p class="fine" id="pair-msg" role="status" aria-live="polite"></p>
</section>"""
    return _page(200, "Sign in this " + (row["device"] or "device") + "?", body)


def _signin_first(path: str) -> Response:
    return RedirectResponse("/auth/oidc?next=" + auth.quote_next(path), status_code=302)


@router.get("/auth/pair")
def pair_entry(request: Request, code: str = ""):
    if not auth.oidc():
        return RedirectResponse("/", status_code=302)
    if not _approver(request):
        nxt = "/auth/pair" + ("?code=" + norm_code(code) if norm_code(code) else "")
        return _signin_first(nxt)
    who = _approver(request)
    c = norm_code(code)
    if c:
        limit("lookup_ip", client_ip(request))
        limit("lookup_all", "*")
        row = db.one("SELECT * FROM pairings WHERE code_hash=?", _hash(c))
        if not _live(row) or row["status"] != "pending":
            return _gone(row)
        return _approve_page(row, who, "code:" + c)
    err = '<p class="fine warn" role="alert">That code doesn\'t match. Check the other screen.</p>' if code else ""
    body = f"""<section class="card ticket approve">
<h1>Enter the code</h1>
<div id="pair-code-form" class="code-form">
<input id="pair-code" name="code" inputmode="text" autocapitalize="characters" spellcheck="false" maxlength="9" placeholder="ABCD-EFGH" aria-label="Code on the other screen" autofocus>
<button class="go" id="pair-code-go" type="button">{CHECK}Continue</button>
</div>
{err}
</section>"""
    return _page(200, "Enter the code", body)


@router.get("/auth/pair/{token}")
def pair_scan(request: Request, token: str):
    if not auth.oidc():
        return RedirectResponse("/", status_code=302)
    if not _approver(request):
        if not SCAN.match(token):
            return _gone(None)
        return _signin_first("/auth/pair/" + token)
    row = _by_scan(token)
    if not _live(row) or row["status"] != "pending":
        return _gone(row)
    return _approve_page(row, _approver(request), token)


class Decide(BaseModel):
    pair: str
    approve: bool


@router.post("/auth/pair/decide")
def pair_decide(request: Request, b: Decide):
    if not auth.oidc():
        raise HTTPException(404)
    _same_origin(request)
    who = _approver(request)
    if not who:
        raise HTTPException(401, "Sign in first")
    limit("decide_ip", client_ip(request))
    if b.pair.startswith("code:"):
        c = norm_code(b.pair[5:])
        if c:
            limit("lookup_ip", client_ip(request))
            limit("lookup_all", "*")
        row = db.one("SELECT * FROM pairings WHERE code_hash=?", _hash(c)) if c else None
    else:
        row = _by_scan(b.pair)
    if not _live(row) or row["status"] != "pending":
        raise HTTPException(410, "That code isn't waiting anymore.")
    status = "approved" if b.approve else "denied"
    with db._lock:
        cur = db.conn().execute(
            "UPDATE pairings SET status=?, user=?, name=?, decided_at=? WHERE id=? AND status='pending' AND expires>?",
            (status, who[0] if b.approve else None, who[1] if b.approve else None, time.time(), row["id"], time.time()))
        if cur.rowcount != 1:
            raise HTTPException(410, "That code isn't waiting anymore.")
    log.info("device sign-in %s by %s (%s)", status, who[0], row["device"])
    return {"ok": True, "status": status, "device": row["device"]}
