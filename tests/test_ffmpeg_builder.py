from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from trend_pipeline.models import WordTiming
from trend_pipeline.render import ffmpeg_builder as fb


def arg(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_video_segment_scales_crops_and_loops():
    cmd = fb.segment_cmd(fb.SceneVisual("video", Path("clip.mp4"), 7.25), Path("out.mp4"))
    assert cmd[:3] == ["-stream_loop", "-1", "-i"]
    assert arg(cmd, "-t") == "7.250"
    vf = arg(cmd, "-vf")
    assert "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" in vf
    assert "fps=30" in vf and "format=yuv420p" in vf
    assert "-an" in cmd


def test_image_segment_uses_zoompan_with_exact_frames():
    cmd = fb.segment_cmd(fb.SceneVisual("image", Path("card.png"), 4.0), Path("out.mp4"))
    vf = arg(cmd, "-vf")
    assert "zoompan=" in vf and ":d=120" in vf and "s=1080x1920" in vf
    assert arg(cmd, "-frames:v") == "120"
    assert "-loop" not in cmd  # a looped image input would multiply zoompan frames


def test_concat_list_uses_absolute_quoted_paths(tmp_path):
    listing = fb.concat_list([tmp_path / "a.mp4", tmp_path / "b.mp4"])
    lines = listing.strip().splitlines()
    assert lines == [f"file '{(tmp_path / 'a.mp4').as_posix()}'",
                     f"file '{(tmp_path / 'b.mp4').as_posix()}'"]


def test_speech_intervals_merge_small_gaps():
    words = [WordTiming(word="a", start_ms=0, end_ms=400),
             WordTiming(word="b", start_ms=500, end_ms=900),
             WordTiming(word="c", start_ms=3000, end_ms=3500)]
    assert fb.speech_intervals(words) == [(0.0, 0.9), (3.0, 3.5)]


def test_ducking_expression_levels():
    expr = fb.ducking_expr([(0.0, 1.5), (2.0, 3.0)], duck_db=-20)
    assert expr == "if(between(t,0.000,1.500)+between(t,2.000,3.000),0.1000,0.3162)"
    assert fb.ducking_expr([], duck_db=-20) == "0.3162"


def test_final_cmd_with_music_ducks_and_burns_subtitles(tmp_path):
    words = [WordTiming(word="hi", start_ms=0, end_ms=500)]
    cmd = fb.final_cmd(Path("v.mp4"), Path("vo.wav"), Path("captions.ass"), Path("out.mp4"),
                       30.0, words, music=Path("m.mp3"), duck_db=-20, fonts_dir=Path("/f"))
    graph = arg(cmd, "-filter_complex")
    assert "[0:v]ass=captions.ass:fontsdir=/f" in graph
    assert "volume='if(between(t,0.000,0.500),0.1000,0.3162)':eval=frame" in graph
    assert "amix=inputs=2:duration=first:normalize=0" in graph
    assert cmd[cmd.index("m.mp3") - 3: cmd.index("m.mp3")] == ["-stream_loop", "-1", "-i"]
    # delivery spec
    for flag, value in [("-c:v", "libx264"), ("-profile:v", "high"), ("-level:v", "4.2"),
                        ("-pix_fmt", "yuv420p"), ("-g", "60"), ("-r", "30"), ("-c:a", "aac"),
                        ("-b:a", "128k"), ("-ar", "48000"), ("-ac", "2"),
                        ("-movflags", "+faststart"), ("-t", "30.000")]:
        assert arg(cmd, flag) == value, flag
    assert "+cgop" in cmd


def test_final_cmd_without_music_maps_voice_only():
    cmd = fb.final_cmd(Path("v.mp4"), Path("vo.wav"), Path("c.ass"), Path("o.mp4"), 10.0, [])
    graph = arg(cmd, "-filter_complex")
    assert "amix" not in graph and "[2:a]" not in graph
    assert cmd.count("-i") == 2


def test_escape_filter_path():
    assert fb.escape_filter_path("C:/x/it's,a[b].ass") == "C\\:/x/it\\'s\\,a\\[b\\].ass"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_compose_renders_valid_short(tmp_path, niche):
    """Real FFmpeg render from a card + synthetic voice; validates delivery spec."""
    from trend_pipeline.ffmpeg import run_ffmpeg
    from trend_pipeline.media import captions, cards
    from trend_pipeline.render import validator

    card = cards.render_card(tmp_path / "card.png", "42%", niche.brand, "Secondary text")
    voice = tmp_path / "vo.wav"
    run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-ar", "48000",
                "-ac", "2", str(voice)])
    music = tmp_path / "bed.mp3"
    run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=110:duration=2", str(music)])
    words = [WordTiming(word=f"w{i}", start_ms=i * 400, end_ms=i * 400 + 350) for i in range(14)]
    ass = captions.write_ass(tmp_path / "captions.ass", words)
    out = fb.compose([fb.SceneVisual("image", card, 3.0), fb.SceneVisual("image", card, 3.0)],
                     voice, ass, words, tmp_path / "video.mp4", tmp_path / "work", music=music)

    report = validator.validate(out)
    assert report.ok, report.failures()
    assert {c.name for c in report.checks} >= {"resolution", "framerate", "faststart",
                                               "audio_level", "duration"}
