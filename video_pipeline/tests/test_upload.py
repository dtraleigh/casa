"""The chunked upload: start, chunks, resume, finish."""
import json
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from video_pipeline import probe, staging
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

START_URL = reverse("video_pipeline:upload_start")
DATA = bytes(range(65, 85))  # 20 bytes: "ABCDEFGHIJKLMNOPQRST"


def probe_returns(data=samples.H264_EXPORT_NO_AUDIO):
    return mock.patch("video_pipeline.views_upload.probe.run_ffprobe", return_value=data)


class UploadTestCase(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def start(self, filename="clip.MOV", size=len(DATA), client=None):
        return (client or self.client).post(START_URL, json.dumps({"filename": filename, "size": size}),
                                            content_type="application/json")

    def put(self, job_id, offset, data, client=None, **extra):
        url = reverse("video_pipeline:chunk", args=[job_id]) + f"?offset={offset}"
        return (client or self.client).put(url, data, content_type="application/octet-stream", **extra)

    def finish(self, job_id):
        return self.client.post(reverse("video_pipeline:finish", args=[job_id]))

    def started_job(self, **kwargs):
        response = self.start(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return VideoJob.objects.get(pk=response.json()["id"])

    def upload_all(self, job, data=DATA):
        for offset in range(0, len(data), self.chunk_bytes):
            response = self.put(job.id, offset, data[offset:offset + self.chunk_bytes])
            self.assertEqual(response.status_code, 200, response.content)

    def stored(self, job):
        return staging.part_path(job).read_bytes()


class StartTests(UploadTestCase):
    def test_creates_job_and_staging_folder(self):
        response = self.start()
        self.assertEqual(response.status_code, 201)
        info = response.json()
        job = VideoJob.objects.get(pk=info["id"])
        self.assertEqual((job.state, job.original_filename, job.size, job.created_by),
                         (VideoJob.State.UPLOADING, "clip.MOV", 20, self.user))
        self.assertEqual((info["offset"], info["chunk_bytes"], info["resumed"]), (0, 8, False))
        self.assertEqual(info["chunk_url"], reverse("video_pipeline:chunk", args=[job.id]))
        # Staging is named by the job's id, never by the uploaded filename.
        self.assertEqual(sorted(p.name for p in self.staging.iterdir()), [str(job.id)])
        self.assertEqual(self.stored(job), b"")

    def test_keeps_only_the_bare_filename(self):
        job = self.started_job(filename="C:\\fakepath\\..\\clip.mov")
        self.assertEqual(job.original_filename, "clip.mov")

    def test_extensions_in_any_case(self):
        for name in ("a.MTS", "b.m2ts", "c.WebM", "d.3gp"):
            self.assertEqual(self.start(filename=name).status_code, 201, name)

    def test_refuses_types_it_cant_take(self):
        for name in ("notes.txt", "photo.jpg", "noextension", ".mov", ""):
            response = self.start(filename=name)
            self.assertEqual(response.status_code, 400, name)
            self.assertIn("error", response.json())
        self.assertFalse(VideoJob.objects.exists())
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_refuses_bad_sizes(self):
        for size in (0, -5, self.max_upload_bytes + 1, "20", True, None, 2.5):
            self.assertEqual(self.start(size=size).status_code, 400, size)
        self.assertEqual(self.start(size=self.max_upload_bytes).status_code, 201)

    def test_refuses_when_staging_root_is_missing_and_never_creates_it(self):
        missing = self.staging / "not-mounted"
        with override_settings(VIDEO_PIPELINE_STAGING_DIR=str(missing)):
            response = self.start()
        self.assertEqual(response.status_code, 503)
        self.assertIn("mounted", response.json()["error"])
        self.assertFalse(missing.exists())
        self.assertFalse(VideoJob.objects.exists())

    def test_needs_room_for_three_times_the_file(self):
        with mock.patch("video_pipeline.views_upload.staging.free_bytes", return_value=59):
            response = self.start(size=20)
        self.assertEqual(response.status_code, 507)
        self.assertIn("Not enough room", response.json()["error"])
        with mock.patch("video_pipeline.views_upload.staging.free_bytes", return_value=60):
            self.assertEqual(self.start(size=20).status_code, 201)

    def test_picking_the_same_file_again_resumes_it(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        response = self.start()
        self.assertEqual(response.status_code, 200)
        info = response.json()
        self.assertEqual((info["id"], info["offset"], info["resumed"]), (str(job.id), 8, True))
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_a_different_file_or_person_starts_a_new_upload(self):
        job = self.started_job()
        self.assertNotEqual(self.started_job(size=19).id, job.id)
        self.assertNotEqual(self.started_job(filename="other.MOV").id, job.id)
        other = Client()
        other.force_login(make_user("jen"))
        self.assertEqual(self.start(client=other).status_code, 201)
        self.assertEqual(VideoJob.objects.count(), 4)

    def test_finished_or_canceled_jobs_are_not_resumed(self):
        job = self.started_job()
        job.state = VideoJob.State.EDITING
        job.save()
        self.assertNotEqual(self.started_job().id, job.id)


class ChunkTests(UploadTestCase):
    def test_chunks_in_order(self):
        job = self.started_job()
        self.assertEqual(self.put(job.id, 0, DATA[:8]).json(), {"offset": 8, "size": 20})
        self.assertEqual(self.put(job.id, 8, DATA[8:16]).json()["offset"], 16)
        self.assertEqual(self.put(job.id, 16, DATA[16:]).json()["offset"], 20)
        job.refresh_from_db()
        self.assertEqual(job.bytes_received, 20)
        self.assertTrue(job.upload_complete)
        self.assertEqual(self.stored(job), DATA)

    def test_a_resent_chunk_overwrites_the_same_range(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        self.put(job.id, 8, DATA[8:16])
        response = self.put(job.id, 0, b"abcdefgh")
        self.assertEqual(response.json()["offset"], 16)
        self.assertEqual(self.stored(job), b"abcdefgh" + DATA[8:16])

    def test_a_gap_is_refused_with_the_offset_to_resume_from(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        response = self.put(job.id, 16, DATA[16:])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["offset"], 8)
        self.assertEqual(self.stored(job), DATA[:8])

    def test_more_than_the_declared_size_is_refused(self):
        job = self.started_job(size=12)
        self.put(job.id, 0, DATA[:8])
        response = self.put(job.id, 8, DATA[8:16])
        self.assertEqual(response.status_code, 400)
        self.assertIn("past the end", response.json()["error"])
        job.refresh_from_db()
        self.assertEqual(job.bytes_received, 8)

    def test_chunk_size_limits(self):
        job = self.started_job()
        self.assertEqual(self.put(job.id, 0, DATA[:9]).status_code, 400)
        self.assertEqual(self.put(job.id, 0, b"").status_code, 400)

    def test_bad_offsets(self):
        job = self.started_job()
        url = reverse("video_pipeline:chunk", args=[job.id])
        for query in ("", "?offset=abc", "?offset=-1", "?offset=1.5"):
            response = self.client.put(url + query, DATA[:8], content_type="application/octet-stream")
            self.assertEqual(response.status_code, 400, query)

    def test_get_reports_where_the_upload_stands(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        info = self.client.get(reverse("video_pipeline:chunk", args=[job.id])).json()
        self.assertEqual((info["offset"], info["size"], info["state"]), (8, 20, "uploading"))
        self.assertEqual(info["filename"], "clip.MOV")

    def test_resume_after_an_interruption(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        # The browser comes back, asks where things stand, and carries on.
        offset = self.client.get(reverse("video_pipeline:chunk", args=[job.id])).json()["offset"]
        for start in range(offset, len(DATA), 8):
            self.put(job.id, start, DATA[start:start + 8])
        self.assertEqual(self.stored(job), DATA)

    def test_refused_once_the_job_is_canceled(self):
        job = self.started_job()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("video_pipeline:cancel", args=[job.id]))
        response = self.put(job.id, 0, DATA[:8])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["state"], "canceled")
        self.assertNotIn("offset", response.json())

    def test_refused_when_the_staging_files_are_gone(self):
        job = self.started_job()
        staging.delete_job_dir(job.id)
        response = self.put(job.id, 0, DATA[:8])
        self.assertEqual(response.status_code, 409)
        self.assertIn("gone", response.json()["error"])

    def test_unknown_job(self):
        self.assertEqual(self.put("00000000-0000-0000-0000-000000000000", 0, DATA[:8]).status_code, 404)


class FinishTests(UploadTestCase):
    def test_finish_probes_and_opens_the_details_page(self):
        job = self.started_job()
        self.upload_all(job)
        with probe_returns() as run:
            response = self.finish(job.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["next"], reverse("video_pipeline:details", args=[job.id]))
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.EDITING)
        self.assertEqual(job.probe, samples.H264_EXPORT_NO_AUDIO)
        # Renamed to original.<ext>, lowercased, and probed there.
        self.assertEqual(run.call_args.args[0], staging.job_dir(job.id) / "original.mov")
        self.assertEqual(sorted(p.name for p in staging.job_dir(job.id).iterdir()), ["original.mov"])
        self.assertEqual((staging.job_dir(job.id) / "original.mov").read_bytes(), DATA)

    def test_finishing_twice_is_harmless(self):
        job = self.started_job()
        self.upload_all(job)
        with probe_returns():
            self.finish(job.id)
            response = self.finish(job.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["next"], reverse("video_pipeline:details", args=[job.id]))

    def test_refused_before_the_last_chunk(self):
        job = self.started_job()
        self.put(job.id, 0, DATA[:8])
        response = self.finish(job.id)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["offset"], 8)

    def test_not_a_video_ends_the_job_and_deletes_its_files(self):
        job = self.started_job()
        self.upload_all(job)
        with mock.patch("video_pipeline.views_upload.probe.run_ffprobe",
                        side_effect=probe.NotAVideo("The file has no video stream.")):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.finish(job.id)
        self.assertEqual(response.status_code, 422)
        self.assertIn("no video stream", response.json()["error"])
        self.assertEqual(response.json()["state"], "canceled")
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.CANCELED)
        self.assertIn("no video stream", job.error)
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_probe_unavailable_keeps_the_upload_for_a_retry(self):
        job = self.started_job()
        self.upload_all(job)
        with mock.patch("video_pipeline.views_upload.probe.run_ffprobe",
                        side_effect=probe.ProbeUnavailable("ffprobe isn't installed on the server.")):
            response = self.finish(job.id)
        self.assertEqual(response.status_code, 503)
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.UPLOADING)
        self.assertTrue(staging.original_path(job).exists())
        # Picking the file again finds it complete; Finish then works.
        self.assertEqual(self.start().json()["offset"], 20)
        with probe_returns():
            self.assertEqual(self.finish(job.id).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.EDITING)

    def test_missing_files_end_the_job(self):
        job = self.started_job()
        self.upload_all(job)
        staging.delete_job_dir(job.id)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.finish(job.id)
        self.assertEqual(response.status_code, 409)
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.CANCELED)


class AccessTests(UploadTestCase):
    def test_anonymous_and_non_staff_get_json_403s(self):
        job = self.started_job()
        anonymous = Client()
        response = self.start(client=anonymous)
        self.assertEqual(response.status_code, 403)
        self.assertIn("logged out", response.json()["error"])
        self.assertEqual(self.put(job.id, 0, DATA[:8], client=anonymous).status_code, 403)

        member = Client()
        member.force_login(make_user("guest", staff=False))
        self.assertEqual(self.start(client=member).status_code, 403)
        self.assertEqual(self.put(job.id, 0, DATA[:8], client=member).status_code, 403)
        self.assertEqual(member.get(reverse("video_pipeline:chunk", args=[job.id])).status_code, 403)

    def test_chunks_need_the_csrf_header(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        client.get(reverse("video_pipeline:index"))
        token = client.cookies["csrftoken"].value
        response = client.post(START_URL, json.dumps({"filename": "clip.mov", "size": 20}),
                               content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)
        job_id = response.json()["id"]
        self.assertEqual(self.put(job_id, 0, DATA[:8], client=client).status_code, 403)
        self.assertEqual(self.put(job_id, 0, DATA[:8], client=client, HTTP_X_CSRFTOKEN=token).status_code, 200)
