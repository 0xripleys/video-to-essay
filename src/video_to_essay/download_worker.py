"""Download worker: downloads videos via yt-dlp, uploads to S3, marks as downloaded."""

import json
import logging
import os
import shutil
import subprocess
import time
import traceback
from pathlib import Path

import sentry_sdk

from . import db
from .diarize import extract_audio
from .extract_frames import sample_frames
from .s3 import upload_run
from .transcriber import download_video, fetch_video_metadata

logger = logging.getLogger(__name__)

RUNS_DIR = Path("runs")
RAW_FRAME_INTERVAL_SECONDS = 5
SOURCE_VIDEO_EXCLUDE_GLOBS = ["00_download/video.*"]
YTDLP_COOKIES_FILE_ENV = "YTDLP_COOKIES_FILE"
DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS_ENV = "DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS"
DEFAULT_DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS = 30.0
# Delete runs/<id>/ once its artifacts are on S3 (the process worker reads S3).
KEEP_LOCAL_RUNS_ENV = "DOWNLOAD_WORKER_KEEP_LOCAL_RUNS"
# YouTube is refusing this IP/account: stop hammering it for a while.
BLOCKED_BACKOFF_SECONDS = 900.0

# yt-dlp failures that will never succeed on retry.
PERMANENT_DOWNLOAD_MARKERS = (
    "private video",
    "video unavailable",
    "this video has been removed",
    "this video is no longer available",
    "members-only",
    "join this channel to get access",
    "account associated with this video has been terminated",
    "copyright claim",
    "sign in to confirm your age",
    "not made this video available in your country",
)
# YouTube is blocking us (bot check / rate limit); not the video's fault.
BLOCKED_DOWNLOAD_MARKERS = (
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "http error 429",
    "too many requests",
)


def classify_download_error(text: str) -> str:
    """Return "blocked", "permanent", or "transient" for a download failure."""
    lowered = text.lower()
    if any(m in lowered for m in BLOCKED_DOWNLOAD_MARKERS):
        return "blocked"
    if any(m in lowered for m in PERMANENT_DOWNLOAD_MARKERS):
        return "permanent"
    return "transient"


def _cleanup_local_run(video_id: str) -> None:
    if os.environ.get(KEEP_LOCAL_RUNS_ENV):
        return
    shutil.rmtree(RUNS_DIR / video_id, ignore_errors=True)


def _cookies_file_from_env() -> str | None:
    """Return a validated yt-dlp cookies file path from the environment."""
    cookies_file = os.environ.get(YTDLP_COOKIES_FILE_ENV)
    if not cookies_file:
        return None
    path = Path(cookies_file).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"{YTDLP_COOKIES_FILE_ENV} points to a missing file: {path}")
    return str(path)


def _min_interval_from_env() -> float:
    raw_value = os.environ.get(DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS_ENV)
    if raw_value in (None, ""):
        return DEFAULT_DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(
            f"{DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS_ENV} must be a number of seconds"
        ) from exc
    if value < 0:
        raise ValueError(f"{DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS_ENV} must be non-negative")
    return value


def _wait_for_download_slot(last_attempt_at: float | None, min_interval_seconds: float) -> float:
    """Wait until another yt-dlp attempt can start, then return the start time."""
    if last_attempt_at is not None and min_interval_seconds > 0:
        elapsed = time.monotonic() - last_attempt_at
        remaining = min_interval_seconds - elapsed
        if remaining > 0:
            logger.info("Download throttle: sleeping %.1fs before next attempt", remaining)
            time.sleep(remaining)
    return time.monotonic()


def _select_video_file(run_dir: Path) -> Path | None:
    """Find a completed yt-dlp video file, preferring clean merged names."""
    import re as _re
    all_existing = [f for f in sorted(run_dir.glob("video.*")) if not f.name.endswith(".part")]
    if not all_existing:
        return None
    candidates = [f for f in all_existing if not _re.search(r"\.f\d+\.", f.name)] or all_existing
    return candidates[0]


def _has_audio_stream(video_path: Path) -> bool:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(video_path)],
        capture_output=True, text=True, timeout=30,
    )
    return bool(probe.stdout.strip())


def _ensure_prepared_media(video_id: str, video_path: Path, run_dir: Path) -> None:
    """Create the process-worker media handoff under 00_download."""
    audio_path = extract_audio(video_path, run_dir)
    if not audio_path.exists():
        raise RuntimeError(f"[{video_id}] Audio prep did not create {audio_path}")

    raw_frames_dir = run_dir / "raw_frames"
    existing_frames = sorted(raw_frames_dir.glob("frame_*.jpg")) if raw_frames_dir.exists() else []
    if existing_frames:
        logger.info("[%s] Raw frames already exist, skipping sampling", video_id)
    else:
        logger.info("[%s] Sampling raw frames...", video_id)
        raw_frames_dir.mkdir(parents=True, exist_ok=True)
        sample_frames(video_path, raw_frames_dir, RAW_FRAME_INTERVAL_SECONDS)
        logger.info("[%s] Raw frame sampling complete", video_id)

    if not any(raw_frames_dir.glob("frame_*.jpg")):
        raise RuntimeError(f"[{video_id}] Raw frame prep did not create frames in {raw_frames_dir}")


