"""Where and when a video was taken: ISO 6709 GPS, and the date candidates."""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.test import SimpleTestCase

from video_pipeline import extract

UPLOADED = datetime(2026, 12, 21, 18, 0, tzinfo=dt_timezone.utc)


def data(format_tags=None, stream_tags=None):
    return {
        "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "tags": stream_tags or {}}],
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "tags": format_tags or {}},
    }


IPHONE_TAGS = {
    "creation_time": "2026-12-20T04:30:12.000000Z",
    "com.apple.quicktime.location.ISO6709": "+35.7796-078.6382+095.000/",
    "com.apple.quicktime.make": "Apple",
    "com.apple.quicktime.creationdate": "2026-12-19T23:30:12-0500",
}
PIXEL_TAGS = {
    "creation_time": "2026-12-19T20:30:12.000000Z",
    "location": "+35.7796-078.6382/",
    "location-eng": "+35.7796-078.6382/",
}


class Iso6709Tests(SimpleTestCase):
    def test_forms(self):
        expected = (Decimal("35.779600"), Decimal("-78.638200"))
        for text in ("+35.7796-078.6382+095.000/", "+35.7796-078.6382/", "+35.7796-078.6382",
                     "+3546.776-07838.292/",          # degrees and minutes
                     "+354646.56-0783817.52/",        # degrees, minutes and seconds
                     "+35.7796-078.6382+095.000CRSWGS_84/"):
            self.assertEqual(extract.parse_iso6709(text), expected, text)

    def test_southern_and_eastern(self):
        self.assertEqual(extract.parse_iso6709("-33.8688+151.2093/"), (Decimal("-33.868800"), Decimal("151.209300")))

    def test_not_a_position(self):
        for text in ("", None, "35.7796,-78.6382", "+95.0000-078.0000/", "+35.0000-190.0000/",
                     "+00.0000+000.0000/", "+357-0786/", "nonsense"):
            self.assertIsNone(extract.parse_iso6709(text), text)


class GpsTests(SimpleTestCase):
    def test_iphone(self):
        self.assertEqual(extract.gps(data(IPHONE_TAGS)),
                         {"lat": "35.779600", "lon": "-78.638200", "source": "the iPhone's location"})

    def test_android(self):
        self.assertEqual(extract.gps(data(PIXEL_TAGS))["source"], "the phone's location")
        self.assertEqual(extract.gps(data({"location-eng": "+35.0-078.0/"}))["lat"], "35.000000")

    def test_on_the_stream(self):
        self.assertEqual(extract.gps(data(stream_tags={"location": "+35.0-078.0/"}))["lon"], "-78.000000")

    def test_none(self):
        self.assertIsNone(extract.gps(data({"creation_time": "2026-12-19T20:30:12Z"})))
        self.assertIsNone(extract.gps({"streams": [], "format": {}}))


class DateTests(SimpleTestCase):
    def dates(self, tags=None, filename="clip.mov", uploaded=UPLOADED):
        return [(c["date"], c["source"], c["export"]) for c in extract.dates(data(tags), filename, uploaded)]

    def test_iphone_keeps_its_own_local_date(self):
        # 23:30 on the 19th in New York is the 20th in UTC. The creation time
        # converts to the same day, so it isn't offered twice.
        self.assertEqual(self.dates(IPHONE_TAGS), [("2026-12-19", "the iPhone's creation date", False)])

    def test_creation_time_is_converted_from_utc(self):
        self.assertEqual(self.dates({"creation_time": "2026-12-20T03:30:00.000000Z"}),
                         [("2026-12-19", "the file's creation time", False)])

    def test_filename_patterns(self):
        cases = {
            "PXL_20261219_153012345.mp4": "2026-12-19",
            "VID_20261205_101010.mp4": "2026-12-05",
            "20261219_153012.mp4": "2026-12-19",
            "VID-20261219-WA0001.mp4": "2026-12-19",
            "Screen Recording 2026-12-19 at 10.00.00.mov": "2026-12-19",
            "PXL_20261219_153012345_Beach_edited.MP4": "2026-12-19",
        }
        for filename, expected in cases.items():
            self.assertEqual(self.dates(filename=filename), [(expected, "the filename", False)], filename)

    def test_filenames_without_a_date(self):
        for filename in ("IMG_1234.MOV", "20261345_000000.mp4", "clip12345678901.mp4", "Beach day.mov"):
            self.assertEqual(self.dates(filename=filename), [], filename)

    def test_preference_order(self):
        tags = {"com.apple.quicktime.creationdate": "2026-12-01T10:00:00-0500",
                "creation_time": "2026-11-02T15:00:00Z"}
        self.assertEqual([d for d, *_ in self.dates(tags, "VID_20261115_101010.mp4")],
                         ["2026-12-01", "2026-11-15", "2026-11-02"])

    def test_a_creation_time_near_the_upload_is_probably_the_export(self):
        tags = {"creation_time": (UPLOADED - timedelta(hours=2)).isoformat()}
        self.assertEqual(self.dates(tags), [("2026-12-21", "the file's creation time", True)])
        detected = extract.detect(data(tags), "PXL_20261101_101010.mp4", UPLOADED)
        self.assertEqual(extract.preselected_date(detected)["date"], "2026-11-01")
        self.assertIsNone(extract.preselected_date(extract.detect(data(tags), "clip.mov", UPLOADED)))

    def test_dates_after_the_upload_are_ignored(self):
        self.assertEqual(self.dates({"creation_time": "2030-01-01T00:00:00Z"}), [])
        self.assertEqual(self.dates(filename="VID_20270105_101010.mp4"), [])

    def test_unreadable_tags(self):
        self.assertEqual(self.dates({"creation_time": "yesterday", "com.apple.quicktime.creationdate": ""}), [])

    def test_preselected_date(self):
        self.assertIsNone(extract.preselected_date(None))
        self.assertIsNone(extract.preselected_date({}))
