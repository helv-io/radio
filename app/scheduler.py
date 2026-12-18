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

from . import art, audio, db, filenames, maestro, taste, tuning
from .config import settings
from .browser_worker import (BROWSER_ART_ENGINE, BROWSER_COVER_MAX_BYTES, BROWSER_ENGINE,
                             BROWSER_JOB_MAX_BYTES, BROWSER_LRC_MAX_BYTES, BROWSER_TEXT_ENGINE,
                             BrowserJob, BrowserWorker, clean_phase, clean_worker_id,
                             strip_llm_noise, wav_to_flac)
from .workers import Registry, Worker

log = logging.getLogger("radio")
logging.getLogger("httpx").setLevel(logging.WARNING)

Node = Worker   # pre-capability name


class NodeBusy(Exception):
    """The worker can't take a render right now (another GPU user); not a failure."""


class StudioBusy(Exception):
    """No render_audio worker is available() for a real recording. Planning does not use this gate."""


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
        self.guest_queue: deque = deque()          # ticket tokens waiting for a studio nobody else needs
        self.guest_jobs: dict[str, dict] = {}      # token -> {status, prompt, queued, error, track_id}
        self.browser_workers: dict[str, BrowserWorker] = {}
        self.browser_jobs: dict[str, BrowserJob] = {}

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

    # ---------- stations ----------
    def station(self, user: str) -> Station:
        st = self.stations.get(user)
        if not st:
            st = self.stations[user] = Station(user)
            # tracks generated but never played survive a restart as the start of the queue
            for r in db.q("""SELECT id FROM tracks WHERE user=? AND plays=0 AND rating>=0
                             ORDER BY created DESC LIMIT 2""", user)[::-1]:
                st.upcoming.append(r["id"])
        return st

    def retune(self, st: Station):
        """Taste changed (genre, vocals, steer, dislike): drop what was planned for the old taste."""
        st.epoch += 1
        st.prompts.clear()
        st.upcoming.clear()   # those tracks stay in the library for replay
        st.backoff_until = 0
        self.kick()

    def kick(self):
        self.node_free.set()

    OFFLINE = "The studio is offline right now; replaying your library until it's back."

    def prune_browser_workers(self, now: float | None = None) -> int:
        """Drop browser workers whose heartbeat TTL expired and requeue any jobs they held."""
        ts = time.time() if now is None else now
        expired = [wid for wid, bw in self.browser_workers.items() if bw.expired(ts)]
        for wid in expired:
            bw = self.browser_workers.pop(wid, None)
            if bw:
                self._release_browser_jobs(wid)
                log.info("browser worker %s (%s) expired", bw.name, bw.user)
        orphan_jobs = [jid for jid, j in self.browser_jobs.items() if j.worker_id not in self.browser_workers]
        for jid in orphan_jobs:
            self._release_browser_job(jid)
        return len(expired)

    def _release_browser_job(self, job_id: str):
        bjob = self.browser_jobs.pop(job_id, None)
        if not bjob:
            return
        st = self.stations.get(bjob.user)
        if st:
            if bjob.inflight in st.inflight:
                st.inflight.remove(bjob.inflight)
            if bjob.spec and bjob.spec.get("epoch") == st.epoch:
                st.prompts.appendleft(bjob.spec)

    def _release_browser_jobs(self, worker_id: str):
        jids = [jid for jid, j in self.browser_jobs.items() if j.worker_id == worker_id]
        for jid in jids:
            self._release_browser_job(jid)

    def user_browser_workers(self, user: str) -> list[BrowserWorker]:
        self.prune_browser_workers()
        return [bw for bw in self.browser_workers.values() if bw.user == user]

    def has_browser_worker(self, user: str | None = None) -> bool:
        self.prune_browser_workers()
        if user is None:
            return bool(self.browser_workers)
        return any(bw.user == user for bw in self.browser_workers.values())

    def user_local_only(self, user: str) -> bool:
        """True while this listener has a live browser worker with 100% Local on: no cluster worker gets their songs."""
        return any(bw.local_only for bw in self.user_browser_workers(user))

    def pool_online(self, user: str | None = None) -> bool:
        """New songs need a render_audio worker; compose, art, lyrics and embed only make them better."""
        return self.registry.online("render_audio") or self.has_browser_worker(user)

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

    async def adopt(self, node: Worker):
        """Pick up songs a render worker finished for us while nobody was waiting (e.g. across a redeploy)."""
        try:
            r = await self.get(node, "/jobs", timeout=10)
            if r.status_code != 200:
                return
            for rec in r.json().get("jobs", []):
                meta = rec.get("meta") or {}
                if rec.get("job") in self.watching or not meta.get("user") or not meta.get("spec"):
                    continue
                if rec.get("status") == "done":
                    self.watching.add(rec["job"])
                    try:
                        st = self.station(meta["user"])
                        spec = meta["spec"]
                        spec["epoch"] = st.epoch
                        res = rec["result"]
                        raw, cover, lrc = await self.collect(node, spec, res)
                        local = self.user_local_only(st.user)
                        cover = await self.paint(spec) if (tuning.get("art") and not cover and not local) else cover
                        lrc = lrc or (None if local else await self.align(spec, raw, st.user))
                        await self.finish(st, spec, res, raw, node, cover, lrc)
                        log.info("adopted orphaned job %s from %s", rec["job"][:8], node.name)
                    finally:
                        self.watching.discard(rec["job"])
                elif rec.get("status") in ("error", "busy"):
                    await self.drop(node, f"/files/{rec['job']}.flac")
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

    # ---------- the loop ----------
    async def run(self):
        asyncio.create_task(self.poll_health())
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

    def schedule(self):
        self.prune_browser_workers()
        http_online = self.registry.online("render_audio")
        for st in self.stations.values():   # say why nothing new is coming; clear it once the pool is back
            st_online = http_online or self.has_browser_worker(st.user)
            if not st_online and st.active() and not st.error:
                st.error = self.OFFLINE
            elif st_online and st.error == self.OFFLINE:
                st.error = ""
        if not http_online:
            return
        want = [st for st in self.stations.values()
                if st.active() and st.ahead() < tuning.get("buffer") + 1 and time.time() > st.backoff_until
                and not self.user_local_only(st.user)]
        want.sort(key=lambda s: (s.ahead(), s.last_seen))
        for st in want:
            node = self.pick_node()
            if not node:
                return
            lease = Lease(node, "render_audio", "waiting")
            job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
            st.inflight.append(job)
            t = asyncio.create_task(self.produce(st, lease, job))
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

    # ---------- tickets (one free song for someone without an account; see ticket.py) ----------
    def guest_ask(self, token: str, prompt: str):
        self.guest_jobs = {k: v for k, v in self.guest_jobs.items()
                           if v["status"] in ("queued", "making") or time.time() - v["queued"] < 86400}
        self.guest_jobs[token] = {"status": "queued", "prompt": prompt, "queued": time.time(), "error": "",
                                  "track_id": None}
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
            s = db.user_settings(user)
            st = self.station(user)
            specs = []
            comp = self.composer_node()
            if comp:
                msgs = maestro.messages(user, s, 1, steer=job["prompt"])
                try:
                    specs, _ = maestro.parse(await self.ask_maestro(msgs, 1), s)
                except Exception as e:
                    log.warning("ticket compose: %s", e)
            if not specs:
                raise RuntimeError("The songwriter is resting right now. Try again in a little while.")
            spec = (await self.dedupe_titles(user, specs[:1], comp))[0]
            spec["epoch"] = -1   # filed in guest's library, never queued on a station
            spec.setdefault("composer", f"Maestro (OpenBot on {comp.name if comp else node.name})")
            tid = await self.render_song(st, lease, spec, tuning.pick_seed())
            if tid is None:
                raise RuntimeError("The studio got busy. Try again in a minute.")
            db.ex("UPDATE share_links SET track_id=? WHERE token=? AND kind='genpass'", tid, token)
            job.update(status="done", track_id=tid)
            log.info("ticket song %s filed for guest", tid)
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
        return body

    async def collect(self, node: Worker, spec: dict, res: dict) -> tuple[bytes, dict | None, str | None]:
        """Fetch a finished render (and any cover/LRC a pre-capability worker bundled), then clean the worker."""
        raw = (await self.get(node, res["file"])).content
        cover = await self.fetch_cover(node, res)
        lrc = await self.fetch_lrc(node, spec, res)
        await self.drop(node, res["file"])
        return raw, cover, lrc

    async def render_song(self, st: Station, lease: Lease, spec: dict, seed: int, job: dict | None = None) -> str | None:
        """Record one planned song: audio on the leased render_audio worker and the cover on a render_art worker at
        the same time; release the render worker as soon as the audio is in; align the lyrics; file the track.
        Returns the track id, or None if the render worker answered busy (409; the spec is not consumed)."""
        node = lease.worker
        t0 = time.time()
        art_w = self.registry.route("render_art") if tuning.get("art") else None
        bundle = bool(tuning.get("art") and node.legacy and (art_w is None or art_w is node))
        art_task = asyncio.create_task(self.paint(spec, art_w)) if (art_w and not bundle) else None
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
            finally:
                self.watching.discard(job_id)
            audio_done = time.time()
            node.jobs += 1
            node.fails = 0
            lease.release()          # the render GPU takes the next song while this one is finished
            self.kick()
            if job is not None:
                job["stage"] = "finishing"
            if art_task:
                cover = await art_task or cover
            t_align = time.time()
            if not lrc:
                lrc, aligner = await self.align(spec, raw, st.user, with_worker=True)
            else:
                aligner = node.name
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
            raise

    async def spec_for(self, st: Station, node: Worker | None = None) -> dict:
        async with st.lock:  # one compose per station at a time; the second job takes from the batch
            return await self._spec_for(st)

    async def _spec_for(self, st: Station) -> dict:
        if st.prompts and st.prompts[0]["epoch"] == st.epoch:
            return st.prompts.popleft()
        st.prompts.clear()
        s = db.user_settings(st.user)
        epoch = st.epoch
        specs = []
        comp = self.composer_node()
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
            specs = maestro.fallback(s, 1)
        for sp in specs:
            sp["epoch"] = epoch
            sp["composer"] = "fallback" if sp.get("fallback") else f"Maestro (OpenBot on {comp.name if comp else '?'})"
            sp["messages_user"] = maestro.taste_brief(st.user, s, semantic=sem)
        st.prompts.extend(specs[1:])
        return specs[0]

    async def fresh_title(self, comp: Worker, sp: dict, taken_stems: set[str], taken_titles: set[str] | None = None) -> str | None:
        avoid = taken_titles if taken_titles is not None else taken_stems
        try:
            r = await self.post(comp, "/compose", json={"messages": [
                {"role": "system", "content": "You are Maestro, a radio station's music director. You name songs."},
                {"role": "user", "content": "Give this song a new short, evocative Title Case title (1-4 words) that is NOT any of: "
                 + "; ".join(sorted(avoid))[:3000] + "\n\nGenre: " + sp["genre"] + "\nLyrics:\n" + (sp.get("lyrics") or sp["caption"])[:1500]
                 + '\n\nReply as JSON: {"title": "..."}'}],
                "temperature": float(tuning.get("title_temperature")), "max_tokens": 60, "response_format": {"type": "json_object"}}, timeout=120)
            r.raise_for_status()
            t = maestro.clean_title(str(json.loads(r.json()["choices"][0]["message"]["content"]).get("title") or ""))
            return t if t and t != "Untitled" and filenames.track_stem(t) not in taken_stems else None
        except Exception as e:
            log.warning("retitle failed: %s", e)
            return None

    async def dedupe_titles(self, user: str, specs: list[dict], comp: Node | None = None) -> list[dict]:
        """Ensure every planned song has a unique normalized filename stem for this author."""
        taken_stems = db.taken_filenames(user)
        taken_titles = {r["title"] for r in db.q("SELECT title FROM tracks WHERE user=?", user)}
        for p in self.station(user).prompts:
            if p.get("title"):
                taken_stems.add(filenames.track_stem(p["title"]))
                taken_titles.add(p["title"])
        for rec in self.renders.values():
            if rec.get("user") == user and rec.get("status") == "recording" and rec.get("title"):
                taken_stems.add(filenames.track_stem(rec["title"]))
                taken_titles.add(rec["title"])
        for sp in specs:
            stem = filenames.track_stem(sp["title"])
            if stem not in taken_stems:
                taken_stems.add(stem)
                taken_titles.add(sp["title"])
                continue
            new = await self.fresh_title(comp, sp, taken_stems, taken_titles) if comp else None
            if new:
                log.info("retitled duplicate '%s' -> '%s' (Maestro)", sp["title"], new)
                sp["title"] = new
                taken_stems.add(filenames.track_stem(new))
                taken_titles.add(new)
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
                if filenames.track_stem(t) not in taken_stems:
                    log.info("retitled duplicate '%s' -> '%s'", sp["title"], t)
                    sp["title"] = t
                    break
            if filenames.track_stem(sp["title"]) in taken_stems:
                reprise = maestro.clean_title(sp["title"] + " (Reprise)")
                if filenames.track_stem(reprise) not in taken_stems:
                    sp["title"] = reprise
                else:
                    sp["title"], _ = filenames.disambiguate_title(sp["title"], taken_stems)
            taken_stems.add(filenames.track_stem(sp["title"]))
            taken_titles.add(sp["title"])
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
            seed = tuning.pick_seed()
            job.update(title=spec["title"], stage="generating", started=time.time(),
                       genre=spec.get("genre") or "", mood=spec.get("mood") or "",
                       prompt=spec.get("caption") or "", lyrics=spec.get("lyrics") or "",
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
        try:
            r = await self.post(w, "/art", json=self.art_body(prompt), timeout=900)
            if r.status_code == 404:   # it stopped providing render_art; the next health poll re-learns its set
                w.caps.discard("render_art")
                return None
            r.raise_for_status()
            res = r.json()
            got = await self.get(w, res["file"], timeout=60)
            got.raise_for_status()
            png = await asyncio.to_thread(art.normalize, got.content)
            await self.drop(w, res["file"])
            return {**res, "png": png, "node": w.name}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("cover from %s unusable, using the gradient: %s", w.name, e)
            w.cool("render_art", 60)
            return None
        finally:
            lease.release()

    async def align(self, spec: dict, raw: bytes, user: str, with_worker: bool = False):
        """Synced LRC from an align_lyrics worker (POST /align with the FLAC). Never fails the song."""
        text, who = None, None
        w = None
        if tuning.get("align") and not spec.get("instrumental") and (spec.get("lyrics") or "").strip():
            w = self.registry.route("align_lyrics")
        if w:
            lease = Lease(w, "align_lyrics", "aligning")
            try:
                r = await self.post(w, "/align", timeout=900, json={
                    "lyrics": spec["lyrics"], "title": spec.get("title") or "", "artist": user, "format": "flac",
                    "audio_b64": base64.b64encode(raw).decode()})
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
        tid = uuid.uuid4().hex[:12]
        plan = res.get("plan") or {}
        prompt = {
            "title": spec["title"], "genre": spec["genre"], "mood": spec["mood"],
            "caption": spec["caption"], "lyrics": spec["lyrics"], "instrumental": spec["instrumental"],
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
            "instrumental": spec["instrumental"], "prompt": "",
            "node": node.name, "composer": spec["composer"], "seconds": res.get("seconds"),
            "engine": res.get("engine") or "ACE Music V1 Flash",
            "gen_seconds": res.get("gen_seconds"), "bpm": plan.get("bpm"), "keyscale": plan.get("keyscale"),
            "seed": res.get("seed"), "hue": spec["hue"], "created": time.time(),
            "cover_prompt": (cover or {}).get("prompt") or "", "cover_engine": engine if cover else "",
        }
        if pipeline is not None:   # which worker did which stage, and the wall clock from render dispatch to tagging
            pipeline["wall_seconds"] = round(time.time() - t0, 1) if t0 else None
            prompt["pipeline"] = pipeline
        t["prompt"] = json.dumps(prompt, ensure_ascii=False, indent=1)
        await asyncio.to_thread(audio.finish, raw, t, (cover or {}).get("png"), lrc_text)
        db.ex("""INSERT INTO tracks(id,user,title,filename,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
                 seconds,gen_seconds,bpm,keyscale,seed,hue,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              tid, st.user, title, filename, t["genre"], t["mood"], t["caption"], t["lyrics"], int(t["instrumental"]),
              t["prompt"], node.name, t["composer"], t["seconds"], t["gen_seconds"], t["bpm"], t["keyscale"],
              t["seed"], t["hue"], t["created"])
        node.last_job = {"title": title, "seconds": t["seconds"], "gen_seconds": t["gen_seconds"], "at": time.time()}
        if spec["epoch"] == st.epoch:
            st.upcoming.append(tid)
        log.info("track %s '%s' for %s on %s (%.0fs audio, %.0fs gen%s%s%s)", tid, title, st.user, node.name,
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
        if self.user_local_only(user):
            raise StudioBusy()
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
                spec["composer"] = f"Maestro (OpenBot on {node.name})"
            rec["title"] = spec.get("title") or ""
            seed = tuning.pick_seed()
            tid = await self.render_song(st, lease, spec, seed)
            if tid is None:
                rec["status"], rec["error"] = "error", "That studio is busy. Nothing was saved."
                return
            rec["track_id"] = tid
            rec["status"] = "done"
        except Exception as e:
            log.exception("bench render on %s", node.name)
            rec["status"], rec["error"] = "error", str(e)[:200]
            node.fails += 1
        finally:
            lease.release()
            self.kick()

    # ---------- opt-in WebGPU browser workers (pull-based render_audio) ----------
    def register_browser_worker(self, user: str, worker_id: str, label: str = "", gpu: str = "",
                                phase: str = "idle", ready: bool = False, progress: float | None = None,
                                capabilities: list[str] | None = None,
                                local_only: bool | None = None) -> BrowserWorker:
        self.prune_browser_workers()
        wid = clean_worker_id(worker_id)
        existing = self.browser_workers.get(wid)
        if existing and existing.user != user:
            raise PermissionError("Browser worker belongs to another user")
        now = time.time()
        lbl = (" ".join((label or "").split())[:40]) or "Browser (WebGPU)"
        gpu_txt = (" ".join((gpu or "").split())[:80]) or "WebGPU"
        allowed = {"compose", "render_audio", "render_art", "align_lyrics"}
        caps = sorted(({c for c in (capabilities or []) if c in allowed} | {"render_audio"}))
        if existing:
            existing.label_text = lbl
            existing.gpu = gpu_txt
            existing.phase = clean_phase(phase, existing.phase)
            existing.ready = bool(ready)
            existing.progress = progress
            existing.capabilities = caps
            existing.last_seen = now
            if local_only is not None:
                existing.local_only = bool(local_only)
            bw = existing
        else:
            bw = BrowserWorker(
                id=wid, user=user, label_text=lbl, gpu=gpu_txt,
                phase=clean_phase(phase, "idle"), ready=bool(ready), progress=progress,
                last_seen=now, capabilities=caps, local_only=bool(local_only),
            )
            self.browser_workers[wid] = bw
            log.info("browser worker %s registered for %s (%s) [%s]", bw.name, user, gpu_txt, ",".join(caps))
        st = self.stations.get(user)
        if st and st.error == self.OFFLINE:
            st.error = ""
        return bw

    def heartbeat_browser_worker(self, user: str, worker_id: str, phase: str | None = None,
                                 ready: bool | None = None, progress: float | None = None,
                                 gpu: str | None = None, local_only: bool | None = None) -> BrowserWorker:
        self.prune_browser_workers()
        wid = clean_worker_id(worker_id)
        bw = self.browser_workers.get(wid)
        if not bw:
            raise KeyError("Browser worker not registered")
        if bw.user != user:
            raise PermissionError("Browser worker belongs to another user")
        bw.last_seen = time.time()
        if phase is not None:
            bw.phase = clean_phase(phase, bw.phase)
        if ready is not None:
            bw.ready = bool(ready)
        if progress is not None:
            bw.progress = progress
        if gpu:
            bw.gpu = " ".join(gpu.split())[:80]
        if local_only is not None:
            bw.local_only = bool(local_only)
        return bw

    def unregister_browser_worker(self, user: str, worker_id: str) -> bool:
        wid = clean_worker_id(worker_id)
        bw = self.browser_workers.get(wid)
        if not bw:
            return False
        if bw.user != user:
            raise PermissionError("Browser worker belongs to another user")
        self._release_browser_jobs(wid)
        self.browser_workers.pop(wid, None)
        log.info("browser worker %s unregistered for %s", bw.name, user)
        self.kick()
        return True

    async def claim_browser_job(self, user: str, worker_id: str,
                                supports_compose: bool = False, supports_art: bool = False,
                                supports_align: bool = False, local_only: bool | None = None) -> dict | None:
        self.prune_browser_workers()
        wid = clean_worker_id(worker_id)
        bw = self.browser_workers.get(wid)
        if not bw:
            raise KeyError("Browser worker not registered")
        if bw.user != user:
            raise PermissionError("Browser worker belongs to another user")
        bw.last_seen = time.time()
        bw.ready = True
        if local_only is not None:
            bw.local_only = bool(local_only)
        local = bool(bw.local_only)
        if bw.current_job and bw.current_job in self.browser_jobs:
            return self.browser_jobs[bw.current_job].payload()
        bw.current_job = None
        st = self.station(user)
        if not st.active() or st.ahead() >= tuning.get("buffer") + 1 or time.time() <= st.backoff_until:
            return None
        # Let a free primary studio worker take the song if one is online and idle (never in 100% Local).
        if not local and self.pick_node() is not None:
            return None
        job_id = uuid.uuid4().hex[:12]
        s = db.user_settings(st.user)
        inflight = {
            "epoch": st.epoch, "node": bw.name, "title": "", "started": time.time(),
            "stage": "composing", "browser_job_id": job_id,
            "wishes": {
                "genres": list(s.get("genres") or []), "mood": s.get("mood") or "",
                "vocals": bool(s.get("vocals", True)), "energy": s.get("energy") or "",
                "scene": s.get("scene") or "", "era": s.get("era") or "",
                "instruments": list(s.get("instruments") or []),
            },
            "vocals": bool(s.get("vocals", True)),
        }
        st.inflight.append(inflight)
        bw.phase = "composing"
        bw.current_job = job_id
        try:
            has_queued = bool(st.prompts and st.prompts[0]["epoch"] == st.epoch)
            # Stage 1 (browser Maestro): when server Maestro is offline and no spec is queued yet.
            if supports_compose and not has_queued and (local or self.composer_node() is None):
                msgs = maestro.browser_messages(st.user, s)
                bjob = BrowserJob(
                    id=job_id, worker_id=wid, user=user, epoch=st.epoch, started=time.time(),
                    inflight=inflight, kind="compose", compose_messages=msgs,
                    temperature=float(tuning.get("compose_temperature")),
                    max_new_tokens=int(tuning.get("tokens_per_song")),
                )
                self.browser_jobs[job_id] = bjob
                return bjob.payload()

            if local and not has_queued:
                # 100% Local with Stage 1 off: a local stand-in plan, never the cluster composer.
                spec = (await self.dedupe_titles(st.user, maestro.fallback(s, 1), None))[0]
                spec["epoch"] = st.epoch
                spec["composer"] = "fallback"
            else:
                spec = await self.spec_for(st)
            if wid not in self.browser_workers:
                if inflight in st.inflight:
                    st.inflight.remove(inflight)
                if spec.get("epoch") == st.epoch:
                    st.prompts.appendleft(spec)
                return None
            seed = tuning.pick_seed()
            song_sec = int(tuning.get("song_seconds"))
            duration = min(240, song_sec) if song_sec > 0 else 60
            need_art = bool(supports_art and tuning.get("art") and (local or self.registry.route("render_art") is None))
            need_align = bool(supports_align and tuning.get("align") and not spec.get("instrumental") and (spec.get("lyrics") or "").strip())
            art_prompt = art.prompt(spec, spec.get("art", ""))
            art_seed = tuning.pick_seed()
            inflight.update(
                title=spec["title"], stage="generating", started=time.time(),
                genre=spec.get("genre") or "", mood=spec.get("mood") or "",
                prompt=spec.get("caption") or "", lyrics=spec.get("lyrics") or "",
                vocals=not bool(spec.get("instrumental")), seed=seed,
                composer=spec.get("composer") or "", bpm=None, key="",
            )
            bw.phase = "generating"
            bw.last_seen = time.time()
            bjob = BrowserJob(
                id=job_id, worker_id=wid, user=user, epoch=st.epoch, started=time.time(),
                inflight=inflight, kind="render", spec=spec, seed=seed, duration=duration,
                need_art=need_art, art_prompt=art_prompt, art_seed=art_seed, need_align=need_align,
            )
            self.browser_jobs[job_id] = bjob
            return bjob.payload()
        except Exception:
            if inflight in st.inflight:
                st.inflight.remove(inflight)
            bw.current_job = None
            bw.phase = "idle"
            raise

    async def submit_browser_composed(self, user: str, worker_id: str, job_id: str, content: str = "",
                                      model: str = "", fallback: bool = False, supports_art: bool = True,
                                      supports_align: bool = True) -> dict:
        wid = clean_worker_id(worker_id)
        bjob = self.browser_jobs.get(job_id)
        if not bjob:
            raise KeyError("No such browser job")
        if bjob.user != user or bjob.worker_id != wid:
            raise PermissionError("Browser job belongs to another worker")
        if bjob.kind != "compose":
            return bjob.payload()
        bw = self.browser_workers.get(wid) or BrowserWorker(id=wid, user=user)
        bw.last_seen = time.time()
        local = bool(bw.local_only)
        if fallback and local:
            raise ValueError("Stage 1 failed in 100% Local mode")
        st = self.station(user)
        s = db.user_settings(user)
        if fallback:
            specs, mood = maestro.fallback(s, 1), {}
        else:
            cleaned = strip_llm_noise(content)
            if not cleaned:
                raise ValueError("Empty compose output")
            try:
                specs, mood = maestro.parse(cleaned, s)
            except Exception as e:
                raise ValueError(f"Invalid Maestro JSON: {str(e)[:160]}")
            if not specs:
                raise ValueError("Compose output contained no valid song spec")
        specs = await self.dedupe_titles(user, specs[:1], None)
        spec = specs[0]
        # Preview per-author unique title/filename immediately (finish() also enforces atomically on save).
        unique_title, _ = filenames.disambiguate_title(spec["title"], db.taken_filenames(user))
        spec["title"] = unique_title
        if mood:
            cur = db.user_settings(user)
            cur.update(mood)
            db.save_settings(user, cur)
        spec["epoch"] = bjob.epoch
        model_label = (model or "").strip() or BROWSER_TEXT_ENGINE
        spec["composer"] = "fallback" if spec.get("fallback") else f"Maestro ({model_label} on {bw.name})"
        spec["messages_user"] = maestro.taste_brief(user, s)

        seed = tuning.pick_seed()
        song_sec = int(tuning.get("song_seconds"))
        duration = min(240, song_sec) if song_sec > 0 else 60
        need_art = bool(supports_art and tuning.get("art") and (local or self.registry.route("render_art") is None))
        need_align = bool(supports_align and tuning.get("align") and not spec.get("instrumental") and (spec.get("lyrics") or "").strip())
        art_prompt = art.prompt(spec, spec.get("art", ""))
        art_seed = tuning.pick_seed()
        bjob.kind = "render"
        bjob.spec = spec
        bjob.seed = seed
        bjob.duration = duration
        bjob.need_art = need_art
        bjob.need_align = need_align
        bjob.art_prompt = art_prompt
        bjob.art_seed = art_seed
        bjob.started = time.time()
        bjob.inflight.update(
            title=spec["title"], stage="generating", started=bjob.started,
            genre=spec.get("genre") or "", mood=spec.get("mood") or "",
            prompt=spec.get("caption") or "", lyrics=spec.get("lyrics") or "",
            vocals=not bool(spec.get("instrumental")), seed=seed,
            composer=spec.get("composer") or "", bpm=None, key="",
        )
        bw.phase = "generating"
        return bjob.payload()

    async def complete_browser_job(self, user: str, worker_id: str, job_id: str, raw_audio: bytes,
                                   gen_seconds: float | None = None, model: str = "",
                                   raw_cover: bytes | None = None, art_seconds: float | None = None,
                                   art_model: str = "", raw_lrc: str = "",
                                   align_seconds: float | None = None, align_model: str = "") -> tuple[str, str]:
        wid = clean_worker_id(worker_id)
        bjob = self.browser_jobs.get(job_id)
        if not bjob:
            raise KeyError("No such browser job")
        if bjob.user != user or bjob.worker_id != wid:
            raise PermissionError("Browser job belongs to another worker")
        if bjob.kind != "render" or not bjob.spec:
            raise ValueError("Browser job has no composed song spec yet")
        if not raw_audio:
            raise ValueError("Empty audio upload")
        if len(raw_audio) > BROWSER_JOB_MAX_BYTES:
            raise ValueError("Audio upload exceeds maximum allowed size")
        self.browser_jobs.pop(job_id, None)
        bw = self.browser_workers.get(wid) or BrowserWorker(id=wid, user=user)
        bw.last_seen = time.time()
        bw.current_job = None
        bw.phase = "idle"
        local = bool(bw.local_only) or self.user_local_only(user)
        st = self.station(user)
        bjob.inflight["stage"] = "finishing"
        t0 = bjob.started
        audio_done = time.time()
        try:
            raw_flac, seconds = await asyncio.to_thread(wav_to_flac, raw_audio)
            cover = None
            if raw_cover:
                if len(raw_cover) <= BROWSER_COVER_MAX_BYTES:
                    try:
                        png = await asyncio.to_thread(art.normalize, raw_cover)
                        cover = {
                            "png": png,
                            "prompt": bjob.art_prompt,
                            "seed": bjob.art_seed,
                            "engine": (art_model or "").strip() or BROWSER_ART_ENGINE,
                            "backend": "webgpu",
                            "seconds": round(art_seconds, 1) if art_seconds is not None else None,
                            "node": bw.name,
                        }
                    except Exception as e:
                        log.warning("browser cover from %s unusable, falling back: %s", bw.name, e)
                else:
                    log.warning("browser cover from %s exceeded max size, falling back", bw.name)
            if cover is None and not local:
                art_w = self.registry.route("render_art") if tuning.get("art") else None
                cover = await self.paint(bjob.spec, art_w) if art_w else None
            lrc, aligner, align_dur = None, None, None
            # multipart/form-data normalizes text fields to CRLF; the sidecar check compares exact bytes-as-text.
            cand_lrc = (raw_lrc or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if (cand_lrc and len(cand_lrc.encode("utf-8")) <= BROWSER_LRC_MAX_BYTES
                    and not bjob.spec.get("instrumental") and audio.parse_lrc(cand_lrc)):
                lrc = cand_lrc
                aligner = bw.name
                align_dur = round(align_seconds, 1) if align_seconds is not None else None
            elif not local:
                t_align = time.time()
                lrc, aligner = await self.align(bjob.spec, raw_flac, st.user, with_worker=True)
                align_dur = round(time.time() - t_align, 1) if lrc else None
            res = {
                "seed": bjob.seed,
                "seconds": round(seconds, 2),
                "gen_seconds": round(gen_seconds, 1) if gen_seconds is not None else round(audio_done - t0, 1),
                "engine": (model or "").strip() or BROWSER_ENGINE,
                "plan": {},
            }
            pipeline = {
                "render_audio": bw.name,
                "render_art": (cover or {}).get("node"),
                "align_lyrics": aligner if lrc else None,
                "audio_seconds": round(audio_done - t0, 1),
                "art_seconds": (cover or {}).get("seconds"),
                "align_seconds": align_dur if lrc else None,
            }
            if lrc and aligner == bw.name and align_model:
                pipeline["align_engine"] = align_model.strip()[:80]
            tid = await self.finish(st, bjob.spec, res, raw_flac, bw, cover, lrc, pipeline, t0)
            bw.jobs += 1
            bw.fails = 0
            st.error = ""
            return tid, bjob.spec.get("title") or ""
        except Exception:
            if bjob.spec and bjob.spec.get("epoch") == st.epoch:
                st.prompts.appendleft(bjob.spec)
            bw.fails += 1
            raise
        finally:
            if bjob.inflight in st.inflight:
                st.inflight.remove(bjob.inflight)
            self.kick()

    def fail_browser_job(self, user: str, worker_id: str, job_id: str, error: str = "") -> bool:
        wid = clean_worker_id(worker_id)
        bjob = self.browser_jobs.get(job_id)
        if not bjob:
            raise KeyError("No such browser job")
        if bjob.user != user or bjob.worker_id != wid:
            raise PermissionError("Browser job belongs to another worker")
        self.browser_jobs.pop(job_id, None)
        st = self.station(user)
        if bjob.inflight in st.inflight:
            st.inflight.remove(bjob.inflight)
        if bjob.spec and bjob.spec.get("epoch") == st.epoch:
            st.prompts.appendleft(bjob.spec)
        bw = self.browser_workers.get(wid)
        if bw:
            bw.current_job = None
            bw.phase = "idle"
            bw.fails += 1
            bw.last_seen = time.time()
        st.backoff_until = time.time() + 5
        log.warning("browser job %s on %s failed: %s", job_id, wid[:8], (error or "")[:200])
        self.kick()
        return True

    # ---------- playback ----------
    def next_track(self, st: Station) -> tuple[dict | None, str]:
        while st.upcoming:
            tid = st.upcoming.popleft()
            t = db.track(tid)
            if t and t["rating"] >= 0:
                return t, "fresh"
        # Buffer ran dry: replay from this listener's library rather than stall.
        recent = {r["track_id"] for r in db.q(
            "SELECT track_id FROM plays WHERE user=? ORDER BY ts DESC LIMIT 12", st.user)}
        if st.current:
            recent.add(st.current)
        lib = db.q("""SELECT * FROM tracks WHERE user=? AND rating>=0 ORDER BY rating DESC, plays ASC,
                      created DESC LIMIT 40""", st.user)
        pool = [t for t in lib if t["id"] not in recent] or [t for t in lib if t["id"] != st.current]
        if pool:
            liked = [t for t in pool if t["rating"] > 0]
            return random.choice((liked if liked and random.random() < 0.6 else pool)[:12]), "replay"
        return None, "waiting"


cluster: Cluster | None = None
