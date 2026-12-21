"""Page 3: the poster page, and the frames it shows."""
import shutil
import subprocess
import unittest
from pathlib import Path
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline import frames, probe, staging
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user
from video_pipeline.tests.test_ffmpeg import HAVE_FFMPEG, have_hdr_tools

State = VideoJob.State


def video(width=1920, height=1080, rate="30/1", length="10.0", **fields):
    stream = {"index": 0, "codec_type": "video", "codec_name": "h264", "width": width, "height": height,
              "avg_frame_rate": rate, "disposition": {"attached_pic": 0}, **fields}
    return {"streams": [stream], "format": {"duration": length}}


def option(cmd, name):
    return cmd[cmd.index(name) + 1]


@override_settings(VIDEO_PIPELINE_FFMPEG="ffmpeg", VIDEO_PIPELINE_DEFAULT_POSTER_SECONDS=3)
class FrameRuleTests(SimpleTestCase):
    def test_sizes_fit_the_long_side(self):
        self.assertEqual(frames.frame_size(video(), 320), (320, 180))
        self.assertEqual(frames.frame_size(video(), 960), (960, 540))
        self.assertEqual(frames.frame_size(samples.IPHONE_HDR_PORTRAIT, 960), (540, 960))
        self.assertEqual(frames.frame_size(video(320, 240), 960), (320, 240))  # never upscaled
        self.assertEqual(frames.frame_size(video(3840, 2160), 320), (320, 180))

    def test_default_time(self):
        self.assertEqual(frames.default_time(video(length="83.4")), 3.0)
        self.assertEqual(frames.default_time(video(length="6.0")), 3.0)
        self.assertEqual(frames.default_time(video(length="4.0")), 2.0)    # the middle, under 6 s
        self.assertEqual(frames.default_time(video(length="0.5")), 0.25)

    def test_filmstrip_spreads_12_frames(self):
        times = frames.filmstrip_times(video(length="12.0"))
        self.assertEqual(times, [0.5 + i for i in range(12)])
        self.assertEqual(frames.filmstrip_times(video(length="0")), [0.0])

    def test_clamp_keeps_a_frame_to_show(self):
        data = video(length="10.0")
        self.assertEqual(frames.clamp(-5, data), 0.0)
        self.assertEqual(frames.clamp(10, data), 9.967)   # the last frame starts 1/30 s before the end
        self.assertEqual(frames.clamp(4.12345, data), 4.123)

    def test_the_nearest_frame(self):
        # ffmpeg outputs the first frame at or after the seek point, so it's
        # pointed half a frame early.
        data = video(rate="30/1")
        self.assertAlmostEqual(frames.seek_time(10 / 30, data), 9.5 / 30)
        self.assertEqual(frames.seek_time(0, data), 0)

    def test_command(self):
        cmd = frames.frame_command(video(), "/s/original.mov", 3.0, 320, "/s/frames/3000_thumb.jpg")
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))  # fast and frame-accurate
        self.assertEqual(option(cmd, "-ss"), "2.983")
        self.assertEqual(option(cmd, "-frames:v"), "1")
        self.assertEqual(option(cmd, "-vf"), "scale=320:180,setsar=1,format=yuvj420p")
        self.assertEqual(option(cmd, "-map"), "0:0")
        self.assertEqual(cmd[-1], "/s/frames/3000_thumb.jpg")

    def test_hdr_frames_are_tone_mapped(self):
        vf = option(frames.frame_command(samples.IPHONE_HDR_PORTRAIT, "o", 3, 960, "out"), "-vf")
        self.assertTrue(vf.startswith("scale=540:960,zscale=tin=arib-std-b67"), vf)
        self.assertTrue(vf.endswith("setsar=1,format=yuvj420p"), vf)

    def test_interlaced(self):
        vf = option(frames.frame_command(video(field_order="tt"), "o", 3, 320, "out"), "-vf")
        self.assertTrue(vf.startswith("bwdif=mode=send_frame,scale="), vf)


class PosterPageTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def job(self, **fields):
        fields.setdefault("state", State.EDITING)
        fields.setdefault("probe", samples.H264_EXPORT_NO_AUDIO)  # 83.4 s at 29.97 fps
        fields.setdefault("name", "Beach day")
        return self.make_job(self.user, **fields)

    def url(self, job):
        return reverse("video_pipeline:poster", args=[job.id])

    def test_starts_at_3_seconds(self):
        job = self.job()
        response = self.client.get(self.url(job))
        frame_url = reverse("video_pipeline:frame", args=[job.id])
        self.assertContains(response, f'src="{frame_url}?t=3.000&amp;size=preview"')
        self.assertContains(response, 'value="3.000"')
        self.assertContains(response, "0:03.000")
        self.assertContains(response, 'data-vp-thumb=', count=12)
        self.assertContains(response, f'src="{frame_url}?t=3.475&amp;size=thumb"')
        self.assertContains(response, 'step="0.033367"')
        self.assertNotContains(response, "Saved:")

    def test_use_this_frame(self):
        job = self.job(last_activity_at=timezone.now() - timedelta(days=1))
        response = self.client.post(self.url(job), {"poster_time": "12.3456"})
        self.assertRedirects(response, self.url(job), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual((job.poster_time, job.stage), (12.346, "ready to publish"))
        self.assertLess(timezone.now() - job.last_activity_at, timedelta(minutes=1))
        page = self.client.get(self.url(job))
        self.assertContains(page, "Poster frame saved: 0:12.346.")
        self.assertContains(page, "Saved: 0:12.346")
        self.assertContains(page, 'value="12.346"')

    def test_a_time_outside_the_video(self):
        job = self.job()
        for value in ("-1", "84", "soon", "nan", "inf", ""):
            response = self.client.post(self.url(job), {"poster_time": value})
            self.assertContains(response, "Pick a frame inside the video.", msg_prefix=value)
        job.refresh_from_db()
        self.assertIsNone(job.poster_time)

    def test_only_while_waiting_for_details(self):
        for state in (State.UPLOADING, State.QUEUED, State.CANCELED):
            job = self.job(state=state)
            self.assertRedirects(self.client.get(self.url(job)), reverse("video_pipeline:index"),
                                 fetch_redirect_response=False)
            self.client.post(self.url(job), {"poster_time": "5"})
            job.refresh_from_db()
            self.assertIsNone(job.poster_time, state)

    def test_canceled_from_another_tab_meanwhile(self):
        job = self.job()
        real_clamp = frames.clamp

        def cancel_first(seconds, data):
            VideoJob.objects.filter(pk=job.pk).update(state=State.CANCELED)
            return real_clamp(seconds, data)

        with mock.patch.object(frames, "clamp", cancel_first):
            response = self.client.post(self.url(job), {"poster_time": "5"})
        self.assertRedirects(response, reverse("video_pipeline:index"), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertIsNone(job.poster_time)

    def test_continue_goes_where_you_left_off(self):
        blank = self.job(name="")
        self.assertEqual(blank.continue_url, reverse("video_pipeline:details", args=[blank.id]))
        job = self.job()
        self.assertEqual(job.continue_url, self.url(job))

    def test_staff_only(self):
        job = self.job()
        self.client.force_login(make_user("guest", staff=False))
        self.assertEqual(self.client.get(self.url(job)).status_code, 302)
        self.assertEqual(self.client.get(reverse("video_pipeline:frame", args=[job.id])).status_code, 403)


class FrameViewTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)
        self.job = self.make_job(self.user, state=State.EDITING, probe=samples.H264_EXPORT_NO_AUDIO)
        staging.part_path(self.job).rename(staging.original_path(self.job))

    def get(self, **params):
        return self.client.get(reverse("video_pipeline:frame", args=[self.job.id]), params)

    def test_a_cached_frame_is_served_without_ffmpeg(self):
        path = frames.cached_path(self.job.id, 3.0, "thumb")
        path.parent.mkdir()
        path.write_bytes(b"\xff\xd8 a jpeg")
        with mock.patch("video_pipeline.frames.subprocess.run", side_effect=AssertionError("ran ffmpeg")):
            response = self.get(t="3", size="thumb")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual(b"".join(response.streaming_content), b"\xff\xd8 a jpeg")
        self.assertIn("max-age", response["Cache-Control"])

    def test_bad_requests(self):
        self.assertEqual(self.get(t="3", size="huge").status_code, 400)
        self.assertEqual(self.get(t="soon").status_code, 400)
        self.assertEqual(self.get(t="nan").status_code, 400)

    def test_jobs_without_files(self):
        # Canceled, though its folder is still there (Cancel's delete hadn't finished).
        canceled = self.make_job(self.user, state=State.CANCELED, probe=samples.H264_EXPORT_NO_AUDIO)
        staging.part_path(canceled).rename(staging.original_path(canceled))
        cached = frames.cached_path(canceled.id, 0.0, "thumb")
        cached.parent.mkdir()
        cached.write_bytes(b"\xff\xd8")
        self.assertEqual(self.client.get(reverse("video_pipeline:frame", args=[canceled.id]), {"t": "0"}).status_code, 404)
        staging.original_path(self.job).unlink()
        self.assertEqual(self.get(t="3").status_code, 404)

    def test_ffmpeg_failing(self):
        def half_a_frame(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"\xff\xd8 half")  # ffmpeg had started writing
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"Invalid data found when processing input\n")

        with mock.patch("video_pipeline.frames.subprocess.run", side_effect=half_a_frame), \
                self.assertLogs("video_pipeline.views", "WARNING"):
            response = self.get(t="3")
        self.assertEqual(response.status_code, 502)
        self.assertContains(response, "Invalid data found", status_code=502)
        self.assertEqual(list(staging.frames_dir(self.job.id).iterdir()), [])  # no half-written file left

    def test_ffmpeg_missing(self):
        with mock.patch("video_pipeline.frames.subprocess.run", side_effect=FileNotFoundError), \
                self.assertLogs("video_pipeline.views", "WARNING"):
            self.assertEqual(self.get(t="3").status_code, 503)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg and ffprobe aren't installed")
