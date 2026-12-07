"""Deterministic 1080x1920 graphic cards rendered with Pillow.

Content stays inside the short-form safe zone: below the top 15 %, above the caption
band (captions sit ~1100-1320 px) and away from the right 15 % icon rail.
"""

from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from trend_pipeline.config import Brand, resolve_asset

W, H = 1080, 1920
SAFE_LEFT, SAFE_RIGHT = 90, int(W * 0.85) - 10  # right 15 % reserved
SAFE_TOP = int(H * 0.15) + 40
TEXT_W = SAFE_RIGHT - SAFE_LEFT


def hex_rgb(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def gradient(top: str, bottom: str) -> Image.Image:
    t, b = hex_rgb(top), hex_rgb(bottom)
    col = Image.new("RGB", (1, H))
    for y in range(H):
        f = y / (H - 1)
        col.putpixel((0, y), tuple(round(t[i] + (b[i] - t[i]) * f) for i in range(3)))
    return col.resize((W, H))


def load_font(brand: Brand, size: int, weight: str = "Bold") -> ImageFont.FreeTypeFont:
    base = resolve_asset(brand.font)
    candidates = [base.with_name(base.name.replace("Bold", weight)), base]
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size)
    for fallback in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(fallback, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=font) <= max_w or not line:
                line = trial
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
    return lines


def fit_text(draw, text: str, brand: Brand, max_w: int, max_h: int, start: int, minimum: int,
             max_lines: int, weight: str = "ExtraBold", spacing: float = 1.1):
    """Largest font size where wrapped ``text`` fits the box. Returns (font, lines, line_h)."""
    size = start
    while True:
        font = load_font(brand, size, weight)
        lines = wrap(draw, text, font, max_w)
        line_h = round(size * spacing)
        if (len(lines) <= max_lines and len(lines) * line_h <= max_h) or size <= minimum:
            return font, lines[:max_lines], line_h
        size -= 6


def _ellipsize(lines: list[str], full_text: str) -> list[str]:
    if lines and " ".join(lines).split() != full_text.split():
        lines[-1] = lines[-1].rstrip(" ,.;:") + "…"
    return lines


def first_sentence(text: str, max_words: int = 22) -> str:
    sentence = re.split(r"(?<=[.!?])\s+", text.strip())[0]
    words = sentence.split()
    return " ".join(words[:max_words]) + ("…" if len(words) > max_words else "")


def render_card(
    out_path: Path,
    callout: str,
    brand: Brand,
    secondary: str = "",
    badge: str | None = None,
    callout_lines: int = 3,
) -> Path:
    """Gradient background, accent badge, big central callout, secondary explanation."""
    img = gradient(brand.background_top, brand.background_bottom)
    draw = ImageDraw.Draw(img)
    accent = hex_rgb(brand.primary_color)

    # Subtle accent glow behind the callout for depth.
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((W * 0.05, H * 0.27, W * 0.85, H * 0.52), fill=(*hex_rgb(brand.secondary_color), 34))
    glow = glow.filter(ImageFilter.GaussianBlur(90))
    img.paste(glow, (0, 0), glow)

    # Badge (brand / source) — top-left of the safe zone.
    badge_text = (badge or brand.name).upper()
    bfont = load_font(brand, 38, "Bold")
    bw = draw.textlength(badge_text, font=bfont)
    bx, by = SAFE_LEFT, SAFE_TOP
    draw.rounded_rectangle((bx, by, bx + bw + 56, by + 72), radius=36, fill=accent)
    draw.text((bx + 28, by + 36), badge_text, font=bfont, fill=hex_rgb(brand.background_top),
              anchor="lm")

    # Accent rule
    draw.rectangle((SAFE_LEFT, by + 120, SAFE_LEFT + 120, by + 132), fill=accent)

    # Callout: centred in the 520-940 px band.
    callout = callout.strip() or brand.name
    box_h = 420 if callout_lines <= 3 else 620
    cfont, clines, clh = fit_text(draw, callout, brand, TEXT_W, box_h, start=200, minimum=64,
                                  max_lines=callout_lines)
    clines = _ellipsize(clines, callout)
    block_h = len(clines) * clh
    y = 520 + (box_h - block_h) // 2
    for line in clines:
        draw.text((SAFE_LEFT, y), line, font=cfont, fill=(255, 255, 255))
        y += clh

    # Secondary explanatory text below the callout, above the caption band.
    if secondary.strip():
        sfont, slines, slh = fit_text(draw, secondary, brand, TEXT_W, 150, start=46, minimum=34,
                                      max_lines=3, weight="SemiBold", spacing=1.3)
        slines = _ellipsize(slines, secondary)
        y = max(y + 40, 960)
        for line in slines:
            draw.text((SAFE_LEFT, y), line, font=sfont, fill=(203, 213, 225))
            y += slh

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() in (".jpg", ".jpeg"):
        img.save(out_path, quality=92)
    else:
        img.save(out_path)
    return out_path
