"""The review page's map: a pin at the coordinates, only when there are some."""
from decimal import Decimal

from video_pipeline.tests.test_publish_pages import PagesTestCase

LEAFLET_JS = "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_CSS = "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css"


class ReviewMapTests(PagesTestCase):
    def test_a_pin_at_the_coordinates(self):
        job = self.ready(lat=Decimal("35.779600"), lon=Decimal("-78.638200"))
        response = self.client.get(self.url("review", job))
        self.assertContains(response, 'id="vp-map"')
        self.assertContains(response, 'data-lat="35.779600" data-lon="-78.638200"')
        self.assertContains(response, LEAFLET_CSS)
        self.assertContains(response, LEAFLET_JS)
        self.assertContains(response, 'integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo="')
        self.assertContains(response, "/static/video_pipeline/review.js?v=")

    def test_no_coordinates_no_map(self):
        response = self.client.get(self.url("review", self.ready()))
        self.assertContains(response, "<dt class=\"col-sm-3\">Coordinates</dt>")
        for absent in ('id="vp-map"', LEAFLET_CSS, LEAFLET_JS, "video_pipeline/review.js"):
            self.assertNotContains(response, absent)
