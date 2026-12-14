"""Generate PWA icons (run once; output is committed). python tools/make_icons.py"""
import math
import pathlib

from PIL import Image, ImageDraw, ImageFilter

OUT = pathlib.Path(__file__).resolve().parent.parent / "app/static/icons"
OUT.mkdir(parents=True, exist_ok=True)
A, B = (240, 112, 86), (247, 183, 110)   # coral -> apricot


def gradient(size):
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            t = (x * 0.45 + y * 0.55) / size
            px[x, y] = tuple(int(A[i] + (B[i] - A[i]) * t) for i in range(3))
    # soft light bloom top-left
    glow = Image.new("L", (size, size), 0)
    ImageDraw.Draw(glow).ellipse([-size * .3, -size * .35, size * .75, size * .6], fill=90)
    glow = glow.filter(ImageFilter.GaussianBlur(size / 6))
    img = Image.composite(Image.new("RGB", (size, size), (255, 240, 225)), img, glow)
    return img


def symbol(img, scale):
    s = img.size[0]
    S = 4  # supersample
    layer = Image.new("L", (s * S, s * S), 0)
    d = ImageDraw.Draw(layer)
    c = s * S / 2
    r0 = s * S * 0.075 * scale
    d.ellipse([c - r0, c - r0, c + r0, c + r0], fill=255)
    w = int(s * S * 0.052 * scale)
    for k, rad in enumerate((0.19, 0.31)):
        R = s * S * rad * scale
        for a0 in (-45, 135):
            d.arc([c - R, c - R, c + R, c + R], a0, a0 + 90, fill=255, width=w)
    # round caps
    for rad in (0.19, 0.31):
        R = s * S * rad * scale - w / 2
        for ang in (-45, 45, 135, 225):
            x, y = c + R * math.cos(math.radians(ang)), c + R * math.sin(math.radians(ang))
            d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=255)
    layer = layer.resize((s, s), Image.LANCZOS)
    img.paste(Image.new("RGB", img.size, (255, 251, 246)), (0, 0), layer)
    return img


def rounded(img, radius):
    m = Image.new("L", img.size, 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, img.size[0] - 1, img.size[1] - 1], radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), m)
    return out


for size in (192, 512):
    rounded(symbol(gradient(size), 1.0), int(size * 0.23)).save(OUT / f"icon-{size}.png")
    symbol(gradient(size), 0.78).save(OUT / f"maskable-{size}.png")
symbol(gradient(180), 0.9).save(OUT / "apple-touch-icon.png")
rounded(symbol(gradient(64), 1.0), 14).save(OUT / "favicon-64.png")
# placeholder cover before the first song
ph = Image.new("RGB", (800, 800), (246, 228, 212))
d = ImageDraw.Draw(ph)
for i, (col, r, x, y) in enumerate([((245, 175, 140), 300, 250, 260), ((248, 206, 160), 260, 560, 520), ((236, 150, 140), 200, 600, 200)]):
    d.ellipse([x - r, y - r, x + r, y + r], fill=col)
ph = ph.filter(ImageFilter.GaussianBlur(90))
ph.save(OUT / "placeholder.png", optimize=True)
print("icons written to", OUT)