class RealFrameTests(StagingMixin, TestCase):
    max_upload_bytes = 50 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def job_for(self, name, *args):
        clip = self.staging.parent / name
        subprocess.run([settings.VIDEO_PIPELINE_FFMPEG, "-v", "error", *args, "-y", str(clip)], check=True, timeout=120)
        job = self.make_job(self.user, original_filename=name, size=clip.stat().st_size, state=State.EDITING,
                            probe=probe.run_ffprobe(clip), name="Clip")
        staging.part_path(job).unlink()
        shutil.copyfile(clip, staging.original_path(job))
        return job

    def frame(self, job, t, size="preview"):
        response = self.client.get(reverse("video_pipeline:frame", args=[job.id]), {"t": f"{t:.3f}", "size": size})
        self.assertEqual(response.status_code, 200, getattr(response, "content", b""))
        content = b"".join(response.streaming_content)
        self.assertEqual(content[:2], b"\xff\xd8")  # a JPEG
        return content

    def image_size(self, path):
        out = subprocess.run([settings.VIDEO_PIPELINE_FFPROBE, "-v", "error", "-show_entries", "stream=width,height",
                              "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True, timeout=30)
        return tuple(int(n) for n in out.stdout.strip().split(","))

    def brightness(self, jpeg):
        """The average grey level of a JPEG, by ffmpeg scaling it to one pixel."""
        return subprocess.run([settings.VIDEO_PIPELINE_FFMPEG, "-v", "error", "-i", "-", "-vf", "scale=1:1",
                               "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                              input=jpeg, capture_output=True, check=True, timeout=30).stdout[0]

    def test_frames_are_exact(self):
        # Frame n is n * 8 grey levels bright, so a frame's brightness says which one it is.
        job = self.job_for("ramp.mp4", "-f", "lavfi", "-i", "color=c=black:size=320x240:rate=30:duration=1",
                           "-vf", "geq=lum='N*8':cb=128:cr=128", "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p")
        levels = [self.brightness(self.frame(job, n / 30)) for n in (9, 10, 11, 12)]
        steps = [b - a for a, b in zip(levels, levels[1:])]
        self.assertTrue(all(6 <= step <= 14 for step in steps), levels)
        # A time between two frames gives the nearer one.
        self.assertEqual(self.brightness(self.frame(job, 10 / 30 + 0.012)), levels[1])
        self.assertEqual(self.brightness(self.frame(job, 10 / 30 - 0.012)), levels[1])
        # Past the end: the last frame.
        self.assertGreater(self.brightness(self.frame(job, 5)), 230)

    def test_sizes_and_cache(self):
        job = self.job_for("upright.mov", "-f", "lavfi", "-i", "testsrc=size=240x320:rate=25:duration=2",
                           "-c:v", "libx264", "-pix_fmt", "yuv420p")
        self.frame(job, 1.0, "thumb")
        self.assertEqual(self.image_size(frames.cached_path(job.id, 1.0, "thumb")), (240, 320))
        self.assertEqual([p.name for p in staging.frames_dir(job.id).iterdir()], ["1000_thumb.jpg"])
        page = self.client.get(reverse("video_pipeline:poster", args=[job.id]))
        self.assertContains(page, "0:01.000")  # the middle of a 2 s clip

    @unittest.skipUnless(have_hdr_tools(), "this ffmpeg can't make or tone-map an HDR clip")
    def test_hdr_frames_are_tone_mapped(self):
        job = self.job_for(
            "iphone.mov", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=2",
            "-c:v", "libx265", "-x265-params", "log-level=error:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
            "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67",
            "-colorspace", "bt2020nc", "-tag:v", "hvc1",
        )
        self.frame(job, 1.0)
        self.assertEqual(self.image_size(frames.cached_path(job.id, 1.0, "preview")), (640, 360))
