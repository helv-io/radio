"""Turn a raw ACE FLAC into a finished, fully tagged FLAC + MP3 pair with cover art."""
from __future__ import annotations

import colorsys
import io
import json
import math
import pathlib
import random
import subprocess
import time

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, COMM, ID3, TALB, TBPM, TCON, TDRC, TENC, TIT2, TKEY, TPE1, TPE2, TPUB, TXXX,
                         USLT, WOAS)
from PIL import Image, ImageDraw, ImageFilter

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


def track_paths(user: str, tid: str) -> dict[str, pathlib.Path]:
    d = settings.data / "tracks" / safe(user)
    d.mkdir(parents=True, exist_ok=True)
    return {"flac": d / f"{tid}.flac", "mp3": d / f"{tid}.mp3", "cover": d / f"{tid}.png"}


def lrc_path(user: str, tid: str) -> pathlib.Path:
    """Line-level LRC sidecar. Written out of band; reading it must not create directories."""
    return settings.data / "tracks" / safe(user) / f"{tid}.lrc"


def safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)[:64] or "_"


def readable_prompt(t: dict) -> str:
    parts = [f"Caption: {t['caption']}"]
    if t.get("genre"):
        parts.insert(0, f"Genre: {t['genre']}")
    parts.append("Lyrics: none (instrumental)" if t["instrumental"] else "Lyrics: see the lyrics tag")
    return "\n".join(parts)


def finish(raw_flac: bytes, t: dict, cover: bytes | None = None) -> dict[str, pathlib.Path]:
    """Write FLAC (re-muxed) + MP3, embed every tag, verify, return paths."""
    p = track_paths(t["user"], t["id"])
    tmp = p["flac"].with_suffix(".raw.flac")
    tmp.write_bytes(raw_flac)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-map_metadata", "-1",
                    "-c:a", "flac", "-compression_level", "8", str(p["flac"])], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-map_metadata", "-1",
                    "-c:a", "libmp3lame", "-b:a", settings.mp3_bitrate, str(p["mp3"])], check=True)
    tmp.unlink(missing_ok=True)
    if not cover:   # no AI art (worker without it, or it failed): the procedural gradient
        cover = cover_png(t["hue"], int(t["seed"] or 0) ^ hash(t["id"]) & 0xFFFF)
    p["cover"].write_bytes(cover)
    tag(p, t, cover)
    verify(p, t)
    return p


def tag(p: dict[str, pathlib.Path], t: dict, cover: bytes) -> None:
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
        "ENGINE": "ACE Music V1 Flash",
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
        f["LYRICS"] = lyrics
        f["UNSYNCEDLYRICS"] = lyrics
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
    id3.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=cover))
    id3.save(p["mp3"], v2_version=4)


def verify(p: dict[str, pathlib.Path], t: dict) -> None:
    f = FLAC(p["flac"])
    assert f.get("TITLE") == [t["title"]] and f.get("ARTIST") == [t["artist"]], "FLAC title/artist missing"
    assert f.get("DESCRIPTION") == [t["prompt"]], "FLAC prompt missing"
    if not t["instrumental"]:
        assert f.get("LYRICS"), "FLAC lyrics missing"
    m = ID3(p["mp3"])
    assert str(m["TIT2"]) == t["title"] and str(m["TPE1"]) == t["artist"], "MP3 title/artist missing"
    assert m.getall("TXXX:prompt"), "MP3 prompt missing"
    if not t["instrumental"]:
        assert m.getall("USLT"), "MP3 lyrics missing"


def read_tags(path: pathlib.Path) -> dict:
    """What the 'show prompt' button displays: read straight back from the audio file."""
    if path.suffix == ".flac":
        f = FLAC(path)
        g = lambda k: (f.get(k) or [""])[0]
        return {"title": g("TITLE"), "artist": g("ARTIST"), "album": g("ALBUM"), "genre": g("GENRE"),
                "date": g("DATE"), "prompt": g("DESCRIPTION"), "comment": g("COMMENT"),
                "lyrics": g("LYRICS"), "bpm": g("BPM"), "key": g("KEY"), "source": "FLAC Vorbis comments"}
    m = ID3(path)
    g = lambda k: str(m[k]) if k in m else ""
    uslt = m.getall("USLT")
    return {"title": g("TIT2"), "artist": g("TPE1"), "album": g("TALB"), "genre": g("TCON"),
            "date": g("TDRC"), "prompt": g("TXXX:prompt"), "comment": str(m.getall("COMM")[0]) if m.getall("COMM") else "",
            "lyrics": uslt[0].text if uslt else "", "bpm": g("TBPM"), "key": g("TKEY"), "source": "MP3 ID3v2.4 frames"}
