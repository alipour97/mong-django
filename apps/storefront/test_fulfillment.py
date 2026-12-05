from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.adminapi.models import AdminRole, AdminUser
from apps.samian.models import SamianSalesRow, SamianSalesTransaction
from apps.website.models import (
    Customer, Invoice, InvoiceLine, ShipmentEvent, ShipmentNotification, ShippingCarrier, ShippingMethod, ShippingMethodType,
)
from . import fulfillment, shipment_notifications, payments

Status = Invoice.Fulfillment
Notice = ShipmentNotification.State


def new_invoice(number="TEST-900", status=Status.REGISTERED):
    customer = Customer.objects.create(cellphone="09120001111")
    return Invoice.objects.create(customer=customer, number=number, state=Invoice.State.SUCCESSFUL,
                                  paid_at=timezone.now(), fulfillment_status=status, registered_at=timezone.now())


def line_for(order, qty=1, name="پیراهن"):
    return InvoiceLine.objects.create(invoice=order, product_id=900, variant_id=1, qty=qty, name=name,
                                      color_name="کرم", size_name="۳۸")


class FulfillmentTests(TestCase):
    def setUp(self):
        self.order = new_invoice()
        self.line = line_for(self.order, 4)
        role = AdminRole.objects.create(pk=901, title="Shipping admin", role_type=AdminRole.Type.ADMIN)
        self.admin = AdminUser.objects.create(username="operations", cellphone="09120002222", role=role)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.customer_client = APIClient()
        self.customer_client.force_authenticate(self.order.customer)
        self.panel_url = f"/api/admin/v1/Invoice/Fulfillment/{self.order.pk}"
        self.detail_url = f"/api/v1/Invoice/GetCustomerInvoiceById/{self.order.pk}"

    def post(self, action, expect=200, **payload):
        response = self.admin_client.post(self.panel_url, {"action": action, **payload}, format="json")
        self.assertEqual(response.status_code, expect, response.data)
        return response.data["data"]["result"] if expect == 200 else response.data

    def save(self, code="00123", qty=1, carrier="POST", expect=200, **payload):
        items = payload.pop("items", [{"id": self.line.pk, "quantity": qty}])
        return self.post("save", expect, carrierCode=carrier, trackingCode=code, items=items, **payload)

    def test_new_paid_order_registers_without_shipment_sms(self):
        self.order.number = None
        self.order.state = Invoice.State.PRE_INVOICE
        self.order.fulfillment_status = None
        self.order.save()
        with patch("apps.storefront.payments.erp_store.take"):
            payments._mark_paid(self.order)
        self.order.refresh_from_db()
        self.assertEqual(self.order.fulfillment_status, Status.REGISTERED)
        self.assertEqual(self.order.registered_at, self.order.paid_at)
        self.assertTrue(self.order.number)
        self.assertFalse(ShipmentNotification.objects.filter(order=self.order).exists())

    def test_four_packages_same_carrier_and_split_line(self):
        self.post("prepare")
        for index, carrier in enumerate(("POST", "TIPAX", "CHAPAR", "TIPAX")):
            panel = self.save(f"000{index}", carrier=carrier)
            self.assertEqual(panel["remaining"], 3 - index)
        self.assertEqual(len(panel["shipments"]), 4)
        self.assertEqual(panel["shipments"][1]["trackingCode"], "0001")
        self.assertEqual([p["carrierCode"] for p in panel["shipments"]], ["POST", "TIPAX", "CHAPAR", "TIPAX"])
        self.assertEqual(self.customer_client.get(self.detail_url).data["result"]["data"]["shipments"], [])
        self.assertFalse(ShipmentNotification.objects.exists())
        self.assertEqual(self.post("finalize")["status"], Status.SHIPPED)
        self.assertEqual(self.post("finalize")["status"], Status.SHIPPED)
        self.assertEqual(ShipmentNotification.objects.count(), 1)
        self.assertEqual(ShipmentEvent.objects.filter(action="finalized").count(), 1)
        result = self.customer_client.get(self.detail_url).data["result"]["data"]
        self.assertEqual(result["invoiceNumber"], "TEST-900")
        self.assertEqual(result["fulfillment"]["status"], Status.SHIPPED)
        self.assertEqual([p["trackingUrl"] for p in result["shipments"]],
                         ["https://tracking.post.ir/", "https://tipaxco.com/tracking",
                          "https://www.chaparnet.com/track", "https://tipaxco.com/tracking"])
        self.assertNotIn("createdAt", result["shipments"][0])

    def test_quantity_and_duplicate_validation_with_edit_delete_and_resume(self):
        self.save(expect=409)
        self.post("prepare")
        first = self.save(" ۰۰۱۲۳ ", qty=2)["shipments"][0]
        self.assertEqual(self.admin_client.get(self.panel_url).data["data"]["result"]["remaining"], 2)
        self.save("00123", qty=1, expect=409)
        self.save("00124", qty=3, expect=409)
        self.save("  ", qty=1, expect=400)
        self.save("00125", qty="0.001", expect=400)
        self.save("00125", items=[{"id": self.line.pk, "quantity": 1}] * 2, expect=409)
        other_line = line_for(Invoice.objects.create(customer=self.order.customer), 1)
        self.save("00126", items=[{"id": other_line.pk, "quantity": 1}], expect=409)
        self.post("finalize", 409)
        updated = self.save("00127", qty=1, shipmentId=first["id"])
        self.assertEqual(updated["remaining"], 3)
        self.assertEqual(self.post("delete", shipmentId=first["id"])["remaining"], 4)
        self.assertEqual(self.save(qty=4)["remaining"], 0)
        self.assertEqual(self.post("finalize")["status"], Status.SHIPPED)
        self.assertEqual(ShipmentEvent.objects.filter(actor=self.admin).count(), 6)

    def test_post_dispatch_correction_is_audited_and_package_is_locked(self):
        self.post("prepare")
        shipment = self.save(qty=4)["shipments"][0]["id"]
        self.post("finalize")
        self.post("delete", 409, shipmentId=shipment)
        self.save(qty=2, shipmentId=shipment, expect=409)
        self.post("correct", 400, shipmentId=shipment, trackingCode="00999")
        result = self.post("correct", shipmentId=shipment, trackingCode="00999", reason="کد روی رسید اصلاح شد")
        self.assertEqual(result["shipments"][0]["trackingCode"], "00999")
        self.assertEqual(result["status"], Status.SHIPPED)
        event = ShipmentEvent.objects.get(action="tracking_corrected")
        self.assertEqual(event.details["before"], "00123")
        self.assertEqual(event.details["after"], "00999")
        self.assertEqual(event.actor, self.admin)
        self.assertEqual(ShipmentNotification.objects.count(), 1)

    @override_settings(SMSIR_ORDER_SHIPPED_TEMPLATE_ID=987, SMSIR_ORDER_SHIPPED_URL_PARAM="URL")
    def test_sms_rejection_and_retry_do_not_revert_shipped_or_repeat_success(self):
        self.post("prepare")
        self.save(qty=4)
        self.post("finalize")
        notice = ShipmentNotification.objects.get(order=self.order)
        with patch("apps.smsir.verify_outcome", side_effect=["rejected", "accepted"]) as send:
            shipment_notifications.dispatch()
            shipment_notifications.dispatch()
            self.assertEqual(send.call_count, 1)
            self.order.refresh_from_db()
            notice.refresh_from_db()
            self.assertEqual(self.order.fulfillment_status, Status.SHIPPED)
            self.assertEqual(notice.state, Notice.FAILED)
            self.post("retry")
            shipment_notifications.dispatch()
            shipment_notifications.dispatch()
            self.post("finalize")
            self.post("retry", 409)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[2]["URL"], str(self.order.pk))
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.shipment_notification_sent_at)
        self.assertTrue(ShipmentEvent.objects.filter(action="notification_sent").exists())

    @override_settings(SMSIR_ORDER_SHIPPED_TEMPLATE_ID=987)
    def test_uncertain_attempt_is_never_automatically_retried(self):
        self.post("prepare")
        self.save(qty=4)
        self.post("finalize")
        with patch("apps.smsir.verify_outcome", return_value="request_or_response_error") as send:
            shipment_notifications.dispatch()
            self.post("retry", 409)
            shipment_notifications.dispatch()
            self.assertEqual(send.call_count, 1)
        notice = ShipmentNotification.objects.get(order=self.order)
        self.assertEqual(notice.state, Notice.REVIEW)
        ShipmentNotification.objects.filter(pk=notice.pk).update(
            state=Notice.SENDING, attempted_at=timezone.now() - timedelta(minutes=10),
        )
        shipment_notifications.dispatch()
        notice.refresh_from_db()
        self.assertEqual((notice.state, notice.error), (Notice.REVIEW, "stale_claim"))

    def test_historical_and_pickup_orders_and_access_control(self):
        Invoice.objects.filter(pk=self.order.pk).update(fulfillment_status=None)
        self.assertIsNone(self.admin_client.get(self.panel_url).data["data"]["result"]["status"])
        self.assertFalse(ShipmentNotification.objects.exists())
        self.post("prepare")
        self.save(qty=4)
        result = self.post("finalize")
        self.assertEqual(result["notificationSkipReason"], "historical_order")
        self.assertEqual(ShipmentNotification.objects.get().state, Notice.SKIPPED)
        other = Customer.objects.create(cellphone="09120003333")
        self.customer_client.force_authenticate(other)
        self.assertEqual(self.customer_client.get(self.detail_url).data["statusCode"], 404)
        self.assertEqual(APIClient().get(self.detail_url).status_code, 401)
        self.admin_client.force_authenticate(AdminUser.objects.create(username="reader", cellphone="09120004444"))
        self.assertFalse(self.admin_client.get(self.panel_url).data["data"]["result"]["canManage"])
        self.post("correct", 403, trackingCode="00999", reason="reason")
        kind = ShippingMethodType.objects.filter(key="InPerson").first()
        if kind is None:
            kind = ShippingMethodType.objects.create(key="InPerson", name="حضوری")
        method = ShippingMethod.objects.create(name="تحویل حضوری", type=kind)
        Invoice.objects.filter(pk=self.order.pk).update(shipping_method=method)
        self.assertEqual(self.admin_client.get(self.panel_url).status_code, 404)

    def test_website_status_filter_and_details(self):
        self.post("prepare")
        for status, count in (("PREPARING", 1), ("SHIPPED", 0)):
            response = self.admin_client.get("/api/admin/v1/Invoice/GetFilteredInvoices", {"FulfillmentStatus": status})
            self.assertEqual(response.data["data"]["result"]["totalCount"], count)
        response = self.admin_client.get(f"/api/admin/v1/Invoice/InvoiceDetails/{self.order.pk}")
        header = response.data["data"]["result"]["invoiceHeader"]
        self.assertEqual(header["fulfillmentOrderId"], self.order.pk)
        self.assertEqual(header["fulfillmentStatus"], Status.PREPARING)

    def test_site_order_is_visible_even_if_the_linked_receipt_still_awaits_payment(self):
        receipt = SamianSalesTransaction.objects.create(
            samian_id=567, store_order_id=3, transaction_code="ERP-NUMBER", order_web_status_id=1,
        )
        SamianSalesRow.objects.create(samian_id=1, transaction=receipt)
        Invoice.objects.filter(pk=self.order.pk).update(samian_transaction_id=receipt.samian_id)
        self.post("prepare")
        response = self.admin_client.get("/api/admin/v1/Invoice/GetFilteredInvoices", {
            "InvoiceState": 3, "FulfillmentStatus": "PREPARING",
        })
        rows = response.data["data"]["result"]["items"]
        self.assertEqual([(r["invoiceSource"], r["fulfillmentStatus"]) for r in rows], [("site", Status.PREPARING)])
        response = self.admin_client.get(f"/api/admin/v1/Invoice/InvoiceDetails/{self.order.pk}", {"source": "site"})
        self.assertEqual(response.data["data"]["result"]["invoiceHeader"]["invoiceNumber"], self.order.number)
        receipt.refresh_from_db()
        self.assertEqual(receipt.order_web_status_id, 1)

    def test_tracking_template_encodes_code_and_stays_on_carrier_domain(self):
        carrier = ShippingCarrier(code="EX", name="Example", tracking_url="https://example.com/track",
                                 tracking_url_template="https://example.com/track/{tracking_code}")
        self.assertEqual(fulfillment.tracking_url(carrier, "00/12"), "https://example.com/track/00%2F12")
        carrier.tracking_url_template = "https://other.org/track/{tracking_code}"
        self.assertEqual(fulfillment.tracking_url(carrier, "00/12"), carrier.tracking_url)


