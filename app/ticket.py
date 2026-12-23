"""Tickets: a one-time pass for one free song, made for someone without an account.

A listener mints a ticket in Settings and hands the link (/t/<token>) to a friend. The friend types a prompt or a
vibe, and one song is made for them under the shared listener "guest", in a low-priority queue that only uses a
studio no listener is waiting on. Guest songs never feed anyone's taste weights. They show in the Guest section of
every listener's Library, and the same link keeps showing that song until the ticket expires.

A ticket is a share_links row of kind 'genpass': a 256-bit random token (the same shape as share links), single use
(uses_left 1 -> 0 when the prompt is taken), valid TICKET_HOURS, revocable by whoever made it. Nothing under /t/ reads
the sign-in header; the token alone decides. The finished song plays through signed /s/ cast URLs that live until
the ticket expires.
"""
from __future__ import annotations

import html
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from . import auth, db, scheduler, share
from .config import settings

GUEST = "guest"
KIND = "genpass"
TICKET_HOURS = 72
TICKET_OG = "ticket-share-image"   # deploy marker: ticket share previews, and toasts always on top (popover top layer)
PROMPT_MAX = 500
OPEN_CAP = 12          # live tickets one listener can have at once
STATIC = Path(__file__).parent / "static"
ASSETS = {"ticket.js": (STATIC / "ticket.js", "text/javascript; charset=utf-8"),
          "ticket.css": (STATIC / "ticket.css", "text/css; charset=utf-8"),
          "ticket-og.png": (STATIC / "icons" / "ticket-og.png", "image/png")}

router = APIRouter()


def url_for(token: str) -> str:
    return f"/t/{token}"


def _row(token: str) -> dict | None:
    if not isinstance(token, str) or not share._TOKEN.match(token):
        return None
    row = db.one("SELECT * FROM share_links WHERE token=? AND kind=?", token, KIND)
    if not row or (row["expires"] or 0) <= time.time():
        return None
    return row


def _job(token: str) -> dict | None:
    c = scheduler.cluster
    return c.guest_jobs.get(token) if c else None


def status(row: dict) -> tuple[str, dict | None, dict | None]:
    """('open' | 'making' | 'done', track, job). A claimed ticket whose job is gone (failed, or the app restarted)
    is handed back so the holder can try again."""
    t = db.track(row["track_id"]) if row.get("track_id") else None
    if t:
        return "done", t, None
    if (row.get("uses_left") or 0) > 0:
        return "open", None, _job(row["token"])
    job = _job(row["token"])
    if job and job["status"] in ("queued", "making"):
        return "making", None, job
    db.ex("UPDATE share_links SET uses_left=1 WHERE token=? AND track_id IS NULL", row["token"])
    return "open", None, job


def mint(user: str) -> dict:
    now = time.time()
    live = db.one("SELECT COUNT(*) AS n FROM share_links WHERE kind=? AND created_by=? AND expires>?", KIND, user, now)
    if live and live["n"] >= OPEN_CAP:
        raise HTTPException(429, f"You already have {OPEN_CAP} live tickets. Revoke one first.")
    db.ensure_user(GUEST, "Guest")
    token = share.new_token()
    db.ex("""INSERT INTO share_links(token, kind, track_id, created_by, created, expires, uses_left)
             VALUES(?,?,NULL,?,?,?,1)""", token, KIND, user, now, now + TICKET_HOURS * 3600)
    return db.one("SELECT * FROM share_links WHERE token=?", token)


def ticket_json(row: dict) -> dict:
    st, t, _ = status(row)
    return {"token": row["token"], "url": url_for(row["token"]), "created": row["created"],
            "expires": row["expires"], "status": st, "title": t["title"] if t else ""}


def mine(user: str) -> list[dict]:
    rows = db.q("SELECT * FROM share_links WHERE kind=? AND created_by=? AND expires>? ORDER BY created DESC",
                KIND, user, time.time())
    return [ticket_json(r) for r in rows]


