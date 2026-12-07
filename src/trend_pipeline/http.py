"""Shared HTTP helpers: retry policy (SPEC 8) and default client settings."""

from __future__ import annotations

import logging

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

log = logging.getLogger(__name__)

USER_AGENT = "trend-pipeline/0.1 (+https://github.com/utsav026/trend-video-pipeline)"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def is_retryable(exc: BaseException) -> bool:
    """Retry transport errors, timeouts, 429 and 5xx. Other 4xx are permanent."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code == 429 or code >= 500
    return isinstance(exc, httpx.TransportError)


# 3 attempts, exponential backoff 2s..10s, as mandated by the spec.
with_retry = retry(
    retry=retry_if_exception(is_retryable),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    stop=stop_after_attempt(3),
    reraise=True,
    before_sleep=before_sleep_log(log, logging.WARNING),
)


def client(**kwargs) -> httpx.Client:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    timeout = kwargs.pop("timeout", TIMEOUT)
    return httpx.Client(headers=headers, timeout=timeout, follow_redirects=True, **kwargs)


def async_client(**kwargs) -> httpx.AsyncClient:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    return httpx.AsyncClient(headers=headers, timeout=TIMEOUT, follow_redirects=True, **kwargs)
