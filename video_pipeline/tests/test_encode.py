"""The rules for the two copies: frame rate, sizes, the remux check, and the
ffmpeg commands. Pure functions, no ffmpeg needed."""
import copy
import subprocess
from fractions import Fraction
from unittest import mock

from django.test import SimpleTestCase, override_settings

from video_pipeline import encode
from video_pipeline.tests import samples

NTSC = Fraction(30000, 1001)
CAPS = {"fps_mode": True}


def video(**fields):
    """ffprobe output for one H.264 video stream that qualifies for a remux,
    with `fields` changed. None removes a field."""
    stream = {
        "index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
        "pix_fmt": "yuv420p", "color_transfer": "bt709", "field_order": "progressive",
        "avg_frame_rate": "30/1", "r_frame_rate": "30/1", "disposition": {"attached_pic": 0},
    }
    stream.update(fields)
    stream = {key: value for key, value in stream.items() if value is not None}
    return {"streams": [stream, {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2}],
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "10.0"}}


def option(cmd, name):
    """The value after `name` in an argument list."""
    return cmd[cmd.index(name) + 1]


class TargetRateTests(SimpleTestCase):
    def test_rounds_to_the_nearest_standard_rate(self):
        cases = {
            "30/1": Fraction(30), "30000/1001": NTSC, "24000/1001": Fraction(24000, 1001),
            "25/1": Fraction(25), "60000/1001": Fraction(60000, 1001), "50/1": Fraction(50),
            "18000/601": NTSC,          # an iPhone's variable rate, averaging 29.95
            "1350/59": Fraction(24000, 1001),  # 22.9: frames dropped
            "29/1": NTSC,
        }
        for avg, expected in cases.items():
            self.assertEqual(encode.target_rate(video(avg_frame_rate=avg)), expected, avg)

    def test_capped_at_60_by_default(self):
        self.assertEqual(encode.target_rate(video(avg_frame_rate="120/1")), 60)
        self.assertEqual(encode.target_rate(video(avg_frame_rate="240/1")), 60)

    @override_settings(VIDEO_PIPELINE_MAX_FPS=30)
    def test_the_cap_is_a_setting(self):
        self.assertEqual(encode.target_rate(video(avg_frame_rate="60/1")), 30)

    def test_unknown_rate(self):
        self.assertEqual(encode.target_rate(video(avg_frame_rate="0/0", r_frame_rate=None)), 30)
        self.assertEqual(encode.target_rate(video(avg_frame_rate="0/0", r_frame_rate="25/1")), 25)

    def test_format_rate(self):
        self.assertEqual(encode.format_rate(NTSC), "29.97")
        self.assertEqual(encode.format_rate(Fraction(24000, 1001)), "23.976")
        self.assertEqual(encode.format_rate(Fraction(30)), "30")


class ConstantRateTests(SimpleTestCase):
    def test_exact(self):
        self.assertTrue(encode.is_constant_rate([n / 30 for n in range(300)], 30))
        self.assertTrue(encode.is_constant_rate([n * 1001 / 30000 for n in range(300)], NTSC))

    def test_29_97_in_a_600_tick_timescale(self):
        # 20 or 21 ticks a frame, whichever keeps the clock closest.
        times = [round(n * 1001 / 30000 * 600) / 600 for n in range(600)]
        self.assertTrue(encode.is_constant_rate(times, NTSC))

    def test_order_doesnt_matter(self):
        # Decode order with B-frames: I P B B ...
        times = [0, 3, 1, 2, 6, 4, 5, 9, 7, 8]
        self.assertTrue(encode.is_constant_rate([n / 30 for n in times], 30))

    def test_variable(self):
        steady = [n / 30 for n in range(100)]
        dropped = steady[:50] + steady[51:]
        self.assertFalse(encode.is_constant_rate(dropped, 30))
        jittery = [n / 30 + (0.01 if n % 2 else 0) for n in range(100)]
        self.assertFalse(encode.is_constant_rate(jittery, 30))

    def test_steady_but_at_another_rate(self):
        self.assertFalse(encode.is_constant_rate([n / 28 for n in range(100)], NTSC))
        self.assertFalse(encode.is_constant_rate([n / 25 for n in range(100)], 24))

    def test_duplicates_and_too_few(self):
        self.assertFalse(encode.is_constant_rate([0, 1 / 30, 1 / 30, 2 / 30], 30))
        self.assertFalse(encode.is_constant_rate([0.0], 30))
        self.assertFalse(encode.is_constant_rate([], 30))

    def test_parse_pts(self):
        self.assertEqual(encode.parse_pts("0.033367\n"), 0.033367)
        self.assertEqual(encode.parse_pts("-0.066733,"), -0.066733)
        self.assertIsNone(encode.parse_pts("N/A"))
        self.assertIsNone(encode.parse_pts(""))


