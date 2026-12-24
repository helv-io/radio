"""radio.helv.io orchestrator: player UI, API, media, and the generation cluster."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from . import __version__, audio, auth, db, filenames, lora, og, maestro, pair, scheduler, share, ticket, tuning
from .workers import composer_credit, credit_display
from .config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("radio")
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.conn()
    audio.sweep_generation_leftovers()
    scheduler.cluster = scheduler.Cluster()
    task = asyncio.create_task(scheduler.cluster.run())
    try:
        yield
    finally:
        if scheduler.cluster:
            await scheduler.cluster.shutdown()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


app = FastAPI(title="radio.helv.io", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
app.middleware("http")(auth.gate)   # OIDC mode: a session for everything outside /s/, /t/, /auth/
app.include_router(auth.router)    # /auth/: login, callback, logout, invite pages
app.include_router(pair.router)    # /auth/pair: sign in with another device (QR code)
app.include_router(share.router)   # /s/<token>: public share and cast links
app.include_router(ticket.router)  # /t/<token>: one-song tickets (public)


def user_of(request: Request) -> str:
    u, name = auth.current_user(request)
    if not u:
        raise HTTPException(401, "Sign in first")
    if u.lower() == ticket.GUEST:
        raise HTTPException(403, "guest is reserved for ticket songs")
    db.ensure_user(u, name)
    return u


def cl() -> scheduler.Cluster:
    assert scheduler.cluster
    return scheduler.cluster


def owned(user: str, tid: str) -> dict:
    t = db.track(tid)
    if not t or t["user"] != user:
        raise HTTPException(404, "No such track")
    return t


def readable(user: str, tid: str) -> dict:
    """The caller's own song, or a ticket song from the shared Guest section (listen and download only)."""
    t = db.track(tid)
    if not t or t["user"] not in (user, ticket.GUEST):
        raise HTTPException(404, "No such track")
    return t


def node_label(name: str) -> str:
    """The name a worker reports for itself (RADIO_NODE on its host); the configured name until it has."""
    c = scheduler.cluster
    return c.registry.label(name) if c and name else name


def node_text(text: str) -> str:
    c = scheduler.cluster
    return credit_display(c.registry.relabel(text) if c and text else text)


def track_json(t: dict | None, source: str = "fresh") -> dict | None:
    if not t:
        return None
    return {"id": t["id"], "title": t["title"], "artist": t["user"], "genre": t["genre"], "mood": t["mood"],
            "instrumental": bool(t["instrumental"]), "seconds": t["seconds"], "bpm": t["bpm"], "key": t["keyscale"],
            "node": node_label(t["node"]), "composer": node_text(t["composer"]), "gen_seconds": t["gen_seconds"], "hue": t["hue"],
            "rating": t["rating"], "plays": t["plays"], "created": t["created"], "source": source,
        "station_id": t.get("station_id"), "is_single": bool(t.get("is_single")),
            "cover": cover_url(t), "mp3": f"/media/{t['id']}.mp3", "flac": f"/media/{t['id']}.flac",
            "subtitles": t.get("subtitles") or "", "language": t.get("language") or None,
            "subtitle_language": t.get("subtitle_language") or None}


def cover_url(t: dict) -> str:
    """Versioned by the file's mtime, so a repainted cover is a new URL (covers are cached as immutable)."""
    try:
        v = int(audio.track_paths(t["user"], t["id"], t.get("filename"))["cover"].stat().st_mtime)
        return f"/media/{t['id']}~{v}.png"
    except OSError:
        return f"/media/{t['id']}.png"


@app.get("/healthz")
def healthz(request: Request):
    c = scheduler.cluster
    if auth.oidc() and not auth.loopback(request) and not auth.session(request):
        return {"ok": True, "version": __version__}   # the public part: no worker names to strangers
    return {"ok": True, "version": __version__,
            "nodes": {n.name: n.healthy for n in c.nodes} if c else {},
            "capabilities": c.registry.summary() if c else {}}


@app.get("/api/state")
def state(request: Request):
    user = user_of(request)
    st = cl().station(user)
    u = db.one("SELECT display FROM users WHERE name=?", user)
    lib = db.one("SELECT COUNT(*) n FROM tracks WHERE user=? AND is_single=0 AND station_id IS NULL", user)["n"]
    active_sub = db.sub_station(user, st.active_station_id) if st.active_station_id else None
    if st.active_station_id and not active_sub:
        # Keep the listener tuned: a missing lookup must not drop playback back onto Vibe.
        active_sub = {"id": st.active_station_id, "user": user, "title": "Station",
                      "description": "", "language": None, "subtitle": None, "vocals": True, "created": 0, "track_count": 0}
    return {
        "user": user, "display": (u or {}).get("display") or user, "settings": db.user_settings(user),
        "genres": maestro.GENRES, "moods": maestro.MOODS, "current": track_json(db.track(st.current)) if st.current else None,
        "upcoming": len(st.upcoming), "library": lib, "error": st.error, "active": st.active(),
        "started_at": st.track_started if st.current else None,
        "elapsed": round(time.time() - st.track_started, 3) if st.current and st.track_started else None,
        "mp3_bitrate": settings.mp3_bitrate,
        "making": [job_public(j) for j in st.inflight if j["epoch"] == st.epoch],
        "nodes": [n.public() for n in cl().nodes],
        "active_station": active_sub,
        "wait_fresh": bool(st.wait_fresh),
        "sub_stations": db.sub_stations(user),
        "singles_making": cl().user_single_jobs(user),
        "version": __version__,
    }


class Beat(BaseModel):
    playing: bool = True
    track_id: str | None = None
    position: float | None = None


@app.post("/api/heartbeat")
def heartbeat(b: Beat, request: Request):
    user = user_of(request)
    st = cl().station(user)
    was = st.active()
    st.playing, st.last_seen = b.playing, time.time()
    if b.playing and not was:
        cl().kick()
    return {"ok": True, "upcoming": len(st.upcoming)}


@app.post("/api/next")
def next_track(request: Request):
    user = user_of(request)
    c = cl()
    st = c.station(user)
    st.playing, st.last_seen = True, time.time()
    t, source = c.next_track(st)
    if not t:
        c.kick()
        return JSONResponse({"waiting": True, "wait_fresh": bool(st.wait_fresh), "making": len(st.inflight)}, status_code=202)
    st.current = t["id"]
    st.track_started = time.time()
    db.ex("UPDATE tracks SET plays=plays+1 WHERE id=?", t["id"])
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", user, t["id"], time.time(), source)
    c.kick()
    return track_json(db.track(t["id"]), source)


class Replay(BaseModel):
    track_id: str


@app.post("/api/replay")
def replay(b: Replay, request: Request):
    """Play a song again from history."""
    user = user_of(request)
    t = readable(user, b.track_id)
    st = cl().station(user)
    st.current, st.playing, st.last_seen = t["id"], True, time.time()
    st.track_started = st.last_seen
    db.ex("UPDATE tracks SET plays=plays+1 WHERE id=?", t["id"])
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", user, t["id"], time.time(), "replay")
    db.event(user, "repeat", None, t["id"])
    return track_json(db.track(t["id"]), "replay")


@app.get("/api/peek")
def peek(request: Request):
    """The track /api/next is expected to play next, without taking it or counting a play (so the player can preload it).

    Returns null while the station is waiting for a fresh song. A replay picked here is held, and /api/next plays it."""
    user = user_of(request)
    c = cl()
    t, source = c.peek_next(c.station(user))
    return track_json(t, source) if t else None


class Skip(BaseModel):
    track_id: str
    position: float = 0


@app.post("/api/skip")
def skip(b: Skip, request: Request):
    user = user_of(request)
    t = owned(user, b.track_id)
    if not t.get("is_single") and not t.get("station_id"):
        db.event(user, "skip", f"{b.position:.0f}", b.track_id)
    return {"ok": True}


class Rate(BaseModel):
    track_id: str
    value: int  # 1 like, -1 dislike, 0 clear


@app.post("/api/rate")
def rate(b: Rate, request: Request):
    user = user_of(request)
    t = owned(user, b.track_id)
    v = max(-1, min(1, b.value))
    db.ex("UPDATE tracks SET rating=? WHERE id=?", v, b.track_id)
    st = cl().station(user)
    if not t.get("is_single") and not t.get("station_id"):
        db.event(user, {1: "like", -1: "dislike", 0: "unrate"}[v], None, b.track_id)
        if not st.active_station_id:
            st.prompts.clear()  # re-plan with the new taste; keep what's already rendered unless disliked
    if v < 0:
        st.upcoming = type(st.upcoming)(x for x in st.upcoming if x != b.track_id)
    cl().kick()
    return {"ok": True, "rating": v}


class Prefs(BaseModel):
    genre: str | None = None            # legacy single genre (older clients)
    genres: list[str] | str | None = None
    mood: str | None = None

    @field_validator("genres", mode="before")
    @classmethod
    def _genres(cls, v):
        return db.norm_genres(v) if v is not None else None
    vocals: bool | None = None
    format: str | None = None
    energy: str | None = None           # personal answers; plain words, not a prompt
    scene: str | None = None
    era: str | None = None
    instruments: list[str] | str | None = None
    hidden_ideas: list[str] | None = None


