"""Album art: Maestro's visual idea for a song -> a text-to-image prompt for the GPU worker.

A render_art worker paints it (SDXL-Turbo; on the CPU worker through diffusers, see helv-io/radio-worker), in parallel
with the audio render.
This module only writes prompts and normalises the result; it never blocks a song: any failure falls
back to the procedural cover in audio.cover_png().
"""
from __future__ import annotations

import io
import random
import re

from PIL import Image, ImageFilter

from . import tuning

ENGINE = "SDXL-Turbo (stable-diffusion.cpp)"
SIZE = 1000          # default of the saved-cover dial on /dev (tuning.py): what audio.py embeds and serves

# Words that make SDXL paint lettering onto the image: never put them in a prompt.
_TEXTY = ("album cover", "cover art", "poster", "title", "logo", "typography", "lettering", "text", "words",
          "sign", "label", "magazine", "book cover", "record sleeve")

_PALETTE = [  # hue band -> palette words (kept warm and tasteful)
    (15, "warm terracotta, blush and cream"), (40, "amber, apricot and honey gold"),
    (65, "soft butter yellow and sage"), (100, "olive, moss and warm linen"),
    (150, "muted jade, eucalyptus and sand"), (190, "soft teal, seafoam and warm sand"),
    (225, "dusky blue, slate and peach"), (260, "twilight indigo, lavender and rose gold"),
    (300, "mauve, plum and soft pink"), (335, "rose, coral and cream"), (360, "warm terracotta, blush and cream"),
]

# "analog film photograph" made the image model paint a medium-format film-gate border (a dark or light
# frame with rounded corners) into the picture, which clashes with phone lock screens. Ask for
# full-bleed photography instead.
FULL_BLEED = "full-bleed edge-to-edge composition, no border, no frame"

_STYLES = {  # genre keyword -> rendering style
    "chiptune": "cozy pixel-art inspired painting, soft retro glow",
    "8-bit": "cozy pixel-art inspired painting, soft retro glow",
    "synthwave": "retro-futurist airbrush painting, soft neon haze",
    "lo-fi": "cozy anime-inspired painted illustration, soft grain",
    "lofi": "cozy anime-inspired painted illustration, soft grain",
    "jazz": "moody painterly illustration, smoky warm light",
    "bossa": "sun-washed gouache illustration, mid-century travel art",
    "folk": "soft watercolor and gouache illustration, natural textures",
    "acoustic": "soft watercolor and gouache illustration, natural textures",
    "dream pop": f"dreamy 35mm photography, soft bloom, pastel haze, {FULL_BLEED}",
    "ambient": "minimal atmospheric painting, vast calm space",
    "classical": "elegant oil painting, soft chiaroscuro",
    "orchestral": "epic painterly fantasy landscape, luminous light",
    "ost": "epic painterly fantasy landscape, luminous light",
    "rock": f"bold 35mm photography, natural film grain, warm contrast, {FULL_BLEED}",
    "punk": f"bold 35mm photography, natural film grain, warm contrast, {FULL_BLEED}",
    "hip hop": f"warm 35mm photography, golden street light, natural film grain, {FULL_BLEED}",
    "soul": f"warm 1970s 35mm photography, rich natural film grain, {FULL_BLEED}",
    "r&b": f"warm 1970s 35mm photography, rich natural film grain, {FULL_BLEED}",
    "pop": "bright editorial photograph, soft pastel light",
    "electronic": "abstract flowing light painting, soft gradients",
    "house": "abstract flowing light painting, soft gradients",
    "country": f"golden-hour 35mm photography, open landscape, natural film grain, {FULL_BLEED}",
    "latin": "vibrant sunlit gouache illustration",
}
DEFAULT_STYLE = "painterly illustration, soft natural light"


def palette(hue: int | None) -> str:
    h = int(hue or 0) % 360
    return next(p for top, p in _PALETTE if h <= top)


def style(genre: str) -> str:
    g = (genre or "").lower()
    for k, v in _STYLES.items():
        if k in g:
            return v
    return DEFAULT_STYLE


