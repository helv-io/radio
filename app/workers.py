"""The worker registry: which workers exist, what each one can do, and who gets a job.

Every generation stage is a capability. Workers advertise theirs on GET /capabilities and /health (radio-worker
protocol v1); the registry learns them on every health poll, so placement is configuration on the workers and the
orchestrator never ties a stage to a host. Older workers (v1.6, no capability list) are read from their health shape.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

NODES_DISPLAY = "reported-node-names"   # deploy marker: node names shown are the ones workers report

CAPABILITIES = ("compose", "render_audio", "render_art", "align_lyrics", "embed")
# Capabilities that need the worker's GPU to itself (LLM <-> ACE hand-off): a game or someone else's LLM request
# makes the worker unavailable for these, but not for art, lyrics or embeddings.
GPU_SWAP = ("compose", "render_audio")


def parse_workers(raw: str) -> list[tuple[str, str]]:
    """'name=url,name=url' -> [(name, url)], in order of preference."""
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, url = part.partition("=")
        if name.strip() and url.strip():
            out.append((name.strip(), url.strip().rstrip("/")))
    return out


def parse_affinity(raw: str) -> dict[str, list[str]]:
    """'compose=gpu,render_art=cpu|gpu' -> {cap: [preferred worker names, best first]}."""
    out: dict[str, list[str]] = {}
    for part in (raw or "").split(","):
        cap, _, names = part.strip().partition("=")
        cap = cap.strip().lower()
        if cap in CAPABILITIES:
            out[cap] = [n.strip() for n in names.split("|") if n.strip()]
    return out


def token_for(name: str, default: str, env=os.environ) -> str:
    """RADIO_WORKER_TOKEN_<NAME> (non-alphanumerics as _) overrides the shared RADIO_WORKER_TOKEN for one worker."""
    key = "RADIO_WORKER_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
    return env.get(key) or default


def parse_active_lora(raw) -> dict | None:
    """Worker /health active_lora: {id, user} or a bare id string. Never a filesystem path."""
    if not raw:
        return None
    if isinstance(raw, str):
        lid = raw.strip()
        return {"id": lid, "user": ""} if lid else None
    if isinstance(raw, dict):
        lid = str(raw.get("id") or raw.get("lora_id") or "").strip()
        user = str(raw.get("user") or "").strip()
        return {"id": lid, "user": user} if lid else None
    return None


def caps_from_health(health: dict) -> set[str]:
    """The capability set a worker advertises; for a pre-capability worker, what its v1.6 health implies
    (it has no /align: its LRC rides along in the render result, see Worker.legacy)."""
    caps = health.get("capabilities")
    if isinstance(caps, list):
        return {c for c in caps if c in CAPABILITIES}
    legacy = {"render_audio"}
    if health.get("shared_gpu"):
        legacy.add("compose")
    if health.get("art"):
        legacy.add("render_art")
    return legacy


@dataclass
class Worker:
    name: str
    url: str
    token: str = ""
    caps: set = field(default_factory=set)
    health: dict = field(default_factory=dict)
    healthy: bool = False
    phase: str = "idle"                                  # what we last asked it to do
    inflight: dict = field(default_factory=dict)         # capability -> jobs we have running on it
    cooldown: dict = field(default_factory=dict)         # capability -> epoch seconds until it may be asked again
    jobs: int = 0
    fails: int = 0
    last_job: dict = field(default_factory=dict)
    reported: str = ""                                   # the node name the worker last reported (its RADIO_NODE)
    active_lora: dict | None = None                      # {id, user} the worker currently has loaded, or None

    @property
    def label(self) -> str:
        """What people see: the name the worker reports from its own host config, else the configured name."""
        return self.reported or self.name

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    @property
    def busy(self) -> bool:
        return any(self.inflight.values())

    @property
    def legacy(self) -> bool:
        """A v1.6 worker: bundles the cover and the LRC into its render result."""
        return not isinstance(self.health.get("capabilities"), list)

    def advertises(self, cap: str) -> bool:
        return self.healthy and cap in self.caps

    def lent(self) -> bool:
        """Its GPU is lent to someone else (a game, another LLM client)."""
        return bool(self.health.get("contended") or (self.health.get("llm") or {}).get("external_client"))

    def training(self) -> bool:
        """The worker is training a LoRA and cannot take compose or render work."""
        phase = str(self.health.get("phase") or self.phase or "").lower()
        return phase == "training"

    def available(self, cap: str = "render_audio") -> bool:
        """Free to take a new job of this capability right now."""
        if not self.advertises(cap) or self.inflight.get(cap, 0) or time.time() < self.cooldown.get(cap, 0):
            return False
        if cap in GPU_SWAP and (self.lent() or self.training()):
            return False
        return True

    def begin(self, cap: str, phase: str = ""):
        self.inflight[cap] = self.inflight.get(cap, 0) + 1
        self.phase = phase or cap

    def end(self, cap: str):
        self.inflight[cap] = max(0, self.inflight.get(cap, 0) - 1)
        if not self.busy:
            self.phase = "idle"

    def cool(self, cap: str, seconds: float):
        self.cooldown[cap] = time.time() + seconds

    def learn(self, health: dict | None, ok: bool):
        if ok and isinstance(health, dict):
            self.health, self.healthy = health, True
            self.caps = caps_from_health(health)
            node = health.get("node")
            if isinstance(node, str) and node.strip():
                self.reported = node.strip()
            self.active_lora = parse_active_lora(health.get("active_lora"))
            reported_phase = health.get("phase")
            if isinstance(reported_phase, str) and reported_phase.strip() and not self.busy:
                self.phase = reported_phase.strip()
        else:
            self.healthy = False
            self.health = health if isinstance(health, dict) else {}
            self.active_lora = None

    def public(self) -> dict:
        phase = "training" if self.training() else (self.phase if self.busy else (self.health.get("phase") or "idle"))
        return {"name": self.label, "online": self.healthy, "capabilities": sorted(self.caps) if self.healthy else [],
                "phase": phase, "gpu": (self.health.get("gpu") or {}).get("name"),
                "host": self.health.get("host") or "", "jobs": self.jobs, "lent": self.lent(),
                "active_lora": self.active_lora}


class Registry:
    """Routing: per capability, the configured order of workers, re-ranked by affinity and availability."""

    def __init__(self, conf: list[tuple[str, str]], default_token: str = "",
                 affinity: dict[str, list[str]] | None = None, env=os.environ):
        self.workers = [Worker(n, u, token_for(n, default_token, env)) for n, u in conf]
        self.affinity = affinity or {}

    def _rank(self, cap: str, w: Worker) -> tuple:
        """Affinity hint first, then protocol workers before pre-capability ones (so a v1.6 node that still bundles
        art does not shadow a dedicated render_art worker during a rollout), then RADIO_WORKERS order."""
        prefs = self.affinity.get(cap) or []
        return (prefs.index(w.name) if w.name in prefs else len(prefs), w.legacy, self.workers.index(w))

    def advertising(self, cap: str) -> list[Worker]:
        """Healthy workers that provide the capability, preferred first."""
        return sorted((w for w in self.workers if w.advertises(cap)), key=lambda w: self._rank(cap, w))

    def pick(self, cap: str) -> Worker | None:
        """A worker free to start a job of this capability now (one at a time per worker and capability), or None."""
        return next((w for w in self.advertising(cap) if w.available(cap)), None)

    def route(self, cap: str) -> Worker | None:
        """Where a request should go even if every provider is busy (the worker queues it): a free one first,
        else the least loaded provider that is not cooling down, else None (capability offline)."""
        cands = [w for w in self.advertising(cap) if time.time() >= w.cooldown.get(cap, 0)]
        if not cands:
            return None
        free = [w for w in cands if w.available(cap)]
        if free:
            return free[0]
        return min(cands, key=lambda w: (w.inflight.get(cap, 0), self._rank(cap, w)))

    def online(self, cap: str) -> bool:
        return any(w.advertises(cap) for w in self.workers)

    def by_name(self, name: str) -> Worker | None:
        return next((w for w in self.workers if w.name == name), None)

    def label(self, name: str) -> str:
        """Display name for a configured worker name (unchanged when unknown or not yet reported)."""
        w = self.by_name(name) if name else None
        return w.label if w else name

    def relabel(self, text: str) -> str:
        """Display text with configured worker names swapped for the names the workers report
        (composer credits such as 'Maestro <Worker>')."""
        if not text:
            return text
        for w in self.workers:
            if w.label != w.name:   # case-insensitive: credits capitalize the worker name ('Maestro Gpu')
                text = re.sub(r"(?<![\w-])" + re.escape(w.name) + r"(?![\w-])", lambda _m, l=w.label: l, text, flags=re.I)
        return text

    def summary(self) -> dict[str, list[str]]:
        """capability -> healthy providers, preferred first (for /healthz and the bench)."""
        return {c: [w.name for w in self.advertising(c)] for c in CAPABILITIES}


def discover_sync(conf: list[tuple[str, str]], cap: str, default_token: str = "",
                  affinity: dict[str, list[str]] | None = None, prefer: str = "", timeout: float = 5.0) -> Worker | None:
    """One-shot routing for CLI tools (backfill): probe each configured worker, return the best one with the capability."""
    import httpx
    aff = dict(affinity or {})
    if prefer:
        aff[cap] = [prefer]
    reg = Registry(conf, default_token, aff)
    for w in reg.workers:
        try:
            r = httpx.get(w.url + "/health", timeout=timeout)
            w.learn(r.json(), r.status_code == 200)
        except Exception as e:
            w.learn({"error": str(e)[:200]}, False)
    return reg.route(cap)


def composer_credit(name: str) -> str:
    """Composer credit in the 'Maestro <Worker>' form, the worker name capitalized like a last name."""
    name = (name or "?").strip() or "?"
    return "Maestro " + name[:1].upper() + name[1:]


def credit_display(text: str) -> str:
    """A stored composer credit as shown: older forms ('Maestro on <worker>', 'Maestro (ACE on <worker>)',
    'Maestro (<worker>)') become 'Maestro <Worker>', and the worker name always starts with a capital."""
    if not text:
        return text
    m = re.fullmatch(r"Maestro(?: \(ACE)? on ([^()]+?)\)?", text.strip()) or re.fullmatch(r"Maestro \(([^()]+)\)", text.strip()) \
        or re.fullmatch(r"Maestro ([^()]+)", text.strip())
    return composer_credit(m.group(1)) if m else text