class SizeTests(SimpleTestCase):
    def test_display_size(self):
        self.assertEqual(encode.display_size(samples.IPHONE_HDR_PORTRAIT), (1080, 1920))
        self.assertEqual(encode.display_size(samples.OLD_FFPROBE_ROTATE_TAG), (720, 1280))
        self.assertEqual(encode.display_size(video()), (1920, 1080))
        # DV widescreen: 720x480 stored, shown 16:9.
        self.assertEqual(encode.display_size(video(width=720, height=480, sample_aspect_ratio="32:27")), (853, 480))
        self.assertEqual(encode.display_size(video(sample_aspect_ratio="0:1")), (1920, 1080))
        self.assertIsNone(encode.display_size(video(width=None)))

    def test_web_size(self):
        cases = {
            (3840, 2160): (1920, 1080),
            (1920, 1080): (1920, 1080),
            (2160, 3840): (1080, 1920),   # portrait gets a portrait box
            (1080, 1920): (1080, 1920),
            (1280, 720): (1280, 720),     # never upscaled
            (4096, 2160): (1920, 1012),
            (1440, 1440): (1080, 1080),
            (321, 241): (320, 240),       # even, for 4:2:0
            (853, 480): (852, 480),
        }
        for source, expected in cases.items():
            self.assertEqual(encode.web_size(*source), expected, source)


class RemuxTests(SimpleTestCase):
    def blockers(self, data=None, extension=".mp4"):
        data = data or video()
        return encode.remux_blockers(data, extension, encode.target_rate(data))

    def test_an_editor_export_qualifies(self):
        self.assertEqual(self.blockers(), [])
        self.assertEqual(self.blockers(samples.H264_EXPORT_NO_AUDIO, ".MOV"), [])
        self.assertEqual(self.blockers(video(pix_fmt="yuvj420p"), ".m4v"), [])

    def test_reasons(self):
        cases = [
            (video(), ".mkv", "the file is MKV, not MP4 or MOV"),
            (video(codec_name="hevc"), ".mov", "the video is HEVC (H.265), not H.264"),
            (video(codec_name="prores"), ".mov", "the video is ProRes, not H.264"),
            (video(color_transfer="smpte2084"), ".mp4", "it's HDR (HDR10)"),
            (video(pix_fmt="yuv420p10le"), ".mp4", "it's 10-bit"),
            (video(pix_fmt="yuv422p"), ".mp4", "its pixel format is yuv422p"),
            (video(field_order="tt"), ".mp4", "it's interlaced"),
            (video(avg_frame_rate="120/1"), ".mp4", "it's 120 fps, above the 60 fps cap"),
            (video(avg_frame_rate="28/1"), ".mp4", "its average frame rate, 28 fps, isn't a standard rate"),
            (video(avg_frame_rate="0/0", r_frame_rate=None), ".mp4", "its frame rate is unknown"),
        ]
        for data, extension, reason in cases:
            self.assertIn(reason, self.blockers(data, extension))

    def test_an_iphone_hdr_clip_has_several(self):
        reasons = self.blockers(samples.IPHONE_HDR_PORTRAIT, ".mov")
        # Its 29.95 fps average is close enough to 29.97: the timestamp check
        # would catch the variation, but it isn't needed here.
        self.assertEqual(reasons, ["the video is HEVC (H.265), not H.264", "it's HDR (HLG)", "it's 10-bit"])

    @override_settings(VIDEO_PIPELINE_PLEX_REMUX=False)
    def test_can_be_turned_off(self):
        self.assertEqual(self.blockers(), ["remuxing is turned off (VIDEO_PIPELINE_PLEX_REMUX)"])


