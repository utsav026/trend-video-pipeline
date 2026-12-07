"""Swappable LLM wrapper (Gemini / Groq) returning validated Pydantic objects.

Both providers are called through their free-tier REST APIs in JSON mode. The target
model's JSON Schema is embedded in the prompt; the reply is validated with Pydantic and,
if invalid, the model is asked once more with the validation errors attached.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from trend_pipeline.config import Settings
from trend_pipeline.http import client, with_retry

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Reasoning models can take well over 30 s to score a 25-item batch.
LLM_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


class LLMError(RuntimeError):
    pass


# Free-tier per-minute quotas reset quickly; wait out the server's hint up to this long.
MAX_QUOTA_WAIT = 65.0
QUOTA_RETRIES = 2


def _gemini_quota_info(resp: httpx.Response) -> tuple[float | None, str]:
    """Return (retry delay seconds, quota id) from a Gemini 429 body, best effort."""
    delay, quota = None, ""
    try:
        details = resp.json().get("error", {}).get("details", [])
    except ValueError:
        details = []
    for d in details:
        if not isinstance(d, dict):
            continue
        if "retryDelay" in d:
            m = re.match(r"([\d.]+)s", str(d["retryDelay"]))
            if m:
                delay = float(m.group(1))
        for v in d.get("violations", []) or []:
            quota = quota or str(v.get("quotaId", ""))
    if delay is None and resp.headers.get("retry-after", "").isdigit():
        delay = float(resp.headers["retry-after"])
    return delay, quota


def _quota_message(provider: str, quota: str, delay: float | None) -> str:
    if "PerDay" in quota:
        return (
            f"{provider} daily free-tier quota is used up ({quota}). It resets at midnight "
            "Pacific time; try again tomorrow, switch GEMINI_MODEL to another model, or set "
            "LLM_PROVIDER=groq with a GROQ_API_KEY."
        )
    wait = f" (server asked to wait {delay:.0f}s)" if delay else ""
    return (
        f"{provider} rate limit exceeded{wait}{': ' + quota if quota else ''}. "
        "Wait a minute and try again."
    )


def post_with_quota_wait(c: httpx.Client, url: str, body: dict, provider: str,
                         sleep=time.sleep) -> httpx.Response:
    """POST; on 429 sleep for the server-suggested delay (if short) and retry."""
    for attempt in range(QUOTA_RETRIES + 1):
        resp = c.post(url, json=body)
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        delay, quota = _gemini_quota_info(resp)
        short = delay is not None and delay <= MAX_QUOTA_WAIT and "PerDay" not in quota
        if not short or attempt == QUOTA_RETRIES:
            raise LLMError(_quota_message(provider, quota, delay))
        log.warning("%s rate limited; waiting %.0fs before retrying", provider, delay)
        sleep(delay + 1)
    raise AssertionError("unreachable")


class LLMClient(Protocol):
    def complete_json(self, system: str, user: str) -> str: ...


class GeminiClient:
    def __init__(self, api_key: str, model: str):
        self.api_key, self.model = api_key, model

    @with_retry
    def complete_json(self, system: str, user: str) -> str:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
        }
        if self.model.startswith("gemini-3"):
            # Structured scoring/scripting doesn't need deep reasoning; ~2x faster.
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "low"}
        with client(headers={"x-goog-api-key": self.api_key}, timeout=LLM_TIMEOUT) as c:
            resp = post_with_quota_wait(c, GEMINI_URL.format(model=self.model), body, "Gemini")
        data = resp.json()
        try:
            return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError) as exc:
            raise LLMError(f"Unexpected Gemini response: {json.dumps(data)[:500]}") from exc


class GroqClient:
    def __init__(self, api_key: str, model: str):
        self.api_key, self.model = api_key, model

    @with_retry
    def complete_json(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
        }
        with client(headers={"Authorization": f"Bearer {self.api_key}"}, timeout=LLM_TIMEOUT) as c:
            resp = post_with_quota_wait(c, GROQ_URL, body, "Groq")
        try:
            return resp.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"Unexpected Groq response: {resp.text[:500]}") from exc


def make_client(settings: Settings) -> LLMClient:
    if settings.llm_provider == "gemini":
        if not settings.gemini_api_key:
            raise LLMError("GEMINI_API_KEY is not set (LLM_PROVIDER=gemini).")
        return GeminiClient(settings.gemini_api_key.get_secret_value(), settings.gemini_model)
    if not settings.groq_api_key:
        raise LLMError("GROQ_API_KEY is not set (LLM_PROVIDER=groq).")
    return GroqClient(settings.groq_api_key.get_secret_value(), settings.groq_model)


def extract_json(text: str) -> str:
    """Strip markdown fences or prose some models wrap around JSON."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=0)
    return text[start:]


def schema_instructions(model: type[BaseModel]) -> str:
    return (
        "Respond with a single JSON object only (no markdown, no commentary) that validates "
        f"against this JSON Schema:\n{json.dumps(model.model_json_schema())}"
    )


def generate_structured(
    llm: LLMClient,
    system: str,
    user: str,
    model: type[T],
    *,
    preprocess=None,
    max_repairs: int = 1,
) -> T:
    """Ask for JSON matching ``model``; retry with validation feedback on failure.

    ``preprocess`` may adjust the decoded JSON (e.g. clamp scores) before validation.
    """
    prompt = f"{user}\n\n{schema_instructions(model)}"
    last_error: Exception | None = None
    for attempt in range(max_repairs + 1):
        try:
            raw = llm.complete_json(system, prompt)
        except httpx.HTTPStatusError as exc:
            raise LLMError(
                f"LLM API error {exc.response.status_code}: {exc.response.text[:300]}"
            ) from exc
        except httpx.TransportError as exc:
            raise LLMError(f"LLM request failed after retries: {type(exc).__name__}") from exc
        try:
            data = json.loads(extract_json(raw))
            if preprocess:
                data = preprocess(data)
            return model.model_validate(data)
        except (json.JSONDecodeError, ValidationError, TypeError, AttributeError) as exc:
            last_error = exc
            log.warning("LLM output failed validation (attempt %d): %s", attempt + 1, exc)
            prompt = (
                f"{user}\n\n{schema_instructions(model)}\n\nYour previous reply was invalid:\n"
                f"{str(exc)[:1500]}\nReturn corrected JSON only."
            )
    raise LLMError(f"LLM did not return valid {model.__name__}: {last_error}")
