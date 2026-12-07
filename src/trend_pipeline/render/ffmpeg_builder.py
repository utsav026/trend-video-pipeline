"""FFmpeg composition: per-scene segments -> concat -> ducked music + burned captions.

Command builders are pure functions returning argv lists so the filter graphs can be
unit-tested without running FFmpeg.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from trend_pipeline.ffmpeg import run_ffmpeg
from trend_pipeline.models import WordTiming

log = logging.getLogger(__name__)

W, H, FPS = 1080, 1920, 30
SCALE_CROP = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
INTERMEDIATE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-r", str(FPS), "-an"]
FINAL_VIDEO = [
    "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2", "-pix_fmt", "yuv420p",
    "-r", str(FPS), "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-flags", "+cgop",
    "-preset", "medium", "-crf", "21", "-maxrate", "8M", "-bufsize", "16M",
]
FINAL_AUDIO = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
TAIL_SEC = 0.6  # silence after the last word so the video doesn't cut mid-breath
MUSIC_BED_DB = -10.0  # music level when nobody is speaking


@dataclass
class SceneVisual:
    kind: str  # "video" | "image"
    path: Path
    duration: float  # seconds


def escape_filter_path(path: str | Path) -> str:
    """Escape a path for use inside an FFmpeg filter argument."""
    s = str(path).replace("\\", "/")
    for ch in ("\\", ":", "'", ",", "[", "]", ";"):
        s = s.replace(ch, "\\" + ch)
    return s


def segment_cmd(visual: SceneVisual, out: Path) -> list[str]:
    """One scene as a silent 1080x1920@30 H.264 segment of exact duration."""
    d = f"{visual.duration:.3f}"
    if visual.kind == "video":
        return [
            "-stream_loop", "-1", "-i", str(visual.path), "-t", d,
            "-vf", f"{SCALE_CROP},fps={FPS},setsar=1,format=yuv420p",
            *INTERMEDIATE, str(out),
        ]
    frames = max(1, round(visual.duration * FPS))
    # Upscale first so zoompan's integer crop steps don't jitter, then slow push-in.
    zoom = (
        f"scale={W * 2}:{H * 2},"
        f"zoompan=z='min(1+0.10*on/{frames},1.10)':d={frames}"
        f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS},"
        "setsar=1,format=yuv420p"
    )
    return ["-i", str(visual.path), "-vf", zoom, "-frames:v", str(frames), *INTERMEDIATE,
            str(out)]


def concat_list(paths: list[Path]) -> str:
    return "".join(f"file '{p.resolve().as_posix()}'\n" for p in paths)


def speech_intervals(words: list[WordTiming], merge_gap_ms: int = 600) -> list[tuple[float, float]]:
    """Merge word timings into contiguous voice intervals (seconds)."""
    spans: list[list[int]] = []
    for w in sorted(words, key=lambda w: w.start_ms):
        if spans and w.start_ms - spans[-1][1] <= merge_gap_ms:
            spans[-1][1] = max(spans[-1][1], w.end_ms)
        else:
            spans.append([w.start_ms, w.end_ms])
    return [(s / 1000, e / 1000) for s, e in spans]


def ducking_expr(intervals: list[tuple[float, float]], duck_db: float,
                 bed_db: float = MUSIC_BED_DB) -> str:
    """volume= expression: duck_db while speaking, bed_db otherwise."""
    duck = 10 ** (duck_db / 20)
    bed = 10 ** (bed_db / 20)
    if not intervals:
        return f"{bed:.4f}"
    cond = "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in intervals)
    return f"if({cond},{duck:.4f},{bed:.4f})"


def final_cmd(
    video: Path,
    voiceover: Path,
    captions: Path,
    out: Path,
    total_sec: float,
    words: list[WordTiming],
    music: Path | None = None,
    duck_db: float = -20.0,
    fonts_dir: Path | None = None,
) -> list[str]:
    ass = f"ass={escape_filter_path(captions)}"
    if fonts_dir:
        ass += f":fontsdir={escape_filter_path(fonts_dir)}"
    inputs = ["-i", str(video), "-i", str(voiceover)]
    graph = [f"[0:v]{ass},format=yuv420p[v]", "[1:a]aresample=48000,aformat=channel_layouts=stereo,"
             f"apad=whole_dur={total_sec:.3f}[vo]"]
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        fade_start = max(0.0, total_sec - 1.5)
        graph.append(
            f"[2:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"atrim=0:{total_sec:.3f},asetpts=PTS-STARTPTS,"
            f"volume='{ducking_expr(speech_intervals(words), duck_db)}':eval=frame,"
            f"afade=t=out:st={fade_start:.3f}:d=1.5[bg]"
        )
        graph.append("[vo][bg]amix=inputs=2:duration=first:normalize=0,"
                     "alimiter=limit=0.95[a]")
    else:
        graph.append("[vo]alimiter=limit=0.95[a]")
    return [
        *inputs,
        "-filter_complex", ";".join(graph),
        "-map", "[v]", "-map", "[a]",
        "-t", f"{total_sec:.3f}",
        *FINAL_VIDEO, *FINAL_AUDIO,
        "-movflags", "+faststart",
        str(out),
    ]


def cover_cmd(video: Path, out: Path, at_sec: float = 0.5) -> list[str]:
    return ["-ss", f"{at_sec:.2f}", "-i", str(video), "-frames:v", "1", "-q:v", "2", str(out)]


def compose(
    visuals: list[SceneVisual],
    voiceover: Path,
    captions: Path,
    words: list[WordTiming],
    out: Path,
    work_dir: Path,
    music: Path | None = None,
    duck_db: float = -20.0,
    fonts_dir: Path | None = None,
) -> Path:
    """Render the final MP4. The last scene is extended by TAIL_SEC."""
    work_dir.mkdir(parents=True, exist_ok=True)
    visuals = list(visuals)
    visuals[-1] = SceneVisual(visuals[-1].kind, visuals[-1].path, visuals[-1].duration + TAIL_SEC)
    total = sum(v.duration for v in visuals)

    segments = []
    for i, v in enumerate(visuals):
        seg = work_dir / f"seg_{i:02d}.mp4"
        log.info("Rendering scene %d (%s, %.1fs)", i, v.kind, v.duration)
        run_ffmpeg(segment_cmd(v, seg))
        segments.append(seg)

    listing = work_dir / "concat.txt"
    listing.write_text(concat_list(segments), encoding="utf-8")
    joined = work_dir / "joined.mp4"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(joined)])

    log.info("Mixing audio, burning captions and encoding final MP4 (%.1fs)", total)
    run_ffmpeg(final_cmd(joined, voiceover, captions, out, total, words, music, duck_db,
                         fonts_dir))
    return out
