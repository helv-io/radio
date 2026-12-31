"""The generation cluster: per-listener stations, the capability worker registry, and the scheduling loop.

Maestro (maestro.py) plans the songs; this module has them made by whichever workers advertise each capability
(see workers.py): compose (the LLM), render_audio (ACE), render_art (cover), align_lyrics (synced LRC) and embed
(taste vectors). No stage is tied to a host. For one song:

  compose (any compose worker) -> render_audio and render_art IN PARALLEL -> render slot freed -> align_lyrics -> file

The render worker is the scarce resource (one song at a time per render_audio worker); it is released as soon as
its audio is fetched, so the next song starts rendering while this one is aligned and tagged. Art, lyrics and
embeddings are best effort: no worker for them means a gradient cover, unsynced lyrics or a plain brief. With no
render_audio worker online the station says the studio is offline and keeps replaying the library.
Generation only happens for stations with an active listener.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import httpx

from . import art, audio, db, filenames, lora, lyricfix, maestro, taste, tuning
from .config import settings
from .workers import Registry, Worker, composer_credit

log = logging.getLogger("radio")


def guard_lyrics(spec: dict) -> None:
    """Last gate before a song is rendered, aligned, tagged and saved: normalize its lyrics in place.

    maestro.normalize already does this for every Maestro plan; this also covers plans that reach the renderer by
    another road (fallbacks, adopted jobs, the bench), so stored lyrics, the prompt's lyrics, the synced LRC and the
    audio tags always carry clean, properly capitalized, multi-line [Section] lyrics."""
    inst = bool(spec.get("instrumental"))
    before = spec.get("lyrics") or ""
    after = lyricfix.normalize_lyrics(before, instrumental=inst)
    if after != before:
        log.info("lyrics normalized for '%s'", spec.get("title") or "")
    if lyricfix.is_collapsed(after, inst):
        log.warning("lyrics for '%s' still look collapsed after normalization", spec.get("title") or "")
    spec["lyrics"] = after


logging.getLogger("httpx").setLevel(logging.WARNING)

Node = Worker   # pre-capability name


class NodeBusy(Exception):
    """The worker can't take a render right now (another GPU user); not a failure."""


class StudioBusy(Exception):
    """No render_audio worker is available() for a real recording. Planning does not use this gate."""


class SongGone(Exception):
    """The song's listener, station or ticket is gone, or the server is shutting down. Leave no traces."""


def compose_body(messages: list, n: int) -> dict:
    """The JSON body of the production worker /compose call. One shape, shared with the bench."""
    return {
        "messages": messages,
        "temperature": float(tuning.get("compose_temperature")),
        "max_tokens": int(tuning.get("tokens_per_song")) * n,
        "response_format": {"type": "json_object"},
    }


class Lease:
    """One capability slot taken on a worker (Worker.begin); release() is idempotent."""

    def __init__(self, worker: Worker, cap: str, phase: str = ""):
        self.worker, self.cap, self.held = worker, cap, True
        worker.begin(cap, phase)

    def release(self):
        if self.held:
            self.held = False
            self.worker.end(self.cap)


@dataclass
class Station:
    user: str
    upcoming: deque = field(default_factory=deque)       # ready track ids, fresh
    prompts: deque = field(default_factory=deque)        # composed specs not yet rendered
    inflight: list = field(default_factory=list)         # [{epoch, node, title, started}]
    current: str | None = None
    track_started: float | None = None   # epoch seconds when `current` began on this station
    playing: bool = False
    last_seen: float = 0.0
    epoch: int = 0
    composing: bool = False
    error: str = ""
    backoff_until: float = 0.0
    active_station_id: str | None = None
    wait_fresh: bool = False
    peeked: str | None = None            # replay a peek chose ahead, so /api/next plays the preloaded song
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def active(self) -> bool:
        return self.playing and time.time() - self.last_seen < tuning.get("idle_seconds")

    def ahead(self) -> int:
        return len(self.upcoming) + sum(1 for j in self.inflight if j["epoch"] == self.epoch)


