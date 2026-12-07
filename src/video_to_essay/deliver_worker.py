"""Deliver worker: sends essay emails for processed videos."""

import logging
import os
import time

import sentry_sdk
from botocore.exceptions import ClientError

from . import db
from .analytics import capture as track
from .email_sender import send_essay
from .s3 import download_file

logger = logging.getLogger(__name__)


def _is_missing_key(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404")


def _get_essay(youtube_video_id: str) -> str | None:
    """Read the final essay from S3, falling back to the image-less essay.

    Returns None only if neither file exists. Any other S3 error (network,
    throttling, permissions) propagates so the delivery is retried later
    instead of being failed or sent without images.
    """
    for path in ("05_place_images/essay_final.md", "03_essay/essay.md"):
        try:
            return download_file(youtube_video_id, path).decode()
        except ClientError as exc:
            if _is_missing_key(exc):
                continue
            raise
    return None


def _deliver() -> None:
    """Send emails for all pending deliveries."""
    deliveries = db.get_pending_deliveries()
    if deliveries:
        logger.info("Found %d pending deliveries", len(deliveries))
    for d in deliveries:
        did, email, vid = d["id"], d["email"], d["youtube_video_id"]
        try:
            essay = _get_essay(vid)
            if not essay:
                logger.warning("delivery=%s: essay not found for video %s, marking failed", did, vid)
                db.record_delivery_failure(did, "Essay file not found", permanent=True)
                continue

            title = d.get("video_title") or "Untitled Video"
            channel_name = d.get("channel_name")
            logger.info("delivery=%s: sending to %s (%s)", did, email, title)

            max_retries = 3
            for attempt in range(1, max_retries + 1):
                try:
                    send_essay(email, title, essay, channel_name=channel_name, video_id=d["video_id"])
                    break
                except Exception as send_err:
                    is_rate_limit = "429" in str(send_err) or "RateLimitError" in str(send_err)
                    if is_rate_limit and attempt < max_retries:
                        wait = 2 ** attempt
                        logger.warning("delivery=%s: rate limited (attempt %d/%d), retrying in %ds", did, attempt, max_retries, wait)
                        time.sleep(wait)
                    else:
                        raise

            db.mark_delivery_sent(did)
            track("email_delivered", {
                "youtube_video_id": vid,
                "recipient": email,
            })
            logger.info("delivery=%s: sent successfully", did)
        except Exception as exc:
            gave_up = db.record_delivery_failure(did, f"Send failed: {exc}"[:2000])
            if gave_up:
                sentry_sdk.capture_exception()
                logger.exception("delivery=%s: failed sending to %s, giving up", did, email)
            else:
                logger.warning(
                    "delivery=%s: failed sending to %s, will retry with backoff", did, email,
                    exc_info=True,
                )


def deliver_loop(poll_interval: float = 15.0) -> None:
    """Poll for pending deliveries and send emails."""
    from .worker import init_logging, init_sentry
    init_sentry()
    init_logging()
    db.init_db()
    logger.info("Deliver worker started (polling every %.1fs)", poll_interval)
    for key in ("DATABASE_URL", "AGENTMAIL_API_KEY", "AGENTMAIL_INBOX_ID", "S3_BUCKET_NAME"):
        val = os.environ.get(key)
        logger.info("  %s: %s", key, "set" if val else "NOT SET")
    while True:
        try:
            created = db.create_subscription_deliveries()
            if created:
                logger.info("Created %d subscription deliveries", created)
            _deliver()
        except Exception:
            sentry_sdk.capture_exception()
            logger.exception("Unexpected error in deliver loop")
        time.sleep(poll_interval)
