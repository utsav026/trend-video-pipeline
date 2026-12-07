"""Pipeline orchestration shared by the CLI and the web dashboard."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from trend_pipeline.config import NicheConfig, Settings
from trend_pipeline.db import Database
from trend_pipeline.discovery import scorer, sources
from trend_pipeline.generation.llm_client import LLMClient, make_client
from trend_pipeline.models import ScoredTopic, TrendCandidate

log = logging.getLogger(__name__)

ProgressFn = Callable[[str], None]


@dataclass
class DiscoveryResult:
    fetched: list[TrendCandidate]
    fresh: list[TrendCandidate]  # after 14-day / in-batch dedup
    scored: list[ScoredTopic]
    source_status: dict[str, str]
    shortlisted: list[TrendCandidate] = field(default_factory=list)

    def best(self, min_score: float) -> ScoredTopic | None:
        return next((t for t in self.scored if t.total_score >= min_score), None)


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        niche: NicheConfig,
        db: Database | None = None,
        llm: LLMClient | None = None,
        progress: ProgressFn | None = None,
    ):
        self.settings = settings
        self.niche = niche
        self.db = db or Database(settings.db_path)
        self._llm = llm
        self._progress = progress or (lambda msg: log.info(msg))

    @property
    def llm(self) -> LLMClient:
        if self._llm is None:
            self._llm = make_client(self.settings)
        return self._llm

    def progress(self, msg: str) -> None:
        self._progress(msg)

    # ------------------------------------------------------------------ stage 1 + 2

    def discover(self, score: bool = True) -> DiscoveryResult:
        self.progress("Fetching trend sources…")
        fetched, status = sources.fetch_all(self.niche)
        history = self.db.recent_processed_titles()
        fresh, norm = scorer.deduplicate(fetched, history)
        self.db.upsert_candidates(fetched, norm)
        self.progress(
            f"Fetched {len(fetched)} items, {len(fresh)} remain after 14-day deduplication."
        )
        shortlisted = scorer.select_for_scoring(fresh, self.niche)
        scored: list[ScoredTopic] = []
        if score and shortlisted:
            self.progress(f"Scoring {len(shortlisted)} candidates with {self.settings.llm_provider}…")
            scored = scorer.score_candidates(self.llm, shortlisted, self.niche)
            self.db.save_scores(scored)
        return DiscoveryResult(fetched, fresh, scored, status, shortlisted)
