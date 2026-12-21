"""End to end with the real ffmpeg and ffprobe: skipped where they aren't installed.

- Upload: a short clip is generated, sent through the upload in many small
  chunks, and checked by the real ffprobe on Finish.
- Worker: generated clips (an H.264 export, variable frame rate, portrait
  with no audio, HLG HDR) go through the fingerprint and both copies, and
  the copies are checked: constant frame rate at the same rate, size,
  faststart, audio. Plus Cancel and shutdown in the middle of an encode, and
  ffmpeg's errors.
"""
import hashlib
import json
import shutil
import subprocess
import time
import unittest
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from video_pipeline import encode, probe, progress, staging, worker
from video_pipeline.models import VideoJob
from video_pipeline.tests.base import StagingMixin, make_user

HAVE_FFMPEG = bool(shutil.which(settings.VIDEO_PIPELINE_FFMPEG) and shutil.which(settings.VIDEO_PIPELINE_FFPROBE))


def have_hdr_tools():
    """libx265 to make an HDR test clip, zscale and tonemap to tone-map it."""
    if not HAVE_FFMPEG:
        return False
    run = lambda *args: subprocess.run([settings.VIDEO_PIPELINE_FFMPEG, "-hide_banner", *args],  # noqa: E731
                                       capture_output=True, text=True, timeout=30).stdout
    return "libx265" in run("-encoders") and not {"zscale", "tonemap"} & set(encode.capabilities()["missing"])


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


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg and ffprobe aren't installed")
class WorkerTests(StagingMixin, TestCase):
    max_upload_bytes = 50 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.worker = worker.Worker()
        self.worker.caps = encode.capabilities()

    def make_clip(self, name, *args):
        path = self.staging.parent / name
        subprocess.run([settings.VIDEO_PIPELINE_FFMPEG, "-v", "error", *args, "-y", str(path)],
                       check=True, timeout=120)
        return path

    def job_for(self, clip, **fields):
        """A job for the clip, as Finish leaves it."""
        size = clip.stat().st_size
        job = VideoJob.objects.create(created_by=self.user, original_filename=clip.name, size=size,
                                      bytes_received=size, state=VideoJob.State.EDITING,
                                      probe=probe.run_ffprobe(clip), **fields)
        staging.create_job_dir(job)
        staging.part_path(job).unlink()
        shutil.copyfile(clip, staging.original_path(job))
        return job

    def make_copies(self, job):
        with self.assertLogs("video_pipeline.worker", "INFO"):
            self.worker.drain()
        job.refresh_from_db()
        return job

    def packet_times(self, path):
        lines = subprocess.run(encode.scan_command(path, 0), capture_output=True, text=True,
                               timeout=60, check=True).stdout.splitlines()
        return [t for t in map(encode.parse_pts, lines) if t is not None]

    def check_copy(self, job, key, rate, size):
        """The copy is finished, H.264 4:2:0, the size given, constant rate at
        `rate`, and starts playing before it's all downloaded."""
        path = staging.copy_path(job.id, key)
        self.assertEqual(progress.entry(job, key)["state"], "done", progress.entry(job, key).get("error"))
        self.assertTrue(path.exists(), key)
        self.assertFalse(staging.copy_part_path(job.id, key).exists(), key)
        data = probe.run_ffprobe(path)
        video = probe.video_stream(data)
        self.assertEqual((video["codec_name"], video["pix_fmt"]), ("h264", "yuv420p"), key)
        self.assertEqual(encode.display_size(data), size, key)
        self.assertTrue(encode.is_constant_rate(self.packet_times(path), rate), key)
        content = path.read_bytes()
        self.assertLess(content.index(b"moov"), content.index(b"mdat"), f"{key} isn't faststart")
        return data

    def test_an_h264_export_is_remuxed(self):
        clip = self.make_clip(
            "Beach Day.mp4",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        )
        job = self.make_copies(self.job_for(clip))
        self.assertEqual(job.sha256, hashlib.sha256(clip.read_bytes()).hexdigest())
        plex = progress.entry(job, "plex")
        self.assertEqual((plex["mode"], plex["reasons"], plex["rate"]), ("remux", [], "30"))
        plex_data = self.check_copy(job, "plex", 30, (320, 240))
        self.assertEqual(probe.audio_stream(plex_data)["codec_name"], "aac")
        web_data = self.check_copy(job, "web", 30, (320, 240))
        self.assertEqual((probe.audio_stream(web_data)["codec_name"], probe.audio_stream(web_data)["channels"]),
                         ("aac", 2))
        self.assertEqual([row["state"] for row in progress.rows(job)], ["done", "done", "done"])

    def test_a_variable_frame_rate_is_re_encoded_at_a_constant_one(self):
        # Every other frame in the middle is 10 ms late: the average is still
        # 30 fps, so only the timestamp check can tell.
        clip = self.make_clip(
            "jitter.mp4",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=2",
            "-vf", "settb=1/30000,setpts='(N/30+between(N,10,49)*mod(N,2)*0.01)/TB'",
            *(["-fps_mode", "vfr"] if self.worker.caps["fps_mode"] else ["-vsync", "vfr"]),
            "-enc_time_base:v", "1/30000", "-video_track_timescale", "30000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        )
        self.assertFalse(encode.is_constant_rate(self.packet_times(clip), 30))
        job = self.make_copies(self.job_for(clip))
        plex = progress.entry(job, "plex")
        self.assertEqual((plex["mode"], plex["reasons"]), ("encode", ["its frame rate varies"]))
        self.check_copy(job, "plex", 30, (320, 240))
        self.check_copy(job, "web", 30, (320, 240))

    def test_portrait_without_audio(self):
        clip = self.make_clip(
            "upright.mov", "-f", "lavfi", "-i", "testsrc=size=240x320:rate=25:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        )
        job = self.make_copies(self.job_for(clip))
        self.assertEqual(progress.entry(job, "plex")["mode"], "remux")
        for key in ("plex", "web"):
            data = self.check_copy(job, key, 25, (240, 320))
            self.assertIsNone(probe.audio_stream(data), key)

    @unittest.skipUnless(have_hdr_tools(), "this ffmpeg can't make or tone-map an HDR clip")
    def test_hdr_is_tone_mapped(self):
        clip = self.make_clip(
            "iphone.mov", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=2",
            "-c:v", "libx265", "-x265-params", "log-level=error:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
            "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67",
            "-colorspace", "bt2020nc", "-tag:v", "hvc1",
        )
        job = self.make_copies(self.job_for(clip))
        plex = progress.entry(job, "plex")
        self.assertEqual(plex["mode"], "encode")
        self.assertIn("it's HDR (HLG)", plex["reasons"])
        for key in ("plex", "web"):
            video = probe.video_stream(self.check_copy(job, key, 30, (640, 360)))
            self.assertEqual(video.get("color_transfer"), "bt709", key)

    # ---- Interruptions, with an encode slow enough to interrupt

    def slow_command(self, data, source, output, *args, **kwargs):
        """Takes a minute: -re reads the input at its own speed."""
        return [settings.VIDEO_PIPELINE_FFMPEG, *encode.COMMON, "-re", "-f", "lavfi",
                "-i", "testsrc=size=160x120:rate=30:duration=60", "-c:v", "libx264", "-f", "mp4", str(output)]

    def fingerprinted(self):
        clip = self.make_clip("long.mkv", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30:duration=2",
                              "-c:v", "libx264", "-pix_fmt", "yuv420p")
        return self.job_for(clip, sha256="ab" * 32, encodes={"hash": {"state": "done"}})

    def interrupt_on_second_write(self, action):
        """The first write is the Plex task saying "encode"; the second is
        ffmpeg's first progress, 2 s into the encode."""
        real_update = worker.Worker.update
        writes = []

        def update(worker_self, job_id, key, job_fields=None, **fields):
            writes.append(fields)
            if len(writes) == 2:
                action(worker_self, job_id)
            return real_update(worker_self, job_id, key, job_fields=job_fields, **fields)

        for patch in (mock.patch.object(worker.Worker, "update", update),
                      mock.patch.object(worker.encode, "plex_command", self.slow_command)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_cancel_mid_encode_stops_ffmpeg_and_deletes_the_folder(self):
        self.interrupt_on_second_write(
            lambda w, job_id: VideoJob.objects.filter(pk=job_id).update(state=VideoJob.State.CANCELED))
        job = self.fingerprinted()
        started = time.monotonic()
        with self.assertLogs("video_pipeline.worker", "INFO") as logs:
            self.assertTrue(self.worker.run_one())
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn("Abandoned", "\n".join(logs.output))
        # On Windows the folder couldn't be deleted while ffmpeg had a file
        # open in it, so this also shows ffmpeg was stopped.
        self.assertFalse(staging.job_dir(job.id).exists())

    def test_shutdown_mid_encode_starts_over_next_time(self):
        self.interrupt_on_second_write(lambda w, job_id: w.request_stop())
        job = self.fingerprinted()
        with self.assertLogs("video_pipeline.worker", "INFO"), self.assertRaises(worker.Stop):
            self.worker.run_one()
        job.refresh_from_db()
        self.assertEqual(progress.entry(job, "plex"), {"state": "pending", "progress": 0})
        self.assertFalse(staging.copy_part_path(job.id, "plex").exists())
        self.assertTrue(staging.original_path(job).exists())

    def test_ffmpeg_errors_are_shown(self):
        def broken(data, source, output, *args, **kwargs):
            return [settings.VIDEO_PIPELINE_FFMPEG, *encode.COMMON, "-i", str(source),
                    "-c:v", "no_such_encoder", "-f", "mp4", str(output)]

        def short(data, source, output, *args, **kwargs):
            return [settings.VIDEO_PIPELINE_FFMPEG, *encode.COMMON, "-i", str(source), "-t", "0.5",
                    "-c:v", "libx264", "-f", "mp4", str(output)]

        job = self.fingerprinted()
        with mock.patch.object(worker.encode, "plex_command", short), \
                mock.patch.object(worker.encode, "web_command", broken):
            job = self.make_copies(job)
        plex, web = progress.entry(job, "plex"), progress.entry(job, "web")
        self.assertEqual(plex["state"], "failed")
        self.assertEqual(plex["error"], "The finished copy is 0.5 s long, but the original is 2.0 s.")
        self.assertEqual(web["state"], "failed")
        self.assertIn("no_such_encoder", web["error"])
        self.assertFalse(staging.copy_part_path(job.id, "plex").exists())
