"""The generation cluster: per-listener stations, a node pool, and the scheduling loop.

Maestro (maestro.py) plans the songs; this module renders them across the GPU pool.

Supremacy (OpenBot + ACE on one GPU) is the only generation node by default; yolo is the file store and keeps
serving the library while Supremacy is offline (no new songs then, replays only). Each node runs one job at a
time. Generation only happens for stations with an active listener.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import httpx

from . import art, audio, db, maestro
from .config import settings

log = logging.getLogger("radio")
logging.getLogger("httpx").setLevel(logging.WARNING)


class NodeBusy(Exception):
    """The node can't take a render right now (another GPU user); not a failure."""


class StudioBusy(Exception):
    """No node is available() for a real recording. Planning does not use this gate."""


def compose_body(messages: list, n: int) -> dict:
    """The JSON body of the production worker /compose call. One shape, shared with the bench."""
    return {
        "messages": messages,
        "temperature": 0.95,
        "max_tokens": 900 * n,
        "response_format": {"type": "json_object"},
    }


@dataclass
class Node:
    name: str
    url: str
    busy: bool = False
    phase: str = "idle"          # what we asked it to do: idle | composing | generating
    health: dict = field(default_factory=dict)
    healthy: bool = False
    cooldown_until: float = 0.0
    jobs: int = 0
    fails: int = 0
    last_job: dict = field(default_factory=dict)

    def available(self) -> bool:
        if self.busy or not self.healthy or time.time() < self.cooldown_until:
            return False
        if self.health.get("contended"):       # a game / transcode has the card
            return False
        llm = self.health.get("llm") or {}
        return not llm.get("external_client")  # someone else is using OpenBot right now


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
        return self.playing and time.time() - self.last_seen < settings.idle_seconds

    def ahead(self) -> int:
        return len(self.upcoming) + sum(1 for j in self.inflight if j["epoch"] == self.epoch)


