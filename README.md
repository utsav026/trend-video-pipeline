# trend-video-pipeline

An automated pipeline that finds trending topics in your niche, writes an original 30–45 s
script, voices it, renders a 1080×1920 vertical video with animated word-level captions, and
publishes it to **YouTube Shorts** and **Instagram Reels**. It has two front ends: a CLI, and a
local review dashboard.

Every default component is free: no paid APIs and no credit card. Paid providers
(ElevenLabs, Sarvam, Cloudflare R2/S3) are optional adapters.

```
RSS / Reddit / HN ─► Discover + 14-day dedup ─► LLM scoring ─► Script & storyboard
   ─► edge-tts voiceover + word timings ─► .ass captions ─► Pexels B-roll / Pillow cards
   ─► FFmpeg (9:16, music ducking, burned captions) ─► ffprobe validation
   ─► ./runs/<run_id>/ (READY_FOR_REVIEW) ─► [approve] ─► YouTube + Instagram
```

The full specification is in [system.md](system.md).

---

## 1. Prerequisites

| Requirement | Why | Install (Ubuntu/Debian) |
|---|---|---|
| Python 3.12+ | runtime | `sudo apt install python3.12 python3.12-venv` |
| [Poetry](https://python-poetry.org/) 2.x | dependencies | `pipx install poetry` |
| FFmpeg 6.0+ (with libx264, libass) | rendering & validation | `sudo apt install ffmpeg` |
| [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) | free public URL for Instagram uploads | see below |

Install cloudflared without an account:

```bash
curl -L -o ~/.local/bin/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x ~/.local/bin/cloudflared
```

You only need cloudflared to publish to Instagram. Discovery, rendering and YouTube work without it.

## 2. Install

```bash
git clone https://github.com/utsav026/trend-video-pipeline.git
cd trend-video-pipeline
poetry install            # add `-E r2` for the optional R2/S3 staging adapter
cp .env.example .env      # then fill in the keys below
poetry run trend-pipeline --help
```

### Free API keys

| Key | Where | Required for |
|---|---|---|
| `GEMINI_API_KEY` | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | scoring + scriptwriting (default) |
| `GROQ_API_KEY` | [console.groq.com/keys](https://console.groq.com/keys) | alternative LLM (`LLM_PROVIDER=groq`) |
| `PEXELS_API_KEY` | [pexels.com/api](https://www.pexels.com/api/) | B-roll footage (new keys currently paused) |
| `PIXABAY_API_KEY` | [pixabay.com/api/docs](https://pixabay.com/api/docs/) (key shown under "Parameters → key" when logged in) | B-roll footage (works alone too) |

With no Pexels or Pixabay key, every scene is rendered as a graphic card, so the
pipeline still works. edge-tts (voiceover) needs no key.

### Assets

* **Fonts:** Montserrat (SIL OFL, licence in `assets/fonts/OFL.txt`) is bundled.
* **Music:** drop royalty-free loops (`.mp3`, `.m4a`, `.wav`…) into `assets/music/`, for example from the
  [YouTube Audio Library](https://studio.youtube.com/channel/UC/music) or
  [Pixabay Music](https://pixabay.com/music/). If the folder is empty, videos are rendered with voice only.
  Each run picks a track deterministically. The music sits at −10 dB and is ducked to −20 dB
  while someone is speaking.

## 3. Configure your niche

Edit [`config/niche.yaml`](config/niche.yaml), either directly or on the dashboard's **Settings** screen:

* `keywords`, `description`: used to prioritise candidates and as the LLM's niche-fit rubric.
* `sources`: Google Trends geo, Google News queries, subreddits and Hacker News limits.
* `scoring.min_total_score`: topics scoring below this are never produced.
* `brand`: colours (caption highlight, card gradient), font and name badge.
* `cta`: the closing call to action that the scriptwriter adapts.
* `language`: `en` (default) or `hinglish`. You can override it for a single run with the
  **Video language** dropdown on the dashboard, or with `trend-pipeline run --language hinglish`.

**Hinglish** videos are narrated in Hindi-English mix by a Hindi edge-tts voice
(`EDGE_TTS_VOICE_HINGLISH`, default `hi-IN-MadhurNeural`; for a female voice use
`hi-IN-SwaraNeural`).
* On-screen captions, titles and the Instagram caption are in Roman script ("Aaj ki tech news…").
* The voice reads a Devanagari version of the same words, so the Hindi sounds natural.
* The word timings are mapped back onto the Roman captions.

## 4. Usage

```bash
# Rank today's candidates (top 5 table)
poetry run trend-pipeline discover --niche config/niche.yaml

# Full dry run: discover → score → script → voice → render → validate, then stop
poetry run trend-pipeline run --niche config/niche.yaml --dry-run

# Publish a reviewed run
poetry run trend-pipeline publish --run-id run_20261207_143022 --platforms youtube,instagram

# Unattended (cron): bypasses the review gate
poetry run trend-pipeline run --niche config/niche.yaml --auto-publish

# Local dashboard at http://127.0.0.1:8000
poetry run trend-pipeline serve
```

Each run writes `./runs/<run_id>/`:

| File | Contents |
|---|---|
| `video.mp4` | final 1080×1920 H.264 High@4.2 / AAC 48 kHz, `+faststart` |
| `cover.jpg` | hook card |
| `metadata.json` | titles, description, tags and caption (editable before publishing) |
| `script.json` | the full `VideoScript` |
| `captions.ass` | styled karaoke subtitles |
| `validation.json` | ffprobe compliance report |
| `work/` | intermediate audio, cards and segments |

Run states: `DISCOVERED → SCORED → SCRIPTED → RENDERED → READY_FOR_REVIEW → PUBLISHED`
(or `FAILED`). They are stored in `pipeline.db` (SQLite).

### Dashboard

`trend-pipeline serve` serves a single-user dashboard. It binds to `127.0.0.1` only, has no
authentication, and rejects non-local `Host` headers. It has five screens:

* **Discover:** fetch and score trends, then start a video from any topic.
* **Run progress:** live stage tracker (server-sent events).
* **Review:** watch the video, see the validation checklist, edit the title, description,
  tags and caption, then **Approve & publish** or **Reject**.
* **History:** every run, with its status and links.
* **Settings:** edit `niche.yaml` (validated before saving) and see which integrations are configured.
  API keys are never sent to the browser.

The CLI and the dashboard share the same code and database, and either works without the other.

## 5. YouTube setup (one time)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable
   **YouTube Data API v3**.
2. Configure the **OAuth consent screen** (External, in testing mode), and add your Google account as a test user.
3. Under **Credentials**, create an **OAuth client ID** of type **Desktop app**. Download the JSON
   to `./secrets/youtube_client_secret.json`.
4. Run `poetry run trend-pipeline youtube-auth`. A browser opens. After you consent, the
   token is cached at `./secrets/youtube_token.json` and refreshed automatically.

Uploads are **private** unless `APP_ENV=production` and `YOUTUBE_PRIVACY_STATUS` say
otherwise. Outside production, privacy is forced to private regardless of `.env`.
`videos.insert` costs 1,600 of the default 10,000 daily quota units, which allows about 6 uploads a day.
Unverified API projects may have uploads locked to private until Google audits the app.

## 6. Instagram setup (one time)

1. Your Instagram account must be a **Business or Creator** account linked to a Facebook Page.
2. Create an app at [developers.facebook.com](https://developers.facebook.com/) of type Business.
   Add the **Instagram Graph API** product.
3. Generate a user access token with `instagram_basic`, `instagram_content_publish`,
   `pages_show_list` and `pages_read_engagement`, then exchange it for a **long-lived token** (60 days).
4. Find your IG user id:
   `GET https://graph.facebook.com/v21.0/me/accounts?fields=instagram_business_account&access_token=…`
5. Set `INSTAGRAM_USER_ID` and `INSTAGRAM_ACCESS_TOKEN` in `.env`.

Meta downloads the video from a public URL. By default the pipeline serves *only* the
video, under a random file name, through a temporary `*.trycloudflare.com` quick tunnel.
It polls the container every 20 s (5-minute timeout), publishes, then tears the tunnel down.
**Keep the machine online until publishing finishes.** If you'd rather upload to R2/S3,
set `STAGING_PROVIDER=r2`, fill in the `R2_*` variables and install with `poetry install -E r2`.

## 7. Automation

**cron** (one unattended video a day at 09:00):

```cron
0 9 * * * cd /path/to/trend-video-pipeline && /path/to/poetry run trend-pipeline run --niche config/niche.yaml --auto-publish >> runs/cron.log 2>&1
```

**systemd** user timer (`~/.config/systemd/user/trend-pipeline.service` + `.timer`):

```ini
# trend-pipeline.service
[Unit]
Description=Trend video pipeline
[Service]
Type=oneshot
WorkingDirectory=/path/to/trend-video-pipeline
ExecStart=/path/to/poetry run trend-pipeline run --niche config/niche.yaml --auto-publish

# trend-pipeline.timer
[Unit]
Description=Daily trend video
[Timer]
OnCalendar=*-*-* 09:00:00
Persistent=true
[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now trend-pipeline.timer
```

Leave out `--auto-publish` if you want the cron job to only produce videos for review in the dashboard.

## 8. Development

```bash
poetry run pytest          # full suite: offline, uses fakes for LLM/TTS/APIs, real FFmpeg
poetry run ruff check src tests
```

| Module | Responsibility |
|---|---|
| `discovery/sources.py` | Google Trends, Google News, Reddit (RSS fallback on 403/429), HN fetchers |
| `discovery/scorer.py` | title normalisation, hash + Jaro-Winkler (>0.85) dedup, LLM scoring |
| `generation/llm_client.py` | Gemini / Groq JSON mode, schema-guided output with one repair retry |
| `generation/scriptwriter.py` | `VideoScript` generation and post-validation |
| `media/tts.py` | edge-tts (WordBoundary) / ElevenLabs / Sarvam, per-scene synthesis |
| `media/captions.py` | 3–4-word karaoke `.ass` events in the safe zone |
| `media/broll.py`, `media/cards.py` | Pexels/Pixabay portrait clips, Pillow cards |
| `render/ffmpeg_builder.py` | segments → concat → ducked mix → burned captions → H.264/AAC |
| `render/validator.py` | ffprobe + volumedetect compliance checks |
| `publish/` | staging host, YouTube uploader, Instagram Reels flow, publish service |
| `web/` | FastAPI dashboard and static UI |
| `pipeline.py` | orchestration shared by the CLI and the dashboard |

All outbound HTTP calls retry 3 times with exponential backoff (2–10 s) on transport errors, 429 and 5xx.

## 9. Troubleshooting

* **`reddit: error: ConnectError`**: Reddit is unreachable from your network. Discovery
  carries on with the other sources.
* **`LLM scoring unavailable`**: `GEMINI_API_KEY` or `GROQ_API_KEY` is not set. `discover` falls
  back to a raw ranking; `run` needs an LLM.
* **`Video failed validation`**: see `runs/<id>/validation.json` for the failing check.
* **YouTube `quotaExceeded`**: wait for the daily reset (midnight Pacific time).
* **Instagram container `ERROR`**: usually the tunnel URL wasn't reachable by Meta. Check
  that cloudflared works, or switch to the R2 adapter.
