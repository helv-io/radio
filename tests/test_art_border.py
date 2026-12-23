"""Cover-art border guard and full-bleed art prompts."""
import io
import pathlib
import random
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw

from app import art

S = 1000


def _scene(seed=1, dark=False):
    """A busy full-bleed picture: gradients plus random shapes, so edges are not uniform."""
    rnd = random.Random(seed)
    img = Image.new("RGB", (S, S))
    px = img.load()
    base = 20 if dark else 90
    for y in range(S):
        for x in range(0, S, 4):
            v = base + int(70 * y / S) + rnd.randrange(0, 25)
            for k in range(4):
                px[x + k, y] = (v + 30, v + 10, v) if not dark else (v // 2, v // 2, v)
    d = ImageDraw.Draw(img)
    for _ in range(60):
        x, y = rnd.randrange(S), rnd.randrange(S)
        r = rnd.randrange(20, 120)
        c = tuple(rnd.randrange(40, 255) for _ in range(3)) if not dark else tuple(rnd.randrange(0, 90) for _ in range(3))
        d.ellipse((x - r, y - r, x + r, y + r), fill=c)
    return img


def _film_gate(scene, borders, colour=(4, 3, 5), radius=40):
    """Paste the scene inside a film-gate frame with rounded inner corners."""
    top, bottom, left, right = borders
    img = Image.new("RGB", (S, S), colour)
    inner = scene.crop((left, top, S - right, S - bottom))
    mask = Image.new("L", inner.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, inner.size[0] - 1, inner.size[1] - 1), radius=radius, fill=255)
    img.paste(inner, (left, top), mask)
    return img


def _png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _edge_dark_fraction(img, depth=2):
    g = img.convert("L")
    w, h = g.size
    px = g.load()
    vals = []
    for k in range(depth):
        vals += [px[x, k] for x in range(w)] + [px[x, h - 1 - k] for x in range(w)]
        vals += [px[k, y] for y in range(h)] + [px[w - 1 - k, y] for y in range(h)]
    return sum(v < 30 for v in vals) / len(vals)


def _corners(img, size=4):
    g = img.convert("L")
    w, h = g.size
    return [sum(g.crop(b).tobytes()) / (size * size) for b in
            ((0, 0, size, size), (w - size, 0, w, size), (0, h - size, size, h), (w - size, h - size, w, h))]


def test_film_gate_with_rounded_dark_corners_is_trimmed():
    img = _film_gate(_scene(), (8, 20, 14, 13))
    assert art.border_insets(img) is not None
    assert min(_corners(img)) < 30
    out = art.trim_borders(img)
    assert out.size == (S, S) and out.mode == "RGB"
    assert min(_corners(out)) > 40, _corners(out)
    assert _edge_dark_fraction(out) < 0.2
    assert art.border_insets(out) is None


def test_rounded_corners_trimmed_when_straight_edges_are_thin():
    # Like a gate whose straight edges are only a couple of pixels but whose corners are rounded and dark.
    img = _film_gate(_scene(3), (2, 3, 2, 2), radius=60)
    out = art.trim_borders(img)
    assert min(_corners(out)) > 40, _corners(out)


def test_white_matte_border_is_trimmed():
    scene = _scene(5)
    img = Image.new("RGB", (S, S), (250, 250, 248))
    img.paste(scene.crop((40, 40, S - 40, S - 40)), (40, 40))
    assert art.border_insets(img) is not None
    out = art.trim_borders(img)
    assert out.size == (S, S)
    assert min(_corners(out)) < 235
    assert art.border_insets(out) is None


def test_double_border_light_matte_around_dark_gate_is_trimmed():
    gate = _film_gate(_scene(7), (14, 14, 14, 14))
    img = Image.new("RGB", (S, S), (248, 247, 240))
    img.paste(gate.resize((S - 32, S - 32), Image.LANCZOS), (16, 16))
    out = art.trim_borders(img)
    assert art.border_insets(out) is None
    assert min(_corners(out)) > 40


def test_clean_full_bleed_image_is_unchanged():
    img = _scene(9)
    assert art.border_insets(img) is None
    assert art.trim_borders(img) is img


def test_dark_night_scene_is_not_over_cropped():
    rnd = random.Random(11)
    img = Image.new("RGB", (S, S), (6, 7, 14))
    d = ImageDraw.Draw(img)
    for _ in range(400):   # stars reaching the edges
        x, y = rnd.randrange(S), rnd.randrange(S)
        d.point((x, y), fill=(230, 230, 220))
    d.ellipse((300, 600, 700, 1000), fill=(30, 40, 60))
    assert art.border_insets(img) is None
    assert art.trim_borders(img) is img
    # a dark scene with a bright middle and dark, non-uniform edges
    img2 = _scene(13, dark=True)
    assert art.trim_borders(img2) is img2


def test_thick_dark_surround_is_left_alone():
    # Dark margins thicker than the 8% cap are treated as part of the picture.
    img = _film_gate(_scene(15), (140, 140, 140, 140), radius=10)
    assert art.border_insets(img) is None


def test_normalize_trims_border_and_returns_saved_size():
    img = _film_gate(_scene(17), (10, 18, 15, 12)).resize((768, 768), Image.LANCZOS)
    out = Image.open(io.BytesIO(art.normalize(_png(img))))
    assert out.mode == "RGB" and out.size[0] == out.size[1]
    assert min(_corners(out)) > 40
    assert art.border_insets(out) is None


def test_art_prompts_ask_for_full_bleed_not_film_frames():
    for genre in ("rock", "punk", "soul", "r&b", "hip hop", "country", "dream pop", "jazz", ""):
        p = art.prompt({"genre": genre, "title": "t"}, "a quiet road").lower()
        assert "analog film" not in p and "square artwork" not in p and "polaroid" not in p, p
        assert "no border, no frame" in p and "full-bleed" in p, p
    assert "warm contrast" in art.style("Southern Rock")
    assert "1970s" in art.style("Neo-Soul")
