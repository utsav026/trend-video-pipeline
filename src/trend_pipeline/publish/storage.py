"""Staging hosts that give Meta a temporary public HTTPS ``video_url``.

Default (free): a local HTTP server exposed through a Cloudflare Quick Tunnel
(``cloudflared tunnel --url``). Optional: upload to Cloudflare R2 / S3 via boto3.
Only the video, under a random file name, is ever exposed.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol

import httpx

from trend_pipeline.config import Settings

log = logging.getLogger(__name__)

TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class StagingError(RuntimeError):
    pass


class StagingHost(Protocol):
    def stage(self, video: Path) -> str:
        """Expose ``video`` publicly and return its HTTPS URL."""

    def teardown(self) -> None:
        """Remove the public exposure (idempotent)."""


# --------------------------------------------------------------------------- tunnel


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # route to logging instead of stderr
        log.debug("staging-http: " + fmt, *args)


class TunnelHost:
    def __init__(self, cloudflared_bin: str = "cloudflared", url_timeout: float = 60,
                 ready_timeout: float = 90):
        self.bin = cloudflared_bin
        self.url_timeout = url_timeout
        self.ready_timeout = ready_timeout
        self._server: ThreadingHTTPServer | None = None
        self._proc: subprocess.Popen | None = None
        self._staging_dir: Path | None = None

    def _start_server(self, directory: Path) -> int:
        handler = functools.partial(_QuietHandler, directory=str(directory))
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def _start_tunnel(self, port: int) -> str:
        exe = shutil.which(self.bin) or (self.bin if os.path.exists(self.bin) else None)
        if not exe:
            raise StagingError(
                f"cloudflared not found ('{self.bin}'). Install it or set CLOUDFLARED_BIN."
            )
        self._proc = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        found: list[str] = []

        def reader():
            assert self._proc and self._proc.stdout
            for line in self._proc.stdout:
                log.debug("cloudflared: %s", line.rstrip())
                m = TUNNEL_URL_RE.search(line)
                if m and not found:
                    found.append(m.group(0))

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.monotonic() + self.url_timeout
        while time.monotonic() < deadline:
            if found:
                return found[0]
            if self._proc.poll() is not None:
                raise StagingError(f"cloudflared exited with code {self._proc.returncode}")
            time.sleep(0.2)
        raise StagingError("Timed out waiting for the trycloudflare.com URL")

    def _wait_reachable(self, url: str) -> None:
        """Quick-tunnel DNS can take a few seconds to propagate."""
        deadline = time.monotonic() + self.ready_timeout
        while time.monotonic() < deadline:
            try:
                if httpx.head(url, timeout=10, follow_redirects=True).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(2)
        raise StagingError(f"Tunnel URL never became reachable: {url}")

    def stage(self, video: Path) -> str:
        self._staging_dir = video.parent / f".staging_{secrets.token_hex(4)}"
        self._staging_dir.mkdir(exist_ok=True)
        name = f"{secrets.token_urlsafe(16)}.mp4"
        target = self._staging_dir / name
        try:
            os.link(video, target)
        except OSError:
            shutil.copy2(video, target)
        try:
            port = self._start_server(self._staging_dir)
            base = self._start_tunnel(port)
            url = f"{base}/{name}"
            self._wait_reachable(url)
        except Exception:
            self.teardown()
            raise
        log.info("Staged video at %s", url)
        return url

    def teardown(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._staging_dir and self._staging_dir.exists():
            shutil.rmtree(self._staging_dir, ignore_errors=True)
        self._staging_dir = None


# --------------------------------------------------------------------------- R2 / S3


class R2Host:
    def __init__(self, settings: Settings, s3_client=None):
        if not (settings.r2_public_base_url and settings.r2_bucket_name):
            raise StagingError("R2_PUBLIC_BASE_URL and R2_BUCKET_NAME are required for r2.")
        self.bucket = settings.r2_bucket_name
        self.public_base = settings.r2_public_base_url.rstrip("/")
        self._key: str | None = None
        if s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise StagingError("boto3 is not installed: poetry install -E r2") from exc
            s3_client = boto3.client(
                "s3",
                endpoint_url=settings.r2_endpoint_url,
                aws_access_key_id=settings.r2_access_key_id.get_secret_value()
                if settings.r2_access_key_id else None,
                aws_secret_access_key=settings.r2_secret_access_key.get_secret_value()
                if settings.r2_secret_access_key else None,
                region_name="auto",
            )
        self.s3 = s3_client

    def stage(self, video: Path) -> str:
        self._key = f"staging/{secrets.token_urlsafe(16)}.mp4"
        self.s3.upload_file(str(video), self.bucket, self._key,
                            ExtraArgs={"ContentType": "video/mp4"})
        return f"{self.public_base}/{self._key}"

    def teardown(self) -> None:
        if self._key:
            try:
                self.s3.delete_object(Bucket=self.bucket, Key=self._key)
            except Exception as exc:  # noqa: BLE001 - best effort cleanup
                log.warning("Could not delete staging object %s: %s", self._key, exc)
            self._key = None


def make_host(settings: Settings) -> StagingHost:
    if settings.staging_provider == "r2":
        return R2Host(settings)
    return TunnelHost(settings.cloudflared_bin)


@contextmanager
def staged(host: StagingHost, video: Path) -> Iterator[str]:
    """Expose ``video`` for the duration of the block; always tear down."""
    try:
        yield host.stage(video)
    finally:
        host.teardown()
