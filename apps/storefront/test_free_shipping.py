from django.test import TestCase
from rest_framework.test import APIClient

from apps.adminapi.models import AdminUser

from apps.storefront.orders import delivery_cost, is_free_shipping, shipping_dict
from apps.website.models import ShippingMethod, ShippingMethodType


class FreeShippingTests(TestCase):
    def setUp(self):
        self.ship_type = ShippingMethodType.objects.create(
            id=1, name="پیش کرایه", key="pre_paid", include_costs=True
        )
        self.post_paid_type = ShippingMethodType.objects.create(
            id=2, name="پس کرایه", key="post_paid", include_costs=False
        )
        self.method = ShippingMethod.objects.create(
            id=1,
            name="پست پیشتاز",
            type=self.ship_type,
            fixed_cost=700_000,
            free_shipping_enabled=True,
            free_shipping_threshold=100_000_000,
        )

    def test_delivery_cost_threshold_is_strictly_greater(self):
        self.assertFalse(is_free_shipping(self.method, 99_999_999))
        self.assertFalse(is_free_shipping(self.method, 100_000_000))
        self.assertTrue(is_free_shipping(self.method, 100_000_001))

        self.assertEqual(delivery_cost(self.method, 99_999_999), 700_000)
        self.assertEqual(delivery_cost(self.method, 100_000_000), 700_000)
        self.assertEqual(delivery_cost(self.method, 100_000_001), 0)

    def test_disabled_or_zero_threshold_never_free(self):
        self.method.free_shipping_enabled = False
        self.method.save()
        self.assertEqual(delivery_cost(self.method, 500_000_000), 700_000)

        self.method.free_shipping_enabled = True
        self.method.free_shipping_threshold = 0
        self.method.save()
        self.assertEqual(delivery_cost(self.method, 500_000_000), 700_000)

    def test_type_without_include_costs_always_zero(self):
        post_paid = ShippingMethod.objects.create(
            id=2,
            name="تیپاکس پس کرایه",
            type=self.post_paid_type,
            fixed_cost=500_000,
            free_shipping_enabled=False,
        )
        self.assertEqual(delivery_cost(post_paid, 10_000), 0)

    def test_shipping_dict_includes_free_shipping_fields(self):
        data = shipping_dict(self.method)
        self.assertTrue(data["freeShippingEnabled"])
        self.assertEqual(data["freeShippingThreshold"], 100_000_000)

    def test_admin_api_saves_and_validates_free_shipping(self):
        admin = AdminUser.objects.create(username="adm", cellphone="09120000999")
        client = APIClient()
        client.force_authenticate(admin)

        res = client.get(f"/api/admin/v1/ShippingMethod/{self.method.id}")
        self.assertEqual(res.status_code, 200)
        body = res.json()["data"]["result"]
        self.assertTrue(body["freeShippingEnabled"])
        self.assertEqual(body["freeShippingThreshold"], 100_000_000)

        bad = client.post(
            f"/api/admin/v1/ShippingMethod/{self.method.id}",
            {
                "name": "پست پیشتاز",
                "shippingMethodTypeId": self.ship_type.id,
                "fixedCost": 700_000,
                "freeShippingEnabled": True,
                "freeShippingThreshold": 0,
            },
            format="json",
        )
        self.assertEqual(bad.status_code, 400)

        ok = client.post(
            f"/api/admin/v1/ShippingMethod/{self.method.id}",
            {
                "name": "پست پیشتاز",
                "shippingMethodTypeId": self.ship_type.id,
                "fixedCost": 700_000,
                "freeShippingEnabled": True,
                "freeShippingThreshold": 150_000_000,
            },
            format="json",
        )
        self.assertEqual(ok.status_code, 200)
        self.method.refresh_from_db()
        self.assertTrue(self.method.free_shipping_enabled)
        self.assertEqual(self.method.free_shipping_threshold, 150_000_000)
