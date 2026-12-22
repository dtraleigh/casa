"""Page 4 (review and Publish), the status page and its buttons, card
thumbnails, and page 1's Recent uploads."""
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline import leoandjen, publish
from video_pipeline.models import VideoJob, WorkerStatus
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State
DONE = {"state": "done", "progress": 100}
COPIES = {"hash": DONE, "plex": DONE, "web": {**DONE, "output": {"width": 1920, "height": 1080}}}


class PagesTestCase(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)
        WorkerStatus.objects.create(pk=1, beat_at=timezone.now())
        (self.root / "2026").mkdir()
        (self.root / "Plex").mkdir()
        thumbs = Path(tempfile.mkdtemp(prefix="vp-thumbs-"))
        self.addCleanup(shutil.rmtree, thumbs, True)
        override = override_settings(VIDEO_PIPELINE_THUMB_DIR=str(thumbs), LEOANDJEN_VIDEOS_API_TOKEN="t")
        override.enable()
        self.addCleanup(override.disable)
        patch = mock.patch.object(leoandjen, "options", return_value={
            "connected": True, "error": "", "albums": [{"id": 3, "name": "Christmas"}], "tags": [], "locations": []})
        patch.start()
        self.addCleanup(patch.stop)

    def ready(self, **fields):
        defaults = dict(state=State.EDITING, original_filename="IMG 1.MOV", probe=samples.H264_EXPORT_NO_AUDIO,
                        name="Beach day", date_shot=date(2026, 12, 19), album_ids=[3], new_album_names=["Ski trip"],
                        new_tag_names=["Snow"], poster_time=3.0, archive_dir="2026", plex_dir="Plex",
                        base_name="Beach Day", encodes=COPIES)
        defaults.update(fields)
        return self.make_job(self.user, **defaults)

    def url(self, name, job):
        return reverse(f"video_pipeline:{name}", args=[job.id])


class ReviewTests(PagesTestCase):
    def test_shows_everything(self):
        job = self.ready()
        response = self.client.get(self.url("review", job))
        self.assertContains(response, "Beach day")
        self.assertContains(response, "Christmas")
        self.assertContains(response, 'Ski trip <span class="badge text-bg-info">new</span>')
        self.assertContains(response, r"\\server\share\Archive\2026\Beach Day.MOV")
        self.assertContains(response, r"\\server\share\Archive\Plex\Beach Day_n.mp4")
        self.assertContains(response, "<code>Beach Day_web.mp4</code>")
        self.assertContains(response, "<code>Beach Day_web.jpg</code>")
        self.assertContains(response, f'{self.url("frame", job)}?t=3.000&amp;size=preview')
        self.assertNotContains(response, "LEOANDJEN_VIDEOS_API_TOKEN")

    def test_sends_you_back_for_whats_missing(self):
        for fields, page in (({"name": ""}, "details"), ({"poster_time": None}, "poster")):
            job = self.ready(**fields)
            response = self.client.get(self.url("review", job))
            self.assertRedirects(response, self.url(page, job), fetch_redirect_response=False)

    def test_publish(self):
        job = self.ready(encodes={"hash": DONE})  # publishing early is fine: it waits for the copies
        with self.assertLogs("video_pipeline", "INFO"):
            response = self.client.post(self.url("review", job))
        self.assertRedirects(response, self.url("status", job), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.state, State.QUEUED)
        self.assertEqual(job.continue_url, self.url("status", job))

    def test_publish_only_once(self):
        job = self.ready(state=State.QUEUED)
        self.assertRedirects(self.client.post(self.url("review", job)), self.url("status", job),
                             fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.state, State.QUEUED)

    @override_settings(LEOANDJEN_VIDEOS_API_TOKEN="")
    def test_warns_when_leoandjen_isnt_set_up(self):
        self.assertContains(self.client.get(self.url("review", self.ready())), "LEOANDJEN_VIDEOS_API_TOKEN")

    def test_poster_goes_on_to_review(self):
        job = self.ready(poster_time=None)
        response = self.client.post(self.url("poster", job), {"poster_time": "4"})
        self.assertRedirects(response, self.url("review", job), fetch_redirect_response=False)


