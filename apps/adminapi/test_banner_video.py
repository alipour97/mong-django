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

    def test_upload_endpoint_returns_immediately_and_queues_video_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp, MEDIA_URL="/media/"):
                with patch("apps.adminapi.uploads.queue_video_processing") as queue_mock:
                    uploaded = SimpleUploadedFile("hero.mp4", b"fake-mp4-bytes", content_type="video/mp4")
                    res = self.admin_client.post(
                        "/api/admin/v1/FileMedia/UploadFile", {"file": uploaded}, format="multipart"
                    )
                self.assertEqual(res.status_code, 200, res.data)
                data = res.data["data"]["result"]
                self.assertTrue(data["isVideo"])
                self.assertEqual(data["format"], "mp4")
                self.assertEqual(data["processingStatus"], "processing")
                self.assertTrue(FileMedia.objects.filter(pk=data["id"]).exists())
                queue_mock.assert_called_once()

                status_res = self.admin_client.get(f"/api/admin/v1/FileMedia/ProcessingStatus/{data['id']}")
                self.assertEqual(status_res.status_code, 200)
                self.assertEqual(status_res.data["data"]["result"]["id"], data["id"])

    def test_background_video_job_updates_media_and_banner_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "uploads" / "2026" / "12" / "sample.mov"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"mov-bytes")
            old_url = "/media/uploads/2026/12/sample.mov"
            new_url = "/media/uploads/2026/12/sample.mp4"
            fm = FileMedia.objects.create(file_name="sample.mov", url=old_url, format_id=self.mp4_fmt.id, size=9)
            banner = Banner.objects.create(media_url=old_url, link="/", is_active=True, is_banner=True)

            with override_settings(MEDIA_ROOT=tmp, MEDIA_URL="/media/"):
                with patch("apps.adminapi.uploads.get_ffmpeg_binary", return_value="/usr/bin/ffmpeg"), \
                     patch("apps.adminapi.uploads._probe_video", return_value=("hevc", "yuv420p")), \
                     patch("apps.adminapi.uploads.subprocess.run") as run_mock:
                    from apps.adminapi.uploads import _process_video_job, read_video_status

                    def fake_ffmpeg(cmd, **_kwargs):
                        Path(cmd[-1]).write_bytes(b"mp4-optimized")

                    run_mock.side_effect = fake_ffmpeg
                    _process_video_job(fm.pk, video, old_url)

                    # Verify ffmpeg was limited to 1 thread so web server stays responsive
                    first_cmd = run_mock.call_args_list[0].args[0]
                    self.assertIn("-threads", first_cmd)
                    self.assertIn("1", first_cmd)

                    status = read_video_status(fm.pk)
                    self.assertIsNotNone(status)
                    self.assertEqual(status["state"], "done")
                    self.assertEqual(status["url"], new_url)
                    self.assertTrue(status["posterUrl"].endswith("sample_poster.webp"))

            fm.refresh_from_db()
            banner.refresh_from_db()
            self.assertEqual(fm.url, new_url)
            self.assertEqual(fm.size, len(b"mp4-optimized"))
            self.assertEqual(banner.media_url, new_url)

    def test_already_h264_mp4_uses_fast_remux_without_reencoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "ready.mp4"
            video.write_bytes(b"mp4-bytes")
            with patch("apps.adminapi.uploads.get_ffmpeg_binary", return_value="/usr/bin/ffmpeg"), \
                 patch("apps.adminapi.uploads._probe_video", return_value=("h264", "yuv420p")), \
                 patch("apps.adminapi.uploads.subprocess.run") as run_mock, \
                 patch("apps.adminapi.uploads.make_video_variants"):
                from apps.adminapi.uploads import optimize_video

                def fake_remux(cmd, **_kwargs):
                    Path(cmd[-1]).write_bytes(b"mp4-faststart")

                run_mock.side_effect = fake_remux
                out, ok = optimize_video(video)
                self.assertTrue(ok)
                self.assertEqual(out, video)
                cmd = run_mock.call_args_list[0].args[0]
                self.assertIn("-c", cmd)
                self.assertIn("copy", cmd)
                self.assertNotIn("libx264", cmd)

    def test_media_route_serves_video_with_range_and_poster_when_debug_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "uploads" / "2026" / "12"
            media_dir.mkdir(parents=True)
            (media_dir / "clip.mp4").write_bytes(b"0123456789abcdef")
            (media_dir / "clip_poster.webp").write_bytes(b"RIFFwebp")

            with override_settings(DEBUG=False, MEDIA_ROOT=tmp, MEDIA_URL="/media/"):
                whole = self.anon.get("/media/uploads/2026/12/clip.mp4")
                self.assertEqual(whole.status_code, 200)
                self.assertEqual(whole.content, b"0123456789abcdef")
                self.assertEqual(whole["Accept-Ranges"], "bytes")

                partial = self.anon.get("/media/uploads/2026/12/clip.mp4", HTTP_RANGE="bytes=0-3")
                self.assertEqual(partial.status_code, 206)
                self.assertEqual(partial.content, b"0123")
                self.assertEqual(partial["Content-Range"], "bytes 0-3/16")

                poster = self.anon.get("/media/uploads/2026/12/clip_poster.webp")
                self.assertEqual(poster.status_code, 200)

                traversal = self.anon.get("/media/../../etc/passwd")
                self.assertEqual(traversal.status_code, 404)

                hidden = self.anon.get("/media/uploads/.status/123.json")
                self.assertEqual(hidden.status_code, 404)
