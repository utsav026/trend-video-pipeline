from __future__ import annotations

import json
import sys
import textwrap
import threading
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from trend_pipeline.models import PipelineStatus, RunRecord
from trend_pipeline.publish import instagram as ig
from trend_pipeline.publish import service, storage, youtube

GRAPH = "https://graph.facebook.com/v21.0"


# ------------------------------------------------------------------ YouTube


def fake_youtube_service(progress_steps=2, video_id="yt123"):
    svc = MagicMock()
    request = MagicMock()
    status = MagicMock()
    status.progress.return_value = 0.5
    request.next_chunk.side_effect = [(status, None)] * (progress_steps - 1) + [
        (None, {"id": video_id})
    ]
    svc.videos.return_value.insert.return_value = request
    return svc, request


def test_youtube_upload_inserts_private_short(settings, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 100)
    svc, request = fake_youtube_service()
    meta = {"youtube_title": "Chips explained", "youtube_description": "d",
            "youtube_tags": ["a", "b"]}

    vid = youtube.YouTubeUploader(settings, service=svc).upload(video, meta)

    assert vid == "yt123"
    kwargs = svc.videos.return_value.insert.call_args.kwargs
    assert kwargs["part"] == "snippet,status"
    assert kwargs["body"]["status"]["privacyStatus"] == "private"
    assert kwargs["body"]["snippet"]["title"] == "Chips explained #Shorts"
    assert kwargs["body"]["snippet"]["categoryId"] == "28"
    assert request.next_chunk.call_count == 2


def test_youtube_privacy_forced_private_outside_production(monkeypatch):
    from trend_pipeline.config import Settings

    s = Settings(_env_file=None, youtube_privacy_status="public", app_env="development")
    assert s.youtube_privacy_status == "private"
    s = Settings(_env_file=None, youtube_privacy_status="public", app_env="production")
    assert s.youtube_privacy_status == "public"


def test_youtube_quota_error_is_explained(settings, tmp_path):
    from googleapiclient.errors import HttpError

    video = tmp_path / "v.mp4"
    video.write_bytes(b"0")
    svc, request = fake_youtube_service()
    resp = MagicMock(status=403, reason="Forbidden")
    content = json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}],
                                    "message": "quota"}}).encode()
    request.next_chunk.side_effect = HttpError(resp, content)
    with pytest.raises(youtube.YouTubeError, match="quota exceeded"):
        youtube.YouTubeUploader(settings, service=svc).upload(video, {"youtube_title": "t"})


# ------------------------------------------------------------------ Instagram


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def publisher(clock: FakeClock, **kw):
    return ig.InstagramPublisher("1784", "tok", sleep=clock.sleep, clock=clock.now, **kw)


@respx.mock
async def test_instagram_three_step_flow_polls_until_finished():
    clock = FakeClock()
    create = respx.post(f"{GRAPH}/1784/media").mock(
        return_value=httpx.Response(200, json={"id": "c1"}))
    poll = respx.get(f"{GRAPH}/c1").mock(side_effect=[
        httpx.Response(200, json={"status_code": "IN_PROGRESS"}),
        httpx.Response(200, json={"status_code": "IN_PROGRESS"}),
        httpx.Response(200, json={"status_code": "FINISHED"}),
    ])
    pub = respx.post(f"{GRAPH}/1784/media_publish").mock(
        return_value=httpx.Response(200, json={"id": "m9"}))

    media_id = await publisher(clock).publish("https://x.trycloudflare.com/v.mp4", "cap #a")

    assert media_id == "m9"
    body = dict(httpx.QueryParams(create.calls[0].request.content.decode()))
    assert body == {"media_type": "REELS", "video_url": "https://x.trycloudflare.com/v.mp4",
                    "caption": "cap #a", "share_to_feed": "true", "access_token": "tok"}
    assert poll.call_count == 3
    assert clock.sleeps == [20.0, 20.0]
    assert "creation_id=c1" in pub.calls[0].request.content.decode()


