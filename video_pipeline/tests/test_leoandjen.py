"""Casa's client for leoandjen's pipeline API, against httpx.MockTransport."""
import tempfile
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

import httpx
from django.test import SimpleTestCase, override_settings

from video_pipeline import leoandjen
from video_pipeline.models import VideoJob

TOKEN = "casa-test-token"


@override_settings(LEOANDJEN_VIDEOS_API_URL="https://leoandjen.test/videos/api/", LEOANDJEN_VIDEOS_API_TOKEN=TOKEN)
class ClientTestCase(SimpleTestCase):
    def setUp(self):
        leoandjen.clear_cache()
        self.addCleanup(leoandjen.clear_cache)
        self.requests = []

    def serve(self, handler):
        def recorded(request):
            self.requests.append(request)
            return handler(request)
        patch = mock.patch.object(leoandjen, "transport", httpx.MockTransport(recorded))
        patch.start()
        self.addCleanup(patch.stop)


class SetupTests(ClientTestCase):
    @override_settings(LEOANDJEN_VIDEOS_API_TOKEN="")
    def test_without_a_token(self):
        self.assertEqual(leoandjen.options(), {"connected": False, "error": "", "albums": [], "tags": [], "locations": []})
        with self.assertRaisesMessage(leoandjen.LeoandjenError, "LEOANDJEN_VIDEOS_API_TOKEN isn't set"):
            leoandjen.check()

    @override_settings(LEOANDJEN_VIDEOS_API_URL="http://leoandjen.test/videos/api/")
    def test_never_sends_the_token_in_the_clear(self):
        self.serve(lambda request: httpx.Response(200, json={}))
        with self.assertRaisesMessage(leoandjen.LeoandjenError, "must be https://"):
            leoandjen.find(uuid.uuid4())
        self.assertEqual(self.requests, [])

    @override_settings(LEOANDJEN_VIDEOS_API_URL="http://127.0.0.1:8001/videos/api/")
    def test_except_to_this_machine(self):
        self.serve(lambda request: httpx.Response(404, json={"error": "No video"}))
        self.assertIsNone(leoandjen.find(uuid.uuid4()))
        self.assertEqual(str(self.requests[0].url.host), "127.0.0.1")

    def test_sends_the_token(self):
        self.serve(lambda request: httpx.Response(200, json={"albums": [], "tags": [], "locations": []}))
        leoandjen.check()
        self.assertEqual(self.requests[0].headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(str(self.requests[0].url), "https://leoandjen.test/videos/api/options/")


class OptionsTests(ClientTestCase):
    DATA = {"albums": [{"id": 3, "name": "Christmas"}], "tags": [{"id": 7, "name": "Family"}],
            "locations": [{"name": "Our house", "label": "Home", "lat": "35.780327", "lon": "-78.628655"}]}

    def test_options_are_cached_for_a_minute(self):
        self.serve(lambda request: httpx.Response(200, json=self.DATA))
        first = leoandjen.options()
        self.assertEqual(first, {"connected": True, "error": "", **self.DATA})
        self.assertEqual(leoandjen.options(), first)
        self.assertEqual(len(self.requests), 1)

    def test_problems_dont_raise(self):
        for response in (httpx.Response(401, json={"error": "A valid bearer token is required."}),
                         httpx.Response(500, text="oops"), httpx.Response(200, text="not json")):
            leoandjen.clear_cache()
            self.serve(lambda request, response=response: response)
            with self.assertLogs("video_pipeline.leoandjen", "WARNING"):
                result = leoandjen.options()
            self.assertFalse(result["connected"])
            self.assertTrue(result["error"])
            if response.status_code == 401:
                self.assertIn("401: A valid bearer token is required.", result["error"])

    def test_unreachable(self):
        def down(request):
            raise httpx.ConnectError("connection refused")
        self.serve(down)
        with self.assertLogs("video_pipeline.leoandjen", "WARNING"):
            result = leoandjen.options()
        self.assertIn("Couldn't reach leoandjen", result["error"])


class FindTests(ClientTestCase):
    def test_find(self):
        job = uuid.uuid4()
        self.serve(lambda request: httpx.Response(200, json={"id": 12, "url": "https://leoandjen.test/v/12/"}))
        self.assertEqual(leoandjen.find(job), {"id": 12, "url": "https://leoandjen.test/v/12/"})
        self.assertEqual(self.requests[0].url.params["pipeline_job"], str(job))

    def test_errors(self):
        self.serve(lambda request: httpx.Response(503, json={"error": "The pipeline API isn't set up"}))
        with self.assertRaisesMessage(leoandjen.LeoandjenError, "503: The pipeline API isn't set up"):
            leoandjen.find(uuid.uuid4())

    def test_timeout(self):
        def slow(request):
            raise httpx.ReadTimeout("slow")
        self.serve(slow)
        with self.assertRaisesMessage(leoandjen.LeoandjenError, "didn't answer in time"):
            leoandjen.find(uuid.uuid4())


class CreateTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        folder = Path(tempfile.mkdtemp(prefix="vp-client-"))
        self.addCleanup(__import__("shutil").rmtree, folder, True)
        self.video, self.poster = folder / "web.mp4", folder / "poster.jpg"
        self.video.write_bytes(b"video bytes " * 1000)
        self.poster.write_bytes(b"\xff\xd8 poster")
        self.job = VideoJob(
            id=uuid.uuid4(), name="Beach day", date_shot=date(2026, 12, 19), description="Windy.",
            lat=Decimal("35.779600"), lon=Decimal("-78.638200"), album_ids=[3], tag_ids=[], base_name="Beach Day",
            new_album_names=["Ski trip"], new_tag_names=["Snow", "Wind"], original_filename="IMG_1.MOV", size=1)

    def test_create(self):
        self.serve(lambda request: httpx.Response(201, json={"id": 12, "url": "https://leoandjen.test/v/12/"}))
        reads = []

        class Counting:
            def __init__(self, file):
                self._file = file

            def read(self, size=-1):
                block = self._file.read(size)
                reads.append(len(block))
                return block

            def __getattr__(self, name):
                return getattr(self._file, name)

        self.assertEqual(leoandjen.create(self.job, self.video, self.poster, reader=Counting),
                         {"id": 12, "url": "https://leoandjen.test/v/12/"})
        request = self.requests[0]
        self.assertEqual((request.method, str(request.url)), ("POST", "https://leoandjen.test/videos/api/videos/"))
        # A known length, not a chunked upload, which some proxies refuse.
        self.assertIn("content-length", request.headers)
        body = request.content
        for expected in (b'name="pipeline_job"\r\n\r\n' + str(self.job.id).encode(),
                         b'name="name"\r\n\r\nBeach day', b'name="date_shot"\r\n\r\n2026-12-19',
                         b'name="coordinates"\r\n\r\n35.779600, -78.638200', b'name="album"\r\n\r\n3',
                         b'name="new_albums"\r\n\r\nSki trip', b'name="new_tags"\r\n\r\nSnow',
                         b'name="new_tags"\r\n\r\nWind', b'filename="Beach Day_web.mp4"',
                         b'filename="Beach Day_web.jpg"', b"video bytes " * 1000, b"\xff\xd8 poster"):
            self.assertIn(expected, body)
        self.assertEqual(sum(reads), len(b"video bytes " * 1000) + len(b"\xff\xd8 poster"))

    def test_the_workers_progress_reader_keeps_a_known_length(self):
        from video_pipeline.publish import ProgressReader
        self.serve(lambda request: httpx.Response(201, json={"id": 1, "url": "u"}))
        ticks = []
        publisher = mock.Mock(tick=lambda detail=None: ticks.append(detail))
        self.video.write_bytes(b"x" * (3 * 1024 * 1024))
        leoandjen.create(self.job, self.video, self.poster, reader=lambda f: ProgressReader(f, publisher))
        self.assertIn("content-length", self.requests[0].headers)
        self.assertNotIn("transfer-encoding", self.requests[0].headers)
        self.assertTrue(any("Uploading web.mp4" in (t or "") for t in ticks), ticks)

    def test_already_published_is_success(self):
        self.serve(lambda request: httpx.Response(409, json={"id": 12, "url": "u", "error": "already"}))
        self.assertEqual(leoandjen.create(self.job, self.video, self.poster), {"id": 12, "url": "u"})

    def test_rejected(self):
        self.serve(lambda request: httpx.Response(400, json={"errors": {"album": ["Select a valid choice."]}}))
        with self.assertRaises(leoandjen.Rejected) as caught:
            leoandjen.create(self.job, self.video, self.poster)
        self.assertEqual(caught.exception.errors, {"album": ["Select a valid choice."]})

    def test_server_errors_are_worth_retrying(self):
        self.serve(lambda request: httpx.Response(502, text="Bad gateway"))
        with self.assertRaises(leoandjen.LeoandjenError) as caught:
            leoandjen.create(self.job, self.video, self.poster)
        self.assertNotIsInstance(caught.exception, leoandjen.Rejected)

    def test_no_coordinates(self):
        self.serve(lambda request: httpx.Response(201, json={"id": 1, "url": "u"}))
        self.job.lat = self.job.lon = None
        leoandjen.create(self.job, self.video, self.poster)
        self.assertIn(b'name="coordinates"\r\n\r\n\r\n', self.requests[0].content)
