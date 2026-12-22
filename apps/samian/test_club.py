from unittest.mock import Mock

from django.test import TestCase

from apps.website.models import Customer
from .models import SamianCustomer, SamianCustomerAddress, SamianSalesTransaction
from .services.customers import sync_site_customers
from .services.orders import OrderService
from .services.sales import _transaction, link_customers


class ClubTests(TestCase):
    def setUp(self):
        self.site = Customer.objects.create(cellphone="09120000000")
        self.member = dict(poscustomer_id=2, poscustomerclub_id=7, posclubconfig_id=14051,
                           walletbalance=500, payablewalletbalance=350, clubpointscore=8)
        self.data = {
            "retail/poscustomer": [dict(poscustomer_id=i, mobilephone="9120000000", walletbalance=999)
                                   for i in (1, 2)],
            "retail/poscustomerclub": [
                dict(self.member, poscustomer_id=1, posclubconfig_id=14030001),
                dict(self.member, posclubconfig_id=14030001, walletbalance=999),
                self.member,
            ],
            "retail/posclublevel": [],
            "accounts/contactinfo": [dict(contactinfo_id=i, poscustomer_id=i) for i in (1, 2)],
        }
        self.client_api = Mock()
        self.client_api.iter_keyset.side_effect = lambda path, **kw: iter(self.data[path])

    def test_same_mobile_and_shared_account_without_tier(self):
        old = SamianCustomer.objects.create(samian_id=1, mobile=self.site.cellphone)
        sync_site_customers(self.client_api)
        self.site.refresh_from_db()
        c = self.site.samian_customer
        self.assertNotEqual(c, old)
        self.assertEqual((c.samian_id, c.club_config_id, c.membership_id), (2, 14051, 7))
        self.assertIsNone(c.club_level_id)
        self.assertEqual((c.wallet_balance, c.payable_wallet_balance, c.club_point_score), (500, 350, 8))
        self.assertEqual(SamianCustomerAddress.objects.get().customer, c)
        self.assertEqual(OrderService(self.client_api).find_customer_by_mobile(self.site.cellphone)["poscustomer_id"], 2)
        self.assertEqual(self.client_api.iter_keyset.call_args.kwargs["filters"][0], ["posclubconfig_id", "=", 14051])

    def test_empty_club_preserves_existing_data_and_order_rejects_foreign_match(self):
        sync_site_customers(self.client_api)
        self.data["retail/poscustomerclub"].pop()
        self.assertEqual(sync_site_customers(self.client_api)["skipped"], "empty_club")
        self.site.refresh_from_db()
        self.assertEqual(self.site.samian_customer.membership_id, 7)
        self.assertEqual(SamianCustomerAddress.objects.count(), 1)
        self.assertIsNone(OrderService(self.client_api).find_customer_by_mobile(self.site.cellphone))

    def test_level_and_removed_membership(self):
        self.member["posclublevel_id"] = 9
        self.data["retail/posclublevel"] = [dict(posclubconfig_id=14051, posclublevel_id=9, clubleveltitle="مانگ")]
        sync_site_customers(self.client_api)
        self.assertEqual(SamianCustomer.objects.get().club_level, "مانگ")
        self.member["poscustomer_id"] = 3
        sync_site_customers(self.client_api)
        self.site.refresh_from_db()
        self.assertIsNone(self.site.samian_customer_id)
        self.assertIsNone(SamianCustomer.objects.get().membership_id)

    def test_invoice_club_survives_relink(self):
        c = SamianCustomer.objects.create(samian_id=2, club_config_id=14051, membership_id=7)
        for club in (14051, 14030001):
            tx = _transaction(dict(id=club, posclubconfig_id=club, poscustomer_id=2, storeorderid=9,
                                   deliverytel="123"), {}, {}, 14051)
            tx.save()
        link_customers()
        self.assertEqual(SamianSalesTransaction.objects.get(club_config_id=14051).samian_customer, c)
        other = SamianSalesTransaction.objects.get(club_config_id=14030001)
        self.assertIsNone(other.samian_customer_id)
        self.assertIsNone(other.store_order_id)
        self.assertEqual(other.delivery_tel, "")
