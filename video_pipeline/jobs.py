"""State changes: Publish, Retry, Edit details, Discard and Cancel, and the
cleanup check.

Staging files are deleted after the state change commits, so a rolled-back
transaction never leaves a live job without its files.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import dateformat, timezone

from . import folders, leoandjen, staging
from .models import VideoJob

logger = logging.getLogger(__name__)

# The cleanup check leaves a staging folder alone for this long after it last
# changed, so it never races a job that's being created.
ORPHAN_GRACE = timedelta(hours=1)

# The most earlier uploads a duplicate warning names.
DUPLICATES_SHOWN = 5


class StateError(Exception):
    """The job isn't in a state that allows this."""


def _day(moment):
    return dateformat.format(timezone.localtime(moment), "N j, Y")


def _earlier(jobs):
    """Earlier uploads for a duplicate warning: published ones first, then the
    rest, newest first within each, as {name, status, url} dicts."""
    jobs = sorted(jobs, key=lambda job: job.created_at, reverse=True)
    jobs.sort(key=lambda job: job.state != VideoJob.State.PUBLISHED)
    result = []
    for job in jobs[:DUPLICATES_SHOWN]:
        if job.state == VideoJob.State.PUBLISHED:
            status = f"published {_day(job.published_at or job.created_at)}"
        elif job.state in (VideoJob.State.QUEUED, VideoJob.State.PUBLISHING):
            status = "being published now"
        elif job.state == VideoJob.State.FAILED:
            status = f"uploaded {_day(job.created_at)}, its publish failed"
        else:
            status = f"uploaded {_day(job.created_at)}, {job.stage}"
        result.append({"name": job.display_name, "status": status, "url": job.continue_url or ""})
    return result


def duplicates(job):
    """Other uploads of exactly this file (same SHA-256), for the warning on the
    details and review pages. Empty until the fingerprint is done. Canceled
    jobs don't count."""
    if not job.sha256:
        return []
    return _earlier(VideoJob.objects.filter(sha256=job.sha256)
                    .exclude(pk=job.pk).exclude(state=VideoJob.State.CANCELED))


def earlier_uploads(filename, size):
    """Finished uploads with this filename and size, checked when a file is
    picked on page 1, before any of it is sent: on a phone over cellular,
    that's the time to find out. An interrupted upload isn't listed, because
    picking its file resumes it."""
    return _earlier(VideoJob.objects.filter(original_filename=filename, size=size)
                    .exclude(state__in=[VideoJob.State.CANCELED, VideoJob.State.UPLOADING]))


def delete_staging_after_commit(job_id):
    def delete():
        try:
            staging.delete_job_dir(job_id)
        except OSError as exc:
            # Expected while the worker still has a file open: on the data
            # disk's FUSE mount, a deleted file that's still open lingers as a
            # hidden .fuse_hidden file until it's closed, so its folder isn't
            # empty yet. The worker deletes the folder once it has stopped
            # ffmpeg, and the cleanup check catches anything left over.
            logger.warning("Couldn't delete the staging folder of job %s yet: %s", job_id, exc)
    transaction.on_commit(delete, robust=True)


def end_job(job, reason=""):
    """Mark a locked job canceled and delete its staging folder after commit."""
    job.state = VideoJob.State.CANCELED
    job.error = reason
    job.save(update_fields=["state", "error"])
    delete_staging_after_commit(job.id)


