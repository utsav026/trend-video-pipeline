"""Pipeline orchestration shared by the CLI and the web dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from trend_pipeline.config import NicheConfig, Settings, resolve_asset
from trend_pipeline.db import Database, save_script
from trend_pipeline.discovery import scorer, sources
from trend_pipeline.generation import scriptwriter
from trend_pipeline.generation.llm_client import LLMClient, make_client
from trend_pipeline.media import captions, cards, tts
from trend_pipeline.media.broll import BrollFetcher
from trend_pipeline.models import (
    PipelineStatus,
    RunRecord,
    ScoredTopic,
    TrendCandidate,
    VideoScript,
)
from trend_pipeline.render import ffmpeg_builder, validator

log = logging.getLogger(__name__)

ProgressFn = Callable[[str], None]
MUSIC_EXTS = {".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac"}


class PipelineError(RuntimeError):
    pass


@dataclass
class DiscoveryResult:
    fetched: list[TrendCandidate]
    fresh: list[TrendCandidate]  # after 14-day / in-batch dedup
    scored: list[ScoredTopic]
    source_status: dict[str, str]
    shortlisted: list[TrendCandidate] = field(default_factory=list)

    def best(self, min_score: float) -> ScoredTopic | None:
        return next((t for t in self.scored if t.total_score >= min_score), None)


def new_run_id(runs_dir: Path) -> str:
    base = datetime.now(UTC).strftime("run_%Y%m%d_%H%M%S")
    run_id, n = base, 1
    while (runs_dir / run_id).exists():
        n += 1
        run_id = f"{base}_{n}"
    return run_id


def metadata_from_script(script: VideoScript, topic: ScoredTopic | None) -> dict:
    return {
        "youtube_title": script.youtube_title,
        "youtube_description": script.youtube_description,
        "youtube_tags": script.youtube_tags,
        "instagram_caption": script.instagram_caption,
        "topic": topic.model_dump() if topic else None,
    }


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        niche: NicheConfig,
        db: Database | None = None,
        llm: LLMClient | None = None,
        progress: ProgressFn | None = None,
        tts_provider: tts.TTSProvider | None = None,
        broll: BrollFetcher | None = None,
    ):
        self.settings = settings
        self.niche = niche
        self.db = db or Database(settings.db_path)
        self._llm = llm
        self._tts = tts_provider
        self._broll = broll
        self._progress = progress or (lambda msg: log.info(msg))
        self._run_id: str | None = None

    @property
    def llm(self) -> LLMClient:
        if self._llm is None:
            self._llm = make_client(self.settings)
        return self._llm

    def progress(self, msg: str) -> None:
        if self._run_id:
            self.db.update_run(self._run_id, progress=msg)
        self._progress(msg)

    def run_dir(self, run_id: str) -> Path:
        return self.settings.runs_dir / run_id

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
            provider = self.settings.llm_provider
            self.progress(f"Scoring {len(shortlisted)} candidates with {provider}…")
            scored = scorer.score_candidates(self.llm, shortlisted, self.niche)
            self.db.save_scores(scored)
        return DiscoveryResult(fetched, fresh, scored, status, shortlisted)

    def pick_topic(self, candidate_id: str | None = None) -> tuple[ScoredTopic, TrendCandidate]:
        """Use a specific scored candidate, or discover + score and take the best."""
        if candidate_id:
            topic = self.db.get_score(candidate_id)
            cand = self.db.get_candidate(candidate_id)
            if not topic or not cand:
                raise PipelineError(f"Candidate {candidate_id[:12]} has not been scored.")
            return topic, cand
        result = self.discover(score=True)
        topic = result.best(self.niche.scoring.min_total_score)
        if not topic:
            raise PipelineError(
                f"No candidate reached min_total_score={self.niche.scoring.min_total_score}."
            )
        cand = next(c for c in result.fresh if c.id == topic.candidate_id)
        return topic, cand

    # ------------------------------------------------------------------ full run

    def run(
        self,
        candidate_id: str | None = None,
        auto_publish: bool = False,
        platforms: list[str] | None = None,
        run_id: str | None = None,
    ) -> RunRecord:
        """Discover → score → script → voice → visuals → render → validate → stage."""
        self.settings.runs_dir.mkdir(parents=True, exist_ok=True)
        run_id = run_id or new_run_id(self.settings.runs_dir)
        run_dir = self.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        # Record the run immediately so the dashboard can follow it from the start.
        # (The dashboard pre-creates it so clients can poll before this thread starts.)
        if self.db.get_run(run_id) is None:
            self.db.create_run(RunRecord(run_id=run_id, topic_hash="-",
                                         topic_title="(selecting topic)",
                                         status=PipelineStatus.DISCOVERED))
        self._run_id = run_id
        try:
            topic, cand = self.pick_topic(candidate_id)
            self.db.update_run(run_id, topic_hash=topic.candidate_id, topic_title=topic.title,
                               status=PipelineStatus.SCORED)
            self.db.mark_selected(topic.candidate_id)
            self.produce(run_id, topic, cand)
        except Exception as exc:
            log.exception("Run %s failed", run_id)
            self.db.update_run(run_id, status=PipelineStatus.FAILED, error_message=str(exc)[:2000])
            self.progress(f"Failed: {exc}")
            raise
        finally:
            self._run_id = None

        if auto_publish:
            from trend_pipeline.publish.service import publish_run

            publish_run(self.settings, self.db, run_id, platforms or ["youtube", "instagram"],
                        progress=self._progress)
        rec = self.db.get_run(run_id)
        assert rec is not None
        return rec

    def produce(self, run_id: str, topic: ScoredTopic, cand: TrendCandidate | None) -> Path:
        run_dir = self.run_dir(run_id)
        work = run_dir / "work"

        self.progress(f"Writing script for: {topic.title}")
        script = scriptwriter.write_script(self.llm, topic, cand, self.niche)
        save_script(run_dir, script)
        self.db.update_run(run_id, status=PipelineStatus.SCRIPTED)

        self.progress("Synthesising voiceover…")
        provider = self._tts or tts.make_tts(self.settings, self.niche.language)
        vo = asyncio.run(tts.synthesize_scenes(provider, script.scenes, work))
        captions.write_ass(run_dir / "captions.ass", vo.words,
                           font_name="Montserrat", highlight_color=self.niche.brand.primary_color)
        (work / "words.json").write_text(
            json.dumps([w.model_dump() for w in vo.words]), encoding="utf-8")

        self.progress("Preparing visuals (B-roll + graphic cards)…")
        visuals = self.prepare_visuals(script, vo.scene_durations_ms, cand, work)

        self.progress("Rendering video with FFmpeg…")
        video = run_dir / "video.mp4"
        ffmpeg_builder.compose(
            visuals, vo.audio_path, run_dir / "captions.ass", vo.words, video, work,
            music=self.pick_music(run_id), duck_db=self.niche.music.duck_db,
            fonts_dir=resolve_asset(self.niche.brand.font).parent,
        )
        cards.render_card(run_dir / "cover.jpg", script.hook, self.niche.brand,
                          badge=self.niche.brand.name, callout_lines=6)
        self.db.update_run(run_id, status=PipelineStatus.RENDERED, video_path=str(video))

        self.progress("Validating output with ffprobe…")
        report = validator.validate(video)
        (run_dir / "validation.json").write_text(json.dumps(report.as_dict(), indent=2),
                                                  encoding="utf-8")
        if not report.ok:
            raise validator.ValidationError(report)

        (run_dir / "metadata.json").write_text(
            json.dumps(metadata_from_script(script, topic), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self.db.update_run(run_id, status=PipelineStatus.READY_FOR_REVIEW)
        self.progress(f"Ready for review: {video}")
        return video

    # ------------------------------------------------------------------ helpers

    @property
    def broll(self) -> BrollFetcher:
        if self._broll is None:
            self._broll = BrollFetcher(self.settings)
        return self._broll

    def prepare_visuals(
        self,
        script: VideoScript,
        durations_ms: list[int],
        cand: TrendCandidate | None,
        work: Path,
    ) -> list[ffmpeg_builder.SceneVisual]:
        if not self.broll.available:
            log.warning("No PEXELS_API_KEY / PIXABAY_API_KEY: using graphic cards for all scenes")
        badge = {"google_trends": "Trending", "google_news": "In the news",
                 "reddit": "Reddit", "hackernews": "Hacker News"}.get(
            cand.source if cand else "", self.niche.brand.name)
        visuals = []
        for scene, dur_ms in zip(script.scenes, durations_ms, strict=True):
            dur = dur_ms / 1000
            if scene.visual_type == "broll":
                clip = self.broll.fetch(scene.search_query, min_duration=dur)
                if clip:
                    visuals.append(ffmpeg_builder.SceneVisual("video", clip, dur))
                    continue
                log.info("No B-roll for %r; falling back to a graphic card", scene.search_query)
            card = cards.render_card(
                work / f"card_{scene.index}.png", scene.overlay_text, self.niche.brand,
                secondary=cards.first_sentence(scene.narration) if scene.visual_type ==
                "graphic_card" else "", badge=badge,
            )
            visuals.append(ffmpeg_builder.SceneVisual("image", card, dur))
        return visuals

    def pick_music(self, run_id: str) -> Path | None:
        folder = resolve_asset(self.niche.music.directory)
        tracks = sorted(p for p in folder.glob("*") if p.suffix.lower() in MUSIC_EXTS) \
            if folder.exists() else []
        if not tracks:
            log.info("No background music in %s; rendering voice only", folder)
            return None
        idx = int(hashlib.sha1(run_id.encode()).hexdigest(), 16) % len(tracks)
        return tracks[idx]