@override_settings(VIDEO_PIPELINE_FFMPEG="ffmpeg", VIDEO_PIPELINE_PLEX_HDR="tonemap")
class PlexCommandTests(SimpleTestCase):
    def command(self, data, remux=False, caps=CAPS):
        return encode.plex_command(data, "/s/original.mov", "/s/plex.mp4.part", encode.target_rate(data), remux, caps)

    def test_remux_copies_the_video_stream(self):
        cmd = self.command(video(), remux=True)
        self.assertEqual(option(cmd, "-c:v"), "copy")
        self.assertEqual(option(cmd, "-c:a"), "copy")  # AAC already
        self.assertNotIn("-vf", cmd)
        self.assertNotIn("-r", cmd)
        self.assertEqual(cmd[-3:], ["-f", "mp4", "/s/plex.mp4.part"])
        self.assertIn("+faststart", cmd)
        self.assertEqual(cmd[cmd.index("-map"):cmd.index("-map") + 4], ["-map", "0:0", "-map", "0:a:0?"])

    def test_encode(self):
        cmd = self.command(samples.H264_EXPORT_NO_AUDIO)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(option(cmd, "-c:v"), "libx264")
        self.assertEqual(option(cmd, "-preset"), "slow")
        self.assertEqual(option(cmd, "-crf"), "18")
        self.assertEqual(option(cmd, "-vf"), "format=yuv420p")
        self.assertEqual(option(cmd, "-fps_mode"), "cfr")
        self.assertEqual(option(cmd, "-r"), "30000/1001")
        # No audio track: AAC is asked for, and "0:a:0?" maps nothing.
        self.assertEqual(option(cmd, "-c:a"), "aac")
        self.assertEqual(option(cmd, "-progress"), "pipe:1")

    def test_audio_that_isnt_aac_is_converted(self):
        data = video()
        data["streams"][1]["codec_name"] = "pcm_s16le"
        cmd = self.command(data)
        self.assertEqual(option(cmd, "-c:a"), "aac")
        self.assertEqual(option(cmd, "-b:a"), "256k")
        self.assertNotIn("-ac", cmd)  # keeps the channel layout

    def test_hdr_is_tone_mapped(self):
        vf = option(self.command(samples.IPHONE_HDR_PORTRAIT), "-vf")
        self.assertTrue(vf.startswith("zscale=tin=arib-std-b67:pin=bt2020:min=bt2020nc:t=linear"), vf)
        self.assertIn("tonemap=tonemap=hable", vf)
        self.assertTrue(vf.endswith("zscale=t=bt709:m=bt709:r=tv,format=yuv420p"), vf)

    @override_settings(VIDEO_PIPELINE_PLEX_HDR="keep")
    def test_hdr_kept(self):
        cmd = self.command(samples.IPHONE_HDR_PORTRAIT)
        self.assertEqual(option(cmd, "-c:v"), "libx265")
        self.assertEqual(option(cmd, "-color_trc"), "arib-std-b67")
        self.assertEqual(option(cmd, "-vf"), "format=yuv420p10le")

    @override_settings(VIDEO_PIPELINE_PROFILES={"plex": "-c:v h264_nvenc -preset p6 -cq 19", "web": ""})
    def test_the_encoder_is_a_setting(self):
        cmd = self.command(video())
        self.assertEqual(option(cmd, "-c:v"), "h264_nvenc")
        self.assertEqual(option(cmd, "-cq"), "19")

    def test_odd_sizes_lose_a_row(self):
        vf = option(self.command(video(width=1919, height=1080)), "-vf")
        self.assertTrue(vf.startswith("crop=trunc(iw/2)*2:trunc(ih/2)*2,"), vf)

    def test_interlaced_is_deinterlaced(self):
        self.assertIn("bwdif=mode=send_frame", option(self.command(video(field_order="tt")), "-vf"))

    def test_ffmpeg_before_5_1(self):
        cmd = self.command(video(), caps={"fps_mode": False})
        self.assertNotIn("-fps_mode", cmd)
        self.assertEqual(option(cmd, "-vsync"), "cfr")

    def test_cover_art_is_skipped(self):
        data = copy.deepcopy(samples.AUDIO_WITH_COVER_ART)
        data["streams"].insert(0, {"index": 0, "codec_type": "video", "codec_name": "mjpeg",
                                   "disposition": {"attached_pic": 1}})
        data["streams"].append({"index": 2, "codec_type": "video", "codec_name": "h264", "width": 640,
                                "height": 480, "avg_frame_rate": "30/1", "disposition": {"attached_pic": 0}})
        self.assertIn("0:2", self.command(data))


