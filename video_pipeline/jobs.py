"""State changes that delete files: Cancel, and the cleanup check.

Staging files are deleted after the state change commits, so a rolled-back
transaction never leaves a live job without its files.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import staging
from .models import VideoJob

logger = logging.getLogger(__name__)

# The cleanup check leaves a staging folder alone for this long after it last
# changed, so it never races a job that's being created.
ORPHAN_GRACE = timedelta(hours=1)


class StateError(Exception):
    """The job isn't in a state that allows this."""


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