@app.post("/api/settings")
def save_settings(b: Prefs, request: Request):
    user = user_of(request)
    s = db.user_settings(user)
    retune = False
    if b.genres is not None or b.genre is not None:
        gs = db.norm_genres(b.genres if b.genres is not None else b.genre)
        retune |= gs != s.get("genres")
        s["genres"] = gs
        s["genre"] = db.genre_label(gs)
        db.event(user, "genre", s["genre"])
    if b.mood is not None:
        md = " ".join(b.mood.split())[:int(tuning.get("mood_chars"))]
        retune |= md != s.get("mood")
        s["mood"] = md
        db.event(user, "mood", md)
    if b.vocals is not None:
        retune |= b.vocals != s.get("vocals")
        s["vocals"] = b.vocals
        db.event(user, "vocals", "on" if b.vocals else "off")
    if b.format in ("mp3", "flac"):
        s["format"] = b.format
    if b.energy is not None:
        val = db.clip_text(b.energy, 120)
        retune |= val != (s.get("energy") or "")
        s["energy"] = val
        db.event(user, "energy", val)
    if b.scene is not None:
        val = db.clip_text(b.scene, 120)
        retune |= val != (s.get("scene") or "")
        s["scene"] = val
        db.event(user, "scene", val)
    if b.era is not None:
        val = db.clip_text(b.era, 120)
        retune |= val != (s.get("era") or "")
        s["era"] = val
        db.event(user, "era", val)
    if b.instruments is not None:
        inst = db.norm_list(b.instruments, 4, 40)
        retune |= inst != (s.get("instruments") or [])
        s["instruments"] = inst
        db.event(user, "instruments", ", ".join(inst))
    if b.hidden_ideas is not None:
        s["hidden_ideas"] = db.norm_list(b.hidden_ideas, 16, 120)
    db.save_settings(user, s)
    if retune:
        cl().retune(cl().station(user))
    return {"ok": True, "settings": s}


class Steer(BaseModel):
    text: str


@app.post("/api/steer")
def steer(b: Steer, request: Request):
    user = user_of(request)
    text = " ".join(b.text.split())[:300]
    if not text:
        raise HTTPException(400, "Say something about what you'd like to hear")
    db.event(user, "steer", text)
    cl().retune(cl().station(user))
    return {"ok": True}


class VibePlay(Prefs):
    steer: str | None = None


@app.post("/api/vibe/play")
def vibe_play(b: VibePlay | None, request: Request):
    """Save Vibe selection, stamp it with current time-of-day + weekday logic, and craft a fresh song (no decoy)."""
    user = user_of(request)
    s = db.user_settings(user)
    if b is not None:
        if b.genres is not None or b.genre is not None:
            gs = db.norm_genres(b.genres if b.genres is not None else b.genre)
            s["genres"] = gs
            s["genre"] = db.genre_label(gs)
        if b.mood is not None:
            s["mood"] = " ".join(b.mood.split())[:int(tuning.get("mood_chars"))]
        if b.vocals is not None:
            s["vocals"] = b.vocals
        if b.format in ("mp3", "flac"):
            s["format"] = b.format
        if b.energy is not None:
            s["energy"] = db.clip_text(b.energy, 120)
        if b.scene is not None:
            s["scene"] = db.clip_text(b.scene, 120)
        if b.era is not None:
            s["era"] = db.clip_text(b.era, 120)
        if b.instruments is not None:
            s["instruments"] = db.norm_list(b.instruments, 4, 40)
        if b.steer is not None:
            st_txt = " ".join(b.steer.split())[:300]
            if st_txt:
                db.event(user, "steer", st_txt)
        db.save_settings(user, s)
    # Stamp selection with current timestamp so Maestro's time-of-day + weekday/weekend taste model learns it.
    stamp = {
        "genres": list(s.get("genres") or []), "mood": s.get("mood") or "",
        "vocals": bool(s.get("vocals", True)), "energy": s.get("energy") or "",
        "scene": s.get("scene") or "", "era": s.get("era") or "",
        "instruments": list(s.get("instruments") or []),
    }
    db.event(user, "vibe_play", json.dumps(stamp, ensure_ascii=False))
    c = cl()
    st = c.station(user)
    c.play_vibe(st)
    return {"ok": True, "waiting": True, "wait_fresh": True, "settings": s}


# ---------- Sub-stations (immutable text-only stations, max 500 chars) ----------

class StationCreate(BaseModel):
    description: str
    title: str | None = None
    language: str | None = None
    subtitle: str | None = None
    vocals: bool | None = None


class StationRename(BaseModel):
    title: str | None = None
    language: str | None = None
    subtitle: str | None = None
    vocals: bool | None = None
    lora_id: str | None = None
    private: bool | None = None


class StationPlay(BaseModel):
    fresh: bool = False


@app.get("/api/stations")
def list_stations(request: Request):
    user = user_of(request)
    st = cl().station(user)
    return {"items": db.sub_stations(user), "active": st.active_station_id}


@app.post("/api/stations")
def create_station(b: StationCreate, request: Request):
    user = user_of(request)
    try:
        vocals = True if b.vocals is None else bool(b.vocals)
        language = None if not vocals else b.language
        subtitle = None if not vocals else b.subtitle
        row = db.create_sub_station(user, b.description, b.title, language, subtitle, vocals)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "station": row}


