"""Local single-user dashboard API (FastAPI, bound to 127.0.0.1).

A thin layer over the same Pipeline / Database / publish code the CLI uses.
Secrets never leave the server: /api/status only reports whether keys are set.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
from collections.abc import Callable
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator

from trend_pipeline.config import LANGUAGES, Language, NicheConfig, Settings, load_niche, save_niche
from trend_pipeline.db import Database
from trend_pipeline.generation.llm_client import LLMError
from trend_pipeline.models import PipelineStatus, RunRecord
from trend_pipeline.pipeline import Pipeline, new_run_id

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
TERMINAL = {PipelineStatus.READY_FOR_REVIEW, PipelineStatus.PUBLISHED, PipelineStatus.FAILED}
EDITABLE_STATES = {PipelineStatus.READY_FOR_REVIEW, PipelineStatus.FAILED}


class RunRequest(BaseModel):
    candidate_id: str | None = None
    language: Language | None = None  # overrides the niche language for this run


class PublishRequest(BaseModel):
    platforms: list[str] = Field(default_factory=lambda: ["youtube", "instagram"])

    @field_validator("platforms")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        bad = set(v) - {"youtube", "instagram"}
        if bad or not v:
            raise ValueError(f"platforms must be youtube and/or instagram (got {v})")
        return v


class MetadataUpdate(BaseModel):
    youtube_title: str = Field(min_length=1, max_length=70)
    youtube_description: str = Field(max_length=5000)
    youtube_tags: list[str] = Field(max_length=15)
    instagram_caption: str = Field(max_length=2200)

    @field_validator("youtube_title")
    @classmethod
    def _shorts(cls, v: str) -> str:
        if "#shorts" not in v.lower():
            raise ValueError("youtube_title must include #Shorts")
        return v


class RejectRequest(BaseModel):
    reason: str = "Rejected by reviewer"


class Jobs:
    """Tracks background work so a run can't be published twice concurrently."""

    def __init__(self):
        self._lock = threading.Lock()
        self.active: set[str] = set()
        self.discovering = False

    def start(self, key: str, target: Callable[[], None]) -> None:
        with self._lock:
            if key in self.active:
                raise HTTPException(409, f"{key} is already busy")
            self.active.add(key)

        def wrapper():
            try:
                target()
            except Exception:  # noqa: BLE001 - state is already recorded in the DB
                log.exception("Background job %s failed", key)
            finally:
                with self._lock:
                    self.active.discard(key)

        threading.Thread(target=wrapper, daemon=True, name=f"job-{key}").start()


