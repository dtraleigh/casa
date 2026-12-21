"""What the pages say about the fingerprint and the two copies."""
from django.test import SimpleTestCase

from video_pipeline import progress
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples

NOW = 1_800_000_000.0


def job(encodes=None, state=VideoJob.State.EDITING, data=samples.H264_EXPORT_NO_AUDIO):
    return VideoJob(original_filename="clip.mov", size=10, state=state, probe=data, encodes=encodes or {})


def row(job, key):
    return {item["key"]: item for item in progress.rows(job, now=NOW)}[key]


class RowTests(SimpleTestCase):
    def test_nothing_started(self):
        rows = progress.rows(job(), now=NOW)
        self.assertEqual([r["key"] for r in rows], ["hash", "plex", "web"])
        self.assertEqual([r["title"] for r in rows], ["Fingerprint", "Plex copy", "Web copy"])
        self.assertTrue(all(r["state"] == "pending" and r["text"] == "Waiting" and r["progress"] == 0 for r in rows))

    def test_checking_the_frame_rate(self):
        item = row(job({"plex": {"state": "running", "progress": 40, "started_at": NOW - 10}}), "plex")
        self.assertEqual(item["text"], "Checking the frame rate · 40%")

    def test_re_encoding_with_time_left(self):
        item = row(job({"plex": {
            "state": "running", "progress": 25, "mode": "encode", "phase_started_at": NOW - 60,
            "reasons": ["the video is HEVC (H.265), not H.264", "it's HDR (HLG)", "it's 10-bit"],
        }}), "plex")
        self.assertEqual(item["text"], "Re-encoding · 25% · about 3 min left")
        self.assertEqual(item["detail"],
                         "Re-encoded because the video is HEVC (H.265), not H.264, it's HDR (HLG) and it's 10-bit.")

    def test_no_time_left_at_first(self):
        item = row(job({"web": {"state": "running", "progress": 1, "phase_started_at": NOW - 5}}), "web")
        self.assertEqual(item["text"], "Encoding · 1%")

    def test_remux_done(self):
        item = row(job({"plex": {"state": "done", "progress": 100, "mode": "remux", "seconds": 12.4,
                                 "output": {"width": 1920, "height": 1080, "fps": 29.97002997, "size": 104857600}}}),
                   "plex")
        self.assertEqual(item["text"], "Done in 12 s")
        self.assertIn("A remux", item["detail"])
        self.assertIn("1920 × 1080 · 29.97 fps · 100.0", item["detail"])

    def test_an_encode_says_how_long_it_took_against_the_video(self):
        # The clip is 83.4 s long: the figure for timing 4K encodes.
        item = row(job({"plex": {"state": "done", "mode": "encode", "seconds": 834, "reasons": ["it's HDR (HLG)"]}}),
                   "plex")
        self.assertEqual(item["text"], "Done in 14 min (10.0× the video's length)")
        web = row(job({"web": {"state": "done", "seconds": 166.8}}), "web")
        self.assertEqual(web["text"], "Done in 3 min (2.0× the video's length)")

    def test_web_target_before_it_finishes(self):
        item = row(job({"web": {"state": "running", "progress": 5, "rate": "30000/1001", "width": 1080,
                                "height": 1920}}), "web")
        self.assertEqual(item["detail"], "1080 × 1920 at 29.97 fps")

    def test_failed(self):
        item = row(job({"plex": {"state": "failed", "error": "Unknown encoder 'libx264'"}}), "plex")
        self.assertEqual((item["text"], item["error"]), ("Failed", "Unknown encoder 'libx264'"))
        self.assertEqual(row(job({"plex": {"state": "done", "error": "old"}}), "plex")["error"], "")


class SummaryTests(SimpleTestCase):
    def test_summary(self):
        self.assertEqual(progress.summary(job()), "waiting for the worker")
        self.assertEqual(progress.summary(job({"hash": {"state": "running", "progress": 40}})),
                         "fingerprint 40% · Plex copy waiting · web copy waiting")
        self.assertEqual(progress.summary(job({"hash": {"state": "done"}, "plex": {"state": "running", "progress": 43}})),
                         "Plex copy 43% · web copy waiting")
        self.assertEqual(progress.summary(job({"hash": {"state": "done"}, "plex": {"state": "failed"},
                                               "web": {"state": "done"}})), "Plex copy failed")
        self.assertEqual(progress.summary(job({key: {"state": "done"} for key in progress.KEYS})), "copies ready")

    def test_busy_and_failed(self):
        self.assertTrue(progress.busy(job()))
        done = {key: {"state": "done"} for key in progress.KEYS}
        self.assertFalse(progress.busy(job(done)))
        self.assertFalse(progress.busy(job(state=VideoJob.State.CANCELED)))
        self.assertEqual(progress.failed_keys(job({"web": {"state": "failed"}})), ["web"])

    def test_format_seconds(self):
        self.assertEqual([progress.format_seconds(s) for s in (0, 41.4, 59.6, 300, 4500, 7200)],
                         ["0 s", "41 s", "1 min", "5 min", "1 h 15 min", "2 h"])
