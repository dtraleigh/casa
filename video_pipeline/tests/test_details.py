"""Page 2: its defaults, saving, the folder endpoints, and detection at Finish."""
import json
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from video_pipeline import details
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

State = VideoJob.State
FOLDERS_URL = reverse("video_pipeline:folders")
FOLDER_NEW_URL = reverse("video_pipeline:folder_new")

PIXEL = {
    "streams": samples.H264_EXPORT_NO_AUDIO["streams"],
    "format": {**samples.H264_EXPORT_NO_AUDIO["format"],
               "tags": {"creation_time": "2026-12-19T20:30:12.000000Z", "location": "+35.7796-078.6382/"}},
}

OPTIONS = {
    "connected": True, "error": "",
    "albums": [{"id": 3, "name": "Christmas"}, {"id": 4, "name": "Beach"}],
    "tags": [{"id": 7, "name": "Family"}],
    "locations": [{"label": "Home", "lat": "35.780327", "lon": "-78.628655"}],
}


class DetailsTestCase(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)
        (self.root / "2026" / "Christmas").mkdir(parents=True)
        (self.root / "Plex").mkdir()

    def editing(self, filename="PXL_20261219_153012345_Beach_Day.mp4", data=PIXEL, **fields):
        fields.setdefault("state", State.EDITING)
        return self.make_job(self.user, original_filename=filename, probe=data, **fields)

    def url(self, job):
        return reverse("video_pipeline:details", args=[job.id])

    def post(self, job, **overrides):
        data = {
            "name": "Beach day", "date_shot": "2026-12-19", "description": "Windy.",
            "albums": ["new:Christmas"], "tags": [], "coordinates": "35.7796, -78.6382",
            "archive_dir": "2026/Christmas", "plex_dir": "Plex", "base_name": "Beach Day",
        }
        data.update(overrides)
        return self.client.post(self.url(job), {k: v for k, v in data.items() if v is not None})