@app.patch("/api/stations/{sid}")
def rename_station(sid: str, b: StationRename, request: Request):
    user = user_of(request)
    fields = b.model_fields_set
    if not fields.intersection({"title", "language", "subtitle", "vocals", "lora_id", "private"}):
        raise HTTPException(400, "Nothing to update")
    try:
        vocals = b.vocals if "vocals" in fields else ...
        instrumental = vocals is False
        row = db.update_sub_station(
            user, sid,
            title=b.title if "title" in fields else None,
            language=None if instrumental else (b.language if "language" in fields else ...),
            subtitle=None if instrumental else (b.subtitle if "subtitle" in fields else ...),
            vocals=vocals,
            lora_id=b.lora_id if "lora_id" in fields else ...,
            private=b.private if "private" in fields else ...,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not row:
        raise HTTPException(404, "Station not found")
    if row.get("private"):
        lora.hide_station_shares(user, [sid])
    return {"ok": True, "station": row}


@app.get("/api/stations/{sid}/tracks")
def station_tracks(sid: str, request: Request):
    viewer = _viewer(request)
    if not viewer or not db.sub_station(viewer, sid):
        return public_station_data(sid)   # shared station: read-only view of its existing songs
    user = viewer
    row = db.sub_station(user, sid)
    if not row:
        raise HTTPException(404, "Station not found")
    rows = db.q("""SELECT * FROM tracks WHERE user=? AND station_id=? AND is_single=0
                   ORDER BY created DESC LIMIT 100""", user, sid)
    return {"station": row, "items": [track_json(r, "station") for r in rows]}


@app.post("/api/stations/{sid}/play")
def play_station(sid: str, request: Request, b: StationPlay | None = None):
    user = user_of(request)
    row = db.sub_station(user, sid)
    if not row:
        raise HTTPException(404, "Station not found")
    c = cl()
    st = c.station(user)
    c.play_sub_station(st, sid, fresh=bool(b and b.fresh))
    if st.wait_fresh:
        return JSONResponse({"ok": True, "waiting": True, "wait_fresh": True, "station": row}, status_code=202)
    t, source = c.next_track(st)
    if not t:
        return JSONResponse({"ok": True, "waiting": True, "wait_fresh": True, "station": row}, status_code=202)
    st.current = t["id"]
    st.track_started = time.time()
    db.ex("UPDATE tracks SET plays=plays+1 WHERE id=?", t["id"])
    db.ex("INSERT INTO plays(user, track_id, ts, source) VALUES(?,?,?,?)", user, t["id"], time.time(), source)
    c.kick()
    return {"ok": True, "waiting": False, "station": row, "track": track_json(db.track(t["id"]), source)}


@app.post("/api/stations/exit")
def exit_station(request: Request):
    """Return from a sub-station to the listener's main Vibe radio without forcing a retune."""
    user = user_of(request)
    c = cl()
    st = c.station(user)
    if st.active_station_id is not None:
        c.tune(st, None)
        st.wait_fresh = False
        st.peeked = None
        st.epoch += 1
        st.prompts.clear()
        st.upcoming.clear()
        c.kick()
    return {"ok": True}


@app.delete("/api/stations/{sid}")
def delete_station(sid: str, request: Request, mode: str = Query(...)):
    """Delete a sub-station: mode='delete' removes its songs, mode='transfer' moves them to main library."""
    user = user_of(request)
    if mode not in ("delete", "transfer"):
        raise HTTPException(400, "mode must be 'delete' or 'transfer'")
    row = db.sub_station(user, sid)
    if not row:
        raise HTTPException(404, "Station not found")
    tracks = db.q("SELECT * FROM tracks WHERE user=? AND station_id=? AND is_single=0", user, sid)
    st = cl().station(user)
    if mode == "delete":
        for t in tracks:
            _purge_track(user, t, st)
    else:
        db.ex("UPDATE tracks SET station_id=NULL WHERE user=? AND station_id=? AND is_single=0", user, sid)
    db.ex("DELETE FROM sub_stations WHERE user=? AND id=?", user, sid)
    st.prompts = type(st.prompts)(p for p in st.prompts if p.get("station_id") != sid)
    if st.active_station_id == sid:
        cl().tune(st, None)
        st.wait_fresh = False
        st.peeked = None
        st.epoch += 1
        st.prompts.clear()
        st.upcoming.clear()
        cl().kick()
    return {"ok": True, "mode": mode, "affected": len(tracks)}


# ---------- Logged-in user Singles ("<User>'s Singles": isolated one-off songs) ----------

class SingleAsk(BaseModel):
    prompt: str
    vocals: bool | None = None
    language: str | None = None
    subtitle_language: str | None = None


SINGLE_JOB_KEYS = ("id", "status", "prompt", "vocals", "language", "subtitle_language",
                   "title", "error", "track_id", "queued")


@app.get("/api/singles")
def list_singles(request: Request):
    user = user_of(request)
    u = db.one("SELECT display FROM users WHERE name=?", user)
    rows = db.q("SELECT * FROM tracks WHERE user=? AND is_single=1 ORDER BY created DESC LIMIT 100", user)
    return {
        "owner": (u or {}).get("display") or user,
        "items": [track_json(r, "single") for r in rows],
        "making": cl().user_single_jobs(user),
    }


@app.post("/api/singles")
def create_single(b: SingleAsk, request: Request):
    user = user_of(request)
    prompt = " ".join((b.prompt or "").split())
    if not prompt:
        raise HTTPException(400, "Describe the song you want to make")
    if len(prompt) > 500:
        raise HTTPException(400, "Description must be 500 characters or fewer")
    language = subtitle_language = None
    if b.vocals is not False:
        try:
            language, subtitle_language = db.station_langs(b.language, b.subtitle_language)
        except ValueError as e:
            raise HTTPException(400, str(e))
    job = cl().single_ask(user, prompt, b.vocals, language, subtitle_language)
    return JSONResponse({"ok": True, "job": {k: job.get(k) for k in SINGLE_JOB_KEYS}}, status_code=202)


@app.get("/api/singles/jobs/{job_id}")
def single_job_status(job_id: str, request: Request):
    user = user_of(request)
    job = cl().single_jobs.get(job_id)
    if not job or job["user"] != user:
        raise HTTPException(404, "Job not found")
    out = {k: job.get(k) for k in SINGLE_JOB_KEYS}
    if job.get("track_id"):
        t = db.track(job["track_id"])
        if t:
            out["track"] = track_json(t, "single")
    return out


@app.post("/api/singles/{tid}/add-to-library")
def single_add_to_library(tid: str, request: Request):
    user = user_of(request)
    t = owned(user, tid)
    if not t.get("is_single"):
        return {"ok": True, "track": track_json(t, "library")}
    db.ex("UPDATE tracks SET is_single=0, station_id=NULL WHERE id=? AND user=?", tid, user)
    return {"ok": True, "track": track_json(db.track(tid), "library")}


def _drop_single(user: str, t: dict, st) -> bool:
    """Delete one single of this user. Files are removed only when no other track of the user still uses them.
    Returns True when the single was the song currently playing (playback is then stopped)."""
    paths = list(audio.track_paths(user, t["id"], t.get("filename")).values())
    paths.append(audio.lrc_path(user, t["id"], t.get("filename")))
    paths.append(audio.peaks_path(user, t["id"], t.get("filename")))
    was_current = st.current == t["id"]
    db.ex("DELETE FROM events WHERE user=? AND track_id=?", user, t["id"])
    db.ex("DELETE FROM plays WHERE user=? AND track_id=?", user, t["id"])
    db.ex("DELETE FROM tracks WHERE id=? AND user=? AND is_single=1", t["id"], user)
    share.drop_track(t["id"])
    st.upcoming = type(st.upcoming)(x for x in st.upcoming if x != t["id"])
    if was_current:
        st.current = None
        st.track_started = None
    others = db.q("SELECT id, filename FROM tracks WHERE user=?", user)
    used = set()
    for o in others:
        used.update(audio.track_paths(user, o["id"], o.get("filename")).values())
        used.add(audio.lrc_path(user, o["id"], o.get("filename")))
        used.add(audio.peaks_path(user, o["id"], o.get("filename")))
    for path in paths:
        if path not in used:
            path.unlink(missing_ok=True)
    return was_current


@app.delete("/api/singles/{tid}")
def delete_single(tid: str, request: Request):
    """Remove one of the caller's singles: its row, and its audio and cover files if nothing else uses them."""
    user = user_of(request)
    t = owned(user, tid)
    if not t.get("is_single"):
        raise HTTPException(404, "No such single")   # promoted or library songs are never touched here
    stopped = _drop_single(user, t, cl().station(user))
    return {"ok": True, "deleted": 1, "stopped": stopped}


@app.delete("/api/singles")
def clear_singles(request: Request):
    """Remove all of the caller's singles. Library songs, including promoted singles, stay."""
    user = user_of(request)
    st = cl().station(user)
    rows = db.q("SELECT * FROM tracks WHERE user=? AND is_single=1", user)
    stopped = False
    for t in rows:
        stopped = _drop_single(user, t, st) or stopped
    return {"ok": True, "deleted": len(rows), "stopped": stopped}


def _one_edit(a: str, b: str) -> bool:
    """True when a and b are equal or a single insertion, deletion, or substitution apart."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    i = j = 0
    used = False
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        if used:
            return False
        used = True
        if len(a) == len(b):
            i += 1
            j += 1
        elif len(a) > len(b):
            i += 1
        else:
            j += 1
    return True


def track_matches(q: str, title: str = "", artist: str = "", genre: str = "",
                  lyrics: str = "", caption: str = "", mood: str = "") -> bool:
    """Slightly fuzzy: case-insensitive tokens, substring, hyphen-insensitive, one typo per word."""
    hay = " ".join(x for x in (title, artist, genre, lyrics, caption, mood) if x).lower()
    tokens = [t for t in (q or "").lower().split() if t][:8]
    if not tokens:
        return True
    squish = re.sub(r"[^a-z0-9]+", "", hay)
    words = re.findall(r"[a-z0-9]+", hay)
    for tok in tokens:
        if tok in hay:
            continue
        flat = re.sub(r"[^a-z0-9]+", "", tok)
        if flat and flat in squish:
            continue
        if len(flat) < 3 or not any(abs(len(w) - len(flat)) <= 1 and _one_edit(flat, w) for w in words):
            return False
    return True


def split_genre(genre: str) -> list[str]:
    """'lo-fi + Jazz' -> ['lo-fi', 'Jazz']. Blends are stored joined with ' + '."""
    out = []
    for part in re.split(r"\s*\+\s*", genre or ""):
        part = " ".join(part.split())[:40]
        if part:
            out.append(part)
    return out


def _multi(values: list[str], limit: int = 12) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        g = " ".join(str(raw).split())[:40]
        key = g.lower()
        if g and key not in seen:
            seen.add(key)
            out.append(g)
        if len(out) >= limit:
            break
    return out


def _clamp_num(v: float | None, lo: float, hi: float) -> float | None:
    if v is None:
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n:  # NaN
        return None
    return max(lo, min(hi, n))


# A few bpm / seconds of slack so a near miss still counts. The open ends of the
# slider are omitted by the client, which is what keeps songs with no bpm in the list.
BPM_SLACK = 4
DUR_SLACK = 15

_LIBRARY_SORTS = {
    "newest": "t.created DESC, t.id DESC",
    "oldest": "t.created ASC, t.id ASC",
    "plays": "t.plays DESC, t.created DESC, t.id DESC",
    "longest": "COALESCE(t.seconds, 0) DESC, t.created DESC",
    "shortest": "CASE WHEN t.seconds IS NULL OR t.seconds <= 0 THEN 1 ELSE 0 END, t.seconds ASC, t.created DESC",
    "az": "t.title COLLATE NOCASE ASC, t.id ASC",
    "bpm": "t.bpm IS NULL OR t.bpm <= 0, t.bpm DESC, t.created DESC",
}


def listen_window(now: float, tz_min: int) -> tuple[float, float]:
    """UTC timestamps for local midnight and the Monday that opens this local week."""
    tz_min = max(-14 * 60, min(14 * 60, int(tz_min)))
    shift = tz_min * 60
    local = now + shift
    today_local = local - (local % 86400)
    weekday = (int(today_local // 86400) + 3) % 7  # Monday = 0; epoch was a Thursday
    week_local = today_local - weekday * 86400
    return today_local - shift, week_local - shift


def _library_item(r: dict) -> dict:
    return dict(track_json(r, r.get("source")), played_at=r.get("played_at"))


@app.get("/api/library/facets")
def library_facets(request: Request):
    """Distinct genres and moods, plus the bpm and duration span, from this listener's songs."""
    user = user_of(request)
    rows = db.q("SELECT genre, mood, bpm, seconds FROM tracks WHERE user=? AND is_single=0 AND station_id IS NULL", user)
    genres: dict[str, str] = {}
    moods: dict[str, str] = {}
    bpms: list[int] = []
    secs: list[float] = []
    for r in rows:
        for part in split_genre(r.get("genre") or ""):
            genres.setdefault(part.lower(), part)
        mood = " ".join((r.get("mood") or "").split())
        if mood:
            moods.setdefault(mood.lower(), mood)
        if r.get("bpm"):
            bpms.append(int(r["bpm"]))
        if r.get("seconds"):
            secs.append(float(r["seconds"]))
    return {
        "genres": [genres[k] for k in sorted(genres)],
        "moods": [moods[k] for k in sorted(moods)],
        "bpm": {"min": min(bpms), "max": max(bpms)} if bpms else None,
        "seconds": {"min": int(min(secs)), "max": int(max(secs) + 0.999)} if secs else None,
    }


@app.get("/api/library")
def library(
    request: Request,
    limit: int = 24,
    offset: int = 0,
    q: str = "",
    genres: list[str] = Query(default=[]),
    moods: list[str] = Query(default=[]),
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    dur_min: float | None = None,
    dur_max: float | None = None,
    voice: str = "all",
    rating: str = "all",
    sort: str = "newest",
):
    """The listener's songs, one row each, filterable and sortable. Newest added is the default order.
    `q` matches title, artist, genre, lyrics, caption and mood, with the same light fuzzy match as before.
    Genre chips match a blend if any part of it ('lo-fi + Jazz') is selected. Narrowing BPM or duration
    drops songs that have no value there; leaving the slider at its ends does not send those params."""
    user = user_of(request)
    limit, offset = min(100, max(1, limit)), max(0, offset)
    where = ["t.user=?", "t.is_single=0", "t.station_id IS NULL"]
    args: list = [user]
    picked_genres = _multi(genres)
    bpm_lo, bpm_hi = _clamp_num(bpm_min, 0, 400), _clamp_num(bpm_max, 0, 400)
    if bpm_lo is not None and bpm_hi is not None and bpm_lo > bpm_hi:
        bpm_lo, bpm_hi = bpm_hi, bpm_lo
    if bpm_lo is not None or bpm_hi is not None:
        where.append("t.bpm IS NOT NULL AND t.bpm > 0 AND t.bpm BETWEEN ? AND ?")
        args.extend([(0 if bpm_lo is None else bpm_lo) - BPM_SLACK, (400 if bpm_hi is None else bpm_hi) + BPM_SLACK])
    dur_lo, dur_hi = _clamp_num(dur_min, 0, 36000), _clamp_num(dur_max, 0, 36000)
    if dur_lo is not None and dur_hi is not None and dur_lo > dur_hi:
        dur_lo, dur_hi = dur_hi, dur_lo
    if dur_lo is not None or dur_hi is not None:
        where.append("t.seconds IS NOT NULL AND t.seconds > 0 AND t.seconds BETWEEN ? AND ?")
        args.extend([(0 if dur_lo is None else dur_lo) - DUR_SLACK, (36000 if dur_hi is None else dur_hi) + DUR_SLACK])
    if voice == "vocals":
        where.append("t.instrumental=0")
    elif voice == "instrumental":
        where.append("t.instrumental=1")
    if rating == "liked":
        where.append("t.rating>0")
    elif rating == "disliked":
        where.append("t.rating<0")
    elif rating == "unrated":
        where.append("t.rating=0")
    order = _LIBRARY_SORTS.get(sort, _LIBRARY_SORTS["newest"])
    rows = db.q(f"""SELECT t.*, p.ts played_at, p.source
                   FROM tracks t
                   LEFT JOIN plays p ON p.id = (
                       SELECT p2.id FROM plays p2
                       WHERE p2.track_id = t.id AND p2.user = t.user
                       ORDER BY p2.ts DESC, p2.id DESC LIMIT 1)
                   WHERE {' AND '.join(where)}
                   ORDER BY {order}""", *args)
    want_genres = {g.lower() for g in picked_genres}
    want_moods = {m.lower() for m in _multi(moods)}
    if want_genres or want_moods:
        kept = []
        for r in rows:
            if want_genres and not ({p.lower() for p in split_genre(r.get("genre") or "")} & want_genres):
                continue
            if want_moods and (r.get("mood") or "").strip().lower() not in want_moods:
                continue
            kept.append(r)
        rows = kept
    q = q.strip()[:120]
    if q:
        rows = [r for r in rows if track_matches(
            q, r.get("title") or "", r.get("user") or "", r.get("genre") or "",
            r.get("lyrics") or "", r.get("caption") or "", r.get("mood") or "")]
    page = rows[offset:offset + limit]
    return {"total": len(rows), "offset": offset, "limit": limit, "items": [_library_item(r) for r in page]}


@app.get("/api/history")
def history(request: Request, limit: int = 40, offset: int = 0, tz: int = 0):
    """The listen log: one row per play, newest first, joined to the song.
    `tz` is minutes east of UTC (the same sign as Date#getTimezoneOffset negated) so today/week
    follow the listener's calendar. `today` and `week` count plays, including replays."""
    user = user_of(request)
    limit, offset = min(100, max(1, limit)), max(0, offset)
    today_start, week_start = listen_window(time.time(), tz)
    total = db.one("""SELECT COUNT(*) n FROM plays p
                      JOIN tracks t ON t.id=p.track_id AND t.user=p.user
                      WHERE p.user=?""", user)["n"]
    today_n = db.one("""SELECT COUNT(*) n FROM plays p
                        JOIN tracks t ON t.id=p.track_id AND t.user=p.user
                        WHERE p.user=? AND p.ts>=?""", user, today_start)["n"]
    week_n = db.one("""SELECT COUNT(*) n FROM plays p
                       JOIN tracks t ON t.id=p.track_id AND t.user=p.user
                       WHERE p.user=? AND p.ts>=?""", user, week_start)["n"]
    rows = db.q("""SELECT p.id AS play_id, p.ts AS played_at, p.source AS play_source, t.*
                   FROM plays p
                   JOIN tracks t ON t.id=p.track_id AND t.user=p.user
                   WHERE p.user=?
                   ORDER BY p.ts DESC, p.id DESC
                   LIMIT ? OFFSET ?""", user, limit, offset)
    items = [dict(track_json(r, r["play_source"]), played_at=r["played_at"], play_id=r["play_id"]) for r in rows]
    return {"total": total, "offset": offset, "limit": limit, "today": today_n, "week": week_n, "items": items}


@app.get("/api/steers")
def steers(request: Request):
    user = user_of(request)
    return [r["value"] for r in db.q("""SELECT value, MAX(ts) ts FROM events WHERE user=? AND kind='steer'
                                         GROUP BY value ORDER BY ts DESC LIMIT 8""", user)]


class Dismiss(BaseModel):
    text: str


@app.post("/api/steers/dismiss")
def dismiss_steer(b: Dismiss, request: Request):
    """Drop one 'Again' suggestion. The same words can still be asked for fresh."""
    user = user_of(request)
    text = " ".join(b.text.split())[:300]
    if not text:
        raise HTTPException(400, "Nothing to dismiss")
    db.ex("DELETE FROM events WHERE user=? AND kind='steer' AND value=?", user, text)
    return {"ok": True}


def job_public(j: dict) -> dict:
    """What the player may show when someone opens the in-progress song. Only fields we actually have."""
    w = j.get("wishes") or {}
    inst = w.get("instruments") or []
    if isinstance(inst, str):
        inst = [inst] if inst.strip() else []
    vocals = j.get("vocals") if isinstance(j.get("vocals"), bool) else None
    return {
        "title": j.get("title") or "", "node": node_label(j.get("node") or ""), "stage": j.get("stage") or "",
        "elapsed": round(time.time() - j.get("started", time.time())),
        "genre": j.get("genre") or "", "mood": j.get("mood") or "", "prompt": j.get("prompt") or "",
        "lyrics": j.get("lyrics") or "", "subtitles": j.get("subtitles") or "",
        "language": j.get("language") or None, "subtitle_language": j.get("subtitle_language") or None,
        "vocals": vocals, "bpm": j.get("bpm") or None,
        "key": j.get("key") or "", "seed": j.get("seed"), "composer": node_text(j.get("composer") or ""),
        "wishes": {
            "genres": list(w.get("genres") or []), "mood": w.get("mood") or "",
            "vocals": w.get("vocals") if isinstance(w.get("vocals"), bool) else None,
            "energy": w.get("energy") or "", "scene": w.get("scene") or "", "era": w.get("era") or "",
            "instruments": list(inst),
        },
    }


def _purge_track(user: str, t: dict, st) -> None:
    for p in audio.track_paths(user, t["id"], t.get("filename")).values():
        p.unlink(missing_ok=True)
    audio.lrc_path(user, t["id"], t.get("filename")).unlink(missing_ok=True)
    audio.peaks_path(user, t["id"], t.get("filename")).unlink(missing_ok=True)
    db.ex("DELETE FROM events WHERE user=? AND track_id=?", user, t["id"])
    db.ex("DELETE FROM plays WHERE user=? AND track_id=?", user, t["id"])
    db.ex("DELETE FROM tracks WHERE id=? AND user=?", t["id"], user)
    share.drop_track(t["id"])
    st.upcoming = type(st.upcoming)(x for x in st.upcoming if x != t["id"])
    if st.current == t["id"]:
        st.current = None
        st.track_started = None


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str, request: Request):
    """Remove one of the caller's songs: the row, its plays, and the audio and cover files."""
    user = user_of(request)
    t = owned(user, tid)
    _purge_track(user, t, cl().station(user))
    return {"ok": True}


