from __future__ import annotations

from trend_pipeline.media.broll import ClipOption, best_file, parse_pixabay


def opt(w: int, h: int) -> ClipOption:
    return ClipOption("pexels", "1", f"https://x/{w}x{h}.mp4", w, h, 10.0)


def test_prefers_smallest_full_hd_portrait():
    assert best_file([opt(2160, 3840), opt(1080, 1920), opt(720, 1280)]).width == 1080


def test_falls_back_to_largest_small_portrait():
    assert (best_file([opt(720, 1280), opt(540, 960)]).width, ) == (720,)


def test_landscape_only_used_when_no_portrait():
    assert best_file([opt(1920, 1080), opt(1280, 720)]).width == 1920
    assert best_file([opt(1920, 1080), opt(720, 1280)]).width == 720
    assert best_file([opt(1280, 720)]) is None


def test_parse_pixabay_landscape_hits():
    payload = {"hits": [{"id": 5, "duration": 12, "videos": {
        "large": {"url": "https://cdn/l.mp4", "width": 1920, "height": 1080},
        "small": {"url": "https://cdn/s.mp4", "width": 960, "height": 540}}}]}
    [clip] = parse_pixabay(payload)
    assert clip.url == "https://cdn/l.mp4" and clip.provider == "pixabay"
