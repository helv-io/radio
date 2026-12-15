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
    "dream pop": "dreamy analog film photograph, soft bloom, pastel haze",
    "ambient": "minimal atmospheric painting, vast calm space",
    "classical": "elegant oil painting, soft chiaroscuro",
    "orchestral": "epic painterly fantasy landscape, luminous light",
    "ost": "epic painterly fantasy landscape, luminous light",
    "rock": "bold analog film photograph, grain, warm contrast",
    "punk": "bold analog film photograph, grain, warm contrast",
    "hip hop": "warm analog film photograph, golden street light",
    "soul": "warm 1970s analog film photograph, rich grain",
    "r&b": "warm 1970s analog film photograph, rich grain",
    "pop": "bright editorial photograph, soft pastel light",
    "electronic": "abstract flowing light painting, soft gradients",
    "house": "abstract flowing light painting, soft gradients",
    "country": "golden-hour analog film photograph, open landscape",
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
             "high detail, square artwork"]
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
    """Worker output (768 px) -> the PNG (1000 px by default) audio.py embeds and serves."""
    img = Image.open(io.BytesIO(png)).convert("RGB")
    size = int(tuning.get("cover_px"))
    if img.size != (size, size):
        img = img.resize((size, size), Image.LANCZOS).filter(ImageFilter.UnsharpMask(radius=1.2, percent=40, threshold=2))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
