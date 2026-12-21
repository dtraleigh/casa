"""Page 1, the details page, the nav link, and where each job stands."""
from datetime import timedelta

from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline.models import VideoJob, WorkerStatus
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State
INDEX_URL = reverse("video_pipeline:index")


class IndexTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def test_upload_box(self):
        response = self.client.get(INDEX_URL)
        self.assertContains(response, 'id="vp-upload"')
        self.assertContains(response, reverse("video_pipeline:upload_start"))
        self.assertContains(response, "mp4 avi mov mkv wmv mpg m4v ts mts m2ts 3gp webm")
        self.assertContains(response, "video_pipeline/videos.js")
        self.assertNotContains(response, "Uploads are off")
        self.assertNotContains(response, "Unfinished")

    def test_unfinished_lists_every_job_that_isnt_over(self):
        shown = [
            self.make_job(self.user, original_filename="uploading.mov", bytes_received=8),
            self.make_job(self.user, original_filename="editing.mov", state=State.EDITING),
            self.make_job(self.user, original_filename="failed.mov", state=State.FAILED),
            self.make_job(make_user("jen"), original_filename="jens.mov", state=State.EDITING),
        ]
        hidden = [
            self.make_job(self.user, original_filename="published.mov", state=State.PUBLISHED, with_files=False),
            self.make_job(self.user, original_filename="canceled.mov", state=State.CANCELED, with_files=False),
        ]
        # Newest first. Distinct times, since a fast clock can give two jobs the same one.
        for minutes, job in enumerate(shown + hidden):
            VideoJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(minutes=10 - minutes))
        response = self.client.get(INDEX_URL)
        self.assertEqual(list(response.context["unfinished"]), list(reversed(shown)))
        for job in hidden:
            self.assertNotContains(response, job.original_filename)

    def test_buttons_follow_the_state(self):
        uploading = self.make_job(self.user, original_filename="a.mov", bytes_received=8)
        uploaded = self.make_job(self.user, original_filename="b.mov", bytes_received=20)
        editing = self.make_job(self.user, original_filename="c.mov", state=State.EDITING)
        failed = self.make_job(self.user, original_filename="d.mov", state=State.FAILED)
        response = self.client.get(INDEX_URL)
        self.assertContains(response, f'data-vp-resume="{reverse("video_pipeline:chunk", args=[uploading.id])}"')
        self.assertContains(response, 'data-filename="a.mov" data-size="20"')
        self.assertContains(response, f'data-vp-finish="{reverse("video_pipeline:finish", args=[uploaded.id])}"')
        self.assertContains(response, f'href="{reverse("video_pipeline:details", args=[editing.id])}"')
        for job in (uploading, uploaded, editing):
            self.assertContains(response, reverse("video_pipeline:cancel", args=[job.id]))
        # A failed publish gets Retry and Discard (step 6), never Cancel.
        self.assertNotContains(response, reverse("video_pipeline:cancel", args=[failed.id]))

    def test_shows_disk_held(self):
        job = self.make_job(self.user, bytes_received=8)
        (self.staging / str(job.id) / "original.part").write_bytes(b"x" * 2048)
        self.assertContains(self.client.get(INDEX_URL), "holds 2.0\xa0KB in staging")

    def test_warns_when_staging_is_missing(self):
        with override_settings(VIDEO_PIPELINE_STAGING_DIR=str(self.staging / "missing")):
            response = self.client.get(INDEX_URL)
        self.assertContains(response, "Uploads are off")
        self.assertContains(response, 'id="vp-file" class="visually-hidden" accept="video/*,.mp4,.avi,.mov,.mkv,.wmv,.mpg,.m4v,.ts,.mts,.m2ts,.3gp,.webm" disabled')

    def test_staff_only(self):
        self.client.logout()
        self.assertEqual(self.client.get(INDEX_URL).status_code, 302)
        self.client.force_login(make_user("guest", staff=False))
        self.assertEqual(self.client.get(INDEX_URL).status_code, 302)


class DetailsTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def url(self, job):
        return reverse("video_pipeline:details", args=[job.id])

    def test_shows_the_facts(self):
        job = self.make_job(self.user, state=State.EDITING, probe=samples.IPHONE_HDR_PORTRAIT,
                            original_filename="IMG_1234.MOV", size=35651584)
        response = self.client.get(self.url(job))
        self.assertContains(response, "1080 × 1920 (portrait)")
        self.assertContains(response, "0:12")
        self.assertContains(response, "29.95 fps")
        self.assertContains(response, "HDR · HLG")
        self.assertContains(response, "hevc Main 10, 10-bit")
        self.assertContains(response, "aac, stereo")
        self.assertContains(response, "IMG_1234.MOV, 34.0\xa0MB")
        self.assertContains(response, reverse("video_pipeline:cancel", args=[job.id]))

    def test_no_audio(self):
        job = self.make_job(self.user, state=State.EDITING, probe=samples.H264_EXPORT_NO_AUDIO)
        response = self.client.get(self.url(job))
        self.assertContains(response, "1920 × 1080")
        self.assertNotContains(response, "(portrait)")
        self.assertContains(response, "29.97 fps")
        self.assertRegex(response.content.decode(), r"Audio</dt>\s*<dd[^>]*>\s*none")

    def test_other_states_go_back_to_page_one(self):
        for state in (State.UPLOADING, State.CANCELED):
            job = self.make_job(self.user, state=state)
            response = self.client.get(self.url(job))
            self.assertRedirects(response, INDEX_URL, fetch_redirect_response=False)

    def test_unknown_job(self):
        response = self.client.get(reverse("video_pipeline:details", args=["00000000-0000-0000-0000-000000000000"]))
        self.assertEqual(response.status_code, 404)


class NavTests(TestCase):
    def render_nav(self, user):
        request = RequestFactory().get("/")
        request.user = user
        return render_to_string("includes/navigation.html", {"user": user, "request": request})

    def test_videos_link_for_staff_only(self):
        self.assertIn(f'href="{INDEX_URL}"', self.render_nav(make_user()))
        self.assertNotIn(f'href="{INDEX_URL}"', self.render_nav(make_user("guest", staff=False)))


class StageTests(TestCase):
    def job(self, **fields):
        fields.setdefault("size", 200)
        fields.setdefault("original_filename", "clip.mov")
        fields.setdefault("last_activity_at", timezone.now())
        return VideoJob(**fields)

    def test_uploading(self):
        self.assertEqual(self.job(bytes_received=80).stage, "uploading 40%")
        paused = self.job(bytes_received=80, last_activity_at=timezone.now() - timedelta(minutes=6))
        self.assertEqual(paused.stage, "upload paused at 40%")
        self.assertEqual(self.job(bytes_received=199).stage, "uploading 99%")
        self.assertEqual(self.job(bytes_received=200).stage, "uploaded, not yet checked")

    def test_editing(self):
        editing = State.EDITING
        self.assertEqual(self.job(state=editing).stage, "needs details")
        self.assertEqual(self.job(state=editing, name="Beach").stage, "needs a poster")
        self.assertEqual(self.job(state=editing, name="Beach", poster_time=3.0).stage, "ready to publish")

    def test_later_states(self):
        self.assertEqual(self.job(state=State.QUEUED).stage, "publishing")
        self.assertEqual(self.job(state=State.PUBLISHING).stage, "publishing")
        self.assertEqual(self.job(state=State.FAILED).stage, "failed")

    def test_display_name_and_extension(self):
        job = self.job()
        self.assertEqual(job.display_name, "clip.mov")
        job.name = "Beach day"
        self.assertEqual(job.display_name, "Beach day")
        self.assertEqual(self.job(original_filename="A.B.MOV").extension, ".mov")


DONE = {"state": "done", "progress": 100}


class WorkerWarningTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def warning_shown(self, response):
        html = response.content.decode()
        self.assertIn('id="vp-worker-warning"', html)
        return 'id="vp-worker-warning" hidden' not in html

    def test_never_started(self):
        response = self.client.get(INDEX_URL)
        self.assertTrue(self.warning_shown(response))
        self.assertContains(response, "sudo systemctl restart casa-video-worker")

    def test_running(self):
        WorkerStatus.objects.create(pk=1, beat_at=timezone.now())
        self.assertFalse(self.warning_shown(self.client.get(INDEX_URL)))

    def test_stopped_a_while_ago(self):
        WorkerStatus.objects.create(pk=1, beat_at=timezone.now() - timedelta(minutes=5))
        response = self.client.get(INDEX_URL)
        self.assertTrue(self.warning_shown(response))
        self.assertContains(response, "It was last seen 5\xa0minutes ago.")

    def test_stopped_seconds_ago(self):
        WorkerStatus.objects.create(pk=1, beat_at=timezone.now() - timedelta(seconds=40))
        self.assertContains(self.client.get(INDEX_URL), "It was last seen 40 seconds ago.")

    def test_on_the_details_page_too(self):
        job = self.make_job(self.user, state=State.EDITING, probe=samples.H264_EXPORT_NO_AUDIO)
        self.assertTrue(self.warning_shown(self.client.get(reverse("video_pipeline:details", args=[job.id]))))


class CopiesTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)
        WorkerStatus.objects.create(pk=1, beat_at=timezone.now(), activity="Plex copy: clip.mov")

    def editing(self, encodes=None, **fields):
        return self.make_job(self.user, state=State.EDITING, probe=samples.H264_EXPORT_NO_AUDIO,
                             encodes=encodes or {}, **fields)

    def test_page_one_says_where_the_copies_are(self):
        self.editing({"hash": DONE, "plex": {"state": "running", "progress": 43}}, original_filename="a.mov")
        self.editing({"hash": DONE, "plex": {"state": "failed", "error": "boom"}, "web": DONE},
                     original_filename="b.mov")
        uploading = self.make_job(self.user, original_filename="c.mov", bytes_received=8)
        response = self.client.get(INDEX_URL)
        self.assertContains(response, "Plex copy 43% · web copy waiting")
        self.assertContains(response, "Plex copy failed")
        self.assertContains(response, "Retry", count=1)
        self.assertNotContains(response, reverse("video_pipeline:retry_encode", args=[uploading.id]))

    def test_details_page_panel(self):
        job = self.editing({"hash": DONE, "plex": {"state": "running", "progress": 43, "mode": "remux"}})
        response = self.client.get(reverse("video_pipeline:details", args=[job.id]))
        self.assertContains(response, f'data-status-url="{reverse("video_pipeline:status_json", args=[job.id])}" data-busy="1"')
        self.assertContains(response, "Remuxing · 43%")
        self.assertContains(response, "A remux:")
        self.assertContains(response, 'id="vp-retry" hidden')

    def test_details_page_when_all_is_done_or_failed(self):
        job = self.editing({"hash": DONE, "plex": {"state": "failed", "error": "Unknown encoder"}, "web": DONE})
        response = self.client.get(reverse("video_pipeline:details", args=[job.id]))
        self.assertContains(response, 'data-busy="0"')
        self.assertContains(response, "Unknown encoder")
        self.assertNotContains(response, 'id="vp-retry" hidden')

    def test_status_json(self):
        job = self.editing({"hash": {"state": "running", "progress": 12}})
        response = self.client.get(reverse("video_pipeline:status_json", args=[job.id]))
        data = response.json()
        self.assertEqual((data["state"], data["stage"], data["busy"], data["failed"]),
                         ("editing", "needs details", True, False))
        self.assertEqual([row["key"] for row in data["encodes"]], ["hash", "plex", "web"])
        self.assertEqual(data["encodes"][0]["text"], "Reading the file · 12%")
        self.assertEqual(data["worker"], {"running": True, "activity": "Plex copy: clip.mov"})

    def test_status_json_access(self):
        job = self.editing()
        url = reverse("video_pipeline:status_json", args=[job.id])
        self.assertEqual(self.client.post(url).status_code, 405)
        missing = reverse("video_pipeline:status_json", args=["00000000-0000-0000-0000-000000000000"])
        self.assertEqual(self.client.get(missing).status_code, 404)
        self.client.logout()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        self.assertIn("logged out", response.json()["error"])

    def test_retry_puts_failed_tasks_back(self):
        job = self.editing({"hash": DONE, "plex": {"state": "failed", "error": "boom"},
                            "web": {"state": "failed", "error": "boom"}},
                           last_activity_at=timezone.now() - timedelta(days=2))
        with self.assertLogs("video_pipeline.views", "INFO"):
            response = self.client.post(reverse("video_pipeline:retry_encode", args=[job.id]))
        self.assertRedirects(response, reverse("video_pipeline:details", args=[job.id]), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.encodes, {"hash": DONE, "plex": {"state": "pending", "progress": 0},
                                       "web": {"state": "pending", "progress": 0}})
        self.assertLess(timezone.now() - job.last_activity_at, timedelta(minutes=1))

    def test_retry_with_nothing_failed(self):
        job = self.editing({"hash": DONE, "plex": {"state": "running"}})
        response = self.client.post(reverse("video_pipeline:retry_encode", args=[job.id]), follow=True)
        self.assertContains(response, "has nothing to retry")
        job.refresh_from_db()
        self.assertEqual(job.encodes["plex"], {"state": "running"})

    def test_retry_only_while_the_worker_serves_the_job(self):
        job = self.make_job(self.user, state=State.CANCELED, with_files=False,
                            encodes={"plex": {"state": "failed"}})
        self.client.post(reverse("video_pipeline:retry_encode", args=[job.id]))
        job.refresh_from_db()
        self.assertEqual(job.encodes["plex"], {"state": "failed"})

    def test_retry_is_staff_only_and_post_only(self):
        job = self.editing({"plex": {"state": "failed"}})
        url = reverse("video_pipeline:retry_encode", args=[job.id])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.force_login(make_user("guest", staff=False))
        self.assertEqual(self.client.post(url).status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.encodes["plex"], {"state": "failed"})
