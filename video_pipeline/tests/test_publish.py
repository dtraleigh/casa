"""The publish steps, run by the worker, with leoandjen and ffmpeg faked."""
import hashlib
import shutil
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from video_pipeline import jobs, leoandjen, progress, publish, staging, worker
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State
ORIGINAL = b"the original video " * 200
PLEX = b"plex copy " * 300
WEB = b"web copy " * 100
DONE = {"state": "done", "progress": 100}
PUBLISHED = {"id": 12, "url": "https://leoandjen.test/videos/recent/video/12/"}


def fake_ffmpeg(cmd, **kwargs):
    """Stands in for the poster and thumbnail ffmpeg runs: writes the output file."""
    Path(cmd[-1]).write_bytes(b"\xff\xd8 jpeg")
    return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")


class PublishTestCase(StagingMixin, TestCase):
    max_upload_bytes = 10 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.user = make_user()
        thumbs = Path(tempfile.mkdtemp(prefix="vp-thumbs-"))
        self.addCleanup(shutil.rmtree, thumbs, True)
        for override in (override_settings(VIDEO_PIPELINE_THUMB_DIR=str(thumbs), LEOANDJEN_VIDEOS_API_TOKEN="t"),):
            override.enable()
            self.addCleanup(override.disable)
        (self.root / "2026" / "Christmas").mkdir(parents=True)
        (self.root / "Plex").mkdir()
        self.leo = mock.MagicMock()
        self.leo.find.return_value = None
        self.leo.create.return_value = PUBLISHED
        for patch in (mock.patch.object(publish.leoandjen, "check", self.leo.check),
                      mock.patch.object(publish.leoandjen, "find", self.leo.find),
                      mock.patch.object(publish.leoandjen, "create", self.leo.create),
                      mock.patch.object(publish.subprocess, "run", side_effect=fake_ffmpeg)):
            patch.start()
            self.addCleanup(patch.stop)
        self.worker = worker.Worker()

    def queued(self, **fields):
        """A job whose details, poster and copies are ready, just published."""
        defaults = dict(
            state=State.QUEUED, original_filename="clip.mov", size=len(ORIGINAL), bytes_received=len(ORIGINAL),
            probe=samples.H264_EXPORT_NO_AUDIO, sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            name="Beach day", date_shot=date(2026, 12, 19), new_album_names=["Christmas"], poster_time=3.0,
            archive_dir="2026/Christmas", plex_dir="Plex", base_name="Beach Day",
            encodes={"hash": DONE, "plex": {**DONE, "output": {"size": len(PLEX)}},
                     "web": {**DONE, "output": {"width": 1920, "height": 1080, "size": len(WEB)}}},
        )
        defaults.update(fields)
        job = self.make_job(self.user, **defaults)
        staging.part_path(job).unlink()
        staging.original_path(job).write_bytes(ORIGINAL)
        staging.copy_path(job.id, "plex").write_bytes(PLEX)
        staging.copy_path(job.id, "web").write_bytes(WEB)
        return job

    def publish(self, job):
        with self.assertLogs("video_pipeline", "INFO") as logs:
            self.worker.drain()
        job.refresh_from_db()
        return logs

    def steps(self, job):
        return {row["key"]: row["state"] for row in publish.step_rows(job)}