class ImmediateShipmentSmsTests(TransactionTestCase):
    @override_settings(SMSIR_ORDER_SHIPPED_TEMPLATE_ID=987, SMSIR_ORDER_SHIPPED_URL_PARAM="")
    @patch("apps.smsir.verify_outcome")
    def test_finalize_and_retry_return_provider_result_without_running_cron(self, send):
        def respond(*args):
            self.assertFalse(connection.in_atomic_block)
            return "rejected" if send.call_count == 1 else "accepted"

        send.side_effect = respond
        order = new_invoice(status=Status.PREPARING)
        line = line_for(order)
        role = AdminRole.objects.create(pk=901, title="Shipping admin", role_type=AdminRole.Type.ADMIN)
        actor = AdminUser.objects.create(username="operations", cellphone="09120002222", role=role)
        ShippingCarrier.objects.update_or_create(code="POST", defaults={"name": "پست", "tracking_url": "https://tracking.post.ir/"})
        fulfillment.change(order.pk, actor, "save", {
            "carrierCode": "POST", "trackingCode": "00123",
            "items": [{"id": line.pk, "quantity": Decimal("1")}],
        })

        with self.assertRaisesRegex(ValueError, "cancel transaction"):
            with transaction.atomic():
                fulfillment.change(order.pk, actor, "finalize", {})
                send.assert_not_called()
                raise ValueError("cancel transaction")
        send.assert_not_called()
        self.assertFalse(ShipmentNotification.objects.filter(order=order).exists())

        client = APIClient()
        client.force_authenticate(actor)
        url = f"/api/admin/v1/Invoice/Fulfillment/{order.pk}"
        response = client.post(url, {"action": "finalize"}, format="json")
        result = response.json()["data"]["result"]
        self.assertEqual((result["status"], result["notification"]), (Status.SHIPPED, Notice.FAILED))
        send.assert_called_once_with(order.customer.cellphone, 987, {"INVOICE": order.number})

        response = client.post(url, {"action": "retry"}, format="json")
        self.assertEqual(response.json()["data"]["result"]["notification"], Notice.SENT)
        client.post(url, {"action": "finalize"}, format="json")
        shipment_notifications.dispatch()
        self.assertEqual(send.call_count, 2)


    @override_settings(SMSIR_ORDER_SHIPPED_TEMPLATE_ID=987, SMSIR_ORDER_SHIPPED_URL_PARAM="")
    @patch("apps.smsir.verify_outcome", return_value="accepted")
    def test_confirmed_manual_send_for_historical_order_can_be_repeated(self, send):
        order = new_invoice(status=Status.SHIPPED)
        actor = AdminUser.objects.create(username="operations", cellphone="09120002222")
        notice = ShipmentNotification.objects.create(order=order, state=Notice.SKIPPED, error="historical_order")

        shipment_notifications.dispatch()
        send.assert_not_called()
        first = {"notificationState": Notice.SKIPPED, "notificationAttempts": 0}
        fulfillment.change(order.pk, actor, "resend", first)
        notice.refresh_from_db()
        self.assertEqual((notice.state, notice.attempts), (Notice.SENT, 1))
        self.assertTrue(notice.manually_requested)

        with self.assertRaises(fulfillment.FulfillmentError):
            fulfillment.change(order.pk, actor, "resend", first)
        self.assertEqual(send.call_count, 1)

        role = AdminRole.objects.create(pk=901, title="Shipping admin", role_type=AdminRole.Type.ADMIN)
        actor.role = role
        actor.save(update_fields=["role"])
        client = APIClient()
        client.force_authenticate(actor)
        url = f"/api/admin/v1/Invoice/Fulfillment/{order.pk}"
        self.assertEqual(client.post(url, {"action": "resend"}, format="json").status_code, 400)
        response = client.post(url, {"action": "resend", "notificationState": "sent", "notificationAttempts": 1}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["result"]["notificationAttempts"], 2)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(ShipmentEvent.objects.filter(order=order, action="notification_manual_requested", actor=actor).count(), 2)

    @override_settings(SMSIR_ORDER_SHIPPED_TEMPLATE_ID=987)
    @patch("apps.smsir.verify_outcome", return_value="accepted")
    def test_explicit_send_is_allowed_for_test_order_but_not_during_active_attempt(self, send):
        order = new_invoice(status=Status.SHIPPED)
        order.is_test = True
        order.save(update_fields=["is_test"])
        actor = AdminUser.objects.create(username="operations", cellphone="09120002222")
        notice = ShipmentNotification.objects.create(order=order, state=Notice.SENDING, attempts=1)

        with self.assertRaises(fulfillment.FulfillmentError):
            fulfillment.change(order.pk, actor, "resend", {"notificationState": Notice.SENDING, "notificationAttempts": 1})
        self.assertFalse(shipment_notifications.finish(notice.pk, Notice.SENT, "accepted", expected_attempt=0))
        send.assert_not_called()

        ShipmentNotification.objects.filter(pk=notice.pk).update(state=Notice.SKIPPED, error="test_order")
        fulfillment.change(order.pk, actor, "resend", {"notificationState": Notice.SKIPPED, "notificationAttempts": 1})
        notice.refresh_from_db()
        self.assertEqual((notice.state, notice.attempts), (Notice.SENT, 2))
        send.assert_called_once()


class FulfillmentConcurrencyTests(TransactionTestCase):
    def test_parallel_admins_cannot_allocate_the_same_unit(self):
        if connection.vendor == "sqlite" and "mode=memory" in str(connection.settings_dict["NAME"]):
            self.skipTest("Requires PostgreSQL or file-backed SQLite to exercise blocking writes.")
        ShippingCarrier.objects.update_or_create(code="POST", defaults={"name": "پست", "tracking_url": "https://tracking.post.ir/"})
        order = new_invoice(status=Status.PREPARING)
        line = line_for(order)
        first = AdminUser.objects.create(username="first-admin", cellphone="09120002222")
        second = AdminUser.objects.create(username="second-admin", cellphone="09120003333")
        start = Barrier(2)

        def allocate(actor, code):
            close_old_connections()
            try:
                start.wait(timeout=5)
                fulfillment.change(order.pk, actor, "save", {
                    "carrierCode": "POST", "trackingCode": code,
                    "items": [{"id": line.pk, "quantity": Decimal("1")}],
                })
            except fulfillment.FulfillmentError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(allocate, (first, second), ("00111", "00112")))
        self.assertCountEqual(outcomes, [True, False])
        self.assertEqual(order.shipments.count(), 1)