def clean_scene(scene: str) -> str:
    s = " ".join((scene or "").replace('"', "").split())
    s = re.sub(r"\b(" + "|".join(re.escape(w) for w in _TEXTY) + r")s?\b", "", s, flags=re.I)
    s = re.sub(r"\s+([,.;])", r"\1", re.sub(r"\s{2,}", " ", s))
    return s.strip(" ,.;")[:400]


def prompt(t: dict, scene: str = "") -> str:
    """The final text-to-image prompt. No 'album cover' wording (it invites lettering)."""
    scene = clean_scene(scene) or default_scene(t)
    mood = (t.get("mood") or "").strip()
    parts = [scene, style(t.get("genre") or ""), f"{palette(t.get('hue'))} palette",
             f"{mood} atmosphere" if mood else "", "cohesive tasteful composition, gentle depth of field",
             "high detail, full-bleed edge-to-edge image, no border, no frame"]
    return ", ".join(p for p in parts if p)


def default_scene(t: dict) -> str:
    """No idea from Maestro (fallback songs, older tracks): a quiet, evocative still life from the title."""
    title = (t.get("title") or "").strip()
    return random.Random(title).choice([
        f"a quiet evocative scene inspired by '{title}'",
        f"an atmospheric still life that feels like '{title}'",
        f"a dreamy landscape that captures '{title}'",
    ]).replace("'", "")


def scene_messages(t: dict) -> list[dict]:
    """Ask Maestro for a cover idea for an existing song (backfill)."""
    return [{"role": "system", "content": ART_RULES},
            {"role": "user", "content": f"Title: {t.get('title')}\nGenre: {t.get('genre')}\nMood: {t.get('mood')}\n"
                                        f"Sound: {(t.get('caption') or '')[:600]}\n"
                                        f"Lyrics excerpt: {(t.get('lyrics') or '')[:600]}\n\n"
                                        'Reply as JSON: {"art": "..."}'}]


ART_RULES = """You are Maestro, a radio station's music director, briefing an illustrator on one song's artwork.
Describe ONE concrete, evocative image in 15-40 words: the subject, the setting, the light and the colours.
Warm, inviting and tasteful, like a beautiful indie record sleeve. Prefer places, objects, nature, light,
animals or small distant figures; no close-up faces. Never ask for text, letters, titles, logos, signs or
instruments-on-a-plain-background clichés. No artist or brand names."""


def normalize(png: bytes) -> bytes:
    """Worker output (768 px) -> the PNG (1000 px by default) audio.py embeds and serves.

    Any thin uniform border the model painted in (film gate, matte) is trimmed first."""
    img = trim_borders(Image.open(io.BytesIO(png)).convert("RGB"))
    size = int(tuning.get("cover_px"))
    if img.size != (size, size):
        img = img.resize((size, size), Image.LANCZOS).filter(ImageFilter.UnsharpMask(radius=1.2, percent=40, threshold=2))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---- border guard ------------------------------------------------------------------------------
# Image models sometimes paint a thin uniform border into a cover: a dark or light film-gate frame
# with rounded inner corners, or a white matte. It is baked into the pixels, so trim it here.

MAX_BORDER_FRAC = 0.08   # never crop more than this share of a side: protects dark night scenes
_BORDER_SAFETY = 3       # extra px past the detected edge, covers anti-aliasing and rounded corners
_DARK_MAX = 45           # a border tone is dark at or below this luminance...
_LIGHT_MIN = 212         # ...or light at or above this one
_TOL = 24                # a border line is uniform when most pixels are within this of its tone
_UNIFORM = 0.80
_JUMP = 22               # the picture just inside the border must differ from the border tone by this
_MAX_GAP = 2             # tolerate this many non-uniform lines inside a border (dust, sprocket holes)
_SIDES = ("top", "bottom", "left", "right")
_CORNERS = ("tl", "tr", "bl", "br")


def _median(vals: list[int]) -> float:
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _tone(vals: list[int]) -> tuple[float, float]:
    m = _median(vals)
    return m, sum(1 for v in vals if abs(v - m) <= _TOL) / len(vals)