class HappyPathTests(PublishTestCase):
    def test_publish(self):
        job = self.queued()
        self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED, job.error)
        archived = self.root / "2026" / "Christmas" / "Beach Day.mov"
        plex = self.root / "Plex" / "Beach Day_n.mp4"
        self.assertEqual(archived.read_bytes(), ORIGINAL)
        self.assertEqual(plex.read_bytes(), PLEX)
        self.assertFalse(staging.job_dir(job.id).exists())
        self.assertTrue(publish.thumb_path(job.id).exists())
        self.assertEqual((job.leoandjen_video_id, job.leoandjen_url), (12, PUBLISHED["url"]))
        self.assertLess(timezone.now() - job.published_at, timedelta(minutes=1))
        self.assertEqual(set(self.steps(job).values()), {"done"})
        self.assertEqual(job.delivered_paths, {"archive": r"\\server\share\Archive\2026\Christmas\Beach Day.mov",
                                               "plex": r"\\server\share\Archive\Plex\Beach Day_n.mp4"})
        call = self.leo.create.call_args
        self.assertEqual(call.args[1:], (staging.copy_path(job.id, "web"), publish.poster_path(job.id)))

    def test_the_poster_is_made_at_the_web_copys_size(self):
        job = self.queued(poster_time=7.4)
        self.publish(job)
        cmd = publish.subprocess.run.call_args_list[0].args[0]
        self.assertIn("scale=1920:1080,setsar=1,format=yuvj420p", cmd)
        self.assertEqual(cmd[cmd.index("-ss") + 1], "7.383")  # half a frame early: the nearest frame
        self.assertEqual(job.delivered["poster"], {"time": 7.4, "width": 1920, "height": 1080})

    def test_names_that_are_taken_get_a_number(self):
        (self.root / "2026" / "Christmas" / "BEACH DAY.MOV").write_bytes(b"a different video")
        (self.root / "Plex" / "beach day_n.mp4").write_bytes(b"another plex copy")
        job = self.queued()
        self.publish(job)
        self.assertEqual((self.root / "2026" / "Christmas" / "Beach Day (2).mov").read_bytes(), ORIGINAL)
        self.assertEqual((self.root / "Plex" / "Beach Day_n (2).mp4").read_bytes(), PLEX)
        self.assertEqual((self.root / "2026" / "Christmas" / "BEACH DAY.MOV").read_bytes(), b"a different video")

    def test_same_name_and_size_but_different_bytes_isnt_already_archived(self):
        impostor = bytearray(ORIGINAL)
        impostor[0] ^= 1
        (self.root / "2026" / "Christmas" / "Beach Day.mov").write_bytes(bytes(impostor))
        job = self.queued()
        self.publish(job)
        self.assertFalse(job.delivered["archive"]["already"])
        self.assertEqual((self.root / "2026" / "Christmas" / "Beach Day (2).mov").read_bytes(), ORIGINAL)

    def test_an_original_thats_already_archived(self):
        (self.root / "2026" / "Christmas" / "Beach Day.mov").write_bytes(ORIGINAL)
        job = self.queued()
        self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED)
        self.assertTrue(job.delivered["archive"]["already"])
        self.assertEqual(sorted(p.name for p in (self.root / "2026" / "Christmas").iterdir()), ["Beach Day.mov"])
        self.assertIn("Already archived", publish.step_rows(job)[3]["detail"])


class OrderTests(PublishTestCase):
    def test_a_ready_publish_goes_before_other_work(self):
        waiting = self.make_job(self.user, state=State.EDITING, probe=samples.H264_EXPORT_NO_AUDIO, size=5)
        VideoJob.objects.filter(pk=waiting.pk).update(created_at=timezone.now() - timedelta(days=1))
        job = self.queued()
        claimed = self.worker.claim()
        self.assertEqual((claimed[0].id, claimed[1]), (job.id, worker.PUBLISH))
        self.assertEqual(VideoJob.objects.get(pk=job.pk).state, State.PUBLISHING)

    def test_a_queued_job_waits_for_its_copies(self):
        job = self.queued(encodes={"hash": DONE, "plex": {"state": "running"}, "web": {"state": "running"}})
        self.assertIsNone(self.worker.claim())  # both copies are running: nothing else to do
        job.refresh_from_db()
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(publish.display_steps(job)[0]["state"], "running")
        self.assertIn("Plex copy 0%", publish.display_steps(job)[0]["detail"])


