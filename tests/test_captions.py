from __future__ import annotations

import re

import pytest

from trend_pipeline.media import captions, tts
from trend_pipeline.models import WordTiming


def words_from(spec: list[tuple[str, int, int]]) -> list[WordTiming]:
    return [WordTiming(word=w, start_ms=s, end_ms=e) for w, s, e in spec]


def evenly(n: int, step: int = 300, gap: int = 0) -> list[WordTiming]:
    return [WordTiming(word=f"w{i}", start_ms=i * step, end_ms=i * step + step - gap)
            for i in range(n)]


def dialogue_lines(ass: str) -> list[str]:
    return [line for line in ass.splitlines() if line.startswith("Dialogue:")]


# ------------------------------------------------------------------ helpers


def test_hex_to_ass_is_bgr_with_alpha():
    assert captions.hex_to_ass("#FACC15") == "&H0015CCFA"
    assert captions.hex_to_ass("#38BDF8") == "&H00F8BD38"
    assert captions.hex_to_ass("#FFFFFF", alpha=0x80) == "&H80FFFFFF"
    with pytest.raises(ValueError):
        captions.hex_to_ass("#FFF")


@pytest.mark.parametrize(
    ("ms", "expected"),
    [(0, "0:00:00.00"), (1234, "0:00:01.23"), (61_005, "0:01:01.01"), (3_600_000, "1:00:00.00")],
)
def test_ass_time(ms, expected):
    assert captions.ass_time(ms) == expected


@pytest.mark.parametrize("n", range(1, 40))
def test_split_sizes_prefers_3_or_4(n):
    sizes = captions._split_sizes(n)
    assert sum(sizes) == n
    if n >= 6:
        assert all(s in (3, 4) for s in sizes)


# ------------------------------------------------------------------ chunking


def test_chunks_are_3_to_4_words_in_continuous_speech():
    chunks = captions.chunk_words(evenly(23))
    assert sum(len(c) for c in chunks) == 23
    assert all(3 <= len(c) <= 4 for c in chunks)


def test_long_pause_forces_new_chunk():
    ws = words_from([("one", 0, 200), ("two", 200, 400), ("three", 400, 600),
                     ("four", 1500, 1700), ("five", 1700, 1900), ("six", 1900, 2100)])
    chunks = captions.chunk_words(ws)
    assert [[w.word for w in c] for c in chunks] == [["one", "two", "three"],
                                                     ["four", "five", "six"]]


# ------------------------------------------------------------------ alignment


def test_events_align_to_word_boundaries():
    ws = evenly(8, step=250)
    lines = dialogue_lines(captions.build_ass(ws))
    assert len(lines) == 2
    # first event starts at first word; last event ends at last word's end
    assert lines[0].split(",")[1] == "0:00:00.00"
    assert lines[-1].split(",")[2] == captions.ass_time(ws[-1].end_ms)
    # second event starts exactly when its first word starts
    assert lines[1].split(",")[1] == captions.ass_time(ws[4].start_ms)


def test_karaoke_durations_sum_to_event_length():
    ws = words_from([("Chips", 1000, 1350), ("are", 1400, 1500), ("getting", 1520, 1900),
                     ("cheaper", 1950, 2400)])
    line = captions.karaoke_line(ws)
    ks = [int(k) for k in re.findall(r"\\k(\d+)", line)]
    assert len(ks) == 4
    assert sum(ks) == round((2400 - 1000) / 10)
    assert ks[0] == 40  # 1000 -> next word start 1400 = 40 cs (gap absorbed)
    assert "CHIPS" in line and "CHEAPER" in line


def test_captions_hold_through_short_gaps_but_not_long_ones():
    ws = words_from([("a1", 0, 200), ("a2", 200, 400), ("a3", 400, 600),
                     ("b1", 700, 900), ("b2", 900, 1100), ("b3", 1100, 1300),
                     ("c1", 3000, 3200), ("c2", 3200, 3400), ("c3", 3400, 3600)])
    lines = dialogue_lines(captions.build_ass(ws))
    assert lines[0].split(",")[2] == captions.ass_time(700)    # held to next start
    assert lines[1].split(",")[2] == captions.ass_time(1300)   # long pause: not held


# ------------------------------------------------------------------ ASS validity


def test_build_ass_produces_valid_structure_and_safe_zone_style():
    ass = captions.build_ass(evenly(10), highlight_color="#38BDF8")
    for section in ("[Script Info]", "[V4+ Styles]", "[Events]"):
        assert section in ass
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass

    fmt = next(line for line in ass.splitlines() if line.startswith("Format: Name"))
    style = next(line for line in ass.splitlines() if line.startswith("Style: Caption"))
    fields = dict(zip([f.strip() for f in fmt[len("Format:"):].split(",")],
                      [v.strip() for v in style[len("Style:"):].split(",")], strict=True))
    assert fields["PrimaryColour"] == "&H00F8BD38"     # highlight after spoken
    assert fields["SecondaryColour"] == "&H00FFFFFF"   # white before spoken
    assert fields["Alignment"] == "2"
    assert 500 <= int(fields["MarginV"]) <= 700
    assert int(fields["MarginV"]) > 1920 * 0.20       # clear of bottom 20 %
    assert int(fields["MarginR"]) >= 1080 * 0.15      # clear of right 15 %
    assert int(fields["Outline"]) > 0

    event_fmt = [line for line in ass.splitlines() if line.startswith("Format: Layer")][0]
    n_fields = len(event_fmt.split(","))
    for line in dialogue_lines(ass):
        assert len(line.split(",", n_fields - 1)) == n_fields


def test_escape_braces_in_words():
    line = captions.karaoke_line(words_from([("{bad}", 0, 100)]))
    assert "{bad}" not in line and "(BAD)" in line


def test_empty_words_produce_header_only():
    assert dialogue_lines(captions.build_ass([])) == []


# ------------------------------------------------------------------ TTS timing helpers


def test_distribute_proportionally_covers_span_monotonically():
    ws = tts.distribute_proportionally("Hello big world, again!", 1000, 3000)
    assert [w.word for w in ws] == ["Hello", "big", "world,", "again!"]
    assert ws[0].start_ms == 1000 and ws[-1].end_ms == 3000
    assert all(a.end_ms <= b.start_ms + 1 for a, b in zip(ws, ws[1:], strict=False))
    assert (ws[0].end_ms - ws[0].start_ms) > (ws[1].end_ms - ws[1].start_ms)


def test_attach_punctuation_restores_source_tokens():
    raw = words_from([("AI's", 0, 100), ("costs", 100, 200), ("fell", 200, 300),
                      ("40", 300, 400), ("percent", 400, 500)])
    out = tts.attach_punctuation(raw, "AI's costs fell 40 percent.")
    assert [w.word for w in out] == ["AI's", "costs", "fell", "40", "percent."]
    assert [w.start_ms for w in out] == [0, 100, 200, 300, 400]


def test_alignment_to_words():
    chars = list("Hi you")
    starts = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    ends = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    ws = tts.alignment_to_words(chars, starts, ends)
    assert [(w.word, w.start_ms, w.end_ms) for w in ws] == [("Hi", 0, 200), ("you", 300, 600)]
