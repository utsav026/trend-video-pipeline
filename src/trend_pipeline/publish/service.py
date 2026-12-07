"""Publish a staged run to YouTube and/or Instagram, recording results in SQLite."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path

from trend_pipeline.config import Settings
from trend_pipeline.db import Database
from trend_pipeline.models import PipelineStatus, RunRecord
from trend_pipeline.publish.instagram import InstagramPublisher
from trend_pipeline.publish.storage import StagingHost, make_host, staged
from trend_pipeline.publish.youtube import YouTubeUploader

log = logging.getLogger(__name__)

PUBLISHABLE = {PipelineStatus.READY_FOR_REVIEW, PipelineStatus.FAILED, PipelineStatus.PUBLISHED}


class PublishError(RuntimeError):
    pass


def load_staged(settings: Settings, run_id: str) -> tuple[Path, dict]:
    run_dir = settings.runs_dir / run_id
    video, meta, val = run_dir / "video.mp4", run_dir / "metadata.json", run_dir / "validation.json"
    if not video.exists() or not meta.exists():
        raise PublishError(f"Run {run_id} has no rendered video/metadata in {run_dir}")
    if not val.exists() or not json.loads(val.read_text())["ok"]:
        raise PublishError(f"Run {run_id} did not pass validation; refusing to publish")
    return video, json.loads(meta.read_text(encoding="utf-8"))


def publish_run(
    settings: Settings,
    db: Database,
    run_id: str,
    platforms: list[str],
    progress: Callable[[str], None] | None = None,
    youtube: YouTubeUploader | None = None,
    instagram: InstagramPublisher | None = None,
    host: StagingHost | None = None,
) -> RunRecord:
    """Publish to each platform not already done. Successful ids are kept even if another
    platform fails; any failure marks the run FAILED with the error message."""
    say = progress or log.info
    rec = db.get_run(run_id)
    if rec is None:
        raise PublishError(f"Unknown run_id {run_id}")
    if rec.status not in PUBLISHABLE:
        raise PublishError(f"Run {run_id} is {rec.status.value}; it must be READY_FOR_REVIEW")
    video, meta = load_staged(settings, run_id)
    errors: list[str] = []

    if "youtube" in platforms and not rec.youtube_video_id:
        say("Publishing to YouTube Shorts…")
        try:
            vid = (youtube or YouTubeUploader(settings)).upload(video, meta)
            db.update_run(run_id, youtube_video_id=vid)
            say(f"YouTube: https://youtube.com/shorts/{vid}")
        except Exception as exc:  # noqa: BLE001 - recorded on the run
            log.error("YouTube publish failed: %s", exc)
            errors.append(f"youtube: {exc}")

    if "instagram" in platforms and not rec.instagram_media_id:
        say("Publishing to Instagram Reels…")
        try:
            pub = instagram or InstagramPublisher(
                settings.instagram_user_id or "",
                settings.instagram_access_token.get_secret_value()
                if settings.instagram_access_token else "",
                settings.instagram_graph_version,
            )
            with staged(host or make_host(settings), video) as url:
                say(f"Staged video for Meta at {url.split('/')[2]}")
                media_id = asyncio.run(pub.publish(url, meta["instagram_caption"]))
            db.update_run(run_id, instagram_media_id=media_id)
            say(f"Instagram media id: {media_id}")
        except Exception as exc:  # noqa: BLE001 - recorded on the run
            log.error("Instagram publish failed: %s", exc)
            errors.append(f"instagram: {exc}")

    if errors:
        db.update_run(run_id, status=PipelineStatus.FAILED, error_message="; ".join(errors))
    else:
        db.update_run(run_id, status=PipelineStatus.PUBLISHED, error_message=None)
    final = db.get_run(run_id)
    assert final is not None
    return final
