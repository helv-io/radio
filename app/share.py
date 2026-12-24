"""Public share links: one token, one track, read only.

A share link is the only part of the station that answers without Authelia. Everything under /s/ is
checked here against the token alone; Remote-User is never read, so a forged header buys nothing.
Tokens are 256 random bits (secrets.token_urlsafe(32), 43 URL-safe characters) and are stored as-is
as the primary key of share_links. The same table will carry 'genpass' (generation pass) links later.
"""
from __future__ import annotations

import html
import json
import re
import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from . import audio, db, filenames, og
from .config import settings

STATIC = Path(__file__).parent / "static"
KINDS = ("song", "genpass")           # 'genpass' is reserved; nothing serves it yet
TOKEN_BYTES = 32                      # 256 bits
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
MAX_DAYS = 365

# The share page's own files. Fixed names only: nothing from the request reaches the filesystem.
ASSETS = {
    "share.css": (STATIC / "share.css", "text/css; charset=utf-8"),
    "share.js": (STATIC / "share.js", "text/javascript; charset=utf-8"),
    "fraunces.woff2": (STATIC / "fonts" / "fraunces.woff2", "font/woff2"),
    "jakarta.woff2": (STATIC / "fonts" / "jakarta.woff2", "font/woff2"),
    "icon.svg": (STATIC / "icons" / "radio-icon.svg", "image/svg+xml"),
    "placeholder.png": (STATIC / "icons" / "placeholder.png", "image/png"),
}
MEDIA = {"audio.mp3": "mp3", "audio.flac": "flac", "cover.png": "cover",
         "download.mp3": "mp3", "download.flac": "flac", "lyrics.lrc": "lrc", "peaks": "peaks"}
MIME = {"mp3": "audio/mpeg", "flac": "audio/flac", "cover": "image/png"}

