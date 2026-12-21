"""The rules for the two copies, and the ffmpeg and ffprobe commands that make them.

Everything here is a pure function of the upload's ffprobe output, apart
from `capabilities()`, so the rules can be tested without ffmpeg. The worker
(worker.py) runs the commands.

- Both copies are made from the original, never one from the other.
- Both get the same constant frame rate: `target_rate`.
- The Plex copy keeps the source's resolution. It's a remux when the source
  qualifies (`remux_blockers`, then `is_constant_rate`), and an x264 encode
  otherwise.
- The web copy fits inside 1920x1080 (1080x1920 for portrait), is never
  upscaled, and has a bitrate cap.
- HDR is tone-mapped to SDR, unless VIDEO_PIPELINE_PLEX_HDR is "keep".
"""
import re
import shlex
import subprocess
from fractions import Fraction

from django.conf import settings

from . import probe

# The rates a copy can have. A source is rounded to the nearest one.
STANDARD_RATES = (
    Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001),
    Fraction(30), Fraction(50), Fraction(60000, 1001), Fraction(60),
)

# The web copy fits inside these, turned to match the video.
WEB_BOX_LANDSCAPE = (1920, 1080)
WEB_BOX_PORTRAIT = (1080, 1920)

# A remux copies the video stream into MP4 as it is, so the source has to be
# something every player handles.
REMUX_EXTENSIONS = {".mp4", ".mov", ".m4v"}
REMUX_PIX_FMTS = {"yuv420p", "yuvj420p"}
INTERLACED_FIELD_ORDERS = {"tt", "bb", "tb", "bt"}

# A constant frame rate, measured from the packet timestamps: every frame lasts
# 1/rate, give or take this much. MP4s with a 1/600 s timescale can't store
# 29.97 fps exactly and alternate between 20 and 21 ticks (1.7 ms apart),
# which is still constant. Real variable-rate phone footage is off by 10 ms
# and more.
FRAME_TOLERANCE = 0.002
# The rate measured, from the timestamps or ffprobe's average, has to be this
# close (relative) to the standard rate it rounds to.
RATE_TOLERANCE = 0.002

# Names for the reasons shown when the Plex copy is re-encoded.
CODEC_NAMES = {
    "h264": "H.264", "hevc": "HEVC (H.265)", "prores": "ProRes", "mpeg2video": "MPEG-2",
    "mpeg4": "MPEG-4 Part 2", "vp8": "VP8", "vp9": "VP9", "av1": "AV1", "mjpeg": "Motion JPEG",
    "dvvideo": "DV", "wmv3": "WMV", "vc1": "VC-1",
}

# The arguments every ffmpeg run starts with. -progress writes key=value lines
# to stdout every half second, which the worker reads for the progress bar.
COMMON = ["-nostdin", "-hide_banner", "-v", "error", "-nostats", "-progress", "pipe:1", "-y"]
# Without this, some sources (sparse audio, long GOPs) fail with "Too many
# packets buffered for output stream".
MUXING = ["-max_muxing_queue_size", "1024", "-movflags", "+faststart", "-f", "mp4"]


def format_rate(rate):
    """30000/1001 -> "29.97", 30 -> "30"."""
    return f"{float(rate):.3f}".rstrip("0").rstrip(".")


# ---- Frame rate

def source_rate(data):
    """The source's average frame rate from ffprobe, as a float, or None."""
    video = probe.video_stream(data) or {}
    return probe.parse_rate(video.get("avg_frame_rate")) or probe.parse_rate(video.get("r_frame_rate"))


def allowed_rates(cap=None):
    cap = settings.VIDEO_PIPELINE_MAX_FPS if cap is None else cap
    return [rate for rate in STANDARD_RATES if rate <= cap] or [STANDARD_RATES[0]]


def target_rate(data, cap=None):
    """The constant rate both copies get: the source's average, rounded to the
    nearest standard rate and capped at VIDEO_PIPELINE_MAX_FPS. 30 if unknown."""
    allowed = allowed_rates(cap)
    measured = source_rate(data)
    goal = measured if measured else 30
    return min(allowed, key=lambda rate: abs(float(rate) - goal))


def is_constant_rate(times, rate):
    """Whether packet timestamps (seconds, in any order) step by exactly 1/rate.

    Packets come in decode order, which isn't display order when there are
    B-frames, so they're sorted first."""
    times = sorted(times)
    if len(times) < 2:
        return False
    frame = 1 / float(rate)
    previous = times[0]
    for current in times[1:]:
        if abs(current - previous - frame) > FRAME_TOLERANCE:
            return False
        previous = current
    average = (times[-1] - times[0]) / (len(times) - 1)
    return abs(average - frame) / frame <= RATE_TOLERANCE


def parse_pts(line):
    """One line of `scan_command` output -> seconds, or None ("N/A", blank)."""
    value = line.strip().split(",")[0]
    try:
        return float(value)
    except ValueError:
        return None


# ---- Sizes

