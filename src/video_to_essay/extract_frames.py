"""
Frame extraction — sample, dedup, classify, and filter video frames.

Used as a library by main.py. Not intended to be run directly.

Pipeline:
  1. Sample 1 frame every N seconds using ffmpeg
  2. Perceptual hash dedup (pHash) to collapse near-identical frames
  3. Send unique frames (batched, several per call) to a vision model for
     classification and relevance scoring
  4. Keep only frames rated as useful
"""

import base64
import json
import logging
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from video_to_essay import llm
import cv2
import imagehash
import litellm
from PIL import Image

logger = logging.getLogger(__name__)

# Transient errors from the vision provider — TLS hiccups, 5xx, rate limits,
# read timeouts. On a 6000-frame batch even a 0.05% per-call failure rate is
# near-certain to bite, so we retry the individual call rather than letting
# one bad connection take down the whole step.
_TRANSIENT_LLM_ERRORS: tuple[type[BaseException], ...] = (
    litellm.APIError,
    litellm.APIConnectionError,
    litellm.RateLimitError,
    litellm.ServiceUnavailableError,
    litellm.Timeout,
    litellm.InternalServerError,
)
FRAME_CLASSIFY_MAX_ATTEMPTS = 3


def parse_transcript(transcript: str) -> list[tuple[int, str]]:
    """Parse timestamped transcript into list of (seconds, text) tuples.

    Handles both single-speaker format:
        [MM:SS] Text here
    And multi-speaker format:
        **Speaker Name** [MM:SS]
        Text here
    """
    entries: list[tuple[int, str]] = []
    lines = transcript.strip().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # Single-speaker: [MM:SS] Text
        single = re.match(r"\[(\d{2}):(\d{2})\]\s*(.*)", line)
        if single:
            seconds = int(single.group(1)) * 60 + int(single.group(2))
            entries.append((seconds, single.group(3)))
            i += 1
            continue
        # Multi-speaker: **Name** [MM:SS] followed by text on next line
        multi = re.match(r"\*\*.*?\*\*\s*\[(\d{2}):(\d{2})\]", line)
        if multi:
            seconds = int(multi.group(1)) * 60 + int(multi.group(2))
            # Collect subsequent non-empty, non-header lines as the text
            text_lines: list[str] = []
            i += 1
            while i < len(lines):
                next_line = lines[i]
                if not next_line.strip() or re.match(r"\*\*.*?\*\*\s*\[", next_line):
                    break
                text_lines.append(next_line.strip())
                i += 1
            if text_lines:
                entries.append((seconds, " ".join(text_lines)))
            continue
        i += 1
    return entries


def get_transcript_context(
    frame_seconds: int, transcript_entries: list[tuple[int, str]], window: int = 15
) -> str:
    """Get transcript text within +/- window seconds of a frame timestamp."""
    lines: list[str] = []
    for ts, text in transcript_entries:
        if abs(ts - frame_seconds) <= window:
            lines.append(text)
    return " ".join(lines) if lines else ""


def sample_frames(
    video_path: Path, output_dir: Path, interval_seconds: int
) -> list[Path]:
    """Extract 1 frame every `interval_seconds` using ffmpeg."""
    output_dir.mkdir(parents=True, exist_ok=True)
    pattern = output_dir / "frame_%04d.jpg"

    cmd = [
        "ffmpeg",
        "-i",
        str(video_path),
        "-vf",
        f"fps=1/{interval_seconds}",
        "-q:v",
        "2",  # high quality JPEG
        str(pattern),
        "-y",
    ]
    subprocess.run(cmd, capture_output=True, check=True)

    frames = sorted(output_dir.glob("frame_*.jpg"))
    return frames


def compute_hashes(frames: list[Path]) -> dict[Path, imagehash.ImageHash]:
    """Compute perceptual hash for each frame."""
    hashes: dict[Path, imagehash.ImageHash] = {}
    for frame_path in frames:
        img = Image.open(frame_path)
        hashes[frame_path] = imagehash.phash(img)
    return hashes


