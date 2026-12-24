"""LoRA Studio: chunked upload to a GPU worker, training poll, and per-user quotas.

The app names a LoRA only by (user, lora_id). Worker filesystem paths never leave the worker.
Uploads stay under Cloudflare's 100 MB request cap by sending 8 MB chunks.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Any

from fastapi import HTTPException, Request

from . import db
from .config import settings

log = logging.getLogger("radio.lora")

CHUNK_SIZE = 8 * 1024 * 1024          # 8 MB: well under Cloudflare's 100 MB per request
MAX_UPLOAD = 640 * 1024 * 1024        # generous enough for a ~500 MB lossless CD rip
ARCHIVE_OK = re.compile(r"\.(zip|tar|tgz|tar\.gz)$", re.I)
UPLOAD_TTL = 6 * 3600

# In-flight chunked uploads, keyed by the worker upload_id. Bound to the listener who started them.
_uploads: dict[str, dict[str, Any]] = {}


def sweep_uploads(now: float | None = None) -> None:
    now = time.time() if now is None else now
    dead = [k for k, v in _uploads.items() if now - v.get("created", 0) > UPLOAD_TTL]
    for k in dead:
        _uploads.pop(k, None)


def upload_session(upload_id: str, user: str) -> dict[str, Any]:
    sweep_uploads()
    rec = _uploads.get(upload_id)
    if not rec or rec.get("user") != user:
        raise HTTPException(404, "No such upload")
    return rec


def archive_name(filename: str) -> str:
    name = (filename or "").strip().replace("\\", "/").split("/")[-1]
    if not name or not ARCHIVE_OK.search(name):
        raise HTTPException(400, "That file is not an audio archive. Use a .zip, .tar, or .tgz of songs.")
    return name[:180]


def train_worker():
    """A healthy render_audio worker that can train. Prefer one that is not already training."""
    from . import scheduler
    c = scheduler.cluster
    if not c:
        return None
    cands = [w for w in c.registry.advertising("render_audio")]
    if not cands:
        return None
    idle = [w for w in cands if not w.training()]
    return (idle or cands)[0]


def studio_status() -> dict[str, Any]:
    """Queue / training snapshot for the LoRA Studio page."""
    from . import scheduler
    c = scheduler.cluster
    training = False
    phase = "idle"
    worker = None
    if c:
        for w in c.registry.workers:
            if w.healthy and w.training():
                training = True
                phase = "training"
                worker = w.label
                break
            if w.healthy and w.advertises("render_audio"):
                worker = worker or w.label
                phase = w.health.get("phase") or w.phase or phase
    pending = db.q("SELECT COUNT(*) AS n FROM loras WHERE status IN ('queued', 'running')")
    return {
        "training": training,
        "phase": phase,
        "worker": worker,
        "queued": int((pending[0]["n"] if pending else 0) or 0),
        "max_loras": db.MAX_LORAS,
        "max_upload": MAX_UPLOAD,
        "chunk_size": CHUNK_SIZE,
        "online": bool(c and c.registry.online("render_audio")),
    }


def map_job_status(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s in ("done", "ok", "success", "finished", "complete", "completed"):
        return "done"
    if s in ("error", "failed", "fail"):
        return "error"
    if s in ("running", "training", "busy"):
        return "running"
    return "queued"


async def worker_json(w, method: str, path: str, **kw):
    from . import scheduler
    c = scheduler.cluster
    if not c:
        raise HTTPException(503, "The studio is offline")
    try:
        r = await c.call(w, method, path, **kw)
    except Exception as e:
        log.warning("lora worker %s %s: %s", method, path, e)
        raise HTTPException(503, "The studio did not answer")
    return r


async def start_upload(user: str, body: dict) -> dict:
    if db.lora_count(user) >= db.MAX_LORAS:
        raise HTTPException(400, f"You can keep at most {db.MAX_LORAS} LoRAs")
    filename = archive_name(str(body.get("filename") or ""))
    try:
        size = int(body.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        raise HTTPException(400, "That archive is empty. Pack about 20 to 50 songs into a .zip or .tar.")
    if size > MAX_UPLOAD:
        raise HTTPException(400, "That archive is larger than 640 MB. Split it, or use 320 kbps MP3.")
    name = db.clip_text(body.get("name") or "", db.MAX_LORA_NAME)
    if not name:
        raise HTTPException(400, "Name the LoRA first")
    style = db.clip_text(body.get("style_hint") or body.get("style") or "", db.MAX_STYLE_HINT)
    if not style:
        raise HTTPException(400, "Add a short style description, like Warm 70s soul with live drums.")
    if not body.get("rights"):
        raise HTTPException(400, "Confirm you have the right to train on these songs.")
    target = str(body.get("target") or "lm").strip().lower()
    if target not in db.LORA_TARGETS:
        raise HTTPException(400, "Target must be lm, dit, or both")
    try:
        strength = float(body.get("strength") if body.get("strength") is not None else body.get("lm_scale") or 1.0)
    except (TypeError, ValueError):
        strength = 1.0
    strength = max(0.0, min(2.0, strength))
    lm_scale = strength if target in ("lm", "both") else 0.0
    dit_scale = strength if target in ("dit", "both") else 0.0
    if body.get("lm_scale") is not None:
        lm_scale = max(0.0, min(2.0, float(body["lm_scale"])))
    if body.get("dit_scale") is not None:
        dit_scale = max(0.0, min(2.0, float(body["dit_scale"])))
    trigger = db.clip_text(body.get("trigger") or name, db.MAX_TRIGGER)
    apply = _apply_intent(user, body)
    w = train_worker()
    if not w:
        raise HTTPException(503, "No GPU worker is online to train a LoRA")
    payload = {
        "user": user, "filename": filename, "size": size, "name": name,
        "target": target, "style_hint": style, "trigger": trigger,
        "lm_scale": lm_scale, "dit_scale": dit_scale,
    }
    r = await worker_json(w, "POST", "/lora/upload/init", json=payload, timeout=30)
    if r.status_code >= 400:
        raise HTTPException(r.status_code if r.status_code in (400, 409, 413, 429) else 502,
                            _worker_detail(r, "The worker refused the upload"))
    data = r.json() if r.content else {}
    upload_id = str(data.get("upload_id") or data.get("id") or "").strip()
    if not upload_id:
        raise HTTPException(502, "The worker did not start the upload")
    _uploads[upload_id] = {
        "user": user, "worker": w.name, "filename": filename, "size": size,
        "name": name, "target": target, "style_hint": style, "trigger": trigger,
        "lm_scale": lm_scale, "dit_scale": dit_scale, "apply": apply,
        "created": time.time(), "received": 0,
    }
    chunk = int(data.get("chunk_size") or CHUNK_SIZE)
    chunk = max(256 * 1024, min(chunk, 32 * 1024 * 1024))
    return {"upload_id": upload_id, "chunk_size": chunk, "max_upload": MAX_UPLOAD}


def _apply_intent(user: str, body: dict) -> dict:
    mode = str(body.get("apply") or body.get("apply_mode") or "all").strip().lower()
    if mode in ("new", "dedicated"):
        title = db.clip_text(body.get("station_title") or body.get("name") or "My LoRA", db.MAX_STATION_TITLE)
        return {"mode": "new", "title": title or "My LoRA"}
    if mode in ("selected", "subset", "some"):
        ids = body.get("station_ids") or []
        if not isinstance(ids, list):
            raise HTTPException(400, "Pick stations from a list")
        clean = []
        for sid in ids:
            sid = str(sid or "").strip()
            if not sid:
                continue
            if not db.sub_station(user, sid):
                raise HTTPException(404, "Station not found")
            clean.append(sid)
        return {"mode": "selected", "station_ids": clean}
    if mode in ("none", "later"):
        return {"mode": "none"}
    return {"mode": "all"}


def friendly_error(msg: str, fallback: str = "Something went wrong. Try again in a minute.") -> str:
    """Turn worker or upload errors into a short fix-it sentence. Never pass a stack trace through."""
    raw = " ".join(str(msg or "").split())
    low = raw.lower()
    if not raw or "traceback" in low or "exception" in low or "file \"" in low:
        return fallback
    if any(k in low for k in ("not an audio", "not a zip", "not a tar", "unsupported archive", "bad archive", "invalid archive")):
        return "That file is not an audio archive. Use a .zip, .tar, or .tgz of .wav, .mp3, .flac, or .ogg songs."
    if any(k in low for k in ("too few", "not enough track", "few tracks", "need more")):
        return "Too few tracks. Aim for about 20 to 50 songs."
    if any(k in low for k in ("too many track", "too many song")):
        return "Too many tracks. Aim for about 20 to 50 songs."
    if "no audio" in low or "no songs" in low:
        return "That archive has no songs the studio can read. Use .wav, .mp3, .flac, or .ogg files."
    return raw[:240]


def _worker_detail(r, fallback: str) -> str:
    try:
        data = r.json()
        msg = data.get("detail") or data.get("error") or data.get("message")
        if isinstance(msg, str) and msg.strip():
            return friendly_error(msg, fallback)
    except Exception:
        pass
    text = (r.text or "").strip()
    return friendly_error(text, fallback) if text else fallback


async def put_chunk(user: str, upload_id: str, index: int, request: Request) -> dict:
    rec = upload_session(upload_id, user)
    from . import scheduler
    c = scheduler.cluster
    w = c.registry.by_name(rec["worker"]) if c else None
    if not w:
        raise HTTPException(503, "The studio is offline")
    total = 0

    async def stream():
        nonlocal total
        async for part in request.stream():
            if not part:
                continue
            total += len(part)
            if rec["received"] + total > rec["size"] + CHUNK_SIZE:
                raise HTTPException(400, "That upload is larger than declared")
            if len(part) > 32 * 1024 * 1024:
                raise HTTPException(413, "Each chunk must stay under 32 MB")
            yield part

    r = await worker_json(w, "PUT", f"/lora/upload/{upload_id}/chunk/{int(index)}",
                          content=stream(), timeout=120)
    if r.status_code >= 400:
        raise HTTPException(r.status_code if r.status_code in (400, 404, 409, 413) else 502,
                            _worker_detail(r, "The worker refused a chunk"))
    rec["received"] = rec.get("received", 0) + total
    return {"ok": True, "index": int(index), "received": rec["received"]}


async def commit_upload(user: str, upload_id: str, body: dict | None = None) -> dict:
    rec = upload_session(upload_id, user)
    if db.lora_count(user) >= db.MAX_LORAS:
        raise HTTPException(400, f"You can keep at most {db.MAX_LORAS} LoRAs")
    if body:
        rec["apply"] = _apply_intent(user, {**rec.get("apply", {}), **body})
    from . import scheduler
    c = scheduler.cluster
    w = c.registry.by_name(rec["worker"]) if c else None
    if not w:
        raise HTTPException(503, "The studio is offline")
    payload = {
        "user": user, "filename": rec["filename"], "size": rec["size"], "name": rec["name"],
        "target": rec["target"], "style_hint": rec["style_hint"], "trigger": rec["trigger"],
        "lm_scale": rec["lm_scale"], "dit_scale": rec["dit_scale"],
    }
    r = await worker_json(w, "POST", f"/lora/upload/{upload_id}/commit", json=payload, timeout=60)
    if r.status_code >= 400:
        raise HTTPException(r.status_code if r.status_code in (400, 404, 409, 413, 429) else 502,
                            _worker_detail(r, "The worker refused to start training"))
    data = r.json() if r.content else {}
    job_id = str(data.get("job_id") or data.get("job") or "").strip()
    lora_id = str(data.get("lora_id") or data.get("id") or "").strip()
    if not job_id or not lora_id:
        raise HTTPException(502, "The worker did not start training")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", lora_id):
        lora_id = uuid.uuid4().hex[:16]
    try:
        row = db.insert_lora(
            user, lora_id, name=rec["name"], target=rec["target"],
            lm_scale=rec["lm_scale"], dit_scale=rec["dit_scale"],
            trigger=rec["trigger"], style_hint=rec["style_hint"],
            job_id=job_id, worker=w.name, apply=rec.get("apply") or {"mode": "all"},
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    _uploads.pop(upload_id, None)
    if c:
        c.kick()
    return {"ok": True, "lora": db.lora_public(row), "job_id": job_id}


async def poll_jobs(cluster) -> None:
    """Update loras.status from the worker and auto-attach when training finishes."""
    for row in db.pending_loras():
        w = cluster.registry.by_name(row.get("worker") or "") if row.get("worker") else None
        if w is None:
            w = train_worker()
        if not w or not row.get("job_id"):
            continue
        try:
            r = await cluster.get(w, f"/lora/jobs/{row['job_id']}", timeout=10)
        except Exception as e:
            log.warning("lora job poll %s: %s", row["id"], e)
            continue
        if r.status_code == 404:
            db.set_lora_status(row["user"], row["id"], "error", error="The worker lost this training job")
            continue
        if r.status_code != 200:
            continue
        try:
            data = r.json()
        except Exception:
            continue
        status = map_job_status(str(data.get("status") or ""))
        tracks = data.get("track_count")
        err = data.get("error") or data.get("detail") or ""
        if status == "done":
            db.set_lora_status(row["user"], row["id"], "done",
                               track_count=int(tracks) if tracks is not None else None)
            try:
                apply_finished(row["user"], row["id"])
            except Exception as e:
                log.warning("lora auto-attach %s: %s", row["id"], e)
        elif status == "error":
            db.set_lora_status(row["user"], row["id"], "error",
                               error=friendly_error(str(err), "Training failed. Check the archive and try again."),
                               track_count=int(tracks) if tracks is not None else None)
        elif status != row["status"]:
            db.set_lora_status(row["user"], row["id"], status,
                               track_count=int(tracks) if tracks is not None else None)


def apply_finished(user: str, lora_id: str) -> None:
    row = db.lora(user, lora_id)
    if not row or row["status"] != "done":
        return
    intent = row.get("apply") or {}
    mode = intent.get("mode") or "all"
    if mode == "none":
        return
    if mode == "new":
        title = intent.get("title") or row["name"]
        desc = row["style_hint"] or row["name"]
        st = db.create_sub_station(user, desc, title=title, private=True, lora_id=lora_id)
        hide_station_shares(user, [st["id"]])
        db.ex("UPDATE loras SET apply_json=? WHERE user=? AND id=?",
              '{"mode":"none"}', user, lora_id)
        log.info("lora %s attached to new station %s for %s", lora_id, st["id"], user)
        return
    ids = None if mode == "all" else list(intent.get("station_ids") or [])
    attached = db.attach_lora_to_user_stations(user, lora_id, ids)
    if row.get("is_personal"):
        hide_station_shares(user, attached)
    db.ex("UPDATE loras SET apply_json=? WHERE user=? AND id=?", '{"mode":"none"}', user, lora_id)


async def delete_remote(user: str, lora_id: str) -> None:
    from . import scheduler
    c = scheduler.cluster
    if not c:
        return
    row = db.lora(user, lora_id)
    names = []
    if row and row.get("worker"):
        names.append(row["worker"])
    for w in c.registry.advertising("render_audio"):
        if w.name not in names:
            names.append(w.name)
    path = f"/lora/{user}/{lora_id}"
    for name in names:
        w = c.registry.by_name(name)
        if not w:
            continue
        try:
            await c.call(w, "DELETE", path, timeout=20)
        except Exception as e:
            log.warning("lora delete on %s: %s", name, e)


def hide_station_shares(user: str, station_ids: list[str]) -> None:
    """Private stations cannot keep public song links."""
    from . import share
    for sid in station_ids:
        for t in db.q("SELECT id FROM tracks WHERE user=? AND station_id=? AND is_single=0", user, sid):
            share.drop_track(t["id"])


def render_lora(user: str, spec: dict) -> dict | None:
    """The lora object for /generate, or None for the base model."""
    row = db.station_lora(user, spec.get("station_id"))
    if not row:
        return None
    target = row.get("target") or "lm"
    return {
        "id": row["id"],
        "user": user,
        "lm_scale": float(row["lm_scale"]),
        "dit_scale": float(row["dit_scale"]),
        "use_dit": target in ("dit", "both"),
    }


def station_lora_key(user: str, station_id: str | None) -> tuple[str, str] | None:
    row = db.station_lora(user, station_id)
    if not row:
        return None
    return (user, row["id"])


def worker_lora_key(w) -> tuple[str, str] | None:
    al = getattr(w, "active_lora", None) or {}
    lid = (al.get("id") or "").strip() if isinstance(al, dict) else ""
    user = (al.get("user") or "").strip() if isinstance(al, dict) else ""
    if not lid:
        return None
    return (user, lid)