class FailureTests(PublishTestCase):
    def test_rejected_details_then_retry_skips_the_finished_steps(self):
        self.leo.create.side_effect = leoandjen.Rejected({"album": ["Select a valid choice."]})
        job = self.queued()
        self.publish(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("leoandjen rejected the details", job.error)
        self.assertEqual(job.field_errors, {"album": ["Select a valid choice."]})
        self.assertEqual(self.steps(job)["leoandjen"], "failed")
        self.assertEqual(self.steps(job)["archive"], "done")
        self.assertTrue(staging.job_dir(job.id).exists())

        self.leo.create.side_effect = None
        jobs.retry_publish(job.id)
        self.leo.find.return_value = None
        self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED)
        # Moved once, not again: no " (2)".
        self.assertEqual(sorted(p.name for p in (self.root / "2026" / "Christmas").iterdir()), ["Beach Day.mov"])
        self.assertEqual(sorted(p.name for p in (self.root / "Plex").iterdir()), ["Beach Day_n.mp4"])

    def test_a_lost_answer_is_found_on_retry(self):
        self.leo.create.side_effect = leoandjen.LeoandjenError("leoandjen didn't answer in time.")
        job = self.queued()
        self.publish(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("Retry when leoandjen is reachable", job.error)
        self.assertEqual(job.field_errors, {})

        self.leo.find.return_value = PUBLISHED  # it got there after all
        jobs.retry_publish(job.id)
        self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED)
        self.assertEqual(self.leo.create.call_count, 1)
        self.assertIn("already on leoandjen", publish.step_rows(job)[5]["detail"])

    def test_destinations_are_checked_before_anything_moves(self):
        cases = [
            (dict(VIDEO_PIPELINE_REQUIRE_MOUNT="/definitely/not/a/mount"), {}, "isn't mounted"),
            ({}, {"archive_dir": "2025/Gone"}, "doesn't exist any more"),
        ]
        for settings, fields, message in cases:
            with override_settings(**settings):
                job = self.queued(**fields)
                self.publish(job)
            self.assertEqual(job.state, State.FAILED, message)
            self.assertIn(message, job.error)
            self.assertEqual(self.steps(job)["check"], "failed")
            self.assertTrue(staging.original_path(job).exists())
            self.assertEqual(list((self.root / "Plex").iterdir()), [])

    def test_leoandjen_not_answering_stops_it_before_the_archive(self):
        self.leo.check.side_effect = leoandjen.LeoandjenError("Couldn't reach leoandjen: refused")
        job = self.queued()
        self.publish(job)
        self.assertIn("Checking destinations: Couldn't reach leoandjen", job.error)
        self.assertEqual(list((self.root / "2026" / "Christmas").iterdir()), [])

    def test_not_enough_room(self):
        job = self.queued()
        with mock.patch.object(publish.shutil, "disk_usage", return_value=mock.Mock(free=10 * 1024 ** 2)):
            self.publish(job)
        self.assertIn("Not enough room", job.error)

    def test_an_unexpected_error(self):
        job = self.queued()
        with mock.patch.object(publish.Publisher, "step_plex", side_effect=ValueError("surprise")):
            self.publish(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertEqual(job.error, "Moving the Plex copy into place: Unexpected error: surprise")
        self.assertEqual(self.steps(job)["plex"], "failed")


class RecoveryTests(PublishTestCase):
    def test_a_move_that_finished_before_the_worker_died(self):
        job = self.queued()
        target = self.root / "2026" / "Christmas" / "Beach Day.mov"
        shutil.move(staging.original_path(job), target)
        VideoJob.objects.filter(pk=job.pk).update(delivered={
            "steps": {"encodes": {"state": "done"}, "poster": {"state": "done"}},
            "archive": {"state": "moving", "path": str(target)}})
        publish.poster_path(job.id).write_bytes(b"\xff\xd8")
        self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED, job.error)
        self.assertEqual(target.read_bytes(), ORIGINAL)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["Beach Day.mov"])

    def test_shutdown_mid_publish_puts_it_back_in_the_queue(self):
        job = self.queued()

        def stop_now(publisher):
            publisher.worker.request_stop()
            publisher.tick()

        with mock.patch.object(publish.Publisher, "step_plex", stop_now), self.assertLogs("video_pipeline", "INFO"):
            with self.assertRaises(worker.Stop):
                self.worker.run_one()
        job.refresh_from_db()
        self.assertEqual(job.state, State.QUEUED)
        self.assertNotIn("plex", job.delivered["steps"])
        self.assertEqual(self.steps(job)["archive"], "done")

    def test_staging_on_another_disk_copies_and_checks(self):
        job = self.queued()
        with mock.patch.object(publish, "same_disk", return_value=False):
            self.publish(job)
        self.assertEqual(job.state, State.PUBLISHED, job.error)
        archived = self.root / "2026" / "Christmas" / "Beach Day.mov"
        self.assertEqual(archived.read_bytes(), ORIGINAL)
        self.assertEqual([p.name for p in archived.parent.iterdir()], ["Beach Day.mov"])  # no .partial left

    def test_a_copy_that_doesnt_match_is_thrown_away(self):
        job = self.queued(sha256="0" * 64)
        with mock.patch.object(publish, "same_disk", return_value=False):
            self.publish(job)
        self.assertEqual(job.state, State.FAILED)
        self.assertIn("didn't match the original", job.error)
        self.assertEqual(list((self.root / "2026" / "Christmas").iterdir()), [])
        self.assertTrue(staging.original_path(job).exists())


