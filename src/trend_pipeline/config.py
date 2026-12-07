"""Settings (.env) and niche (YAML) loaders."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Narration languages. "hinglish" = Hindi-English mix: Roman-script captions/copy,
# Devanagari+English text sent to a Hindi voice so it sounds natural.
Language = Literal["en", "hinglish"]
LANGUAGES: tuple[str, ...] = ("en", "hinglish")


class Settings(BaseSettings):
    """Process-wide settings loaded from environment variables / .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM
    llm_provider: Literal["gemini", "groq"] = "gemini"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash"
    groq_api_key: SecretStr | None = None
    groq_model: str = "llama-3.3-70b-versatile"

    # TTS
    tts_provider: Literal["edge", "elevenlabs", "sarvam"] = "edge"
    edge_tts_voice: str = "en-US-ChristopherNeural"
    edge_tts_voice_hinglish: str = "hi-IN-MadhurNeural"
    elevenlabs_api_key: SecretStr | None = None
    elevenlabs_voice_id: str | None = None
    sarvam_api_key: SecretStr | None = None

    # Stock media
    pexels_api_key: SecretStr | None = None
    pixabay_api_key: SecretStr | None = None

    # YouTube
    youtube_client_secrets_path: Path = Path("./secrets/youtube_client_secret.json")
    youtube_token_path: Path = Path("./secrets/youtube_token.json")
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "private"

    # Instagram
    instagram_user_id: str | None = None
    instagram_access_token: SecretStr | None = None
    instagram_graph_version: str = "v21.0"

    # Staging
    staging_provider: Literal["tunnel", "r2"] = "tunnel"
    cloudflared_bin: str = "cloudflared"
    r2_endpoint_url: str | None = None
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_bucket_name: str = "trend-video-staging"
    r2_public_base_url: str | None = None

    # Runtime
    app_env: Literal["development", "staging", "production"] = "development"
    data_dir: Path = Path(".")

    @model_validator(mode="after")
    def _force_private_outside_production(self) -> Settings:
        # SPEC 8: privacy is hard-configured to private in development and staging.
        if self.app_env != "production":
            self.youtube_privacy_status = "private"
        return self

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pipeline.db"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / ".cache"


# ---------------------------------------------------------------------------
# Niche configuration
# ---------------------------------------------------------------------------


class GoogleTrendsSource(BaseModel):
    enabled: bool = True
    geo: str = "US"


class GoogleNewsSource(BaseModel):
    enabled: bool = True
    topics: list[str] = Field(default_factory=list)
    hl: str = "en-US"
    gl: str = "US"


class RedditSource(BaseModel):
    enabled: bool = True
    subreddits: list[str] = Field(default_factory=list)
    limit: int = 25


class HackerNewsSource(BaseModel):
    enabled: bool = True
    limit: int = 30


class Sources(BaseModel):
    google_trends: GoogleTrendsSource = Field(default_factory=GoogleTrendsSource)
    google_news: GoogleNewsSource = Field(default_factory=GoogleNewsSource)
    reddit: RedditSource = Field(default_factory=RedditSource)
    hackernews: HackerNewsSource = Field(default_factory=HackerNewsSource)


class Scoring(BaseModel):
    batch_size: int = Field(default=25, ge=1, le=25)
    min_total_score: float = 50.0


class Brand(BaseModel):
    name: str = "TrendBytes"
    primary_color: str = "#FACC15"
    secondary_color: str = "#38BDF8"
    background_top: str = "#0F172A"
    background_bottom: str = "#1E293B"
    font: str = "assets/fonts/Montserrat-Bold.ttf"


class Music(BaseModel):
    directory: str = "assets/music"
    duck_db: float = -20.0


class NicheConfig(BaseModel):
    name: str
    description: str = ""
    language: Language = "en"
    keywords: list[str] = Field(default_factory=list)
    sources: Sources = Field(default_factory=Sources)
    scoring: Scoring = Field(default_factory=Scoring)
    brand: Brand = Field(default_factory=Brand)
    music: Music = Field(default_factory=Music)
    cta: str = ""


def load_niche(path: str | Path) -> NicheConfig:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return NicheConfig.model_validate(data)


def save_niche(path: str | Path, niche: NicheConfig) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(niche.model_dump(mode="json"), fh, sort_keys=False, allow_unicode=True)


def resolve_asset(path: str | Path) -> Path:
    """Resolve a niche-relative asset path against CWD first, then the project root."""
    p = Path(path)
    if p.is_absolute() or p.exists():
        return p
    return PROJECT_ROOT / p


@lru_cache
def get_settings() -> Settings:
    return Settings()