class StatusTests(PagesTestCase):
    def test_waiting_for_the_copies(self):
        job = self.ready(state=State.QUEUED, encodes={"hash": DONE, "plex": {"state": "running", "progress": 40}})
        response = self.client.get(self.url("status", job))
        self.assertContains(response, "Plex copy 40% · web copy waiting")
        self.assertContains(response, 'data-watching="1"')
        data = self.client.get(self.url("status_json", job)).json()
        self.assertEqual([s["key"] for s in data["publish"]["steps"]],
                         ["encodes", "poster", "check", "archive", "plex", "leoandjen", "cleanup"])
        self.assertEqual(data["publish"]["steps"][0]["state"], "running")

    def test_failed_with_field_errors(self):
        job = self.ready(state=State.FAILED, error="Publishing to leoandjen.com: leoandjen rejected the details.",
                         field_errors={"album": ["Select a valid choice."]}, delivered={
                             "steps": {"leoandjen": {"state": "failed", "detail": "rejected"}},
                             "archive": {"state": "done", "display": r"\\server\share\Archive\2026\IMG 1.MOV"},
                             "plex": {"state": "done", "display": r"\\server\share\Archive\Plex\Beach Day_n.mp4"}})
        response = self.client.get(self.url("status", job))
        self.assertContains(response, "Select a valid choice.")
        self.assertContains(response, "Edit details and retry")
        self.assertContains(response, self.url("retry", job))
        self.assertContains(response, "The archived original is kept at \\\\server\\share\\Archive\\2026\\IMG 1.MOV.")
        self.assertContains(response, 'data-watching="0"')

    def test_published(self):
        job = self.ready(state=State.PUBLISHED, published_at=timezone.now(), leoandjen_url="https://leoandjen.test/v/12/",
                         delivered={"archive": {"state": "done", "display": "A"}, "plex": {"state": "done", "display": "P"}})
        response = self.client.get(self.url("status", job))
        self.assertContains(response, 'href="https://leoandjen.test/v/12/"')
        self.assertContains(response, "<code>A</code>", html=True)
        self.assertNotContains(response, "Retry")

    def test_before_publish_it_sends_you_to_the_job(self):
        job = self.ready()
        self.assertRedirects(self.client.get(self.url("status", job)), self.url("review", job),
                             fetch_redirect_response=False)


