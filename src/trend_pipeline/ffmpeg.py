"""Thin subprocess wrappers around ffmpeg / ffprobe."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)


class FFmpegError(RuntimeError):
    pass


def require_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise FFmpegError(f"'{name}' was not found on PATH. Install FFmpeg 6.0+.")
    return path


def run_ffmpeg(args: list[str], *, timeout: float = 900) -> None:
    cmd = [require_binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", *args]
    log.debug("ffmpeg %s", " ".join(args))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise FFmpegError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()[-2000:]}")


def probe(path: str | Path) -> dict:
    cmd = [
        require_binary("ffprobe"),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe failed for {path}: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def duration_seconds(path: str | Path) -> float:
    info = probe(path)
    dur = info.get("format", {}).get("duration")
    if dur is None:
        dur = max(float(s.get("duration", 0)) for s in info.get("streams", []))
    return float(dur)
