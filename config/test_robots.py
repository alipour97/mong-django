from unittest.mock import patch

from django.test import SimpleTestCase


class RobotsAndNoIndexTests(SimpleTestCase):
    def test_robots_txt_allows_images_and_snappay_and_blocks_api(self):
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response["Content-Type"])
        body = response.content.decode("utf-8")
        self.assertIn("Allow: /img/", body)
        self.assertIn("Allow: /media/", body)
        self.assertIn("Allow: /cdn/", body)
        self.assertIn("Allow: /api/v1/snappay/", body)
        self.assertIn("Allow: /wp-json/", body)
        self.assertIn("Disallow: /api/", body)
        self.assertIn("Disallow: /django-admin/", body)
        self.assertNotIn("X-Robots-Tag", response)

    def test_api_endpoints_carry_noindex_header(self):
        with patch("config.urls.site_value", return_value="samian"):
            response = self.client.get("/api/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get("X-Robots-Tag"), "noindex, nofollow")

    def test_image_endpoints_do_not_carry_noindex_header(self):
        response = self.client.get("/img/nonexistent-key")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("X-Robots-Tag", response)
