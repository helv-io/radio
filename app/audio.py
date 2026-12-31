"""Turn a raw ACE FLAC into a finished, fully tagged FLAC + MP3 pair with cover art."""
from __future__ import annotations

import array
import colorsys
import io
import json
import math
import os
import pathlib
import random
import re
import shutil
import subprocess
import threading
import time
import uuid

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, COMM, ID3, SYLT, TALB, TBPM, TCON, TDRC, TENC, TIT2, TKEY, TPE1, TPE2, TPUB, TXXX,
                         USLT, WOAS)
from PIL import Image, ImageDraw, ImageFilter

from . import filenames
from .config import settings


def _rgb(h: float, s: float, l: float) -> tuple[int, int, int]:
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360, l, s)
    return int(r * 255), int(g * 255), int(b * 255)


def _pleasant(h: float) -> float:
    """Steer away from the muddy yellow-greens, which never look good as a soft gradient."""
    h %= 360
    if 55 <= h < 110:
        return 40 if h < 80 else 140
    return h


def cover_png(hue: int, seed: int, size: int = 1000) -> bytes:
    """A soft, warm abstract cover: a two-tone gradient with blurred colour fields and a gentle sun."""
    rnd = random.Random(seed)
    h = _pleasant(hue)
    h2 = _pleasant(h + rnd.choice([-35, -25, 25, 35]))
    top, bottom = _rgb(h, 0.62, 0.80), _rgb(h2, 0.58, 0.66)
    big = Image.linear_gradient("L").resize((size * 2, size * 2)).rotate(rnd.uniform(-35, 35))
    grad = big.crop((size // 2, size // 2, size // 2 + size, size // 2 + size))
    img = Image.composite(Image.new("RGB", (size, size), bottom), Image.new("RGB", (size, size), top), grad)
    fields = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(fields)
    for _ in range(4):
        hh = _pleasant(h + rnd.choice([-20, -10, 0, 12, 24, 40]))
        col = _rgb(hh, rnd.uniform(0.6, 0.85), rnd.uniform(0.55, 0.75)) + (rnd.randint(150, 220),)
        r = rnd.uniform(0.18, 0.36) * size
        cx, cy = rnd.uniform(0.1, 0.9) * size, rnd.uniform(0.1, 0.9) * size
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    fields = fields.filter(ImageFilter.GaussianBlur(size / 10))
    img.paste(fields, (0, 0), fields)
    # a soft pale "sun"
    sun = Image.new("L", (size, size), 0)
    sr = rnd.uniform(0.16, 0.24) * size
    sx, sy = rnd.uniform(0.3, 0.7) * size, rnd.uniform(0.28, 0.6) * size
    ImageDraw.Draw(sun).ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=70)
    sun = sun.filter(ImageFilter.GaussianBlur(size / 25))
    img = Image.composite(Image.new("RGB", (size, size), (255, 246, 236)), img, sun)
    noise = Image.effect_noise((size, size), 24).convert("RGB")
    img = Image.blend(img, noise, 0.035)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _resolve_stem(tid: str, filename: str | None = None) -> str:
    if filename and filename.strip():
        return filename.strip()
    from . import db
    row = db.track(tid)
    if row and (row.get("filename") or "").strip():
        return row["filename"].strip()
    return tid


STAGING_DIRNAME = ".staging"
COMMIT_KEYS = ("flac", "mp3", "cover", "lrc", "peaks")
_commit_lock = threading.Lock()


def tracks_root() -> pathlib.Path:
    return settings.data / "tracks"


def staging_root() -> pathlib.Path:
    return tracks_root() / STAGING_DIRNAME


def new_staging_dir() -> pathlib.Path:
    d = staging_root() / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    return d


def track_paths(user: str, tid: str, filename: str | None = None, *, mkdir: bool = True) -> dict[str, pathlib.Path]:
    d = tracks_root() / safe(user)
    if mkdir:
        d.mkdir(parents=True, exist_ok=True)
    stem = _resolve_stem(tid, filename)
    return {"flac": d / f"{stem}.flac", "mp3": d / f"{stem}.mp3", "cover": d / f"{stem}.png"}


def lrc_path(user: str, tid: str, filename: str | None = None) -> pathlib.Path:
    """Line-level LRC sidecar. Reading must not create directories; the writer mkdirs."""
    stem = _resolve_stem(tid, filename)
    return settings.data / "tracks" / safe(user) / f"{stem}.lrc"


PEAKS_N = 160
_peaks_locks: dict[str, threading.Lock] = {}
_peaks_guard = threading.Lock()


def peaks_path(user: str, tid: str, filename: str | None = None) -> pathlib.Path:
    """Compact waveform sidecar: a JSON array of peak amplitudes, one per slice of the song."""
    stem = _resolve_stem(tid, filename)
    return settings.data / "tracks" / safe(user) / f"{stem}.peaks.json"


def waveform_peaks(src: pathlib.Path, n: int = PEAKS_N) -> list[float]:
    """Smoothed RMS envelope of an audio file, n values in 0..1. Decoded once with ffmpeg, never in the player."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(src), "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
        check=True, capture_output=True,
    ).stdout
    samples = array.array("f")
    samples.frombytes(raw[: len(raw) - (len(raw) % 4)])
    if not samples:
        return [0.0] * n
    bucket = max(1, len(samples) // n)
    peaks: list[float] = []
    for i in range(n):
        chunk = samples[i * bucket:(i + 1) * bucket] or samples[-1:]
        acc = 0.0
        peak = 0.0
        for x in chunk:
            ax = abs(x)
            acc += x * x
            if ax > peak:
                peak = ax
        rms = (acc / len(chunk)) ** 0.5
        peaks.append(min(1.0, 0.62 * peak + 0.38 * rms))
    # Light 5-tap smooth so the filled seek-bar envelope stays continuous.
    smoothed = peaks[:]
    for i in range(n):
        vals = [peaks[j] for j in range(max(0, i - 2), min(n, i + 3))]
        smoothed[i] = sum(vals) / len(vals)
    lo, hi = min(smoothed), max(smoothed) or 1.0
    if hi - lo < 0.08:
        return [round(p / hi, 4) for p in smoothed]
    return [round(0.12 + 0.88 * ((p - lo) / (hi - lo)), 4) for p in smoothed]


def write_peaks(user: str, tid: str, filename: str | None, src: pathlib.Path,
                dest: pathlib.Path | None = None) -> list[float]:
    peaks = waveform_peaks(src)
    path = dest or peaks_path(user, tid, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp") if dest is not None else path.with_suffix(".peaks.tmp")
    tmp.write_text(json.dumps(peaks), encoding="utf-8")
    tmp.replace(path)
    return peaks


def ensure_peaks(user: str, tid: str, filename: str | None = None) -> list[float]:
    """Return cached peaks, computing them from the FLAC the first time an older song is asked for."""
    path = peaks_path(user, tid, filename)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return [float(x) for x in data]
        except (OSError, ValueError, TypeError):
            pass
    key = f"{user}/{tid}"
    with _peaks_guard:
        lock = _peaks_locks.setdefault(key, threading.Lock())
    with lock:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    return [float(x) for x in data]
            except (OSError, ValueError, TypeError):
                pass
        flac = track_paths(user, tid, filename)["flac"]
        if not flac.is_file():
            return []
        try:
            return write_peaks(user, tid, filename, flac)
        except (subprocess.CalledProcessError, OSError, ValueError):
            return []


_LRC_STAMP = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:\.\d{1,3})?)\]")
_LRC_OFFSET = re.compile(r"^\[offset:([+-]?\d+)\]\s*$", re.I)


def parse_lrc(text: str) -> list[tuple[int, str]]:
    """Line-level LRC to (milliseconds, text). Header tags such as [ti:]/[ar:]/[length:]/[by:] are ignored."""
    offset = 0
    out: list[tuple[int, str]] = []
    for raw in (text or "").splitlines():
        off = _LRC_OFFSET.match(raw.strip())
        if off:
            offset = int(off.group(1))
            continue
        stamps = list(_LRC_STAMP.finditer(raw))
        if not stamps:
            continue
        words = _LRC_STAMP.sub(" ", raw)
        words = re.sub(r"<\d+:\d+(?:\.\d+)?>", " ", words)
        words = " ".join(words.split())
        if not words:
            continue
        for stamp in stamps:
            ms = int(round((int(stamp.group(1)) * 60 + float(stamp.group(2))) * 1000)) + offset
            out.append((max(0, ms), words))
    out.sort(key=lambda row: row[0])
    return out


def safe(s: str) -> str:
    return filenames.safe_user(s)


def readable_prompt(t: dict) -> str:
    parts = [f"Caption: {t['caption']}"]
    if t.get("genre"):
        parts.insert(0, f"Genre: {t['genre']}")
    parts.append("Lyrics: none (instrumental)" if t["instrumental"] else "Lyrics: see the lyrics tag")
    return "\n".join(parts)


def staged_paths(stage_dir: pathlib.Path, stem: str) -> dict[str, pathlib.Path]:
    return {
        "flac": stage_dir / f"{stem}.flac",
        "mp3": stage_dir / f"{stem}.mp3",
        "cover": stage_dir / f"{stem}.png",
        "lrc": stage_dir / f"{stem}.lrc",
        "peaks": stage_dir / f"{stem}.peaks.json",
        "raw": stage_dir / f"{stem}.raw.flac",
    }


def dest_paths(user: str, tid: str, filename: str, *, mkdir: bool = False) -> dict[str, pathlib.Path]:
    p = track_paths(user, tid, filename, mkdir=mkdir)
    p["lrc"] = lrc_path(user, tid, filename)
    p["peaks"] = peaks_path(user, tid, filename)
    return p


def discard_paths(paths: dict[str, pathlib.Path] | None) -> None:
    if not paths:
        return
    for path in paths.values():
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def discard_track(user: str, tid: str, filename: str | None = None) -> None:
    """Remove every on-disk file for one track stem, including leftovers from a failed commit."""
    discard_paths(dest_paths(user, tid, filename or tid, mkdir=False))
    raw = dest_paths(user, tid, filename or tid, mkdir=False)["flac"].with_suffix(".raw.flac")
    raw.unlink(missing_ok=True)


def discard_staging(stage_dir: pathlib.Path | None) -> None:
    if stage_dir and stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    root = staging_root()
    try:
        if root.is_dir() and not any(root.iterdir()):
            root.rmdir()
    except OSError:
        pass


def _is_generation_leftover(name: str) -> bool:
    return (name.endswith(".raw.flac") or name.endswith(".peaks.tmp") or name.endswith(".peaks.json.tmp")
            or ".art-tmp." in name or name.endswith(".staging"))


def sweep_generation_leftovers() -> int:
    """Drop staging dirs and crash leftovers under the tracks directory. Safe to run on startup and shutdown."""
    root = tracks_root()
    removed = 0
    staging = staging_root()
    if staging.is_dir():
        shutil.rmtree(staging, ignore_errors=True)
        removed += 1
    if not root.is_dir():
        return removed
    for dirpath, dirnames, filenames in os.walk(root):
        here = pathlib.Path(dirpath)
        if here.name == STAGING_DIRNAME or STAGING_DIRNAME in here.parts:
            continue
        for d in list(dirnames):
            if d == STAGING_DIRNAME or d.startswith(".staging"):
                shutil.rmtree(here / d, ignore_errors=True)
                dirnames.remove(d)
                removed += 1
        for name in filenames:
            if _is_generation_leftover(name):
                try:
                    (here / name).unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    return removed


def _write_finished(raw_flac: bytes, t: dict, cover: bytes | None, lrc_text: str | None,
                    stage_dir: pathlib.Path) -> tuple[dict[str, pathlib.Path], bytes, str | None]:
    """Encode, tag and verify one song entirely inside `stage_dir`. Nothing is written to the library yet."""
    stem = (t.get("filename") or "").strip() or filenames.track_stem(t["title"])
    t["filename"] = stem
    p = staged_paths(stage_dir, stem)
    p["raw"].write_bytes(raw_flac)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(p["raw"]), "-map_metadata", "-1",
                    "-c:a", "flac", "-compression_level", "8", str(p["flac"])], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(p["raw"]), "-map_metadata", "-1",
                    "-c:a", "libmp3lame", "-b:a", settings.mp3_bitrate, str(p["mp3"])], check=True)
    p["raw"].unlink(missing_ok=True)
    if not cover:   # no AI art (worker without it, or it failed): the procedural gradient
        cover = cover_png(t["hue"], int(t["seed"] or 0) ^ hash(t["id"]) & 0xFFFF)
    p["cover"].write_bytes(cover)
    synced = lrc_text if lrc_text and str(lrc_text).strip() and not t.get("instrumental") else None
    if synced:
        p["lrc"].write_text(synced, encoding="utf-8")
    tag(p, t, cover, synced)
    verify(p, t, synced)
    try:
        write_peaks(t["user"], t["id"], stem, p["flac"], dest=p["peaks"])
    except (subprocess.CalledProcessError, OSError, ValueError):
        p["peaks"].unlink(missing_ok=True)
    return p, cover, synced


def commit_staged(staged: dict[str, pathlib.Path], dest: dict[str, pathlib.Path]) -> list[pathlib.Path]:
    """Atomically move staged files into the library. Returns the destination paths that were written."""
    moved: list[pathlib.Path] = []
    dest["flac"].parent.mkdir(parents=True, exist_ok=True)
    for key in COMMIT_KEYS:
        src = staged.get(key)
        if not src or not src.exists():
            continue
        target = dest[key]
        if target.exists():
            raise RuntimeError(f"track file already exists: {target.name}")
        os.replace(src, target)
        moved.append(target)
    return moved


def finish(raw_flac: bytes, t: dict, cover: bytes | None = None, lrc_text: str | None = None,
           gate=None) -> dict[str, pathlib.Path]:
    """Write FLAC (re-muxed) + MP3, embed every tag, verify, return paths.

    Encoding, tagging and verification happen in a staging directory on the same filesystem as the
    library. `gate`, if given, is called before staging and again immediately before the atomic move;
    if it raises, nothing is left on disk. `lrc_text` is the worker's line-level LRC. Vocal tracks
    with it get a sidecar and synced tags. Instrumentals, and vocals the worker did not time, are
    left unsynced.
    """
    if gate:
        gate()
    stem = (t.get("filename") or "").strip() or filenames.track_stem(t["title"])
    t["filename"] = stem
    stage_dir = new_staging_dir()
    moved: list[pathlib.Path] = []
    try:
        staged, _cover, _synced = _write_finished(raw_flac, t, cover, lrc_text, stage_dir)
        if gate:
            gate()
        dest = dest_paths(t["user"], t["id"], stem, mkdir=True)
        with _commit_lock:
            if gate:
                gate()
            moved = commit_staged(staged, dest)
        return track_paths(t["user"], t["id"], stem, mkdir=False)
    except Exception:
        for path in moved:
            path.unlink(missing_ok=True)
        raise
    finally:
        discard_staging(stage_dir)


def tag(p: dict[str, pathlib.Path], t: dict, cover: bytes, lrc_text: str | None = None) -> None:
    created = time.localtime(t["created"])
    date = time.strftime("%Y-%m-%d", created)
    album = f"{settings.station_name} · {t['artist']}"
    prompt_json = t["prompt"]
    comment = readable_prompt(t)
    lyrics = "" if t["instrumental"] else t["lyrics"]
    extra = {
        "PROMPT": prompt_json,
        "CAPTION": t["caption"],
        "RADIO_TRACK_ID": t["id"],
        "RADIO_NODE": t.get("node") or "",
        "RADIO_COMPOSER": t.get("composer") or "",
        "SEED": str(t.get("seed") or ""),
        "ENGINE": t.get("audio_engine") or "ACE Music V1 Flash",
        "COVER_PROMPT": t.get("cover_prompt") or "",
        "COVER_ENGINE": t.get("cover_engine") or "",
    }

    # ---- FLAC (Vorbis comments + front cover)
    f = FLAC(p["flac"])
    f.delete()
    f.clear_pictures()
    f["TITLE"] = t["title"]
    f["ARTIST"] = t["artist"]
    f["ALBUMARTIST"] = t["artist"]
    f["ALBUM"] = album
    f["GENRE"] = t.get("genre") or ""
    f["DATE"] = date
    f["COMMENT"] = comment
    f["DESCRIPTION"] = prompt_json
    f["ORGANIZATION"] = settings.station_name
    f["ENCODER"] = "radio.helv.io"
    if t.get("bpm"):
        f["BPM"] = str(t["bpm"])
    if t.get("keyscale"):
        f["KEY"] = t["keyscale"]
    if t.get("mood"):
        f["MOOD"] = t["mood"]
    if lyrics:
        f["UNSYNCEDLYRICS"] = lyrics
        f["LYRICS"] = lrc_text if lrc_text else lyrics
    for k, v in extra.items():
        if v:
            f[k] = v
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.desc = "Cover"
    pic.width = pic.height = 1000
    pic.depth = 24
    pic.data = cover
    f.add_picture(pic)
    f.save()

    # ---- MP3 (ID3v2.4)
    id3 = ID3()
    id3.add(TIT2(encoding=3, text=t["title"]))
    id3.add(TPE1(encoding=3, text=t["artist"]))
    id3.add(TPE2(encoding=3, text=t["artist"]))
    id3.add(TALB(encoding=3, text=album))
    id3.add(TCON(encoding=3, text=t.get("genre") or ""))
    id3.add(TDRC(encoding=3, text=date))
    id3.add(TPUB(encoding=3, text=settings.station_name))
    id3.add(TENC(encoding=3, text="radio.helv.io"))
    if t.get("bpm"):
        id3.add(TBPM(encoding=3, text=str(t["bpm"])))
    if t.get("keyscale"):
        id3.add(TKEY(encoding=3, text=t["keyscale"]))
    id3.add(COMM(encoding=3, lang="eng", desc="", text=comment))
    id3.add(COMM(encoding=3, lang="eng", desc="prompt", text=prompt_json))
    id3.add(TXXX(encoding=3, desc="prompt", text=prompt_json))
    if t.get("mood"):
        id3.add(TXXX(encoding=3, desc="MOOD", text=t["mood"]))
    for k, v in extra.items():
        if v and k != "PROMPT":
            id3.add(TXXX(encoding=3, desc=k.lower(), text=v))
    if lyrics:
        id3.add(USLT(encoding=3, lang="eng", desc="", text=lyrics))
    if lrc_text:
        timed = [(line, ms) for ms, line in parse_lrc(lrc_text)]
        if timed:
            id3.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="", text=timed))
    id3.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=cover))
    id3.save(p["mp3"], v2_version=4)


def verify(p: dict[str, pathlib.Path], t: dict, lrc_text: str | None = None) -> None:
    f = FLAC(p["flac"])
    assert f.get("TITLE") == [t["title"]] and f.get("ARTIST") == [t["artist"]], "FLAC title/artist missing"
    assert f.get("DESCRIPTION") == [t["prompt"]], "FLAC prompt missing"
    m = ID3(p["mp3"])
    assert str(m["TIT2"]) == t["title"] and str(m["TPE1"]) == t["artist"], "MP3 title/artist missing"
    assert m.getall("TXXX:prompt"), "MP3 prompt missing"
    if t.get("instrumental"):
        return
    assert f.get("LYRICS"), "FLAC lyrics missing"
    assert m.getall("USLT"), "MP3 lyrics missing"
    if not lrc_text:
        return
    side = p.get("lrc") or lrc_path(t["user"], t["id"], t.get("filename"))
    assert side.is_file() and side.read_text(encoding="utf-8") == lrc_text, "LRC sidecar missing"
    assert (f.get("LYRICS") or [""])[0] == lrc_text, "FLAC LYRICS is not the LRC"
    assert (f.get("UNSYNCEDLYRICS") or [""])[0] == (t.get("lyrics") or ""), "FLAC unsynced lyrics changed"
    sylt = m.getall("SYLT")
    assert len(sylt) == 1 and sylt[0].lang == "eng" and sylt[0].format == 2 and sylt[0].type == 1, "MP3 SYLT missing"
    assert sylt[0].text == [(line, ms) for ms, line in parse_lrc(lrc_text)], "MP3 SYLT times do not match the LRC"


def read_tags(path: pathlib.Path) -> dict:
    """What the 'show prompt' button displays: read straight back from the audio file."""
    if path.suffix == ".flac":
        f = FLAC(path)
        g = lambda k: (f.get(k) or [""])[0]
        return {"title": g("TITLE"), "artist": g("ARTIST"), "album": g("ALBUM"), "genre": g("GENRE"),
                "date": g("DATE"), "prompt": g("DESCRIPTION"), "comment": g("COMMENT"),
                "lyrics": g("UNSYNCEDLYRICS") or g("LYRICS"), "bpm": g("BPM"), "key": g("KEY"),
                "source": "FLAC Vorbis comments"}
    m = ID3(path)
    g = lambda k: str(m[k]) if k in m else ""
    uslt = m.getall("USLT")
    return {"title": g("TIT2"), "artist": g("TPE1"), "album": g("TALB"), "genre": g("TCON"),
            "date": g("TDRC"), "prompt": g("TXXX:prompt"), "comment": str(m.getall("COMM")[0]) if m.getall("COMM") else "",
            "lyrics": uslt[0].text if uslt else "", "bpm": g("TBPM"), "key": g("TKEY"), "source": "MP3 ID3v2.4 frames"}
