"""Deduplication (14-day rolling, hash + Jaro-Winkler) and LLM topic scoring."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime
from itertools import zip_longest

from rapidfuzz.distance import JaroWinkler

from trend_pipeline.config import NicheConfig
from trend_pipeline.generation.llm_client import LLMClient, generate_structured
from trend_pipeline.models import ScoredTopic, ScoringBatch, TrendCandidate

log = logging.getLogger(__name__)

SIMILARITY_THRESHOLD = 0.85

STOP_WORDS = frozenset(
    """
    a an the and or but if of at by for with about against between into through during
    before after above below to from up down in out on off over under again further then
    once here there when where why how all any both each few more most other some such
    no nor not only own same so than too very s t can will just don should now is are
    was were be been being have has had having do does did doing i me my we our you your
    he him his she her it its they them their what which who whom this that these those
    am says say said new
    """.split()
)

_NON_ALNUM = re.compile(r"[^a-z0-9\s]")


def normalize_title(title: str) -> str:
    """Lower-case, strip punctuation, drop stop words, collapse whitespace."""
    words = _NON_ALNUM.sub(" ", title.lower()).split()
    kept = [w for w in words if w not in STOP_WORDS]
    return " ".join(kept or words)


def dedup_hash(title: str) -> str:
    return hashlib.sha256(normalize_title(title).encode()).hexdigest()


def is_similar(a: str, b: str, threshold: float = SIMILARITY_THRESHOLD) -> bool:
    return bool(a and b) and JaroWinkler.similarity(a, b) > threshold


def deduplicate(
    candidates: list[TrendCandidate], history: list[tuple[str, str]]
) -> tuple[list[TrendCandidate], dict[str, str]]:
    """Drop candidates that repeat the 14-day history or each other.

    ``history`` holds (id, normalized_title) pairs from the DB. Within the batch the
    candidate with the higher raw_score wins. Returns (kept, norm map for every input).
    """
    norm = {c.id: normalize_title(c.title) for c in candidates}
    seen_hashes = {hashlib.sha256(t.encode()).hexdigest() for _, t in history if t}
    seen_titles = [t for _, t in history if t]
    seen_ids = {i for i, _ in history}

    kept: list[TrendCandidate] = []
    for c in sorted(candidates, key=lambda c: c.raw_score, reverse=True):
        n = norm[c.id]
        h = hashlib.sha256(n.encode()).hexdigest()
        if c.id in seen_ids or h in seen_hashes or any(is_similar(n, t) for t in seen_titles):
            continue
        kept.append(c)
        seen_hashes.add(h)
        seen_titles.append(n)
    return kept, norm


def keyword_match(c: TrendCandidate, keywords: list[str]) -> bool:
    text = f" {c.title} {c.summary} ".lower()
    return any(re.search(rf"\b{re.escape(k.lower())}\b", text) for k in keywords)


def select_for_scoring(
    candidates: list[TrendCandidate], niche: NicheConfig
) -> list[TrendCandidate]:
    """Pick up to batch_size items: round-robin across sources, keyword hits and
    higher raw scores first, so no single source floods the LLM batch."""
    by_source: dict[str, list[TrendCandidate]] = defaultdict(list)
    for c in candidates:
        by_source[c.source].append(c)
    for items in by_source.values():
        items.sort(key=lambda c: (keyword_match(c, niche.keywords), c.raw_score), reverse=True)
    picked = [c for row in zip_longest(*by_source.values()) for c in row if c]
    return picked[: niche.scoring.batch_size]


SYSTEM_PROMPT = """You are a senior short-form video producer and fact-checking editor.
You evaluate trending topics for 30-45 second vertical videos (YouTube Shorts / Instagram Reels).
Score each topic strictly with this rubric (the parts sum to total_score, 0-100):
- freshness_score (0-25): immediacy and novelty within the current 24-hour news cycle.
- virality_score (0-35): potential for a pattern-interrupt hook in the first 3 seconds.
- niche_fit_score (0-25): relevance to the target niche described by the user.
- fact_check_score (0-15): how verifiable the underlying claims and data points are.
Penalise heavily: rumours, unverifiable claims, tragedies exploited for views, politics,
and anything requiring medical, legal or financial advice.
For each topic, propose an ORIGINAL analytical angle (context, mechanics, second-order effects
or a contrarian view) - never a re-reading of the headline - and a punchy opening hook sentence.
Never invent statistics."""

_LIMITS = {
    "freshness_score": 25.0,
    "virality_score": 35.0,
    "niche_fit_score": 25.0,
    "fact_check_score": 15.0,
}


def _clamp_scores(data: dict) -> dict:
    """Clamp each sub-score into range and recompute total_score from the parts."""
    # Models sometimes return a bare list instead of {"topics": [...]}.
    topics = data if isinstance(data, list) else data.get("topics", [])
    topics = [t for t in topics if isinstance(t, dict)]
    for t in topics:
        for key, hi in _LIMITS.items():
            try:
                t[key] = max(0.0, min(hi, float(t.get(key, 0))))
            except (TypeError, ValueError):
                t[key] = 0.0
        t["total_score"] = round(sum(t[k] for k in _LIMITS), 2)
    return {"topics": topics}


def build_scoring_prompt(candidates: list[TrendCandidate], niche: NicheConfig) -> str:
    items = [
        {
            "candidate_id": c.id,
            "title": c.title,
            "source": c.source,
            "summary": c.summary[:300],
            "published_at": c.published_at.isoformat(),
            "raw_score": c.raw_score,
        }
        for c in candidates
    ]
    return (
        f"Current time (UTC): {datetime.now(UTC).isoformat(timespec='minutes')}\n"
        f"Target niche: {niche.name}\n"
        f"Niche description: {niche.description.strip()}\n"
        f"Niche keywords: {', '.join(niche.keywords)}\n\n"
        f"Score every one of these {len(items)} candidate topics. Return one entry per "
        "candidate, copying candidate_id and title exactly.\n"
        f"{json.dumps(items, ensure_ascii=False, indent=1)}"
    )


def score_candidates(
    llm: LLMClient, candidates: list[TrendCandidate], niche: NicheConfig
) -> list[ScoredTopic]:
    """Score one batch with the LLM; returns topics sorted best first."""
    if not candidates:
        return []
    batch = generate_structured(
        llm,
        SYSTEM_PROMPT,
        build_scoring_prompt(candidates, niche),
        ScoringBatch,
        preprocess=_clamp_scores,
    )
    valid_ids = {c.id for c in candidates}
    titles = {c.id: c.title for c in candidates}
    scored = []
    for t in batch.topics:
        if t.candidate_id not in valid_ids:
            log.warning("LLM returned unknown candidate_id %s; ignoring", t.candidate_id[:12])
            continue
        scored.append(t.model_copy(update={"title": titles[t.candidate_id]}))
    # One entry per candidate even if the model duplicated some.
    best: dict[str, ScoredTopic] = {}
    for t in scored:
        if t.candidate_id not in best or t.total_score > best[t.candidate_id].total_score:
            best[t.candidate_id] = t
    return sorted(best.values(), key=lambda t: t.total_score, reverse=True)