class ShareAsk(BaseModel):
    days: int | None = None   # optional expiry; song shares never expire by default


@app.post("/api/tracks/{tid}/share")
def share_track(tid: str, request: Request, b: ShareAsk | None = None):
    """The caller's public read-only link for one of their songs (the same link every time it is asked)."""
    user = user_of(request)
    t = owned(user, tid)
    if db.track_on_private_station(t):
        raise HTTPException(403, "This station is private")
    return share.link_json(share.mint_song(user, t["id"], (b.days if b else None)))


@app.delete("/api/tracks/{tid}/share")
def unshare_track(tid: str, request: Request):
    """Turn off every share link the caller made for this song."""
    user = user_of(request)
    t = owned(user, tid)
    return {"ok": True, "revoked": share.revoke_song(user, t["id"])}


@app.get("/api/tracks/{tid}/peaks")
def track_peaks(tid: str, request: Request):
    """Waveform peaks for the seek bar. Cached beside the song; computed once if missing."""
    user = user_of(request)
    t = readable(user, tid)
    peaks = audio.ensure_peaks(t["user"], t["id"], t.get("filename"))
    return {"id": t["id"], "peaks": peaks}


@app.get("/api/tracks/{tid}/lyrics.lrc")
def lyrics_lrc(tid: str, request: Request):
    """Line-level LRC sidecar. Empty text when this song has no synced lyrics yet."""
    user = user_of(request)
    t = readable(user, tid)
    p = audio.lrc_path(t["user"], t["id"], t.get("filename"))
    text = ""
    if p.is_file():
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            text = ""
    return Response(text, media_type="text/plain; charset=utf-8",
                    headers={"Cache-Control": "private, no-cache"})


