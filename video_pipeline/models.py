"""One VideoJob per uploaded video, from the first chunk to leoandjen.

The spec, docs/video-upload-pipeline-spec.md, describes every field. Fields
for later steps (details, poster, delivery) are here from the start so the
model needs no reshuffling as those steps land.
"""
import uuid
from datetime import timedelta
from functools import cached_property
from pathlib import PureWindowsPath

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone

from . import probe


class VideoJob(models.Model):
    class State(models.TextChoices):
        UPLOADING = "uploading", "Uploading"
        EDITING = "editing", "Editing"
        QUEUED = "queued", "Queued"
        PUBLISHING = "publishing", "Publishing"
        PUBLISHED = "published", "Published"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    # States whose files are still in staging. A staging folder belonging to
    # any other job, or to no job, is deleted by the cleanup check.
    STAGED_STATES = frozenset({State.UPLOADING, State.EDITING, State.QUEUED, State.PUBLISHING, State.FAILED})
    # Cancel is offered until delivery starts. After that, only Retry or Discard.
    CANCELABLE_STATES = frozenset({State.UPLOADING, State.EDITING, State.QUEUED})
    # States in which the worker fingerprints the upload and makes its copies.
    WORK_STATES = frozenset({State.EDITING, State.QUEUED})
    # Publish was clicked: the status page is where these are followed.
    AFTER_PUBLISH_STATES = frozenset({State.QUEUED, State.PUBLISHING, State.FAILED, State.PUBLISHED})
    # An upload with no new chunk for this long is shown as paused.
    UPLOAD_ACTIVE_WINDOW = timedelta(minutes=5)

    # Also sent to leoandjen as pipeline_job, which makes a retried publish safe.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="video_jobs")
    created_at = models.DateTimeField(auto_now_add=True)
    # Set by the person's own actions (a chunk, Finish, a details save), not by
    # the worker, so "waiting 3 days" means what it says.
    last_activity_at = models.DateTimeField(default=timezone.now)
    published_at = models.DateTimeField(null=True, blank=True)

    state = models.CharField(max_length=20, choices=State.choices, default=State.UPLOADING)
    # The worker's tasks: {"hash": {...}, "plex": {...}, "web": {...}}, each
    # with a state (pending, running, done, failed), progress and error. See
    # progress.py.
    encodes = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, help_text="The last failure shown to the user.")
    field_errors = models.JSONField(default=dict, blank=True, help_text="leoandjen's 400 response, if any.")

    # Upload
    original_filename = models.CharField(max_length=255)
    # Typed on page 1, optional. Page 2 starts with it as the Name and in the
    # base filename, "<title> - <date taken>".
    title = models.CharField(max_length=200, blank=True)
    size = models.BigIntegerField()
    bytes_received = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)

    # Probe and extraction. The facts (duration, size, codec...) are worked out
    # from `probe` when shown; `detected` holds the date and GPS candidates.
    probe = models.JSONField(default=dict, blank=True)
    detected = models.JSONField(default=dict, blank=True)

    # Details (page 2) and poster (page 3)
    name = models.CharField(max_length=200, blank=True)
    date_shot = models.DateField(null=True, blank=True)
    description = models.TextField(blank=True)
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lon = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    # leoandjen ids. No foreign keys: they live in another site's database.
    album_ids = models.JSONField(default=list, blank=True)
    tag_ids = models.JSONField(default=list, blank=True)
    # Created in leoandjen at Publish, never before.
    new_album_names = models.JSONField(default=list, blank=True)
    new_tag_names = models.JSONField(default=list, blank=True)
    base_name = models.CharField(max_length=200, blank=True)
    poster_time = models.FloatField(null=True, blank=True)
    # Relative to VIDEO_PIPELINE_ROOT.
    archive_dir = models.CharField(max_length=500, blank=True)
    plex_dir = models.CharField(max_length=500, blank=True)

    # Delivery
    delivered = models.JSONField(default=dict, blank=True, help_text="Per publish step: final path, etc.")
    leoandjen_video_id = models.IntegerField(null=True, blank=True)
    leoandjen_url = models.URLField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.display_name} ({self.get_state_display().lower()})"

    @property
    def display_name(self):
        return self.name or self.title or self.original_filename

    @property
    def extension(self):
        """The original's extension, lowercased: '.mov'. Checked at upload start."""
        return PureWindowsPath(self.original_filename).suffix.lower()

    @cached_property
    def facts(self):
        return probe.facts(self.probe) if self.probe else {}

    # Upload progress

    @property
    def upload_complete(self):
        return self.bytes_received >= self.size

    @property
    def upload_percent(self):
        """Whole percent received. Never shows 100 until the last byte is in."""
        if self.size <= 0 or self.upload_complete:
            return 100
        return min(99, self.bytes_received * 100 // self.size)

    @property
    def upload_active(self):
        return timezone.now() - self.last_activity_at < self.UPLOAD_ACTIVE_WINDOW

    # Where the job stands, for page 1's Unfinished list

    @property
    def stage(self):
        if self.state == self.State.UPLOADING:
            if self.upload_complete:
                return "uploaded, not yet checked"
            if self.upload_active:
                return f"uploading {self.upload_percent}%"
            return f"upload paused at {self.upload_percent}%"
        if self.state == self.State.EDITING:
            if not self.name:
                return "needs details"
            if self.poster_time is None:
                return "needs a poster"
            return "ready to publish"
        if self.state in (self.State.QUEUED, self.State.PUBLISHING):
            return "publishing"
        return self.get_state_display().lower()

    @property
    def can_cancel(self):
        return self.state in self.CANCELABLE_STATES

    @property
    def continue_url(self):
        """The page where the person left off, or None if there isn't one: the
        details page until they're saved, then the poster page, then the review
        page. After Publish, the status page."""
        if self.state == self.State.EDITING:
            if not self.name:
                page = "video_pipeline:details"
            elif self.poster_time is None:
                page = "video_pipeline:poster"
            else:
                page = "video_pipeline:review"
            return reverse(page, args=[self.id])
        if self.state in self.AFTER_PUBLISH_STATES:
            return reverse("video_pipeline:status", args=[self.id])
        return None

    @property
    def delivered_paths(self):
        """Where the original and the Plex copy went, in Windows form, once moved."""
        result = {}
        for key in ("archive", "plex"):
            record = (self.delivered or {}).get(key) or {}
            if record.get("state") == "done":
                result[key] = record.get("display", "")
        return result

    @property
    def details_locked(self):
        """After a publish has moved a file, the folders and base name can't change."""
        return any(((self.delivered or {}).get(key) or {}).get("state") for key in ("archive", "plex"))


class WorkerStatus(models.Model):
    """The background worker's heartbeat: a single row (pk 1), written by
    `manage.py video_worker`. The pages warn when it's older than STALE_AFTER.
    It's the worker's, not a job's, so it has its own table."""
    STALE_AFTER = timedelta(seconds=30)

    beat_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    pid = models.IntegerField(null=True, blank=True)
    hostname = models.CharField(max_length=255, blank=True)
    activity = models.CharField(max_length=300, blank=True)
    # The ffmpeg version, and anything missing from it, checked at startup.
    ffmpeg = models.JSONField(default=dict, blank=True)
    last_cleanup_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "worker status"

    def __str__(self):
        return f"Video worker: {'running' if self.running else 'not running'}"

    @classmethod
    def get(cls):
        return cls.objects.filter(pk=1).first()

    @property
    def running(self):
        return self.beat_at is not None and timezone.now() - self.beat_at < self.STALE_AFTER
