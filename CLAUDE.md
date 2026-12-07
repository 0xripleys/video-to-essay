# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Project Does

Converts YouTube videos into well-structured markdown essays with relevant images, delivered via email. Two interfaces: a CLI for manual single-video processing, and a web app + worker system for automated subscription-based delivery.

## Running

### Python CLI (pipeline)

```bash
uv sync                                    # Install deps (Python 3.14)
video-to-essay run <youtube_url>           # Full pipeline
video-to-essay run <youtube_url> --force   # Re-run all steps
video-to-essay essay <video_id>            # Run a single step
video-to-essay score <video_id>            # LLM-as-judge scoring
```

Common flags: `--cookies cookies.txt` (cloud IPs), `--force`, `--no-embed`, `--output-dir / -o`.

```bash
video-to-essay serve                       # Start all 4 workers in-process
video-to-essay worker discover             # Run a single worker (discover/download/process/deliver)
```

### Web app (Next.js)

```bash
cd web && npm install && npm run dev       # Dev server on :3000
```

### Workers (background processing)

Workers are started by importing `start_worker_threads()` from `video_to_essay.worker`. They require `DATABASE_URL`, `OPENROUTER_API_KEY`, `DEEPGRAM_API_KEY`, `AGENTMAIL_API_KEY`, `AGENTMAIL_INBOX_ID`, `YOUTUBE_API_KEY` in `.env`.

On macOS, workers run as LaunchAgents (`~/Library/LaunchAgents/com.video-to-essay.*.plist`). In production only the **download** worker runs locally (discover/process/deliver run on Railway, auto-deployed from `main`); install it with `VIDEO_TO_ESSAY_WORKERS=download bash deploy/macos/setup.sh`. To restart:

```bash
launchctl unload ~/Library/LaunchAgents/com.video-to-essay.*.plist
launchctl load ~/Library/LaunchAgents/com.video-to-essay.*.plist
```

Logs are written to `logs/` (`discover.log`, `download.log`, `process.log`, `deliver.log`).

### Tests

```bash
uv run pytest tests/ -x --ignore=tests/test_smoke.py --ignore=tests/db/   # Pure tests (~1s, no infra)
uv run pytest tests/db/ -x                                                # DB tests (requires Docker)
uv run pytest tests/test_smoke.py -x -k "not nextjs"                      # Smoke tests (import + lint)
uv run pytest tests/ -x -v                                                # Everything
uv run ruff check                                                         # Lint
```

DB tests use Testcontainers to spin up a throwaway Postgres 16 container per session. On macOS, `tests/db/conftest.py` auto-detects Docker Desktop's non-standard socket at `~/.docker/run/docker.sock` — DB tests will silently fail if Docker isn't running.

CI runs three jobs on push/PR via GitHub Actions (`.github/workflows/ci.yml`): `test-python` (pure + smoke), `test-database` (Testcontainers Postgres), and `test-web` (Next.js build). A fourth job merges coverage from the Python jobs.

For integration testing, verify changes manually by running against a real YouTube URL.

## Architecture

There are two systems that share a Supabase Postgres database:

1. **Web app** (`web/`) — Next.js frontend + API routes. Handles auth (WorkOS), video conversion requests, channel subscriptions. Dev mode bypasses auth when `WORKOS_API_KEY` is unset.
2. **Workers** (`src/video_to_essay/*_worker.py`) — Four Python daemon threads polling the database. See [`docs/architecture-workers-and-database.md`](docs/architecture-workers-and-database.md) for detailed schema, worker behavior, and data flow.

### Worker pipeline

```
discover (60s) → download (10s) → process (10s) → deliver (15s)
   │                  │                │                │
   │ YouTube API poll │ yt-dlp         │ transcript →   │ create subscription
   │ → new video rows │ → video file   │ sponsors →     │ delivery rows
   │                  │ → metadata     │ essay →        │ → send via AgentMail
   │                  │                │ frames →       │
   │                  │                │ place images   │
```

### CLI pipeline (single video, `src/video_to_essay/`)

```
download → transcript (Deepgram) → filter sponsors → essay → extract frames → place images + annotate
```

Each step is idempotent (skips if output exists unless `--force`). Each step reads exactly one input file and fails if missing. Output goes to `runs/<video_id>/00_download/` through `05_place_images/`.

### Key modules (`src/video_to_essay/`)

- **`main.py`** — Typer CLI entry point, step orchestration
- **`db.py`** — Postgres schema, all DB queries (Python side)
- **`worker.py`** — Starts all 4 worker threads
- **`discover_worker.py`** — Polls YouTube Data API for new videos on subscribed channels
- **`download_worker.py`** — Downloads videos via yt-dlp
- **`process_worker.py`** — Runs full pipeline (transcript → essay → frames → images)
- **`deliver_worker.py`** — Creates subscription delivery rows, sends emails via AgentMail
- **`diarize.py`** — Deepgram transcription + speaker diarization
- **`transcriber.py`** — Essay generation (single/multi-speaker) + video download
- **`filter_sponsors.py`** — DeepSeek detects sponsor segments
- **`extract_frames.py`** — Frame sampling, pHash dedup, Gemini Flash Lite classification
- **`place_images.py`** — DeepSeek places images + annotates figures (JSON-based approach)
- **`scorer.py`** — LLM-as-judge essay quality evaluation (5 dimensions, parallel API calls)
- **`email_sender.py`** — AgentMail integration, markdown → HTML email
- **`s3.py`** — S3 upload helpers for run artifacts (frames, essays)
- **`analytics.py`** — PostHog event tracking (server-side)

### Web app (`web/`)