@respx.mock
async def test_instagram_poll_times_out_after_5_minutes():
    clock = FakeClock()
    respx.post(f"{GRAPH}/1784/media").mock(return_value=httpx.Response(200, json={"id": "c1"}))
    respx.get(f"{GRAPH}/c1").mock(
        return_value=httpx.Response(200, json={"status_code": "IN_PROGRESS"}))
    publish = respx.post(f"{GRAPH}/1784/media_publish")

    with pytest.raises(ig.InstagramError, match="within 300s"):
        await publisher(clock).publish("https://u/v.mp4", "c")
    assert clock.t <= 300
    assert len(clock.sleeps) == 15  # 15 x 20 s
    assert not publish.called


@respx.mock
@pytest.mark.parametrize("status", ["ERROR", "EXPIRED"])
async def test_instagram_container_error_fails_fast(status):
    clock = FakeClock()
    respx.post(f"{GRAPH}/1784/media").mock(return_value=httpx.Response(200, json={"id": "c1"}))
    respx.get(f"{GRAPH}/c1").mock(
        return_value=httpx.Response(200, json={"status_code": status, "status": "bad codec"}))
    with pytest.raises(ig.InstagramError, match=status):
        await publisher(clock).publish("https://u/v.mp4", "c")
    assert clock.sleeps == []


@respx.mock
async def test_instagram_graph_error_message_surfaces():
    respx.post(f"{GRAPH}/1784/media").mock(return_value=httpx.Response(
        400, json={"error": {"message": "Invalid OAuth access token."}}))
    with pytest.raises(ig.InstagramError, match="Invalid OAuth"):
        await publisher(FakeClock()).publish("https://u/v.mp4", "c")


def test_instagram_requires_credentials():
    with pytest.raises(ig.InstagramError):
        ig.InstagramPublisher("", "")


# ------------------------------------------------------------------ staging


FAKE_CLOUDFLARED = textwrap.dedent("""\
    import sys, time
    print("INF Requesting new quick Tunnel on trycloudflare.com...", flush=True)
    print("INF |  https://quiet-river-1234.trycloudflare.com  |", flush=True)
    time.sleep(60)
""")