class DefaultsTests(DetailsTestCase):
    def test_first_visit(self):
        job = self.editing()
        response = self.client.get(self.url(job))
        values = response.context["values"]
        self.assertEqual(values["name"], "PXL 20261219 153012345 Beach Day")
        self.assertEqual(values["date_shot"], "2026-12-19")
        self.assertEqual(values["coordinates"], "35.779600, -78.638200")
        self.assertEqual(values["base_name"], "PXL_20261219_153012345_Beach_Day")
        self.assertEqual((values["archive_dir"], values["plex_dir"]), ("", ""))
        self.assertContains(response, "From the filename.")
        self.assertContains(response, "From the phone&#x27;s location, in the file.")
        self.assertContains(response, r"\\server\share\Archive\PXL_20261219_153012345_Beach_Day.mp4")
        self.assertContains(response, r"\\server\share\Archive\PXL_20261219_153012345_Beach_Day_n.mp4")
        self.assertContains(response, '<code data-vp-preview="web">PXL_20261219_153012345_Beach_Day_web.mp4</code>')
        self.assertContains(response, '<code data-vp-preview="poster">PXL_20261219_153012345_Beach_Day_web.jpg</code>')
        self.assertContains(response, "leoandjen's album and tag lists aren't connected yet")
        # Worked out on the way, for uploads finished before this page existed.
        job.refresh_from_db()
        self.assertEqual([d["date"] for d in job.detected["dates"]], ["2026-12-19"])

    def test_an_export_date_is_offered_but_not_picked(self):
        recent = {"streams": PIXEL["streams"], "format": {"tags": {"creation_time": timezone.now().isoformat()}}}
        job = self.editing(filename="Beach.mp4", data=recent)
        response = self.client.get(self.url(job))
        self.assertEqual(response.context["values"]["date_shot"], "")
        self.assertContains(response, "probably when it was exported")

    def test_nothing_found(self):
        job = self.editing(filename="Edited master.mov", data=samples.H264_EXPORT_NO_AUDIO)
        response = self.client.get(self.url(job))
        self.assertContains(response, "No date found in the file or its name")
        self.assertContains(response, "No GPS position in the file.")
        self.assertEqual(response.context["values"]["coordinates"], "")

    def published(self, minutes_ago, **fields):
        job = self.make_job(self.user, original_filename="earlier.mov", state=State.PUBLISHED, with_files=False,
                            name="Earlier", published_at=timezone.now() - timedelta(minutes=minutes_ago), **fields)
        return job

    def test_coordinates_from_a_video_published_within_the_hour(self):
        self.published(20, lat=Decimal("35.1"), lon=Decimal("-78.2"))
        response = self.client.get(self.url(self.editing(filename="clip.mov", data=samples.H264_EXPORT_NO_AUDIO)))
        self.assertEqual(response.context["values"]["coordinates"], "35.100000, -78.200000")
        self.assertContains(response, "From Earlier, published 20\xa0minutes ago.")

    def test_not_from_one_published_earlier(self):
        self.published(61, lat=Decimal("35.1"), lon=Decimal("-78.2"))
        response = self.client.get(self.url(self.editing(filename="clip.mov", data=samples.H264_EXPORT_NO_AUDIO)))
        self.assertEqual(response.context["values"]["coordinates"], "")

    def test_the_files_gps_wins(self):
        self.published(5, lat=Decimal("35.1"), lon=Decimal("-78.2"))
        response = self.client.get(self.url(self.editing()))
        self.assertEqual(response.context["values"]["coordinates"], "35.779600, -78.638200")

    def test_last_used_folders(self):
        self.published(60 * 24 * 3, archive_dir="2026/Christmas", plex_dir="Plex")
        response = self.client.get(self.url(self.editing()))
        values = response.context["values"]
        self.assertEqual((values["archive_dir"], values["plex_dir"]), ("2026/Christmas", "Plex"))
        self.assertContains(response, r"\\server\share\Archive\2026\Christmas")
        self.assertContains(response, "The folders Earlier went to.")

    def test_a_last_used_folder_that_is_gone(self):
        self.published(10, archive_dir="2025/Gone", plex_dir="Plex")
        values = self.client.get(self.url(self.editing())).context["values"]
        self.assertEqual((values["archive_dir"], values["plex_dir"]), ("", "Plex"))


