"""The worker without ffmpeg: the fingerprint, the order of tasks, Cancel and
shutdown mid-task, recovery, the heartbeat, the cleanup schedule and the
process runner. test_ffmpeg.py makes real copies."""
import hashlib
import io
import os
import signal
import sys
import time
import unittest
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase
from django.utils import timezone

from video_pipeline import progress, staging, worker
from video_pipeline.models import VideoJob, WorkerStatus
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State
CAPS = {"version": "6.1.1", "fps_mode": True, "missing": []}


class WorkerTestCase(StagingMixin, TestCase):
    max_upload_bytes = 10 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.worker = worker.Worker()
        self.calls = []

    def uploaded(self, data=b"video bytes " * 100, **fields):
        """A job whose upload is finished and checked, as Finish leaves it."""
        fields.setdefault("state", State.EDITING)
        fields.setdefault("probe", samples.H264_EXPORT_NO_AUDIO)
        job = self.make_job(self.user, size=len(data), bytes_received=len(data), **fields)
        staging.part_path(job).unlink()
        staging.original_path(job).write_bytes(data)
        return job

    def fake_copy(self, key, error=None):
        """Stands in for make_plex or make_web: records the call, then finishes or fails."""
        def task(worker_self, job, tick):
            self.calls.append((key, job.original_filename))
            if error is not None:
                raise error
            worker_self.update(job.id, key, state=progress.DONE, progress=100)
        return task

    def fake_copies(self, plex_error=None, web_error=None):
        patches = [
            mock.patch.object(worker.Worker, "make_plex", self.fake_copy("plex", plex_error)),
            mock.patch.object(worker.Worker, "make_web", self.fake_copy("web", web_error)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def entry(self, job, key):
        job.refresh_from_db()
        return progress.entry(job, key)


class FingerprintTests(WorkerTestCase):
    def test_fingerprint(self):
        data = os.urandom(5000)
        job = self.uploaded(data)
        self.assertTrue(self.worker.run_one())
        job.refresh_from_db()
        self.assertEqual(job.sha256, hashlib.sha256(data).hexdigest())
        item = progress.entry(job, "hash")
        self.assertEqual((item["state"], item["progress"]), ("done", 100))
        self.assertIn("seconds", item)

    def test_a_missing_file_holds_back_both_copies(self):
        job = self.uploaded()
        staging.original_path(job).unlink()
        with self.assertLogs("video_pipeline.worker", "WARNING"):
            self.worker.run_one()
        item = self.entry(job, "hash")
        self.assertEqual(item["state"], "failed")
        self.assertIn("missing", item["error"])
        self.assertFalse(self.worker.run_one())
        self.assertEqual(job.sha256, "")

    def test_a_file_of_the_wrong_size(self):
        job = self.uploaded()
        staging.original_path(job).write_bytes(b"short")
        with self.assertLogs("video_pipeline.worker", "WARNING"):
            self.worker.run_one()
        self.assertIn("5 bytes, but the upload said 1,200", self.entry(job, "hash")["error"])


class OrderTests(WorkerTestCase):
    def test_oldest_job_first_then_fingerprint_plex_web(self):
        self.fake_copies()
        newer = self.uploaded(original_filename="newer.mov")
        older = self.uploaded(original_filename="older.mov")
        VideoJob.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=1))
        self.worker.drain()
        self.assertEqual(self.calls, [("plex", "older.mov"), ("web", "older.mov"),
                                      ("plex", "newer.mov"), ("web", "newer.mov")])
        for job in (older, newer):
            job.refresh_from_db()
            self.assertTrue(job.sha256)
            self.assertFalse(progress.busy(job))

    def test_only_jobs_waiting_for_details_or_publish(self):
        self.fake_copies()
        for state in (State.UPLOADING, State.PUBLISHING, State.PUBLISHED, State.FAILED, State.CANCELED):
            self.uploaded(state=state)
        self.assertFalse(self.worker.run_one())
        queued = self.uploaded(state=State.QUEUED)
        self.worker.drain()
        queued.refresh_from_db()
        self.assertTrue(queued.sha256)
        self.assertEqual(len(self.calls), 2)

    def test_a_failed_copy_doesnt_hold_up_the_other(self):
        self.fake_copies(plex_error=worker.TaskFailed("Unknown encoder 'libx264'"))
        job = self.uploaded()
        with self.assertLogs("video_pipeline.worker", "WARNING"):
            self.worker.drain()
        self.assertEqual(self.entry(job, "plex"), {"state": "failed", "progress": 0, "error": "Unknown encoder 'libx264'"})
        self.assertEqual(self.entry(job, "web")["state"], "done")

    def test_an_unexpected_error_fails_the_task(self):
        self.fake_copies(web_error=ValueError("surprise"))
        job = self.uploaded()
        with self.assertLogs("video_pipeline.worker", "ERROR"):
            self.worker.drain()
        self.assertEqual(self.entry(job, "web")["error"], "Unexpected error: surprise")

    def test_next_task(self):
        job = VideoJob(state=State.EDITING)
        self.assertEqual(worker.next_task(job), "hash")
        job.encodes = {"hash": {"state": "running"}}
        self.assertIsNone(worker.next_task(job))
        job.sha256 = "ab" * 32
        self.assertEqual(worker.next_task(job), "plex")
        job.encodes = {"plex": {"state": "failed"}}
        self.assertEqual(worker.next_task(job), "web")
        job.encodes = {"plex": {"state": "failed"}, "web": {"state": "done"}}
        self.assertIsNone(worker.next_task(job))