class ButtonTests(PagesTestCase):
    def failed(self, **fields):
        return self.ready(state=State.FAILED, error="It broke.", delivered={
            "steps": {"archive": {"state": "done"}, "leoandjen": {"state": "failed"}},
            "archive": {"state": "done", "path": str(self.root / "2026" / "IMG 1.MOV"), "display": "A"},
            "plex": {"state": "done", "path": str(self.root / "Plex" / "Beach Day_n.mp4"), "display": "P"},
            "leoandjen": {"attempted": True}}, **fields)

    def test_retry(self):
        job = self.failed()
        with self.assertLogs("video_pipeline", "INFO"):
            response = self.client.post(self.url("retry", job))
        self.assertRedirects(response, self.url("status", job), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual((job.state, job.error), (State.QUEUED, ""))
        self.assertEqual(set(job.delivered["steps"]), {"archive"})

    def test_retry_only_failed_jobs(self):
        job = self.ready(state=State.QUEUED)
        response = self.client.post(self.url("retry", job), follow=True)
        self.assertContains(response, "nothing to retry")

    def test_edit_details_locks_the_folders(self):
        job = self.failed(field_errors={"album": ["Select a valid choice."]})
        with self.assertLogs("video_pipeline", "INFO"):
            response = self.client.post(self.url("edit", job))
        self.assertRedirects(response, self.url("details", job), fetch_redirect_response=False)
        page = self.client.get(self.url("details", job))
        self.assertContains(page, "leoandjen turned these details down")
        self.assertContains(page, "Can't change now: the file is already there.", count=2)
        self.assertNotContains(page, ">Change</button>")
        self.assertContains(page, 'id="id_base_name" maxlength="200" required readonly')
        self.client.post(self.url("details", job), {
            "name": "Beach", "date_shot": "2026-12-19", "albums": ["id:3"], "archive_dir": "Plex",
            "plex_dir": "2026", "base_name": "Changed"})
        job.refresh_from_db()
        self.assertEqual((job.name, job.archive_dir, job.plex_dir, job.base_name), ("Beach", "2026", "Plex", "Beach Day"))

    def test_discard(self):
        job = self.failed()
        (self.root / "Plex" / "Beach Day_n.mp4").write_bytes(b"plex")
        (self.root / "2026" / "IMG 1.MOV").write_bytes(b"original")
        with mock.patch.object(leoandjen, "find", return_value=None), self.assertLogs("video_pipeline", "INFO"), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url("discard", job), follow=True)
        self.assertContains(response, "The archived original is kept: A")
        job.refresh_from_db()
        self.assertEqual(job.state, State.CANCELED)
        self.assertFalse((self.root / "Plex" / "Beach Day_n.mp4").exists())
        self.assertTrue((self.root / "2026" / "IMG 1.MOV").exists())

    def test_discard_when_leoandjen_cant_be_asked(self):
        job = self.failed()
        with mock.patch.object(leoandjen, "find", side_effect=leoandjen.LeoandjenError("down")):
            response = self.client.post(self.url("discard", job), follow=True)
        self.assertContains(response, "Nothing was discarded")
        job.refresh_from_db()
        self.assertEqual(job.state, State.FAILED)

    def test_staff_only(self):
        job = self.failed()
        self.client.force_login(make_user("guest", staff=False))
        for name in ("retry", "edit", "discard"):
            self.assertEqual(self.client.post(self.url(name, job)).status_code, 302, name)
        job.refresh_from_db()
        self.assertEqual(job.state, State.FAILED)
        self.assertEqual(self.client.get(self.url("status", job)).status_code, 302)
        self.assertEqual(self.client.get(self.url("thumb", job)).status_code, 403)


class RecentTests(PagesTestCase):
    def published(self, n, minutes_ago, thumb=True):
        job = self.make_job(self.user, state=State.PUBLISHED, with_files=False, original_filename=f"clip{n}.mov",
                            name=f"Video {n}", date_shot=date(2020, 1, n + 1),
                            published_at=timezone.now() - timedelta(minutes=minutes_ago))
        if thumb:
            publish.thumb_path(job.id).parent.mkdir(parents=True, exist_ok=True)
            publish.thumb_path(job.id).write_bytes(b"\xff\xd8 thumb")
        return job

    def test_the_six_latest(self):
        jobs = [self.published(n, minutes_ago=n) for n in range(8)]
        response = self.client.get(reverse("video_pipeline:index"))
        self.assertEqual(list(response.context["recent"]), jobs[:6])
        self.assertContains(response, "Recent uploads")
        self.assertContains(response, "Taken Jan. 1, 2020")  # the date taken, not the upload date
        self.assertContains(response, self.url("status", jobs[0]))
        self.assertContains(response, self.url("thumb", jobs[0]))
        self.assertNotContains(response, "Video 7")

    def test_thumbnails(self):
        job = self.published(1, 5)
        response = self.client.get(self.url("thumb", job))
        self.assertEqual((response.status_code, response["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(b"".join(response.streaming_content), b"\xff\xd8 thumb")
        missing = self.published(2, 6, thumb=False)
        self.assertEqual(self.client.get(self.url("thumb", missing)).status_code, 404)
        self.assertContains(self.client.get(reverse("video_pipeline:index")), "bi-film")

    def test_unfinished_rows_after_publish(self):
        queued = self.ready(state=State.QUEUED, original_filename="q.mov")
        failed = self.ready(state=State.FAILED, original_filename="f.mov", error="Checking destinations: no room")
        response = self.client.get(reverse("video_pipeline:index"))
        self.assertContains(response, f'href="{self.url("status", queued)}">Status</a>')
        self.assertContains(response, self.url("discard", failed))
        self.assertContains(response, "Checking destinations: no room")
        self.assertNotContains(response, self.url("cancel", failed))
