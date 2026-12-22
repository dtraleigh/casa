"""Page 2's defaults, and saving what's entered there to the job.

Before the details are first saved, the form starts with:

- Name: the title typed on page 1, exactly. Without one, the filename stem,
  with "_" as spaces.
- Date taken: the best detected date (extract.py), with where it came from.
- Coordinates: the file's GPS; if none, those of the last video published
  through Casa, if that was within the last hour (as leoandjen's own form does).
- Folders: the ones the last published job used, if they still exist;
  otherwise the root.
- Base filename: "<title> - <date taken>" (the date as YYYY-MM-DD, left off
  while there's none), made safe for Windows. Without a title, the filename
  stem, made safe for Windows. It names the archived original too.

After that, the form shows what was saved.
"""
from datetime import timedelta
from pathlib import PureWindowsPath

from django.db import transaction
from django.utils import timezone
from django.utils.timesince import timesince

from . import extract, folders
from .forms import MAX_NAME
from .models import VideoJob

RECENT_COORDINATES = timedelta(hours=1)
DATED_SUFFIX = " - YYYY-MM-DD"


def stem(job):
    return PureWindowsPath(job.original_filename).stem


def title_parts(title):
    """The title as it starts a base filename: (with a date after it, alone).
    With a date, it's shortened if need be so the date still fits."""
    return (folders.safe_base(title, max_length=MAX_NAME - len(DATED_SUFFIX)), folders.safe_base(title))


def titled_base(title, day):
    """ "<title> - YYYY-MM-DD", or the title alone when there's no date yet."""
    dated, alone = title_parts(title)
    if not day:
        return alone
    return f"{dated} - {day.isoformat() if hasattr(day, 'isoformat') else day}"


def ensure_detected(job):
    """Uploads finished before the details page existed have no `detected`: work it out now."""
    if not job.detected and job.probe:
        job.detected = extract.detect(job.probe, job.original_filename, job.created_at)
        VideoJob.objects.filter(pk=job.pk).update(detected=job.detected)


def picks(ids, names):
    return [f"id:{pk}" for pk in ids] + [f"new:{name}" for name in names]


def last_published(exclude=None):
    jobs = VideoJob.objects.filter(state=VideoJob.State.PUBLISHED, published_at__isnull=False)
    if exclude is not None:
        jobs = jobs.exclude(pk=exclude.pk)
    return jobs.order_by("-published_at").first()


def recent_coordinates(job, now=None):
    """(lat, lon, note) from the last video published within the hour, or None."""
    now = now or timezone.now()
    previous = last_published(exclude=job)
    if previous is None or previous.lat is None or previous.lon is None:
        return None
    if now - previous.published_at > RECENT_COORDINATES:
        return None
    return previous.lat, previous.lon, f"From {previous.display_name}, published {timesince(previous.published_at, now)} ago."


def initial(job):
    """(initial form values, notes saying where the defaults came from)."""
    if job.name:
        return {
            "name": job.name,
            "date_shot": job.date_shot,
            "description": job.description,
            "albums": picks(job.album_ids, job.new_album_names),
            "tags": picks(job.tag_ids, job.new_tag_names),
            "coordinates": f"{job.lat}, {job.lon}" if job.lat is not None and job.lon is not None else "",
            "archive_dir": job.archive_dir,
            "plex_dir": job.plex_dir,
            "base_name": job.base_name,
        }, {}

    notes = {}
    values = {
        "name": job.title or " ".join(stem(job).replace("_", " ").split())[:MAX_NAME],
        "description": "",
        "albums": [],
        "tags": [],
    }

    chosen = extract.preselected_date(job.detected)
    values["date_shot"] = chosen["date"] if chosen else None
    if chosen:
        notes["date"] = f"From {chosen['source']}."
    values["base_name"] = titled_base(job.title, values["date_shot"]) if job.title else folders.safe_base(stem(job))

    found = (job.detected or {}).get("gps")
    recent = recent_coordinates(job)
    if found:
        values["coordinates"] = f"{found['lat']}, {found['lon']}"
        notes["coordinates"] = f"From {found['source']}, in the file."
    elif recent:
        values["coordinates"] = f"{recent[0]}, {recent[1]}"
        notes["coordinates"] = recent[2]
    else:
        values["coordinates"] = ""

    previous = last_published(exclude=job)
    for field in ("archive_dir", "plex_dir"):
        used = getattr(previous, field) if previous else ""
        values[field] = used if used and folders.exists(used) else ""
    if previous:
        notes["folders"] = f"The folders {previous.display_name} went to."
    return values, notes


def save(job_id, data):
    """Save cleaned DetailsForm data. Returns the job, or None if it's no longer
    waiting for details (canceled or published from another tab)."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None or job.state != VideoJob.State.EDITING:
            return None
        coordinates = data["coordinates"] or (None, None)
        job.name = data["name"]
        job.date_shot = data["date_shot"]
        job.description = data["description"]
        job.album_ids, job.new_album_names = data["albums"]["ids"], data["albums"]["new"]
        job.tag_ids, job.new_tag_names = data["tags"]["ids"], data["tags"]["new"]
        job.lat, job.lon = coordinates
        job.archive_dir = data["archive_dir"]
        job.plex_dir = data["plex_dir"]
        job.base_name = data["base_name"]
        job.last_activity_at = timezone.now()
        job.save(update_fields=[
            "name", "date_shot", "description", "album_ids", "new_album_names", "tag_ids", "new_tag_names",
            "lat", "lon", "archive_dir", "plex_dir", "base_name", "last_activity_at",
        ])
        return job
