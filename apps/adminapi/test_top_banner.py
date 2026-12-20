from django.test import TestCase
from rest_framework.test import APIClient

from apps.adminapi.models import AdminRole, AdminUser
from apps.top_banner import MAX_TEXT_LENGTH, default_top_banner


class TopBannerApiTests(TestCase):
    def setUp(self):
        role = AdminRole.objects.create(pk=903, title="Top Banner Admin", role_type=AdminRole.Type.ADMIN)
        self.admin = AdminUser.objects.create(username="top_banner_mgr", cellphone="09120004444", role=role)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.anon = APIClient()

    def test_defaults_returned_for_admin_and_public(self):
        admin_res = self.admin_client.get("/api/admin/v1/Banner/GetTopBanner")
        self.assertEqual(admin_res.status_code, 200)
        self.assertEqual(admin_res.data["data"]["result"], default_top_banner())

        web_res = self.anon.get("/api/v1/Setting/GetTopBanner")
        self.assertEqual(web_res.status_code, 200)
        self.assertEqual(web_res["Cache-Control"], "no-store")
        self.assertEqual(web_res.data["result"]["data"]["result"], default_top_banner())

    def test_anonymous_cannot_read_or_update_admin_endpoint(self):
        self.assertEqual(self.anon.get("/api/admin/v1/Banner/GetTopBanner").status_code, 401)
        self.assertEqual(
            self.anon.post("/api/admin/v1/Banner/UpdateTopBanner", default_top_banner(), format="json").status_code,
            401,
        )

    def test_save_and_retrieve_independent_desktop_and_mobile_slots(self):
        payload = {
            "enabled": True,
            "desktop": {
                "left": {"enabled": True, "text": "ارسال رایگان"},
                "center": {"enabled": True, "text": "کالکشن جدید پاییز"},
                "right": {"enabled": False, "text": "  پشتیبانی ۲۴ ساعته  "},
            },
            "mobile": {
                "left": {"enabled": False, "text": "ارسال"},
                "center": {"enabled": True, "text": "تخفیف ویژه موبایل"},
                "right": {"enabled": False, "text": ""},
            },
        }
        save_res = self.admin_client.post("/api/admin/v1/Banner/UpdateTopBanner", payload, format="json")
        self.assertEqual(save_res.status_code, 200, save_res.data)
        saved = save_res.data["data"]["result"]
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["desktop"]["right"]["text"], "پشتیبانی ۲۴ ساعته")
        self.assertFalse(saved["desktop"]["right"]["enabled"])
        self.assertEqual(saved["mobile"]["center"]["text"], "تخفیف ویژه موبایل")

        web_res = self.anon.get("/api/v1/Setting/GetTopBanner")
        self.assertEqual(web_res.status_code, 200)
        self.assertEqual(web_res.data["result"]["data"]["result"], saved)

    def test_validation_rejects_invalid_payloads(self):
        bad_bool = default_top_banner()
        bad_bool["enabled"] = "yes"
        self.assertEqual(
            self.admin_client.post("/api/admin/v1/Banner/UpdateTopBanner", bad_bool, format="json").status_code,
            400,
        )

        too_long = default_top_banner()
        too_long["desktop"]["center"]["text"] = "آ" * (MAX_TEXT_LENGTH + 1)
        self.assertEqual(
            self.admin_client.post("/api/admin/v1/Banner/UpdateTopBanner", too_long, format="json").status_code,
            400,
        )

        missing_slot = default_top_banner()
        del missing_slot["mobile"]["left"]
        self.assertEqual(
            self.admin_client.post("/api/admin/v1/Banner/UpdateTopBanner", missing_slot, format="json").status_code,
            400,
        )