class StateChangeTests(PublishTestCase):
    def test_publish_requires_details_and_a_poster(self):
        job = self.queued(state=State.EDITING, poster_time=None)
        with self.assertRaisesMessage(jobs.StateError, "No poster frame is picked."):
            jobs.publish(job.id)
        VideoJob.objects.filter(pk=job.pk).update(poster_time=1.0, plex_dir="Gone")
        with self.assertRaisesMessage(jobs.StateError, "can't be found"):
            jobs.publish(job.id)

    def test_a_new_poster_time_means_a_new_poster(self):
        job = self.queued(state=State.EDITING, poster_time=5.0, delivered={
            "steps": {"poster": {"state": "done"}, "archive": {"state": "done"}, "leoandjen": {"state": "failed"}},
            "poster": {"time": 3.0}})
        jobs.publish(job.id)
        job.refresh_from_db()
        self.assertEqual(set(job.delivered["steps"]), {"archive"})
        self.assertEqual(job.state, State.QUEUED)

    def test_discard_keeps_the_archived_original(self):
        job = self.queued()
        self.leo.create.side_effect = leoandjen.LeoandjenError("down")
        self.publish(job)
        self.leo.find.return_value = None
        with self.captureOnCommitCallbacks(execute=True):
            job, outcome = jobs.discard(job.id)
        self.assertEqual((outcome, job.state), ("discarded", State.CANCELED))
        self.assertTrue((self.root / "2026" / "Christmas" / "Beach Day.mov").exists())
        self.assertFalse((self.root / "Plex" / "Beach Day_n.mp4").exists())
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_discard_finds_a_video_that_got_there(self):
        job = self.queued()
        self.leo.create.side_effect = leoandjen.LeoandjenError("down")
        self.publish(job)
        self.leo.find.return_value = PUBLISHED
        with self.captureOnCommitCallbacks(execute=True):
            job, outcome = jobs.discard(job.id)
        self.assertEqual((outcome, job.state, job.leoandjen_url), ("published", State.PUBLISHED, PUBLISHED["url"]))
        self.assertTrue((self.root / "Plex" / "Beach Day_n.mp4").exists())

    def test_discard_without_leoandjen_does_nothing(self):
        job = self.queued()
        self.leo.create.side_effect = leoandjen.LeoandjenError("down")
        self.publish(job)
        self.leo.find.side_effect = leoandjen.LeoandjenError("still down")
        with self.assertRaises(leoandjen.LeoandjenError):
            jobs.discard(job.id)
        job.refresh_from_db()
        self.assertEqual(job.state, State.FAILED)
        self.assertTrue((self.root / "Plex" / "Beach Day_n.mp4").exists())

    def test_discard_before_leoandjen_was_tried_doesnt_ask(self):
        job = self.queued()
        self.leo.check.side_effect = leoandjen.LeoandjenError("down")
        self.publish(job)
        self.leo.find.side_effect = AssertionError("asked leoandjen")
        with self.captureOnCommitCallbacks(execute=True):
            job, outcome = jobs.discard(job.id)
        self.assertEqual(outcome, "discarded")