def laplacian_variance(frame_path: Path) -> float:
    """Compute Laplacian variance (edge density / sharpness)."""
    img = cv2.imread(str(frame_path), cv2.IMREAD_GRAYSCALE)
    return cv2.Laplacian(img, cv2.CV_64F).var()


def dedup_frames(
    frames: list[Path],
    hashes: dict[Path, imagehash.ImageHash],
    max_hamming_distance: int = 8,
) -> list[Path]:
    """Cluster frames by hash similarity, keep sharpest from each cluster."""
    clusters: list[list[Path]] = []

    for frame in frames:
        placed = False
        for cluster in clusters:
            representative = cluster[0]
            distance = hashes[frame] - hashes[representative]
            if distance <= max_hamming_distance:
                cluster.append(frame)
                placed = True
                break
        if not placed:
            clusters.append([frame])

    # From each cluster, keep the frame with highest Laplacian variance
    kept: list[Path] = []
    for cluster in clusters:
        best = max(cluster, key=laplacian_variance)
        kept.append(best)

    return kept


def encode_image_base64(frame_path: Path) -> str:
    """Read an image file and return base64-encoded string."""
    return base64.standard_b64encode(frame_path.read_bytes()).decode("utf-8")


def frame_seconds(frame_path: Path, interval_seconds: int) -> int:
    """Derive the approximate timestamp in seconds from the frame filename."""
    num = int(frame_path.stem.split("_")[1])
    return (num - 1) * interval_seconds


def frame_timestamp(frame_path: Path, interval_seconds: int) -> str:
    """Derive the approximate timestamp from the frame filename."""
    total_sec = frame_seconds(frame_path, interval_seconds)
    minutes = total_sec // 60
    seconds = total_sec % 60
    return f"{minutes:02d}:{seconds:02d}"


FRAME_CLASSIFY_WORKERS = 8
# Frames per vision call in the pipeline. Batching cuts ~150 calls per hour of
# video to ~25 with the same per-frame output; 1 = one call per frame.
FRAME_CLASSIFY_BATCH_SIZE = 6

CATEGORY_SPEC = (
    '"category": one of "slide", "chart", "code", "diagram", "key_moment", '
    '"talking_head", "transition", "advertisement", "other"'
)
VALUE_SPEC = '"value": 1-5 (5 = essential visual information for an essay about this video)'


def _classify_one_call(
    messages: list[dict[str, Any]],
    model: str | None,
    max_tokens: int = 256,
) -> Any | None:
    """One frame_classify call, retried on transient provider errors.

    Returns the litellm response, or None if all attempts are exhausted —
    callers substitute a fallback dict so one TLS hiccup doesn't abort the
    batch.
    """
    last_err: BaseException | None = None
    for attempt in range(1, FRAME_CLASSIFY_MAX_ATTEMPTS + 1):
        try:
            return llm.complete(
                task="frame_classify",
                model=model,
                max_tokens=max_tokens,
                messages=messages,
            )
        except _TRANSIENT_LLM_ERRORS as e:
            last_err = e
            if llm.is_account_error(e) and getattr(e, "status_code", None) != 429:
                # Bad key / out of credits: retrying won't help, and a
                # placeholder would silently publish an essay with no images.
                raise
            if attempt >= FRAME_CLASSIFY_MAX_ATTEMPTS:
                if llm.is_account_error(e):
                    raise  # still rate limited after retries: let the worker back off
                break
            logger.warning(
                "frame_classify transient error (attempt %d/%d): %s — retrying in %ds",
                attempt, FRAME_CLASSIFY_MAX_ATTEMPTS, e, attempt,
            )
            time.sleep(attempt)
    logger.warning(
        "frame_classify: giving up after %d attempts (%s)",
        FRAME_CLASSIFY_MAX_ATTEMPTS, last_err,
    )
    return None


