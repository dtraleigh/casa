"""Duplicate warnings (same fingerprint on pages 2 and 4, same name and size
on page 1 before sending), and Publish & upload another."""
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse

from video_pipeline import jobs
from video_pipeline.models import VideoJob
from video_pipeline.tests.base import make_user
from video_pipeline.tests.test_publish_pages import DONE, PagesTestCase

State = VideoJob.State
SHA = "a" * 64
CHECK_URL = reverse("video_pipeline:upload_check")


class DuplicatesTests(PagesTestCase):
    def earlier(self, state, **fields):
        fields.setdefault("sha256", SHA)
        return self.ready(state=state, with_files=False, **fields)

    def test_nothing_until_the_fingerprint_is_done(self):
        self.earlier(State.PUBLISHED)
        self.earlier(State.EDITING, sha256="")  # also not fingerprinted yet: not "the same file"
        self.assertEqual(jobs.duplicates(self.ready(sha256="")), [])

    def test_names_the_other_uploads_of_the_same_file(self):
        published = self.earlier(State.PUBLISHED, name="Beach 2025", published_at=datetime(2025, 7, 4, 18, tzinfo=dt_timezone.utc))
        waiting = self.earlier(State.EDITING, name="")
        self.earlier(State.CANCELED, name="Canceled one")
        self.earlier(State.PUBLISHED, name="Another file", sha256="b" * 64)
        job = self.ready(sha256=SHA)

        found = jobs.duplicates(job)

        self.assertEqual([item["name"] for item in found], ["Beach 2025", "IMG 1.MOV"])
        self.assertEqual(found[0], {"name": "Beach 2025", "status": "published July 4, 2025",
                                    "url": self.url("status", published)})
        self.assertIn("needs details", found[1]["status"])
        self.assertEqual(found[1]["url"], self.url("details", waiting))

    def test_states_say_where_each_one_stands(self):
        for state, words in ((State.QUEUED, "being published now"), (State.PUBLISHING, "being published now"),
                             (State.FAILED, "its publish failed"), (State.EDITING, "ready to publish")):
            with self.subTest(state=state):
                VideoJob.objects.all().delete()
                self.earlier(state)
                [found] = jobs.duplicates(self.ready(sha256=SHA))
                self.assertIn(words, found["status"])

    def test_published_first_and_at_most_five(self):
        start = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        for n in range(4):
            self.earlier(State.EDITING, name=f"Unfinished {n}")
        for n in range(3):
            self.earlier(State.PUBLISHED, name=f"Published {n}")
        for n, job in enumerate(VideoJob.objects.order_by("name")):  # Published 0-2, then Unfinished 0-3
            VideoJob.objects.filter(pk=job.pk).update(created_at=start + timedelta(days=n % 3))
        found = [item["name"] for item in jobs.duplicates(self.ready(sha256=SHA))]
        self.assertEqual(len(found), jobs.DUPLICATES_SHOWN)
        self.assertEqual(found[:3], ["Published 2", "Published 1", "Published 0"])

    def test_details_and_review_pages_warn(self):
        published = self.earlier(State.PUBLISHED, name="Beach 2025")
        job = self.ready(sha256=SHA)
        for page in ("details", "review"):
            with self.subTest(page=page):
                response = self.client.get(self.url(page, job))
                self.assertContains(response, "You've uploaded this file before.")
                self.assertContains(response, f'href="{self.url("status", published)}">Beach 2025</a>')
                self.assertNotContains(response, 'id="vp-duplicates" role="status" hidden')

    def test_no_warning_shown_for_a_new_file(self):
        job = self.ready(sha256=SHA)
        for page in ("details", "review"):
            with self.subTest(page=page):
                # The warning is on the page, hidden, so status.json can reveal it.
                self.assertContains(self.client.get(self.url(page, job)), 'id="vp-duplicates" role="status" hidden')

    def test_status_json_has_them_once_the_fingerprint_is_done(self):
        self.earlier(State.PUBLISHED, name="Beach 2025")
        job = self.ready(sha256="", encodes={"hash": {"state": "running", "progress": 50}})
        self.assertEqual(self.client.get(self.url("status_json", job)).json()["duplicates"], [])

        VideoJob.objects.filter(pk=job.pk).update(sha256=SHA, encodes={"hash": DONE})
        [found] = self.client.get(self.url("status_json", job)).json()["duplicates"]
        self.assertEqual(found["name"], "Beach 2025")


class EarlierUploadTests(PagesTestCase):
    """Page 1, when a file is picked: the same name and size uploaded before."""

    def check(self, filename="IMG 1.MOV", size=20, client=None):
        return (client or self.client).get(CHECK_URL, {"filename": filename, "size": size})

    def test_same_name_and_size(self):
        published = self.ready(state=State.PUBLISHED, with_files=False, name="Beach 2025", size=20)
        [found] = self.check().json()["earlier"]
        self.assertEqual(found["name"], "Beach 2025")
        self.assertEqual(found["url"], self.url("status", published))

    def test_only_a_finished_upload_of_the_same_file(self):
        self.ready(state=State.CANCELED, with_files=False)
        self.ready(state=State.UPLOADING, with_files=False, bytes_received=8)  # picking it resumes it instead
        self.ready(state=State.PUBLISHED, with_files=False, size=21)
        self.ready(state=State.PUBLISHED, with_files=False, original_filename="IMG 2.MOV")
        self.assertEqual(self.check().json(), {"earlier": []})

    def test_a_path_from_the_browser_is_reduced_to_its_name(self):
        self.ready(state=State.EDITING, with_files=False)
        self.assertEqual(len(self.check(filename=r"C:\fakepath\IMG 1.MOV").json()["earlier"]), 1)

    def test_bad_requests(self):
        for params in ({"filename": "IMG 1.MOV"}, {"filename": "IMG 1.MOV", "size": "big"}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(CHECK_URL, params).status_code, 400)

    def test_staff_only(self):
        self.assertEqual(self.check(client=Client()).status_code, 403)
        member = Client()
        member.force_login(make_user("guest", staff=False))
        self.assertEqual(self.check(client=member).status_code, 403)

    def test_page_1_has_the_check(self):
        response = self.client.get(reverse("video_pipeline:index"))
        self.assertContains(response, f'data-check-url="{CHECK_URL}"')
        self.assertContains(response, 'id="vp-earlier"')


class PublishAndUploadAnotherTests(PagesTestCase):
    def test_review_page_offers_it(self):
        response = self.client.get(self.url("review", self.ready()))
        self.assertContains(response, 'name="then" value="upload"')
        self.assertContains(response, "Publish &amp; upload another")

    def test_publishes_and_goes_back_to_page_1(self):
        job = self.ready()
        with self.assertLogs("video_pipeline", "INFO"):
            response = self.client.post(self.url("review", job), {"then": "upload"})
        self.assertRedirects(response, reverse("video_pipeline:index"), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.state, State.QUEUED)
        self.assertIn("Publishing Beach day.", [str(m) for m in get_messages(response.wsgi_request)][0])

        # Page 1 lists it under Unfinished, with its status page.
        page = self.client.get(reverse("video_pipeline:index"))
        self.assertContains(page, "publishing")
        self.assertContains(page, f'href="{self.url("status", job)}"')

    def test_a_job_that_cant_publish_stays_put(self):
        job = self.ready(poster_time=None)
        response = self.client.post(self.url("review", job), {"then": "upload"})
        self.assertRedirects(response, self.url("poster", job), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.state, State.EDITING)