def cancel(job_id, reason="", by=None):
    """Cancel a job that hasn't started delivery. Returns the job."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().get(pk=job_id)
        if not job.can_cancel:
            raise StateError(f"{job.display_name} is {job.get_state_display().lower()}, so it can't be canceled.")
        end_job(job, reason)
    logger.info("Canceled job %s (%s)%s%s", job.id, job.original_filename,
                f" by {by}" if by else "", f": {reason}" if reason else "")
    return job


def publish_problems(job):
    """What has to be fixed before Publish, as (page, message) pairs."""
    problems = []
    if not job.name or not job.date_shot or not (job.album_ids or job.new_album_names):
        problems.append(("details", "The details aren't complete."))
    elif not job.details_locked:
        for rel, label in ((job.archive_dir, "archive"), (job.plex_dir, "Plex")):
            if not folders.exists(rel):
                problems.append(("details", f"The {label} folder, {folders.display(rel)}, can't be found."))
    if job.poster_time is None:
        problems.append(("poster", "No poster frame is picked."))
    return problems


def publish(job_id):
    """Queue an editing job for publishing. The worker takes it once its copies
    are ready. Raises StateError if it isn't waiting for Publish, or isn't ready."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().get(pk=job_id)
        if job.state != VideoJob.State.EDITING:
            raise StateError(f"{job.display_name} is {job.get_state_display().lower()}, so it can't be published now.")
        problems = publish_problems(job)
        if problems:
            raise StateError(" ".join(message for _, message in problems))
        delivered = dict(job.delivered or {})
        steps = dict(delivered.get("steps") or {})
        # After Edit details: a new poster time means a new poster, and the
        # failed steps run again.
        if (delivered.get("poster") or {}).get("time") != job.poster_time:
            steps.pop("poster", None)
        for key, step in list(steps.items()):
            if step.get("state") != "done":
                steps.pop(key)
        delivered["steps"] = steps
        job.delivered = delivered
        job.state = VideoJob.State.QUEUED
        job.error = ""
        job.field_errors = {}
        job.last_activity_at = timezone.now()
        job.save(update_fields=["delivered", "state", "error", "field_errors", "last_activity_at"])
    logger.info("Job %s (%s) queued for publishing", job.id, job.display_name)
    return job


def retry_publish(job_id):
    """A failed publish goes back in the queue, to carry on from the step that failed."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().get(pk=job_id)
        if job.state != VideoJob.State.FAILED:
            raise StateError(f"{job.display_name} hasn't failed, so there's nothing to retry.")
        steps = {key: step for key, step in ((job.delivered or {}).get("steps") or {}).items()
                 if step.get("state") == "done"}
        job.delivered = {**(job.delivered or {}), "steps": steps}
        job.state = VideoJob.State.QUEUED
        job.error = ""
        job.field_errors = {}
        job.last_activity_at = timezone.now()
        job.save(update_fields=["delivered", "state", "error", "field_errors", "last_activity_at"])
    logger.info("Job %s (%s) retrying its publish", job.id, job.display_name)
    return job


def edit_details(job_id):
    """A publish leoandjen turned down goes back to the details page. The
    folders and base name stay as they are: the files are already there."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().get(pk=job_id)
        if job.state != VideoJob.State.FAILED:
            raise StateError(f"{job.display_name} hasn't failed, so its details can't be reopened.")
        job.state = VideoJob.State.EDITING
        job.error = ""
        job.last_activity_at = timezone.now()
        job.save(update_fields=["state", "error", "last_activity_at"])
    return job


def discard(job_id, by=None):
    """Give up on a failed publish. Returns (job, "published" | "discarded").

    First leoandjen is asked whether the video got there after all (a lost
    answer): then the job is marked published instead. Otherwise staging is
    deleted, and so is the Plex copy if it was already moved. The archived
    original is kept. Raises leoandjen.LeoandjenError if leoandjen can't be
    asked, so nothing is discarded on a guess."""
    with transaction.atomic():
        job = VideoJob.objects.select_for_update().get(pk=job_id)
        if job.state != VideoJob.State.FAILED:
            raise StateError(f"{job.display_name} hasn't failed, so it can't be discarded.")
        delivered = job.delivered or {}
        existing = leoandjen.find(job.id) if (delivered.get("leoandjen") or {}).get("attempted") else None
        if existing:
            job.state = VideoJob.State.PUBLISHED
            job.published_at = timezone.now()
            job.leoandjen_video_id, job.leoandjen_url = existing["id"], existing["url"]
            job.error = ""
            job.field_errors = {}
            job.save(update_fields=["state", "published_at", "leoandjen_video_id", "leoandjen_url",
                                    "error", "field_errors"])
            _thumbnail_from_staging(job)
            delete_staging_after_commit(job.id)
            outcome = "published"
        else:
            plex = (delivered.get("plex") or {}).get("path")
            if plex:
                _delete_delivered_after_commit(Path(plex))
            end_job(job, "Discarded after a failed publish.")
            outcome = "discarded"
    logger.info("Job %s (%s) %s%s", job.id, job.original_filename,
                "found on leoandjen, so marked published" if outcome == "published" else "discarded",
                f" by {by}" if by else "")
    return job, outcome