def classify_frames(
    frames: list[Path],
    interval_seconds: int,
    transcript_entries: list[tuple[int, str]] | None = None,
    model: str | None = None,
    max_workers: int = FRAME_CLASSIFY_WORKERS,
) -> list[dict[str, str | int]]:
    """Send frames to a vision model for classification and relevance scoring.

    Calls run concurrently in a thread pool because they're network-bound.
    ContextVars don't propagate into worker threads, so capture the caller's
    llm.run_context step_dir here and re-enter it inside each worker — this
    keeps per-frame llm_calls/ JSON landing in the right place.
    Output order matches input order.
    """
    if not frames:
        return []

    captured_step_dir = llm.current_step_dir()

    def _classify_one(frame_path: Path) -> dict[str, str | int]:
        if captured_step_dir is not None:
            with llm.run_context(captured_step_dir):
                return _do_classify(frame_path)
        return _do_classify(frame_path)

    def _do_classify(frame_path: Path) -> dict[str, str | int]:
        timestamp = frame_timestamp(frame_path, interval_seconds)
        b64 = encode_image_base64(frame_path)

        # Get nearby transcript context
        frame_sec = frame_seconds(frame_path, interval_seconds)
        context = ""
        if transcript_entries:
            context = get_transcript_context(frame_sec, transcript_entries)

        context_block = ""
        if context:
            context_block = (
                f"\n\nThe speaker is saying around this timestamp ({timestamp}):\n"
                f'"{context}"'
            )

        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{b64}",
                        },
                    },
                    {
                        "type": "text",
                        "text": (
                            "Classify this video frame. Respond with ONLY valid JSON, no other text.\n\n"
                            "{\n"
                            '  "category": one of "slide", "chart", "code", "diagram", "key_moment", "talking_head", "transition", "advertisement", "other",\n'
                            '  "value": 1-5 (5 = essential visual information for an essay about this video),\n'
                            '  "description": brief description of what the frame shows and how it relates to what is being discussed\n'
                            "}"
                            f"{context_block}"
                        ),
                    },
                ],
            }
        ]

        response = _classify_one_call(messages, model)
        if response is None:
            # Retries exhausted; record a low-value placeholder so this single
            # frame just gets filtered out by the min_value gate downstream.
            return {
                "frame": frame_path.name,
                "timestamp": timestamp,
                "file": str(frame_path),
                "category": "unknown",
                "value": 0,
                "description": "classification failed after retries",
            }

        raw = response.choices[0].message.content.strip()
        # Handle markdown code blocks
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"category": "unknown", "value": 0, "description": raw}

        parsed["frame"] = frame_path.name
        parsed["timestamp"] = timestamp
        parsed["file"] = str(frame_path)

        logger.info(
            "[%s] %s: %s (value=%s) - %s",
            timestamp, frame_path.name,
            parsed.get("category", "?"), parsed.get("value", "?"),
            parsed.get("description", "")[:80],
        )

        return parsed

    by_path: dict[Path, dict[str, str | int]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_frame = {pool.submit(_classify_one, fp): fp for fp in frames}
        for fut in as_completed(future_to_frame):
            by_path[future_to_frame[fut]] = fut.result()

    return [by_path[fp] for fp in frames]


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def classify_frames_batched(
    frames: list[Path],
    interval_seconds: int,
    transcript_entries: list[tuple[int, str]] | None = None,
    model: str | None = None,
    batch_size: int = FRAME_CLASSIFY_BATCH_SIZE,
    max_workers: int = FRAME_CLASSIFY_WORKERS,
) -> list[dict[str, str | int]]:
    """Classify frames several per call; same output shape and order as classify_frames.

    Any frame the model leaves out of (or garbles in) a batch response is
    re-classified on its own, so a bad batch never drops frames.
    """
    if not frames:
        return []
    if batch_size <= 1:
        return classify_frames(frames, interval_seconds, transcript_entries, model, max_workers)

    captured_step_dir = llm.current_step_dir()
    batches = [frames[i:i + batch_size] for i in range(0, len(frames), batch_size)]

    def _batch_messages(batch: list[Path]) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [{
            "type": "text",
            "text": (
                f"Classify each of the {len(batch)} video frames below. Each frame is "
                "preceded by its number, timestamp, and what the speaker is saying then.\n\n"
                "Respond with ONLY valid JSON, no other text:\n"
                '{"frames": [{"frame": <frame number>, '
                f"{CATEGORY_SPEC}, {VALUE_SPEC}, "
                '"description": brief description of what the frame shows and how it '
                "relates to what is being discussed}, ...]}\n"
                "Include exactly one entry per frame, judging each frame on its own."
            ),
        }]
        for n, frame_path in enumerate(batch, start=1):
            timestamp = frame_timestamp(frame_path, interval_seconds)
            context = ""
            if transcript_entries:
                context = get_transcript_context(
                    frame_seconds(frame_path, interval_seconds), transcript_entries,
                )
            label = f"Frame {n} ({timestamp})"
            if context:
                label += f'. The speaker is saying around this timestamp: "{context}"'
            content.append({"type": "text", "text": label})
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encode_image_base64(frame_path)}"},
            })
        return [{"role": "user", "content": content}]

    def _run_batch(batch: list[Path]) -> tuple[dict[Path, dict[str, str | int]], list[Path]]:
        response = _classify_one_call(
            _batch_messages(batch), model, max_tokens=200 * len(batch) + 200,
        )
        parsed = (
            _parse_json_object(response.choices[0].message.content or "")
            if response is not None else None
        )
        entries = parsed.get("frames") if parsed else None
        results: dict[Path, dict[str, str | int]] = {}
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                try:
                    idx = int(entry.get("frame")) - 1
                except (TypeError, ValueError):
                    continue
                if not 0 <= idx < len(batch) or "category" not in entry or "value" not in entry:
                    continue
                frame_path = batch[idx]
                result = {k: v for k, v in entry.items() if k != "frame"}
                result["frame"] = frame_path.name
                result["timestamp"] = frame_timestamp(frame_path, interval_seconds)
                result["file"] = str(frame_path)
                results[frame_path] = result
        missing = [f for f in batch if f not in results]
        return results, missing

    def _run_batch_in_context(batch: list[Path]):
        if captured_step_dir is not None:
            with llm.run_context(captured_step_dir):
                return _run_batch(batch)
        return _run_batch(batch)

    by_path: dict[Path, dict[str, str | int]] = {}
    retry: list[Path] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for results, missing in pool.map(_run_batch_in_context, batches):
            by_path.update(results)
            retry.extend(missing)

    if retry:
        logger.warning("frame_classify: %d frame(s) missing from batch responses; retrying singly", len(retry))
        for frame_path, result in zip(
            retry, classify_frames(retry, interval_seconds, transcript_entries, model, max_workers),
        ):
            by_path[frame_path] = result

    for item in (by_path[f] for f in frames):
        logger.info(
            "[%s] %s: %s (value=%s) - %s",
            item["timestamp"], item["frame"], item.get("category", "?"),
            item.get("value", "?"), str(item.get("description", ""))[:80],
        )
    return [by_path[f] for f in frames]