class Cluster:
    def __init__(self):
        self.nodes = [Node(n, u) for n, u in settings.nodes]
        self.stations: dict[str, Station] = {}
        self.client = httpx.AsyncClient(headers={"Authorization": f"Bearer {settings.worker_token}"},
                                        timeout=httpx.Timeout(10, read=2400))
        self.node_free = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()
        self.watching: set[str] = set()   # worker job ids a produce() task is waiting on
        self.plans: dict[str, tuple[float, str, list]] = {}   # bench dry-runs, so a later record uses the same specs
        self.renders: dict[str, dict] = {}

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

    def pool_online(self) -> bool:
        return any(n.healthy for n in self.nodes)

    # ---------- nodes ----------
    def composer_node(self) -> Node | None:
        return next((n for n in self.nodes if n.name == settings.composer), None)

    async def poll_health(self):
        while True:
            for n in self.nodes:
                was = n.healthy
                try:
                    r = await self.client.get(n.url + "/health", timeout=5)
                    n.health, n.healthy = r.json(), r.status_code == 200
                except Exception as e:
                    n.healthy, n.health = False, {"error": str(e)[:200]}
                if was != n.healthy:   # log transitions only, never every poll
                    log.info("node %s %s", n.name, "online" if n.healthy else "offline")
                if n.healthy:
                    await self.adopt(n)
            self.kick()
            await asyncio.sleep(10)

    async def adopt(self, node: Node):
        """Pick up songs a node finished for us while nobody was waiting (e.g. across a redeploy)."""
        try:
            r = await self.client.get(node.url + "/jobs", timeout=10)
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
                        raw = (await self.client.get(node.url + res["file"])).content
                        await self.finish(st, spec, res, raw, node, await self.fetch_cover(node, res))
                        await self.client.request("DELETE", node.url + res["file"])
                        log.info("adopted orphaned job %s from %s", rec["job"][:8], node.name)
                    finally:
                        self.watching.discard(rec["job"])
                elif rec.get("status") in ("error", "busy"):
                    await self.client.request("DELETE", node.url + f"/files/{rec['job']}.flac")
        except Exception as e:
            log.warning("adopt on %s: %s", node.name, e)

    async def wait_job(self, node: Node, job: str) -> dict:
        """Poll a worker job until it is done. The caller owns self.watching for the job (it must stay
        claimed until the file has been fetched and deleted, or adopt() would take it too)."""
        misses = 0
        while True:
            await asyncio.sleep(3)
            try:
                r = await self.client.get(node.url + f"/jobs/{job}", timeout=10)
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

    def pick_node(self) -> Node | None:
        for n in self.nodes:  # settings order = preference (Supremacy first)
            if n.available():
                return n
        return None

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
        online = self.pool_online()
        for st in self.stations.values():   # say why nothing new is coming; clear it once the pool is back
            if not online and st.active() and not st.error:
                st.error = self.OFFLINE
            elif online and st.error == self.OFFLINE:
                st.error = ""
        if not online:
            return
        want = [st for st in self.stations.values()
                if st.active() and st.ahead() < settings.buffer + 1 and time.time() > st.backoff_until]
        want.sort(key=lambda s: (s.ahead(), s.last_seen))
        for st in want:
            node = self.pick_node()
            if not node:
                return
            node.busy = True
            job = {"epoch": st.epoch, "node": node.name, "title": "", "started": time.time(), "stage": "composing"}
            st.inflight.append(job)
            t = asyncio.create_task(self.produce(st, node, job))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)

    async def ask_maestro(self, messages: list, n: int) -> str:
        """POST /compose with compose_body and return the assistant text. The bench calls this too."""
        comp = self.composer_node()
        if not (comp and comp.healthy):
            raise RuntimeError("composer offline")
        r = await self.client.post(comp.url + "/compose", json=compose_body(messages, n), timeout=600)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("compose reply had no text")
        return content

    def render_body(self, user: str, spec: dict, seed: int) -> dict:
        """The JSON body of the production /generate call."""
        body = {"caption": spec["caption"], "lyrics": spec["lyrics"],
                "seed": seed, "async": True,
                "meta": {"user": user, "spec": spec}}
        if settings.art:
            body["art"] = {"prompt": art.prompt(spec, spec.get("art", "")), "seed": random.randint(0, 2**31 - 1)}
        return body

    async def collect_render(self, st: Station, node: Node, spec: dict, job_id: str) -> str:
        """Wait out a worker job, file the song, and delete the worker's copy. Returns the track id."""
        res = await self.wait_job(node, job_id)
        raw = (await self.client.get(node.url + res["file"])).content
        tid = await self.finish(st, spec, res, raw, node, await self.fetch_cover(node, res))
        await self.client.request("DELETE", node.url + res["file"])
        return tid

    async def spec_for(self, st: Station, node: Node) -> dict:
        async with st.lock:  # one compose per station at a time; the second job takes from the batch
            return await self._spec_for(st, node)

    async def _spec_for(self, st: Station, node: Node) -> dict:
        if st.prompts and st.prompts[0]["epoch"] == st.epoch:
            return st.prompts.popleft()
        st.prompts.clear()
        s = db.user_settings(st.user)
        epoch = st.epoch
        specs = []
        comp = self.composer_node()
        if comp and comp.healthy:
            prev = comp.phase
            comp.phase = "composing"
            try:
                t0 = time.time()
                content = await self.ask_maestro(
                    maestro.messages(st.user, s, settings.compose_batch), settings.compose_batch)
                specs, mood = maestro.parse(content, s)
                specs = await self.dedupe_titles(st.user, specs, comp)
                if mood:
                    cur = db.user_settings(st.user)   # re-read: the listener may have changed something meanwhile
                    cur.update(mood)
                    db.save_settings(st.user, cur)
                log.info("Maestro composed %d songs for %s in %.0fs (mood read: %s)", len(specs), st.user,
                         time.time() - t0, mood.get("mood_read"))
            except Exception as e:
                log.warning("compose failed: %s", e)
                st.error = "Maestro couldn't be reached; playing a stand-in instrumental."
            finally:
                comp.phase = prev if comp.busy else "idle"
        if not specs:
            specs = maestro.fallback(s, 1)
        for sp in specs:
            sp["epoch"] = epoch
            sp["composer"] = "fallback" if sp.get("fallback") else f"Maestro (OpenBot on {comp.name if comp else '?'})"
            sp["messages_user"] = maestro.taste_brief(st.user, s)
        st.prompts.extend(specs[1:])
        return specs[0]

    async def fresh_title(self, comp: Node, sp: dict, taken: set[str]) -> str | None:
        try:
            r = await self.client.post(comp.url + "/compose", json={"messages": [
                {"role": "system", "content": "You are Maestro, a radio station's music director. You name songs."},
                {"role": "user", "content": "Give this song a new short, evocative Title Case title (1-4 words) that is NOT any of: "
                 + "; ".join(sorted(taken))[:3000] + "\n\nGenre: " + sp["genre"] + "\nLyrics:\n" + (sp.get("lyrics") or sp["caption"])[:1500]
                 + '\n\nReply as JSON: {"title": "..."}'}],
                "temperature": 1.0, "max_tokens": 60, "response_format": {"type": "json_object"}}, timeout=120)
            r.raise_for_status()
            t = maestro.clean_title(str(json.loads(r.json()["choices"][0]["message"]["content"]).get("title") or ""))
            return t if t and t != "Untitled" and t.lower() not in taken else None
        except Exception as e:
            log.warning("retitle failed: %s", e)
            return None

    async def dedupe_titles(self, user: str, specs: list[dict], comp: Node | None = None) -> list[dict]:
        """Qwen sometimes reuses a title despite being told not to: ask Maestro again, else use the chorus hook."""
        taken = {r["title"].lower() for r in db.q("SELECT title FROM tracks WHERE user=?", user)}
        taken |= {p["title"].lower() for p in self.station(user).prompts}
        for sp in specs:
            if sp["title"].lower() not in taken:
                taken.add(sp["title"].lower())
                continue
            new = await self.fresh_title(comp, sp, taken) if comp else None
            if new:
                log.info("retitled duplicate '%s' -> '%s' (Maestro)", sp["title"], new)
                sp["title"] = new
                taken.add(new.lower())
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
                if t.lower() not in taken:
                    log.info("retitled duplicate '%s' -> '%s'", sp["title"], t)
                    sp["title"] = t
                    break
            if sp["title"].lower() in taken:
                sp["title"] = maestro.clean_title(sp["title"] + " (Reprise)")
            taken.add(sp["title"].lower())
        return specs

    async def produce(self, st: Station, node: Node, job: dict):
        try:
            node.phase = "composing" if node.name == settings.composer else "waiting"
            s = db.user_settings(st.user)
            job["wishes"] = {
                "genres": list(s.get("genres") or []), "mood": s.get("mood") or "",
                "vocals": bool(s.get("vocals", True)), "energy": s.get("energy") or "",
                "scene": s.get("scene") or "", "era": s.get("era") or "",
                "instruments": list(s.get("instruments") or []),
            }
            job["vocals"] = bool(s.get("vocals", True))
            spec = await self.spec_for(st, node)
            seed = random.randint(0, 2**31 - 1)
            job.update(title=spec["title"], stage="generating", started=time.time(),
                       genre=spec.get("genre") or "", mood=spec.get("mood") or "",
                       prompt=spec.get("caption") or "", lyrics=spec.get("lyrics") or "",
                       vocals=not bool(spec.get("instrumental")), seed=seed,
                       composer=spec.get("composer") or "", bpm=None, key="")
            node.phase = "generating"
            r = await self.client.post(node.url + "/generate", json=self.render_body(st.user, spec, seed), timeout=30)
            if r.status_code == 409:
                node.cooldown_until = time.time() + 90
                st.prompts.appendleft(spec)
                log.info("%s busy (%s); will use another node", node.name, r.text[:120])
                return
            r.raise_for_status()
            job_id = r.json()["job"]
            self.watching.add(job_id)
            try:
                await self.collect_render(st, node, spec, job_id)
            finally:
                self.watching.discard(job_id)
            node.jobs += 1
            node.fails = 0
            st.error = ""
        except NodeBusy as e:
            node.cooldown_until = time.time() + 120
            st.prompts.appendleft(spec)
            log.info("%s busy (%s); rerouting", node.name, e)
        except Exception as e:
            log.exception("job on %s failed", node.name)
            st.error = f"{node.name}: {str(e)[:200]}"
            node.fails += 1
            node.cooldown_until = time.time() + min(900, 60 * 2 ** (node.fails - 1))
            st.prompts.appendleft(spec) if "spec" in locals() else None
            st.backoff_until = time.time() + 5
        finally:
            node.busy = False
            node.phase = "idle"
            if job in st.inflight:
                st.inflight.remove(job)
            self.kick()

    async def fetch_lrc(self, node: Node, spec: dict, res: dict) -> str | None:
        """The worker's line-level LRC, if this vocal render has one. Never fails the song."""
        if spec.get("instrumental"):
            return None
        blob = res.get("lrc")
        if not blob:
            return None
        text = blob.get("text") if isinstance(blob, dict) else None
        path = blob.get("file") if isinstance(blob, dict) else None
        if not (text and str(text).strip()) and path:
            try:
                r = await self.client.get(node.url + path, timeout=30)
                r.raise_for_status()
                text = r.text
            except Exception as e:
                log.warning("lrc from %s unusable, leaving the song unsynced: %s", node.name, e)
                return None
        if path:
            try:
                await self.client.request("DELETE", node.url + path)
            except Exception:
                pass
        text = text if isinstance(text, str) and text.strip() else None
        return text

    async def fetch_cover(self, node: Node, res: dict) -> dict | None:
        """The worker's AI cover for a finished render, if it made one. Never fails the song."""
        c = res.get("cover")
        if not c or not c.get("file"):
            return None
        try:
            r = await self.client.get(node.url + c["file"], timeout=30)
            r.raise_for_status()
            png = await asyncio.to_thread(art.normalize, r.content)
            await self.client.request("DELETE", node.url + c["file"])
            return {**c, "png": png}
        except Exception as e:
            log.warning("cover from %s unusable, using the gradient: %s", node.name, e)
            return None

    async def finish(self, st: Station, spec: dict, res: dict, raw: bytes, node: Node, cover: dict | None = None):
        tid = uuid.uuid4().hex[:12]
        plan = res.get("plan") or {}
        prompt = {
            "title": spec["title"], "genre": spec["genre"], "mood": spec["mood"],
            "caption": spec["caption"], "lyrics": spec["lyrics"], "instrumental": spec["instrumental"],
            "composer": spec["composer"], "listener_brief": spec.get("messages_user", ""),
            "ace": {"engine": "ACE Music V1 Flash", "node": node.name, "seed": res.get("seed"),
                    "plan": plan, "ace_title": res.get("title"), "gen_seconds": res.get("gen_seconds")},
        }
        if cover:
            prompt["art"] = {"engine": art.ENGINE, "idea": spec.get("art", ""), "prompt": cover.get("prompt"),
                             "seed": cover.get("seed"), "backend": cover.get("backend"), "seconds": cover.get("seconds")}
        title = spec["title"] or maestro.clean_title(res.get("title") or "")
        t = {
            "id": tid, "user": st.user, "artist": st.user, "title": title, "genre": spec["genre"],
            "mood": spec["mood"], "caption": spec["caption"], "lyrics": spec["lyrics"],
            "instrumental": spec["instrumental"], "prompt": json.dumps(prompt, ensure_ascii=False, indent=1),
            "node": node.name, "composer": spec["composer"], "seconds": res.get("seconds"),
            "gen_seconds": res.get("gen_seconds"), "bpm": plan.get("bpm"), "keyscale": plan.get("keyscale"),
            "seed": res.get("seed"), "hue": spec["hue"], "created": time.time(),
            "cover_prompt": (cover or {}).get("prompt") or "", "cover_engine": art.ENGINE if cover else "",
        }
        lrc_text = await self.fetch_lrc(node, spec, res)
        await asyncio.to_thread(audio.finish, raw, t, (cover or {}).get("png"), lrc_text)
        db.ex("""INSERT INTO tracks(id,user,title,genre,mood,caption,lyrics,instrumental,prompt,node,composer,
                 seconds,gen_seconds,bpm,keyscale,seed,hue,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              tid, st.user, title, t["genre"], t["mood"], t["caption"], t["lyrics"], int(t["instrumental"]),
              t["prompt"], node.name, t["composer"], t["seconds"], t["gen_seconds"], t["bpm"], t["keyscale"],
              t["seed"], t["hue"], t["created"])
        node.last_job = {"title": title, "seconds": t["seconds"], "gen_seconds": t["gen_seconds"], "at": time.time()}
        if spec["epoch"] == st.epoch:
            st.upcoming.append(tid)
        log.info("track %s '%s' for %s on %s (%.0fs audio, %.0fs gen%s)", tid, title, st.user, node.name,
                 t["seconds"] or 0, t["gen_seconds"] or 0, ", synced" if lrc_text else "")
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
        """Take a free node the way the scheduler does (available()) and record one already-planned song.
        The song is filed in that listener's library and does not cut into the one that is playing."""
        node = self.pick_node()
        if not node:
            raise StudioBusy()
        node.busy = True
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        self.renders = {k: v for k, v in self.renders.items()
                        if v.get("status") == "recording" or now - v.get("started", now) < 3600}
        self.renders[rid] = {"status": "recording", "user": user, "title": spec.get("title") or "",
                             "started": now, "track_id": None, "error": "", "node": node.name}
        task = asyncio.create_task(self._bench_render(rid, user, spec, node))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return rid

    async def _bench_render(self, rid: str, user: str, spec: dict, node: Node):
        rec = self.renders[rid]
        try:
            st = self.station(user)
            comp = self.composer_node()
            spec = (await self.dedupe_titles(user, [spec], comp if comp and comp.healthy else None))[0]
            spec["epoch"] = -1   # finish() files it and leaves the live queue alone
            if not spec.get("composer"):
                spec["composer"] = f"Maestro (OpenBot on {node.name})"
            rec["title"] = spec.get("title") or ""
            node.phase = "generating"
            seed = random.randint(0, 2**31 - 1)
            r = await self.client.post(node.url + "/generate", json=self.render_body(user, spec, seed), timeout=30)
            if r.status_code == 409:
                node.cooldown_until = time.time() + 90
                rec["status"], rec["error"] = "error", "That studio is busy. Nothing was saved."
                return
            r.raise_for_status()
            job_id = r.json()["job"]
            self.watching.add(job_id)
            try:
                rec["track_id"] = await self.collect_render(st, node, spec, job_id)
            finally:
                self.watching.discard(job_id)
            rec["status"] = "done"
            node.jobs += 1
            node.fails = 0
        except Exception as e:
            log.exception("bench render on %s", node.name)
            rec["status"], rec["error"] = "error", str(e)[:200]
            node.fails += 1
        finally:
            node.busy = False
            node.phase = "idle"
            self.kick()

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