- **`app/lib/db.ts`** — Postgres queries (TypeScript side, same DB as Python workers)
- **`app/lib/auth.ts`** — WorkOS auth, `getCurrentUser()`, dev mode bypass
- **`app/api/`** — API routes for auth, videos, channels, subscriptions
- **`app/components/`** — React components (Dashboard, Landing, AppShell, modals)

## Key Technical Details

- **Database** — Supabase Postgres, shared between web app (TypeScript `pg`) and workers (Python `psycopg`). Both sides have their own query functions.
- **Auth** — WorkOS. Dev mode: if `WORKOS_API_KEY` is unset, auto-creates a `dev@localhost` user.
- **LLM calls** — All routed through `src/video_to_essay/llm.py`, a thin wrapper around LiteLLM. Per-task model defaults live in the `MODELS` dict at the top of `llm.py` — edit it there to swap models permanently. Current production defaults use DeepSeek V4.1 Flash (`deepseek-v4.1-flash-1017`) via OpenRouter for every pipeline task, including frame classification (it accepts images), with its reasoning disabled by default via `REASONING_OFF_MODELS` (set `LLM_REASONING_TASKS=essay_single,...` or `all` to re-enable per task). Scoring/evaluation uses DeepSeek V4 Pro (`deepseek-v4-pro-0813`) via OpenRouter with reasoning on. For ad-hoc experimentation, pass `--model <litellm-string>` to any single-step CLI subcommand (`essay`, `score`, `place-images`, `extract-frames`, `filter-sponsors`, `diarize`, `score-dimension`). Every call is persisted as JSON to `<step_dir>/llm_calls/` for debugging — base64 image bytes are stripped to sha256+size references to avoid duplicating frames already on S3.
- **Deepgram** — `DEEPGRAM_API_KEY` required for transcription. Nova-3 with diarization.
- **YouTube** — yt-dlp with `--remote-components ejs:github` for JS challenges. Cloud IPs need `--cookies`. Requires `ffmpeg` and `deno` on PATH.
- **Email** — AgentMail API. Essays sent as HTML (inline-styled, sans-serif, 700px max-width) with plaintext fallback (80-char wrapped). Subject: `{Channel Name}: {Video Title}`.
- **Images in emails** — Worker pipeline (`process_worker.py`) uploads frames to S3 and rewrites image paths to public S3 URLs before saving `essay_final.md`. CLI pipeline (`main.py`) uses base64 data URIs via `embed_images()` instead.
- **Failures and retries** — `error` set on a video/delivery row is terminal, but workers only set it after retrying: downloads retry transient yt-dlp failures up to 3 times (`videos.download_attempts`), fail immediately on permanent ones (private/removed video), and pause 15 min without counting an attempt when YouTube bot-blocks us; processing retries transient network errors in-process, and a claim older than 2h (`PROCESS_STALE_CLAIM_SECONDS`) is treated as a crashed worker and reclaimed, up to 3 claims (`videos.processing_attempts`); API key/billing/rate-limit errors (401/402/429, OpenRouter or Deepgram) never fail a video — the worker releases it and pauses 5 min (`ACCOUNT_ERROR_BACKOFF_SECONDS`); deliveries retry with 1/2/4/8-min backoff up to 5 attempts (`deliveries.attempts`, `last_attempt_at`), and an S3 error other than a missing file is retried rather than failing or sending the image-less essay. Download and process workers delete `runs/<id>/` once everything is on S3 (`DOWNLOAD_WORKER_KEEP_LOCAL_RUNS` / `PROCESS_WORKER_KEEP_LOCAL_RUNS` to keep).

## Environment Variables

All stored in `.env` at project root:

| Variable | Used by | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | Workers + Web | Supabase Postgres connection string |
| `OPENROUTER_API_KEY` | Workers + CLI | OpenRouter API for all default LLM tasks, including scoring |
| `ANTHROPIC_API_KEY` | CLI (optional) | Only needed when passing an `anthropic/...` model via `--model` |
| `DEEPGRAM_API_KEY` | Workers (process) | Deepgram Nova-3 transcription |
| `AGENTMAIL_API_KEY` | Workers (deliver) | Email sending |
| `AGENTMAIL_INBOX_ID` | Workers (deliver) | AgentMail sender inbox |
| `YOUTUBE_API_KEY` | Workers (discover) | YouTube Data API for polling new uploads |
| `WORKOS_API_KEY` | Web | Auth (unset = dev mode) |
| `WORKOS_CLIENT_ID` | Web | Auth |
| `WORKOS_COOKIE_PASSWORD` | Web | Session cookie encryption |
| `S3_BUCKET_NAME` | Workers + Web | S3 bucket for run artifacts |
| `AWS_ACCESS_KEY_ID` | Workers + Web | AWS auth for S3 |
| `AWS_SECRET_ACCESS_KEY` | Workers + Web | AWS auth for S3 |
| `AWS_REGION` | Workers + Web | S3 bucket region (default: us-east-1) |
| `SENTRY_DSN` | Workers + CLI | Sentry DSN for Python error monitoring |
| `NEXT_PUBLIC_SENTRY_DSN` | Web | Sentry DSN for Next.js error monitoring |
| `NEXT_PUBLIC_POSTHOG_KEY` | Web | PostHog project API key (client + server) |
| `NEXT_PUBLIC_POSTHOG_HOST` | Web | PostHog ingest host (default: us.i.posthog.com) |
| `POSTHOG_API_KEY` | Workers | PostHog project API key for server-side events |

## Dependencies Beyond pip/npm

- `ffmpeg` — audio extraction and frame sampling
- `deno` — JS runtime for yt-dlp YouTube challenges
