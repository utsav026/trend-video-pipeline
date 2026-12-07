from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trend_pipeline.config import NicheConfig, Settings, load_niche
from trend_pipeline.db import Database
from trend_pipeline.models import Scene, TrendCandidate, VideoScript

ROOT = Path(__file__).resolve().parents[1]


class FakeLLM:
    """LLM stub: returns queued replies, or calls a responder(system, user) -> dict."""

    def __init__(self, replies: list | None = None, responder: Callable | None = None):
        self.replies = list(replies or [])
        self.responder = responder
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if self.responder:
            out = self.responder(system, user)
        else:
            out = self.replies.pop(0)
        return out if isinstance(out, str) else json.dumps(out)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch) -> Settings:
    for var in ("GEMINI_API_KEY", "GROQ_API_KEY", "PEXELS_API_KEY", "INSTAGRAM_ACCESS_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return Settings(_env_file=None, data_dir=tmp_path, gemini_api_key="test-key")


@pytest.fixture
def niche() -> NicheConfig:
    return load_niche(ROOT / "config" / "niche.yaml")


@pytest.fixture
def db(settings: Settings) -> Database:
    return Database(settings.db_path)


def make_candidate(title: str, source: str = "hackernews", score: float = 10.0) -> TrendCandidate:
    from trend_pipeline.discovery.sources import candidate_id

    return TrendCandidate(
        id=candidate_id(source, title),
        source=source,
        title=title,
        url="https://example.com/story",
        published_at=datetime.now(UTC),
        raw_score=score,
    )


def make_script(topic_id: str = "abc", n_scenes: int = 4) -> VideoScript:
    scenes = [
        Scene(
            index=i,
            narration=f"This is scene number {i} with a few spoken words in it.",
            visual_type="graphic_card" if i % 2 else "broll",
            search_query="city skyline night",
            overlay_text=f"Point {i}",
            estimated_duration_sec=8.0,
        )
        for i in range(n_scenes)
    ]
    return VideoScript(
        topic_id=topic_id,
        hook="You have been using your phone wrong this whole time.",
        scenes=scenes,
        full_narration=" ".join(s.narration for s in scenes),
        youtube_title="Why chips got expensive #Shorts",
        youtube_description="A short explainer.",
        youtube_tags=["tech", "chips"],
        instagram_caption="Chips explained. #tech #chips #ai #startup #gadgets",
    )
