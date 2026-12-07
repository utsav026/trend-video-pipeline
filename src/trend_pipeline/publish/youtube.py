"""YouTube Data API v3 uploader (videos.insert = 1,600 quota units of 10,000/day)."""

from __future__ import annotations

import logging
from pathlib import Path

from trend_pipeline.config import Settings

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CATEGORY_SCIENCE_TECH = "28"
CHUNK = 8 * 1024 * 1024


class YouTubeError(RuntimeError):
    pass


def load_credentials(secrets_path: Path, token_path: Path, interactive: bool = True):
    """Load cached OAuth token, refreshing or running the browser flow as needed."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if not secrets_path.exists():
            raise YouTubeError(f"YouTube client secrets not found at {secrets_path}")
        if not interactive:
            raise YouTubeError("No valid YouTube token; run `trend-pipeline youtube-auth` once.")
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    token_path.chmod(0o600)
    return creds


def build_body(metadata: dict, privacy: str) -> dict:
    title = metadata["youtube_title"]
    if "#shorts" not in title.lower():
        title = f"{title[:61].rstrip()} #Shorts"
    return {
        "snippet": {
            "title": title[:100],
            "description": metadata.get("youtube_description", "")[:5000],
            "tags": metadata.get("youtube_tags", [])[:15],
            "categoryId": CATEGORY_SCIENCE_TECH,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        },
    }


class YouTubeUploader:
    def __init__(self, settings: Settings, service=None, interactive: bool = True):
        self.settings = settings
        self._service = service
        self.interactive = interactive

    @property
    def service(self):
        if self._service is None:
            from googleapiclient.discovery import build

            creds = load_credentials(self.settings.youtube_client_secrets_path,
                                     self.settings.youtube_token_path, self.interactive)
            self._service = build("youtube", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def upload(self, video: Path, metadata: dict) -> str:
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload

        privacy = self.settings.youtube_privacy_status
        body = build_body(metadata, privacy)
        media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=CHUNK, resumable=True)
        request = self.service.videos().insert(part="snippet,status", body=body, media_body=media)
        log.info("Uploading to YouTube (%s)…", privacy)
        try:
            response = None
            while response is None:
                status, response = request.next_chunk()
                if status:
                    log.info("YouTube upload %d%%", int(status.progress() * 100))
        except HttpError as exc:
            reason = ""
            try:
                reason = exc.error_details[0].get("reason", "")  # type: ignore[index]
            except (IndexError, AttributeError, TypeError):
                pass
            if reason == "quotaExceeded" or "quota" in str(exc).lower():
                raise YouTubeError(
                    "YouTube daily quota exceeded (videos.insert costs 1,600 of 10,000 units). "
                    "Try again after the quota resets at midnight Pacific time."
                ) from exc
            raise YouTubeError(f"YouTube upload failed: {exc}") from exc
        video_id = response.get("id")
        if not video_id:
            raise YouTubeError(f"YouTube returned no video id: {response}")
        log.info("YouTube upload complete: %s", video_id)
        return video_id