def revoke(user: str, token: str) -> bool:
    row = db.one("SELECT token FROM share_links WHERE token=? AND kind=? AND created_by=?", token, KIND, user)
    if not row:
        return False
    db.ex("DELETE FROM share_links WHERE token=? AND kind=?", token, KIND)
    c = scheduler.cluster
    if c and token in c.guest_queue:
        c.guest_queue.remove(token)
        c.guest_jobs.pop(token, None)
    return True


def claim(token: str, prompt: str) -> bool:
    """Single use: only one request can flip uses_left from 1 to 0."""
    with db._lock:
        cur = db.conn().execute("""UPDATE share_links SET uses_left=0 WHERE token=? AND kind=? AND uses_left=1
                                   AND track_id IS NULL AND expires>?""", (token, KIND, time.time()))
        return cur.rowcount == 1


def song_data(t: dict, expires: float) -> dict:
    tok, _ = share.cast_token(t["id"], ttl=max(60, int(expires - time.time())))
    base = f"/s/{tok}"
    return {"title": t["title"], "genre": t["genre"] or "", "mood": t["mood"] or "",
            "caption": t["caption"] or "", "lyrics": t["lyrics"] or "", "instrumental": bool(t["instrumental"]),
            "subtitles": t.get("subtitles") or "", "language": t.get("language") or None,
            "subtitle_language": t.get("subtitle_language") or None,
            "seconds": t["seconds"], "bpm": t["bpm"], "key": t["keyscale"] or "", "hue": t["hue"],
            "audio": base + "/audio.mp3", "cover": base + "/cover.png", "lrc": base + "/lyrics.lrc",
            "mp3": base + "/download.mp3", "flac": base + "/download.flac", "peaks": base + "/peaks"}


# ---------- public routes (no sign-in) ----------

FORM = """<section class="card ticket" id="ticket" aria-labelledby="ticket-title">
  <h1 id="ticket-title">A song, just for you</h1>
  <p class="lead">Someone gave you a ticket for one free song. Tell us what you'd like to hear: a mood, a moment, a story, a style. We'll write it and record it for you.</p>
  <form id="ticket-form" class="ticket-form">
    <label for="ticket-prompt" class="sr">Your song idea</label>
    <textarea id="ticket-prompt" maxlength="500" rows="3" required placeholder="A slow sunny Sunday, coffee, and a little bossa nova"></textarea>
    <div class="seg ticket-voice" role="group" aria-label="Song voice">
      <button type="button" data-ticket-vocals="1" aria-pressed="true">Vocals</button>
      <button type="button" data-ticket-vocals="0" aria-pressed="false">Instrumental</button>
    </div>
    <div class="lang-pair" id="ticket-lang-pair">
      <div class="lang-field">
        <span class="lang-label" id="ticket-lyrics-label">Lyrics</span>
        <div class="lang-drop" id="ticket-lyrics" data-lang-drop="lyrics"></div>
      </div>
      <div class="lang-field">
        <span class="lang-label" id="ticket-subs-label">Subtitles</span>
        <div class="lang-drop" id="ticket-subs" data-lang-drop="subtitles"></div>
        <p class="lang-hint" id="ticket-subs-hint">Choose Lyrics first to add Subtitles.</p>
      </div>
    </div>
    <div class="ticket-row"><span class="hint" id="ticket-count">500 left</span>
      <button type="submit" class="go" id="ticket-go"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a1 1 0 0 1 1 1v9.6a4 4 0 1 1-2-3.46V4a1 1 0 0 1 1-1z"/><path d="M13 4.2c2.6.4 4.6 1.9 5.6 4.3.3.7-.5 1.3-1.1.8-1.1-.9-2.6-1.4-4.5-1.5z"/></svg>Make my song</button></div>
  </form>
  <p class="fine">One song per ticket. This link stops working __EXPIRES__.</p>
</section>
<section class="card ticket" id="making" hidden aria-live="polite">
  <div class="spin" aria-hidden="true"></div>
  <h1>Your song is on its way</h1>
  <p class="lead" id="making-copy">We're writing and recording it now. It usually takes a few minutes. You can keep this page open, or come back to the same link later.</p>
</section>"""