@app.get("/api/tracks/{tid}/tags")
def tags(tid: str, request: Request, format: str = "mp3"):
    user = user_of(request)
    t = readable(user, tid)
    p = audio.track_paths(t["user"], tid, t.get("filename"))["flac" if format == "flac" else "mp3"]
    if not p.exists():
        raise HTTPException(404, "File missing")
    tags = audio.read_tags(p)
    tags["prompt"] = display_prompt(tags.get("prompt") or "")
    if isinstance(tags.get("composer"), str):
        tags["composer"] = node_text(tags["composer"])
    tags["subtitles"] = t.get("subtitles") or ""
    tags["language"] = t.get("language") or None
    tags["subtitle_language"] = t.get("subtitle_language") or None
    return tags


def display_prompt(raw: str) -> str:
    """The stored prompt with worker names shown as the names the workers report (the file itself is unchanged)."""
    try:
        d = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(d, dict) or not scheduler.cluster:
        return raw
    if isinstance(d.get("composer"), str):
        d["composer"] = node_text(d["composer"])
    for key in ("ace", "art"):
        if isinstance(d.get(key), dict) and isinstance(d[key].get("node"), str):
            d[key]["node"] = node_label(d[key]["node"])
    if isinstance(d.get("pipeline"), dict):
        for k in ("render_audio", "render_art", "align_lyrics"):
            if isinstance(d["pipeline"].get(k), str):
                d["pipeline"][k] = node_label(d["pipeline"][k])
    return json.dumps(d, ensure_ascii=False)


@app.get("/api/tracks/{tid}/download")
def download(tid: str, request: Request, format: str = "mp3"):
    user = user_of(request)
    t = readable(user, tid)
    fmt = "flac" if format == "flac" else "mp3"
    p = audio.track_paths(t["user"], tid, t.get("filename"))[fmt]
    name = filenames.download_filename(t["title"], t["user"], fmt, stem=t.get("filename"))
    return FileResponse(p, media_type="audio/flac" if fmt == "flac" else "audio/mpeg",
                        headers={"Content-Disposition": filenames.content_disposition(name)})


@app.post("/api/tracks/{tid}/cast")
def cast_link(tid: str, request: Request, format: str = "mp3"):
    """A short-lived signed URL for one of the caller's own tracks, for a Chromecast or AirPlay receiver."""
    user = user_of(request)
    readable(user, tid)
    fmt = "flac" if format == "flac" else "mp3"
    token, exp = share.cast_token(tid)
    return {"url": f"/s/{token}/audio.{fmt}", "expires": exp}


@app.get("/api/guest")
def guest_songs(request: Request, limit: int = 60):
    """The shared Guest section: every song made from a ticket, newest first. Any signed-in listener sees it."""
    user_of(request)
    rows = db.q("SELECT * FROM tracks WHERE user=? ORDER BY created DESC LIMIT ?", ticket.GUEST, max(1, min(200, limit)))
    return {"items": [track_json(r, "guest") for r in rows]}


@app.get("/api/tickets")
def list_tickets(request: Request):
    return {"items": ticket.mine(user_of(request)), "hours": ticket.TICKET_HOURS}


@app.post("/api/tickets")
def new_ticket(request: Request):
    return ticket.ticket_json(ticket.mint(user_of(request)))


@app.delete("/api/tickets/{token}")
def revoke_ticket(token: str, request: Request):
    if not ticket.revoke(user_of(request), token):
        raise HTTPException(404, "No such ticket")
    return {"ok": True}


@app.get("/api/invites")
def get_invites(request: Request):
    owner_only(request)
    return {"items": auth.list_invites(), "days": list(auth.INVITE_DAYS)}


class InviteIn(BaseModel):
    days: int = 3


@app.post("/api/invites")
def post_invite(b: InviteIn, request: Request):
    return auth.invite_json(auth.mint_invite(owner_only(request), b.days))


@app.delete("/api/invites/{token}")
def delete_invite(token: str, request: Request):
    owner_only(request)
    if not auth.revoke_invite(token):
        raise HTTPException(404, "No such invite")
    return {"ok": True}


@app.get("/media/{name}")
def media(name: str, request: Request):
    user = user_of(request)
    tid, _, ext = name.partition(".")
    tid = tid.split("~", 1)[0]   # covers carry a ~version
    t = readable(user, tid)
    if ext not in ("mp3", "flac", "png"):
        raise HTTPException(404)
    p = audio.track_paths(t["user"], tid, t.get("filename"))["cover" if ext == "png" else ext]
    if not p.exists():
        raise HTTPException(404)
    mt = {"mp3": "audio/mpeg", "flac": "audio/flac", "png": "image/png"}[ext]
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "private, max-age=31536000, immutable"})


OWNER = "helvio"   # no admin flag on the user row; the bench is the station owner's
INSTRUMENT_CAP = 4  # same cap save_settings uses for instruments
_USER_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
BENCH_PAGE = Path(__file__).parent / "dev.html"


def owner_only(request: Request) -> str:
    """Same Authelia header as the rest of the app, then the owner only. Anyone else gets a plain 404."""
    user = user_of(request)
    if user != OWNER:
        raise HTTPException(404, "No such page")
    return user


def clean_user(name: str) -> str:
    raw = " ".join((name or "").split()) or OWNER
    if not _USER_OK.match(raw):
        raise HTTPException(400, "That listener name doesn't look right")
    found = db.one("SELECT name FROM users WHERE lower(name)=lower(?)", raw)
    return found["name"] if found else raw


def batch_cap() -> int:
    return max(6, int(tuning.get("compose_batch")))


def listener_state(target: str, b: "Bench") -> dict:
    """Saved settings for this listener, overlaid with the bench form. Nothing is written."""
    s = db.user_settings(target)
    if b.genres is not None:
        s["genres"] = db.norm_genres(b.genres)
        s["genre"] = db.genre_label(s["genres"])
    s["mood"] = " ".join((b.mood or "").split())[:int(tuning.get("mood_chars"))]
    s["vocals"] = bool(b.vocals)
    s["energy"] = db.clip_text(b.energy or "", 120)
    s["scene"] = db.clip_text(b.scene or "", 120)
    s["era"] = db.clip_text(b.era or "", 120)
    if b.instruments is not None:
        s["instruments"] = db.norm_list(b.instruments, INSTRUMENT_CAP, 40)
    return s


def composer_public(comp) -> dict | None:
    if not comp:
        return None
    return {"name": comp.label, "healthy": bool(comp.healthy), "available": bool(comp.available("compose")),
            "phase": comp.phase if comp.healthy else "offline"}


