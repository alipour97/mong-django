from importlib import import_module
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import connection

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps import smsir
from apps.adminapi.models import AdminRole, AdminUser, SiteSettings
from apps.adminapi.tokens import issue
from apps.erp.connector import get_connector
from apps.payhub import service, snapppay, zarinpal
from apps.site_settings import unseal
from apps.storefront.fulfillment import tracking_url
from apps.website.models import ShippingCarrier


class SiteSettingsTests(TestCase):
    def setUp(self):
        admin = AdminUser.objects.create(username="manager", cellphone="09121234567")
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {issue(admin)['token']}")

    def save(self, section, changes):
        return self.api.patch(f"/api/admin/v1/SiteSettings/{section}", changes, format="json")

    def stored(self, section, key):
        return SiteSettings.objects.get(pk=section).values[key]

    def test_clarity_defaults_off_and_follows_the_panel_setting(self):
        SiteSettings.objects.create(pk="general", values={"ERP_WRITES_ENABLED": True})
        groups = self.api.get("/api/admin/v1/SiteSettings/general").json()["data"]["result"]
        field = next(field for group in groups for field in group["fields"] if field["key"] == "CLARITY_ENABLED")
        self.assertEqual(field["kind"], "boolean")
        self.assertIs(field["value"], False)

        public = APIClient()
        path = "/api/v1/Setting/GetAnalytics"
        response = public.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["data"], {"clarityEnabled": False})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.save("general", {"CLARITY_ENABLED": "true"}).status_code, 400)

        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.save("general", {"CLARITY_ENABLED": enabled}).status_code, 200)
                self.assertIs(self.stored("general", "CLARITY_ENABLED"), enabled)
                self.assertEqual(public.get(path).json()["result"]["data"], {"clarityEnabled": enabled})

        self.assertIs(self.stored("general", "ERP_WRITES_ENABLED"), True)

    @override_settings(ERP_CONNECTOR="dadehfa")
    def test_erp_settings_apply_without_restart_and_exclude_infrastructure(self):
        self.assertEqual(get_connector().name, "dadehfa")
        self.assertEqual(self.save("general", {"ERP_CONNECTOR": "samian"}).status_code, 200)
        self.assertEqual(get_connector().name, "samian")
        self.assertEqual(self.save("general", {"BEST_SELLER_SOURCE": "site"}).status_code, 200)
        self.assertEqual(self.stored("general", "BEST_SELLER_SOURCE"), "site")
        self.assertEqual(self.save("general", {"BEST_SELLER_SOURCE": "invalid"}).status_code, 400)
        self.assertEqual(self.save("general", {"DATABASE_URL": "invalid"}).status_code, 400)
        self.assertEqual(self.save("general", {"SAMIAN_BASE_URL": "http://192.0.2.5:8086"}).status_code, 400)

    def test_writer_and_anonymous_accounts_cannot_change_settings(self):
        role = AdminRole.objects.create(id=3, role_type=AdminRole.Type.WRITER, title="Writer")
        writer = AdminUser.objects.create(role=role, username="writer", cellphone="09121234568")
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {issue(writer)['token']}")
        self.assertEqual(self.save("general", {"ERP_CONNECTOR": "samian"}).status_code, 403)
        self.api.credentials()
        self.assertEqual(self.api.get("/api/admin/v1/SiteSettings/sms").status_code, 401)

    @override_settings(SMSIR_API_KEY="env-key")
    @patch("apps.smsir.requests.post")
    @patch("apps.smsir.requests.get")
    def test_sms_preview_reads_provider_template_and_sends_only_pattern(self, get, post):
        self.assertEqual(self.save("sms", {"SMSIR_OTP_TEXT": "کد {code}"}).status_code, 400)
        result = self.save("sms", {
            "SMSIR_OTP_TEMPLATE_ID": 456, "SMSIR_OTP_CODE_PARAMETER": "CODE",
            "SMSIR_API_KEY": "panel-test-secret",
        })
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("panel-test-secret", result.content.decode())
        self.assertNotIn("panel-test-secret", self.stored("sms", "SMSIR_API_KEY"))
        get.return_value.json.return_value = {"status": 1, "data": {"templateText": "کد ورود #CODE#"}}
        data = self.api.get("/api/admin/v1/SiteSettings/sms/templates/OTP").json()["data"]["result"]
        self.assertEqual(data["text"], "کد ورود #CODE#")
        self.assertEqual(data["preview"], "کد ورود 1234")
        self.assertEqual(data["parameters"][0]["name"], "CODE")
        self.assertTrue(get.call_args.args[0].endswith("/templates/456"))
        post.assert_not_called()
        post.return_value = Mock(ok=True, status_code=200, content=b"{}")
        post.return_value.json.return_value = {"status": 1}
        self.assertTrue(smsir.send_otp("09121234567", "2026"))
        self.assertTrue(post.call_args.args[0].endswith("/send/verify"))
        self.assertEqual(post.call_args.kwargs["json"]["parameters"], [{"name": "CODE", "value": "2026"}])

    @override_settings(SMSIR_API_KEY="env-key", SMSIR_ORDER_SHIPPED_URL_PARAM="URL")
    @patch("apps.smsir.provider_template")
    @patch("apps.smsir.verify_outcome", return_value="accepted")
    def test_shipment_pattern_can_use_a_fixed_url(self, send, read_template):
        url = "https://mong.ir/profile/my-invoices?tab=1"
        read_template.return_value = f"فاکتور #INVOICE# ارسال شد.\n{url}"
        self.assertEqual(self.save("sms", {
            "SMSIR_ORDER_SHIPPED_TEMPLATE_ID": 456,
            "SMSIR_ORDER_SHIPPED_INVOICE_PARAMETER": "INVOICE",
            "SMSIR_ORDER_SHIPPED_ORDER_ID_PARAMETER": "",
        }).status_code, 200)
        self.assertEqual(self.save("sms", {"SMSIR_ORDER_SHIPPED_INVOICE_PARAMETER": ""}).status_code, 400)
        preview = self.api.get("/api/admin/v1/SiteSettings/sms/templates/ORDER_SHIPPED").json()["data"]["result"]
        self.assertNotIn("notice", preview)
        self.assertEqual(preview["preview"], f"فاکتور 14050123 ارسال شد.\n{url}")
        self.assertEqual([row["name"] for row in preview["parameters"]], ["INVOICE"])
        smsir.template("ORDER_SHIPPED").outcome("09121234567", invoice="1234", order_id="15")
        send.assert_called_once_with("09121234567", 456, {"INVOICE": "1234"})

    @override_settings(SMSIR_API_KEY="seed-secret", SMSIR_OTP_TEMPLATE_ID=42, MELLAT_SANDBOX=False,
                       MELLAT_PASSWORD="bank-secret", SNAPPAY_BASE_URL="https://stage.example.com",
                       SNAPPAY_IS_STAGE=True, ERP_WRITES_ENABLED=True)
    def test_env_import_encrypts_values_and_preserves_panel_edits(self):
        SiteSettings.objects.create(pk="sms", values={"SMSIR_OTP_TEMPLATE_ID": 99})
        migration = import_module("apps.adminapi.migrations.0007_import_site_settings_from_env")
        with patch.dict("os.environ", {"SMS_KEY": "seed-secret", "SMSIR_OTP_TEMPLATE_ID": "42",
                                       "SNAPPAY_STAGE_URL": "https://stage.example.com", "MELLAT_PASSWORD": "bank-secret",
                                       "MELLAT_SANDBOX": "false"}, clear=True):
            editor = Mock(connection=connection)
            migration.import_settings(apps, editor)
            migration.import_settings(apps, editor)
        self.assertEqual(self.stored("sms", "SMSIR_OTP_TEMPLATE_ID"), 99)
        self.assertNotEqual(self.stored("sms", "SMSIR_API_KEY"), "seed-secret")
        self.assertEqual(unseal(self.stored("sms", "SMSIR_API_KEY")), "seed-secret")
        self.assertEqual(unseal(self.stored("bank", "MELLAT_PASSWORD")), "bank-secret")
        self.assertFalse(self.stored("bank", "MELLAT_SANDBOX"))
        self.assertTrue(self.stored("snapp", "SNAPPAY_IS_STAGE"))
        self.assertFalse(SiteSettings.objects.filter(pk="general").exists())

    def test_carrier_can_be_added_edited_and_disabled_for_new_shipments(self):
        path = "/api/admin/v1/ShippingCarrier"
        payload = {"code": "new-carrier", "name": "ارسال جدید", "trackingUrl": "https://tracking.example.com",
                   "trackingUrlTemplate": "https://tracking.example.com/track/{tracking_code}"}
        initial = self.api.get(path).json()["data"]["result"]
        self.assertTrue({"POST", "TIPAX", "CHAPAR"} <= {item["code"] for item in initial})
        self.assertEqual(self.api.post(path, {**payload, "trackingUrlTemplate":
                             "https://other.example.com/{tracking_code}"}, format="json").status_code, 400)
        self.assertEqual(self.api.post(path, payload, format="json").status_code, 200)
        self.assertEqual(self.api.post(path, payload, format="json").status_code, 409)
        carrier = ShippingCarrier.objects.get(code="NEW-CARRIER", is_active=True)
        self.assertEqual(tracking_url(carrier, "55"), "https://tracking.example.com/track/55")
        self.assertEqual(self.api.patch(f"{path}/{carrier.pk}", {"active": False}, format="json").status_code, 200)
        carrier.refresh_from_db()
        self.assertFalse(carrier.is_active)

    @override_settings(ZARINPAL_SANDBOX=False)
    @patch("apps.payhub.zarinpal.requests.post")
    def test_zarinpal_keeps_the_environment_that_started_the_payment(self, post):
        post.return_value.text = ""
        post.return_value.json.return_value = {"data": {"code": 100, "authority": "example"}}
        self.assertEqual(self.save("bank", {"ZARINPAL_SANDBOX": True}).status_code, 200)
        record = service.create(gateway=service.ZARINPAL, amount=100_000, success="/ok", failed="/failed")
        service.start_zarinpal(record, "7", record.amount)
        self.assertEqual(self.save("bank", {"ZARINPAL_SANDBOX": False}).status_code, 200)
        service.zarinpal_return(record, record.authority, "OK")
        self.assertEqual(service.confirm(record, "7", record.amount)["status"], "ok")
        self.assertIn("sandbox.zarinpal.com", post.call_args.args[0])
        self.assertIn("payment.zarinpal.com", zarinpal.start_url("next"))

    @override_settings(SNAPPAY_BASE_URL="https://stage.example.com")
    @patch("apps.payhub.snapppay.requests.request")
    def test_snapp_keeps_the_account_that_started_the_payment(self, request):
        def reply(method, url, **kwargs):
            response = Mock(status_code=200, text="")
            if url.endswith("/oauth/token"):
                response.json.return_value = {"access_token": "token"}
            else:
                response.json.return_value = {"successful": True, "response": {
                    "paymentToken": "payment-token", "paymentPageUrl": "https://stage.example.com/payment",
                }}
            return response

        request.side_effect = reply
        record = service.create(gateway=service.SNAPPPAY, amount=10, success="/ok", failed="/failed")
        service.start_snapp(record, "7", record.amount, {"amount": 10, "mobile": "09121234567"})
        self.assertEqual(self.save("snapp", {"SNAPPAY_BASE_URL": "https://new.example.com"}).status_code, 200)
        snapppay.status("payment-token")
        self.assertIn("stage.example.com", request.call_args.args[1])
        snapppay.eligible(10)
        self.assertIn("new.example.com", request.call_args.args[1])