class SaveTests(DetailsTestCase):
    def test_save(self):
        job = self.editing(last_activity_at=timezone.now() - timedelta(days=2))
        response = self.post(job, albums=["new:Christmas", "new: christmas ", "new:  Beach   Trip "],
                             tags=["new:Waves"], base_name="Beach: Day?")
        # Next: poster.
        self.assertRedirects(response, reverse("video_pipeline:poster", args=[job.id]), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual((job.name, job.date_shot, job.description), ("Beach day", date(2026, 12, 19), "Windy."))
        self.assertEqual((job.album_ids, job.new_album_names), ([], ["Christmas", "Beach Trip"]))
        self.assertEqual((job.tag_ids, job.new_tag_names), ([], ["Waves"]))
        self.assertEqual((job.lat, job.lon), (Decimal("35.779600"), Decimal("-78.638200")))
        self.assertEqual((job.archive_dir, job.plex_dir, job.base_name), ("2026/Christmas", "Plex", "Beach_ Day_"))
        self.assertEqual((job.state, job.stage), (State.EDITING, "needs a poster"))
        self.assertLess(timezone.now() - job.last_activity_at, timedelta(minutes=1))

    def test_the_saved_details_come_back(self):
        job = self.editing()
        self.post(job, albums=["new:Christmas"], coordinates="")
        response = self.client.get(self.url(job))
        self.assertContains(response, "Details saved.")
        self.assertContains(response, '<option value="new:Christmas" selected>Christmas</option>', html=True)
        values = response.context["values"]
        self.assertEqual((values["name"], values["coordinates"], values["archive_dir"]), ("Beach day", "", "2026/Christmas"))

    def test_0_0_means_no_location(self):
        job = self.editing()
        self.post(job, coordinates="0, 0")
        job.refresh_from_db()
        self.assertEqual((job.lat, job.lon), (None, None))

    def test_errors_save_nothing_and_keep_what_was_typed(self):
        job = self.editing()
        cases = [
            ({"albums": []}, "Pick at least one album, or type a new one."),
            ({"albums": ["new:" + "x" * 201]}, "at most 200 characters"),
            ({"coordinates": "35.7796"}, "Enter latitude, longitude"),
            ({"coordinates": "95, 10"}, "Latitude must be between -90 and 90."),
            ({"coordinates": "nan, 10"}, "must be numbers"),
            ({"date_shot": ""}, "This field is required."),
            ({"name": ""}, "This field is required."),
            ({"archive_dir": "../staging"}, "a folder under the archive root"),
            ({"plex_dir": "Gone"}, "doesn&#x27;t exist any more"),
        ]
        for overrides, message in cases:
            response = self.post(job, **{"name": "Typed name", **overrides})
            self.assertEqual(response.status_code, 200, overrides)
            self.assertContains(response, "Nothing was saved yet.", msg_prefix=str(overrides))
            self.assertContains(response, message, msg_prefix=str(overrides))
            job.refresh_from_db()
            self.assertEqual(job.name, "", overrides)
        response = self.post(job, name="Typed name", albums=[])
        self.assertContains(response, 'value="Typed name"')

    def test_only_while_waiting_for_details(self):
        for state, page in ((State.UPLOADING, reverse("video_pipeline:index")),
                            (State.CANCELED, reverse("video_pipeline:index"))):
            job = self.editing(state=state)
            response = self.post(job)
            self.assertRedirects(response, page, fetch_redirect_response=False)
            job.refresh_from_db()
            self.assertEqual(job.name, "", state)
        # After Publish, the status page.
        for state in (State.QUEUED, State.PUBLISHING, State.FAILED):
            job = self.editing(state=state)
            response = self.post(job)
            self.assertRedirects(response, reverse("video_pipeline:status", args=[job.id]), fetch_redirect_response=False)
            job.refresh_from_db()
            self.assertEqual(job.name, "", state)

    def test_canceled_from_another_tab_meanwhile(self):
        job = self.editing()
        original = details.save

        def cancel_first(job_id, data):
            VideoJob.objects.filter(pk=job_id).update(state=State.CANCELED)
            return original(job_id, data)

        with mock.patch.object(details, "save", cancel_first):
            response = self.post(job)
        self.assertRedirects(response, reverse("video_pipeline:index"), fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.name, "")


@mock.patch("video_pipeline.views.leoandjen.options", return_value=OPTIONS)
class ConnectedOptionsTests(DetailsTestCase):
    def test_lists_and_quick_locations(self, options):
        response = self.client.get(self.url(self.editing()))
        self.assertContains(response, '<option value="id:3">Christmas</option>', html=True)
        self.assertContains(response, '<option value="id:7">Family</option>', html=True)
        self.assertContains(response, 'data-vp-coords="35.780327, -78.628655">Home</button>')
        self.assertNotContains(response, "aren't connected yet")

    def test_a_new_name_that_exists_is_the_existing_one(self, options):
        job = self.editing()
        self.post(job, albums=["id:4", "new:christmas", "new:Ski trip"], tags=["new:FAMILY"])
        job.refresh_from_db()
        self.assertEqual((job.album_ids, job.new_album_names), ([4, 3], ["Ski trip"]))
        self.assertEqual((job.tag_ids, job.new_tag_names), ([7], []))
        page = self.client.get(self.url(job))
        self.assertContains(page, '<option value="id:4" selected>Beach</option>', html=True)
        self.assertContains(page, '<option value="new:Ski trip" selected>Ski trip</option>', html=True)

    def test_an_album_that_was_deleted(self, options):
        response = self.post(self.editing(), albums=["id:99"])
        self.assertContains(response, "isn&#x27;t in leoandjen any more")


class RootTests(DetailsTestCase):
    def test_an_unmounted_disk(self):
        job = self.editing()
        with override_settings(VIDEO_PIPELINE_REQUIRE_MOUNT=str(self.root)):
            response = self.client.get(self.url(job))
            self.assertContains(response, "isn&#x27;t mounted")
            self.assertContains(response, 'aria-expanded="false" disabled')
            response = self.post(job)
        self.assertContains(response, "Nothing was saved yet.")


class FolderEndpointTests(DetailsTestCase):
    def setUp(self):
        super().setUp()
        (self.root / "recovery-codes.txt").write_text("secret")

    def test_listing(self):
        response = self.client.get(FOLDERS_URL, {"path": "2026"})
        self.assertEqual(response.json()["folders"], [{"name": "Christmas", "path": "2026/Christmas"}])
        root = self.client.get(FOLDERS_URL)
        self.assertEqual([f["name"] for f in root.json()["folders"]], ["2026", "Plex"])
        self.assertNotContains(root, "recovery-codes")

    def test_bad_paths(self):
        for path in ("..", "../staging", "missing", "recovery-codes.txt"):
            response = self.client.get(FOLDERS_URL, {"path": path})
            self.assertEqual(response.status_code, 400, path)
            self.assertNotContains(response, "secret", status_code=400)

    def new(self, parent, name, client=None):
        return (client or self.client).post(FOLDER_NEW_URL, json.dumps({"parent": parent, "name": name}),
                                            content_type="application/json")

    def test_new_folder(self):
        with self.assertLogs("video_pipeline", "INFO"):
            response = self.new("2026", "Ski trip")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual((data["path"], data["folders"]), ("2026/Ski trip", []))
        self.assertEqual(data["crumbs"][-1], {"name": "Ski trip", "path": "2026/Ski trip"})
        self.assertTrue((self.root / "2026" / "Ski trip").is_dir())

    def test_new_folder_refused(self):
        for parent, name in (("2026", "christmas"), ("2026", "a:b"), ("..", "x"), ("2026", "")):
            response = self.new(parent, name)
            self.assertEqual(response.status_code, 400, name)
            self.assertIn("error", response.json())
        response = self.client.post(FOLDER_NEW_URL, "not json", content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(self.new("2026", "Sneaky", client=client).status_code, 403)
        self.assertFalse((self.root / "2026" / "Sneaky").exists())

    def test_staff_only(self):
        self.assertEqual(self.client.post(FOLDERS_URL).status_code, 405)
        self.assertEqual(self.client.get(FOLDER_NEW_URL).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(FOLDERS_URL).status_code, 403)
        self.client.force_login(make_user("guest", staff=False))
        self.assertEqual(self.client.get(FOLDERS_URL).status_code, 403)
        self.assertEqual(self.new("2026", "Guest").status_code, 403)
        self.assertFalse((self.root / "2026" / "Guest").exists())


class FinishDetectsTests(StagingMixin, TestCase):
    def test_finish_stores_the_date_and_gps(self):
        user = make_user()
        self.client.force_login(user)
        job = self.make_job(user, original_filename="clip.mp4", size=8, bytes_received=8)
        (self.staging / str(job.id) / "original.part").write_bytes(b"12345678")
        with mock.patch("video_pipeline.views_upload.probe.run_ffprobe", return_value=PIXEL):
            response = self.client.post(reverse("video_pipeline:finish", args=[job.id]))
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertEqual(job.detected["dates"][0]["date"], "2026-12-19")
        self.assertEqual(job.detected["gps"]["lat"], "35.779600")