def _download_one(video: dict) -> None:
    """Download a single video locally."""
    video_id = video["youtube_video_id"]
    run_dir = RUNS_DIR / video_id / "00_download"
    run_dir.mkdir(parents=True, exist_ok=True)
    cookies_file = _cookies_file_from_env()

    # Clean up partial downloads
    for part_file in run_dir.glob("video.*.part"):
        logger.info("[%s] Removing partial download: %s", video_id, part_file.name)
        part_file.unlink()

    # Skip if already downloaded locally (exclude .part files), but validate audio
    video_path = _select_video_file(run_dir)
    if video_path:
        if _has_audio_stream(video_path):
            logger.info("[%s] Video already exists locally with audio, skipping download", video_id)
        else:
            logger.info("[%s] Cached file has no audio stream, re-downloading...", video_id)
            video_path.unlink()
            video_path = download_video(video_id, run_dir, cookies_file)
            logger.info("[%s] Download complete", video_id)
    else:
        logger.info("[%s] Downloading video...", video_id)
        video_path = download_video(video_id, run_dir, cookies_file)
        logger.info("[%s] Download complete", video_id)

    # Save metadata
    meta_path = run_dir / "metadata.json"
    if not meta_path.exists():
        logger.info("[%s] Fetching metadata...", video_id)
        meta: dict = {"url": video["youtube_url"], "video_id": video_id}
        try:
            yt_meta = fetch_video_metadata(video_id, cookies_file)
            meta.update(yt_meta)
        except Exception as e:
            logger.warning("[%s] Metadata fetch failed: %s", video_id, e)
        meta_path.write_text(json.dumps(meta, indent=2))

    logger.info("[%s] Preparing audio and raw frame handoff...", video_id)
    _ensure_prepared_media(video_id, video_path, run_dir)

    # Get title from metadata
    title = video.get("video_title")
    if not title and meta_path.exists():
        meta_data = json.loads(meta_path.read_text())
        title = meta_data.get("title")

    logger.info("[%s] Uploading to S3...", video_id)
    upload_run(video_id, step_dirs=["00_download"], exclude_globs=SOURCE_VIDEO_EXCLUDE_GLOBS)
    db.mark_video_downloaded(video["id"], video_title=title)
    logger.info("[%s] Done (%s)", video_id, title or "untitled")


def download_loop(poll_interval: float = 10.0) -> None:
    """Poll for videos pending download and process them."""
    from .worker import init_logging, init_sentry
    init_sentry()
    init_logging()
    db.init_db()
    logger.info("Download worker started (polling every %ss)", poll_interval)
    min_interval_seconds = _min_interval_from_env()
    logger.info("Download worker minimum interval: %.1fs", min_interval_seconds)
    for key in (
        "DATABASE_URL",
        "S3_BUCKET_NAME",
        "PROXY_URL",
        YTDLP_COOKIES_FILE_ENV,
        DOWNLOAD_WORKER_MIN_INTERVAL_SECONDS_ENV,
    ):
        val = os.environ.get(key)
        logger.info("  %s: %s", key, "set" if val else "NOT SET")
    last_attempt_at: float | None = None
    while True:
        try:
            logger.debug("Polling...")
            videos = db.get_videos_pending_download()
            if videos:
                logger.info("Found %d video(s) pending download", len(videos))
            for video in videos:
                vid = video["youtube_video_id"]
                logger.info("[%s] Starting download for %s", vid, video.get("youtube_url", vid))
                try:
                    last_attempt_at = _wait_for_download_slot(
                        last_attempt_at,
                        min_interval_seconds,
                    )
                    _download_one(video)
                    _cleanup_local_run(vid)
                except Exception:
                    tb = traceback.format_exc()
                    kind = classify_download_error(tb)
                    if kind == "blocked":
                        sentry_sdk.capture_exception()
                        logger.error(
                            "[%s] YouTube is blocking downloads (bot check / rate limit); "
                            "pausing %.0fs. Refresh cookies or change IP if this persists.",
                            vid, BLOCKED_BACKOFF_SECONDS,
                        )
                        time.sleep(BLOCKED_BACKOFF_SECONDS)
                        break  # re-poll after the pause instead of hammering the rest
                    failed = db.record_download_failure(
                        video["id"], f"Download failed: {tb}", permanent=kind == "permanent",
                    )
                    if failed:
                        sentry_sdk.capture_exception()
                        logger.exception("[%s] Download failed (%s), giving up", vid, kind)
                    else:
                        logger.warning("[%s] Download failed (transient), will retry", vid, exc_info=True)
        except Exception:
            sentry_sdk.capture_exception()
            logger.exception("Download worker: error in poll loop")
        time.sleep(poll_interval)
