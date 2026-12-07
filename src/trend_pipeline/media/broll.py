"""Portrait stock-footage search and download (Pexels primary, Pixabay fallback)."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from trend_pipeline.config import Settings
from trend_pipeline.http import client, with_retry

log = logging.getLogger(__name__)

PEXELS_SEARCH = "https://api.pexels.com/videos/search"
PIXABAY_SEARCH = "https://pixabay.com/api/videos/"
TARGET_W, TARGET_H = 1080, 1920
MIN_W = 720  # accept smaller portrait clips (upscaled) only if nothing full-HD exists


@dataclass(frozen=True)
class ClipOption:
    provider: str
    clip_id: str
    url: str
    width: int
    height: int
    duration: float

    @property
    def full_hd(self) -> bool:
        return self.width >= TARGET_W and self.height >= TARGET_H


def best_file(files: list[ClipOption]) -> ClipOption | None:
    """Pick the best rendition of one video.

    Preference: smallest portrait file meeting 1080x1920, then the largest portrait file
    >= MIN_W wide, then (Pixabay has few vertical clips) the largest landscape file >= 1080p,
    which FFmpeg centre-crops to 9:16.
    """
    portrait = [f for f in files if f.height > f.width and f.width >= MIN_W]
    full = [f for f in portrait if f.full_hd]
    if full:
        return min(full, key=lambda f: f.width * f.height)
    if portrait:
        return max(portrait, key=lambda f: f.width * f.height)
    landscape = [f for f in files if f.width >= f.height and f.height >= 1080]
    return max(landscape, key=lambda f: f.width * f.height, default=None)


def is_portrait(o: ClipOption) -> bool:
    return o.height > o.width


def parse_pexels(payload: dict) -> list[ClipOption]:
    out = []
    for video in payload.get("videos", []):
        files = [
            ClipOption("pexels", str(video["id"]), f["link"], f.get("width") or 0,
                       f.get("height") or 0, float(video.get("duration", 0)))
            for f in video.get("video_files", [])
            if f.get("file_type", "video/mp4") == "video/mp4" and f.get("link")
        ]
        best = best_file(files)
        if best:
            out.append(best)
    return out


def parse_pixabay(payload: dict) -> list[ClipOption]:
    out = []
    for hit in payload.get("hits", []):
        files = [
            ClipOption("pixabay", str(hit["id"]), v["url"], v.get("width") or 0,
                       v.get("height") or 0, float(hit.get("duration", 0)))
            for v in (hit.get("videos") or {}).values()
            if v.get("url")
        ]
        best = best_file(files)
        if best:
            out.append(best)
    return out


class BrollFetcher:
    def __init__(self, settings: Settings):
        self.pexels_key = settings.pexels_api_key.get_secret_value() if settings.pexels_api_key \
            else None
        self.pixabay_key = settings.pixabay_api_key.get_secret_value() \
            if settings.pixabay_api_key else None
        self.cache = settings.cache_dir / "broll"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.used: set[str] = set()  # avoid repeating a clip within one video

    @property
    def available(self) -> bool:
        return bool(self.pexels_key or self.pixabay_key)

    @with_retry
    def _search_pexels(self, query: str) -> list[ClipOption]:
        with client(headers={"Authorization": self.pexels_key}) as c:
            resp = c.get(PEXELS_SEARCH, params={"query": query, "orientation": "portrait",
                                                "size": "large", "per_page": 15})
            resp.raise_for_status()
        return parse_pexels(resp.json())

    @with_retry
    def _search_pixabay(self, query: str) -> list[ClipOption]:
        with client() as c:
            resp = c.get(PIXABAY_SEARCH, params={"key": self.pixabay_key, "q": query,
                                                 "per_page": 20, "safesearch": "true"})
            resp.raise_for_status()
        return parse_pixabay(resp.json())

    def search(self, query: str) -> list[ClipOption]:
        options: list[ClipOption] = []
        for name, fn, key in (("pexels", self._search_pexels, self.pexels_key),
                              ("pixabay", self._search_pixabay, self.pixabay_key)):
            if not key:
                continue
            try:
                options = fn(query)
            except httpx.HTTPError as exc:
                log.warning("%s search failed for %r: %s", name, query, exc)
                continue
            if options:
                break
        # Prefer portrait, then full-HD, then longer clips (less looping).
        return sorted(options, key=lambda o: (is_portrait(o), o.full_hd, o.duration),
                      reverse=True)

    @with_retry
    def _download(self, url: str, dest: Path) -> None:
        tmp = dest.with_suffix(".part")
        with client() as c, c.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as fh:
                fh.writelines(resp.iter_bytes(1 << 16))
        tmp.rename(dest)

    def fetch(self, query: str, min_duration: float = 0.0) -> Path | None:
        """Download (or reuse cached) clip for ``query``. None if nothing suitable."""
        if not self.available:
            return None
        for opt in self.search(query):
            key = f"{opt.provider}:{opt.clip_id}"
            if key in self.used:
                continue
            dest = self.cache / f"{hashlib.sha1(opt.url.encode()).hexdigest()[:16]}.mp4"
            if not dest.exists():
                try:
                    self._download(opt.url, dest)
                except httpx.HTTPError as exc:
                    log.warning("Download failed for %s: %s", opt.url, exc)
                    continue
            if opt.duration and opt.duration < min_duration:
                log.info("Clip %s (%.1fs) shorter than scene (%.1fs); it will loop",
                         key, opt.duration, min_duration)
            self.used.add(key)
            return dest
        return None
