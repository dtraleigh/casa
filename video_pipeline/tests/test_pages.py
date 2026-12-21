"""Page 1, the details page, the nav link, and where each job stands."""
from datetime import timedelta

from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline.models import VideoJob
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
