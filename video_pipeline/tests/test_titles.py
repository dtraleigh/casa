"""Page 1's optional title: kept at upload start, then page 2's Name and base
filename. And the base filename naming the archived original."""
import json
from datetime import date

from django.test import SimpleTestCase
from django.urls import reverse

from video_pipeline import details, folders
from video_pipeline.models import VideoJob
from video_pipeline.tests import samples
from video_pipeline.tests.test_details import DetailsTestCase
from video_pipeline.tests.test_upload import DATA, START_URL, UploadTestCase

State = VideoJob.State
LONG = "x" * 200


class UploadTitleTests(UploadTestCase):
    def start_with(self, title, filename="IMG_6169.MOV"):
        body = {"filename": filename, "size": len(DATA)}
        if title is not None:
            body["title"] = title
        return self.client.post(START_URL, json.dumps(body), content_type="application/json")

    def test_kept_trimmed(self):
        response = self.start_with("  Beach Day  ")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(VideoJob.objects.get().title, "Beach Day")

    def test_optional(self):
        for title in (None, "", "   "):
            VideoJob.objects.all().delete()
            self.assertEqual(self.start_with(title).status_code, 201, title)
            self.assertEqual(VideoJob.objects.get().title, "", title)

    def test_up_to_200_characters(self):
        self.assertEqual(self.start_with(LONG).status_code, 201)
        response = self.start_with(LONG + "x", filename="other.mov")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "The title can be at most 200 characters.")
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_must_be_text(self):
        response = self.start_with(12)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "The title must be text.")
        self.assertFalse(VideoJob.objects.exists())

    def test_picking_the_file_again_to_resume(self):
        self.start_with("Beach")
        job = VideoJob.objects.get()
        self.put(job.id, 0, DATA[:8])
        response = self.start_with("Beach Day")
        self.assertTrue(response.json()["resumed"])
        job.refresh_from_db()
        self.assertEqual(job.title, "Beach Day")
        # No title this time: the earlier one stays.
        self.start_with("")
        job.refresh_from_db()
        self.assertEqual(job.title, "Beach Day")
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_page_one(self):
        page = self.client.get(reverse("video_pipeline:index"))
        self.assertContains(page, 'id="vp-title" maxlength="200"')
        self.start_with("Beach Day")
        page = self.client.get(reverse("video_pipeline:index"))
        # The Unfinished list names it by its title, with the file beside it.
        self.assertContains(page, '<div class="fw-semibold text-break">Beach Day</div>')
        self.assertContains(page, "IMG_6169.MOV ·")


class DisplayNameTests(SimpleTestCase):
    def test_name_then_title_then_filename(self):
        job = VideoJob(original_filename="IMG_6169.MOV", size=1)
        self.assertEqual(job.display_name, "IMG_6169.MOV")
        job.title = "Beach Day"
        self.assertEqual(job.display_name, "Beach Day")
        job.name = "Beach day, windy"
        self.assertEqual(job.display_name, "Beach day, windy")


class TitledBaseTests(SimpleTestCase):
    def test_title_and_date(self):
        self.assertEqual(details.titled_base("Beach Day", date(2026, 12, 19)), "Beach Day - 2026-12-19")
        self.assertEqual(details.titled_base("Beach Day", "2026-12-19"), "Beach Day - 2026-12-19")

    def test_no_date_yet(self):
        self.assertEqual(details.titled_base("Beach Day", None), "Beach Day")
        self.assertEqual(details.titled_base("Beach Day", ""), "Beach Day")

    def test_made_safe_for_windows(self):
        self.assertEqual(details.titled_base('Beach: day/2 "best"?', "2026-12-19"), "Beach_ day_2 _best__ - 2026-12-19")

    def test_a_long_title_still_leaves_room_for_the_date(self):
        base = details.titled_base(LONG, "2026-12-19")
        self.assertEqual(len(base), 200)
        self.assertTrue(base.endswith("x - 2026-12-19"))
        self.assertEqual(details.titled_base(LONG, None), LONG)


class ArchiveFilenameTests(SimpleTestCase):
    def test_base_with_the_originals_extension(self):
        self.assertEqual(folders.archive_filename("Beach Day - 2026-12-19", "IMG_6169.MOV"), "Beach Day - 2026-12-19.MOV")
        self.assertEqual(folders.archive_filename("Mr. Smith", "00012.mts"), "Mr. Smith.mts")

    def test_without_a_base_it_keeps_the_originals_name(self):
        self.assertEqual(folders.archive_filename("", "IMG_6169.MOV"), "IMG_6169.MOV")


class DetailsWithTitleTests(DetailsTestCase):
    def test_name_exactly_and_base_with_the_date(self):
        job = self.editing(title='Beach Day: "windy"')
        response = self.client.get(self.url(job))
        values = response.context["values"]
        self.assertEqual(values["name"], 'Beach Day: "windy"')
        self.assertEqual(values["date_shot"], "2026-12-19")
        self.assertEqual(values["base_name"], "Beach Day_ _windy_ - 2026-12-19")
        self.assertContains(response, r"\\server\share\Archive\Beach Day_ _windy_ - 2026-12-19.mp4")
        self.assertContains(response, r"\\server\share\Archive\Beach Day_ _windy_ - 2026-12-19_n.mp4")
        self.assertContains(response, 'data-archive-extension=".mp4"')
        # For details.js, so the base follows Date taken.
        self.assertContains(response, 'data-vp-title-dated="Beach Day_ _windy_" data-vp-title-alone="Beach Day_ _windy_"')
        self.assertContains(response, "It follows Date taken until you change it.")

    def test_no_date_found(self):
        job = self.editing(filename="Edited master.mov", data=samples.H264_EXPORT_NO_AUDIO, title="Beach Day")
        values = self.client.get(self.url(job)).context["values"]
        self.assertEqual((values["name"], values["date_shot"], values["base_name"]), ("Beach Day", "", "Beach Day"))

    def test_a_long_title(self):
        job = self.editing(title=LONG)
        response = self.client.get(self.url(job))
        values = response.context["values"]
        self.assertEqual(values["name"], LONG)
        self.assertEqual(values["base_name"], "x" * 187 + " - 2026-12-19")
        self.assertContains(response, f'data-vp-title-dated="{"x" * 187}" data-vp-title-alone="{LONG}"')

    def test_saved_details_win(self):
        job = self.editing(title="Beach Day")
        response = self.post(job, name="Windy beach", base_name="Windy")
        self.assertEqual(response.status_code, 302)
        values = self.client.get(self.url(job)).context["values"]
        self.assertEqual((values["name"], values["base_name"]), ("Windy beach", "Windy"))

    def test_without_a_title_nothing_changes(self):
        response = self.client.get(self.url(self.editing()))
        self.assertEqual(response.context["values"]["base_name"], "PXL_20261219_153012345_Beach_Day")
        self.assertNotContains(response, "data-vp-title-dated")
        self.assertNotContains(response, "It follows Date taken")
        self.assertContains(response, r"\\server\share\Archive\PXL_20261219_153012345_Beach_Day.mp4")

    def test_not_once_the_files_are_moved(self):
        job = self.editing(title="Beach Day", name="Beach Day", base_name="Beach Day - 2026-12-19",
                           delivered={"archive": {"state": "done"}})
        response = self.client.get(self.url(job))
        self.assertContains(response, "readonly")
        self.assertNotContains(response, "data-vp-title-dated")