def weight_rows(pairs: list[tuple[str, int]]) -> list[dict]:
    rows = []
    for name, score in pairs:
        mood = name.startswith("mood ")
        rows.append({"kind": "mood" if mood else "genre", "name": name[5:] if mood else name,
                     "score": int(score), "line": f"{name} {score:+d}"})
    return rows


def music_hints(content: str) -> dict[str, dict]:
    """bpm / keyscale if the model included them. The reply schema does not ask for them."""
    if not content:
        return {}
    try:
        m = re.search(r"\{.*\}", content, re.S)
        data = json.loads(m.group(0) if m else content)
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
        return {}
    items = data.get("tracks") if isinstance(data, dict) else data
    out = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        bpm, scale = it.get("bpm"), it.get("keyscale") or it.get("key") or ""
        if bpm in ("", None) and not str(scale).strip():
            continue
        title = maestro.clean_title(str(it.get("title") or "")).lower()
        out[title] = {"bpm": bpm if isinstance(bpm, int) else None, "keyscale": str(scale).strip()[:40]}
    return out


def spec_card(sp: dict, music: dict | None = None) -> dict:
    music = music or {}
    return {
        "title": sp.get("title") or "", "genre": sp.get("genre") or "", "mood": sp.get("mood") or "",
        "hue": sp.get("hue"), "caption": sp.get("caption") or "", "lyrics": sp.get("lyrics") or "",
        "art": sp.get("art") or "", "instrumental": bool(sp.get("instrumental")),
        "bpm": music.get("bpm"), "keyscale": music.get("keyscale") or "",
        "fallback": bool(sp.get("fallback")),
    }


class Bench(BaseModel):
    user: str = OWNER
    genres: list[str] | None = None
    mood: str = ""
    steer: str = ""
    vocals: bool = True
    energy: str = ""
    scene: str = ""
    era: str = ""
    instruments: list[str] | None = None
    n: int = 0

    @field_validator("genres", "instruments", mode="before")
    @classmethod
    def _lists(cls, v):
        if v is None:
            return None
        if isinstance(v, str):
            return [v]
        return list(v)


class RenderAsk(BaseModel):
    plan: str
    index: int = 0


@app.get("/dev")
def dev_page(request: Request):
    user_of(request)
    return FileResponse(BENCH_PAGE, headers={"Cache-Control": "no-cache"})


def _own_lora(user: str, lid: str) -> dict:
    row = db.lora(user, lid)
    if not row:
        raise HTTPException(404, "LoRA not found")
    return row


class LoraUploadInit(BaseModel):
    filename: str = ""
    size: int = 0
    name: str
    style_hint: str = ""
    style: str = ""
    target: str = "lm"
    strength: float | None = None
    lm_scale: float | None = None
    dit_scale: float | None = None
    trigger: str = ""
    rights: bool = False
    apply: str = "all"
    apply_mode: str | None = None
    station_ids: list[str] | None = None
    station_title: str | None = None


class LoraApply(BaseModel):
    apply: str | None = None
    apply_mode: str | None = None
    station_ids: list[str] | None = None
    station_title: str | None = None
    all: bool | None = None
    detach: bool | None = None
    new_station: bool | None = None


class LoraRights(BaseModel):
    is_personal: bool = False


@app.get("/api/dev/loras")
def list_loras(request: Request):
    user = user_of(request)
    return {
        "user": user,
        "owner": user == OWNER,
        "items": [db.lora_public(r) for r in db.loras(user)],
        "stations": db.sub_stations(user),
        "quota": {"used": db.lora_count(user), "max": db.MAX_LORAS},
        "studio": lora.studio_status(),
    }


@app.post("/api/dev/loras/upload/init")
async def lora_upload_init(b: LoraUploadInit, request: Request):
    user = user_of(request)
    return await lora.start_upload(user, b.model_dump())


@app.post("/api/dev/loras/upload/{upload_id}/tracks")
async def lora_upload_tracks(upload_id: str, request: Request, files: list[UploadFile] = File(...)):
    user = user_of(request)
    return await lora.add_tracks(user, upload_id, files)


class LoraFileDeclare(BaseModel):
    filename: str
    size: int


@app.post("/api/dev/loras/upload/{upload_id}/file")
def lora_upload_file(upload_id: str, b: LoraFileDeclare, request: Request):
    user = user_of(request)
    return lora.declare_file(user, upload_id, b.model_dump())


@app.put("/api/dev/loras/upload/{upload_id}/file/{index}/chunk/{chunk}")
async def lora_upload_file_chunk(upload_id: str, index: int, chunk: int, request: Request):
    user = user_of(request)
    return await lora.put_file_chunk(user, upload_id, index, chunk, request)


@app.post("/api/dev/loras/upload/{upload_id}/file/{index}/finish")
def lora_upload_file_finish(upload_id: str, index: int, request: Request):
    user = user_of(request)
    return lora.finish_file(user, upload_id, index)


@app.put("/api/dev/loras/upload/{upload_id}/chunk/{index}")
async def lora_upload_chunk(upload_id: str, index: int, request: Request):
    user = user_of(request)
    return await lora.put_chunk(user, upload_id, index, request)


@app.post("/api/dev/loras/upload/{upload_id}/commit")
async def lora_upload_commit(upload_id: str, request: Request, b: LoraApply | None = None):
    user = user_of(request)
    body = b.model_dump() if b else None
    return await lora.commit_upload(user, upload_id, body)


@app.get("/api/dev/loras/{lid}")
def lora_status(lid: str, request: Request):
    user = user_of(request)
    return {"lora": db.lora_public(_own_lora(user, lid)), "studio": lora.studio_status()}


@app.post("/api/dev/loras/{lid}/apply")
def lora_apply(lid: str, b: LoraApply, request: Request):
    user = user_of(request)
    row = _own_lora(user, lid)
    if b.detach:
        n = db.detach_lora(user, lid)
        return {"ok": True, "detached": n, "lora": db.lora_public(db.lora(user, lid))}
    if row["status"] != "done":
        raise HTTPException(400, "That LoRA is not ready")
    body = b.model_dump()
    if b.all:
        body["apply"] = "all"
    if b.new_station:
        body["apply"] = "new"
    try:
        intent = lora._apply_intent(user, body)
        if intent["mode"] == "none":
            raise HTTPException(400, "Pick stations, or make a new private station")
        if intent["mode"] == "new":
            st = db.create_sub_station(user, row["style_hint"] or row["name"],
                                       title=intent.get("title") or row["name"],
                                       private=True, lora_id=lid)
            lora.hide_station_shares(user, [st["id"]])
            attached = [st["id"]]
        else:
            ids = None if intent["mode"] == "all" else intent.get("station_ids")
            attached = db.attach_lora_to_user_stations(user, lid, ids)
            if row.get("is_personal"):
                lora.hide_station_shares(user, attached)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "stations": attached, "lora": db.lora_public(db.lora(user, lid))}


@app.post("/api/dev/loras/{lid}/rights")
def lora_rights(lid: str, b: LoraRights, request: Request):
    """Only the station owner may mark a LoRA rights-clean so its stations can be public."""
    owner_only(request)
    row = db.lora_by_id(lid)
    if not row:
        raise HTTPException(404, "LoRA not found")
    updated = db.set_lora_personal(lid, bool(b.is_personal))
    return {"ok": True, "lora": db.lora_public(updated)}


@app.delete("/api/dev/loras/{lid}")
async def lora_delete(lid: str, request: Request):
    user = user_of(request)
    _own_lora(user, lid)
    db.detach_lora(user, lid)
    await lora.delete_remote(user, lid)
    db.delete_lora_row(user, lid)
    return {"ok": True}


@app.get("/api/dev/bench")
def dev_bench(request: Request, user: str = OWNER):
    owner_only(request)
    target = clean_user(user)
    s = db.user_settings(target)
    c = cl()
    return {
        "you": OWNER, "user": target,
        "listeners": [r["name"] for r in db.q("SELECT name FROM users ORDER BY lower(name)") if db.real_listener(r["name"])],
        "settings": {
            "genres": s["genres"], "mood": s.get("mood") or "", "vocals": bool(s.get("vocals", True)),
            "energy": s.get("energy") or "", "scene": s.get("scene") or "", "era": s.get("era") or "",
            "instruments": list(s.get("instruments") or []),
            "mood_read": s.get("mood_read") or "", "mood_reason": s.get("mood_reason") or "",
        },
        "genres": maestro.GENRES, "moods": maestro.MOODS,
        "batch": int(tuning.get("compose_batch")), "batch_max": batch_cap(),
        "limits": {"genres": int(tuning.get("genre_limit")), "instruments": INSTRUMENT_CAP},
        "composer": composer_public(c.composer_node()),
        "nodes": [{"name": n.label, "online": n.healthy, "available": n.available("render_audio"),
                   "capabilities": sorted(n.caps) if n.healthy else [],
                   "phase": n.phase if n.healthy else "offline"} for n in c.nodes],
        "capabilities": c.registry.summary(),
    }


