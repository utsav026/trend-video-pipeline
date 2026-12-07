from __future__ import annotations

import struct

from trend_pipeline.render import validator


def good_info(**over) -> dict:
    v = {"codec_type": "video", "codec_name": "h264", "profile": "High", "width": 1080,
         "height": 1920, "avg_frame_rate": "30/1", "pix_fmt": "yuv420p",
         "field_order": "progressive"}
    a = {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}
    v.update(over.pop("video", {}))
    a.update(over.pop("audio", {}))
    info = {"streams": [v, a], "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                                          "duration": "38.2"}}
    info["format"].update(over)
    return info


GOOD_ATOMS = ["ftyp", "moov", "free", "mdat"]


def failed(report) -> set[str]:
    return {c.name for c in report.failures()}


def test_compliant_video_passes():
    r = validator.evaluate(good_info(), 5_000_000, GOOD_ATOMS, (-22.0, -3.0))
    assert r.ok, r.failures()


def test_wrong_resolution_and_fps_fail():
    r = validator.evaluate(good_info(video={"width": 1920, "height": 1080,
                                            "avg_frame_rate": "25/1"}),
                           1, GOOD_ATOMS, None)
    assert failed(r) == {"resolution", "framerate"}


def test_duration_bounds():
    assert "duration" in failed(validator.evaluate(good_info(duration="4.9"), 1, GOOD_ATOMS, None))
    assert "duration" in failed(validator.evaluate(good_info(duration="61"), 1, GOOD_ATOMS, None))
    assert validator.evaluate(good_info(duration="60"), 1, GOOD_ATOMS, None).ok


def test_file_size_limit():
    r = validator.evaluate(good_info(), 100 * 1024 * 1024, GOOD_ATOMS, None)
    assert failed(r) == {"file_size"}


def test_faststart_requires_moov_before_mdat():
    r = validator.evaluate(good_info(), 1, ["ftyp", "mdat", "moov"], None)
    assert failed(r) == {"faststart"}


def test_codec_and_audio_checks():
    r = validator.evaluate(
        good_info(video={"profile": "Main", "pix_fmt": "yuv444p"},
                  audio={"sample_rate": "44100", "channels": 1, "codec_name": "mp3"}),
        1, GOOD_ATOMS, None)
    assert failed(r) == {"profile", "pixel_format", "sample_rate", "channels", "audio_codec"}


def test_missing_streams_fail():
    info = good_info()
    info["streams"] = []
    assert {"video_stream", "audio_stream"} <= failed(validator.evaluate(info, 1, GOOD_ATOMS, None))


def test_silent_or_clipping_audio_fails():
    assert "audio_level" in failed(validator.evaluate(good_info(), 1, GOOD_ATOMS, (-60.0, -40.0)))
    assert "audio_level" in failed(validator.evaluate(good_info(), 1, GOOD_ATOMS, (-15.0, 0.5)))


def test_top_level_atoms_parses_boxes(tmp_path):
    p = tmp_path / "x.mp4"

    def box(kind: bytes, payload: bytes = b"") -> bytes:
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    p.write_bytes(box(b"ftyp", b"isom") + box(b"moov", b"x" * 20) + box(b"mdat", b"y" * 100))
    assert validator.top_level_atoms(p) == ["ftyp", "moov", "mdat"]
