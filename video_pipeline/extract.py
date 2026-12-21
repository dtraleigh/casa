"""Where and when a video was taken, from its ffprobe tags and its filename.

Stored on the job as `detected` at Finish:

    {"dates": [{"date": "2026-12-19", "source": "the iPhone's creation date",
                "detail": "2026-12-19 15:30:12 -05:00", "export": False}, ...],
     "gps": {"lat": "35.779600", "lon": "-78.638200", "source": "the iPhone's location"} | None}

Dates come in the spec's order of preference, and the details page preselects
the first that isn't marked `export`:

1. `com.apple.quicktime.creationdate`: an iPhone's local time, with its offset.
2. A date in the filename: PXL_20261219_..., VID_20261219_..., 20261219_153012.
3. The container's `creation_time`, in UTC, converted to Casa's time zone.
   Within 24 h of the upload it's probably the export date, so it's marked
   `export` and only offered, not preselected.

Editors often drop GPS and replace the creation date with the export date, so
an edited master often has neither. That's expected.
"""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import PureWindowsPath
from zoneinfo import ZoneInfo

from django.conf import settings

from . import probe

EXPORT_WINDOW = timedelta(hours=24)
SIX_PLACES = Decimal("0.000001")

GPS_TAGS = (
    ("com.apple.quicktime.location.iso6709", "the iPhone's location"),
    ("location", "the phone's location"),
    ("location-eng", "the phone's location"),
)

# Eight digits that make a date, not part of a longer number, optionally
# followed by a time: PXL_20261219_153012345, VID-20261219-WA0001, 20261219_153012.
FILENAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?!\d)")
FILENAME_DASHED_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)")

# ISO 6709: latitude then longitude, each signed, as degrees (DD.DD), degrees
# and minutes (DDMM.MM) or degrees, minutes and seconds (DDMMSS.SS), then
# an optional altitude, an optional CRS, and a closing "/".
ISO6709 = re.compile(r"^\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)?(?:CRS[^/]*)?/?\s*$")


def all_tags(data):
    """The container's tags, then the video stream's, with lowercase keys.
    The container wins when both have one."""
    merged = {}
    sources = [data.get("format", {}).get("tags", {})]
    video = probe.video_stream(data)
    if video:
        sources.append(video.get("tags", {}))
    for tags in sources:
        for key, value in (tags or {}).items():
            merged.setdefault(str(key).lower(), value)
    return merged


# ---- GPS

def _degrees(text, degree_digits):
    """One ISO 6709 coordinate as decimal degrees. `degree_digits` is 2 for
    latitude and 3 for longitude; more digits before the point means
    minutes, then seconds."""
    sign = -1 if text[0] == "-" else 1
    body = text[1:]
    whole, _, fraction = body.partition(".")
    fraction = f".{fraction}" if fraction else ""
    extra = len(whole) - degree_digits
    if extra == 0:
        value = Decimal(whole + fraction)
    elif extra == 2:
        value = Decimal(whole[:degree_digits]) + Decimal(whole[degree_digits:] + fraction) / 60
    elif extra == 4:
        value = (Decimal(whole[:degree_digits]) + Decimal(whole[degree_digits:degree_digits + 2]) / 60
                 + Decimal(whole[degree_digits + 2:] + fraction) / 3600)
    else:
        raise ValueError(text)
    return sign * value


def parse_iso6709(text):
    """ "+35.7796-078.6382+095.000/" -> (Decimal("35.779600"), Decimal("-78.638200")).
    None if it isn't ISO 6709, is out of range, or is 0, 0 (no fix)."""
    match = ISO6709.match(str(text or ""))
    if not match:
        return None
    try:
        lat = _degrees(match.group(1), 2)
        lon = _degrees(match.group(2), 3)
    except (ValueError, InvalidOperation):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat.quantize(SIX_PLACES), lon.quantize(SIX_PLACES)


def gps(data):
    tags = all_tags(data)
    for key, source in GPS_TAGS:
        found = parse_iso6709(tags.get(key))
        if found:
            lat, lon = found
            return {"lat": str(lat), "lon": str(lon), "source": source}
    return None


# ---- Dates

def _local_zone():
    return ZoneInfo(settings.TIME_ZONE)


def _parse_datetime(text):
    try:
        return datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None


def _filename_dates(filename):
    stem = PureWindowsPath(filename).stem
    found = []
    for pattern in (FILENAME_DATE, FILENAME_DASHED_DATE):
        for match in pattern.finditer(stem):
            try:
                found.append((date(*(int(part) for part in match.groups())), match.group(0)))
            except ValueError:
                continue
    return found


def dates(data, filename, uploaded_at):
    """Date candidates, best first, one per date. See the module docstring."""
    tags = all_tags(data)
    local = _local_zone()
    upload_day = uploaded_at.astimezone(local).date()
    candidates = []

    shot = _parse_datetime(tags.get("com.apple.quicktime.creationdate"))
    if shot is not None:
        if shot.tzinfo is None:
            shot = shot.replace(tzinfo=local)
        candidates.append({"date": shot.date(), "source": "the iPhone's creation date",
                           "detail": shot.isoformat(sep=" "), "export": False})

    for day, text in _filename_dates(filename):
        candidates.append({"date": day, "source": "the filename", "detail": text, "export": False})

    created = _parse_datetime(tags.get("creation_time"))
    if created is not None:
        if created.tzinfo is None:
            created = created.replace(tzinfo=ZoneInfo("UTC"))
        candidates.append({
            "date": created.astimezone(local).date(), "source": "the file's creation time",
            "detail": created.astimezone(local).isoformat(sep=" ", timespec="seconds"),
            "export": abs(uploaded_at - created) < EXPORT_WINDOW,
        })

    result, seen = [], set()
    for candidate in candidates:
        day = candidate["date"]
        # A date after the upload is a wrong clock, not a real date.
        if day > upload_day + timedelta(days=1) or day.year < 1900 or day in seen:
            continue
        seen.add(day)
        result.append({**candidate, "date": day.isoformat()})
    return result


def detect(data, filename, uploaded_at):
    """What `VideoJob.detected` holds."""
    return {"dates": dates(data, filename, uploaded_at), "gps": gps(data)}


def preselected_date(detected):
    """The date the details form starts with: the first that isn't an export date."""
    for candidate in (detected or {}).get("dates", []):
        if not candidate.get("export"):
            return candidate
    return None
