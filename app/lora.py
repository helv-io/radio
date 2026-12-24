"""LoRA Studio: multi-file song upload, training poll, and per-user quotas.

The app names a LoRA only by (user, lora_id). Worker filesystem paths never leave the worker.
The browser sends songs as multipart files (or 8 MB chunks when a file is large). The radio
app re-validates every song, packs one tar, then talks to the worker with the existing
/lora/upload init, chunk, and commit contract.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, UploadFile

from . import db, lora_tracks
from .config import settings

log = logging.getLogger("radio.lora")

CHUNK_SIZE = 8 * 1024 * 1024          # 8 MB: well under Cloudflare's 100 MB per request
MAX_UPLOAD = lora_tracks.MAX_UPLOAD   # 1024 MiB worker cap
MULTIPART_MAX = 32 * 1024 * 1024      # larger songs arrive as chunks so each request stays small
UPLOAD_TTL = 6 * 3600

# In-flight song uploads, keyed by a local upload_id. Bound to the listener who started them.
_uploads: dict[str, dict[str, Any]] = {}


def sweep_uploads(now: float | None = None) -> None:
    now = time.time() if now is None else now
    dead = [k for k, v in _uploads.items() if now - v.get("created", 0) > UPLOAD_TTL]
    for k in dead:
        rec = _uploads.pop(k, None)
        if rec:
            lora_tracks.wipe_dir(rec.get("dir"))


def upload_session(upload_id: str, user: str) -> dict[str, Any]:
    sweep_uploads()
    rec = _uploads.get(upload_id)
    if not rec or rec.get("user") != user:
        raise HTTPException(404, "No such upload")
    return rec


def _session_dir(user: str, upload_id: str) -> Path:
    safe_user = re.sub(r"[^A-Za-z0-9._-]+", "_", user)[:80] or "user"
    path = Path(settings.data) / "lora-uploads" / safe_user / upload_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _public_file(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": item.get("name"),
        "size": int(item.get("size") or 0),
        "duration": item.get("duration"),
        "ok": bool(item.get("ok")),
        "error": item.get("error"),
        "index": item.get("index"),
    }


def _session_bytes(rec: dict[str, Any]) -> int:
    total = 0
    for item in rec.get("files") or []:
        total += int(item.get("size") or item.get("received") or 0)
    pending = rec.get("pending") or {}
    total += int(pending.get("received") or 0)
    return total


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
        "multipart_max": MULTIPART_MAX,
        "min_tracks": lora_tracks.MIN_TRACKS,
        "max_tracks": lora_tracks.MAX_TRACKS,
        "min_seconds": lora_tracks.MIN_SECONDS,
        "max_seconds": lora_tracks.MAX_SECONDS,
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


def _train_fields(user: str, body: dict) -> dict[str, Any]:
    if db.lora_count(user) >= db.MAX_LORAS:
        raise HTTPException(400, f"You can keep at most {db.MAX_LORAS} styles")
    name = db.clip_text(body.get("name") or "", db.MAX_LORA_NAME)
    if not name:
        raise HTTPException(400, "Give this style a short name.")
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
    return {
        "name": name, "target": target, "style_hint": style, "trigger": trigger,
        "lm_scale": lm_scale, "dit_scale": dit_scale, "apply": apply,
    }


async def start_upload(user: str, body: dict) -> dict:
    fields = _train_fields(user, body)
    w = train_worker()
    if not w:
        raise HTTPException(503, "No GPU worker is online to train a style")
    upload_id = uuid.uuid4().hex
    directory = _session_dir(user, upload_id)
    _uploads[upload_id] = {
        "user": user, "worker": w.name, "dir": directory,
        "files": [], "pending": None,
        "created": time.time(),
        **fields,
    }
    return {
        "upload_id": upload_id,
        "chunk_size": CHUNK_SIZE,
        "max_upload": MAX_UPLOAD,
        "multipart_max": MULTIPART_MAX,
        "min_tracks": lora_tracks.MIN_TRACKS,
        "max_tracks": lora_tracks.MAX_TRACKS,
        "min_seconds": lora_tracks.MIN_SECONDS,
        "max_seconds": lora_tracks.MAX_SECONDS,
    }


def _apply_intent(user: str, body: dict) -> dict:
    mode = str(body.get("apply") or body.get("apply_mode") or "none").strip().lower()
    if mode in ("new", "dedicated"):
        title = db.clip_text(body.get("station_title") or body.get("name") or "My style", db.MAX_STATION_TITLE)
        return {"mode": "new", "title": title or "My style"}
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
        return "Those files are not songs the studio can read. Use FLAC, WAV, MP3, M4A, OGG, or AAC."
    if any(k in low for k in ("too few", "not enough track", "few tracks", "need more")):
        return lora_tracks.MSG_FEW
    if any(k in low for k in ("too many track", "too many song")):
        return lora_tracks.MSG_MANY
    if "too short" in low or "at least 20" in low:
        return lora_tracks.MSG_SHORT
    if "no audio" in low or "no songs" in low:
        return "Those files are not songs the studio can read. Use FLAC, WAV, MP3, M4A, OGG, or AAC."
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


def _ensure_room(rec: dict[str, Any], extra: int) -> None:
    if extra < 0:
        raise HTTPException(400, "That song is empty.")
    if _session_bytes(rec) + extra > MAX_UPLOAD:
        raise HTTPException(400, lora_tracks.MSG_SIZE)
    if len(rec.get("files") or []) >= lora_tracks.MAX_TRACKS:
        raise HTTPException(400, lora_tracks.MSG_MANY)


async def add_tracks(user: str, upload_id: str, files: list[UploadFile]) -> dict:
    rec = upload_session(upload_id, user)
    if rec.get("pending"):
        raise HTTPException(400, "Finish the song that is still uploading, then add more.")
    if not files:
        raise HTTPException(400, lora_tracks.MSG_EMPTY)
    saved = []
    directory: Path = rec["dir"]
    for upload in files:
        if len(rec.get("files") or []) >= lora_tracks.MAX_TRACKS:
            raise HTTPException(400, lora_tracks.MSG_MANY)
        name = lora_tracks.unique_name(directory, lora_tracks.safe_track_name(upload.filename or ""))
        dest = directory / name
        size = 0
        try:
            with dest.open("wb") as out:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if _session_bytes(rec) + size > MAX_UPLOAD:
                        raise HTTPException(400, lora_tracks.MSG_SIZE)
                    out.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        if size <= 0:
            dest.unlink(missing_ok=True)
            raise HTTPException(400, "That song is empty.")
        item = {"name": name, "path": dest, "size": size, "index": len(rec["files"])}
        checked = lora_tracks.inspect_saved_track(dest, name)
        item.update(checked)
        rec["files"].append(item)
        saved.append(_public_file(item))
        if not checked["ok"]:
            raise HTTPException(400, f"{name}: {checked['error']}")
    return {"ok": True, "files": saved, "count": len(rec["files"]), "bytes": _session_bytes(rec)}


def declare_file(user: str, upload_id: str, body: dict) -> dict:
    rec = upload_session(upload_id, user)
    if rec.get("pending"):
        raise HTTPException(400, "Finish the song that is still uploading, then add more.")
    name = lora_tracks.unique_name(rec["dir"], lora_tracks.safe_track_name(str(body.get("filename") or "")))
    try:
        size = int(body.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        raise HTTPException(400, "That song is empty.")
    _ensure_room(rec, size)
    index = len(rec["files"])
    dest = rec["dir"] / name
    rec["pending"] = {
        "name": name, "path": dest, "size": size, "index": index,
        "received": 0, "next_chunk": 0,
    }
    dest.write_bytes(b"")
    return {"ok": True, "index": index, "name": name, "chunk_size": CHUNK_SIZE}


async def put_file_chunk(user: str, upload_id: str, index: int, chunk_index: int, request: Request) -> dict:
    rec = upload_session(upload_id, user)
    pending = rec.get("pending")
    if not pending or int(pending.get("index")) != int(index):
        raise HTTPException(404, "No such song upload")
    if int(chunk_index) != int(pending.get("next_chunk") or 0):
        raise HTTPException(400, "That piece of the song arrived out of order. Try the upload again.")
    dest: Path = pending["path"]
    total = 0
    with dest.open("ab") as out:
        async for part in request.stream():
            if not part:
                continue
            if len(part) > 32 * 1024 * 1024:
                raise HTTPException(413, "Each chunk must stay under 32 MB")
            total += len(part)
            if pending["received"] + total > pending["size"]:
                raise HTTPException(400, "That upload is larger than declared")
            if _session_bytes(rec) + total > MAX_UPLOAD:
                raise HTTPException(400, lora_tracks.MSG_SIZE)
            out.write(part)
    pending["received"] = pending.get("received", 0) + total
    pending["next_chunk"] = int(chunk_index) + 1
    return {"ok": True, "index": int(index), "chunk": int(chunk_index), "received": pending["received"]}


def finish_file(user: str, upload_id: str, index: int) -> dict:
    rec = upload_session(upload_id, user)
    pending = rec.get("pending")
    if not pending or int(pending.get("index")) != int(index):
        raise HTTPException(404, "No such song upload")
    if int(pending.get("received") or 0) != int(pending.get("size") or 0):
        raise HTTPException(400, "That song did not finish uploading. Try again.")
    dest: Path = pending["path"]
    item = {
        "name": pending["name"], "path": dest, "size": pending["size"], "index": pending["index"],
    }
    checked = lora_tracks.inspect_saved_track(dest, pending["name"])
    item.update(checked)
    rec["files"].append(item)
    rec["pending"] = None
    if not checked["ok"]:
        raise HTTPException(400, f"{item['name']}: {checked['error']}")
    return {"ok": True, "file": _public_file(item), "count": len(rec["files"]), "bytes": _session_bytes(rec)}


async def put_chunk(user: str, upload_id: str, index: int, request: Request) -> dict:
    """Old archive-chunk route. Song uploads now use multipart files or per-song chunks."""
    raise HTTPException(400, "Send songs as audio files, not as one archive.")


async def _forward_archive(w, user: str, rec: dict[str, Any], tar_path: Path) -> tuple[str, str]:
    size = tar_path.stat().st_size
    # Worker /lora/upload/init requires expected_size (int, >0, <= RADIO_LORA_MAX_UPLOAD_MIB).
    # Keep size as well so older workers that still read that key keep working.
    payload = {
        "user": user, "filename": "tracks.tar", "size": size, "expected_size": size,
        "name": rec["name"], "target": rec["target"], "style_hint": rec["style_hint"],
        "trigger": rec["trigger"],
    }
    # Worker clamp_scale accepts only (0, 2]. Radio stores 0 for the unused adapter
    # (dit_scale on an lm LoRA, lm_scale on a dit LoRA). Omit those so init can apply
    # the worker defaults instead of rejecting the upload.
    for key in ("lm_scale", "dit_scale"):
        try:
            scale = float(rec[key])
        except (TypeError, ValueError, KeyError):
            continue
        if 0.0 < scale <= 2.0:
            payload[key] = scale
    r = await worker_json(w, "POST", "/lora/upload/init", json=payload, timeout=30)
    if r.status_code >= 400:
        raise HTTPException(r.status_code if r.status_code in (400, 409, 413, 429) else 502,
                            _worker_detail(r, "The worker refused the upload"))
    data = r.json() if r.content else {}
    worker_upload = str(data.get("upload_id") or data.get("id") or "").strip()
    if not worker_upload:
        raise HTTPException(502, "The worker did not start the upload")
    with tar_path.open("rb") as fh:
        index = 0
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            put = await worker_json(w, "PUT", f"/lora/upload/{worker_upload}/chunk/{index}",
                                    content=chunk, timeout=120)
            if put.status_code >= 400:
                raise HTTPException(put.status_code if put.status_code in (400, 404, 409, 413) else 502,
                                    _worker_detail(put, "The worker refused a chunk"))
            index += 1
    commit = await worker_json(w, "POST", f"/lora/upload/{worker_upload}/commit", json=payload, timeout=60)
    if commit.status_code >= 400:
        raise HTTPException(commit.status_code if commit.status_code in (400, 404, 409, 413, 429) else 502,
                            _worker_detail(commit, "The worker refused to start training"))
    done = commit.json() if commit.content else {}
    job_id = str(done.get("job_id") or done.get("job") or "").strip()
    lora_id = str(done.get("lora_id") or done.get("id") or "").strip()
    if not job_id or not lora_id:
        raise HTTPException(502, "The worker did not start training")
    return job_id, lora_id


async def commit_upload(user: str, upload_id: str, body: dict | None = None) -> dict:
    rec = upload_session(upload_id, user)
    if db.lora_count(user) >= db.MAX_LORAS:
        raise HTTPException(400, f"You can keep at most {db.MAX_LORAS} styles")
    if rec.get("pending"):
        raise HTTPException(400, "A song is still uploading. Wait for it to finish.")
    if body:
        rec["apply"] = _apply_intent(user, {**rec.get("apply", {}), **body})
    files = list(rec.get("files") or [])
    lora_tracks.validate_track_set(files)
    from . import scheduler
    c = scheduler.cluster
    w = c.registry.by_name(rec["worker"]) if c else None
    if not w:
        w = train_worker()
    if not w:
        raise HTTPException(503, "The studio is offline")
    tar_path = rec["dir"] / "tracks.tar"
    try:
        lora_tracks.bundle_tar(files, tar_path)
        job_id, lora_id = await _forward_archive(w, user, rec, tar_path)
    except HTTPException:
        raise
    except Exception as e:
        log.warning("lora bundle/forward %s: %s", upload_id, e)
        raise HTTPException(500, "Could not pack these songs for the studio. Try again.")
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
    lora_tracks.wipe_dir(rec.get("dir"))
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
    """Training no longer attaches a style. The listener picks it when creating a station."""
    row = db.lora(user, lora_id)
    if not row or row["status"] != "done":
        return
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


def finished_styles(user: str) -> list[dict[str, Any]]:
    """Finished styles this listener can pick on a station. One style per station."""
    out = []
    for row in db.loras(user):
        if row.get("status") != "done":
            continue
        out.append({
            "id": row["id"],
            "name": row["name"],
            "style_hint": row.get("style_hint") or "",
            "is_personal": bool(row.get("is_personal")),
        })
    return out


def resolve_style(user: str, lora_id: str | None) -> dict[str, Any] | None:
    lid = (lora_id or "").strip() or None
    if not lid:
        return None
    row = db.lora(user, lid)
    if not row:
        raise HTTPException(404, "Style not found")
    if row["status"] != "done":
        raise HTTPException(400, "That style is not ready yet")
    return row


def render_lora(user: str, spec: dict) -> dict | None:
    """The lora object for /generate, or None for the base model."""
    row = db.station_lora(user, spec.get("station_id"))
    if not row:
        return None
    target = row.get("target") or "lm"
    out = {
        "id": row["id"],
        "user": user,
        "use_dit": target in ("dit", "both"),
    }
    # Worker clamp_scale accepts only (0, 2]. Radio stores 0 for the unused adapter
    # (dit_scale on an lm style, lm_scale on a dit style), so omit those and let the
    # worker apply its defaults, the same way the upload init payload does.
    for key in ("lm_scale", "dit_scale"):
        try:
            scale = float(row[key])
        except (TypeError, ValueError, KeyError):
            continue
        if 0.0 < scale <= 2.0:
            out[key] = scale
    return out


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
