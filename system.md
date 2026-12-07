Phase 1 Specification: Automated Trending-Topic Short-Form Video Pipeline (Instagram Reels & YouTube Shorts)
Technical specification and implementation plan for Claude Code to execute the development of an automated short-form video generation and distribution pipeline.
1. Project Overview & Phase 1 Goal
Objective
Build a modular, automated Python pipeline that continuously discovers trending topics within a configured niche, selects the highest-potential candidate via structured LLM evaluation, drafts a 30–45 second script with an original analytical angle, renders a 1080x1920 (9:16) vertical video combining motion graphics, B-roll, and word-level animated subtitles via FFmpeg, and manages publication to YouTube Shorts and Instagram Reels.
Zero-Cost Principle
Every default component of this pipeline must be free to use: no paid APIs, no credit card required. Paid providers (ElevenLabs, Sarvam, Cloudflare R2/S3) remain available only as optional, swappable adapters and are never required. Free-tier constraints (LLM rate limits, YouTube 10,000-unit daily quota) are handled with retries and backoff.
Target Audience & Execution Intent
This document serves as the implementation-ready specification (SPEC.md) for Claude Code. It contains strict data models, external interface contracts, error-handling behaviors, and milestone acceptance criteria to execute without architectural ambiguity.
Phase 1 Scope (In-Scope)
Trend Ingestion: Feed ingestion across Google Trends RSS, Google News RSS, Reddit JSON endpoints, and Hacker News Firebase API.
Topic Deduplication & Persistence: SQLite persistence layer tracking candidate hashes, execution runs, and rolling 14-day deduplication.
LLM Scoring & Scriptwriting: Strict JSON-schema topic scoring and scriptwriting focused on non-reused, insight-driven commentary.
Voiceover & Word-Level Timing: Swappable TTS architecture with default zero-cost edge-tts and optional ElevenLabs/Sarvam adapters. Extraction of precise word-level subtitle timings.
Visual Generation & Assembly: Pexels/Pixabay stock footage fetching alongside Pillow/Playwright programmatic graphic cards, composed via headless FFmpeg with audio ducking and animated subtitle burning.
Platform Distribution: Staging/dry-run safety validation alongside native publishers for YouTube Data API v3 and Instagram Graph API (Reels).
CLI Interface: Command-line orchestration built with Typer and Rich.
Local Web Dashboard (Milestone 7): Single-user, localhost-only FastAPI backend plus a lightweight frontend (plain HTML/JS, no build step) to discover topics, watch run progress, review/edit/approve videos, view history, and edit niche settings. It is a thin layer over the same code and SQLite database as the CLI; the CLI remains fully functional on its own.
Out of Scope (Phase 2 Roadmap)
Multi-tenant or multi-account web interface, authentication, and hosted/cloud dashboards.
AI synthetic talking-head avatars (HeyGen, D-ID).
Full-motion generative diffusion video models (Runway Gen-3, Luma Dream Machine, Google Veo).
Social metric ingestion and automated reinforcement learning feedback loops.
Multi-user billing and subscription infrastructure.
2. Recommended Tech Stack
Layer
Choice
Justification
Language & Runtime
Python 3.12+
Native support for modern asynchronous I/O, robust AI/media libraries, and strict type hinting.
CLI Framework
Typer + Rich
Self-documenting commands, native flag parsing, progress spinners, and colored terminal logs.
Data Validation
Pydantic v2
High-performance serialization, runtime type safety, and direct JSON Schema integration for LLMs.
Database
SQLite (via sqlite3)
Zero-configuration file-based storage suited for single-node operation; clean path to PostgreSQL.
LLM Provider
Swappable (Gemini / Groq)
Extremely high token throughput, reliable JSON mode, and low latency for ingestion filtering.
Voiceover (TTS)
edge-tts (Default)
Zero-cost production-quality neural voices with native word-boundary event callbacks.
Captions / Timing
ASS Subtitle Spec
Full styling control (colors, margins, font sizing) and native ASS karaoke tags (\k) for word highlighting.
Visual Assets
Pexels API + Pillow
High-resolution vertical stock footage paired with deterministic, programmatic typography cards.
Video Engine
FFmpeg 6.0+
Headless media composition, filter graph manipulation, audio ducking, and hardware-accelerated H.264 encoding.
Staging Storage
Local HTTP server + Cloudflare Quick Tunnel (cloudflared, default); Cloudflare R2 / AWS S3 (optional adapter)
Instagram Graph API needs a public HTTPS video_url. A temporary free quick tunnel (no account, no card) exposes ./runs/<id>/video.mp4 during the upload only. R2/S3 remain a pluggable alternative.
Music & Fonts
YouTube Audio Library / Pixabay Music; Montserrat (Google Fonts, OFL)
Royalty-free and license-free for commercial use; stored in assets/.
Dashboard
FastAPI + plain HTML/JS
Free, localhost-only, no build step; reuses pipeline modules and SQLite.
Publishing APIs
Official SDKs & HTTP
google-api-python-client for YouTube Data API v3; asynchronous httpx for Meta Graph API.

