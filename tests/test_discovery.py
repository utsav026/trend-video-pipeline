from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from tests.conftest import FakeLLM, make_candidate
from trend_pipeline.discovery import scorer, sources
from trend_pipeline.models import PipelineStatus, RunRecord

TRENDS_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
<item><title>nvidia earnings</title><ht:approx_traffic>200,000+</ht:approx_traffic>
<link>https://trends.google.com/trending/rss?geo=US</link>
<pubDate>Mon, 07 Dec 2026 10:00:00 -0800</pubDate>
<ht:news_item><ht:news_item_title>Nvidia beats estimates</ht:news_item_title>
<ht:news_item_url>https://news.example.com/nvidia</ht:news_item_url></ht:news_item>
</item></channel></rss>"""

NEWS_RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>OpenAI ships new reasoning model - The Verge</title>
<link>https://news.google.com/rss/articles/abc</link>
<pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate>
<description>&lt;a&gt;Story&lt;/a&gt;</description></item>
<item><title>Chip export rules tighten again - Reuters</title>
<link>https://news.google.com/rss/articles/def</link>
<pubDate>Mon, 07 Dec 2026 08:00:00 GMT</pubDate></item>
</channel></rss>"""

REDDIT_JSON = {
    "data": {
        "children": [
            {"data": {"title": "Pinned rules thread", "stickied": True, "permalink": "/r/x/1"}},
            {
                "data": {
                    "title": "Researchers build a battery that charges in 60 seconds",
                    "url_overridden_by_dest": "https://science.example.com/battery",
                    "score": 15400,
                    "created_utc": 1_765_000_000,
                    "permalink": "/r/technology/comments/2",
                }
            },
        ]
    }
}

