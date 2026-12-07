"""Word timings -> styled ASS subtitles with karaoke (\\k) word highlighting.

Layout (1080x1920): bottom-centre alignment lifted to MarginV=600 so captions sit in the
lower-middle of the frame, clear of the top 15 %, bottom 20 % and right 15 % UI zones.
With \\k, each word is drawn in SecondaryColour (white) until it is spoken, then switches
to PrimaryColour (the highlight colour) — the classic karaoke fill.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from trend_pipeline.models import WordTiming

PLAY_RES_X, PLAY_RES_Y = 1080, 1920
MARGIN_V = 600  # px from bottom: within the 500-700 band, above the bottom 20 % (384 px)
MARGIN_LR = 170  # right 15 % = 162 px is reserved for engagement icons; keep text centred
PAUSE_BREAK_MS = 350  # a silence this long always starts a new caption


def hex_to_ass(color: str, alpha: int = 0) -> str:
    """'#FACC15' -> '&H0015CCFA' (ASS is &HAABBGGRR)."""
    c = color.lstrip("#")
    if len(c) != 6:
        raise ValueError(f"Expected #RRGGBB colour, got {color!r}")
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(ms: int) -> str:
    """Milliseconds -> ASS 'H:MM:SS.cc' (centiseconds)."""
    cs = max(0, (ms + 5) // 10)  # round half up (round() is banker's rounding)
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _split_sizes(n: int) -> list[int]:
    """Split n words into groups of 3-4 where possible (1-2 only when n < 3; 5 -> 3+2)."""
    if n <= 4:
        return [n]
    if n == 5:
        return [3, 2]
    fours, rem = divmod(n, 4)
    # rem 0 -> all 4s; rem 1 -> two 4s become three 3s; rem 2 -> one 4 becomes two 3s;
    # rem 3 -> append a 3.
    if rem == 0:
        return [4] * fours
    if rem == 1:
        return [4] * (fours - 2) + [3, 3, 3]
    if rem == 2:
        return [4] * (fours - 1) + [3, 3]
    return [4] * fours + [3]


def chunk_words(words: list[WordTiming], pause_ms: int = PAUSE_BREAK_MS) -> list[list[WordTiming]]:
    """Group words into caption events of 3-4 words, never bridging a long pause."""
    runs: list[list[WordTiming]] = []
    for w in words:
        if runs and w.start_ms - runs[-1][-1].end_ms < pause_ms:
            runs[-1].append(w)
        else:
            runs.append([w])
    chunks: list[list[WordTiming]] = []
    for run in runs:
        i = 0
        for size in _split_sizes(len(run)):
            chunks.append(run[i : i + size])
            i += size
    return chunks


def _escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def karaoke_line(chunk: list[WordTiming]) -> str:
    """Build '{\\k35}WORD {\\k20}WORD' with durations in centiseconds.

    Each word's \\k spans from its start to the next word's start (so gaps are absorbed)
    and the centisecond values sum exactly to the event length.
    """
    start = chunk[0].start_ms
    parts = []
    elapsed_cs = 0
    for i, w in enumerate(chunk):
        boundary = chunk[i + 1].start_ms if i + 1 < len(chunk) else w.end_ms
        target_cs = round((boundary - start) / 10)
        dur = max(1, target_cs - elapsed_cs)
        elapsed_cs += dur
        parts.append(f"{{\\k{dur}}}{_escape(w.word.upper())}")
    return " ".join(parts)


def build_ass(
    words: Iterable[WordTiming],
    *,
    font_name: str = "Montserrat",
    font_size: int = 84,
    text_color: str = "#FFFFFF",
    highlight_color: str = "#FACC15",
) -> str:
    words = [w for w in words if w.word.strip()]
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {PLAY_RES_X}
PlayResY: {PLAY_RES_Y}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, \
Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, \
Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font_name},{font_size},{hex_to_ass(highlight_color)},{hex_to_ass(text_color)},\
&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,{MARGIN_LR},{MARGIN_LR},{MARGIN_V},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    chunks = chunk_words(words)
    for i, chunk in enumerate(chunks):
        start = chunk[0].start_ms
        end = chunk[-1].end_ms
        # Hold the caption until the next one starts if the gap is short (reduces flicker).
        if i + 1 < len(chunks):
            nxt = chunks[i + 1][0].start_ms
            if nxt - end < PAUSE_BREAK_MS:
                end = nxt
        lines.append(
            f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{karaoke_line(chunk)}"
        )
    return header + "\n".join(lines) + "\n"


def write_ass(path: Path, words: Iterable[WordTiming], **style) -> Path:
    path.write_text(build_ass(words, **style), encoding="utf-8")
    return path