PUBLIC_HEADERS = {
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; media-src 'self'; "
            "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

router = APIRouter()


# ---------- tokens ----------

def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def url_for(token: str) -> str:
    return f"/s/{token}"


def mint_song(user: str, tid: str, days: int | None = None) -> dict:
    """The caller's live share link for this track, made on first ask. The caller must own tid."""
    now = time.time()
    if days is None:
        row = db.one("""SELECT * FROM share_links WHERE kind='song' AND track_id=? AND created_by=?
                        AND (expires IS NULL OR expires>?) ORDER BY expires IS NOT NULL, created DESC LIMIT 1""",
                     tid, user, now)
        if row:
            return row
    expires = now + max(1, min(MAX_DAYS, int(days))) * 86400 if days else None
    token = new_token()
    db.ex("""INSERT INTO share_links(token, kind, track_id, created_by, created, expires, uses_left)
             VALUES(?,?,?,?,?,?,NULL)""", token, "song", tid, user, now, expires)
    return db.one("SELECT * FROM share_links WHERE token=?", token)


def revoke_song(user: str, tid: str) -> int:
    rows = db.q("SELECT token FROM share_links WHERE kind='song' AND track_id=? AND created_by=?", tid, user)
    db.ex("DELETE FROM share_links WHERE kind='song' AND track_id=? AND created_by=?", tid, user)
    return len(rows)


def drop_track(tid: str) -> None:
    """A deleted song takes its links with it."""
    db.ex("DELETE FROM share_links WHERE track_id=?", tid)


def link_json(row: dict) -> dict:
    return {"token": row["token"], "url": url_for(row["token"]), "kind": row["kind"],
            "created": row["created"], "expires": row["expires"]}


class Gone(Exception):
    pass


# ---------- cast links: short-lived signed URLs so a Chromecast / AirPlay receiver can fetch one track's audio ----------
# A receiver has no Authelia cookie, so the player is handed a signed URL under the public /s/ path, which the Authelia
# bypass rule for share links already lets through (same 43-character token shape). The token is
# base64url(expiry: 4 bytes | HMAC-SHA256(track id | expiry), cut to 28 bytes) = 32 bytes = 43 characters. The track is
# found by checking the signature against the songs that exist, so the token works whatever a track id looks like.
# It names one track, dies at its expiry, and any change to it breaks the signature. Nothing is stored.
CAST_TTL = 6 * 3600
_secret_cache: dict = {}


def _cast_secret() -> bytes:
    if "key" not in _secret_cache:
        p = settings.data / "cast_secret"
        if not p.exists():
            settings.data.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(secrets.token_bytes(32))
            tmp.chmod(0o600)
            tmp.replace(p)
        _secret_cache["key"] = p.read_bytes()
    return _secret_cache["key"]


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _mac(tid: str, exp: int) -> bytes:
    msg = b"radio-cast-v1|" + tid.encode() + b"|" + struct.pack(">I", exp)
    return hmac.new(_cast_secret(), msg, hashlib.sha256).digest()[:28]


def cast_token(tid: str, ttl: int = CAST_TTL, now: float | None = None) -> tuple[str, int]:
    exp = int(now if now is not None else time.time()) + ttl
    return _b64(struct.pack(">I", exp) + _mac(tid, exp)), exp


def cast_track(token: str) -> dict | None:
    """The track a signed cast token names, or None (bad shape, bad signature, expired, or the song is gone)."""
    if not isinstance(token, str) or not _TOKEN.match(token):
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=")
    except (ValueError, TypeError):
        return None
    if len(raw) != 32:
        return None
    exp, mac = struct.unpack(">I", raw[:4])[0], raw[4:]
    if exp <= time.time():
        return None
    for row in db.q("SELECT id FROM tracks"):
        if hmac.compare_digest(mac, _mac(row["id"], exp)):
            return db.track(row["id"])
    return None


def resolve(token: str) -> dict:
    """token -> its track row. Raises KeyError (unknown) or Gone (expired)."""
    if not isinstance(token, str) or not _TOKEN.match(token):
        raise KeyError(token)
    signed = cast_track(token)
    if signed:
        return signed
    link = db.one("SELECT * FROM share_links WHERE token=?", token)
    if not link or link["kind"] != "song" or not secrets.compare_digest(link["token"], token):
        raise KeyError(token)
    if link["expires"] is not None and link["expires"] <= time.time():
        raise Gone(token)
    t = db.track(link["track_id"])
    if not t:
        raise KeyError(token)
    if db.track_on_private_station(t):
        raise KeyError(token)
    return t


# ---------- public routes ----------

def _page(status: int, title: str, body: str, data: dict | None = None, og: dict | None = None) -> HTMLResponse:
    meta = ""
    for k, v in (og or {}).items():
        attr = "name" if k.startswith("twitter:") else "property"
        meta += f'<meta {attr}="{k}" content="{html.escape(str(v), quote=True)}">\n'
    blob = json.dumps(data or {}, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#f7efe6">
<title>{html.escape(title)}</title>
{meta}<link rel="icon" href="/s/-/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/s/-/share.css">
<script src="/s/-/share.js" defer></script>
</head>
<body>
<div class="glow"></div>
<main class="share">
<header class="brand"><img src="/s/-/icon.svg" alt="" width="30" height="30"><span>{html.escape(settings.station_name)}</span></header>
{body}
</main>
<script type="application/json" id="share-data">{blob}</script>
</body>
</html>"""
    headers = dict(PUBLIC_HEADERS, **{"Cache-Control": "no-store", "Content-Security-Policy": PAGE_CSP})
    return HTMLResponse(doc, status_code=status, headers=headers)


def _missing(status: int = 404) -> HTMLResponse:
    from . import auth
    m = auth.site_meta("/s/")
    if status == 410:
        return _page(410, "This link has expired", '<section class="card note"><h1>This link has expired</h1>'
                     '<p>Whoever shared this song set it to stop working after a while. Ask them for a fresh link.</p></section>', None, m)
    return _page(404, "Nothing here", '<section class="card note"><h1>Nothing to play here</h1>'
                 '<p>This share link doesn\'t exist, or the song was taken down.</p></section>', None, m)


PLAYER = """<section class="card player" aria-label="Shared song">
  <div class="art-wrap"><img class="art" id="art" src="/s/-/placeholder.png" alt=""></div>
  <div class="now"><h1 id="title"></h1><p class="meta" id="meta"></p></div>
  <div class="bar" id="bar" role="slider" tabindex="0" aria-label="Seek" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><span></span><canvas id="wave" aria-hidden="true"></canvas></div>
  <div class="times"><span id="pos">0:00</span><span id="dur">0:00</span></div>
  <div class="transport">
    <button id="play" class="play" type="button" aria-label="Play">
      <svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13a1 1 0 0 0 1.5.9l10.4-6.5a1 1 0 0 0 0-1.8L9.5 4.6A1 1 0 0 0 8 5.5z"/></svg>
      <svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><rect x="6.5" y="5" width="4" height="14" rx="1.4"/><rect x="13.5" y="5" width="4" height="14" rx="1.4"/></svg>
    </button>
  </div>
  <div class="track-actions"><span class="ta-label">Download</span>
    <a class="pill" href="" id="dl-mp3" download>MP3</a><a class="pill" href="" id="dl-flac" download>FLAC</a></div>
  <div class="more-wrap">
    <button id="more" class="more-btn" type="button" aria-label="More" aria-haspopup="menu" aria-expanded="false" aria-controls="more-menu">
      <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="18" cy="12" r="1.7"/></svg>
    </button>
    <div id="more-menu" class="more-menu" role="menu" hidden>
      <a role="menuitem" class="more-item" href="" id="dl-mp3-m" download>Download MP3</a>
      <a role="menuitem" class="more-item" href="" id="dl-flac-m" download>Download FLAC</a>
    </div>
  </div>
  <audio id="audio" preload="metadata"></audio>
</section>
<section class="card words" id="words" hidden>
  <p class="caption" id="caption"></p>
  <div id="lyrics"></div>
</section>"""


@router.get("/s/-/{name}")
def share_asset(name: str):
    hit = ASSETS.get(name)
    if not hit or not hit[0].is_file():
        raise HTTPException(404)
    # The page's script and stylesheet revalidate on every load (like the ticket page's own files), so a fix to the
    # public pages reaches phones right away instead of after up to an hour of cached copies.
    cache = "no-cache" if name in ("share.css", "share.js") else "public, max-age=3600"
    return FileResponse(hit[0], media_type=hit[1],
                        headers=dict(PUBLIC_HEADERS, **{"Cache-Control": cache}))


@router.get("/s/{token}")
def share_page(token: str, request: Request):
    try:
        t = resolve(token)
    except Gone:
        return _missing(410)
    except KeyError:
        return _missing(404)
    base = f"/s/{token}"
    data = {
        "title": t["title"], "genre": t["genre"] or "", "mood": t["mood"] or "",
        "caption": t["caption"] or "", "lyrics": t["lyrics"] or "", "instrumental": bool(t["instrumental"]),
        "subtitles": t.get("subtitles") or "", "language": t.get("language") or None,
        "subtitle_language": t.get("subtitle_language") or None,
        "seconds": t["seconds"], "bpm": t["bpm"], "key": t["keyscale"] or "", "hue": t["hue"],
        "audio": base + "/audio.mp3", "cover": base + "/cover.png", "lrc": base + "/lyrics.lrc",
        "mp3": base + "/download.mp3", "flac": base + "/download.flac", "peaks": base + "/peaks",
    }
    from . import auth
    pub = auth.public_url()
    desc = " · ".join(x for x in (t["genre"], t["mood"]) if x) or settings.station_name
    # A 1200x630 card with the cover and title; og:url leaves the share token out.
    meta = og.meta(t["title"], desc, f"{pub}/s/", f"{pub}{base}/card.png", alt=t["title"], kind="music.song")
    return _page(200, f"{t['title']} · {settings.station_name}", PLAYER, data, meta)


@router.get("/s/{token}/{name}")
def share_media(token: str, name: str):
    if name == "card.png":
        try:
            t = resolve(token)
        except (KeyError, Gone):
            raise HTTPException(404)
        detail = " · ".join(x for x in (t["genre"], t["mood"]) if x)
        png = og.song_card(t["title"], detail, audio.track_paths(t["user"], t["id"], t.get("filename"))["cover"])
        return Response(png, media_type="image/png", headers=dict(PUBLIC_HEADERS, **{"Cache-Control": "public, max-age=3600"}))
    kind = MEDIA.get(name)
    if not kind:
        raise HTTPException(404)
    try:
        t = resolve(token)
    except (KeyError, Gone):
        raise HTTPException(404)
    if kind == "peaks":
        peaks = audio.ensure_peaks(t["user"], t["id"], t.get("filename"))
        return Response(json.dumps({"peaks": peaks}), media_type="application/json",
                        headers=dict(PUBLIC_HEADERS, **{"Cache-Control": "no-cache"}))
    if kind == "lrc":
        p = audio.lrc_path(t["user"], t["id"], t.get("filename"))
        text = ""
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                text = ""
        return Response(text, media_type="text/plain; charset=utf-8",
                        headers=dict(PUBLIC_HEADERS, **{"Cache-Control": "no-cache"}))
    p = audio.track_paths(t["user"], t["id"], t.get("filename"))[kind]
    if not p.is_file():
        raise HTTPException(404)
    headers = dict(PUBLIC_HEADERS, **{"Cache-Control": "private, max-age=300"})
    if name.startswith("download."):
        fname = filenames.download_filename(t["title"], None, kind, stem=t.get("filename"))
        headers["Content-Disposition"] = filenames.content_disposition(fname)
    return FileResponse(p, media_type=MIME[kind], headers=headers)