class InterruptionTests(WorkerTestCase):
    """Cancel, deletion and shutdown, noticed by the progress writes."""

    def interrupt_on_second_write(self, action):
        real_update = worker.Worker.update
        writes = []

        def update(worker_self, job_id, key, job_fields=None, **fields):
            writes.append(fields)
            if len(writes) == 2:
                action(worker_self, job_id)
            return real_update(worker_self, job_id, key, job_fields=job_fields, **fields)

        for patch in (mock.patch.object(worker.Worker, "update", update),
                      mock.patch.object(worker, "HASH_BLOCK", 100),
                      mock.patch.object(worker, "WRITE_SECONDS", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_cancel_mid_task_deletes_the_folder(self):
        self.interrupt_on_second_write(
            lambda w, job_id: VideoJob.objects.filter(pk=job_id).update(state=State.CANCELED))
        job = self.uploaded()
        self.assertTrue(self.worker.run_one())
        job.refresh_from_db()
        self.assertEqual(job.state, State.CANCELED)
        self.assertEqual(job.sha256, "")
        self.assertNotEqual(progress.entry(job, "hash")["state"], "failed")
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_a_deleted_job(self):
        self.interrupt_on_second_write(lambda w, job_id: VideoJob.objects.filter(pk=job_id).delete())
        job = self.uploaded()
        self.worker.run_one()
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_a_job_moved_on_some_other_way_keeps_its_files(self):
        self.interrupt_on_second_write(
            lambda w, job_id: VideoJob.objects.filter(pk=job_id).update(state=State.FAILED))
        job = self.uploaded()
        self.worker.run_one()
        self.assertEqual(self.entry(job, "hash")["state"], "pending")
        self.assertTrue(staging.original_path(job).exists())

    def test_shutdown_puts_the_task_back(self):
        self.interrupt_on_second_write(lambda w, job_id: w.request_stop())
        job = self.uploaded()
        with self.assertRaises(worker.Stop):
            self.worker.run_one()
        self.assertEqual(self.entry(job, "hash"), {"state": "pending", "progress": 0})
        self.assertEqual(job.sha256, "")
        self.assertTrue(staging.original_path(job).exists())

    def test_drain_and_loop_end_quietly_on_shutdown(self):
        self.interrupt_on_second_write(lambda w, job_id: w.request_stop())
        self.uploaded()
        self.worker.drain()
        self.worker.loop()  # already stopping: returns at once


class RecoveryTests(WorkerTestCase):
    def test_running_tasks_start_over(self):
        job = self.uploaded(sha256="ab" * 32, encodes={
            "hash": {"state": "done"}, "plex": {"state": "running", "progress": 60, "mode": "encode"},
            "web": {"state": "done", "progress": 100}})
        part = staging.copy_part_path(job.id, "plex")
        part.write_bytes(b"half a video")
        publishing = self.uploaded(state=State.PUBLISHING)
        canceled = self.uploaded(state=State.CANCELED, encodes={"plex": {"state": "running"}})

        with self.assertLogs("video_pipeline.worker", "INFO"):
            self.assertEqual(worker.recover(), (1, 1))
        self.assertEqual(self.entry(job, "plex"), {"state": "pending", "progress": 0})
        self.assertEqual(self.entry(job, "web")["state"], "done")
        self.assertFalse(part.exists())
        publishing.refresh_from_db()
        self.assertEqual(publishing.state, State.QUEUED)
        self.assertEqual(self.entry(canceled, "plex")["state"], "running")


class HeartbeatTests(WorkerTestCase):
    def start(self, caps=CAPS):
        with mock.patch.object(worker.encode, "capabilities", return_value=caps):
            self.worker.start()

    def test_start_and_shutdown(self):
        with self.assertLogs("video_pipeline.worker", "INFO"):
            self.start()
        status = WorkerStatus.get()
        self.assertTrue(status.running)
        self.assertEqual((status.pid, status.activity, status.ffmpeg), (os.getpid(), "idle", CAPS))
        with self.assertLogs("video_pipeline.worker", "INFO"):
            self.worker.shutdown()
        status = WorkerStatus.get()
        self.assertFalse(status.running)
        self.assertEqual(status.activity, "stopped")

    def test_warns_about_missing_filters(self):
        with self.assertLogs("video_pipeline.worker", "WARNING") as logs:
            self.start({**CAPS, "missing": ["zscale"]})
        self.assertIn("no zscale", logs.output[0])

    def test_stale_after_30_seconds(self):
        status = WorkerStatus(beat_at=timezone.now() - timedelta(seconds=31))
        self.assertFalse(status.running)
        status.beat_at = timezone.now() - timedelta(seconds=5)
        self.assertTrue(status.running)
        self.assertFalse(WorkerStatus().running)

    def test_beats_at_most_every_10_seconds(self):
        with self.assertLogs("video_pipeline.worker", "INFO"):
            self.start()
        old = timezone.now() - timedelta(minutes=5)
        WorkerStatus.objects.filter(pk=1).update(beat_at=old)
        self.worker.beat()
        self.assertEqual(WorkerStatus.get().beat_at, old)
        self.worker.beat(force=True)
        self.assertGreater(WorkerStatus.get().beat_at, old)

    def test_a_task_shows_as_the_activity(self):
        self.fake_copies()
        self.uploaded(original_filename="Beach.mov")
        seen = []
        real = worker.Worker.make_hash

        def make_hash(worker_self, job, tick):
            seen.append(WorkerStatus.get().activity)
            return real(worker_self, job, tick)

        with mock.patch.object(worker.Worker, "make_hash", make_hash):
            self.worker.run_one()
        self.assertEqual(seen, ["Fingerprint: Beach.mov"])

    def test_cleanup_runs_hourly(self):
        WorkerStatus.objects.create(pk=1)
        counts = {"expired": 1, "orphans": 0}
        with mock.patch.object(worker.jobs, "cleanup", return_value=counts) as cleanup, \
                mock.patch.object(worker.time, "monotonic") as clock, \
                self.assertLogs("video_pipeline.worker", "INFO"):
            for now in (1000, 1000 + 3599, 1000 + 3600):
                clock.return_value = now
                self.worker.maybe_cleanup()
        self.assertEqual(cleanup.call_count, 2)
        self.assertIsNotNone(WorkerStatus.get().last_cleanup_at)


class ProcessTests(WorkerTestCase):
    def run_python(self, code, tick=lambda: None, timeout=60):
        lines = []
        result = self.worker.run_process([sys.executable, "-c", code], lines.append, tick, timeout, "python")
        return result, lines

    def test_lines_and_errors(self):
        (code, errors), lines = self.run_python(
            "import sys; print('a'); print('b'); sys.stderr.write('oops\\n'); sys.exit(3)")
        self.assertEqual((code, errors, lines), (3, "oops", ["a", "b"]))

    def test_timeout(self):
        started = time.monotonic()
        with self.assertRaisesMessage(worker.TaskFailed, "python took longer than 1 s"):
            self.run_python("import time; time.sleep(30)", timeout=1)
        self.assertLess(time.monotonic() - started, 15)

    def test_stall(self):
        with mock.patch.object(worker, "STALL_SECONDS", 1), \
                self.assertRaisesMessage(worker.TaskFailed, "made no progress"):
            self.run_python("import time; print('started', flush=True); time.sleep(30)")

    def test_an_interruption_stops_the_process(self):
        def tick():
            raise worker.Abandon("canceled")
        started = time.monotonic()
        with self.assertRaises(worker.Abandon):
            self.run_python("import time; time.sleep(30)", tick=tick)
        self.assertLess(time.monotonic() - started, 15)

    def test_a_missing_program(self):
        with self.assertRaisesMessage(worker.TaskFailed, "Couldn't run ffmpeg"):
            self.worker.run_process(["no-such-program-video-pipeline"], print, lambda: None, 60, "ffmpeg")


class CommandTests(WorkerTestCase):
    def test_once(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        self.fake_copies()
        job = self.uploaded()
        out = io.StringIO()
        with mock.patch.object(worker.encode, "capabilities", return_value=CAPS), \
                self.assertLogs("video_pipeline.worker", "INFO"):
            call_command("video_worker", "--once", stdout=out)
        self.assertIn("Video worker started", out.getvalue())
        self.assertIn("Video worker stopped.", out.getvalue())
        job.refresh_from_db()
        self.assertFalse(progress.busy(job))
        self.assertFalse(WorkerStatus.get().running)
        self.assertIsNotNone(WorkerStatus.get().last_cleanup_at)


@unittest.skipUnless(connection.vendor == "postgresql", "advisory locks are Postgres only")
class LockTests(TestCase):
    def test_a_second_worker_is_refused(self):
        self.assertTrue(worker.acquire_lock())
        self.addCleanup(worker.release_lock)
        other = connections.create_connection("default")
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [worker.LOCK_KEY])
                self.assertFalse(cursor.fetchone()[0])
        finally:
            other.close()


class NoLockTests(TestCase):
    @unittest.skipIf(connection.vendor == "postgresql", "Postgres has the real lock")
    def test_other_databases_have_no_lock(self):
        self.assertTrue(worker.acquire_lock())
