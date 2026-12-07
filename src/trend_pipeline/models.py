"""Core data contracts (SPEC section 5).

Two deliberate deviations from the spec's listing, both to avoid deprecation warnings
with identical behaviour: ``max_items`` -> ``max_length`` (Pydantic v2) and
``datetime.utcnow`` -> timezone-aware ``datetime.now(UTC)`` (Python 3.12).
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl


def _utcnow() -> datetime:
    return datetime.now(UTC)


class PipelineStatus(StrEnum):
    DISCOVERED = "DISCOVERED"
    SCORED = "SCORED"
    SCRIPTED = "SCRIPTED"
    RENDERED = "RENDERED"
    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class TrendCandidate(BaseModel):
    id: str = Field(description="Unique SHA-256 hash derived from source and title")
    source: Literal["google_trends", "google_news", "reddit", "hackernews"]
    title: str = Field(min_length=5, max_length=300)
    url: HttpUrl
    summary: str = Field(default="", max_length=2000)
    published_at: datetime
    raw_score: float = Field(default=0.0, description="Upvotes, traffic velocity, or raw metric")


class ScoredTopic(BaseModel):
    candidate_id: str
    title: str
    total_score: float = Field(ge=0.0, le=100.0)
    freshness_score: float = Field(ge=0.0, le=25.0)
    virality_score: float = Field(ge=0.0, le=35.0)
    niche_fit_score: float = Field(ge=0.0, le=25.0)
    fact_check_score: float = Field(ge=0.0, le=15.0)
    angle: str = Field(description="Original analytical angle or contrarian perspective")
    target_hook: str = Field(description="Suggested pattern-interrupt opening sentence")
    rationale: str = Field(description="Reasoning behind score allocation")


class Scene(BaseModel):
    index: int = Field(ge=0)
    narration: str = Field(description="Spoken voiceover text for this scene segment")
    tts_text: str = Field(
        default="",
        description="Optional: the same words written for the TTS voice (e.g. Hindi words in "
        "Devanagari for Hinglish). Empty means narration is spoken as-is.",
    )
    visual_type: Literal["broll", "graphic_card"]
    search_query: str = Field(description="Query string for stock footage lookup")
    overlay_text: str = Field(description="Text displayed on screen/graphic card")
    estimated_duration_sec: float = Field(gt=0.0, le=20.0)


class VideoScript(BaseModel):
    topic_id: str
    hook: str = Field(min_length=10, max_length=150)
    scenes: list[Scene] = Field(min_length=4, max_length=6)
    full_narration: str = Field(description="Complete joined narration script")
    youtube_title: str = Field(max_length=70, description="Must include #Shorts")
    youtube_description: str = Field(max_length=5000)
    youtube_tags: list[str] = Field(max_length=15)
    instagram_caption: str = Field(max_length=2200, description="Includes 5-8 niche hashtags")


class RunRecord(BaseModel):
    run_id: str
    topic_hash: str
    topic_title: str
    status: PipelineStatus
    video_path: str | None = None
    youtube_video_id: str | None = None
    instagram_media_id: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


# ---------------------------------------------------------------------------
# Internal helper models (not part of the spec's public contract)
# ---------------------------------------------------------------------------


class WordTiming(BaseModel):
    """A single spoken word with its offset into the voiceover, in milliseconds."""

    word: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)


class ScoringBatch(BaseModel):
    """Envelope the LLM returns when scoring a batch of candidates."""

    topics: list[ScoredTopic]
