"""Script links carry a fingerprint of the file, so a browser never runs an
old script against a newer page after a deploy."""
import hashlib
import re
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from video_pipeline.templatetags.video_pipeline_tags import static_versioned
from video_pipeline.tests import samples
from video_pipeline.tests.base import StagingMixin, make_user

TEMPLATES = Path(__file__).resolve().parent.parent / "templates" / "video_pipeline"


class StaticVersionedTests(SimpleTestCase):
    def test_a_fingerprint_of_the_file(self):
        found = finders.find("video_pipeline/details.js")
        digest = hashlib.sha256(Path(found).read_bytes()).hexdigest()[:12]
        self.assertEqual(static_versioned("video_pipeline/details.js"), f"/static/video_pipeline/details.js?v={digest}")

    def test_a_changed_file_gets_a_new_one(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        script = tmp / "page.js"
        with mock.patch.object(finders, "find", return_value=str(script)):
            script.write_text("var a = 1;")
            before = static_versioned("video_pipeline/page.js")
            script.write_text("var a = 'changed';")
            after = static_versioned("video_pipeline/page.js")
        self.assertNotEqual(before, after)
        self.assertTrue(after.startswith("/static/video_pipeline/page.js?v="))

    def test_a_file_it_cant_find_gets_a_plain_link(self):
        self.assertEqual(static_versioned("video_pipeline/missing.js"), "/static/video_pipeline/missing.js")

    def test_every_script_of_the_app_uses_it(self):
        for template in TEMPLATES.glob("*.html"):
            plain = re.findall(r"\{% static '([^']+\.js)' %\}", template.read_text(encoding="utf-8"))
            self.assertEqual(plain, [], template.name)


class PagesTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def test_pages_link_the_scripts_with_it(self):
        self.assertContains(self.client.get(reverse("video_pipeline:index")), "/static/video_pipeline/videos.js?v=")
        job = self.make_job(self.user, state="editing", probe=samples.H264_EXPORT_NO_AUDIO)
        page = self.client.get(reverse("video_pipeline:details", args=[job.id]))
        self.assertContains(page, "/static/video_pipeline/videos.js?v=")
        self.assertContains(page, "/static/video_pipeline/details.js?v=")
