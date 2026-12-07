"""ffprobe-based compliance checks for Shorts / Reels delivery."""

from __future__ import annotations

import re
import struct
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from trend_pipeline.ffmpeg import probe, require_binary

MAX_BYTES = 100 * 1024 * 1024
MIN_SEC, MAX_SEC = 5.0, 60.0


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class ValidationReport:
    path: Path
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def add(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append(Check(name, ok, detail))

    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def as_dict(self) -> dict:
        return {"ok": self.ok, "checks": [c.__dict__ for c in self.checks]}


class ValidationError(RuntimeError):
    def __init__(self, report: ValidationReport):
        self.report = report
        msg = "; ".join(f"{c.name}: {c.detail}" for c in report.failures())
        super().__init__(f"Video failed validation: {msg}")


def top_level_atoms(path: Path, limit: int = 32) -> list[str]:
    """Return MP4 top-level box types in file order (to verify faststart)."""
    atoms = []
    with open(path, "rb") as fh:
        while len(atoms) < limit:
            header = fh.read(8)
            if len(header) < 8:
                break
            size, kind = struct.unpack(">I4s", header)
            atoms.append(kind.decode("latin-1"))
            if size == 1:
                size = struct.unpack(">Q", fh.read(8))[0]
                fh.seek(size - 16, 1)
            elif size == 0:
                break
            else:
                fh.seek(size - 8, 1)
    return atoms


def measure_volume(path: Path) -> tuple[float, float]:
    """(mean_volume_db, max_volume_db) via ffmpeg volumedetect."""
    proc = subprocess.run(
        [require_binary("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path),
         "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, timeout=300,
    )
    mean = re.search(r"mean_volume:\s*(-?[\d.]+|-inf) dB", proc.stderr)
    peak = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", proc.stderr)

    def to_f(m: re.Match | None) -> float:
        return float("-inf") if not m or m.group(1) == "-inf" else float(m.group(1))

    return to_f(mean), to_f(peak)


def evaluate(
    info: dict,
    size_bytes: int,
    atoms: list[str],
    volume: tuple[float, float] | None,
    path: Path = Path("video.mp4"),
) -> ValidationReport:
    """Pure check logic over ffprobe output (unit-testable)."""
    r = ValidationReport(path)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)

    r.add("container", "mp4" in info.get("format", {}).get("format_name", ""),
          info.get("format", {}).get("format_name", "?"))
    if v is None:
        r.add("video_stream", False, "missing")
    else:
        r.add("resolution", (v.get("width"), v.get("height")) == (1080, 1920),
              f"{v.get('width')}x{v.get('height')}")
        fps = Fraction(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1")
        r.add("framerate", fps > 0 and abs(float(fps) - 30) < 0.01, f"{float(fps):.2f} fps")
        r.add("video_codec", v.get("codec_name") == "h264", v.get("codec_name", "?"))
        r.add("profile", str(v.get("profile", "")).lower() == "high", str(v.get("profile")))
        r.add("pixel_format", v.get("pix_fmt") == "yuv420p", str(v.get("pix_fmt")))
        r.add("progressive", v.get("field_order", "progressive") == "progressive",
              str(v.get("field_order", "progressive")))
    if a is None:
        r.add("audio_stream", False, "missing")
    else:
        r.add("audio_codec", a.get("codec_name") == "aac", a.get("codec_name", "?"))
        r.add("sample_rate", str(a.get("sample_rate")) == "48000", f"{a.get('sample_rate')} Hz")
        r.add("channels", a.get("channels") == 2, f"{a.get('channels')} ch")

    duration = float(info.get("format", {}).get("duration", 0))
    r.add("duration", MIN_SEC <= duration <= MAX_SEC, f"{duration:.2f}s")
    r.add("file_size", size_bytes < MAX_BYTES, f"{size_bytes / 1e6:.1f} MB")

    moov = atoms.index("moov") if "moov" in atoms else None
    mdat = atoms.index("mdat") if "mdat" in atoms else None
    r.add("faststart", moov is not None and mdat is not None and moov < mdat,
          " > ".join(atoms[:6]))

    if volume is not None:
        mean, peak = volume
        r.add("audio_level", mean > -35.0 and peak <= 0.0,
              f"mean {mean:.1f} dB, peak {peak:.1f} dB")
    return r


def validate(path: str | Path, check_audio: bool = True) -> ValidationReport:
    path = Path(path)
    info = probe(path)
    volume = measure_volume(path) if check_audio else None
    return evaluate(info, path.stat().st_size, top_level_atoms(path), volume, path)
