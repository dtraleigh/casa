import hashlib
import os
from datetime import date
from functools import lru_cache

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.utils import timezone
from django.utils.timesince import timesince

register = template.Library()


@register.simple_tag
def static_versioned(path):
    """{% static %} plus "?v=" and a fingerprint of the file. nginx serves
    static files with no caching rules, so a browser may keep using a script
    it fetched earlier for hours; a new fingerprint after a deploy makes it
    fetch the new one, so a page and its script always match."""
    found = finders.find(path)
    if not found:
        return static(path)
    stat = os.stat(found)
    return f"{static(path)}?v={_fingerprint(found, stat.st_mtime_ns, stat.st_size)}"


@lru_cache(maxsize=32)
def _fingerprint(file, mtime_ns, size):
    """The start of the file's SHA-256. The time and size are in the arguments
    so a changed file is read again, even without a restart."""
    with open(file, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


@register.filter
def ago(moment, seconds=False):
    """Under a minute: "just now", or with `seconds`, "31 seconds ago" (for
    the worker's last heartbeat, where "just now" would sound fine). Otherwise
    "3 days ago"."""
    if not moment:
        return ""
    elapsed = (timezone.now() - moment).total_seconds()
    if elapsed < 60:
        return f"{max(1, int(elapsed))} seconds ago" if seconds else "just now"
    return f"{timesince(moment)} ago"


@register.filter
def duration(seconds):
    """83.4 -> "1:23", 3723 -> "1:02:03"."""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


@register.filter
def fps(rate):
    """29.97002997 -> "29.97", 30.0 -> "30", 23.976023976 -> "23.976"."""
    try:
        return f"{float(rate):.3f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return ""


@register.filter
def extensions(exts):
    """(".mp4", ".mov") -> "mp4 mov"."""
    return " ".join(ext.lstrip(".") for ext in exts)


@register.filter
def isodate(text):
    """ "2026-12-19" -> a date, for the date filter. None if it isn't one."""
    try:
        return date.fromisoformat(str(text))
    except ValueError:
        return None
