"""Instagram Graph API Reels publishing: create container -> poll -> publish."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx

from trend_pipeline.http import async_client, with_retry

log = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com/{version}"
POLL_INTERVAL = 20.0
POLL_TIMEOUT = 300.0


class InstagramError(RuntimeError):
    pass


class InstagramPublisher:
    def __init__(
        self,
        user_id: str,
        access_token: str,
        version: str = "v21.0",
        client: httpx.AsyncClient | None = None,
        poll_interval: float = POLL_INTERVAL,
        poll_timeout: float = POLL_TIMEOUT,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not user_id or not access_token:
            raise InstagramError("INSTAGRAM_USER_ID and INSTAGRAM_ACCESS_TOKEN are required.")
        self.user_id, self.token = user_id, access_token
        self.base = GRAPH.format(version=version)
        self._client = client
        self.poll_interval, self.poll_timeout = poll_interval, poll_timeout
        self.sleep, self.clock = sleep, clock

    @with_retry
    async def _call(self, c: httpx.AsyncClient, method: str, path: str, **params) -> dict:
        params["access_token"] = self.token
        resp = await c.request(method, f"{self.base}/{path}",
                               **({"data": params} if method == "POST" else {"params": params}))
        if resp.status_code >= 400:
            err = resp.json().get("error", {}) if resp.headers.get("content-type", "").startswith(
                "application/json") else {}
            if resp.status_code == 429 or resp.status_code >= 500:
                resp.raise_for_status()  # retryable
            raise InstagramError(
                f"Graph API {resp.status_code}: {err.get('message', resp.text[:300])}"
            )
        return resp.json()

    async def create_container(self, c: httpx.AsyncClient, video_url: str, caption: str) -> str:
        data = await self._call(c, "POST", f"{self.user_id}/media", media_type="REELS",
                                video_url=video_url, caption=caption, share_to_feed="true")
        if "id" not in data:
            raise InstagramError(f"No container id in response: {data}")
        return data["id"]

    async def wait_finished(self, c: httpx.AsyncClient, container_id: str) -> None:
        deadline = self.clock() + self.poll_timeout
        while True:
            data = await self._call(c, "GET", container_id, fields="status_code,status")
            status = data.get("status_code")
            log.info("Instagram container %s: %s", container_id, status)
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise InstagramError(f"Container {status}: {data.get('status', '')}")
            if self.clock() + self.poll_interval > deadline:
                raise InstagramError(
                    f"Container not FINISHED within {self.poll_timeout:.0f}s (last: {status})"
                )
            await self.sleep(self.poll_interval)

    async def publish_container(self, c: httpx.AsyncClient, container_id: str) -> str:
        data = await self._call(c, "POST", f"{self.user_id}/media_publish",
                                creation_id=container_id)
        if "id" not in data:
            raise InstagramError(f"No media id in publish response: {data}")
        return data["id"]

    async def publish(self, video_url: str, caption: str) -> str:
        async def flow(c: httpx.AsyncClient) -> str:
            container = await self.create_container(c, video_url, caption)
            await self.wait_finished(c, container)
            media_id = await self.publish_container(c, container)
            log.info("Instagram Reel published: %s", media_id)
            return media_id

        if self._client:
            return await flow(self._client)
        async with async_client() as c:
            return await flow(c)
