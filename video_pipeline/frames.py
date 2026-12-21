"""Single frames of the original, for the poster page, rendered by ffmpeg.

Frames come from the original, not the copies: the original is often an HEVC
.mov the browser can't play, and it's there from the moment the upload is
checked. Each frame is cached in staging, so it's rendered once:

    VIDEO_PIPELINE_STAGING_DIR/<job>/frames/<ms>_<thumb|preview>.jpg

**Which frame.** A time picks the frame nearest to it: ffmpeg is asked to seek
half a frame earlier, and with `-ss` before `-i` (accurate seek, ffmpeg's
default) it outputs the first frame at or after that point. That's what makes
the page's frame-step buttons land on consecutive frames. The final poster
(step 6) uses the same rule, so it's the frame that was picked.

**Size.** Thumbnails fit inside 320 px and previews inside 960 px, on the long
side, so a portrait preview is 540 x 960 rather than 960 px wide and very
tall. Never upscaled. HDR is tone-mapped, as in the copies, so the frame looks
like the finished poster.
"""
import logging
import os
import subprocess
import uuid
from fractions import Fraction

from django.conf import settings

from . import encode, probe, staging

logger = logging.getLogger(__name__)

SIZES = {"thumb": 320, "preview": 960}
FILMSTRIP_COUNT = 12
FRAME_TIMEOUT = 60
# Frame rate assumed when ffprobe didn't report one.
FALLBACK_FPS = 30.0


class FrameError(Exception):
    """A frame couldn't be made. `status` is the HTTP status to answer with."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def fps(data):
    return encode.source_rate(data) or FALLBACK_FPS


def duration(data):
    return probe.facts(data).get("duration") or 0.0


def frame_size(data, box):
    """(width, height) of a frame that fits inside `box` x `box`, even, never upscaled."""
    shown = encode.display_size(data) or (box, box)
    width, height = shown
    scale = min(Fraction(1), Fraction(box, max(width, height)))
    return encode.even(width * scale), encode.even(height * scale)


def last_frame_time(data):
    """The latest time that still has a frame: one frame before the end."""
    return max(0.0, duration(data) - 1 / fps(data))


def clamp(seconds, data):
    return round(min(max(0.0, seconds), last_frame_time(data)), 3)


def filmstrip_times(data, count=FILMSTRIP_COUNT):
    """`count` times spread evenly: the middle of each of `count` equal parts."""
    length = duration(data)
    if length <= 0:
        return [0.0]
    return [clamp(length * (i + 0.5) / count, data) for i in range(count)]


def default_time(data):
    """VIDEO_PIPELINE_DEFAULT_POSTER_SECONDS (3 s), or the middle of a clip
    shorter than twice that."""
    default = settings.VIDEO_PIPELINE_DEFAULT_POSTER_SECONDS
    length = duration(data)
    return clamp(length / 2 if length < 2 * default else default, data)


def seek_time(seconds, data):
    """Where to point ffmpeg so it outputs the frame nearest to `seconds`."""
    return max(0.0, seconds - 0.5 / fps(data))


def frame_command(data, source, seconds, box, output, size=None):
    """One frame as a JPEG, fitting inside `box`, or exactly `size` (the final
    poster, at the web copy's size)."""
    video = probe.video_stream(data) or {}
    width, height = size or frame_size(data, box)
    filters = []
    if video.get("field_order") in encode.INTERLACED_FIELD_ORDERS:
        filters.append("bwdif=mode=send_frame")
    filters.append(f"scale={width}:{height}")
    if video.get("color_transfer", "") in probe.HDR_TRANSFERS:
        filters += encode.tonemap_filters(video)
    # JPEG wants full-range colour; ffmpeg's encoder refuses video's limited range.
    filters += ["setsar=1", "format=yuvj420p"]
    return [
        settings.VIDEO_PIPELINE_FFMPEG, "-nostdin", "-hide_banner", "-v", "error",
        "-ss", f"{seek_time(seconds, data):.3f}", "-i", str(source),
        "-map", f"0:{video.get('index', 0)}", "-frames:v", "1", "-vf", ",".join(filters),
        "-c:v", "mjpeg", "-q:v", "2", "-f", "image2", "-update", "1", "-y", str(output),
    ]


def cached_path(job_id, seconds, size):
    return staging.frames_dir(job_id) / f"{round(seconds * 1000)}_{size}.jpg"


def _run(cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=FRAME_TIMEOUT, check=False)
    except FileNotFoundError:
        raise FrameError(f"ffmpeg isn't installed on the server (looked for {cmd[0]!r}).", 503)
    except subprocess.TimeoutExpired:
        raise FrameError(f"ffmpeg took longer than {FRAME_TIMEOUT} seconds to make the frame.", 504)
    if result.returncode != 0:
        lines = [line.strip() for line in result.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
        raise FrameError(f"ffmpeg couldn't make the frame: {lines[0] if lines else result.returncode}")


def render(job, seconds, size):
    """The cached JPEG for the frame nearest `seconds`, rendering it if needed."""
    if size not in SIZES:
        raise FrameError("Size must be thumb or preview.", 400)
    if not job.probe:
        raise FrameError("The upload hasn't been checked by ffprobe yet.", 404)
    source = staging.original_path(job)
    if not source.exists():
        raise FrameError("The uploaded file is missing from staging.", 404)

    seconds = clamp(seconds, job.probe)
    path = cached_path(job.id, seconds, size)
    if path.exists():
        return path

    path.parent.mkdir(exist_ok=True)
    # Two requests for the same frame each write their own file, and the
    # rename makes whichever finishes last the cached one.
    part = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.part")
    try:
        _run(frame_command(job.probe, source, seconds, SIZES[size], part))
        if not part.exists() or part.stat().st_size == 0:
            # The container ran a little longer than the video: one second earlier.
            _run(frame_command(job.probe, source, max(0.0, seconds - 1), SIZES[size], part))
        if not part.exists() or part.stat().st_size == 0:
            raise FrameError("There's no frame at that time.", 404)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    return path