def _expires_phrase(ts: float) -> str:
    left = max(0, ts - time.time())
    h = int(left // 3600)
    if h >= 48:
        return f"in {h // 24} days"
    if h >= 1:
        return f"in {h} hours"
    return "within the hour"


@router.get("/t/-/{name}")
def ticket_asset(name: str):
    hit = ASSETS.get(name)
    if not hit or not hit[0].is_file():
        raise HTTPException(404)
    cache = "public, max-age=86400" if name == "ticket-og.png" else "no-cache"
    return FileResponse(hit[0], media_type=hit[1],
                        headers=dict(share.PUBLIC_HEADERS, **{"Cache-Control": cache}))



OG_TITLE = "You've got a free pass to radio.helv.io"
OG_DESC = "One song, made just for you. Open your ticket and tell us what you'd like to hear."


def og_meta(token: str) -> dict:
    """Social preview for a ticket link. Static and generic: no token in the image, nothing about who sent it.
    Reading it never touches the ticket."""
    base = auth.public_url()
    img = f"{base}/t/-/ticket-og.png"
    return {"og:type": "website", "og:site_name": settings.station_name, "og:title": OG_TITLE,
            "og:description": OG_DESC, "og:url": f"{base}/t/{token}", "og:image": img,
            "og:image:secure_url": img, "og:image:type": "image/png", "og:image:width": "1200",
            "og:image:height": "630", "og:image:alt": OG_TITLE,
            "twitter:card": "summary_large_image", "twitter:title": OG_TITLE, "twitter:description": OG_DESC,
            "twitter:image": img, "twitter:image:alt": OG_TITLE}


def _ticket_page(status_code: int, title: str, body: str, data: dict, og: dict | None = None) -> Response:
    page = share._page(status_code, title, body, data, og)
    doc = page.body.decode().replace(
        '<script src="/s/-/share.js" defer></script>',
        '<link rel="stylesheet" href="/t/-/ticket.css">\n<script src="/s/-/share.js" defer></script>\n<script src="/t/-/ticket.js" defer></script>')
    return Response(doc, status_code=status_code, media_type="text/html; charset=utf-8",
                    headers={k: v for k, v in page.headers.items() if k.lower() not in ("content-length", "content-type")})


@router.get("/t/{token}")
def ticket_page(token: str):
    row = _row(token)
    if not row:
        return share._page(404, "This ticket isn't valid", '<section class="card note"><h1>This ticket isn\'t valid</h1>'
                           '<p>It may have expired or been taken back. Ask whoever sent it for a new one.</p></section>', None, og_meta(""))
    st, t, _ = status(row)
    if st == "done":
        return _ticket_page(200, f"{t['title']} · a song for you", share.PLAYER, song_data(t, row["expires"]), og_meta(token))
    body = FORM.replace("__EXPIRES__", html.escape(_expires_phrase(row["expires"])))
    return _ticket_page(200, "A song, just for you", body, {"ticket": {"status": st}}, og_meta(token))


@router.get("/t/{token}/state")
def ticket_state(token: str):
    row = _row(token)
    if not row:
        raise HTTPException(404, "This ticket isn't valid")
    st, _, job = status(row)
    return {"status": st, "error": (job or {}).get("error", "") if st == "open" else "",
            "expires": row["expires"]}


class Ask(BaseModel):
    prompt: str
    vocals: bool | None = None
    language: str | None = None
    subtitle_language: str | None = None


@router.post("/t/{token}/go")
def ticket_go(token: str, b: Ask):
    row = _row(token)
    if not row:
        raise HTTPException(404, "This ticket isn't valid")
    prompt = " ".join((b.prompt or "").split())[:PROMPT_MAX]
    if len(prompt) < 3:
        raise HTTPException(400, "Tell us a little more about the song you'd like.")
    language = subtitle_language = None
    if b.vocals is not False:
        try:
            language, subtitle_language = db.station_langs(b.language, b.subtitle_language)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if not claim(token, prompt):
        raise HTTPException(409, "This ticket has already been used.")
    c = scheduler.cluster
    if not c:
        db.ex("UPDATE share_links SET uses_left=1 WHERE token=?", token)
        raise HTTPException(503, "The studio isn't ready. Try again in a minute.")
    c.guest_ask(token, prompt, b.vocals, language, subtitle_language)
    return {"status": "making"}
