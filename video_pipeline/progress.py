"""Where an upload's background work stands: its fingerprint and its two copies.

`VideoJob.encodes` has one entry per task, written by the worker. A missing
entry means pending.

    {"hash": {"state": "done", "progress": 100, "seconds": 41.2},
     "plex": {"state": "running", "progress": 43, "mode": "encode",
              "reasons": ["the video is HEVC (H.265), not H.264"], "rate": "30000/1001",
              "started_at": <epoch>, "phase_started_at": <epoch>},
     "web":  {"state": "done", "progress": 100, "rate": "30000/1001", "width": 1920,
              "height": 1080, "seconds": 300.5, "output": {...}}}

`rows` and `summary` turn that into what the pages show.
"""
import time
from fractions import Fraction

from django.template.defaultfilters import filesizeformat

HASH, PLEX, WEB = "hash", "plex", "web"
KEYS = (HASH, PLEX, WEB)
PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"

TITLES = {HASH: "Fingerprint", PLEX: "Plex copy", WEB: "Web copy"}
SHORT_NAMES = {HASH: "fingerprint", PLEX: "Plex copy", WEB: "web copy"}

# A time left isn't shown until this much is done: the first percent is a poor guide.
ETA_FROM_PERCENT = 2


def entry(job, key):
    return {"state": PENDING, "progress": 0, **(job.encodes or {}).get(key, {})}


def busy(job):
    """Whether the worker still has something to do for this job."""
    return job.state in job.WORK_STATES and any(entry(job, key)["state"] in (PENDING, RUNNING) for key in KEYS)


def failed_keys(job):
    return [key for key in KEYS if entry(job, key)["state"] == FAILED]


def format_seconds(seconds):
    """41 -> "41 s", 300 -> "5 min", 4500 -> "1 h 15 min", 7200 -> "2 h"."""
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _fps(rate):
    try:
        return f"{float(Fraction(rate)):.3f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError, ZeroDivisionError):
        return ""


def join_phrases(phrases):
    """["a", "b", "c"] -> "a, b and c"."""
    if len(phrases) < 2:
        return "".join(phrases)
    return ", ".join(phrases[:-1]) + " and " + phrases[-1]


def _time_left(item, now):
    done = item.get("progress") or 0
    started = item.get("phase_started_at") or item.get("started_at")
    if done < ETA_FROM_PERCENT or not started or done >= 100:
        return ""
    elapsed = now - started
    return format_seconds(elapsed * (100 - done) / done)


def _text(key, item, now, duration):
    state, done = item["state"], int(item.get("progress") or 0)
    if state == PENDING:
        return "Waiting"
    if state == FAILED:
        return "Failed"
    if state == RUNNING:
        if key == PLEX and not item.get("mode"):
            return f"Checking the frame rate · {done}%"
        verb = {HASH: "Reading the file", WEB: "Encoding"}.get(key)
        if key == PLEX:
            verb = "Remuxing" if item["mode"] == "remux" else "Re-encoding"
        text = f"{verb} · {done}%"
        left = _time_left(item, now)
        return f"{text} · about {left} left" if left else text
    text = "Done"
    seconds = item.get("seconds")
    if seconds is not None:
        text += f" in {format_seconds(seconds)}"
        # How long an encode takes for each second of video: the figure that
        # decides whether the Plex profile stays on x264 "slow".
        if key != HASH and item.get("mode", "encode") == "encode" and duration:
            text += f" ({seconds / duration:.1f}× the video's length)"
    return text


def _detail(key, item):
    parts = []
    if key == PLEX and item.get("mode") == "remux":
        parts.append("A remux: the video stream is copied as it is, which is fast and lossless.")
    elif key == PLEX and item.get("mode") == "encode":
        parts.append(f"Re-encoded because {join_phrases(item.get('reasons') or ['it has to be'])}.")
    output = item.get("output")
    if key != HASH and output:
        size = filesizeformat(output["size"]) if output.get("size") else ""
        fps = _fps(output.get("fps")) if output.get("fps") else ""
        parts.append(" · ".join(filter(None, [
            f"{output.get('width')} × {output.get('height')}", f"{fps} fps" if fps else "", size])))
    elif key == WEB and item.get("width"):
        parts.append(f"{item['width']} × {item['height']} at {_fps(item.get('rate'))} fps")
    return " ".join(parts)


def rows(job, now=None):
    """One dict per task, for the details page and its status.json."""
    now = time.time() if now is None else now
    duration = job.facts.get("duration") if job.probe else None
    result = []
    for key in KEYS:
        item = entry(job, key)
        state = item["state"]
        result.append({
            "key": key,
            "title": TITLES[key],
            "state": state,
            "progress": 100 if state == DONE else min(100, int(item.get("progress") or 0)),
            "text": _text(key, item, now, duration),
            "detail": _detail(key, item),
            "error": item.get("error", "") if state == FAILED else "",
        })
    return result


def summary(job):
    """One line for page 1: "Plex copy 43% · web copy waiting"."""
    items = {key: entry(job, key) for key in KEYS}
    if all(item["state"] == PENDING for item in items.values()):
        return "waiting for the worker"
    parts = []
    for key, item in items.items():
        if item["state"] == RUNNING:
            parts.append(f"{SHORT_NAMES[key]} {int(item.get('progress') or 0)}%")
        elif item["state"] == FAILED:
            parts.append(f"{SHORT_NAMES[key]} failed")
        elif item["state"] == PENDING:
            parts.append(f"{SHORT_NAMES[key]} waiting")
    return " · ".join(parts) if parts else "copies ready"
