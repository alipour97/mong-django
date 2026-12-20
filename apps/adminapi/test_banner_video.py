import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.adminapi.models import AdminRole, AdminUser
from apps.website.media import is_video_url, mobile_video_url, video_poster_url
from apps.website.models import Banner, FileFormat, FileMedia


class BannerVideoTests(TestCase):
    def setUp(self):
        role = AdminRole.objects.create(pk=902, title="Banner Admin", role_type=AdminRole.Type.ADMIN)
        self.admin = AdminUser.objects.create(username="banner_mgr", cellphone="09120003333", role=role)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.anon = APIClient()
        self.mp4_fmt, _ = FileFormat.objects.get_or_create(
            extension="mp4", defaults={"type": "Video", "mime_type": "video/mp4"}
        )

    def test_is_video_url_handles_extensions_and_queries(self):
        self.assertTrue(is_video_url("/media/uploads/2026/12/hero.mp4"))
        self.assertTrue(is_video_url("https://mong.ir/media/uploads/2026/12/hero.MOV?v=2"))
        self.assertTrue(is_video_url("https://mong.ir/media/uploads/2026/12/hero.webm"))
        self.assertFalse(is_video_url("/img/u/abcdef"))
        self.assertFalse(is_video_url("/media/uploads/2026/12/hero.webp"))

    def test_banner_dtos_include_is_video_poster_and_mobile_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "uploads" / "2026" / "12"
            media_dir.mkdir(parents=True)
            main_video = media_dir / "clip.mp4"
            poster = media_dir / "clip_poster.webp"
            mobile = media_dir / "clip_mobile.mp4"
            main_video.write_bytes(b"video")
            poster.write_bytes(b"poster")
            mobile.write_bytes(b"mobile")

            with override_settings(MEDIA_ROOT=tmp, MEDIA_URL="/media/"):
                b = Banner.objects.create(
                    media_url="/media/uploads/2026/12/clip.mp4",
                    link="/products-category/manto",
                    is_active=True,
                    is_banner=True,
                )
                self.assertEqual(video_poster_url(b.media_url), "/media/uploads/2026/12/clip_poster.webp")
                self.assertEqual(mobile_video_url(b.media_url), "/media/uploads/2026/12/clip_mobile.mp4")

                admin_res = self.admin_client.get(f"/api/admin/v1/Banner/GetBannerById?id={b.id}")
                self.assertEqual(admin_res.status_code, 200)
                dto = admin_res.data["data"]["result"]
                self.assertTrue(dto["isVideo"])
                self.assertTrue(dto["posterUrl"].endswith("clip_poster.webp"))

                web_res = self.anon.post(
                    "/api/v1/Category/GetSliderBannerSummaries", {"items": [b.id]}, format="json"
                )
                self.assertEqual(web_res.status_code, 200)
                web_banner = web_res.data["result"]["data"]["banners"][0]
                self.assertTrue(web_banner["isVideo"])
                self.assertTrue(web_banner["posterUrl"].endswith("/media/uploads/2026/12/clip_poster.webp"))
                self.assertTrue(web_banner["mobileMediaUrl"].endswith("/media/uploads/2026/12/clip_mobile.mp4"))

    def test_upload_endpoint_returns_is_video_and_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp, MEDIA_URL="/media/"):
                with patch("apps.adminapi.uploads.optimize_video", side_effect=lambda p: p):
                    uploaded = SimpleUploadedFile("hero.mp4", b"fake-mp4-bytes", content_type="video/mp4")
                    res = self.admin_client.post(
                        "/api/admin/v1/FileMedia/UploadFile", {"file": uploaded}, format="multipart"
                    )
                self.assertEqual(res.status_code, 200, res.data)
                data = res.data["data"]["result"]
                self.assertTrue(data["isVideo"])
                self.assertEqual(data["format"], "mp4")
                self.assertTrue(FileMedia.objects.filter(pk=data["id"]).exists())

    def test_optimize_video_runs_mobile_variant_in_background_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "sample.mov"
            video.write_bytes(b"mov")
            with patch("apps.adminapi.uploads.get_ffmpeg_binary", return_value="/usr/bin/ffmpeg"), \
                 patch("apps.adminapi.uploads.subprocess.run") as run_mock, \
                 patch("apps.adminapi.uploads.threading.Thread") as thread_mock:
                from apps.adminapi.uploads import optimize_video

                def create_tmp(cmd, **_kwargs):
                    Path(cmd[-1]).write_bytes(b"mp4")

                run_mock.side_effect = create_tmp
                out = optimize_video(video)
                self.assertEqual(out.suffix, ".mp4")
                self.assertTrue(out.exists())
                thread_mock.assert_called_once()
                thread_mock.return_value.start.assert_called_once()
