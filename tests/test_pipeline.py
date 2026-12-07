"""Offline end-to-end run: fake LLM + fake TTS, real Pillow cards and real FFmpeg."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.conftest import FakeLLM, make_candidate
from trend_pipeline.discovery.scorer import normalize_title
from trend_pipeline.ffmpeg import run_ffmpeg
from trend_pipeline.media.tts import TTSResult
from trend_pipeline.models import PipelineStatus, ScoredTopic, WordTiming
from trend_pipeline.pipeline import Pipeline, PipelineError

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

MS_PER_WORD = 330


class FakeTTS:
    """Tone of the right length with evenly spaced word timings."""

    async def synthesize(self, text: str, out_path: Path) -> TTSResult:
        words = text.split()
        dur_ms = len(words) * MS_PER_WORD
        run_ffmpeg(["-f", "lavfi", "-i", f"sine=frequency=300:duration={dur_ms / 1000}",
                    "-ar", "24000", str(out_path)])
        timings = [WordTiming(word=w, start_ms=i * MS_PER_WORD, end_ms=(i + 1) * MS_PER_WORD - 30)
                   for i, w in enumerate(words)]
        return TTSResult(out_path, timings, dur_ms)


def script_reply(candidate_id: str) -> dict:
    narr = "this sentence has exactly eleven words so the timing is easy " * 2
    return {
        "topic_id": candidate_id,
        "hook": "Nobody is talking about this chip shortage twist.",
        "scenes": [{"index": i, "narration": narr.strip(),
                    "visual_type": "broll" if i % 2 == 0 else "graphic_card",
                    "search_query": "factory robots", "overlay_text": f"Point {i}",
                    "estimated_duration_sec": 8} for i in range(4)],
        "full_narration": "",
        "youtube_title": "The chip twist",
        "youtube_description": "Context.",
        "youtube_tags": ["chips", "ai", "tech"],
        "instagram_caption": "The twist. #chips #ai #tech #gadgets #startup",
    }


@pytest.fixture
def scored_candidate(db):
    c = make_candidate("Chip shortage takes a surprising turn")
    db.upsert_candidates([c], {c.id: normalize_title(c.title)})
    db.save_scores([ScoredTopic(candidate_id=c.id, title=c.title, total_score=82,
                                freshness_score=20, virality_score=30, niche_fit_score=22,
                                fact_check_score=10, angle="Second-order effects",
                                target_hook="Nobody is talking about this.", rationale="r")])
    return c


def test_full_run_to_ready_for_review(settings, niche, db, scored_candidate, tmp_path):
    niche.music.directory = str(tmp_path / "no-music")
    broll = MagicMock(available=False)
    broll.fetch.return_value = None
    progress: list[str] = []
    pipe = Pipeline(settings, niche, db=db, llm=FakeLLM([script_reply(scored_candidate.id)]),
                    tts_provider=FakeTTS(), broll=broll, progress=progress.append)

    rec = pipe.run(candidate_id=scored_candidate.id)

    assert rec.status == PipelineStatus.READY_FOR_REVIEW
    run_dir = settings.runs_dir / rec.run_id
    for name in ("video.mp4", "cover.jpg", "metadata.json", "script.json", "captions.ass",
                 "validation.json"):
        assert (run_dir / name).exists(), name
    validation = json.loads((run_dir / "validation.json").read_text())
    assert validation["ok"], validation
    meta = json.loads((run_dir / "metadata.json").read_text())
    assert meta["youtube_title"].endswith("#Shorts")
    assert meta["topic"]["candidate_id"] == scored_candidate.id
    assert "Dialogue:" in (run_dir / "captions.ass").read_text()
    assert any("Ready for review" in p for p in progress)
    # topic is now in the 14-day dedup window
    assert scored_candidate.id in {i for i, _ in db.recent_processed_titles()}


def test_failed_stage_marks_run_failed(settings, niche, db, scored_candidate):
    bad_llm = FakeLLM(responder=lambda s, u: "not json")
    pipe = Pipeline(settings, niche, db=db, llm=bad_llm, tts_provider=FakeTTS(),
                    broll=MagicMock(available=False))
    with pytest.raises(Exception, match="valid script|valid VideoScript"):
        pipe.run(candidate_id=scored_candidate.id)
    [rec] = db.list_runs()
    assert rec.status == PipelineStatus.FAILED
    assert rec.error_message


def test_no_qualifying_topic_fails_cleanly(settings, niche, db, monkeypatch):
    from trend_pipeline.pipeline import DiscoveryResult

    pipe = Pipeline(settings, niche, db=db, llm=FakeLLM([]))
    monkeypatch.setattr(pipe, "discover", lambda score=True: DiscoveryResult([], [], [], {}))
    with pytest.raises(PipelineError, match="min_total_score"):
        pipe.run()
    assert db.list_runs()[0].status == PipelineStatus.FAILED
