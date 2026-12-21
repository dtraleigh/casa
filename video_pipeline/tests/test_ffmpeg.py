"""End to end with the real ffmpeg and ffprobe: skipped where they aren't installed.

A short clip is generated, sent through the upload in many small chunks, and
checked by the real ffprobe on Finish.
"""
import json
import shutil
import subprocess
import unittest

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from video_pipeline import staging
from video_pipeline.models import VideoJob
from video_pipeline.tests.base import StagingMixin, make_user

HAVE_FFMPEG = bool(shutil.which(settings.VIDEO_PIPELINE_FFMPEG) and shutil.which(settings.VIDEO_PIPELINE_FFPROBE))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg and ffprobe aren't installed")
class RealFfprobeTests(StagingMixin, TestCase):
    chunk_bytes = 16 * 1024
    max_upload_bytes = 50 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())

    def make_clip(self, name, *args):
        path = self.staging.parent / name
        subprocess.run([settings.VIDEO_PIPELINE_FFMPEG, "-v", "error", *args, "-y", str(path)],
                       check=True, timeout=60)
        return path

    def upload(self, path):
        data = path.read_bytes()
        response = self.client.post(reverse("video_pipeline:upload_start"),
                                    json.dumps({"filename": path.name, "size": len(data)}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        info = response.json()
        for offset in range(0, len(data), self.chunk_bytes):
            response = self.client.put(f"{info['chunk_url']}?offset={offset}",
                                       data[offset:offset + self.chunk_bytes],
                                       content_type="application/octet-stream")
            self.assertEqual(response.status_code, 200, response.content)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(info["finish_url"])
        return VideoJob.objects.get(pk=info["id"]), response, data

    def test_a_real_clip(self):
        clip = self.make_clip(
            "Beach Day.MP4",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        )
        job, response, data = self.upload(clip)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(job.state, VideoJob.State.EDITING)
        self.assertEqual(staging.original_path(job).read_bytes(), data)
        facts = job.facts
        self.assertEqual((facts["width"], facts["height"], facts["codec"]), (320, 240, "h264"))
        self.assertAlmostEqual(facts["duration"], 2.0, delta=0.1)
        self.assertAlmostEqual(facts["fps"], 30.0, places=2)
        self.assertEqual(facts["audio"]["codec"], "aac")
        self.assertEqual(facts["hdr"], "")

        page = self.client.get(reverse("video_pipeline:details", args=[job.id]))
        self.assertContains(page, "320 × 240")
        self.assertContains(page, "0:02")

    def test_a_file_that_isnt_a_video(self):
        fake = self.staging.parent / "notes.mp4"
        fake.write_bytes(b"These are notes, not a video. " * 100)
        job, response, _ = self.upload(fake)
        self.assertEqual(response.status_code, 422)
        job.refresh_from_db()
        self.assertEqual(job.state, VideoJob.State.CANCELED)
        self.assertFalse(staging.job_dir(job.id).exists())