REDDIT_RSS = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Fallback RSS story about robots</title>
<link href="https://www.reddit.com/r/technology/comments/3"/>
<updated>2026-12-07T10:00:00+00:00</updated></entry></feed>"""


# ------------------------------------------------------------------ parsers


def test_parse_google_trends_uses_news_url_and_traffic():
    [c] = sources.parse_google_trends(TRENDS_RSS)
    assert c.source == "google_trends"
    assert c.title == "nvidia earnings"
    assert str(c.url) == "https://news.example.com/nvidia"
    assert c.raw_score == 200_000
    assert c.published_at.tzinfo is not None


def test_parse_google_news_strips_publisher_and_html():
    items = sources.parse_google_news(NEWS_RSS)
    assert [c.title for c in items] == [
        "OpenAI ships new reasoning model",
        "Chip export rules tighten again",
    ]
    assert items[0].summary == "Story"
    assert items[0].raw_score > items[1].raw_score


def test_parse_reddit_json_skips_stickied():
    [c] = sources.parse_reddit_json(REDDIT_JSON)
    assert c.raw_score == 15400
    assert str(c.url) == "https://science.example.com/battery"


def test_parse_hn_item_falls_back_to_discussion_url():
    c = sources.parse_hn_item(
        {"id": 42, "type": "story", "title": "Ask HN: What are you building?", "time": 1}
    )
    assert str(c.url) == "https://news.ycombinator.com/item?id=42"
    assert sources.parse_hn_item({"id": 1, "type": "comment"}) is None


@pytest.mark.parametrize(
    ("raw", "expected"), [("200,000+", 200_000), ("2K+", 2000), ("1.5M+", 1_500_000), ("", 0)]
)
def test_parse_traffic(raw, expected):
    assert sources._parse_traffic(raw) == expected


def test_make_candidate_rejects_short_titles():
    assert sources.make_candidate("reddit", "hey", "https://x.com", None) is None


@respx.mock
def test_fetch_all_reddit_falls_back_to_rss_and_isolates_failures(niche):
    niche.sources.reddit.subreddits = ["technology"]
    niche.sources.google_news.topics = ["ai"]
    respx.get(url__startswith="https://trends.google.com").mock(
        return_value=httpx.Response(200, text=TRENDS_RSS)
    )
    respx.get(url__startswith="https://news.google.com").mock(
        return_value=httpx.Response(200, text=NEWS_RSS)
    )
    respx.get(url__regex=r".*/hot\.json.*").mock(return_value=httpx.Response(403))
    respx.get(url__regex=r".*/hot\.rss.*").mock(return_value=httpx.Response(200, text=REDDIT_RSS))
    respx.get(url__startswith="https://hacker-news.firebaseio.com").mock(
        return_value=httpx.Response(404)
    )

    candidates, status = sources.fetch_all(niche)

    assert status["reddit"] == "1 items"
    assert status["hackernews"].startswith("error")
    assert {c.source for c in candidates} == {"google_trends", "google_news", "reddit"}


# ------------------------------------------------------------------ dedup


def test_normalize_title_drops_stop_words_and_punctuation():
    assert scorer.normalize_title("The NEW iPhone: is it worth it?!") == "iphone worth"


def test_dedup_removes_near_duplicates_within_batch():
    a = make_candidate("Apple unveils the new iPhone 18 Pro", score=100)
    b = make_candidate("Apple unveils new iPhone 18 Pro!", source="google_news", score=5)
    c = make_candidate("SpaceX launches Starship again", score=50)
    kept, _ = scorer.deduplicate([a, b, c], [])
    assert [k.id for k in kept] == [a.id, c.id]  # higher raw_score wins


def test_dedup_against_14_day_history(db):
    old = make_candidate("Quantum chip breaks encryption record")
    norm = {old.id: scorer.normalize_title(old.title)}
    db.upsert_candidates([old], norm)
    db.mark_selected(old.id)

    rewrite = make_candidate("Quantum chip breaks an encryption record", source="reddit")
    other = make_candidate("Open source model tops leaderboard")
    kept, _ = scorer.deduplicate([rewrite, other], db.recent_processed_titles())
    assert [k.title for k in kept] == [other.title]


def test_history_ignores_entries_older_than_14_days(db):
    c = make_candidate("Robot vacuum maps your house")
    db.upsert_candidates([c], {c.id: scorer.normalize_title(c.title)})
    with db.connect() as conn:
        old = (datetime.now(UTC) - timedelta(days=15)).isoformat()
        conn.execute("UPDATE candidates SET selected_at=? WHERE id=?", (old, c.id))
    assert db.recent_processed_titles() == []


def test_history_includes_runs_but_not_failed_runs(db):
    c = make_candidate("Chipmaker doubles output")
    db.upsert_candidates([c], {c.id: scorer.normalize_title(c.title)})
    db.create_run(RunRecord(run_id="r1", topic_hash=c.id, topic_title=c.title,
                            status=PipelineStatus.READY_FOR_REVIEW))
    assert len(db.recent_processed_titles()) == 1
    db.update_run("r1", status=PipelineStatus.FAILED)
    assert db.recent_processed_titles() == []


def test_select_for_scoring_round_robins_sources(niche):
    niche.scoring.batch_size = 4
    items = [make_candidate(f"Hacker story number {i}", score=i) for i in range(5)]
    items += [make_candidate(f"News story number {i}", "google_news", i) for i in range(5)]
    picked = scorer.select_for_scoring(items, niche)
    assert len(picked) == 4
    assert [p.source for p in picked].count("google_news") == 2


# ------------------------------------------------------------------ LLM scoring


def _score_reply(cands, **overrides):
    return {
        "topics": [
            {
                "candidate_id": c.id,
                "title": "whatever",
                "total_score": 1,
                "freshness_score": 20,
                "virality_score": 30 - i,
                "niche_fit_score": 20,
                "fact_check_score": 10,
                "angle": "Why this matters",
                "target_hook": "Stop scrolling.",
                "rationale": "Fresh and relevant.",
                **overrides,
            }
            for i, c in enumerate(cands)
        ]
    }


def test_score_candidates_recomputes_totals_and_sorts(niche):
    cands = [make_candidate("First topic here"), make_candidate("Second topic here")]
    llm = FakeLLM([_score_reply(cands)])
    scored = scorer.score_candidates(llm, cands, niche)
    assert [s.candidate_id for s in scored] == [cands[0].id, cands[1].id]
    assert scored[0].total_score == 80  # 20+30+20+10, not the model's "1"
    assert scored[0].title == "First topic here"
    assert "candidate_id" in llm.calls[0][1]


def test_score_candidates_clamps_out_of_range_and_drops_unknown_ids(niche):
    cands = [make_candidate("Only real topic")]
    reply = _score_reply(cands, virality_score=99)
    reply["topics"].append({**reply["topics"][0], "candidate_id": "bogus"})
    scored = scorer.score_candidates(FakeLLM([reply]), cands, niche)
    assert len(scored) == 1
    assert scored[0].virality_score == 35


def test_score_candidates_repairs_invalid_json(niche):
    cands = [make_candidate("Some valid topic")]
    llm = FakeLLM(["not json at all", "```json\n" + json.dumps(_score_reply(cands)) + "\n```"])
    scored = scorer.score_candidates(llm, cands, niche)
    assert len(scored) == 1
    assert "previous reply was invalid" in llm.calls[1][1]


def test_score_candidates_accepts_bare_list_reply(niche):
    cands = [make_candidate("Bare list topic")]
    scored = scorer.score_candidates(FakeLLM([_score_reply(cands)["topics"]]), cands, niche)
    assert len(scored) == 1 and scored[0].total_score == 80