def _ratio(value):
    """ffprobe's "4:3" -> Fraction(4, 3), or None if missing or zero."""
    try:
        num, den = (int(part) for part in str(value).split(":"))
        return Fraction(num, den) if num > 0 and den > 0 else None
    except (TypeError, ValueError):
        return None


def display_size(data):
    """(width, height) as the video is shown: non-square pixels stretched,
    and turned when the rotation is 90 or 270 degrees. None if unknown."""
    video = probe.video_stream(data) or {}
    width, height = video.get("width"), video.get("height")
    if not width or not height:
        return None
    sar = _ratio(video.get("sample_aspect_ratio"))
    if sar and sar != 1:
        width = round(width * sar)
    if abs(probe.rotation(video)) % 180 == 90:
        width, height = height, width
    return width, height


def _even(value):
    return max(2, int(value) // 2 * 2)


def web_size(width, height):
    """The web copy's size: inside 1920x1080, or 1080x1920 for portrait, never
    upscaled, and even, which H.264 in 4:2:0 needs."""
    box_w, box_h = WEB_BOX_LANDSCAPE if width >= height else WEB_BOX_PORTRAIT
    scale = min(Fraction(1), Fraction(box_w, width), Fraction(box_h, height))
    return _even(width * scale), _even(height * scale)


# ---- The remux check

def remux_blockers(data, extension, rate, cap=None):
    """Why the Plex copy can't be a remux, as phrases to show ("the video is
    HEVC (H.265), not H.264"). Empty if it can, pending the timestamp check
    (`is_constant_rate`), which reads the whole file and so runs last."""
    if not settings.VIDEO_PIPELINE_PLEX_REMUX:
        return ["remuxing is turned off (VIDEO_PIPELINE_PLEX_REMUX)"]
    video = probe.video_stream(data) or {}
    reasons = []

    if extension.lower() not in REMUX_EXTENSIONS:
        reasons.append(f"the file is {extension.lstrip('.').upper() or 'missing its extension'}, not MP4 or MOV")
    codec = video.get("codec_name", "")
    if codec != "h264":
        reasons.append(f"the video is {CODEC_NAMES.get(codec, codec or 'in an unknown format')}, not H.264")
    hdr = probe.HDR_TRANSFERS.get(video.get("color_transfer", ""))
    if hdr:
        reasons.append(f"it's HDR ({hdr})")
    depth = probe.bit_depth(video)
    if depth > 8:
        reasons.append(f"it's {depth}-bit")
    elif video.get("pix_fmt") and video["pix_fmt"] not in REMUX_PIX_FMTS:
        reasons.append(f"its pixel format is {video['pix_fmt']}")
    if video.get("field_order") in INTERLACED_FIELD_ORDERS:
        reasons.append("it's interlaced")

    measured = source_rate(data)
    top = max(allowed_rates(cap))
    if measured is None:
        reasons.append("its frame rate is unknown")
    elif measured > float(top) * (1 + RATE_TOLERANCE):
        reasons.append(f"it's {format_rate(measured)} fps, above the {format_rate(top)} fps cap")
    elif abs(measured - float(rate)) / float(rate) > RATE_TOLERANCE:
        reasons.append(f"its average frame rate, {format_rate(measured)} fps, isn't a standard rate")
    return reasons


# ---- Commands

def scan_command(source, stream_index):
    """Every packet's timestamp, one per line, for the constant-rate check.
    Reads the file without decoding it."""
    return [
        settings.VIDEO_PIPELINE_FFPROBE, "-v", "error", "-select_streams", str(stream_index),
        "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(source),
    ]


def _fps_args(rate, caps):
    # -fps_mode replaced -vsync in ffmpeg 5.1.
    mode = ["-fps_mode", "cfr"] if caps.get("fps_mode", True) else ["-vsync", "cfr"]
    return mode + ["-r", str(rate)]


def _is_hdr(video):
    return video.get("color_transfer", "") in probe.HDR_TRANSFERS


def _named(value, default, unknown=("", "unknown", "unspecified", "reserved")):
    return default if value in unknown else value


def tonemap_filters(video):
    """HDR (HDR10 or HLG) to SDR BT.709, with zscale and the Hable curve. The
    input's transfer, primaries and matrix are spelled out rather than left
    to the frame's tags."""
    transfer = video.get("color_transfer")
    primaries = _named(video.get("color_primaries", ""), "bt2020")
    matrix = _named(video.get("color_space", ""), "bt2020nc")
    return [
        f"zscale=tin={transfer}:pin={primaries}:min={matrix}:t=linear:npl=100",
        "format=gbrpf32le",
        "zscale=p=bt709",
        "tonemap=tonemap=hable:desat=0",
        "zscale=t=bt709:m=bt709:r=tv",
    ]


def _first_filters(video):
    """Filters both encodes start with."""
    filters = []
    if video.get("field_order") in INTERLACED_FIELD_ORDERS:
        filters.append("bwdif=mode=send_frame")
    return filters


def plex_command(data, source, output, rate, remux, caps):
    video = probe.video_stream(data) or {}
    audio = probe.audio_stream(data)
    cmd = [settings.VIDEO_PIPELINE_FFMPEG, *COMMON, "-i", str(source),
           "-map", f"0:{video.get('index', 0)}", "-map", "0:a:0?"]

    if remux:
        cmd += ["-c:v", "copy"]
    else:
        filters = []
        width, height = video.get("width") or 0, video.get("height") or 0
        if width % 2 or height % 2:
            # x264 in 4:2:0 needs even sizes. Drops one row or column.
            filters.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")
        filters += _first_filters(video)
        if _is_hdr(video) and settings.VIDEO_PIPELINE_PLEX_HDR == "keep":
            filters.append("format=yuv420p10le")
            cmd += ["-c:v", "libx265", "-preset", "slow", "-crf", "18", "-tag:v", "hvc1",
                    "-x265-params", "log-level=error",
                    "-color_primaries", _named(video.get("color_primaries", ""), "bt2020"),
                    "-color_trc", video["color_transfer"],
                    "-colorspace", _named(video.get("color_space", ""), "bt2020nc")]
        else:
            if _is_hdr(video):
                filters += tonemap_filters(video)
            filters.append("format=yuv420p")
            cmd += shlex.split(settings.VIDEO_PIPELINE_PROFILES["plex"])
        cmd += ["-vf", ",".join(filters), *_fps_args(rate, caps)]

    if audio is not None and audio.get("codec_name") == "aac":
        cmd += ["-c:a", "copy"]
    else:
        # Keeps the source's channel layout.
        cmd += ["-c:a", "aac", "-b:a", "256k"]
    return cmd + [*MUXING, str(output)]


def web_command(data, source, output, rate, size, caps):
    video = probe.video_stream(data) or {}
    width, height = size
    fast = rate > 30
    cmd = [settings.VIDEO_PIPELINE_FFMPEG, *COMMON, "-i", str(source),
           "-map", f"0:{video.get('index', 0)}", "-map", "0:a:0?",
           # The web copy is public: none of the source's tags (GPS above all)
           # and no chapters.
           "-map_metadata", "-1", "-map_chapters", "-1"]
    filters = _first_filters(video)
    # Scaling first makes tone mapping a 4K source four times cheaper.
    filters.append(f"scale={width}:{height}")
    if _is_hdr(video):
        filters += tonemap_filters(video)
    filters += ["setsar=1", "format=yuv420p"]
    cmd += shlex.split(settings.VIDEO_PIPELINE_PROFILES["web"])
    # Caps bitrate peaks so playback doesn't stall on a weak phone connection.
    cmd += ["-maxrate", "12M" if fast else "8M", "-bufsize", "24M" if fast else "16M"]
    cmd += ["-vf", ",".join(filters), *_fps_args(rate, caps)]
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    return cmd + [*MUXING, str(output)]


# ---- Reading ffmpeg's -progress output

def parse_progress(line, state):
    """Read one line of ffmpeg's -progress output into `state`: "out_time"
    (seconds encoded so far) and "speed". True at the end of each block."""
    key, _, value = line.strip().partition("=")
    if key in ("out_time_us", "out_time_ms"):  # both are in microseconds
        try:
            state["out_time"] = int(value) / 1_000_000
        except ValueError:
            pass
    elif key == "speed":
        try:
            state["speed"] = float(value.rstrip("x"))
        except ValueError:
            pass
    return key == "progress"


# ---- What this server's ffmpeg can do

def parse_version(line):
    """ "ffmpeg version 6.1.1-3ubuntu5 Copyright..." -> (6, 1). Git builds have
    no version number: None."""
    match = re.match(r"ffmpeg version n?(\d+)\.(\d+)", line.strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def _listed(output):
    """The names in `ffmpeg -filters` or `-encoders` output (the second column)."""
    names = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) > 1:
            names.add(parts[1])
    return names


def capabilities():
    """What the worker needs to know about ffmpeg, checked once at startup.
    "missing" lists what's absent, for a warning in the log."""
    ffmpeg = settings.VIDEO_PIPELINE_FFMPEG

    def run(*args):
        return subprocess.run([ffmpeg, "-hide_banner", *args], capture_output=True, text=True,
                              timeout=30, check=False).stdout

    try:
        version_line = (run("-version").splitlines() or [""])[0]
        filters = _listed(run("-filters"))
        encoders = _listed(run("-encoders"))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"Couldn't run {ffmpeg!r}: {exc}", "fps_mode": True, "missing": []}

    version = parse_version(version_line)
    wanted = {"zscale": filters, "tonemap": filters, "bwdif": filters, "libx264": encoders}
    return {
        "version": version_line.removeprefix("ffmpeg version ").split(" Copyright")[0],
        # Unknown (a git build) means recent.
        "fps_mode": version is None or version >= (5, 1),
        "missing": sorted(name for name, found in wanted.items() if name not in found),
    }