@override_settings(VIDEO_PIPELINE_FFMPEG="ffmpeg")
class WebCommandTests(SimpleTestCase):
    def command(self, data, size=(1920, 1080)):
        return encode.web_command(data, "/s/original.mov", "/s/web.mp4.part", encode.target_rate(data), size, CAPS)

    def test_web(self):
        cmd = self.command(video())
        self.assertEqual(option(cmd, "-preset"), "medium")
        self.assertEqual(option(cmd, "-crf"), "22")
        self.assertEqual(option(cmd, "-vf"), "scale=1920:1080,setsar=1,format=yuv420p")
        self.assertEqual((option(cmd, "-maxrate"), option(cmd, "-bufsize")), ("8M", "16M"))
        self.assertEqual((option(cmd, "-c:a"), option(cmd, "-b:a"), option(cmd, "-ac")), ("aac", "160k", "2"))
        self.assertEqual(option(cmd, "-r"), "30")
        self.assertIn("+faststart", cmd)

    def test_the_web_copy_carries_no_tags(self):
        cmd = self.command(video())
        self.assertEqual(option(cmd, "-map_metadata"), "-1")
        self.assertEqual(option(cmd, "-map_chapters"), "-1")

    def test_more_bitrate_above_30_fps(self):
        cmd = self.command(video(avg_frame_rate="60000/1001"))
        self.assertEqual((option(cmd, "-maxrate"), option(cmd, "-bufsize")), ("12M", "24M"))
        self.assertEqual(option(cmd, "-r"), "60000/1001")

    def test_hdr_is_scaled_then_tone_mapped(self):
        vf = option(self.command(samples.IPHONE_HDR_PORTRAIT, (1080, 1920)), "-vf")
        self.assertTrue(vf.startswith("scale=1080:1920,zscale=tin=arib-std-b67"), vf)
        self.assertTrue(vf.endswith("setsar=1,format=yuv420p"), vf)


class ProgressTests(SimpleTestCase):
    def test_reads_blocks(self):
        state = {}
        lines = ["frame=60", "out_time_us=1933333", "out_time_ms=1933333", "speed=13.7x", "progress=continue"]
        ends = [encode.parse_progress(line, state) for line in lines]
        self.assertEqual(ends, [False, False, False, False, True])
        self.assertAlmostEqual(state["out_time"], 1.933333)
        self.assertEqual(state["speed"], 13.7)

    def test_ignores_what_it_cant_read(self):
        state = {}
        encode.parse_progress("out_time_us=N/A", state)
        encode.parse_progress("speed=N/A", state)
        encode.parse_progress("garbage", state)
        self.assertEqual(state, {})


class CapabilityTests(SimpleTestCase):
    def test_parse_version(self):
        self.assertEqual(encode.parse_version("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023"), (6, 1))
        self.assertEqual(encode.parse_version("ffmpeg version 4.4.2-0ubuntu0.22.04.1 Copyright"), (4, 4))
        self.assertEqual(encode.parse_version("ffmpeg version n5.0.1 Copyright"), (5, 0))
        self.assertIsNone(encode.parse_version("ffmpeg version 2025-08-07-git-fa458c7243-full_build-www.gyan.dev"))

    def fake_run(self, version, filters="zscale tonemap bwdif", encoders="libx264"):
        outputs = {
            "-version": f"ffmpeg version {version} Copyright (c) 2000-2023\nbuilt with gcc\n",
            "-filters": "".join(f" .S {name}  V->V  something\n" for name in filters.split()),
            "-encoders": "".join(f" V....D {name}  something\n" for name in encoders.split()),
        }

        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=outputs[cmd[-1]], stderr="")
        return run

    def test_capabilities(self):
        with mock.patch("video_pipeline.encode.subprocess.run", self.fake_run("6.1.1-3ubuntu5")):
            caps = encode.capabilities()
        self.assertEqual(caps, {"version": "6.1.1-3ubuntu5", "fps_mode": True, "missing": []})

    def test_old_ffmpeg_without_zscale(self):
        with mock.patch("video_pipeline.encode.subprocess.run",
                        self.fake_run("4.4.2-0ubuntu0.22.04.1", filters="tonemap bwdif")):
            caps = encode.capabilities()
        self.assertFalse(caps["fps_mode"])
        self.assertEqual(caps["missing"], ["zscale"])

    def test_no_ffmpeg(self):
        with mock.patch("video_pipeline.encode.subprocess.run", side_effect=FileNotFoundError("not found")):
            caps = encode.capabilities()
        self.assertIn("error", caps)
