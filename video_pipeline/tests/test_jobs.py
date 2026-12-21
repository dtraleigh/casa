"""Cancel and the cleanup check."""
import os
import uuid
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline import jobs, staging
from video_pipeline.models import VideoJob
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State


def age_folder(path, hours):
    """Make a folder look as if it last changed `hours` ago."""
    stamp = (timezone.now() - timedelta(hours=hours)).timestamp()
    os.utime(path, (stamp, stamp))


class CancelTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def cancel(self, job, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("video_pipeline:cancel", args=[job.id]), **extra)

    def test_cancel_from_every_state_that_allows_it_removes_staging(self):
        for state in (State.UPLOADING, State.EDITING, State.QUEUED):
            job = self.make_job(self.user, state=state)
            response = self.cancel(job)
            self.assertRedirects(response, reverse("video_pipeline:index"), fetch_redirect_response=False)
            job.refresh_from_db()
            self.assertEqual(job.state, State.CANCELED, state)
            self.assertFalse(staging.job_dir(job.id).exists(), state)

    def test_no_cancel_once_delivery_has_started(self):
        for state in (State.PUBLISHING, State.FAILED, State.PUBLISHED, State.CANCELED):
            job = self.make_job(self.user, state=state)
            response = self.cancel(job)
            self.assertRedirects(response, reverse("video_pipeline:index"), fetch_redirect_response=False)
            job.refresh_from_db()
            self.assertEqual(job.state, state)
            self.assertTrue(staging.job_dir(job.id).exists(), state)

    def test_json_for_the_upload_script(self):
        job = self.make_job(self.user)
        response = self.cancel(job, HTTP_ACCEPT="application/json")
        self.assertEqual(response.json(), {"canceled": str(job.id)})
        response = self.cancel(job, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 409)

    def test_files_are_deleted_only_after_the_state_change_commits(self):
        job = self.make_job(self.user)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            jobs.cancel(job.id)
        self.assertTrue(staging.job_dir(job.id).exists())
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_get_is_refused(self):
        job = self.make_job(self.user)
        self.assertEqual(self.client.get(reverse("video_pipeline:cancel", args=[job.id])).status_code, 405)

    def test_non_staff_cant_cancel(self):
        job = self.make_job(self.user)
        self.client.force_login(make_user("guest", staff=False))
        self.cancel(job)
        job.refresh_from_db()
        self.assertEqual(job.state, State.UPLOADING)


class StagingFolderTests(StagingMixin, TestCase):
    def test_deleting_twice_is_harmless(self):
        job = self.make_job(make_user())
        staging.delete_job_dir(job.id)
        staging.delete_job_dir(job.id)
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_job_folders_are_always_a_uuid_inside_staging(self):
        for bad in ("../Archive", "..", "a/b", ""):
            with self.assertRaises(ValueError):
                staging.job_dir(bad)

    def test_dir_size(self):
        job = self.make_job(make_user())
        staging.part_path(job).write_bytes(b"x" * 1000)
        (staging.job_dir(job.id) / "frames").mkdir()
        (staging.job_dir(job.id) / "frames" / "1000_thumb.jpg").write_bytes(b"y" * 24)
        self.assertEqual(staging.dir_size(job.id), 1024)
        self.assertEqual(staging.dir_size(uuid.uuid4()), 0)


class CleanupTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.now = timezone.now()

    def job(self, state, days_idle, **fields):
        job = self.make_job(self.user, state=state, **fields)
        VideoJob.objects.filter(pk=job.pk).update(last_activity_at=self.now - timedelta(days=days_idle))
        return job

    def cleanup(self):
        with self.captureOnCommitCallbacks(execute=True):
            return jobs.cleanup(now=self.now)

    def test_interrupted_upload_expires_after_seven_days(self):
        old = self.job(State.UPLOADING, days_idle=7.1, bytes_received=8)
        recent = self.job(State.UPLOADING, days_idle=6.9, bytes_received=8)
        counts = self.cleanup()
        self.assertEqual(counts["expired"], 1)
        old.refresh_from_db()
        recent.refresh_from_db()
        self.assertEqual(old.state, State.CANCELED)
        self.assertIn("7 days", old.error)
        self.assertFalse(staging.job_dir(old.id).exists())
        self.assertEqual(recent.state, State.UPLOADING)
        self.assertTrue(staging.job_dir(recent.id).exists())

    @override_settings(VIDEO_PIPELINE_STALE_UPLOAD_DAYS=2)
    def test_the_expiry_is_a_setting(self):
        job = self.job(State.UPLOADING, days_idle=3)
        self.cleanup()
        job.refresh_from_db()
        self.assertEqual(job.state, State.CANCELED)

    def test_finished_uploads_and_failed_publishes_never_expire(self):
        kept = [self.job(state, days_idle=365) for state in (State.EDITING, State.QUEUED, State.FAILED)]
        counts = self.cleanup()
        self.assertEqual(counts, {"expired": 0, "orphans": 0})
        for job in kept:
            job.refresh_from_db()
            self.assertNotEqual(job.state, State.CANCELED)
            self.assertTrue(staging.job_dir(job.id).exists())

    def test_folders_of_ended_or_unknown_jobs_are_deleted(self):
        canceled = self.job(State.CANCELED, days_idle=1)
        published = self.job(State.PUBLISHED, days_idle=1)
        unknown = self.staging / str(uuid.uuid4())
        unknown.mkdir()
        for folder in (staging.job_dir(canceled.id), staging.job_dir(published.id), unknown):
            age_folder(folder, hours=2)
        self.assertEqual(self.cleanup()["orphans"], 3)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_a_brand_new_folder_is_left_alone(self):
        young = self.staging / str(uuid.uuid4())
        young.mkdir()
        self.assertEqual(self.cleanup()["orphans"], 0)
        self.assertTrue(young.exists())

    def test_anything_not_named_by_a_job_id_is_left_alone(self):
        others = [self.staging / "notes", self.staging / str(uuid.uuid4()).upper()]
        for folder in others:
            folder.mkdir()
            age_folder(folder, hours=48)
        (self.staging / f"{uuid.uuid4()}.txt").write_text("x")
        self.cleanup()
        self.assertEqual(len(list(self.staging.iterdir())), 3)

    def test_missing_staging_root_is_not_an_error(self):
        with override_settings(VIDEO_PIPELINE_STAGING_DIR=str(self.staging / "missing")):
            self.assertEqual(self.cleanup(), {"expired": 0, "orphans": 0})