@app.post("/api/dev/compose")
async def dev_compose(b: Bench, request: Request):
    """Dry run of the production plan: maestro.messages, Cluster.ask_maestro (/compose), maestro.parse.
    No audio, no settings write, nothing queued."""
    owner_only(request)
    target = clean_user(b.user)
    n = max(1, min(batch_cap(), int(b.n or tuning.get("compose_batch"))))
    steer = " ".join((b.steer or "").split())[:300]
    s = listener_state(target, b)
    now = datetime.now(ZoneInfo(settings.tz))
    c = cl()
    comp = c.composer_node()
    sem = await c.semantic(target, s)
    msgs = maestro.messages(target, s, n, steer=steer or None, now=now, semantic=sem)
    landing, avoid = maestro.taste_weights(target, now=now)
    raw, specs, mood, error = "", [], {}, ""
    if comp:
        try:
            raw = await c.ask_maestro(msgs, n)
            specs, mood = maestro.parse(raw, s)
        except Exception as e:
            log.warning("bench compose: %s", e)
            error = str(e)[:300]
    else:
        error = "The composer is offline, so nothing was sent. This is the brief the station would send."
    brief = msgs[1]["content"].split("\n\nPlan the next ", 1)[0]
    who = comp.label if comp else "?"
    for sp in specs:
        sp["messages_user"] = brief
        sp["composer"] = composer_credit(who)
    hints = music_hints(raw)
    stand_in = [spec_card(sp) for sp in maestro.fallback(s, 1)] if not specs else []
    body = scheduler.compose_body(msgs, n)
    log.info("bench plan for %s (%d songs, %d parsed)", target, n, len(specs))
    return {
        "dry_run": True, "saved": False, "user": target, "n": n,
        "state": {
            "genres": s["genres"], "mood": s.get("mood") or "", "vocals": bool(s.get("vocals", True)),
            "energy": s.get("energy") or "", "scene": s.get("scene") or "", "era": s.get("era") or "",
            "instruments": list(s.get("instruments") or []), "steer": steer,
        },
        "clock": {
            "line": maestro.clock_line(target, now), "tz": settings.tz,
            "mood": s.get("mood") or "", "last_read": s.get("mood_read") or "",
            "last_reason": s.get("mood_reason") or "",
        },
        "weights": {"landing": weight_rows(landing), "avoid": weight_rows(avoid)},
        "served": maestro.served_rotation(target),
        "semantic": sem,
        "messages": msgs,
        "request": {"temperature": body["temperature"], "max_tokens": body["max_tokens"],
                    "response_format": body["response_format"]},
        "composer": composer_public(comp),
        "raw": raw, "read": mood,
        "tracks": [spec_card(sp, hints.get((sp.get("title") or "").lower())) for sp in specs],
        "error": error, "stand_in": stand_in,
        "plan": c.stash_plan(target, specs) if specs else None,
        "tuning": {"changed": tuning.changed_list(), "hit_recipe": bool(tuning.get("hit_recipe"))},
    }


def worker_rows() -> list[dict]:
    return [{"name": n.name, "label": n.label, "online": bool(n.healthy), "capabilities": sorted(n.caps) if n.healthy else []}
            for n in cl().nodes]


def apply_tuning() -> None:
    """Dials that live inside running objects: tell them now. Everything else is read at the moment it is used."""
    cl().registry.affinity = tuning.affinity()
    cl().kick()


def tuning_state() -> dict:
    return tuning.state(worker_rows())


class TuneSet(BaseModel):
    values: dict


class TuneReset(BaseModel):
    key: str | None = None   # a dial, "system_prompt", or nothing for everything


class TunePrompt(BaseModel):
    text: str = ""
    force: bool = False      # save even though the section-format or JSON rules are missing


@app.get("/api/dev/tuning")
def dev_tuning(request: Request):
    owner_only(request)
    return tuning_state()


@app.put("/api/dev/tuning")
def dev_tuning_set(b: TuneSet, request: Request):
    """Save one or more dials. Takes effect on the next plan or song; nothing restarts."""
    owner_only(request)
    try:
        tuning.set_many(b.values)
    except KeyError as e:
        raise HTTPException(400, f"No such dial: {e.args[0]}")
    except ValueError as e:
        raise HTTPException(400, str(e))
    apply_tuning()
    return tuning_state()


@app.post("/api/dev/tuning/reset")
def dev_tuning_reset(b: TuneReset, request: Request):
    owner_only(request)
    try:
        tuning.reset(b.key)
    except KeyError as e:
        raise HTTPException(400, f"No such dial: {e.args[0]}")
    apply_tuning()
    return tuning_state()


@app.post("/api/dev/tuning/prompt/check")
def dev_tuning_check(b: TunePrompt, request: Request):
    owner_only(request)
    return {"problems": maestro.prompt_problems(b.text)}


@app.put("/api/dev/tuning/prompt")
def dev_tuning_prompt(b: TunePrompt, request: Request):
    """Save Maestro's raw instructions. If the [Section] lyric format or the JSON-only reply rules are missing, nothing
    is saved until the caller sends force=true (the page asks first)."""
    owner_only(request)
    if len(b.text) > 20000:
        raise HTTPException(400, "That is longer than 20,000 characters.")
    problems = maestro.prompt_problems(b.text) if b.text.strip() else []
    if problems and not b.force:
        return JSONResponse({"saved": False, "problems": problems}, status_code=409)
    tuning.set_system(b.text)
    return {"saved": True, "problems": problems, "state": tuning_state()}


@app.post("/api/dev/render")
def dev_render(b: RenderAsk, request: Request):
    """Opt-in recording of one song from a dry-run plan. Uses pick_node() / available() and render_body."""
    owner_only(request)
    found = cl().plan_spec((b.plan or "").strip(), b.index)
    if not found:
        raise HTTPException(404, "That plan expired. Run it again.")
    user, spec = found
    try:
        rid = cl().begin_render(user, spec)
    except scheduler.StudioBusy:
        raise HTTPException(409, "No studio is free right now. Nothing was recorded.")
    return {"id": rid, "status": "recording"}


@app.get("/api/dev/render/{rid}")
def dev_render_status(rid: str, request: Request):
    owner_only(request)
    rec = cl().renders.get(rid)
    if not rec:
        raise HTTPException(404, "No such recording")
    track = track_json(db.track(rec["track_id"])) if rec.get("track_id") else None
    done = rec["status"] == "done" and track
    return {
        "status": rec["status"], "title": rec.get("title") or "", "error": rec.get("error") or "",
        "node": node_label(rec.get("node") or ""), "track": track,
        "preview": f"/api/dev/preview/{rid}.mp3" if done else None,
        "cover": f"/api/dev/preview/{rid}.png" if done else None,
    }


@app.get("/api/dev/preview/{name}")
def dev_preview(name: str, request: Request):
    """Play a song this bench just recorded, including one filed under another listener."""
    owner_only(request)
    rid, _, ext = name.partition(".")
    rec = cl().renders.get(rid)
    if not rec or rec.get("status") != "done" or not rec.get("track_id") or ext not in ("mp3", "flac", "png"):
        raise HTTPException(404, "No such preview")
    t = db.track(rec["track_id"])
    if not t or t["user"] != rec["user"]:
        raise HTTPException(404, "No such preview")
    p = audio.track_paths(t["user"], t["id"], t.get("filename"))["cover" if ext == "png" else ext]
    if not p.exists():
        raise HTTPException(404, "File missing")
    mt = {"mp3": "audio/mpeg", "flac": "audio/flac", "png": "image/png"}[ext]
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "private, no-store"})


@app.get("/sw.js")
def sw():
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/")
def index(request: Request):
    doc = (STATIC / "index.html").read_text(encoding="utf-8")
    if "og:image" not in doc:
        doc = doc.replace("<title>", og.meta_html(auth.site_meta("/")) + "<title>", 1)
    return HTMLResponse(doc, headers={"Cache-Control": "no-cache"})


# Clean slash routes for the single-page app. Each one serves the same index.html; the client router
# reads the path. Anything else (unknown pages, unknown /api/*) keeps FastAPI's normal 404.
SPA_PATHS = ("/lyrics", "/vibe", "/tune", "/stations", "/singles", "/library", "/history")


def _public_station(sid: str) -> dict | None:
    row = db._station_row(db.one(
        "SELECT id, user, title, description, language, subtitle, vocals, created, lora_id, private FROM sub_stations WHERE id=?", sid))
    if not row or row.get("private"):
        return None
    return row


def _public_station_tracks(st: dict) -> list[dict]:
    # Only this station's own songs. Singles are never part of a station.
    return db.q("""SELECT * FROM tracks WHERE user=? AND station_id=? AND is_single=0 AND rating>=0
                   ORDER BY created ASC LIMIT 200""", st["user"], st["id"])


def _viewer(request: Request) -> str | None:
    u, _ = auth.current_user(request)
    return u or None


@app.get("/stations/-/{name}")
def public_station_asset(name: str):
    if name not in ("station.css", "station.js"):
        raise HTTPException(404)
    mt = "text/css" if name.endswith(".css") else "text/javascript"
    return FileResponse(STATIC / name, media_type=mt, headers={"Cache-Control": "no-cache"})


