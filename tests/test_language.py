"""Hinglish support: prompt rules, hook handling, TTS text vs caption text timings."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.test_pipeline import FakeTTS
from tests.test_scriptwriter import reply, topic  # noqa: F401  (fixture re-export)
from trend_pipeline.config import Settings
from trend_pipeline.generation import scriptwriter
from trend_pipeline.media import tts
from trend_pipeline.models import Scene, WordTiming


def hinglish(niche):
    return niche.model_copy(update={"language": "hinglish"})


def test_prompt_includes_language_rules(topic, niche):  # noqa: F811
    cand, t = topic
    assert "Language: English" in scriptwriter.build_prompt(t, cand, niche)
    prompt = scriptwriter.build_prompt(t, cand, hinglish(niche))
    assert "Hinglish" in prompt and "Devanagari" in prompt


def test_english_clears_tts_text(topic, niche):  # noqa: F811
    _, t = topic
    data = reply()
    data["scenes"][0]["tts_text"] = "stray"
    out = scriptwriter.postprocess(data, t, niche)
    assert all(s["tts_text"] == "" for s in out["scenes"])


def test_hinglish_hook_follows_narration_instead_of_prepending(topic, niche):  # noqa: F811
    _, t = topic
    data = reply(hook="Kuch alag hook jo narration mein nahi hai.")
    data["scenes"][0]["narration"] = "Aaj ki news badi hai. Baaki baatein."
    data["scenes"][0]["tts_text"] = "आज की news बड़ी है। बाकी बातें।"
    out = scriptwriter.postprocess(data, t, hinglish(niche))
    assert out["scenes"][0]["narration"] == "Aaj ki news badi hai. Baaki baatein."
    assert out["hook"] == "Aaj ki news badi hai."


def test_map_timings_one_to_one():
    spoken = [WordTiming(word=w, start_ms=i * 100, end_ms=i * 100 + 90)
              for i, w in enumerate(["आज", "की", "tech", "news"])]
    out = tts.map_timings(spoken, "Aaj ki tech news", 400)
    assert [w.word for w in out] == ["Aaj", "ki", "tech", "news"]
    assert [w.start_ms for w in out] == [0, 100, 200, 300]


def test_map_timings_mismatch_spreads_over_spoken_span():
    spoken = [WordTiming(word="आज", start_ms=50, end_ms=200),
              WordTiming(word="news", start_ms=250, end_ms=500)]
    out = tts.map_timings(spoken, "Aaj ki news", 600)
    assert [w.word for w in out] == ["Aaj", "ki", "news"]
    assert out[0].start_ms == 50 and out[-1].end_ms == 500


def test_synthesize_speaks_tts_text_but_captions_narration(tmp_path: Path):
    spoken: list[str] = []

    class Recording(FakeTTS):
        async def synthesize(self, text, out_path):
            spoken.append(text)
            return await super().synthesize(text, out_path)

    scenes = [Scene(index=0, narration="Aaj ki tech news", tts_text="आज की tech news",
                    visual_type="broll", search_query="q", overlay_text="o",
                    estimated_duration_sec=2),
              Scene(index=1, narration="English only scene", visual_type="graphic_card",
                    search_query="q", overlay_text="o", estimated_duration_sec=2)]
    vo = asyncio.run(tts.synthesize_scenes(Recording(), scenes, tmp_path))
    assert spoken == ["आज की tech news", "English only scene"]
    assert [w.word for w in vo.words] == ["Aaj", "ki", "tech", "news", "English", "only", "scene"]


def test_make_tts_picks_hindi_voice(monkeypatch):
    monkeypatch.delenv("TTS_PROVIDER", raising=False)
    s = Settings(_env_file=None, tts_provider="edge")
    assert tts.make_tts(s, "hinglish").voice == s.edge_tts_voice_hinglish
    assert tts.make_tts(s, "en").voice == s.edge_tts_voice