3. End-to-End Pipeline Architecture
[RSS / Reddit / HN Feeds]
            │
            ▼
┌───────────────────────┐
│ 1. Discovery & Dedup  │ ◄── SQLite (14-Day History)
└───────────┬───────────┘
            │ TrendCandidate[]
            ▼
┌───────────────────────┐
│ 2. LLM Trend Scorer   │ ──► Drops low-potential / duplicate topics
└───────────┬───────────┘
            │ ScoredTopic
            ▼
┌───────────────────────┐
│ 3. Script & Storyboard│ ──► Hook (0-3s), Core Insight (3-35s), CTA (35-45s)
└───────────┬───────────┘
            │ VideoScript JSON
            ▼
┌───────────────────────┐
│ 4. Voiceover & Timing │ ──► edge-tts ──► Audio (.mp3) + word timings ──► .ass
└───────────┬───────────┘
            │
            ▼
┌───────────────────────┐
│ 5. Visual Asset Prep  │ ──► Pexels B-Roll + Pillow Graphic Cards
└───────────┬───────────┘
            │
            ▼
┌───────────────────────┐
│ 6. FFmpeg Composition │ ──► Scale/Crop 9:16 + Audio Ducking + Burn Subtitles
└───────────┬───────────┘
            │
            ▼
┌───────────────────────┐     [--dry-run]     ┌────────────────────────┐
│ 7. Approval & Publish │ ──────────────────► │ ./runs/<id>/ (Staged)  │
└───────────┬───────────┘                     └────────────────────────┘
            │ [--auto-publish]
            ├──► YouTube Data API v3 (Shorts)
            └──► Cloudflare R2 ──► Meta Graph API (Reels)
