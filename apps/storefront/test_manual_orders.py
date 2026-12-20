from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.adminapi.models import AdminRole, AdminUser, SmsLog
from apps.website.models import (
    BankGateway,
    BankInfo,
    City,
    Customer,
    CustomerAddress,
    Invoice,
    ManualInvoiceLink,
    Product,
    ProductVariant,
    Province,
    ShippingMethod,
    ShippingMethodType,
    SiteSetting,
    VariantStock,
)
from apps.storefront.manual_orders import short_link_path, short_link_url, sms_message_text


@override_settings(
    SITE_URL="https://mong.ir",
    PUBLIC_BASE_URL="https://mong.ir",
    ERP_CONNECTOR="samian",
    STOREFRONT_STOCK_WAREHOUSE_IDS=[2],
)
class ManualInvoiceModuleTests(TestCase):
    def setUp(self):
        SiteSetting.objects.create(id=1, only_has_media_products=True, min_qty=0)
        self.role = AdminRole.objects.create(pk=901, title="Admin", role_type=AdminRole.Type.ADMIN)
        self.admin = AdminUser.objects.create(username="manager", cellphone="09120009999", role=self.role)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.anon = APIClient()

        self.province = Province.objects.create(id=8, name="تهران")
        self.city = City.objects.create(id=301, province=self.province, name="تهران")

        self.ship_type = ShippingMethodType.objects.create(id=1, name="پست پیشتاز", key="post", include_costs=True)
        self.shipping = ShippingMethod.objects.create(id=1, name="پست پیشتاز", type=self.ship_type, fixed_cost=500_000)

        self.bank, _ = BankInfo.objects.get_or_create(key="zarinpal", defaults={"name": "زرین‌پال"})
        self.gateway = BankGateway.objects.create(
            bank=self.bank, merchant="12345678-1234-1234-1234-123456789012"
        )

        # Product WITH NO IMAGES (only_has_media_products=True is ON!)
        self.product = Product.objects.create(
            id=501, title="مانتو کتان بدون عکس", slug="manto-katan-501", barcode="2383051151",
            price=2_000_000, reduction=10, sale_price=1_800_000,
            is_active=True, is_saleable=True, on_sale=True,
        )
        self.variant = ProductVariant.objects.create(
            id=9001, product=self.product, barcode="2383051151-BLK-38",
            color_id=10, color_name="مشکی", color_value="000000",
            size_id=20, size_name="۳۸", size_value="38",
        )
        VariantStock.objects.create(variant=self.variant, warehouse_id=2, warehouse_title="گلسار", qty=Decimal("5"))

    def _create_manual(self, **overrides):
        payload = {
            "cellPhone": "09123456789",
            "firstName": "",
            "lastName": "",
            "items": [{"productVariantId": self.variant.id, "qty": 2}],
            **overrides,
        }
        res = self.admin_client.post("/api/admin/v1/Invoice/Manual/Create", payload, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["data"]["result"]

    def test_search_customer_by_persian_digits_and_mobile(self):
        c = Customer.objects.create(cellphone="09123334455", first_name="سارا", last_name="رضایی")
        res = self.admin_client.get("/api/admin/v1/Invoice/Manual/SearchCustomer", {"q": "۰۹۱۲۳۳۳"})
        self.assertEqual(res.status_code, 200)
        items = res.data["data"]["result"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["customerId"], c.id)
        self.assertEqual(items[0]["firstName"], "سارا")

    def test_search_products_includes_products_without_images(self):
        res = self.admin_client.get("/api/admin/v1/Invoice/Manual/SearchProducts", {"q": "2383051151"})
        self.assertEqual(res.status_code, 200)
        items = res.data["data"]["result"]
        self.assertEqual(len(items), 1)
        p = items[0]
        self.assertEqual(p["subcode"], "2383051151")
        self.assertFalse(p["hasImage"])
        self.assertIsNone(p["image"])
        self.assertEqual(p["colors"][0]["colorName"], "مشکی")
        self.assertEqual(p["colors"][0]["sizes"][0]["productVariantId"], self.variant.id)
        self.assertEqual(p["colors"][0]["sizes"][0]["qty"], 5.0)

    def test_create_manual_invoice_for_new_customer_without_profile_or_address(self):
        result = self._create_manual()
        self.assertTrue(result["isNewCustomer"])
        self.assertTrue(result["link"].startswith("https://mong.ir/o/"))
        self.assertEqual(result["smsText"], sms_message_text(result["code"]))
        self.assertEqual(result["payableAmount"], 3_600_000)

        inv = Invoice.objects.get(pk=result["invoiceId"])
        self.assertTrue(inv.is_manual)
        self.assertEqual(inv.state, Invoice.State.PRE_INVOICE)
        self.assertEqual(inv.customer.cellphone, "09123456789")
        self.assertEqual(inv.customer.first_name, "")
        self.assertIsNone(inv.address)

        link = ManualInvoiceLink.objects.get(invoice=inv)
        self.assertFalse(link.is_expired)
        delta = link.expires_at - timezone.now()
        self.assertGreater(delta, timedelta(hours=23, minutes=55))
        self.assertLessEqual(delta, timedelta(hours=24, minutes=1))

    def test_create_rejects_excess_quantity(self):
        res = self.admin_client.post(
            "/api/admin/v1/Invoice/Manual/Create",
            {"cellPhone": "09121112233", "items": [{"productVariantId": self.variant.id, "qty": 99}]},
            format="json",
        )
        self.assertEqual(res.status_code, 409)

    def test_manual_invoice_isolated_from_regular_cart_clear(self):
        result = self._create_manual()
        customer = Customer.objects.get(cellphone="09123456789")
        cust_client = APIClient()
        cust_client.force_authenticate(customer)
        # Regular storefront ClearCart and GetLastPreInvoice must NOT affect the manual invoice.
        cust_client.post("/api/v1/Invoice/ClearCart")
        inv = Invoice.objects.get(pk=result["invoiceId"])
        self.assertFalse(inv.is_deleted)
        pre = cust_client.get("/api/v1/Invoice/GetLastPreInvoice")
        self.assertEqual(pre.data["statusCode"], 404)

    def test_customer_completes_order_without_login_and_pays(self):
        result = self._create_manual()
        code = result["code"]

        # Step 1: anonymous GET returns order details with no-image flag and missing fields
        res = self.anon.get(f"/api/v1/ManualOrder/{code}")
        self.assertEqual(res.status_code, 200)
        data = res.data["result"]["data"]
        self.assertEqual(data["status"], "active")
        self.assertTrue(data["missing"]["name"])
        self.assertTrue(data["missing"]["address"])
        self.assertTrue(data["missing"]["shipping"])
        self.assertFalse(data["items"][0]["hasImage"])
        self.assertEqual(len(data["gateways"]), 1)
        self.assertEqual(res["X-Robots-Tag"], "noindex, nofollow")

        # Cannot pay before completing required fields
        pay_early = self.anon.post(f"/api/v1/ManualOrder/{code}/Pay", {"gatewayId": self.gateway.id}, format="json")
        self.assertEqual(pay_early.status_code, 400)

        # Step 2: customer fills name, address, shipping method
        upd = self.anon.post(
            f"/api/v1/ManualOrder/{code}/Details",
            {
                "firstName": "مریم",
                "lastName": "کریمی",
                "shippingMethodId": self.shipping.id,
                "address": {
                    "provinceId": self.province.id,
                    "cityId": self.city.id,
                    "address": "خیابان ولیعصر پلاک ۱۲",
                    "zipCode": "1234567890",
                    "isMyselfRecipient": True,
                },
            },
            format="json",
        )
        self.assertEqual(upd.status_code, 200, upd.data)
        updated = upd.data["result"]["data"]
        self.assertFalse(updated["missing"]["name"])
        self.assertFalse(updated["missing"]["address"])
        self.assertFalse(updated["missing"]["shipping"])
        self.assertEqual(updated["deliveryAmount"], 500_000)
        self.assertEqual(updated["payableAmount"], 4_100_000)
        self.assertEqual(CustomerAddress.objects.filter(customer__cellphone="09123456789").count(), 1)

        # Step 3: customer pays via gateway
        with patch("apps.storefront.payments._start_payment", return_value="https://payment.zarinpal.com/pg/StartPay/AUTH123") as start:
            pay = self.anon.post(f"/api/v1/ManualOrder/{code}/Pay", {"gatewayId": self.gateway.id}, format="json")
        self.assertEqual(pay.status_code, 200, pay.data)
        self.assertEqual(pay.data["result"]["data"]["url"], "https://payment.zarinpal.com/pg/StartPay/AUTH123")
        start.assert_called_once()

    def test_expired_link_blocks_updates_and_can_be_regenerated(self):
        result = self._create_manual()
        inv_id = result["invoiceId"]
        old_code = result["code"]
        ManualInvoiceLink.objects.filter(code=old_code).update(expires_at=timezone.now() - timedelta(minutes=5))

        res = self.anon.get(f"/api/v1/ManualOrder/{old_code}")
        self.assertEqual(res.data["result"]["data"]["status"], "expired")

        upd = self.anon.post(f"/api/v1/ManualOrder/{old_code}/Details", {"shippingMethodId": self.shipping.id}, format="json")
        self.assertEqual(upd.status_code, 410)

        regen = self.admin_client.post(f"/api/admin/v1/Invoice/Manual/{inv_id}/RegenerateLink")
        self.assertEqual(regen.status_code, 200)
        new_code = regen.data["data"]["result"]["code"]
        self.assertNotEqual(new_code, old_code)
        self.assertFalse(regen.data["data"]["result"]["isExpired"])

    @override_settings(SMSIR_API_KEY="key", SMSIR_MANUAL_INVOICE_TEMPLATE_ID=777111, SMSIR_MANUAL_INVOICE_PARAM="LINK")
    @patch("apps.smsir.requests.post")
    def test_send_sms_uses_configured_template_and_logs(self, post):
        post.return_value = Mock(ok=True, status_code=200, content=b"{}")
        post.return_value.json.return_value = {"status": 1}

        result = self._create_manual()
        res = self.admin_client.post(f"/api/admin/v1/Invoice/Manual/{result['invoiceId']}/SendSms")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["data"]["result"]["smsSendCount"], 1)

        sent_json = post.call_args.kwargs["json"]
        self.assertEqual(sent_json["templateId"], 777111)
        self.assertEqual(sent_json["mobile"], "09123456789")
        self.assertEqual(sent_json["parameters"], [{"name": "LINK", "value": short_link_path(result["code"])}])
        self.assertTrue(SmsLog.objects.filter(mobile="09123456789", template_id=777111, accepted=True).exists())

    @override_settings(SMSIR_API_KEY="key", SMSIR_MANUAL_INVOICE_TEMPLATE_ID=0)
    def test_send_sms_when_template_not_configured_returns_clear_error(self):
        result = self._create_manual()
        res = self.admin_client.post(f"/api/admin/v1/Invoice/Manual/{result['invoiceId']}/SendSms")
        self.assertEqual(res.status_code, 400)
        self.assertIn("تنظیمات پیامک", res.data["message"])

    def test_admin_invoice_list_includes_manual_metadata(self):
        result = self._create_manual()
        res = self.admin_client.get("/api/admin/v1/Invoice/GetFilteredInvoices", {"InvoiceState": 1})
        self.assertEqual(res.status_code, 200)
        found = [x for x in res.data["data"]["result"]["items"] if x["id"] == result["invoiceId"]]
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0]["isManual"])
        self.assertEqual(found[0]["manualLinkCode"], result["code"])
        self.assertEqual(found[0]["manualLinkUrl"], result["link"])

    @override_settings(SITE_URL="https://dev.mong.ir", PUBLIC_BASE_URL="https://dev.mong.ir")
    def test_dev_site_url_is_used_in_link_and_sms_preview(self):
        result = self._create_manual()
        self.assertTrue(result["link"].startswith("https://dev.mong.ir/o/"))
        self.assertIn("https://dev.mong.ir/o/", result["smsText"])

    def test_auto_login_session_reuses_basket_endpoints_with_no_image_product(self):
        # Create manual invoice with an address entered by admin for an existing customer who already had an older address
        customer = Customer.objects.create(cellphone="09128887766", first_name="نگار", last_name="احمدی")
        old_addr = CustomerAddress.objects.create(
            customer=customer, province=self.province, city=self.city,
            address="آدرس قدیمی", is_default=True, created=timezone.now(),
        )
        result = self._create_manual(
            customerId=customer.id,
            cellPhone=customer.cellphone,
            address={
                "provinceId": self.province.id,
                "cityId": self.city.id,
                "address": "آدرس جدید ثبت‌شده توسط ادمین",
                "zipCode": "1234567890",
                "isMyselfRecipient": True,
            },
        )
        old_addr.refresh_from_db()
        self.assertFalse(old_addr.is_default)

        # Open short link -> get 24h auto-login JWT scoped to this manual invoice
        sess = self.anon.post(f"/api/v1/ManualOrder/{result['code']}/Session")
        self.assertEqual(sess.status_code, 200, sess.data)
        token = sess.data["result"]["data"]["token"]

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        # Regular GetLastPreInvoice returns the manual invoice with no-image product
        pre = client.get("/api/v1/Invoice/GetLastPreInvoice")
        self.assertEqual(pre.data["statusCode"], 200)
        pre_data = pre.data["result"]["data"]
        self.assertEqual(pre_data["id"], result["invoiceId"])
        self.assertEqual(pre_data["customerAddress"]["address"], "آدرس جدید ثبت‌شده توسط ادمین")
        self.assertIsNone(pre_data["invoiceDetails"][0]["image"])

        # Regular GetCustomerAddress lists the admin-entered address as default
        addrs = client.get("/api/v1/Customer/GetCustomerAddress")
        default_addr = next(a for a in addrs.data["result"]["data"] if a["isDefault"])
        self.assertEqual(default_addr["address"], "آدرس جدید ثبت‌شده توسط ادمین")

        # Regular Invoice/Add accepts the no-image product when updating the manual invoice
        add = client.post(
            "/api/v1/Invoice/Add",
            {
                "productVariants": [{"productVariantId": self.variant.id, "qty": 2, "name": self.product.title}],
                "ShippingMethodId": self.shipping.id,
            },
            format="json",
        )
        self.assertEqual(add.data["statusCode"], 200, add.data)
        self.assertEqual(add.data["result"]["data"]["id"], result["invoiceId"])
        self.assertEqual(add.data["result"]["data"]["payableAmount"], 4_100_000)

    def test_manual_invoice_ignores_min_qty_safety_stock(self):
        SiteSetting.objects.filter(id=1).update(min_qty=1)
        VariantStock.objects.filter(variant=self.variant).update(qty=Decimal("1"))

        # Admin search shows qty=1 (not 0)
        res = self.admin_client.get("/api/admin/v1/Invoice/Manual/SearchProducts", {"q": "2383051151"})
        self.assertEqual(res.status_code, 200)
        size = res.data["data"]["result"][0]["colors"][0]["sizes"][0]
        self.assertEqual(size["qty"], 1.0)
        self.assertEqual(size["realQty"], 1.0)

        # Admin can create manual invoice for qty=1
        result = self._create_manual(items=[{"productVariantId": self.variant.id, "qty": 1}])

        # ManualOrder detail shows no stock issue
        detail = self.anon.get(f"/api/v1/ManualOrder/{result['code']}")
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(detail.data["result"]["data"]["hasStockIssue"])
        self.assertEqual(detail.data["result"]["data"]["items"][0]["availableQty"], 1.0)

        # Customer auto-login into /basket sees productQty=1 and Invoice/Add accepts qty=1
        sess = self.anon.post(f"/api/v1/ManualOrder/{result['code']}/Session")
        self.assertEqual(sess.status_code, 200)
        token = sess.data["result"]["data"]["token"]
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        pre = client.get("/api/v1/Invoice/GetLastPreInvoice")
        self.assertEqual(pre.data["statusCode"], 200)
        self.assertEqual(pre.data["result"]["data"]["invoiceDetails"][0]["productQty"], 1.0)

        customer = Customer.objects.get(cellphone="09123456789")
        customer.first_name = "زهرا"
        customer.last_name = "محمدی"
        customer.save(update_fields=["first_name", "last_name"])
        CustomerAddress.objects.create(
            customer=customer, province=self.province, city=self.city,
            address="تهران، خیابان آزادی", is_default=True, created=timezone.now(),
        )
        add = client.post(
            "/api/v1/Invoice/Add",
            {
                "productVariants": [{"productVariantId": self.variant.id, "qty": 1, "name": self.product.title}],
                "ShippingMethodId": self.shipping.id,
            },
            format="json",
        )
        self.assertEqual(add.data["statusCode"], 200, add.data)
        self.assertEqual(add.data["result"]["data"]["failedItems"], {})

        # Regular storefront listing still enforces min_qty=1
        from apps.storefront import catalog
        regular_bundle = catalog.ProductBundle.load([self.product.id])
        regular_bundle.only_media = False
        self.assertEqual(regular_bundle.variant_stock(self.product.id, regular_bundle.variants[self.product.id][0]), 0.0)
