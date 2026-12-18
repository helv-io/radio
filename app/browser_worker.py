"""Opt-in 3-stage WebGPU browser workers (Transformers.js + Diffusers.js).

A desktop browser tab with WebGPU can opt in to act as a pull-based studio worker running up to
three sequential stages, swapping models one at a time and calling dispose() between stages:
  1. Text / Maestro: @huggingface/transformers (Qwen3-4B-Instruct-2507 ONNX q4f16) when server Maestro is offline
  2. Audio: @huggingface/diffusers (ACE-Step 1.5 XL Turbo) -> WAV
  3. Cover Art: @huggingface/diffusers (Qwen-Image 2.1 Turbo GGUF) -> PNG (graceful fallback if unavailable/OOM)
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
BROWSER_JOB_MAX_BYTES = 220 * 1024 * 1024
BROWSER_COVER_MAX_BYTES = 25 * 1024 * 1024

BROWSER_TEXT_ENGINE = "Qwen3-4B-Instruct-2507 (WebGPU)"
BROWSER_TEXT_MODEL_ID = "onnx-community/Qwen3-4B-Instruct-2507-ONNX"
BROWSER_TEXT_DTYPE = "q4f16"

BROWSER_ENGINE = "ACE-Step 1.5 XL Turbo (WebGPU)"
BROWSER_MODEL_ID = "ACE-Music/acestep-v15-xl-turbo-diffusers"

BROWSER_ART_ENGINE = "Qwen-Image 2.1 Turbo (WebGPU)"
BROWSER_ART_MODEL_ID = "unsloth/Qwen-Image-2.1-Turbo-GGUF"

BROWSER_ALIGN_ENGINE = "Whisper Large v3 Turbo (WebGPU)"
BROWSER_ALIGN_MODEL_ID = "onnx-community/whisper-large-v3-turbo_timestamped"
BROWSER_LRC_MAX_BYTES = 512 * 1024

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_VALID_PHASES = {"downloading", "checking", "loading", "idle", "composing", "generating", "painting", "aligning", "uploading"}
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S | re.I)
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.I)
_NAME_RE = re.compile(r'name="([^"]+)"')


def clean_worker_id(raw: str) -> str:
    wid = (raw or "").strip()
    if not _ID_RE.match(wid):
        raise ValueError("Invalid worker_id")
    return wid


def clean_phase(raw: str | None, default: str = "idle") -> str:
    p = (raw or "").strip().lower()
    return p if p in _VALID_PHASES else default


def strip_llm_noise(text: str) -> str:
    """Remove accidental <think> blocks or markdown code fences around Maestro JSON."""
    s = _THINK_RE.sub("", text or "").strip()
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()
    return s


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, bytes]]:
    """Zero-dependency RFC 7578 multipart/form-data parser -> (text_fields, file_blobs)."""
    m = _BOUNDARY_RE.search(content_type or "")
    if not m:
        raise ValueError("Missing multipart boundary")
    boundary = (m.group(1) or m.group(2)).encode("latin-1")
    delim = b"--" + boundary
    fields: dict[str, str] = {}
    files: dict[str, bytes] = {}
    parts = body.split(delim)
    for part in parts[1:]:
        if not part or part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        sep = part.find(b"\r\n\r\n")
        if sep < 0:
            continue
        head = part[:sep].decode("latin-1", errors="replace")
        payload = part[sep + 4:]
        disp = ""
        for line in head.split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disp = line
                break
        nm = _NAME_RE.search(disp)
        if not nm:
            continue
        name = nm.group(1)
        if "filename=" in disp or name in ("audio", "cover"):
            files[name] = payload
        else:
            fields[name] = payload.decode("utf-8", errors="replace").strip()
    return fields, files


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
    capabilities: list[str] = field(default_factory=lambda: ["render_audio"])
    local_only: bool = False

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
            "capabilities": list(self.capabilities),
            "phase": self.phase,
            "gpu": self.gpu,
            "host": "browser",
            "jobs": self.jobs,
            "lent": False,
            "ready": self.ready,
            "progress": self.progress,
            "local_only": self.local_only,
        }


@dataclass
class BrowserJob:
    id: str
    worker_id: str
    user: str
    epoch: int
    started: float
    inflight: dict
    kind: str = "render"   # "compose" | "render"
    spec: dict = field(default_factory=dict)
    seed: int = 0
    duration: int = 60
    need_art: bool = False
    art_prompt: str = ""
    art_seed: int = 0
    need_align: bool = False
    compose_messages: list[dict] = field(default_factory=list)
    temperature: float = 0.85
    max_new_tokens: int = 700

    def payload(self) -> dict:
        if self.kind == "compose":
            return {
                "id": self.id,
                "kind": "compose",
                "messages": self.compose_messages,
                "temperature": self.temperature,
                "max_new_tokens": self.max_new_tokens,
                "text_model": BROWSER_TEXT_MODEL_ID,
                "text_dtype": BROWSER_TEXT_DTYPE,
            }
        return {
            "id": self.id,
            "kind": "render",
            "title": self.spec.get("title") or "",
            "prompt": self.spec.get("caption") or "",
            "lyrics": "" if self.spec.get("instrumental") else (self.spec.get("lyrics") or ""),
            "instrumental": bool(self.spec.get("instrumental")),
            "audio_duration": self.duration,
            "seed": self.seed,
            "vocal_language": "en",
            "num_inference_steps": 8,
            "model": BROWSER_MODEL_ID,
            "need_art": bool(self.need_art),
            "art_prompt": self.art_prompt,
            "art_seed": self.art_seed,
            "art_model": BROWSER_ART_MODEL_ID,
            "need_align": bool(self.need_align),
            "align_model": BROWSER_ALIGN_MODEL_ID,
        }


BROWSER_DURATION_MIN = 60
BROWSER_DURATION_MAX = 240
_SECTION_TAG_RE = re.compile(r"^\s*\[[^\]]+\]\s*$", re.M)
_BPM_RE = re.compile(r"(\d{2,3})\s*bpm", re.I)


def estimate_song_seconds(spec: dict, seed: int = 0) -> int:
    """Natural song length for the browser renderer when the length dial is "Let the model decide".

    The server-side engine lets its LM plan the length (usually 2-4 minutes). The browser
    AceStepPipeline has no LM and needs an explicit audio_duration (default 60 s), so estimate one
    from the song itself: sung words, section count, tempo and vocal vs instrumental, fitted to the
    library's server-rendered lengths, plus a small seed-based variation so songs are not uniform.
    """
    lyrics = spec.get("lyrics") or ""
    caption = spec.get("caption") or ""
    sections = len(_SECTION_TAG_RE.findall(lyrics))
    m = _BPM_RE.search(caption)
    bpm = int(m.group(1)) if m else 0
    if spec.get("instrumental"):
        secs = 105.0 + 4.0 * sections
        lo, hi = 90, 200
    else:
        words = len(re.findall(r"[\w']+", _SECTION_TAG_RE.sub(" ", lyrics)))
        secs = 118.0 + 0.26 * words + 2.0 * sections
        lo, hi = 100, BROWSER_DURATION_MAX
    if 40 <= bpm <= 220:
        secs *= min(1.08, max(0.92, (100.0 / bpm) ** 0.15))
    jitter = ((int(seed or 0) * 2654435761) % 1000) / 1000.0   # deterministic per song, in [0, 1)
    secs *= 0.94 + 0.12 * jitter
    return int(round(min(hi, max(lo, secs))))


def browser_song_seconds(spec: dict, seed: int, song_seconds: int) -> int:
    """Explicit length dial wins (capped at 240 s, the browser renderer's practical ceiling); 0 = dynamic."""
    if int(song_seconds or 0) > 0:
        return min(BROWSER_DURATION_MAX, int(song_seconds))
    return estimate_song_seconds(spec, seed)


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
