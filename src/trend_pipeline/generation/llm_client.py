"""Swappable LLM wrapper (Gemini / Groq) returning validated Pydantic objects.

Both providers are called through their free-tier REST APIs in JSON mode. The target
model's JSON Schema is embedded in the prompt; the reply is validated with Pydantic and,
if invalid, the model is asked once more with the validation errors attached.
"""

from __future__ import annotations

import json
import logging
import re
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
            resp = c.post(GEMINI_URL.format(model=self.model), json=body)
            resp.raise_for_status()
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
            resp = c.post(GROQ_URL, json=body)
            resp.raise_for_status()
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