def _in_sponsor_range(
    seconds: int,
    sponsor_ranges: list[tuple[int, int]],
    padding: int = 5,
) -> bool:
    """Check if a timestamp falls within any sponsor range (with padding)."""
    for start, end in sponsor_ranges:
        if (start - padding) <= seconds <= (end + padding):
            return True
    return False


def extract_and_classify(
    video: Path,
    output_dir: Path,
    interval: int = 5,
    transcript_entries: list[tuple[int, str]] | None = None,
    max_hamming: int = 8,
    min_value: int = 3,
    skip_categories: set[str] | None = None,
    sponsor_ranges: list[tuple[int, int]] | None = None,
    model: str | None = None,
) -> list[dict[str, str | int]]:
    """Full frame extraction pipeline: sample -> dedup -> classify -> filter -> save.

    Returns the list of kept frame classifications.
    """
    if not video.exists():
        raise FileNotFoundError(f"Video not found: {video}")

    # Step 1: Sample frames
    raw_dir = output_dir / "raw"
    logger.info("Step 1: Sampling 1 frame every %ds...", interval)
    frames = sample_frames(video, raw_dir, interval)
    logger.info("  Extracted %d frames", len(frames))

    return classify_sampled_frames(
        raw_dir,
        output_dir,
        interval=interval,
        transcript_entries=transcript_entries,
        max_hamming=max_hamming,
        min_value=min_value,
        skip_categories=skip_categories,
        sponsor_ranges=sponsor_ranges,
        model=model,
    )


