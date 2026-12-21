"""Shared set-up: a throwaway staging folder for each test, and staff users."""
import shutil
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import override_settings

from video_pipeline import staging
from video_pipeline.models import VideoJob


def make_user(username="leo", staff=True):
    return get_user_model().objects.create_user(username, password="unused", is_staff=staff)


class StagingMixin:
    """Points VIDEO_PIPELINE_STAGING_DIR at an empty temporary folder, with
    tiny chunks and a small size limit so uploads fit in a test."""
    chunk_bytes = 8
    max_upload_bytes = 1000

    def setUp(self):
        super().setUp()
        tmp = Path(tempfile.mkdtemp(prefix="vp-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.staging = tmp / "staging"
        self.staging.mkdir()
        override = override_settings(
            VIDEO_PIPELINE_STAGING_DIR=str(self.staging),
            VIDEO_PIPELINE_CHUNK_BYTES=self.chunk_bytes,
            VIDEO_PIPELINE_MAX_UPLOAD_BYTES=self.max_upload_bytes,
        )
        override.enable()
        self.addCleanup(override.disable)

    def make_job(self, user, with_files=True, **fields):
        fields.setdefault("original_filename", "clip.mov")
        fields.setdefault("size", 20)
        job = VideoJob.objects.create(created_by=user, **fields)
        if with_files:
            staging.create_job_dir(job)
        return job