def _thumbnail_from_staging(job):
    from .publish import make_thumbnail, poster_path, thumb_path
    poster = poster_path(job.id)
    if poster.exists() and not thumb_path(job.id).exists():
        make_thumbnail(poster, thumb_path(job.id))


def _delete_delivered_after_commit(path):
    """Delete a file the pipeline delivered (the Plex copy), if it's under the root."""
    def delete():
        try:
            if path.resolve().is_relative_to(folders.root().resolve()):
                path.unlink(missing_ok=True)
                logger.info("Deleted %s", path)
            else:
                logger.warning("Not deleting %s: it isn't under the archive root", path)
        except OSError as exc:
            logger.warning("Couldn't delete %s: %s", path, exc)
    transaction.on_commit(delete, robust=True)


def cleanup(now=None):
    """The hourly check. Cancels uploads interrupted for longer than
    VIDEO_PIPELINE_STALE_UPLOAD_DAYS, and deletes staging folders whose job is
    over or gone. A finished upload or a failed publish is never touched,
    however old. Returns counts of what it did."""
    now = now or timezone.now()
    counts = {"expired": 0, "orphans": 0}

    days = settings.VIDEO_PIPELINE_STALE_UPLOAD_DAYS
    stale = VideoJob.objects.filter(
        state=VideoJob.State.UPLOADING, last_activity_at__lt=now - timedelta(days=days),
    ).values_list("id", flat=True)
    for job_id in stale:
        try:
            with transaction.atomic():
                job = VideoJob.objects.select_for_update().get(pk=job_id)
                # Re-checked under the lock: a chunk may have just arrived.
                if job.state != VideoJob.State.UPLOADING or job.last_activity_at >= now - timedelta(days=days):
                    continue
                end_job(job, f"The upload stopped and had no new data for {days} days, so it was canceled.")
        except VideoJob.DoesNotExist:
            continue
        counts["expired"] += 1
        logger.info("Cleanup: canceled interrupted upload %s (%s, %s of %s bytes)",
                    job.id, job.original_filename, job.bytes_received, job.size)

    if not staging.root_ok():
        return counts

    staged = {str(job_id) for job_id in VideoJob.objects.filter(
        state__in=VideoJob.STAGED_STATES).values_list("id", flat=True)}
    for entry in staging.root().iterdir():
        # Only folders this app made: named by a UUID, in its canonical form.
        try:
            if not entry.is_dir() or str(uuid.UUID(entry.name)) != entry.name:
                continue
        except ValueError:
            continue
        if entry.name in staged:
            continue
        try:
            changed = datetime.fromtimestamp(entry.stat().st_mtime, tz=dt_timezone.utc)
        except OSError:
            continue
        if now - changed < ORPHAN_GRACE:
            continue
        try:
            staging.delete_job_dir(entry.name)
        except OSError:
            logger.exception("Cleanup: couldn't delete orphaned staging folder %s", entry.name)
            continue
        counts["orphans"] += 1
        logger.info("Cleanup: deleted staging folder %s, whose job is over or gone", entry.name)
    return counts