Stage 1: Trend Discovery & Deduplication
Ingest items across configured niche sources: Google Trends Daily RSS, Google News RSS topic feeds, targeted Subreddit /hot.json listings (falling back to the free r/{subreddit}/hot.rss endpoint if Reddit returns 403/429), and the Hacker News Firebase top-stories endpoint.
Parse raw payloads into normalized TrendCandidate objects.
Compute a deduplication hash using the normalized lower-case alphanumeric string of the title.
Query SQLite: Reject candidates matching an identical hash or demonstrating high string similarity (>0.85 Jaro-Winkler) against topics processed within the last 14 rolling days.
Stage 2: Trend Scoring & Topic Selection
Batch up to 25 candidate items into an LLM scoring prompt.
Direct the model to evaluate each item on a 0–100 scale based on:
Freshness (25%): Immediacy and novelty within the current 24-hour cycle.
Short-Form Virality/Hook Potential (35%): Potential to generate a compelling pattern interrupt in the first 3 seconds.
Niche Alignment (25%): Relevance to target audience boundaries defined in config/niche.yaml.
Fact-Checkability (15%): Verifiability of underlying data points and claims.
The system selects the highest-scoring candidate, writes the evaluation scores and rationale to the local database, and marks the topic as active.
Stage 3: Script & Storyboard Generation
Generate a production-ready vertical video script using structured LLM output conforming to VideoScript:
Hook (0–3 seconds): Bold pattern-interrupt opening sentence designed to stop feed scrolling.
Core Insight (3–35 seconds): Non-obvious context, critical analysis, or underlying mechanics. The script must synthesize insights rather than recite raw headlines to comply with platform original-content policies.
Takeaway / CTA (35–45 seconds): Concluding insight or audience question triggering comments.
Scene Breakdown: 4 to 6 distinct scenes (enforced by the VideoScript model), each containing spoken audio, target visual archetype (broll or graphic_card), screen text overlays, and stock search queries.
Platform Copy: Title (max 70 chars with #Shorts), detailed description, tags, and Instagram caption with 5–8 targeted hashtags.
Stage 4: Voiceover & Word-Level Captions
Synthesize spoken narration using the configured TTS provider.
When using edge-tts, hook into the WordBoundary callback event to record exact start and end millisecond timestamps for each spoken word. If the installed edge-tts version/voice only emits SentenceBoundary events, fall back to distributing word times proportionally across each sentence's duration (and log a warning).
Format timestamps into an Advanced SubStation Alpha (.ass) subtitle script:
Display 3–4 words per subtitle event centered on the vertical axis (Alignment=2 or Alignment=5 positioned at MarginV=500 to 700).
Ensure subtitles remain within the 1080x1920 short-form safe zone: avoid the top 15% (header/search), bottom 20% (caption overlays, audio track info), and right 15% (engagement icons).
Apply primary text styling (#FFFFFF with subtle drop shadow or outline) and apply active-word highlight coloring (#FACC15 or #38BDF8) using ASS secondary color fill tags (\k).
Stage 5: Visual Asset Fetching & Card Generation
Iterate through the scene definitions in the VideoScript:
B-Roll Pipeline: Send search_query to the Pexels/Pixabay Video Search API filtering for orientation=portrait and minimum dimensions 1080x1920. Download and locally cache matching clips.
Graphic Card Pipeline: If visual_type == "graphic_card", generate a 1080x1920 image via Pillow. Render a deep neutral gradient background (#0F172A to #1E293B), a brand/source accent badge, a bold central stat callout, and secondary explanatory text.
Match and loop visual durations to align with corresponding audio scene durations.
Stage 6: Video Assembly & Rendering (FFmpeg)
Normalize and transform all visual assets via FFmpeg filter graphs:
Scale and center-crop video sources to 1080x1920: scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920.
For static cards, apply a slow cinematic zoom-in over time (zoompan).
Merge video segments sequentially via the concat demuxer.
Mix audio tracks:
Voiceover channel maintained at 0 dB gain.
Background music loop automatically ducked to -20 dB during voiceover intervals using the sidechaincompress or volume filter.
Burn in the styled .ass subtitle file using -vf "ass=captions.ass".
Encode output strictly matching mobile delivery standards:
Container: MP4
Video Codec: libx264, profile high, level 4.2, pixel format yuv420p, progressive scan, closed GOP (-g 60).
Audio Codec: aac, 48 kHz sampling rate, 128 kbps bitrate, stereo.
Faststart: Apply -movflags +faststart to move the moov atom to the beginning of the file, fulfilling Instagram Reels API specifications.
Execute validation via ffprobe: Confirm video stream is 1080x1920, framerate is 30 fps, duration is between 5 and 60 seconds, and total file size is < 100 MB.
Stage 7: Approval Gate & Social Auto-Publishing
Staging Gate (Default): Write final assets (video.mp4, cover.jpg, metadata.json) to ./runs/<run_id>/. Update SQLite record state to READY_FOR_REVIEW. Terminate execution unless --auto-publish is passed via CLI.
YouTube Shorts Flow: Authenticate via client_secrets.json and OAuth token cache. Dispatch videos.insert through the Google API Python Client. Default to private upload status (YOUTUBE_PRIVACY_STATUS=private). Keep quota constraints in mind: videos.insert consumes 1,600 units per request out of the default 10,000 daily project allocation (per the YouTube Data API Quota Calculator).
Instagram Reels Flow:
Expose video.mp4 at a public HTTPS URL via the default free host: start a local static HTTP server on ./runs/<run_id>/ and open a Cloudflare Quick Tunnel (`cloudflared tunnel --url http://localhost:<port>`), reading the generated *.trycloudflare.com URL. (Optional adapter: upload to S3/Cloudflare R2 instead.) The host machine must stay online until the container reaches FINISHED and publishing completes.
Implement the three-step Meta Content Publishing protocol:
Call POST /{ig-user-id}/media passing media_type=REELS, video_url, caption, and share_to_feed=true.
Poll GET /{container-id}?fields=status_code every 20 seconds (up to 5 minutes) until the status transitions to FINISHED (fail on ERROR or EXPIRED).
Call POST /{ig-user-id}/media_publish passing creation_id={container-id}.
Tear down the tunnel/local server (or delete the staging object if the R2/S3 adapter is used) upon publishing confirmation or failure.
4. Repository Structure
trend-video-pipeline/
├── pyproject.toml
├── .env.example
├── README.md
├── config/
│   └── niche.yaml              # Niche keywords, subreddits, RSS feeds, brand colors, CTA
├── assets/
│   ├── fonts/                  # Bold sans-serif TTF fonts (e.g., Montserrat-Bold.ttf)
│   └── music/                  # Royalty-free background loops
├── src/
│   └── trend_pipeline/
│       ├── __init__.py
│       ├── cli.py              # Typer CLI entrypoint
│       ├── config.py           # Pydantic Settings loader
│       ├── db.py               # SQLite schema & CRUD helpers
│       ├── models.py           # Pydantic data contracts
│       ├── discovery/
│       │   ├── __init__.py
│       │   ├── sources.py      # Google Trends, News RSS, Reddit, HN fetchers
│       │   └── scorer.py       # Deduplication + LLM scoring
│       ├── generation/
│       │   ├── __init__.py
│       │   ├── llm_client.py   # Swappable Gemini/Groq structured-output wrapper
│       │   └── scriptwriter.py # Hook + scene storyboard + metadata generator
│       ├── media/
│       │   ├── __init__.py
│       │   ├── tts.py          # edge-tts + swappable TTS interface
│       │   ├── captions.py     # Word timestamps -> styled .ass generator
│       │   ├── broll.py        # Pexels/Pixabay fetcher
│       │   └── cards.py        # Pillow/Playwright graphic card renderer
│       ├── render/
│       │   ├── __init__.py
│       │   ├── ffmpeg_builder.py # FFmpeg composition & audio ducking
│       │   └── validator.py    # ffprobe compliance checker
│       ├── publish/
│       │   ├── __init__.py
│       │   ├── storage.py      # Staging host: local server + cloudflared tunnel (default), R2/S3 (optional)
│       │   ├── youtube.py      # YouTube Data API v3 uploader
│       │   └── instagram.py    # Meta Graph API Reels container + polling + publish
│       └── web/
│           ├── __init__.py
│           ├── api.py          # FastAPI app (localhost only), wraps pipeline functions
│           └── static/         # index.html, app.js, style.css (dashboard UI)
├── tests/
│   ├── conftest.py
│   ├── test_discovery.py
│   ├── test_scriptwriter.py
│   ├── test_captions.py
│   ├── test_validator.py
│   ├── test_ffmpeg_builder.py
│   ├── test_publishers.py
│   └── test_api.py
└── runs/                       # Local artifacts per run_id (gitignored)
5. Core Data Contracts (Pydantic Models)
Claude Code must implement these exact schemas within src/trend_pipeline/models.py:

from datetime import datetime
from enum import Enum
from typing import Literal
from pydantic import BaseModel, Field, HttpUrl

class PipelineStatus(str, Enum):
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
    youtube_tags: list[str] = Field(max_items=15)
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
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
6. Environment Variables (.env.example)
# LLM Orchestration
LLM_PROVIDER=gemini                     # Options: 'gemini' | 'groq'
GEMINI_API_KEY=AIzaSy...                # Required if LLM_PROVIDER=gemini
GROQ_API_KEY=gsk_...                    # Required if LLM_PROVIDER=groq

# Text-to-Speech (TTS)
TTS_PROVIDER=edge                       # Options: 'edge' | 'elevenlabs' | 'sarvam'
EDGE_TTS_VOICE=en-US-ChristopherNeural  # High quality, natural male voice
ELEVENLABS_API_KEY=                     # Required if TTS_PROVIDER=elevenlabs
ELEVENLABS_VOICE_ID=                    # Optional override
SARVAM_API_KEY=                         # Required if TTS_PROVIDER=sarvam

# Media Asset APIs
PEXELS_API_KEY=your_pexels_key_here     # Required for vertical B-roll queries (free key)
PIXABAY_API_KEY=                        # Optional fallback stock provider

# YouTube Publishing (Google Data API v3)
YOUTUBE_CLIENT_SECRETS_PATH=./secrets/youtube_client_secret.json
YOUTUBE_TOKEN_PATH=./secrets/youtube_token.json
YOUTUBE_PRIVACY_STATUS=private          # 'private' | 'unlisted' | 'public'

# Meta / Instagram Graph API
INSTAGRAM_USER_ID=17841400000000000     # IG Business/Creator account connected to Page
INSTAGRAM_ACCESS_TOKEN=EAAG...          # Long-lived User/Page access token

# Staging Host for Meta Uploads
STAGING_PROVIDER=tunnel                 # Options: 'tunnel' (free, default) | 'r2'
CLOUDFLARED_BIN=cloudflared             # Path to cloudflared binary (tunnel mode)

# Optional: Cloudflare R2 / AWS S3 (only if STAGING_PROVIDER=r2)
R2_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com
R2_ACCESS_KEY_ID=                       # S3-compatible Access Key ID
R2_SECRET_ACCESS_KEY=                   # S3-compatible Secret Access Key
R2_BUCKET_NAME=trend-video-staging
R2_PUBLIC_BASE_URL=https://pub-<id>.r2.dev
7. CLI Commands & Execution Workflow
The pipeline exposes a clean CLI via Typer within src/trend_pipeline/cli.py:

# 1. Discover top trending candidates and output ranked table
poetry run trend-pipeline discover --niche config/niche.yaml

# 2. Execute end-to-end dry run: fetch, score, generate script, render, and validate
poetry run trend-pipeline run --niche config/niche.yaml --dry-run

# 3. Publish a previously validated run ID to social destinations
poetry run trend-pipeline publish --run-id run_20250215_143022 --platforms youtube,instagram

# 4. Fully unattended cron-driven execution (bypasses staging gate)
poetry run trend-pipeline run --niche config/niche.yaml --auto-publish

# 5. Launch the local review dashboard (http://127.0.0.1:8000)
poetry run trend-pipeline serve
8. Guardrails, Error Handling & Operational Safety
Deduplication Logic
Every ingested topic is evaluated against runs and candidate_history SQLite tables.
Topics published or staged within the last 14 days are discarded before scoring. Titles are normalized (stripped of punctuation, lowered, and stop words removed) to prevent minor rewrites of the same story from repeating.
Exponential Backoff & Polling Timeouts
All external HTTP requests (RSS feeds, LLM APIs, stock media providers) are wrapped with 3 retry attempts with exponential backoff (tenacity library: wait_exponential(multiplier=1, min=2, max=10)).
The Instagram video container status poll enforces a hard 5-minute timeout window. If the state does not transition to FINISHED within 300 seconds, the run logs an ERROR, transitions to FAILED, and tears down the tunnel/temporary staging asset.
Production Safety Defaults
YOUTUBE_PRIVACY_STATUS is hard-configured to private in development and staging environments.
The pipeline stops at READY_FOR_REVIEW unless the explicit --auto-publish flag is provided.
Content Policy Protection
The LLM system prompt explicitly restricts hallucinated statistics and prohibits giving medical, legal, or financial advice.
Prompts enforce that narrations provide original analysis, context, or systemic explanations rather than verbatim reproduction of news articles, safeguarding channels from YouTube's reused content penalties.
9. Implementation Plan & Acceptance Criteria (For Claude Code)
┌────────────────────────────────────────────────────────┐
│ Milestone 1: Environment & Architecture Foundations    │
├────────────────────────────────────────────────────────┤
│ Milestone 2: Discovery, Ingestion & Deduplication      │
├────────────────────────────────────────────────────────┤
│ Milestone 3: Scriptwriting Engine & Audio Timing       │
├────────────────────────────────────────────────────────┤
│ Milestone 4: Visual Generation & FFmpeg Composition    │
├────────────────────────────────────────────────────────┤
│ Milestone 5: Social Publishing & Object Storage        │
├────────────────────────────────────────────────────────┤
│ Milestone 6: System Hardening & Documentation          │
├────────────────────────────────────────────────────────┤
│ Milestone 7: Local Web Dashboard (FastAPI + HTML/JS)   │
└────────────────────────────────────────────────────────┘
Milestone 1: Environment & Architecture Foundations
Set up pyproject.toml with dependencies: typer, rich, pydantic, pydantic-settings, httpx, feedparser, pillow, edge-tts, google-api-python-client, tenacity, fastapi, uvicorn, jarowinkler (or rapidfuzz), pyyaml; boto3 as an optional extra (R2/S3 adapter only). System prerequisites: FFmpeg 6.0+ and cloudflared.
Create src/trend_pipeline/config.py using pydantic-settings to load .env variables and config/niche.yaml.
Implement src/trend_pipeline/db.py to initialize SQLite tables (runs, candidates) and handle state updates.
Scaffold cli.py with placeholder Typer subcommands.
Acceptance Criteria: Running poetry run trend-pipeline --help outputs the expected subcommand hierarchy without errors.
Milestone 2: Discovery, Ingestion & Deduplication
Implement RSS fetchers for Google Trends and Google News within discovery/sources.py.
Implement unauthenticated Reddit JSON fetching (r/{subreddit}/hot.json) and Hacker News Firebase fetcher.
Implement 14-day SQLite deduplication check.
Implement discovery/scorer.py wrapping the LLM provider to score candidates into ScoredTopic objects.
Acceptance Criteria: Running poetry run trend-pipeline discover --niche config/niche.yaml fetches across all sources, writes candidates to SQLite, and prints a formatted Rich table containing the top 5 ranked topics.
Milestone 3: Scriptwriting Engine & Audio Timing
Implement generation/scriptwriter.py utilizing structured JSON outputs to generate VideoScript instances matching the 30–45s short-form schema.
Implement media/tts.py to synthesize speech using edge-tts and collect word-level boundary events.
Implement media/captions.py to convert word timestamps into an .ass subtitle file with 3–4 word chunking and highlight color formatting.
Acceptance Criteria: Unit tests in tests/test_captions.py verify word-boundary alignment and valid .ass script generation.
Milestone 4: Visual Generation & FFmpeg Composition
Implement media/broll.py to query the Pexels API and download 1080x1920 portrait video clips.
Implement media/cards.py using Pillow to render clean 1080x1920 graphic cards for statistical callouts.
Implement render/ffmpeg_builder.py: Concatenate video assets, apply audio ducking for background music, burn in .ass subtitles, and encode to H.264/AAC with -movflags +faststart.
Implement render/validator.py running ffprobe to verify video dimensions, duration, and encoding standards.
Acceptance Criteria: Running trend-pipeline run --niche config/niche.yaml --dry-run successfully creates a valid, playable 1080x1920 MP4 file in ./runs/<run_id>/ with burned captions and verified audio levels.
Milestone 5: Social Publishing & Object Storage
Implement publish/storage.py with a common staging-host interface: default local HTTP server + cloudflared quick tunnel yielding a public HTTPS URL; optional boto3 adapter for Cloudflare R2/S3.
Implement publish/youtube.py with OAuth token caching to upload videos using the YouTube Data API v3.
Implement publish/instagram.py executing the 3-step Reels publishing flow with polling and timeout safeguards.
Acceptance Criteria: Running tests/test_publishers.py passes all mocked API interactions for YouTube insertion, tunnel/R2 staging, and Instagram container polling.
Milestone 6: System Hardening & Documentation
Create a complete README.md documenting installation prerequisites: system FFmpeg 6.0+, YouTube API OAuth client credentials configuration, Meta Developer App configuration (instagram_content_publish), and systemd/cron automation setup.
Add full test coverage across discovery, caption parsing, and FFmpeg filter-graph generation.
Acceptance Criteria: Full test suite passes via poetry run pytest. Complete dry-run execution runs from discovery through to local artifact rendering and verification without manual intervention.
Milestone 7: Local Web Dashboard
Implement web/api.py (FastAPI, bound to 127.0.0.1 only) exposing endpoints to: list/rank discovered topics, start a run, stream run status, fetch run artifacts (video, cover, metadata), edit metadata, approve/reject and publish, list history, and read/write config/niche.yaml. API keys are never returned to the client.
Implement web/static/ (plain HTML/JS/CSS) with screens: Discover, Run Progress, Review & Approve (video player, editable title/description/caption, Approve & Publish / Reject), History, Settings.
Add `trend-pipeline serve` CLI command to launch the dashboard.
Acceptance Criteria: `poetry run trend-pipeline serve` opens a working dashboard at http://127.0.0.1:8000 where a user can run the pipeline, preview the rendered video, and approve a publish; tests/test_api.py passes. The CLI continues to work independently.
Defaults decided: Poetry for dependency management; plain HTML/JS for the frontend (React can be swapped in later).