def create_app(
    settings: Settings,
    niche_path: Path,
    pipeline_factory: Callable[[Settings, NicheConfig, Database], Pipeline] | None = None,
    publisher: Callable | None = None,
) -> FastAPI:
    app = FastAPI(title="trend-pipeline dashboard", docs_url="/api/docs", redoc_url=None)
    # Reject requests whose Host header isn't local (DNS-rebinding protection).
    app.add_middleware(TrustedHostMiddleware,
                       allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    db = Database(settings.db_path)
    jobs = Jobs()
    factory = pipeline_factory or (lambda s, n, d: Pipeline(s, n, db=d))
    if publisher is None:
        from trend_pipeline.publish.service import publish_run as publisher  # noqa: N811

    def niche() -> NicheConfig:
        try:
            return load_niche(niche_path)
        except (OSError, ValidationError, yaml.YAMLError) as exc:
            raise HTTPException(500, f"Cannot load {niche_path}: {exc}") from exc

    def run_dir(run_id: str) -> Path:
        if "/" in run_id or ".." in run_id:
            raise HTTPException(400, "invalid run id")
        return settings.runs_dir / run_id

    def get_run_or_404(run_id: str):
        rec = db.get_run(run_id)
        if rec is None:
            raise HTTPException(404, f"run {run_id} not found")
        return rec

    def read_json(path: Path):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    # ------------------------------------------------------------------ status

    @app.get("/api/status")
    def status():
        return {
            "app_env": settings.app_env,
            "llm_provider": settings.llm_provider,
            "tts_provider": settings.tts_provider,
            "staging_provider": settings.staging_provider,
            "youtube_privacy_status": settings.youtube_privacy_status,
            "configured": {
                "llm": bool(settings.gemini_api_key if settings.llm_provider == "gemini"
                            else settings.groq_api_key),
                "pexels": bool(settings.pexels_api_key),
                "pixabay": bool(settings.pixabay_api_key),
                "youtube": settings.youtube_client_secrets_path.exists(),
                "youtube_token": settings.youtube_token_path.exists(),
                "instagram": bool(settings.instagram_user_id and settings.instagram_access_token),
                "ffmpeg": shutil.which("ffmpeg") is not None,
                "cloudflared": shutil.which(settings.cloudflared_bin) is not None,
            },
            "niche": niche().name,
            "language": niche().language,
            "languages": list(LANGUAGES),
        }

    # ------------------------------------------------------------------ discover

    @app.get("/api/topics")
    def topics(limit: int = 50):
        return db.list_scored(limit=limit)

    @app.post("/api/discover")
    def discover():
        if jobs.discovering:
            raise HTTPException(409, "Discovery already running")
        jobs.discovering = True
        try:
            pipe = factory(settings, niche(), db)
            try:
                result = pipe.discover(score=True)
            except LLMError as exc:
                raise HTTPException(400, f"LLM scoring failed: {exc}") from exc
            return {"sources": result.source_status, "fetched": len(result.fetched),
                    "fresh": len(result.fresh), "topics": db.list_scored(limit=50)}
        finally:
            jobs.discovering = False

    # ------------------------------------------------------------------ runs

    @app.get("/api/runs")
    def runs(limit: int = 100):
        return [r.model_dump(mode="json") for r in db.list_runs(limit)]

    @app.post("/api/runs", status_code=202)
    def start_run(req: RunRequest):
        settings.runs_dir.mkdir(parents=True, exist_ok=True)
        run_id = new_run_id(settings.runs_dir)
        (settings.runs_dir / run_id).mkdir(parents=True)
        n = niche()
        if req.language:
            n = n.model_copy(update={"language": req.language})
        pipe = factory(settings, n, db)
        db.create_run(RunRecord(run_id=run_id, topic_hash="-", topic_title="(selecting topic)",
                                status=PipelineStatus.DISCOVERED))
        db.update_run(run_id, progress="Queued…")
        jobs.start(run_id, lambda: pipe.run(candidate_id=req.candidate_id, run_id=run_id))
        return {"run_id": run_id}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        rec = get_run_or_404(run_id)
        d = run_dir(run_id)
        return {
            "run": rec.model_dump(mode="json"),
            "progress": db.get_run_progress(run_id),
            "busy": run_id in jobs.active,
            "metadata": read_json(d / "metadata.json"),
            "validation": read_json(d / "validation.json"),
            "script": read_json(d / "script.json"),
            "has_video": (d / "video.mp4").exists(),
            "has_cover": (d / "cover.jpg").exists(),
        }

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str):
        get_run_or_404(run_id)

        async def stream():
            last = None
            for _ in range(60 * 60):  # at most ~1 hour per connection
                rec = db.get_run(run_id)
                if rec is None:
                    return
                snap = {"status": rec.status.value, "progress": db.get_run_progress(run_id),
                        "error": rec.error_message, "busy": run_id in jobs.active}
                if snap != last:
                    yield f"data: {json.dumps(snap)}\n\n"
                    last = snap
                if rec.status in TERMINAL and run_id not in jobs.active:
                    yield "event: done\ndata: {}\n\n"
                    return
                await asyncio.sleep(1)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.get("/api/runs/{run_id}/video")
    def video(run_id: str):
        path = run_dir(run_id) / "video.mp4"
        if not path.exists():
            raise HTTPException(404, "no video")
        return FileResponse(path, media_type="video/mp4")

    @app.get("/api/runs/{run_id}/cover")
    def cover(run_id: str):
        path = run_dir(run_id) / "cover.jpg"
        if not path.exists():
            raise HTTPException(404, "no cover")
        return FileResponse(path, media_type="image/jpeg")

    @app.put("/api/runs/{run_id}/metadata")
    def update_metadata(run_id: str, body: MetadataUpdate):
        rec = get_run_or_404(run_id)
        if rec.status not in EDITABLE_STATES:
            raise HTTPException(409, f"Run is {rec.status.value}; metadata is locked")
        path = run_dir(run_id) / "metadata.json"
        meta = read_json(path) or {}
        meta.update(body.model_dump())
        path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        return meta

    @app.post("/api/runs/{run_id}/approve", status_code=202)
    def approve(run_id: str, req: PublishRequest):
        rec = get_run_or_404(run_id)
        if rec.status not in EDITABLE_STATES:
            raise HTTPException(409, f"Run is {rec.status.value}; cannot publish")
        if not (run_dir(run_id) / "video.mp4").exists():
            raise HTTPException(409, "Run has no rendered video")

        def job():
            db.update_run(run_id, progress="Publishing…")
            try:
                final = publisher(settings, db, run_id, req.platforms,
                                  progress=lambda m: db.update_run(run_id, progress=m))
                db.update_run(run_id, progress=f"Publish finished: {final.status.value}")
            except Exception as exc:
                db.update_run(run_id, status=PipelineStatus.FAILED, error_message=str(exc),
                              progress=f"Publish failed: {exc}")
                raise

        jobs.start(run_id, job)
        return {"run_id": run_id, "platforms": req.platforms}

    @app.post("/api/runs/{run_id}/reject")
    def reject(run_id: str, req: RejectRequest):
        rec = get_run_or_404(run_id)
        if rec.status != PipelineStatus.READY_FOR_REVIEW:
            raise HTTPException(409, f"Run is {rec.status.value}; only reviews can be rejected")
        db.update_run(run_id, status=PipelineStatus.FAILED, error_message=req.reason,
                      progress="Rejected")
        return get_run_or_404(run_id).model_dump(mode="json")

    # ------------------------------------------------------------------ settings

    @app.get("/api/settings/niche")
    def get_niche():
        return {"path": str(niche_path), "yaml": niche_path.read_text(encoding="utf-8"),
                "config": niche().model_dump(mode="json")}

    @app.put("/api/settings/niche")
    def put_niche(body: dict):
        try:
            if "yaml" in body:
                data = yaml.safe_load(body["yaml"]) or {}
            else:
                data = body.get("config", body)
            cfg = NicheConfig.model_validate(data)
        except yaml.YAMLError as exc:
            raise HTTPException(422, f"Invalid YAML: {exc}") from exc
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json())) from exc
        if "yaml" in body:
            niche_path.write_text(body["yaml"], encoding="utf-8")  # keep user's comments
        else:
            save_niche(niche_path, cfg)
        return cfg.model_dump(mode="json")

    # ------------------------------------------------------------------ frontend

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    return app