class _Lines:
    """Luminance lines parallel to each edge, sampled across the middle 75% (away from corners)."""

    def __init__(self, img: Image.Image):
        self.lum = img.convert("L")
        self.w, self.h = self.lum.size
        self.px = self.lum.load()

    def side(self, side: str, depth: int) -> list[int]:
        w, h, px = self.w, self.h, self.px
        if side == "top":
            return [px[x, depth] for x in range(w // 8, w - w // 8)]
        if side == "bottom":
            return [px[x, h - 1 - depth] for x in range(w // 8, w - w // 8)]
        if side == "left":
            return [px[depth, y] for y in range(h // 8, h - h // 8)]
        return [px[w - 1 - depth, y] for y in range(h // 8, h - h // 8)]

    def edge_tone(self, side: str) -> tuple[float, float]:
        return _tone(self.side(side, 0) + self.side(side, 1))

    def corner_tone(self, corner: str, size: int = 6) -> tuple[float, float]:
        x0 = 0 if corner in ("tl", "bl") else self.w - size
        y0 = 0 if corner in ("tl", "tr") else self.h - size
        return _tone([self.px[x0 + i, y0 + j] for i in range(size) for j in range(size)])


def _matches(tone: tuple[float, float], ref: float, kind: str, min_uniform: float = 0.85) -> bool:
    m, uni = tone
    if uni < min_uniform or abs(m - ref) > 30:
        return False
    return (kind == "dark" and m <= 60) or (kind == "light" and m >= 200)


def _border_like(vals: list[int], ref: float, kind: str) -> bool:
    m = _median(vals)
    if abs(m - ref) > _TOL:
        return False
    if (kind == "dark" and m > _DARK_MAX + 10) or (kind == "light" and m < _LIGHT_MIN - 10):
        return False
    return sum(1 for v in vals if abs(v - ref) <= _TOL) / len(vals) >= _UNIFORM


def _side_border(lines: _Lines, side: str, limit: int) -> tuple[int, str | None]:
    """Width of a uniform dark/light strip along one side, or (0, None)."""
    ref = _median([_median(lines.side(side, d)) for d in range(3)])
    kind = "dark" if ref <= _DARK_MAX else "light" if ref >= _LIGHT_MIN else None
    if kind is None:
        return 0, None
    depth = gap = d = 0
    while d < limit + _MAX_GAP + 1:
        if _border_like(lines.side(side, d), ref, kind):
            depth, gap = d + 1, 0
        else:
            gap += 1
            if gap > _MAX_GAP:
                break
        d += 1
    if depth == 0 or depth > limit:
        return 0, None   # no strip, or a strip too thick to be a border (a dark scene)
    span = min(lines.w, lines.h)
    inside = [_median(lines.side(side, depth + k)) for k in range(2, 8) if depth + k < span]
    if not inside:
        return 0, None
    inner = _median(inside)
    if (kind == "dark" and inner - ref < _JUMP) or (kind == "light" and ref - inner < _JUMP):
        return 0, None   # the edge fades into similar content: not a border
    return depth, kind


def _border_scan(img: Image.Image):
    """Pixels to crop from each side to remove a thin uniform border, or None if there is none.

    A border must show on at least three sides. Two sides are enough only when they are adjacent,
    the outer edges and corners carry the border tone (rounded film-gate corners stay dark even
    where the straight edge is thin or blends into dark content), and the strip is at least 3 px.
    """
    lines = _Lines(img)
    limit = int(min(img.size) * MAX_BORDER_FRAC)
    det = {s: _side_border(lines, s, limit) for s in _SIDES}
    found = {s: v for s, v in det.items() if v[0] > 0}
    if len(found) < 2:
        return None
    kinds = [v[1] for v in found.values()]
    kind = max(set(kinds), key=kinds.count)
    found = {s: v for s, v in found.items() if v[1] == kind}
    if len(found) < 2:
        return None
    ref = _median([_median(lines.side(s, 0)) for s in found])
    edges_ok = sum(_matches(lines.edge_tone(s), ref, kind) for s in _SIDES)
    corners_ok = sum(_matches(lines.corner_tone(c), ref, kind, 0.8) for c in _CORNERS)
    if len(found) < 3:
        adjacent = {"top": ("left", "right"), "bottom": ("left", "right"),
                    "left": ("top", "bottom"), "right": ("top", "bottom")}
        a, b = found
        if not (b in adjacent[a] and max(v[0] for v in found.values()) >= 3
                and edges_ok >= 3 and corners_ok >= 3):
            return None
    typical = int(_median([v[0] for v in found.values()]))
    insets = {}
    for s in _SIDES:
        d = found[s][0] if s in found else 0
        if d == 0 and _matches(lines.edge_tone(s), ref, kind):
            d = typical   # this side's border blends into dark/light content: use the typical width
        insets[s] = min(limit, d + _BORDER_SAFETY) if d else 0
    if sum(1 for v in insets.values() if v) < 3:
        return None
    return insets, kind, ref


def border_insets(img: Image.Image) -> dict[str, int] | None:
    scan = _border_scan(img)
    return scan[0] if scan else None




def _clear_rounded_corners(img: Image.Image, kind: str, ref: float, limit: int) -> Image.Image:
    """Crop further while a rounded border corner still shows in a corner of the cropped image.

    A corner counts as leftover border only if it has the border tone but the middle of at least
    one adjacent edge does not, so dark picture corners in night scenes are left alone.
    limit is the largest extra crop (px) allowed on a side.
    """
    if img.size[0] != img.size[1] or limit <= 0:
        return img
    corner_sides = {"tl": ("top", "left"), "tr": ("top", "right"),
                    "bl": ("bottom", "left"), "br": ("bottom", "right")}
    extra = {s: 0 for s in _SIDES}
    for _ in range(limit):
        lines = _Lines(img)
        grew = False
        for c, (a, b) in corner_sides.items():
            if not _matches(lines.corner_tone(c, 3), ref, kind, 0.75):
                continue
            if _matches(lines.edge_tone(a), ref, kind) and _matches(lines.edge_tone(b), ref, kind):
                continue   # the whole edges carry the tone: picture content, not a corner cutout
            for s in (a, b):
                if extra[s] < limit:
                    extra[s] += 2
                    grew = True
        if not grew:
            break
        img = _crop_square(img, extra)
        extra = {s: 0 for s in _SIDES}
    return img


def _crop_square(img: Image.Image, ins: dict[str, int]) -> Image.Image:
    w, h = img.size
    x0, y0, x1, y1 = ins["left"], ins["top"], w - ins["right"], h - ins["bottom"]
    if w == h:   # keep it square without distorting: trim the longer side evenly
        side = min(x1 - x0, y1 - y0)
        x0 += (x1 - x0 - side) // 2
        y0 += (y1 - y0 - side) // 2
        x1, y1 = x0 + side, y0 + side
    return img.crop((x0, y0, x1, y1))


def trim_borders(img: Image.Image, passes: int = 3) -> Image.Image:
    """Remove thin uniform dark or light borders (film gate, matte) if the image has them.

    Some borders are double (a light matte around a dark gate), so detection repeats up to
    the given number of passes. Across all passes no side loses more than MAX_BORDER_FRAC of its
    length. A square image stays square and is scaled back to its original size with Lanczos.
    Images without a detected border are returned unchanged.
    """
    w0, h0 = img.size
    budget = int(min(w0, h0) * MAX_BORDER_FRAC)
    cur = img
    for _ in range(passes):
        scan = _border_scan(cur)
        if not scan:
            break
        ins, kind, ref = scan
        scale = min(w0, h0) / min(cur.size)
        if max(ins.values()) * scale > budget + 1:
            break
        nxt = _crop_square(cur, ins)
        budget -= max(ins.values()) * scale
        if budget > 1:
            cleared = _clear_rounded_corners(nxt, kind, ref, int(budget / (min(w0, h0) / min(nxt.size))))
            budget -= (min(nxt.size) - min(cleared.size)) / 2 * (min(w0, h0) / min(nxt.size))
            nxt = cleared
        cur = nxt
    if cur is img:
        return img
    if w0 == h0 and cur.size != (w0, h0):
        cur = cur.resize((w0, h0), Image.Resampling.LANCZOS)
    return cur
