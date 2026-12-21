"""ffprobe: run it on an upload, and read the facts the pages show from its output.

`run_ffprobe` tells two failures apart, because they're handled differently:

- `NotAVideo`: ffprobe ran and the file isn't a video it can read. The upload
  is useless, so the job ends and its files are deleted.
- `ProbeUnavailable`: ffprobe couldn't run (not installed, timed out). That's
  the server's problem, not the file's, so the upload is kept for a retry.
"""
import json
import logging
import subprocess
from fractions import Fraction

from django.conf import settings

logger = logging.getLogger(__name__)

# A probe normally takes under a second, even on a multi-GB file.
PROBE_TIMEOUT = 120

# The video stream's color_transfer for each HDR format.
HDR_TRANSFERS = {"smpte2084": "HDR10", "arib-std-b67": "HLG"}

# Formats ffprobe reports for still images, which have a "video" stream too.
IMAGE_FORMATS = {"image2", "gif", "apng", "webp_pipe"}


class ProbeError(Exception):
    pass


class NotAVideo(ProbeError):
    """ffprobe ran, and the file has no video stream it can read."""


class ProbeUnavailable(ProbeError):
    """ffprobe couldn't run. The file may be fine."""


def run_ffprobe(path):
    """ffprobe's JSON for a file, as a dict, or NotAVideo / ProbeUnavailable."""
    cmd = [
        settings.VIDEO_PIPELINE_FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=PROBE_TIMEOUT, check=False)
    except FileNotFoundError:
        raise ProbeUnavailable(f"ffprobe isn't installed on the server (looked for {cmd[0]!r}).")
    except PermissionError:
        raise ProbeUnavailable(f"The server isn't allowed to run ffprobe ({cmd[0]!r}).")
    except subprocess.TimeoutExpired:
        raise ProbeUnavailable(f"ffprobe took longer than {PROBE_TIMEOUT} seconds.")

    if result.returncode != 0:
        raise NotAVideo(_first_line(result.stderr) or f"ffprobe exited with code {result.returncode}.")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise NotAVideo("ffprobe's output wasn't readable.")
    check_is_video(data)
    return data


def check_is_video(data):
    """NotAVideo unless the probe found a real video stream."""
    if video_stream(data) is None:
        raise NotAVideo("The file has no video stream.")
    format_name = data.get("format", {}).get("format_name", "")
    if format_name in IMAGE_FORMATS or format_name.endswith("_pipe"):
        raise NotAVideo("The file is a still image, not a video.")


def _first_line(stderr):
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else (stderr or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0][:300] if lines else ""


def video_stream(data):
    """The first video stream that isn't cover art, or None."""
    for stream in data.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        if stream.get("disposition", {}).get("attached_pic"):
            continue
        return stream
    return None


def audio_stream(data):
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "audio":
            return stream
    return None


def _number(value, kind=float):
    try:
        return kind(value)
    except (TypeError, ValueError):
        return None


def parse_rate(value):
    """A frame rate from ffprobe's "30000/1001" form, as a float, or None."""
    try:
        rate = Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return float(rate) if rate > 0 else None


def rotation(stream):
    """Degrees the player rotates the picture: 0, 90, -90, 180..."""
    for item in stream.get("side_data_list", []):
        if "rotation" in item:
            return int(_number(item["rotation"]) or 0)
    # ffprobe before 5.0 reported it as a tag.
    return int(_number(stream.get("tags", {}).get("rotate")) or 0)


def bit_depth(stream):
    depth = _number(stream.get("bits_per_raw_sample"), int)
    if depth:
        return depth
    pix_fmt = stream.get("pix_fmt", "")
    for bits in (16, 14, 12, 10, 9):
        if f"p{bits}" in pix_fmt:
            return bits
    return 8


def facts(data):
    """What the pages show about a video, from ffprobe's output."""
    video = video_stream(data) or {}
    fmt = data.get("format", {})

    width, height = video.get("width"), video.get("height")
    turn = rotation(video)
    if width and height and abs(turn) % 180 == 90:
        width, height = height, width

    audio = audio_stream(data)
    if audio is not None:
        audio = {
            "codec": audio.get("codec_name", ""),
            "channels": _number(audio.get("channels"), int),
            "layout": audio.get("channel_layout", ""),
        }

    return {
        "duration": _number(fmt.get("duration")) or _number(video.get("duration")),
        "width": width,
        "height": height,
        "rotation": turn,
        "codec": video.get("codec_name", ""),
        "profile": video.get("profile", ""),
        "pix_fmt": video.get("pix_fmt", ""),
        "bit_depth": bit_depth(video),
        "fps": parse_rate(video.get("avg_frame_rate")) or parse_rate(video.get("r_frame_rate")),
        "hdr": HDR_TRANSFERS.get(video.get("color_transfer", ""), ""),
        "audio": audio,
        "size": _number(fmt.get("size"), int),
        "container": fmt.get("format_long_name") or fmt.get("format_name", ""),
        "bit_rate": _number(fmt.get("bit_rate"), int),
    }
