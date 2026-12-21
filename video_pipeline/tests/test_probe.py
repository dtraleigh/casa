"""ffprobe: running it safely, and the facts read from its output."""
import json
import subprocess
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from video_pipeline import probe
from video_pipeline.templatetags.video_pipeline_tags import ago, duration, extensions, fps
from video_pipeline.tests import samples


class FactsTests(SimpleTestCase):
    def test_iphone_portrait_hdr(self):
        facts = probe.facts(samples.IPHONE_HDR_PORTRAIT)
        # The stream is 1920x1080 with a -90 rotation: it plays as 1080x1920.
        self.assertEqual((facts["width"], facts["height"]), (1080, 1920))
        self.assertEqual(facts["rotation"], -90)
        self.assertEqual(facts["hdr"], "HLG")
        self.assertEqual(facts["bit_depth"], 10)
        self.assertEqual(facts["codec"], "hevc")
        self.assertAlmostEqual(facts["fps"], 18000 / 601)
        self.assertEqual(facts["audio"], {"codec": "aac", "channels": 2, "layout": "stereo"})
        self.assertAlmostEqual(facts["duration"], 12.033333)
        self.assertEqual(facts["size"], 35651584)

    def test_h264_export_without_audio(self):
        facts = probe.facts(samples.H264_EXPORT_NO_AUDIO)
        self.assertEqual((facts["width"], facts["height"]), (1920, 1080))
        self.assertEqual(facts["hdr"], "")
        self.assertEqual(facts["bit_depth"], 8)
        self.assertIsNone(facts["audio"])
        self.assertAlmostEqual(facts["fps"], 29.97, places=2)
        self.assertEqual(facts["duration"], 83.4)

    def test_rotation_tag_from_older_ffprobe(self):
        facts = probe.facts(samples.OLD_FFPROBE_ROTATE_TAG)
        self.assertEqual((facts["width"], facts["height"]), (720, 1280))
        # avg_frame_rate "0/0" falls back to r_frame_rate.
        self.assertEqual(facts["fps"], 25.0)

    def test_hdr10(self):
        data = json.loads(json.dumps(samples.H264_EXPORT_NO_AUDIO))
        data["streams"][0]["color_transfer"] = "smpte2084"
        self.assertEqual(probe.facts(data)["hdr"], "HDR10")

    def test_parse_rate(self):
        self.assertAlmostEqual(probe.parse_rate("30000/1001"), 29.97, places=2)
        self.assertEqual(probe.parse_rate("60/1"), 60.0)
        for bad in ("0/0", "", None, "abc", "-30/1"):
            self.assertIsNone(probe.parse_rate(bad), bad)

    def test_cover_art_is_not_a_video_stream(self):
        self.assertIsNone(probe.video_stream(samples.AUDIO_WITH_COVER_ART))
        with self.assertRaises(probe.NotAVideo):
            probe.check_is_video(samples.AUDIO_WITH_COVER_ART)

    def test_still_image_is_not_a_video(self):
        with self.assertRaisesMessage(probe.NotAVideo, "still image"):
            probe.check_is_video(samples.STILL_IMAGE)


class RunFfprobeTests(SimpleTestCase):
    def run_with(self, **result):
        completed = subprocess.CompletedProcess(args=[], returncode=result.get("returncode", 0),
                                                stdout=result.get("stdout", b""), stderr=result.get("stderr", b""))
        with mock.patch("video_pipeline.probe.subprocess.run", return_value=completed) as run:
            data = probe.run_ffprobe("/staging/job/original.mov")
        return data, run

    def test_success_returns_the_json(self):
        data, run = self.run_with(stdout=json.dumps(samples.H264_EXPORT_NO_AUDIO).encode())
        self.assertEqual(data, samples.H264_EXPORT_NO_AUDIO)
        args, kwargs = run.call_args
        # An argument list with a timeout, never a shell.
        self.assertIsInstance(args[0], list)
        self.assertEqual(args[0][-1], "/staging/job/original.mov")
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["timeout"], probe.PROBE_TIMEOUT)

    def test_ffprobe_error_means_not_a_video(self):
        with self.assertRaisesMessage(probe.NotAVideo, "moov atom not found"):
            self.run_with(returncode=1, stderr=b"\n[mov] moov atom not found\nother line\n")

    def test_audio_only_means_not_a_video(self):
        with self.assertRaises(probe.NotAVideo):
            self.run_with(stdout=json.dumps(samples.AUDIO_WITH_COVER_ART).encode())

    def test_missing_ffprobe_is_unavailable_not_bad_file(self):
        with mock.patch("video_pipeline.probe.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesMessage(probe.ProbeUnavailable, "isn't installed"):
                probe.run_ffprobe("x.mov")

    def test_timeout_is_unavailable_not_bad_file(self):
        with mock.patch("video_pipeline.probe.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=1)):
            with self.assertRaises(probe.ProbeUnavailable):
                probe.run_ffprobe("x.mov")


class FilterTests(SimpleTestCase):
    def test_duration(self):
        self.assertEqual(duration(83.4), "1:23")
        self.assertEqual(duration(5), "0:05")
        self.assertEqual(duration(3723), "1:02:03")
        self.assertEqual(duration(None), "")

    def test_fps(self):
        self.assertEqual(fps(30000 / 1001), "29.97")
        self.assertEqual(fps(24000 / 1001), "23.976")
        self.assertEqual(fps(30.0), "30")
        self.assertEqual(fps(100.0), "100")
        self.assertEqual(fps(None), "")

    def test_ago(self):
        now = timezone.now()
        self.assertEqual(ago(now - timedelta(seconds=30)), "just now")
        self.assertEqual(ago(now - timedelta(seconds=31.5), True), "31 seconds ago")
        self.assertEqual(ago(now - timedelta(minutes=5), True), "5\xa0minutes ago")
        self.assertEqual(ago(now - timedelta(days=3, minutes=5)), "3\xa0days ago")
        self.assertEqual(ago(None), "")

    def test_extensions(self):
        self.assertEqual(extensions((".mp4", ".mov")), "mp4 mov")
