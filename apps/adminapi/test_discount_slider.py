from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from apps.adminapi.models import AdminUser
from apps.website.models import Category, Product, SelectedProduct


class DiscountSliderTests(TestCase):
    base = "/api/admin/v1/Products/"

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(AdminUser.objects.create(username="slider", cellphone="09120000001"))
        category = Category.objects.create(title="لباس", slug="clothes", is_online_active=True)
        self.products = [
            Product.objects.create(title=str(i), slug=str(i), barcode=str(i), category=category,
                                   on_sale=True, price=100000, sale_price=90000)
            for i in (1, 2)
        ]

    def test_discount_order_and_clear_are_independent(self):
        first, second = self.products
        regular = SelectedProduct.objects.create(product=first, sorting_weight=100)
        for product in self.products:
            response = self.client.post(self.base + f"AddSelectedProduct?slider=discounts&productId={product.id}")
            self.assertEqual(response.status_code, 200)
        selected = SelectedProduct.for_slider("discounts")
        last = selected.get(product=second)
        self.client.post(self.base + f"SetSortingWeight?slider=discounts&id={last.id}&sortingWeight=1")
        self.assertEqual(list(selected.order_by("sorting_weight").values_list("product_id", flat=True)),
                         [second.id, first.id])
        public = APIClient()
        for params, expected in [({}, [first.id]), ({"slider": "discounts"}, [second.id, first.id])]:
            response = public.get("/api/v1/Product/GetSelectedProducts", params)
            self.assertEqual([item["id"] for item in response.json()["result"]["data"]], expected)
        self.client.post(self.base + f"DeleteSelectedProduct?slider=discounts&id={regular.id}")
        self.client.post(self.base + "ClearAllSelectedProducts?slider=discounts")
        self.assertFalse(selected.exists())
        regular.refresh_from_db()
        self.assertEqual(regular.sorting_weight, 100)

    @patch("apps.adminapi.views.products._cards", return_value=[])
    @patch("apps.adminapi.views.products.catalog.filter_rows", return_value=[])
    def test_picker_sorts_before_pagination(self, rows, cards):
        for query, expected in [({}, 2), ({"slider": "discounts", "sortCriteriaId": 8}, 8)]:
            self.client.get(self.base + "GetBriefProducts", query)
            self.assertEqual(rows.call_args.args[0]["sortCriteriaId"], expected)