def test_tunnel_host_serves_only_video_and_tears_down(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    (run / "video.mp4").write_bytes(b"VIDEO")
    (run / "metadata.json").write_text("{}")
    script = tmp_path / "fake_cloudflared.py"
    script.write_text(FAKE_CLOUDFLARED)
    exe = tmp_path / "cloudflared"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    exe.chmod(0o755)

    host = storage.TunnelHost(str(exe), url_timeout=10)
    checked = {}

    def fake_wait(url):  # the public URL can't resolve in tests; hit the local server instead
        port = host._server.server_address[1]
        name = url.rsplit("/", 1)[1]
        checked["video"] = httpx.get(f"http://127.0.0.1:{port}/{name}").content
        checked["meta"] = httpx.get(f"http://127.0.0.1:{port}/metadata.json").status_code

    monkeypatch.setattr(host, "_wait_reachable", fake_wait)
    with storage.staged(host, run / "video.mp4") as url:
        assert url.startswith("https://quiet-river-1234.trycloudflare.com/")
        assert url.endswith(".mp4")
        proc = host._proc
    assert checked == {"video": b"VIDEO", "meta": 404}
    assert proc.poll() is not None  # cloudflared terminated
    assert host._server is None
    assert not list(run.glob(".staging_*"))
    assert (run / "video.mp4").exists()


def test_tunnel_host_missing_binary(tmp_path):
    (tmp_path / "v.mp4").write_bytes(b"x")
    host = storage.TunnelHost("definitely-not-cloudflared")
    with pytest.raises(storage.StagingError, match="cloudflared not found"):
        host.stage(tmp_path / "v.mp4")
    assert not list(tmp_path.glob(".staging_*"))
    assert threading.active_count() >= 1


def test_r2_host_uploads_and_deletes(settings, tmp_path):
    settings.r2_public_base_url = "https://pub-1.r2.dev/"
    s3 = MagicMock()
    host = storage.R2Host(settings, s3_client=s3)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with storage.staged(host, video) as url:
        assert url.startswith("https://pub-1.r2.dev/staging/") and url.endswith(".mp4")
        key = s3.upload_file.call_args.args[2]
        assert s3.upload_file.call_args.kwargs["ExtraArgs"] == {"ContentType": "video/mp4"}
    s3.delete_object.assert_called_once_with(Bucket=settings.r2_bucket_name, Key=key)


# ------------------------------------------------------------------ publish service


@pytest.fixture
def staged_run(settings, db):
    run_dir = settings.runs_dir / "run_1"
    run_dir.mkdir(parents=True)
    (run_dir / "video.mp4").write_bytes(b"v")
    (run_dir / "metadata.json").write_text(json.dumps(
        {"youtube_title": "T #Shorts", "youtube_description": "d", "youtube_tags": [],
         "instagram_caption": "cap"}))
    (run_dir / "validation.json").write_text(json.dumps({"ok": True, "checks": []}))
    db.create_run(RunRecord(run_id="run_1", topic_hash="h", topic_title="t",
                            status=PipelineStatus.READY_FOR_REVIEW))
    return run_dir


class FakeHost:
    def __init__(self):
        self.torn_down = False

    def stage(self, video):
        return "https://abc.trycloudflare.com/x.mp4"

    def teardown(self):
        self.torn_down = True


def test_publish_run_both_platforms(settings, db, staged_run):
    yt = MagicMock()
    yt.upload.return_value = "yt1"
    insta = MagicMock()

    async def fake_publish(url, caption):
        assert url == "https://abc.trycloudflare.com/x.mp4" and caption == "cap"
        return "ig1"

    insta.publish.side_effect = fake_publish
    host = FakeHost()
    rec = service.publish_run(settings, db, "run_1", ["youtube", "instagram"],
                              youtube=yt, instagram=insta, host=host)
    assert rec.status == PipelineStatus.PUBLISHED
    assert (rec.youtube_video_id, rec.instagram_media_id) == ("yt1", "ig1")
    assert host.torn_down


def test_publish_run_instagram_failure_marks_failed_and_tears_down(settings, db, staged_run):
    yt = MagicMock()
    yt.upload.return_value = "yt1"
    insta = MagicMock()

    async def boom(url, caption):
        raise ig.InstagramError("Container not FINISHED within 300s")

    insta.publish.side_effect = boom
    host = FakeHost()
    rec = service.publish_run(settings, db, "run_1", ["youtube", "instagram"],
                              youtube=yt, instagram=insta, host=host)
    assert rec.status == PipelineStatus.FAILED
    assert rec.youtube_video_id == "yt1"
    assert "300s" in rec.error_message
    assert host.torn_down

    # Retrying only re-attempts Instagram.
    async def ok(url, caption):
        return "ig2"

    insta.publish.side_effect = ok
    rec = service.publish_run(settings, db, "run_1", ["youtube", "instagram"],
                              youtube=yt, instagram=insta, host=FakeHost())
    assert rec.status == PipelineStatus.PUBLISHED
    assert yt.upload.call_count == 1


def test_publish_refuses_unvalidated_run(settings, db, staged_run):
    (staged_run / "validation.json").write_text(json.dumps({"ok": False}))
    with pytest.raises(service.PublishError, match="validation"):
        service.publish_run(settings, db, "run_1", ["youtube"], youtube=MagicMock())


def test_publish_refuses_in_progress_run(settings, db, staged_run):
    db.update_run("run_1", status=PipelineStatus.SCRIPTED)
    with pytest.raises(service.PublishError, match="READY_FOR_REVIEW"):
        service.publish_run(settings, db, "run_1", ["youtube"], youtube=MagicMock())
