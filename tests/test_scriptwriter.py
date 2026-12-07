from __future__ import annotations

import pytest

from tests.conftest import FakeLLM, make_candidate
from trend_pipeline.generation import scriptwriter
from trend_pipeline.generation.llm_client import LLMError
from trend_pipeline.models import ScoredTopic

NARR = "word " * 22  # 22 words per scene -> 88 words over 4 scenes


@pytest.fixture
def topic():
    c = make_candidate("Chip prices are falling fast")
    return c, ScoredTopic(
        candidate_id=c.id, title=c.title, total_score=80, freshness_score=20,
        virality_score=30, niche_fit_score=20, fact_check_score=10,
        angle="Oversupply story", target_hook="Your next laptop just got cheaper.",
        rationale="r",
    )


def reply(**over):
    base = {
        "topic_id": "ignored",
        "hook": "Your next laptop just got cheaper.",
        "scenes": [
            {"index": 7, "narration": NARR.strip(), "visual_type": vt,
             "search_query": "server room", "overlay_text": "Big", "estimated_duration_sec": 99}
            for vt in ("broll", "graphic_card", "broll", "graphic_card")
        ],
        "full_narration": "stale",
        "youtube_title": "Why chips are suddenly cheap",
        "youtube_description": "desc",
        "youtube_tags": ["#chips", "tech"],
        "instagram_caption": "Chips explained. #chips",
    }
    base.update(over)
    return base


def test_postprocess_enforces_invariants(topic, niche):
    cand, t = topic
    script = scriptwriter.write_script(FakeLLM([reply()]), t, cand, niche)

    assert script.topic_id == cand.id
    assert [s.index for s in script.scenes] == [0, 1, 2, 3]
    assert script.scenes[0].narration.startswith("Your next laptop just got cheaper.")
    assert script.full_narration == " ".join(s.narration for s in script.scenes)
    assert all(0 < s.estimated_duration_sec <= 20 for s in script.scenes)
    assert script.youtube_title.endswith(" #Shorts") and len(script.youtube_title) <= 70
    assert script.youtube_tags == ["chips", "tech"]
    n_tags = script.instagram_caption.count("#")
    assert 5 <= n_tags <= 8


def test_title_is_trimmed_to_70_with_shorts(topic, niche):
    cand, t = topic
    long_title = "A" * 100 + " #shorts"
    script = scriptwriter.write_script(FakeLLM([reply(youtube_title=long_title)]), t, cand, niche)
    assert len(script.youtube_title) <= 70
    assert script.youtube_title.count("#Shorts") == 1


def test_caption_with_too_many_hashtags_is_trimmed(topic, niche):
    cand, t = topic
    cap = "Story " + " ".join(f"#tag{i}" for i in range(12))
    script = scriptwriter.write_script(FakeLLM([reply(instagram_caption=cap)]), t, cand, niche)
    assert script.instagram_caption.count("#") == 8


def test_too_short_narration_is_retried_then_fails(topic, niche):
    cand, t = topic
    short = reply(scenes=[{**reply()["scenes"][0], "narration": "too short"}] * 4)
    llm = FakeLLM([short, short])
    with pytest.raises(LLMError, match="Could not generate"):
        scriptwriter.write_script(llm, t, cand, niche)
    assert len(llm.calls) == 2
    assert "rejected" in llm.calls[1][1]


def test_too_few_scenes_fails_validation(topic, niche):
    cand, t = topic
    bad = reply(scenes=reply()["scenes"][:3])
    with pytest.raises(LLMError):
        scriptwriter.write_script(FakeLLM([bad] * 4), t, cand, niche)


def test_prompt_contains_policy_and_source(topic, niche):
    cand, t = topic
    llm = FakeLLM([reply()])
    scriptwriter.write_script(llm, t, cand, niche)
    system, user = llm.calls[0]
    assert "Never invent statistics" in system
    assert "medical, legal or financial advice" in system
    assert cand.id in user and "Oversupply story" in user
