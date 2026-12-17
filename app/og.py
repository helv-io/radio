"""Link previews (Open Graph / Twitter cards) for every shareable radio.helv.io URL.

The pictures reuse the ticket preview's layout: its warm background and radio icon on the left, the words on the
right, drawn with the app's own fonts. Nothing here puts a token or private data into an image or the meta text.
"""
from __future__ import annotations

import html
import io
import pathlib
import threading

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import settings

STATIC = pathlib.Path(__file__).parent / "static"
W, H = 1200, 630
BG = (248, 241, 233)
INK = (45, 34, 28)
MUTED = (134, 118, 106)
CORAL = (181, 72, 47)
LEFT = 568

_lock = threading.Lock()
_base: Image.Image | None = None
_cache: dict[tuple, bytes] = {}


def _font(name: str, size: int, weight: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(STATIC / "fonts" / name), size)
    try:
        axes = f.get_variation_axes()
        vals = []
        for a in axes:
            n = a["name"].decode() if isinstance(a["name"], bytes) else str(a["name"])
            if n == "Weight":
                vals.append(max(a["minimum"], min(a["maximum"], weight)))
            elif n == "Optical Size":
                vals.append(max(a["minimum"], min(a["maximum"], size)))
            else:
                vals.append(a["default"])
        f.set_variation_by_axes(vals)
    except Exception:
        pass
    return f


def _layout() -> Image.Image:
    """The ticket preview with its words wiped, so every card shares the same background and icon."""
    global _base
    with _lock:
        if _base is None:
            im = Image.open(STATIC / "icons" / "ticket-og.png").convert("RGB")
            if im.size != (W, H):
                im = im.resize((W, H))
            ImageDraw.Draw(im).rectangle((540, 0, W, H), fill=BG)
            _base = im
        return _base.copy()


def _wrap(d: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and d.textlength(last + "…", font=font) > width:
            last = last[:-1].rstrip()
        lines[-1] = last + "…"
    return lines


def card(kicker: str, headline: list[tuple[str, tuple[int, int, int]]], sub: list[str],
         art: Image.Image | None = None) -> bytes:
    """headline: list of (line, colour). art: optional square picture in place of the radio icon."""
    key = (kicker, tuple(headline), tuple(sub), id(art) if art is not None else 0)
    if art is None and key in _cache:
        return _cache[key]
    im = _layout()
    if art is not None:
        # cover the icon with the background, then place the rounded cover where the icon sits
        icon = im.crop((150, 110, 530, 520))
        im.paste(BG, (150, 110, 530, 520))
        side = 300
        cov = ImageOps.fit(art.convert("RGB"), (side, side))
        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, side - 1, side - 1), radius=56, fill=255)
        im.paste(cov, (203, 165), mask)
        del icon
    d = ImageDraw.Draw(im)
    width = W - LEFT - 60
    d.text((LEFT, 170), kicker, font=_font("fraunces.woff2", 34, 500), fill=MUTED, anchor="ls")
    size = 84 if len(headline) > 1 else 78
    lines: list[tuple[str, tuple[int, int, int]]] = []
    while True:
        f = _font("fraunces.woff2", size, 600)
        lines = []
        for text, col in headline:
            lines += [(ln, col) for ln in _wrap(d, text, f, width, 2)]
        if len(lines) <= 3 or size <= 44:
            break
        size -= 6
    y = 296 if len(lines) <= 2 else 262
    step = int(size * 1.02)
    for ln, col in lines[:3]:
        d.text((LEFT - 2, y), ln, font=f, fill=col, anchor="ls")
        y += step
    sf = _font("jakarta.woff2", 32, 500)
    y = max(y + 34, 435)
    for s in sub[:2]:
        d.text((LEFT, y), s, font=sf, fill=MUTED, anchor="ls")
        y += 44
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    data = out.getvalue()
    if art is None:
        _cache[key] = data
    return data


def site_card() -> bytes:
    return card(settings.station_name, [("Your own", INK), ("radio station", CORAL)],
                ["Original songs written and recorded", "for you, shaped by what you like."])


def invite_card(who: str, expires: str) -> bytes:
    who = " ".join((who or "").split())[:40]
    head = [("You're invited", INK)]
    sub = [(f"{who} invited you to {settings.station_name}." if who else f"Join {settings.station_name}."),
           (f"This invite expires {expires}." if expires else "Pick a name and a password to join.")]
    return card(settings.station_name, head, sub)


def song_card(title: str, detail: str, cover: pathlib.Path | None) -> bytes:
    art = None
    if cover and cover.is_file():
        try:
            art = Image.open(cover)
            art.load()
        except Exception:
            art = None
    return card(settings.station_name, [(title or "A song", INK)], [detail] if detail else [], art)


def meta(title: str, desc: str, url: str, image: str, alt: str | None = None, kind: str = "website") -> dict:
    alt = alt or title
    return {"og:type": kind, "og:site_name": settings.station_name, "og:title": title, "og:description": desc,
            "og:url": url, "og:image": image, "og:image:secure_url": image, "og:image:type": "image/png",
            "og:image:width": str(W), "og:image:height": str(H), "og:image:alt": alt,
            "twitter:card": "summary_large_image", "twitter:title": title, "twitter:description": desc,
            "twitter:image": image, "twitter:image:alt": alt}


def meta_html(m: dict) -> str:
    out = ""
    for k, v in m.items():
        attr = "name" if k.startswith("twitter:") else "property"
        out += f'<meta {attr}="{k}" content="{html.escape(str(v), quote=True)}">\n'
    return out