def classify_sampled_frames(
    raw_frames_dir: Path,
    output_dir: Path,
    interval: int = 5,
    transcript_entries: list[tuple[int, str]] | None = None,
    max_hamming: int = 8,
    min_value: int = 3,
    skip_categories: set[str] | None = None,
    sponsor_ranges: list[tuple[int, int]] | None = None,
    model: str | None = None,
    batch_size: int = FRAME_CLASSIFY_BATCH_SIZE,
) -> list[dict[str, str | int]]:
    """Classify and filter already-sampled raw frames.

    The download worker can run ffmpeg once and store samples in
    ``00_download/raw_frames``. This function performs the transcript-aware
    decisions and writes the normal ``04_frames`` outputs.
    """
    if skip_categories is None:
        skip_categories = {"talking_head", "transition", "advertisement"}

    if not raw_frames_dir.exists():
        raise FileNotFoundError(f"Raw frames directory not found: {raw_frames_dir}")

    frames = sorted(raw_frames_dir.glob("frame_*.jpg"))
    if not frames:
        raise RuntimeError(f"No raw frame samples found in {raw_frames_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Using %d sampled frames from %s", len(frames), raw_frames_dir)

    # Step 1: Drop frames in sponsor ranges
    if sponsor_ranges:
        before = len(frames)
        frames = [
            f for f in frames
            if not _in_sponsor_range(frame_seconds(f, interval), sponsor_ranges)
        ]
        dropped = before - len(frames)
        if dropped:
            logger.info("  Dropped %d frames in sponsor ranges", dropped)

    # Step 2: Dedup
    logger.info("Step 2: Deduplicating (max Hamming distance=%d)...", max_hamming)
    hashes = compute_hashes(frames)
    unique_frames = dedup_frames(frames, hashes, max_hamming)
    logger.info("  %d -> %d unique frames", len(frames), len(unique_frames))

    # Step 3: Classify with vision LLM
    logger.info("Step 3: Classifying %d frames with vision model...", len(unique_frames))
    with llm.run_context(output_dir):
        classifications = classify_frames_batched(
            unique_frames, interval, transcript_entries, model=model,
            batch_size=batch_size,
        )

    # Step 4: Filter
    logger.info("Step 4: Filtering (min_value=%d, skip=%s)...", min_value, skip_categories)
    kept: list[dict[str, str | int]] = []
    for c in classifications:
        if c.get("category") in skip_categories:
            continue
        if c.get("value", 0) >= min_value:
            kept.append(c)

    # Copy kept frames to output dir
    kept_dir = output_dir / "kept"
    kept_dir.mkdir(parents=True, exist_ok=True)
    for item in kept:
        src = Path(str(item["file"]))
        dst = kept_dir / src.name
        dst.write_bytes(src.read_bytes())

    # Save results
    results_path = output_dir / "classifications.json"
    results_path.write_text(json.dumps(classifications, indent=2))

    logger.info("Results: sampled=%d, deduped=%d, kept=%d", len(frames), len(unique_frames), len(kept))
    logger.info("  Kept frames in: %s", kept_dir)
    logger.info("  Full results:   %s", results_path)

    if kept:
        for item in kept:
            logger.info(
                "  [%s] %s: %s (value=%s) - %s",
                item["timestamp"], item["frame"],
                item["category"], item["value"],
                item.get("description", "")[:80],
            )

    return kept