@app.get("/stations/{station_id}")
def spa_station(station_id: str, request: Request):
    """The owner gets the app on their station. Anyone else (including signed-out visitors) gets the
    public read-only station page, which plays only the station's existing songs."""
    viewer = _viewer(request)
    if viewer and db.sub_station(viewer, station_id):
        return index(request)
    st = _public_station(station_id)
    if not st:
        if not viewer and auth.oidc():
            from fastapi.responses import RedirectResponse
            return RedirectResponse("/auth/login?next=" + urllib.parse.quote("/stations/" + station_id, safe=""), status_code=302)
        raise HTTPException(404, "Station not found")
    return _public_station_page(st)


def _public_station_page(st: dict):
    import html as _html
    import json as _json
    base = "/stations/" + st["id"]
    tracks = []
    for t in _public_station_tracks(st):
        tracks.append({
            "id": t["id"], "title": t["title"], "genre": t.get("genre") or "", "mood": t.get("mood") or "",
            "seconds": t.get("seconds") or 0, "lyrics": t.get("lyrics") or "",
            "subtitles": t.get("subtitles") or "", "language": t.get("language") or None,
            "subtitle_language": t.get("subtitle_language") or None,
            "mp3": f"{base}/media/{t['id']}.mp3", "cover": f"{base}/media/{t['id']}.png",
        })
    blob = _json.dumps({"id": st["id"], "title": st["title"], "tracks": tracks}, ensure_ascii=False).replace("<", "\\u003c")
    n = len(tracks)
    body_player = """
<section class="card player" aria-label="Station player">
  <div class="art-wrap"><img class="art" id="art" src="/static/icons/placeholder.png" alt=""></div>
  <div class="now"><h2 id="title"></h2><p class="meta" id="meta"></p></div>
  <div class="bar" id="bar" role="slider" tabindex="0" aria-label="Seek" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><span></span></div>
  <div class="times"><span id="pos">0:00</span><span id="dur">0:00</span></div>
  <div class="transport">
    <button id="shuffle" class="toggle" type="button" aria-label="Shuffle" aria-pressed="false"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 3.5 20.5 7 17 10.5V8.5h-2.2l-2.3 3-1.2-1.6L13.8 7H17zM3.5 6h3.1c2 0 3.3 1 4.6 2.8l3.1 4.4c1 1.4 1.8 2 3 2H17v-2l3.5 3.5L17 20.2v-2h-.5c-2 0-3.3-1-4.6-2.8L8.8 11c-1-1.4-1.8-2-3-2H3.5zm0 12h2.3c1.2 0 2-.6 3-2l.6-.9 1.2 1.6-.3.4c-1.3 1.8-2.6 2.9-4.6 2.9H3.5z"/></svg></button>
    <button id="prev" type="button" aria-label="Previous"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 5h2.2v14H6zm3.5 7L18 5.5v13z"/></svg></button>
    <button id="play" class="play" type="button" aria-label="Play">
      <svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13a1 1 0 0 0 1.5.9l10.4-6.5a1 1 0 0 0 0-1.8L9.5 4.6A1 1 0 0 0 8 5.5z"/></svg>
      <svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><rect x="6.5" y="5" width="4" height="14" rx="1.4"/><rect x="13.5" y="5" width="4" height="14" rx="1.4"/></svg>
    </button>
    <button id="next" type="button" aria-label="Next"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15.8 5H18v14h-2.2zM6 5.5 14.5 12 6 18.5z"/></svg></button>
  </div>
  <button type="button" id="next-m" class="next-m" aria-label="Next">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15.8 5H18v14h-2.2zM6 5.5 14.5 12 6 18.5z"/></svg>
  </button>
  <div class="more-wrap">
    <button id="more" class="more-btn" type="button" aria-label="More" aria-haspopup="menu" aria-expanded="false" aria-controls="more-menu">
      <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="18" cy="12" r="1.7"/></svg>
    </button>
    <div id="more-menu" class="more-menu" role="menu" hidden>
      <button type="button" role="menuitem" class="more-item" data-more="prev">Previous</button>
      <button type="button" role="menuitem" class="more-item" data-more="shuffle">Shuffle</button>
    </div>
  </div>
  <audio id="audio" preload="metadata"></audio>
</section>
<section class="card words" id="words" hidden><div id="lyrics"></div></section>
<section class="card"><ul class="list" id="list"></ul></section>""" if n else """
<section class="card"><p class="empty">No songs in this station yet.</p></section>"""
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#f7efe6">
<title>{_html.escape(st["title"])} · helv.io Radio</title>
<script>
(function () {{
  var pref = "system";
  try {{ pref = localStorage.getItem("radio-theme") || "system"; }} catch (e) {{}}
  if (pref !== "light" && pref !== "dark") pref = "system";
  var dark = pref === "dark" || (pref === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  document.documentElement.dataset.themePref = pref;
  document.querySelector('meta[name="theme-color"]').content = dark ? "#1d1613" : "#f7efe6";
}})();
</script>
<link rel="icon" href="/static/icons/radio-icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/stations/-/station.css">
<script src="/stations/-/station.js" defer></script>
</head><body><main class="wrap">
<header class="brand"><img src="/static/icons/radio-icon.svg" alt="" width="30" height="30"><span>helv.io Radio</span>
<button type="button" id="theme" class="theme-btn" aria-label="Theme: system. Change theme"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5a9.5 9.5 0 1 1 0 19 9.5 9.5 0 0 1 0-19zm0 2v15a7.5 7.5 0 0 0 0-15z"/></svg></button></header>
<section class="card station"><h1>{_html.escape(st["title"])}</h1><p class="desc">{_html.escape(st["description"])}</p></section>
{body_player}
<p class="foot">A shared station. Plays the songs already made for it.</p>
</main><script type="application/json" id="station-data">{blob}</script></body></html>"""
    return HTMLResponse(doc, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})


@app.get("/stations/{station_id}/data")
def public_station_data(station_id: str):
    """Public read-only station: title, description and its existing songs."""
    st = _public_station(station_id)
    if not st:
        raise HTTPException(404, "Station not found")
    base = "/stations/" + st["id"]
    items = [{
        "id": t["id"], "title": t["title"], "genre": t.get("genre") or "", "mood": t.get("mood") or "",
        "seconds": t.get("seconds") or 0, "lyrics": t.get("lyrics") or "",
        "subtitles": t.get("subtitles") or "", "language": t.get("language") or None,
        "subtitle_language": t.get("subtitle_language") or None,
        "mp3": f"{base}/media/{t['id']}.mp3", "cover": f"{base}/media/{t['id']}.png",
    } for t in _public_station_tracks(st)]
    return JSONResponse({"id": st["id"], "title": st["title"], "description": st["description"],
                         "language": st.get("language") or None, "subtitle": st.get("subtitle") or None,
                         "tracks": items},
                        headers={"Cache-Control": "no-store"})


def _public_station_track(station_id: str, tid: str) -> tuple[dict, dict]:
    st = _public_station(station_id)
    if not st:
        raise HTTPException(404, "Station not found")
    t = db.track(tid)
    if not t or t["user"] != st["user"] or t.get("station_id") != st["id"] or t.get("is_single") or (t.get("rating") or 0) < 0:
        raise HTTPException(404, "No such song")
    return st, t


@app.get("/api/stations/{station_id}")
def public_station_api(station_id: str, request: Request):
    """A station by id: the owner's own view when signed in as its owner, otherwise the public read-only view."""
    viewer = _viewer(request)
    if viewer:
        row = db.sub_station(viewer, station_id)
        if row:
            rows = db.q("""SELECT * FROM tracks WHERE user=? AND station_id=? AND is_single=0
                           ORDER BY created DESC LIMIT 100""", viewer, station_id)
            return {"station": row, "items": [track_json(r, "station") for r in rows], "owner": True}
    return public_station_data(station_id)


@app.get("/stations/{station_id}/media/{name}")
def public_station_media(station_id: str, name: str):
    tid, _, ext = name.partition(".")
    tid = tid.split("~", 1)[0]
    if ext not in ("mp3", "flac", "png"):
        raise HTTPException(404)
    _, t = _public_station_track(station_id, tid)
    p = audio.track_paths(t["user"], tid, t.get("filename"))["cover" if ext == "png" else ext]
    if not p.exists():
        raise HTTPException(404)
    mt = {"mp3": "audio/mpeg", "flac": "audio/flac", "png": "image/png"}[ext]
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/stations/{station_id}/lyrics/{tid}")
def public_station_lyrics(station_id: str, tid: str):
    _, t = _public_station_track(station_id, tid)
    p = audio.lrc_path(t["user"], tid, t.get("filename"))
    text = p.read_text(encoding="utf-8") if p.is_file() else (t.get("lyrics") or "")
    return Response(text, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})


for _spa_path in SPA_PATHS:
    app.add_api_route(_spa_path, index, methods=["GET"], include_in_schema=False)


app.mount("/static", StaticFiles(directory=STATIC), name="static")
