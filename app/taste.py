"""Semantic taste hints from the embed capability (bge-small on whichever worker advertises "embed").

Additive and non-breaking: maestro.taste_weights() (like +5, dislike -5, replay +1 capped at +3, quick skip -1)
stays the source of truth (its numbers are dials on /dev). Embeddings only add one or two lines to the brief: the catalogue genres and moods that
sit semantically closest to what is landing (and to what is not), so "chillhop +10" can surface Lo-fi even though
the words differ. Vectors are cached in SQLite per (text, model), so after the first brief this is a few small
lookups, and it keeps working from the cache while the embed worker is offline. Any failure means no hint.
"""
from __future__ import annotations

import array
import logging

from . import db, maestro, tuning

log = logging.getLogger("radio.taste")

MIN_SCORE = 0.01      # centred-cosine pull below which a neighbour is noise
_model = {"name": ""}


def label_text(kind: str, name: str) -> str:
    return f"{name} mood in music" if kind == "mood" else f"{name} music"


def _pack(v: list[float]) -> bytes:
    return array.array("f", v).tobytes()


def _unpack(b: bytes) -> list[float]:
    a = array.array("f")
    a.frombytes(b)
    return list(a)


def cached(texts: list[str], model: str) -> dict[str, list[float]]:
    if not texts or not model:
        return {}
    marks = ",".join("?" * len(texts))
    rows = db.q(f"SELECT text, vec FROM embeddings WHERE model=? AND text IN ({marks})", model, *texts)
    return {r["text"]: _unpack(r["vec"]) for r in rows}


def store(model: str, texts: list[str], vecs: list[list[float]]) -> None:
    for t, v in zip(texts, vecs):
        db.ex("INSERT OR REPLACE INTO embeddings(text, model, dim, vec, created) VALUES(?,?,?,?,strftime('%s','now'))",
              t, model, len(v), _pack(v))


def current_model() -> str:
    if not _model["name"]:
        row = db.one("SELECT model FROM embeddings ORDER BY created DESC LIMIT 1")
        _model["name"] = row["model"] if row else ""
    return _model["name"]


async def vectors(cluster, texts: list[str]) -> dict[str, list[float]]:
    """text -> unit vector, from the cache and, for what is missing, one /embed call to an embed worker."""
    texts = list(dict.fromkeys(texts))
    model = current_model()
    have = cached(texts, model)
    missing = [t for t in texts if t not in have]
    if not missing:
        return have
    w = cluster.registry.route("embed")
    if not w:
        return have
    data = await cluster.embed(w, missing)
    if not data:
        return have
    if data["model"] != model:      # first use, or the worker switched models: the cache restarts on the new one
        _model["name"] = model = data["model"]
        stale = [t for t in texts if t not in missing]   # vectors from the old model do not mix with new ones
        have = cached(stale, model)
        stale = [t for t in stale if t not in have]
        if stale:
            more = await cluster.embed(w, stale)
            if more and more["model"] == model:
                store(model, stale, more["vectors"])
                have.update(zip(stale, more["vectors"]))
    store(model, missing, data["vectors"])
    have.update(zip(missing, data["vectors"]))
    return have


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def neighbours(labels: list[tuple[str, int]], cands: list[str], vec: dict[str, list[float]],
               kind: str, near_n: int, far_n: int) -> tuple[list[str], list[str]]:
    """Rank catalogue names by the signed, weight-scaled pull of the listener's labels.

    Cosines are centred per label (minus that label's mean over the candidates), because bge similarities are
    all positive and bunched; centring keeps only the relative pull. Candidates the listener already has a
    weight for are left out: this surfaces new corners, it never re-scores the old ones."""
    labs = [(n, s) for n, s in labels if label_text(kind, n) in vec]
    if not labs:
        return [], []
    taken = {n.lower() for n, _ in labs}
    pool = [c for c in cands if c.lower() not in taken and label_text(kind, c) in vec]
    if len(pool) < 2:
        return [], []
    sims = {c: [_dot(vec[label_text(kind, c)], vec[label_text(kind, n)]) for n, _ in labs] for c in pool}
    means = [sum(sims[c][i] for c in pool) / len(pool) for i in range(len(labs))]
    total = sum(abs(s) for _, s in labs) or 1
    score = {c: sum(s * (sims[c][i] - means[i]) for i, (_, s) in enumerate(labs)) / total for c in pool}
    ranked = sorted(pool, key=lambda c: (-score[c], c))
    near = [c for c in ranked if score[c] > MIN_SCORE][:near_n]
    far = [c for c in reversed(ranked) if score[c] < -MIN_SCORE][:far_n]
    return near, far


async def semantic(cluster, user: str, s: dict, *, now=None) -> dict | None:
    """{"genres", "moods", "avoid_genres", "model"} for maestro.taste_brief(semantic=...), or None."""
    landing, avoid = maestro.taste_weights(user, now=now)
    weights = landing + avoid
    if not weights:
        return None
    genres = [(n, v) for n, v in weights if not n.startswith("mood ")]
    moods = [(n[5:], v) for n, v in weights if n.startswith("mood ")]
    pinned_genres = db.norm_genres(s.get("genres") if s.get("genres") is not None else s.get("genre"))
    pinned_mood = (s.get("mood") or "").strip()
    texts = []
    if genres and not pinned_genres:
        texts += [label_text("genre", n) for n, _ in genres] + [label_text("genre", g) for g in maestro.GENRES]
    if moods and not pinned_mood:
        texts += [label_text("mood", n) for n, _ in moods] + [label_text("mood", m) for m in maestro.MOODS]
    if not texts:
        return None
    try:
        vec = await vectors(cluster, texts)
    except Exception as e:
        log.warning("embeddings unavailable: %s", e)
        return None
    near_g, far_g = (neighbours(genres, maestro.GENRES, vec, "genre", int(tuning.get("semantic_genres")), int(tuning.get("semantic_avoid")))
                     if not pinned_genres else ([], []))
    near_m, _ = neighbours(moods, maestro.MOODS, vec, "mood", int(tuning.get("semantic_moods")), 0) if not pinned_mood else ([], [])
    if not (near_g or far_g or near_m):
        return None
    return {"genres": near_g, "moods": near_m, "avoid_genres": far_g, "model": current_model()}