class Cluster:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.registry = Registry(list(settings.workers), settings.worker_token, tuning.affinity())
        self.stations: dict[str, Station] = {}
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(10, read=2400), transport=transport)
        self.node_free = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()
        self.watching: set[str] = set()   # worker job ids a render task is waiting on
        self.plans: dict[str, tuple[float, str, list]] = {}   # bench dry-runs, so a later record uses the same specs
        self.renders: dict[str, dict] = {}
        self.single_queue: deque = deque()         # logged-in user one-off Singles waiting for a studio
        self.single_jobs: dict[str, dict] = {}     # job_id -> {id, user, status, prompt, vocals, language, subtitle_language, queued, title, error, track_id}
        self.guest_queue: deque = deque()          # ticket tokens waiting for a studio nobody else needs
        self.guest_jobs: dict[str, dict] = {}      # token -> {status, prompt, vocals, language, subtitle_language, queued, error, track_id}
        self.shutting_down = False
        self.health_task: asyncio.Task | None = None
        self.lora_task: asyncio.Task | None = None
        self.commit_lock = asyncio.Lock()

    @property
    def nodes(self) -> list[Worker]:   # pre-capability name, used by the API
        return self.registry.workers

    # ---------- worker HTTP (per-worker bearer token) ----------
    async def call(self, w: Worker, method: str, path: str, **kw) -> httpx.Response:
        return await self.client.request(method, w.url + path, headers=w.headers, **kw)

    async def get(self, w: Worker, path: str, **kw) -> httpx.Response:
        return await self.call(w, "GET", path, **kw)

    async def post(self, w: Worker, path: str, **kw) -> httpx.Response:
        return await self.call(w, "POST", path, **kw)

    async def drop(self, w: Worker, path: str):
        try:
            await self.call(w, "DELETE", path, timeout=10)
        except Exception:
            pass

    async def drop_job_files(self, node: Worker, rec: dict):
        """Delete every temp file a render job may have left on the worker."""
        job = rec.get("job") or ""
        res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        paths: list[str] = []
        if res.get("file"):
            paths.append(res["file"])
        cover = res.get("cover") if isinstance(res.get("cover"), dict) else {}
        if cover.get("file"):
            paths.append(cover["file"])
        lrc = res.get("lrc") if isinstance(res.get("lrc"), dict) else {}
        if lrc.get("file"):
            paths.append(lrc["file"])
        if job:
            paths.extend((f"/files/{job}.flac", f"/files/{job}.png", f"/files/{job}.lrc"))
        seen: set[str] = set()
        for path in paths:
            if path and path not in seen:
                seen.add(path)
                await self.drop(node, path)

    def song_can_exist(self, user: str, spec: dict) -> bool:
        """False when this in-flight song must not be saved: gone listener, station, ticket, or shutdown."""
        if self.shutting_down:
            return False
        if not db.user_exists(user):
            return False
        sid = spec.get("station_id")
        if sid and not spec.get("is_single") and not db.sub_station(user, sid):
            return False
        token = spec.get("ticket")
        if token:
            from . import ticket
            row = db.one("SELECT expires FROM share_links WHERE token=? AND kind=?", token, ticket.KIND)
            if not row or (row["expires"] or 0) <= time.time():
                return False
        return True

    def require_song(self, user: str, spec: dict) -> None:
        if not self.song_can_exist(user, spec):
            raise SongGone("song can no longer exist")

    # ---------- stations ----------
    def station(self, user: str) -> Station:
        st = self.stations.get(user)
        if not st:
            st = self.stations[user] = Station(user)
            saved = db.active_station_id(user)
            if saved and db.sub_station(user, saved):
                # Stay on the named station across a restart or reconnect. Never seed Vibe tracks here.
                st.active_station_id = saved
            else:
                if saved:
                    db.set_active_station_id(user, None)
                # tracks generated but never played survive a restart as the start of the queue
                for r in db.q("""SELECT id FROM tracks WHERE user=? AND plays=0 AND rating>=0
                                 AND is_single=0 AND station_id IS NULL
                                 ORDER BY created DESC LIMIT 2""", user)[::-1]:
                    st.upcoming.append(r["id"])
        return st

    def tune(self, st: Station, sid: str | None):
        """Set the listener's live station (None = main Vibe) and remember it across restarts."""
        st.active_station_id = sid
        db.set_active_station_id(st.user, sid)

    def retune(self, st: Station):
        """Taste changed (genre, vocals, steer, dislike): drop what was planned for the old taste."""
        st.epoch += 1
        st.prompts.clear()
        st.upcoming.clear()   # those tracks stay in the library for replay
        st.backoff_until = 0
        self.kick()

    def play_vibe(self, st: Station):
        """Play from Vibe: clear old queue, hold playback cleanly (no decoy), craft a fresh song."""
        self.tune(st, None)
        st.wait_fresh = True
        st.peeked = None
        st.current = None
        st.playing = True
        st.last_seen = time.time()
        self.retune(st)

    def play_sub_station(self, st: Station, sid: str, *, fresh: bool = False):
        """Switch playback to a predictable, immutable sub-station."""
        switched = st.active_station_id != sid
        self.tune(st, sid)
        st.playing = True
        st.last_seen = time.time()
        st.peeked = None
        if switched or fresh:
            st.epoch += 1
            st.prompts.clear()
            st.upcoming.clear()
            st.backoff_until = 0
        has_tracks = bool(db.one(
            "SELECT 1 FROM tracks WHERE user=? AND station_id=? AND is_single=0 AND rating>=0 LIMIT 1",
            st.user, sid))
        if fresh or not has_tracks:
            st.wait_fresh = True
            st.current = None
        else:
            st.wait_fresh = False
        self.kick()

    def kick(self):
        self.node_free.set()

    OFFLINE = "The studio is offline right now; replaying your library until it's back."

    def pool_online(self) -> bool:
        """New songs need a render_audio worker; compose, art, lyrics and embed only make them better."""
        return self.registry.online("render_audio")

    # ---------- workers ----------
    def composer_node(self) -> Worker | None:
        return self.registry.route("compose")

    async def poll_health(self):
        while True:
            await self.poll_once()
            self.kick()
            await asyncio.sleep(10)

    async def poll_once(self, adopt: bool = True):
        """One health pass: learn every worker's state and capability set; adopt finished orphan renders."""
        for w in self.registry.workers:
            was, caps = w.healthy, set(w.caps)
            try:
                r = await self.get(w, "/health", timeout=5)
                w.learn(r.json(), r.status_code == 200)
            except Exception as e:
                w.learn({"error": str(e)[:200]}, False)
            if was != w.healthy:   # log transitions only, never every poll
                log.info("worker %s %s%s", w.name, "online" if w.healthy else "offline",
                         f" [{','.join(sorted(w.caps))}]" if w.healthy else "")
            elif w.healthy and caps != w.caps:
                log.info("worker %s now provides [%s]", w.name, ",".join(sorted(w.caps)))
            if adopt and w.advertises("render_audio"):
                await self.adopt(w)
        try:
            await lora.poll_jobs(self)
        except Exception:
            log.exception("lora poll")

    async def adopt(self, node: Worker):
        """Pick up songs a render worker finished for us while nobody was waiting (e.g. across a redeploy)."""
        try:
            r = await self.get(node, "/jobs", timeout=10)
            if r.status_code != 200:
                return
            for rec in r.json().get("jobs", []):
                meta = rec.get("meta") or {}
                if rec.get("job") in self.watching:
                    continue
                if rec.get("status") in ("error", "busy"):
                    await self.drop_job_files(node, rec)
                    continue
                if rec.get("status") != "done":
                    continue
                if not meta.get("user") or not meta.get("spec"):
                    await self.drop_job_files(node, rec)
                    continue
                spec = meta["spec"]
                if not self.song_can_exist(meta["user"], spec):
                    await self.drop_job_files(node, rec)
                    log.info("dropped orphaned job %s from %s: target no longer exists", rec["job"][:8], node.name)
                    continue
                self.watching.add(rec["job"])
                try:
                    st = self.station(meta["user"])
                    guard_lyrics(spec)
                    # Queue the orphan only when it belongs to whatever the listener is tuned to now.
                    # A Vibe song finished across a restart must not land on a named station, and vice versa.
                    if spec.get("is_single") or spec.get("station_id") != st.active_station_id:
                        spec["epoch"] = -1
                    else:
                        spec["epoch"] = st.epoch
                    res = rec["result"]
                    raw, cover, lrc = await self.collect(node, spec, res)
                    self.require_song(st.user, spec)
                    cover = await self.paint(spec) if (tuning.get("art") and not cover) else cover
                    self.require_song(st.user, spec)
                    lrc = lrc or await self.align(spec, raw, st.user)
                    await self.finish(st, spec, res, raw, node, cover, lrc)
                    log.info("adopted orphaned job %s from %s", rec["job"][:8], node.name)
                except SongGone:
                    await self.drop_job_files(node, rec)
                    log.info("dropped orphaned job %s from %s: target no longer exists", rec["job"][:8], node.name)
                finally:
                    self.watching.discard(rec["job"])
        except Exception as e:
            log.warning("adopt on %s: %s", node.name, e)

    async def wait_job(self, node: Worker, job: str) -> dict:
        """Poll a worker job until it is done. The caller owns self.watching for the job (it must stay
        claimed until the file has been fetched and deleted, or adopt() would take it too)."""
        misses = 0
        while True:
            await asyncio.sleep(3)
            try:
                r = await self.get(node, f"/jobs/{job}", timeout=10)
            except httpx.HTTPError:
                misses += 1
                if misses > 40:
                    raise RuntimeError(f"{node.name} unreachable while rendering")
                continue
            if r.status_code == 404:
                raise RuntimeError(f"{node.name} lost the job (worker restarted?)")
            rec = r.json()
            if rec["status"] == "done":
                return rec["result"]
            if rec["status"] == "busy":
                raise NodeBusy("not enough free VRAM right now")
            if rec["status"] == "error":
                raise RuntimeError(rec.get("error") or "render failed")

    def pick_node(self) -> Worker | None:
        return self.registry.pick("render_audio")

    def pick_node_for(self, user: str, station_id: str | None) -> Worker | None:
        """A free render worker, preferring one that already has this station's LoRA loaded."""
        free = [w for w in self.registry.advertising("render_audio") if w.available("render_audio")]
        if not free:
            return None
        key = lora.station_lora_key(user, station_id)
        if key:
            for w in free:
                wk = lora.worker_lora_key(w)
                if wk == key or (wk and wk[1] == key[1] and (not wk[0] or wk[0] == key[0])):
                    return w
        else:
            for w in free:
                if lora.worker_lora_key(w) is None:
                    return w
        return free[0]

    # ---------- the loop ----------
    async def run(self):
        self.health_task = asyncio.create_task(self.poll_health())
        while True:
            try:
                self.node_free.clear()
                self.schedule()
            except Exception:
                log.exception("scheduler")
            try:
                await asyncio.wait_for(self.node_free.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass

    async def shutdown(self):
        """Stop generation, drop in-flight work, and sweep staging leftovers. Safe to call more than once."""
        self.shutting_down = True
        pending = [t for t in [self.health_task, self.lora_task, *self.tasks] if t and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self.client.aclose()
        except Exception:
            pass
        audio.sweep_generation_leftovers()

    def schedule(self):
        online = self.pool_online()
        for st in self.stations.values():   # say why nothing new is coming; clear it once the pool is back
            if not online and st.active() and not st.error:
                st.error = self.OFFLINE
            elif online and st.error == self.OFFLINE:
                st.error = ""
        if not online:
            return
        want = [st for st in self.stations.values()
                if st.active() and db.user_exists(st.user)
                and (not st.active_station_id or db.sub_station(st.user, st.active_station_id))
                and st.ahead() < tuning.get("buffer") + 1 and time.time() > st.backoff_until]
        free = [w for w in self.registry.advertising("render_audio") if w.available("render_audio")]

        def _rank(st: Station) -> tuple:
            # Starving stations (ahead == 0) stay first so LoRA batching never stalls a silent station.
            starving = 0 if st.ahead() == 0 else 1
            key = lora.station_lora_key(st.user, st.active_station_id)
            match = 0 if key and any(
                (lora.worker_lora_key(w) == key) or
                (lora.worker_lora_key(w) and lora.worker_lora_key(w)[1] == key[1]
                 and (not lora.worker_lora_key(w)[0] or lora.worker_lora_key(w)[0] == key[0]))
                for w in free) else 1
            return (starving, match, st.ahead(), st.last_seen)

        want.sort(key=_rank)
        for st in want:
            node = self.pick_node_for(st.user, st.active_station_id)
            if not node:
                return
            lease = Lease(node, "render_audio", "waiting")
            job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
            st.inflight.append(job)
            t = asyncio.create_task(self.produce(st, lease, job))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
        # Logged-in user one-off Singles
        while self.single_queue:
            node = self.pick_node()
            if not node:
                return
            jid = self.single_queue.popleft()
            if jid not in self.single_jobs:
                continue
            t = asyncio.create_task(self._single_render(jid, Lease(node, "render_audio", "generating")))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
        # Tickets are low priority: they only get a studio that no listener's station asked for this round.
        while self.guest_queue:
            node = self.pick_node()
            if not node:
                return
            token = self.guest_queue.popleft()
            if token not in self.guest_jobs:
                continue
            t = asyncio.create_task(self._guest_render(token, Lease(node, "render_audio", "generating")))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)

    # ---------- logged-in user Singles (isolated one-off songs; never affect Vibe preferences) ----------
    def single_ask(self, user: str, prompt: str, vocals: bool | None = None,
                   language: str | None = None, subtitle_language: str | None = None) -> dict:
        now = time.time()
        self.single_jobs = {k: v for k, v in self.single_jobs.items()
                            if v["status"] in ("queued", "making") or now - v["queued"] < 3600}
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "user": user, "status": "queued", "prompt": prompt, "vocals": vocals,
               "language": language or None, "subtitle_language": subtitle_language or None,
               "queued": now, "title": "", "error": "", "track_id": None}
        self.single_jobs[jid] = job
        self.single_queue.append(jid)
        self.kick()
        return job

    def user_single_jobs(self, user: str) -> list[dict]:
        now = time.time()
        out = []
        keys = ("id", "status", "prompt", "vocals", "language", "subtitle_language",
                "title", "error", "track_id", "queued")
        for j in self.single_jobs.values():
            if j["user"] != user:
                continue
            if j["status"] in ("queued", "making") or now - j["queued"] < 600:
                out.append({k: j.get(k) for k in keys})
        out.sort(key=lambda x: x["queued"], reverse=True)
        return out

    async def _single_render(self, jid: str, lease: Lease):
        job = self.single_jobs[jid]
        job["status"] = "making"
        node = lease.worker
        user = job["user"]
        try:
            st = self.station(user)
            neutral = {"vocals": True if job["vocals"] is None else bool(job["vocals"]), "genres": [], "mood": ""}
            recent = [r["title"] for r in db.q("SELECT title FROM tracks WHERE user=? AND is_single=1 ORDER BY created DESC LIMIT 12", user)]
            specs = []
            comp = self.composer_node()
            instrumental = job["vocals"] is False
            lang = None if instrumental else (job.get("language") or None)
            sub = None if instrumental else (job.get("subtitle_language") or None)
            if comp:
                msgs = maestro.single_messages(job["prompt"], vocals=job["vocals"], recent_titles=recent,
                                               language=lang)
                try:
                    specs, _ = maestro.parse(await self.ask_maestro(msgs, 1), neutral)
                except Exception as e:
                    log.warning("single compose for %s: %s", user, e)
            if not specs:
                raise RuntimeError("The songwriter is resting right now. Try again in a little while.")
            spec = (await self.dedupe_titles(user, specs[:1], comp))[0]
            if lang:
                spec = (await self.attach_station_language(
                    [spec], {"language": lang, "subtitle": sub}, comp))[0]
            spec["epoch"] = -1          # isolated: never queued on the live radio station
            spec["is_single"] = 1
            spec["station_id"] = None
            spec["messages_user"] = job["prompt"]
            spec.setdefault("composer", composer_credit(comp.label if comp else node.label))
            job["title"] = spec.get("title") or ""
            self.require_song(user, spec)
            tid = await self.render_song(st, lease, spec, tuning.pick_seed())
            if tid is None:
                raise RuntimeError("The studio got busy. Try again in a minute.")
            job.update(status="done", track_id=tid)
            log.info("single %s '%s' filed for %s", tid, spec["title"], user)
        except SongGone:
            log.info("dropped single for %s: target no longer exists", user)
            job.update(status="failed", error="That song can no longer be saved.")
        except Exception as e:
            log.warning("single render for %s on %s failed: %s", user, node.name, e)
            job.update(status="failed", error=str(e)[:200] if isinstance(e, RuntimeError) else
                       "Something went wrong making your single. You can try again.")
        finally:
            lease.release()
            self.kick()

    # ---------- tickets (one free song for someone without an account; see ticket.py) ----------
    def guest_ask(self, token: str, prompt: str, vocals: bool | None = None,
                  language: str | None = None, subtitle_language: str | None = None):
        self.guest_jobs = {k: v for k, v in self.guest_jobs.items()
                           if v["status"] in ("queued", "making") or time.time() - v["queued"] < 86400}
        instrumental = vocals is False
        self.guest_jobs[token] = {"status": "queued", "prompt": prompt, "vocals": vocals,
                                  "language": None if instrumental else (language or None),
                                  "subtitle_language": None if instrumental else (subtitle_language or None),
                                  "queued": time.time(), "error": "", "track_id": None}
        self.guest_queue.append(token)
        self.kick()

    async def _guest_render(self, token: str, lease: Lease):
        from . import ticket
        job = self.guest_jobs[token]
        job["status"] = "making"
        node = lease.worker
        try:
            user = ticket.GUEST
            db.ensure_user(user, "Guest")
            s = dict(db.user_settings(user))
            if job.get("vocals") is False:
                s["vocals"] = False
            elif job.get("vocals") is True:
                s["vocals"] = True
            instrumental = job.get("vocals") is False or not s.get("vocals", True)
            lang = None if instrumental else (job.get("language") or None)
            sub = None if instrumental else (job.get("subtitle_language") or None)
            st = self.station(user)
            specs = []
            comp = self.composer_node()
            if comp:
                msgs = maestro.messages(user, s, 1, steer=job["prompt"], language=lang)
                try:
                    specs, _ = maestro.parse(await self.ask_maestro(msgs, 1), s)
                except Exception as e:
                    log.warning("ticket compose: %s", e)
            if not specs:
                raise RuntimeError("The songwriter is resting right now. Try again in a little while.")
            spec = (await self.dedupe_titles(user, specs[:1], comp))[0]
            if lang:
                spec = (await self.attach_station_language(
                    [spec], {"language": lang, "subtitle": sub, "vocals": False if instrumental else True},
                    comp))[0]
            elif instrumental:
                spec.pop("language", None)
                spec.pop("subtitle_language", None)
                spec.pop("subtitles", None)
            spec["epoch"] = -1   # filed in guest's library, never queued on a station
            spec["ticket"] = token
            spec.setdefault("composer", composer_credit(comp.label if comp else node.label))
            self.require_song(user, spec)
            tid = await self.render_song(st, lease, spec, tuning.pick_seed())
            if tid is None:
                raise RuntimeError("The studio got busy. Try again in a minute.")
            db.ex("UPDATE share_links SET track_id=? WHERE token=? AND kind='genpass'", tid, token)
            job.update(status="done", track_id=tid)
            log.info("ticket song %s filed for guest", tid)
        except SongGone:
            log.info("dropped ticket song: target no longer exists")
            job.update(status="failed", error="That song can no longer be saved.")
            db.ex("UPDATE share_links SET uses_left=1 WHERE token=? AND kind='genpass' AND track_id IS NULL", token)
        except Exception as e:
            log.warning("ticket render on %s failed: %s", node.name, e)
            job.update(status="failed", error=str(e)[:200] if isinstance(e, RuntimeError) else
                       "Something went wrong making your song. You can try again.")
            db.ex("UPDATE share_links SET uses_left=1 WHERE token=? AND kind='genpass' AND track_id IS NULL", token)
        finally:
            lease.release()
            self.kick()

    async def ask_maestro(self, messages: list, n: int) -> str:
        """POST /compose with compose_body to a compose worker and return the assistant text. The bench calls this too."""
        comp = self.composer_node()
        if not comp:
            raise RuntimeError("composer offline")
        lease = Lease(comp, "compose", "composing")
        try:
            r = await self.post(comp, "/compose", json=compose_body(messages, n), timeout=600)
        finally:
            lease.release()
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("compose reply had no text")
        return content

    async def semantic(self, user: str, s: dict) -> dict | None:
        """Embedding hints for the brief (taste.semantic). None when embed is off, offline or failing."""
        if not tuning.get("embed"):
            return None
        try:
            return await asyncio.wait_for(taste.semantic(self, user, s), timeout=30)
        except Exception as e:
            log.warning("semantic taste hints skipped: %s", e)
            return None

    async def embed(self, w: Worker, texts: list[str]) -> dict | None:
        """POST /embed on one worker -> {model, dim, vectors}, or None."""
        lease = Lease(w, "embed", "embedding")
        try:
            r = await self.post(w, "/embed", json={"texts": texts}, timeout=20)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data.get("vectors"), list) or len(data["vectors"]) != len(texts) or not data.get("model"):
                raise RuntimeError("malformed /embed reply")
            return data
        except Exception as e:
            log.warning("embed on %s failed: %s", w.name, e)
            w.cool("embed", 60)
            return None
        finally:
            lease.release()

    def render_body(self, user: str, spec: dict, seed: int, node: Worker | None = None, bundle_art: bool = False) -> dict:
        """The JSON body of the production /generate call. align=false: lyrics are aligned by an align_lyrics
        worker after the render. A pre-capability worker ignores it and still bundles its LRC."""
        body = {"caption": spec["caption"], "lyrics": spec["lyrics"],
                "seed": seed, "async": True, "align": False,
                "meta": {"user": user, "spec": spec}}
        if bundle_art:
            body["art"] = {"prompt": art.prompt(spec, spec.get("art", "")), "seed": tuning.pick_seed()}
        if int(tuning.get("song_seconds")) > 0:   # the length dial; 0 lets the music model choose
            body["duration"] = int(tuning.get("song_seconds"))
        attached = lora.render_lora(user, spec)
        if attached:
            body["lora"] = attached
        return body

    async def collect(self, node: Worker, spec: dict, res: dict) -> tuple[bytes, dict | None, str | None]:
        """Fetch a finished render (and any cover/LRC a pre-capability worker bundled), then clean the worker."""
        try:
            raw = (await self.get(node, res["file"])).content
            cover = await self.fetch_cover(node, res)
            lrc = await self.fetch_lrc(node, spec, res)
            return raw, cover, lrc
        finally:
            if res.get("file"):
                await self.drop(node, res["file"])

    async def render_song(self, st: Station, lease: Lease, spec: dict, seed: int, job: dict | None = None) -> str | None:
        """Record one planned song: audio on the leased render_audio worker and the cover on a render_art worker at
        the same time; release the render worker as soon as the audio is in; align the lyrics; file the track.
        Returns the track id, or None if the render worker answered busy (409; the spec is not consumed)."""
        node = lease.worker
        guard_lyrics(spec)
        self.require_song(st.user, spec)
        t0 = time.time()
        art_w = self.registry.route("render_art") if tuning.get("art") else None
        bundle = bool(tuning.get("art") and node.legacy and (art_w is None or art_w is node))
        art_task = asyncio.create_task(self.paint(spec, art_w)) if (art_w and not bundle) else None
        job_id = None
        worker_clean = False
        res: dict = {}
        try:
            node.phase = "generating"
            r = await self.post(node, "/generate", json=self.render_body(st.user, spec, seed, node, bundle), timeout=30)
            if r.status_code == 409:
                node.cool("render_audio", 90)
                log.info("%s busy (%s); will use another worker", node.name, r.text[:120])
                if art_task:
                    art_task.cancel()
                return None
            r.raise_for_status()
            job_id = r.json()["job"]
            self.watching.add(job_id)
            try:
                res = await self.wait_job(node, job_id)
                raw, cover, lrc = await self.collect(node, spec, res)
                worker_clean = True
            finally:
                self.watching.discard(job_id)
                if not worker_clean:
                    await self.drop_job_files(node, {"job": job_id, "result": res})
            self.require_song(st.user, spec)
            audio_done = time.time()
            node.jobs += 1
            node.fails = 0
            lease.release()          # the render GPU takes the next song while this one is finished
            self.kick()
            if job is not None:
                job["stage"] = "finishing"
            if art_task:
                cover = await art_task or cover
            self.require_song(st.user, spec)
            t_align = time.time()
            if not lrc:
                lrc, aligner = await self.align(spec, raw, st.user, with_worker=True)
            else:
                aligner = node.name
            self.require_song(st.user, spec)
            pipeline = {
                "render_audio": node.name, "render_art": (cover or {}).get("node") or (node.name if cover else None),
                "align_lyrics": aligner if lrc else None,
                "audio_seconds": round(audio_done - t0, 1), "art_seconds": (cover or {}).get("seconds"),
                "align_seconds": round(time.time() - t_align, 1) if lrc else None,
            }
            tid = await self.finish(st, spec, res, raw, node, cover, lrc, pipeline, t0)
            return tid
        except BaseException:
            if art_task and not art_task.done():
                art_task.cancel()
            if job_id and not worker_clean:
                await self.drop_job_files(node, {"job": job_id, "result": res})
            raise

    async def spec_for(self, st: Station, node: Worker | None = None) -> dict:
        async with st.lock:  # one compose per station at a time; the second job takes from the batch
            return await self._spec_for(st)

    async def _spec_for(self, st: Station) -> dict:
        if st.prompts and st.prompts[0]["epoch"] == st.epoch:
            return st.prompts.popleft()
        st.prompts.clear()
        epoch = st.epoch
        comp = self.composer_node()
        if st.active_station_id:
            sub = db.sub_station(st.user, st.active_station_id)
            if sub:
                vocals = bool(sub.get("vocals", True))
                neutral = {"vocals": vocals, "genres": [], "mood": ""}
                recent = [r["title"] for r in db.q(
                    "SELECT title FROM tracks WHERE user=? AND station_id=? ORDER BY created DESC LIMIT 15",
                    st.user, sub["id"])]
                specs = []
                if comp:
                    try:
                        t0 = time.time()
                        batch = tuning.get("compose_batch")
                        msgs = maestro.sub_station_messages(sub, batch, recent_titles=recent)
                        content = await self.ask_maestro(msgs, batch)
                        specs, _ = maestro.parse(content, neutral)
                        specs = await self.dedupe_titles(st.user, specs, comp)
                        specs = await self.attach_station_language(specs, sub, comp)
                        log.info("Maestro composed %d sub-station songs (%s) for %s on %s in %.0fs",
                                 len(specs), sub["title"], st.user, comp.name, time.time() - t0)
                    except Exception as e:
                        log.warning("sub-station compose failed: %s", e)
                        st.error = "Maestro couldn't be reached; playing a stand-in instrumental."
                if not specs:
                    specs = maestro.sub_station_fallback(sub, 1)
                for sp in specs:
                    sp["epoch"] = epoch
                    sp["station_id"] = sub["id"]
                    sp["is_single"] = 0
                    if not vocals:
                        sp["instrumental"] = True
                        sp["lyrics"] = ""
                        sp.pop("language", None)
                        sp.pop("subtitle_language", None)
                        sp.pop("subtitles", None)
                    elif sub.get("language"):
                        sp["language"] = sub["language"]
                    if vocals and sub.get("subtitle"):
                        sp["subtitle_language"] = sub["subtitle"]
                    sp["composer"] = "fallback" if sp.get("fallback") else composer_credit(comp.label if comp else "?")
                    sp["messages_user"] = sub["description"]
                st.prompts.extend(specs[1:])
                return specs[0]
            # The named station is gone from the lookup, but playback must not silently fall back to Vibe.
            raise RuntimeError("That station is unavailable right now.")
        s = db.user_settings(st.user)
        specs = []
        sem = await self.semantic(st.user, s) if comp else None
        if comp:
            try:
                t0 = time.time()
                content = await self.ask_maestro(
                    maestro.messages(st.user, s, tuning.get("compose_batch"), semantic=sem), tuning.get("compose_batch"))
                specs, mood = maestro.parse(content, s)
                specs = await self.dedupe_titles(st.user, specs, comp)
                if mood:
                    cur = db.user_settings(st.user)   # re-read: the listener may have changed something meanwhile
                    cur.update(mood)
                    db.save_settings(st.user, cur)
                log.info("Maestro composed %d songs for %s on %s in %.0fs (mood read: %s%s)", len(specs), st.user,
                         comp.name, time.time() - t0, mood.get("mood_read"), ", semantic hints" if sem else "")
            except Exception as e:
                log.warning("compose failed: %s", e)
                st.error = "Maestro couldn't be reached; playing a stand-in instrumental."
        if not specs:
            specs = maestro.fallback(s, 1, user=st.user)
        for sp in specs:
            sp["epoch"] = epoch
            sp["composer"] = "fallback" if sp.get("fallback") else composer_credit(comp.label if comp else "?")
            sp["messages_user"] = maestro.taste_brief(st.user, s, semantic=sem)
        st.prompts.extend(specs[1:])
        return specs[0]

    async def attach_station_language(self, specs: list[dict], station: dict, comp: Worker | None = None) -> list[dict]:
        """Stamp language metadata and, when Subtitles are set, translate each song line by line.
        Translation failures never drop the song: subtitles stay empty and generation continues."""
        instrumental_station = station.get("vocals") is False or station.get("vocals") == 0
        lang = None if instrumental_station else (station.get("language") or None)
        sub = None if instrumental_station else (station.get("subtitle") or None)
        for sp in specs:
            if lang:
                sp["language"] = lang
            if sub:
                sp["subtitle_language"] = sub
            lyrics = sp.get("lyrics") or ""
            if not sub or sp.get("instrumental") or not lyrics.strip():
                continue
            if lang and sub == lang:
                sp["subtitles"] = lyrics
                continue
            try:
                content = await self.ask_maestro(maestro.subtitle_messages(lyrics, lang, sub), 1)
                aligned = maestro.parse_subtitles(content, lyrics)
                if aligned:
                    sp["subtitles"] = aligned
            except Exception as e:
                log.warning("subtitle translation failed for '%s': %s", sp.get("title") or "", e)
        return specs

    async def fresh_title(self, comp: Worker, sp: dict, taken_stems: set[str],
                          recent_titles: list[str] | None = None, banned_stems: list[str] | None = None) -> str | None:
        recent_titles = list(recent_titles or [])
        banned = list(banned_stems or [])
        craft = maestro.pick_title_craft()
        avoid_bits = []
        if banned:
            avoid_bits.append("Do NOT use any of these overused words or their variants: " + ", ".join(banned[:20]) + ".")
        if recent_titles:
            avoid_bits.append("Do NOT reuse or closely echo: " + "; ".join(recent_titles[:12]) + ".")
        try:
            r = await self.post(comp, "/compose", json={"messages": [
                {"role": "system", "content": "You are Maestro, a radio station's music director. You name songs."},
                {"role": "user", "content": "Give this song a fresh, evocative Title Case title (1-4 words). "
                 f"Title style to use: {craft}. " + " ".join(avoid_bits)
                 + "\n\nGenre: " + sp["genre"] + "\nLyrics:\n" + (sp.get("lyrics") or sp["caption"])[:1500]
                 + '\n\nReply as JSON: {"title": "..."}'}],
                "temperature": float(tuning.get("title_temperature")), "max_tokens": 60, "response_format": {"type": "json_object"}}, timeout=120)
            r.raise_for_status()
            t = maestro.clean_title(str(json.loads(r.json()["choices"][0]["message"]["content"]).get("title") or ""))
            if not t or t == "Untitled" or filenames.track_stem(t) in taken_stems:
                return None
            if maestro.title_collides(t, recent_titles):
                return None
            return t
        except Exception as e:
            log.warning("retitle failed: %s", e)
            return None

    async def dedupe_titles(self, user: str, specs: list[dict], comp: Worker | None = None) -> list[dict]:
        """Ensure every planned song has a unique normalized filename stem for this author and no recent stem collision."""
        taken_stems = db.taken_filenames(user)
        recent_titles = [r["title"] for r in db.q("SELECT title FROM tracks WHERE user=? ORDER BY created DESC LIMIT 30", user)]
        banned_stems = maestro.overused_title_stems(user)
        for p in self.station(user).prompts:
            if p.get("title"):
                taken_stems.add(filenames.track_stem(p["title"]))
                recent_titles.insert(0, p["title"])
        for rec in self.renders.values():
            if rec.get("user") == user and rec.get("status") == "recording" and rec.get("title"):
                taken_stems.add(filenames.track_stem(rec["title"]))
                recent_titles.insert(0, rec["title"])
        for sp in specs:
            stem = filenames.track_stem(sp["title"])
            hit = maestro.title_collides(sp["title"], recent_titles)
            if stem not in taken_stems and not hit:
                taken_stems.add(stem)
                recent_titles.insert(0, sp["title"])
                continue
            reason = "duplicate" if stem in taken_stems else f"stem-collision with '{hit}'"
            new = await self.fresh_title(comp, sp, taken_stems, recent_titles, banned_stems) if comp else None
            if new:
                log.info("retitled %s '%s' -> '%s' (Maestro)", reason, sp["title"], new)
                sp["title"] = new
                taken_stems.add(filenames.track_stem(new))
                recent_titles.insert(0, new)
                continue
            lines = (sp.get("lyrics") or "").splitlines()
            cands = []
            for i, ln in enumerate(lines):
                if ln.strip().lower().startswith("[chorus"):
                    cands += [x for x in lines[i + 1:i + 4] if x.strip() and not x.strip().startswith("[")]
            cands += [x for x in lines if x.strip() and not x.strip().startswith("[")]
            for c in cands:
                words = re.sub(r"[^\w' ]", " ", c).split()[:4]
                fill = ("just", "the", "a", "an", "and", "of", "to", "in", "on", "my", "your", "so", "oh", "let", "but", "we", "i")
                while words and words[-1].lower() in fill:
                    words.pop()
                while words and words[0].lower() in fill:
                    words.pop(0)
                if len(words) < 2 or len(" ".join(words)) < 6:
                    continue
                t = maestro.clean_title(" ".join(words))
                if filenames.track_stem(t) not in taken_stems and not maestro.title_collides(t, recent_titles):
                    log.info("retitled %s '%s' -> '%s'", reason, sp["title"], t)
                    sp["title"] = t
                    break
            if filenames.track_stem(sp["title"]) in taken_stems:
                reprise = maestro.clean_title(sp["title"] + " (Reprise)")
                if filenames.track_stem(reprise) not in taken_stems:
                    sp["title"] = reprise
                else:
                    sp["title"], _ = filenames.disambiguate_title(sp["title"], taken_stems)
            taken_stems.add(filenames.track_stem(sp["title"]))
            recent_titles.insert(0, sp["title"])
        return specs

    async def produce(self, st: Station, lease: Lease, job: dict):
        node = lease.worker
        spec = None
        try:
            s = db.user_settings(st.user)
            job["wishes"] = {
                "genres": list(s.get("genres") or []), "mood": s.get("mood") or "",
                "vocals": bool(s.get("vocals", True)), "energy": s.get("energy") or "",
                "scene": s.get("scene") or "", "era": s.get("era") or "",
                "instruments": list(s.get("instruments") or []),
            }
            job["vocals"] = bool(s.get("vocals", True))
            spec = await self.spec_for(st)
            self.require_song(st.user, spec)
            seed = tuning.pick_seed()
            job.update(title=spec["title"], stage="generating", started=time.time(),
                       genre=spec.get("genre") or "", mood=spec.get("mood") or "",
                       prompt=spec.get("caption") or "", lyrics=spec.get("lyrics") or "",
                       subtitles=spec.get("subtitles") or "", language=spec.get("language"),
                       subtitle_language=spec.get("subtitle_language"),
                       vocals=not bool(spec.get("instrumental")), seed=seed,
                       composer=spec.get("composer") or "", bpm=None, key="")
            tid = await self.render_song(st, lease, spec, seed, job)
            if tid is None:   # busy: put the plan back for the next free worker
                st.prompts.appendleft(spec)
                return
            st.error = ""
        except NodeBusy as e:
            node.cool("render_audio", 120)
            if spec:
                st.prompts.appendleft(spec)
            log.info("%s busy (%s); rerouting", node.name, e)
        except SongGone:
            log.info("dropped in-flight song for %s: target no longer exists", st.user)
        except Exception as e:
            log.exception("job on %s failed", node.name)
            st.error = f"{node.label}: {str(e)[:200]}"
            node.fails += 1
            node.cool("render_audio", min(900, 60 * 2 ** (node.fails - 1)))
            if spec:
                st.prompts.appendleft(spec)
            st.backoff_until = time.time() + 5
        finally:
            lease.release()
            if job in st.inflight:
                st.inflight.remove(job)
            self.kick()

    @staticmethod
    def art_body(prompt: str) -> dict:
        """The /art request. Painting size and effort are sent only when their dials moved off the worker's usual
        768 px / 4 steps, so an unchanged station talks to a worker exactly as before."""
        body = {"prompt": prompt, "seed": tuning.pick_seed()}
        if int(tuning.get("art_size")) != int(tuning.default("art_size")):
            body["size"] = int(tuning.get("art_size"))
        if int(tuning.get("art_steps")) != int(tuning.default("art_steps")):
            body["steps"] = int(tuning.get("art_steps"))
        return body

    async def paint(self, spec: dict, w: Worker | None = None) -> dict | None:
        """One cover from a render_art worker (POST /art). Never fails the song: None means the gradient cover."""
        w = w or self.registry.route("render_art")
        if not w:
            return None
        prompt = art.prompt(spec, spec.get("art", ""))
        lease = Lease(w, "render_art", "painting")
        path = None
        try:
            r = await self.post(w, "/art", json=self.art_body(prompt), timeout=900)
            if r.status_code == 404:   # it stopped providing render_art; the next health poll re-learns its set
                w.caps.discard("render_art")
                return None
            r.raise_for_status()
            res = r.json()
            path = res.get("file")
            got = await self.get(w, res["file"], timeout=60)
            got.raise_for_status()
            png = await asyncio.to_thread(art.normalize, got.content)
            return {**res, "png": png, "node": w.name}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("cover from %s unusable, using the gradient: %s", w.name, e)
            w.cool("render_art", 60)
            return None
        finally:
            if path:
                await self.drop(w, path)
            lease.release()

    @staticmethod
    def known_language(value) -> str | None:
        """ISO-639-1 lyrics language, or None when unset or unknown."""
        try:
            return db.norm_lang(value)
        except ValueError:
            return None

    @staticmethod
    def align_language(spec: dict, user: str | None = None) -> str | None:
        """Lyrics language for POST /align.

        Prefer the spec (fresh songs and adopted orphan jobs carry it), then the filed
        track row, then the named station. Unset or unknown values become None so older
        workers can ignore the field and newer ones can auto-detect."""
        code = Cluster.known_language(spec.get("language"))
        if code:
            return code
        tid = spec.get("id") or spec.get("track_id")
        row = db.track(tid) if tid else None
        station_id = spec.get("station_id")
        if row:
            code = Cluster.known_language(row.get("language"))
            if code:
                return code
            station_id = station_id or row.get("station_id")
            user = user or row.get("user")
        who = user or spec.get("user")
        if station_id and who:
            st = db.sub_station(who, station_id)
            if st:
                return Cluster.known_language(st.get("language"))
        return None

    @staticmethod
    def align_body(spec: dict, raw: bytes, user: str) -> dict:
        """The JSON body of POST /align. language is an ISO-639-1 code, or None when unset.
        Older workers ignore unknown JSON fields, so adding language stays compatible."""
        return {
            "lyrics": spec["lyrics"], "title": spec.get("title") or "", "artist": user, "format": "flac",
            "audio_b64": base64.b64encode(raw).decode(),
            "language": Cluster.align_language(spec, user),
        }

    async def align(self, spec: dict, raw: bytes, user: str, with_worker: bool = False):
        """Synced LRC from an align_lyrics worker (POST /align with the FLAC). Never fails the song."""
        text, who = None, None
        w = None
        if tuning.get("align") and not spec.get("instrumental") and (spec.get("lyrics") or "").strip():
            w = self.registry.route("align_lyrics")
        if w:
            lease = Lease(w, "align_lyrics", "aligning")
            try:
                r = await self.post(w, "/align", timeout=900, json=self.align_body(spec, raw, user))
                if r.status_code == 404:
                    w.caps.discard("align_lyrics")
                else:
                    r.raise_for_status()
                    got = r.json().get("text")
                    if isinstance(got, str) and got.strip():
                        text, who = got, w.name
            except Exception as e:
                log.warning("lyrics alignment on %s failed, leaving the song unsynced: %s", w.name, e)
                w.cool("align_lyrics", 60)
            finally:
                lease.release()
        return (text, who) if with_worker else text

    async def fetch_lrc(self, node: Worker, spec: dict, res: dict) -> str | None:
        """An LRC a pre-capability worker bundled into its render result. Never fails the song."""
        if spec.get("instrumental"):
            return None
        blob = res.get("lrc")
        if not blob:
            return None
        text = blob.get("text") if isinstance(blob, dict) else None
        path = blob.get("file") if isinstance(blob, dict) else None
        if not (text and str(text).strip()) and path:
            try:
                r = await self.get(node, path, timeout=30)
                r.raise_for_status()
                text = r.text
            except Exception as e:
                log.warning("lrc from %s unusable, leaving the song unsynced: %s", node.name, e)
                return None
        if path:
            await self.drop(node, path)
        text = text if isinstance(text, str) and text.strip() else None
        return text

    async def fetch_cover(self, node: Worker, res: dict) -> dict | None:
        """A cover a pre-capability worker bundled into its render result. Never fails the song."""
        c = res.get("cover")
        if not c or not c.get("file"):
            return None
        try:
            r = await self.get(node, c["file"], timeout=30)
            r.raise_for_status()
            png = await asyncio.to_thread(art.normalize, r.content)
            await self.drop(node, c["file"])
            return {**c, "png": png, "node": node.name}
        except Exception as e:
            log.warning("cover from %s unusable, using the gradient: %s", node.name, e)
            return None

    async def finish(self, st: Station, spec: dict, res: dict, raw: bytes, node: Worker, cover: dict | None = None,
                     lrc_text: str | None = None, pipeline: dict | None = None, t0: float | None = None):
        self.require_song(st.user, spec)
        guard_lyrics(spec)
        if lrc_text:
            lrc_text = lyricfix.normalize_lrc(lrc_text, spec.get("lyrics") or "")
        tid = uuid.uuid4().hex[:12]
        plan = res.get("plan") or {}
        prompt = {
            "title": spec["title"], "genre": spec["genre"], "mood": spec["mood"],
            "caption": spec["caption"], "lyrics": spec["lyrics"], "instrumental": spec["instrumental"],
            "subtitles": spec.get("subtitles") or "", "language": spec.get("language") or None,
            "subtitle_language": spec.get("subtitle_language") or None,
            "composer": spec["composer"], "listener_brief": spec.get("messages_user", ""),
            "ace": {"engine": res.get("engine") or "ACE Music V1 Flash", "node": node.name, "seed": res.get("seed"),
                    "plan": plan, "ace_title": res.get("title"), "gen_seconds": res.get("gen_seconds")},
        }
        engine = (cover or {}).get("engine") or art.ENGINE
        if cover:
            prompt["art"] = {"engine": engine, "idea": spec.get("art", ""), "prompt": cover.get("prompt"),
                             "seed": cover.get("seed"), "backend": cover.get("backend"), "seconds": cover.get("seconds"),
                             "node": cover.get("node")}
        raw_title = spec["title"] or maestro.clean_title(res.get("title") or "")
        title, filename = filenames.disambiguate_title(raw_title, db.taken_filenames(st.user))
        prompt["title"] = title
        t = {
            "id": tid, "user": st.user, "artist": st.user, "title": title, "filename": filename, "genre": spec["genre"],
            "mood": spec["mood"], "caption": spec["caption"], "lyrics": spec["lyrics"],
            "subtitles": spec.get("subtitles") or "", "language": spec.get("language") or None,
            "subtitle_language": spec.get("subtitle_language") or None,
            "instrumental": spec["instrumental"], "prompt": "",
            "node": node.name, "composer": spec["composer"], "seconds": res.get("seconds"),
            "gen_seconds": res.get("gen_seconds"), "bpm": plan.get("bpm"), "keyscale": plan.get("keyscale"),
            "seed": res.get("seed"), "hue": spec["hue"], "created": time.time(),
            "cover_prompt": (cover or {}).get("prompt") or "", "cover_engine": engine if cover else "",
            "audio_engine": res.get("engine") or "ACE Music V1 Flash",
        }
        if pipeline is not None:   # which worker did which stage, and the wall clock from render dispatch to tagging
            pipeline["wall_seconds"] = round(time.time() - t0, 1) if t0 else None
            prompt["pipeline"] = pipeline
        t["prompt"] = json.dumps(prompt, ensure_ascii=False, indent=1)
        row_written = False
        try:
            async with self.commit_lock:
                self.require_song(st.user, spec)
                title, filename = filenames.disambiguate_title(raw_title, db.taken_filenames(st.user))
                t["title"], t["filename"] = title, filename
                prompt["title"] = title
                t["prompt"] = json.dumps(prompt, ensure_ascii=False, indent=1)
                worker = asyncio.ensure_future(asyncio.to_thread(
                    audio.finish, raw, t, (cover or {}).get("png"), lrc_text,
                    lambda: self.require_song(st.user, spec)))
                try:
                    await worker
                except asyncio.CancelledError:
                    try:
                        await asyncio.shield(worker)
                    except Exception:
                        pass
                    raise
                self.require_song(st.user, spec)
                db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,subtitles,language,subtitle_language,
                         instrumental,prompt,node,composer,seconds,gen_seconds,bpm,keyscale,seed,hue,created,station_id,is_single)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      tid, st.user, t["title"], t["filename"], t["genre"], t["mood"], t["caption"], t["lyrics"],
                      t.get("subtitles") or "", t.get("language"), t.get("subtitle_language"), int(t["instrumental"]),
                      t["prompt"], node.name, t["composer"], t["seconds"], t["gen_seconds"], t["bpm"], t["keyscale"],
                      t["seed"], t["hue"], t["created"], spec.get("station_id"), int(bool(spec.get("is_single"))))
                row_written = True
                self.require_song(st.user, spec)
        except BaseException:
            if row_written:
                db.ex("DELETE FROM tracks WHERE id=?", tid)
            audio.discard_track(st.user, tid, t.get("filename"))
            raise
        node.last_job = {"title": t["title"], "seconds": t["seconds"], "gen_seconds": t["gen_seconds"], "at": time.time()}
        if (spec["epoch"] == st.epoch and not spec.get("is_single")
                and spec.get("station_id") == st.active_station_id):
            st.upcoming.append(tid)
        log.info("track %s '%s' for %s on %s (%.0fs audio, %.0fs gen%s%s%s)", tid, t["title"], st.user, node.name,
                 t["seconds"] or 0, t["gen_seconds"] or 0, ", synced" if lrc_text else "",
                 f", art on {cover.get('node')}" if cover and cover.get("node") else "",
                 f", wall {pipeline['wall_seconds']}s" if pipeline and pipeline.get("wall_seconds") else "")
        return tid

    # ---------- the bench (dry-run plans, and an opt-in recording of one of them) ----------
    PLAN_TTL = 20 * 60

    def stash_plan(self, user: str, specs: list[dict]) -> str:
        now = time.time()
        self.plans = {k: v for k, v in self.plans.items() if now - v[0] < self.PLAN_TTL}
        token = uuid.uuid4().hex
        self.plans[token] = (now, user, json.loads(json.dumps(specs)))
        return token

    def plan_spec(self, token: str, index: int) -> tuple[str, dict] | None:
        row = self.plans.get(token)
        if not row or time.time() - row[0] >= self.PLAN_TTL:
            self.plans.pop(token, None)
            return None
        specs = row[2]
        if index < 0 or index >= len(specs):
            return None
        return row[1], json.loads(json.dumps(specs[index]))

    def begin_render(self, user: str, spec: dict) -> str:
        """Take a free render_audio worker the way the scheduler does (available()) and record one already-planned
        song. The song is filed in that listener's library and does not cut into the one that is playing."""
        node = self.pick_node()
        if not node:
            raise StudioBusy()
        lease = Lease(node, "render_audio", "generating")
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        self.renders = {k: v for k, v in self.renders.items()
                        if v.get("status") == "recording" or now - v.get("started", now) < 3600}
        self.renders[rid] = {"status": "recording", "user": user, "title": spec.get("title") or "",
                             "started": now, "track_id": None, "error": "", "node": node.name}
        task = asyncio.create_task(self._bench_render(rid, user, spec, lease))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return rid

    async def _bench_render(self, rid: str, user: str, spec: dict, lease: Lease):
        rec = self.renders[rid]
        node = lease.worker
        try:
            st = self.station(user)
            comp = self.composer_node()
            spec = (await self.dedupe_titles(user, [spec], comp))[0]
            spec["epoch"] = -1   # finish() files it and leaves the live queue alone
            if not spec.get("composer"):
                spec["composer"] = composer_credit(node.label)
            rec["title"] = spec.get("title") or ""
            seed = tuning.pick_seed()
            self.require_song(user, spec)
            tid = await self.render_song(st, lease, spec, seed)
            if tid is None:
                rec["status"], rec["error"] = "error", "That studio is busy. Nothing was saved."
                return
            rec["track_id"] = tid
            rec["status"] = "done"
        except SongGone:
            rec["status"], rec["error"] = "error", "That song can no longer be saved."
        except Exception as e:
            log.exception("bench render on %s", node.name)
            rec["status"], rec["error"] = "error", str(e)[:200]
            node.fails += 1
        finally:
            lease.release()
            self.kick()

    # ---------- playback ----------
    def _fresh_next(self, st: Station) -> dict | None:
        """The first queued fresh track that may play on the listener's active station (or main Vibe)."""
        for tid in st.upcoming:
            t = db.track(tid)
            if (t and t["rating"] >= 0 and not t.get("is_single")
                    and t.get("station_id") == st.active_station_id):
                return t
        return None

    def _replay_pool(self, st: Station) -> list[dict]:
        recent = {r["track_id"] for r in db.q(
            "SELECT track_id FROM plays WHERE user=? ORDER BY ts DESC LIMIT 12", st.user)}
        if st.current:
            recent.add(st.current)
        if st.active_station_id:
            lib = db.q("""SELECT * FROM tracks WHERE user=? AND station_id=? AND is_single=0 AND rating>=0
                          ORDER BY rating DESC, plays ASC, created DESC LIMIT 40""",
                       st.user, st.active_station_id)
        else:
            lib = db.q("""SELECT * FROM tracks WHERE user=? AND station_id IS NULL AND is_single=0 AND rating>=0
                          ORDER BY rating DESC, plays ASC, created DESC LIMIT 40""", st.user)
        unused = [t for t in lib if t["id"] not in recent]
        if unused:
            return unused
        others = [t for t in lib if t["id"] != st.current]
        # A station with one playable song (or every song just heard) repeats rather than stalling or leaving.
        return others or lib

    def _held_replay(self, st: Station) -> dict | None:
        """The replay a peek picked ahead of time, while it is still one /api/next could pick now."""
        if not st.peeked:
            return None
        return next((t for t in self._replay_pool(st) if t["id"] == st.peeked), None)

    def peek_next(self, st: Station) -> tuple[dict | None, str]:
        """What /api/next would most likely play next, without playing it or changing plays or history.

        A fresh queued track is certain. When the queue is dry and the station replays from the library, the pick is
        random, so it is made once here and held (st.peeked) for /api/next to play, which lets the player preload it.
        """
        fresh = self._fresh_next(st)
        if fresh:
            st.peeked = None
            return fresh, "fresh"
        if st.wait_fresh:
            return None, "waiting"
        held = self._held_replay(st)
        if held:
            return held, "replay"
        pool = self._replay_pool(st)
        if not pool:
            st.peeked = None
            return None, "waiting"
        liked = [t for t in pool if t["rating"] > 0]
        t = random.choice((liked if liked and random.random() < 0.6 else pool)[:12])
        st.peeked = t["id"]
        return t, "replay"

    def next_track(self, st: Station) -> tuple[dict | None, str]:
        while st.upcoming:
            tid = st.upcoming.popleft()
            t = db.track(tid)
            if (t and t["rating"] >= 0 and not t.get("is_single")
                    and t.get("station_id") == st.active_station_id):
                st.wait_fresh = False
                st.peeked = None
                return t, "fresh"
        if st.wait_fresh:
            return None, "waiting"
        # Buffer ran dry: replay from this listener's active station (or main library) rather than stall.
        # A replay the player already peeked (and preloaded) is the one that plays.
        held = self._held_replay(st)
        st.peeked = None
        if held:
            return held, "replay"
        pool = self._replay_pool(st)
        if pool:
            liked = [t for t in pool if t["rating"] > 0]
            return random.choice((liked if liked and random.random() < 0.6 else pool)[:12]), "replay"
        return None, "waiting"

cluster: Cluster | None = None
