"""Opt-in WebGPU browser workers (Diffusers.js / ACE-Step 1.5 XL Turbo).

A desktop browser tab with WebGPU can opt in to act as a pull-based render_audio worker:
it registers with a short heartbeat TTL, claims a composed song spec when the station needs one,
renders WAV audio locally, and uploads the WAV back into the normal server post-processing
pipeline (FLAC + MP3 transcoding, tagging, cover art, lyrics alignment, and library storage).
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field

from mutagen.flac import FLAC

BROWSER_WORKER_TTL = 35.0
BROWSER_JOB_MAX_BYTES = 200 * 1024 * 1024
BROWSER_ENGINE = "ACE-Step 1.5 XL Turbo (WebGPU)"
BROWSER_MODEL_ID = "ACE-Music/acestep-v15-xl-turbo-diffusers"

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_VALID_PHASES = {"downloading", "loading", "idle", "composing", "generating", "uploading"}


def clean_worker_id(raw: str) -> str:
    wid = (raw or "").strip()
    if not _ID_RE.match(wid):
        raise ValueError("Invalid worker_id")
    return wid


def clean_phase(raw: str | None, default: str = "idle") -> str:
    p = (raw or "").strip().lower()
    return p if p in _VALID_PHASES else default


@dataclass
class BrowserWorker:
    id: str
    user: str
    label_text: str = "Browser (WebGPU)"
    gpu: str = "WebGPU"
    phase: str = "idle"
    ready: bool = False
    progress: float | None = None
    last_seen: float = field(default_factory=time.time)
    jobs: int = 0
    fails: int = 0
    last_job: dict = field(default_factory=dict)
    current_job: str | None = None

    @property
    def name(self) -> str:
        return f"browser:{self.id[:8]}"

    @property
    def label(self) -> str:
        return self.label_text or "Browser (WebGPU)"

    @property
    def healthy(self) -> bool:
        return True

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) - self.last_seen > BROWSER_WORKER_TTL

    def public(self) -> dict:
        return {
            "name": self.label,
            "id": self.name,
            "worker_id": self.id,
            "kind": "browser",
            "online": True,
            "capabilities": ["render_audio"],
            "phase": self.phase,
            "gpu": self.gpu,
            "host": "browser",
            "jobs": self.jobs,
            "lent": False,
            "ready": self.ready,
            "progress": self.progress,
        }


@dataclass
class BrowserJob:
    id: str
    worker_id: str
    user: str
    spec: dict
    seed: int
    duration: int
    epoch: int
    started: float
    inflight: dict

    def payload(self) -> dict:
        return {
            "id": self.id,
            "title": self.spec.get("title") or "",
            "prompt": self.spec.get("caption") or "",
            "lyrics": "" if self.spec.get("instrumental") else (self.spec.get("lyrics") or ""),
            "instrumental": bool(self.spec.get("instrumental")),
            "audio_duration": self.duration,
            "seed": self.seed,
            "vocal_language": "en",
            "num_inference_steps": 8,
            "model": BROWSER_MODEL_ID,
        }


def wav_to_flac(raw_audio: bytes) -> tuple[bytes, float]:
    """Decode uploaded browser WAV audio to FLAC bytes and return (flac_bytes, duration_seconds)."""
    if not raw_audio:
        raise ValueError("Empty audio upload")
    if len(raw_audio) > BROWSER_JOB_MAX_BYTES:
        raise ValueError("Audio upload exceeds maximum allowed size")
    with tempfile.TemporaryDirectory(prefix="radio-bw-") as tmp:
        src = pathlib.Path(tmp) / "input.wav"
        dst = pathlib.Path(tmp) / "output.flac"
        src.write_bytes(raw_audio)
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn",
             "-c:a", "flac", "-compression_level", "5", str(dst)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not dst.is_file():
            err = (proc.stderr or "").strip()[:200]
            raise ValueError(f"Could not decode uploaded audio: {err or 'ffmpeg failed'}")
        info = FLAC(dst).info
        seconds = float(getattr(info, "length", 0.0) or 0.0)
        if seconds <= 0.1:
            raise ValueError("Uploaded audio is empty or too short")
        return dst.read_bytes(), seconds
