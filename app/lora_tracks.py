"""Validate LoRA training songs and pack them into the single archive the GPU worker expects."""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException

log = logging.getLogger("radio.lora")

MIN_TRACKS = 5
MAX_TRACKS = 60
MIN_SECONDS = 20.0
MAX_SECONDS = 600.0
MAX_UPLOAD = 1024 * 1024 * 1024          # 1024 MiB worker cap, uncompressed song bytes
AUDIO_EXTS = {".flac", ".wav", ".mp3", ".m4a", ".ogg", ".aac"}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

MSG_TYPE = "This file type is not supported. Use FLAC, WAV, MP3, M4A, OGG, or AAC."
MSG_SHORT = "Too short, tracks must be at least 20 seconds"
MSG_LONG = "Too long, tracks must be at most 10 minutes (600 seconds)"
MSG_UNREADABLE = "This file could not be read as a song. Try a FLAC, WAV, MP3, M4A, OGG, or AAC file."
MSG_FEW = "Need at least 5 tracks. Add more songs before training."
MSG_MANY = "Too many tracks. Use at most 60 songs."
MSG_SIZE = "These songs add up to more than 1024 MB. Remove a few files, or use smaller MP3s."
MSG_EMPTY = "Add songs first. Drop audio files here, or choose them from your device."


def safe_track_name(filename: str) -> str:
    raw = (filename or "").strip().replace("\\", "/").split("/")[-1]
    if not raw or raw in (".", ".."):
        raise HTTPException(400, MSG_TYPE)
    stem, dot, ext = raw.rpartition(".")
    if not dot:
        raise HTTPException(400, MSG_TYPE)
    ext = "." + ext.lower()
    if ext not in AUDIO_EXTS:
        raise HTTPException(400, MSG_TYPE)
    clean_stem = SAFE_NAME.sub("-", stem).strip(".-") or "track"
    return (clean_stem[:80] + ext)[:120]


def unique_name(directory: Path, name: str) -> str:
    dest = directory / name
    if not dest.exists():
        return name
    stem, ext = name.rsplit(".", 1)
    for i in range(2, 1000):
        candidate = f"{stem}-{i}.{ext}"
        if not (directory / candidate).exists():
            return candidate
    raise HTTPException(400, "Too many files with the same name. Rename a few songs and try again.")


def probe_track(path: Path) -> dict[str, Any]:
    """Read duration and confirm the file is audio. ffprobe is the source of truth."""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        log.warning("ffprobe failed for %s: %s", path.name, e)
        return {"ok": False, "duration": None, "error": MSG_UNREADABLE}
    if proc.returncode != 0:
        return {"ok": False, "duration": None, "error": MSG_UNREADABLE}
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "duration": None, "error": MSG_UNREADABLE}
    streams = data.get("streams") or []
    if not any((s.get("codec_type") or "") == "audio" for s in streams):
        return {"ok": False, "duration": None, "error": MSG_UNREADABLE}
    duration = _duration_of(data)
    if duration is None:
        return {"ok": False, "duration": None, "error": MSG_UNREADABLE}
    return check_duration(duration)


def _duration_of(data: dict) -> float | None:
    fmt = data.get("format") or {}
    for raw in (fmt.get("duration"), *((s.get("duration") for s in (data.get("streams") or [])))):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def check_duration(duration: float) -> dict[str, Any]:
    seconds = float(duration)
    if seconds < MIN_SECONDS:
        return {"ok": False, "duration": seconds, "error": MSG_SHORT}
    if seconds > MAX_SECONDS:
        return {"ok": False, "duration": seconds, "error": MSG_LONG}
    return {"ok": True, "duration": seconds, "error": None}


def inspect_saved_track(path: Path, name: str) -> dict[str, Any]:
    size = path.stat().st_size if path.exists() else 0
    if size <= 0:
        return {"name": name, "size": size, "duration": None, "ok": False, "error": MSG_UNREADABLE}
    probed = probe_track(path)
    return {
        "name": name,
        "size": size,
        "duration": probed.get("duration"),
        "ok": bool(probed.get("ok")),
        "error": probed.get("error"),
    }


def validate_track_set(files: list[dict[str, Any]]) -> None:
    """Raise HTTPException if the collected songs cannot be trained."""
    if not files:
        raise HTTPException(400, MSG_EMPTY)
    if len(files) < MIN_TRACKS:
        raise HTTPException(400, MSG_FEW)
    if len(files) > MAX_TRACKS:
        raise HTTPException(400, MSG_MANY)
    total = sum(int(f.get("size") or 0) for f in files)
    if total > MAX_UPLOAD:
        raise HTTPException(400, MSG_SIZE)
    problems = []
    for item in files:
        path = Path(item["path"])
        checked = inspect_saved_track(path, item["name"])
        item.update(checked)
        if not checked["ok"]:
            problems.append(f"{item['name']}: {checked['error']}")
    if problems:
        raise HTTPException(400, " ".join(problems[:8]))


def bundle_tar(files: list[dict[str, Any]], dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w") as tar:
        for item in files:
            tar.add(item["path"], arcname=item["name"])
    return dest


def wipe_dir(path: Path | None) -> None:
    if not path:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        log.warning("could not clear upload dir %s: %s", path, e)
