"""Queue reliability: stale claims, attempt limits, released claims, retries with backoff."""

import uuid
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from video_to_essay import db
from video_to_essay.deliver_worker import _deliver


def _uniq() -> str:
    return uuid.uuid4().hex[:8]


def make_video() -> str:
    yt_id = f"yt_{_uniq()}"
    return db.create_video(yt_id, f"https://youtube.com/watch?v={yt_id}", video_title="T")


def make_user() -> str:
    return db.create_user(f"u{_uniq()}@test.com", f"wos_{_uniq()}")


def _age_claim(raw_conn, video_id: str, hours: int) -> None:
    raw_conn.execute(
        "UPDATE videos SET processing_started_at = NOW() - make_interval(hours => %s) WHERE id = %s",
        (hours, video_id),
    )
    raw_conn.commit()


# -- processing claims ---------------------------------------------------------

def test_fresh_claim_is_not_reclaimed(pg_container):
    vid = make_video()
    db.mark_video_downloaded(vid)
    assert db.claim_next_video_for_processing("w1")["id"] == vid
    assert db.claim_next_video_for_processing("w2") is None


def test_stale_claim_is_reclaimed_and_counts_attempts(raw_conn):
    vid = make_video()
    db.mark_video_downloaded(vid)
    first = db.claim_next_video_for_processing("w1")
    assert first["processing_attempts"] == 1

    _age_claim(raw_conn, vid, 3)  # worker died 3h ago
    second = db.claim_next_video_for_processing("w2")
    assert second["id"] == vid
    assert second["processing_worker_id"] == "w2"
    assert second["processing_attempts"] == 2


def test_video_failed_after_max_stale_claims(raw_conn):
    vid = make_video()
    db.mark_video_downloaded(vid)
    for _ in range(db.MAX_PROCESSING_ATTEMPTS):
        assert db.claim_next_video_for_processing("w")["id"] == vid
        _age_claim(raw_conn, vid, 3)

    assert db.claim_next_video_for_processing("w") is None
    video = db.get_video(vid)
    assert video["error"].startswith("Processing abandoned")
    assert video["processing_started_at"] is None


def test_release_returns_video_without_using_an_attempt(pg_container):
    vid = make_video()
    db.mark_video_downloaded(vid)
    db.claim_next_video_for_processing("w1")
    db.release_video_claim(vid)

    video = db.get_video(vid)
    assert video["processing_started_at"] is None
    assert video["processing_attempts"] == 0
    assert db.claim_next_video_for_processing("w2")["id"] == vid


# -- downloads -------------------------------------------------------------------

def test_transient_download_failures_retry_until_limit(pg_container):
    vid = make_video()
    for attempt in range(1, db.MAX_DOWNLOAD_ATTEMPTS):
        assert db.record_download_failure(vid, "boom") is False
        assert vid in [v["id"] for v in db.get_videos_pending_download()]
    assert db.record_download_failure(vid, "boom") is True
    assert vid not in [v["id"] for v in db.get_videos_pending_download()]
    assert db.get_video(vid)["error"] == "boom"


def test_permanent_download_failure_fails_immediately(pg_container):
    vid = make_video()
    assert db.record_download_failure(vid, "Private video", permanent=True) is True
    assert db.get_video(vid)["download_attempts"] == 1


# -- deliveries ------------------------------------------------------------------

def _pending_delivery() -> str:
    vid = make_video()
    db.mark_video_downloaded(vid)
    db.mark_video_processed(vid)
    return db.create_delivery(vid, make_user(), "one_off")


def test_failed_delivery_backs_off_then_retries(raw_conn):
    did = _pending_delivery()
    assert db.record_delivery_failure(did, "smtp down") is False
    # Inside the 1-minute backoff window: not offered again yet.
    assert did not in [d["id"] for d in db.get_pending_deliveries()]

    raw_conn.execute(
        "UPDATE deliveries SET last_attempt_at = NOW() - INTERVAL '2 minutes' WHERE id = %s", (did,),
    )
    raw_conn.commit()
    assert did in [d["id"] for d in db.get_pending_deliveries()]


def test_delivery_failed_after_max_attempts(pg_container):
    did = _pending_delivery()
    results = [db.record_delivery_failure(did, "nope") for _ in range(db.MAX_DELIVERY_ATTEMPTS)]
    assert results[-1] is True and not any(results[:-1])


@patch("video_to_essay.deliver_worker.track")
@patch("video_to_essay.deliver_worker.send_essay")
@patch("video_to_essay.deliver_worker.download_file")
def test_s3_outage_does_not_fail_or_downgrade_delivery(
    mock_download: MagicMock, mock_send: MagicMock, mock_track: MagicMock, raw_conn,
):
    did = _pending_delivery()
    mock_download.side_effect = ClientError(
        {"Error": {"Code": "SlowDown", "Message": "throttled"}}, "GetObject",
    )

    _deliver()

    mock_send.assert_not_called()  # did not fall back to the image-less essay
    row = raw_conn.execute(
        "SELECT error, attempts, sent_at FROM deliveries WHERE id = %s", (did,),
    ).fetchone()
    assert row == (None, 1, None)


@patch("video_to_essay.deliver_worker.track")
@patch("video_to_essay.deliver_worker.send_essay")
@patch("video_to_essay.deliver_worker.download_file")
def test_missing_final_essay_falls_back_to_plain_essay(
    mock_download: MagicMock, mock_send: MagicMock, mock_track: MagicMock, pg_container,
):
    _pending_delivery()

    def fake_download(video_id, path):
        if path.startswith("05_"):
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "x"}}, "GetObject")
        return b"# plain essay"

    mock_download.side_effect = fake_download
    _deliver()
    mock_send.assert_called_once()
    assert mock_send.call_args.args[2] == "# plain essay"
