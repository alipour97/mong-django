"""Site-owned order fulfillment. Every mutation starts by locking the invoice."""
import re
from collections import Counter
from urllib.parse import quote, urlsplit

from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.utils import timezone

from apps import smsir
from apps.website.models import (
    Branch, Invoice, Shipment, ShipmentEvent, ShipmentItem, ShipmentNotification, ShippingCarrier,
)
from . import catalog
from .envelope import jalali

Status = Invoice.Fulfillment
TRACKING_CODE = re.compile(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*")
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
PAID = Q(state=Invoice.State.SUCCESSFUL, number__isnull=False, is_deleted=False) & ~Q(number="")
ELIGIBLE = PAID & (Q(shipping_method__type__key__isnull=True) | ~Q(shipping_method__type__key__iexact="InPerson"))


class FulfillmentError(Exception):
    pass


def eligible(order):
    method = order.shipping_method
    return bool(order.state == Invoice.State.SUCCESSFUL and order.number and not order.is_deleted
                and not (method and method.type and method.type.key.lower() == "inperson"))


def lock_order(order_id):
    # SQLite has no SELECT FOR UPDATE. A first-statement write acquires its writer lock;
    # on PostgreSQL the same statement locks just this invoice until the transaction ends.
    if not Invoice.objects.filter(pk=order_id, is_deleted=False).update(fulfillment_status=F("fulfillment_status")):
        raise Invoice.DoesNotExist
    return Invoice.objects.select_related("shipping_method__type").get(pk=order_id)


def audit(order_id, action, actor=None, shipment_id=None, **details):
    ShipmentEvent.objects.create(order_id=order_id, actor=actor, action=action, shipment_id=shipment_id, details=details)


def parcel_query():
    return Shipment.objects.select_related("carrier", "branch").prefetch_related(
        Prefetch("items", queryset=ShipmentItem.objects.select_related("order_item")),
    )


def code_value(raw):
    code = raw.strip().translate(DIGITS)
    if len(code) > 80 or not TRACKING_CODE.fullmatch(code):
        raise FulfillmentError("کد رهگیری باید شامل حروف انگلیسی یا اعداد باشد. خط تیره و ممیز در میان کد مجاز است.")
    return code


def tracking_url(carrier, code):
    def secure(url):
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password

    base = carrier.tracking_url
    template = carrier.tracking_url_template
    if not secure(base):
        return None
    if template and "{tracking_code}" in template:
        url = template.replace("{tracking_code}", quote(code, safe=""))
        if secure(url) and urlsplit(url).netloc == urlsplit(base).netloc:
            return url
    return base


def item_data(line, quantity, bundle):
    images = bundle.color_gallery.get(line.product_id, {}).get(line.color_id, [])
    return {"id": line.id, "name": line.name, "color": line.color_name, "size": line.size_name,
            "quantity": float(quantity), "image": images[0] if images else None}


def parcels_data(parcels, bundle, admin=False):
    result = []
    for index, parcel in enumerate(parcels, 1):
        row = {"id": parcel.pk, "number": index, "carrierCode": parcel.carrier.code, "carrierName": parcel.carrier.name,
               "trackingCode": parcel.tracking_code, "trackingUrl": tracking_url(parcel.carrier, parcel.tracking_code),
               "items": [item_data(item.order_item, item.quantity, bundle) for item in parcel.items.all()]}
        if admin:
            row.update(branchId=parcel.branch_id, branchName=parcel.branch.title if parcel.branch else None,
                       createdAt=jalali(parcel.created_at))
        result.append(row)
    return result


def workflow(order):
    if not eligible(order):
        return None
    return {"status": order.fulfillment_status,
            "registeredAt": jalali(order.registered_at, with_time=False) if order.registered_at else None,
            "preparingAt": jalali(order.preparing_at, with_time=False) if order.preparing_at else None,
            "shippedAt": jalali(order.shipped_at, with_time=False) if order.shipped_at else None}


def customer_packages(order, bundle):
    if eligible(order) and order.fulfillment_status == Status.SHIPPED:
        return parcels_data(parcel_query().filter(order=order), bundle)
    return []


def panel(order, *, can_manage):
    state = workflow(order)
    if state is None:
        raise FulfillmentError("این فاکتور قابل ارسال نیست.")
    lines = list(order.lines.filter(qty__gt=0))
    parcels = list(parcel_query().filter(order=order))
    totals = Counter()
    for parcel in parcels:
        for item in parcel.items.all():
            totals[item.order_item_id] += item.quantity
    bundle = catalog.ProductBundle.load(line.product_id for line in lines)
    total = sum(line.qty for line in lines)
    allocated = sum(totals.values())
    notification, notification_result, notification_attempts = (ShipmentNotification.objects.filter(order=order)
        .values_list("state", "error", "attempts").first() or (None, None, 0))
    return {**state, "invoiceNumber": order.number, "canManage": can_manage,
            "total": float(total), "allocated": float(allocated), "remaining": float(total - allocated),
            "notification": notification, "notificationAttempts": notification_attempts,
            "notificationSkipReason": notification_result if notification == ShipmentNotification.State.SKIPPED else None,
            "shipments": parcels_data(parcels, bundle, admin=True),
            "lines": [{**item_data(line, line.qty, bundle), "remaining": float(line.qty - totals[line.id])} for line in lines],
            "carriers": list(ShippingCarrier.objects.filter(is_active=True).values("code", "name")),
            "branches": list(Branch.objects.values("id", "title"))}


def prepare(order, actor):
    if order.fulfillment_status == Status.PREPARING:
        return
    if order.fulfillment_status not in (None, Status.REGISTERED):
        raise FulfillmentError("سفارش قبلاً ارسال شده است.")
    legacy = order.fulfillment_status is None
    order.fulfillment_status = Status.PREPARING
    order.preparing_at = timezone.now()
    order.save(update_fields=["fulfillment_status", "preparing_at"])
    audit(order.pk, "preparing", actor, legacy=legacy)
    if legacy:
        ShipmentNotification.objects.create(order=order, state=ShipmentNotification.State.SKIPPED, error="historical_order")


def package_snapshot(parcel):
    return {"carrier": parcel.carrier.code, "trackingCode": parcel.tracking_code, "branchId": parcel.branch_id,
            "items": [{"id": i.order_item_id, "quantity": str(i.quantity)} for i in parcel.items.all()]}


def find_package(order, package_id):
    if package_id is None:
        raise FulfillmentError("مرسوله را مشخص کنید.")
    return order.shipments.select_related("carrier").get(pk=package_id)


def ensure_preparing(order):
    if order.fulfillment_status != Status.PREPARING:
        raise FulfillmentError("مدیریت اقلام مرسوله فقط در مرحله آماده‌سازی امکان‌پذیر است.")


def ensure_unique(order, carrier, code, package_id):
    if order.shipments.filter(carrier=carrier, tracking_code=code).exclude(pk=package_id).exists():
        raise FulfillmentError("این کد رهگیری قبلاً برای همین شرکت در سفارش ثبت شده است.")


def save_package(order, actor, data, package_id=None):
    ensure_preparing(order)
    parcel = find_package(order, package_id) if package_id is not None else Shipment(order=order, created_by=actor)
    before = package_snapshot(parcel) if parcel.pk else None
    carrier = ShippingCarrier.objects.filter(code=data["carrierCode"]).first()
    if not carrier or not (carrier.is_active or carrier.pk == parcel.carrier_id):
        raise FulfillmentError("شرکت حمل‌ونقل معتبر و فعال را انتخاب کنید.")
    code = code_value(data["trackingCode"])
    if not tracking_url(carrier, code):
        raise FulfillmentError("آدرس سامانه رهگیری این شرکت معتبر نیست.")
    ensure_unique(order, carrier, code, parcel.pk)
    branch_id = data.get("branchId")
    if branch_id is not None and not Branch.objects.filter(pk=branch_id).exists():
        raise FulfillmentError("شعبه انتخاب شده معتبر نیست.")
    lines = dict(order.lines.filter(qty__gt=0).values_list("pk", "qty"))
    allocated = allocations(order, excluding=parcel.pk)
    quantities = {}
    for item in data["items"]:
        line_id, quantity = item["id"], item["quantity"]
        if line_id in quantities or line_id not in lines or quantity + allocated[line_id] > lines[line_id]:
            raise FulfillmentError("ردیف تکراری، خارج از سفارش یا بیش از تعداد باقی‌مانده است.")
        quantities[line_id] = quantity
    parcel.carrier, parcel.tracking_code, parcel.branch_id = carrier, code, branch_id
    parcel.save()
    parcel.items.all().delete()
    ShipmentItem.objects.bulk_create([
        ShipmentItem(shipment=parcel, order_item_id=line_id, quantity=qty) for line_id, qty in quantities.items()
    ])
    audit(order.pk, "package_updated" if before else "package_created", actor, parcel.pk,
          before=before, after=package_snapshot(parcel))


def allocations(order, excluding=None):
    result = Counter()
    rows = ShipmentItem.objects.filter(shipment__order=order).exclude(shipment_id=excluding)
    for item_id, qty in rows.values_list("order_item_id", "quantity"):
        result[item_id] += qty
    return result


def send_notification_after_commit(notification_id):
    from .shipment_notifications import deliver

    transaction.on_commit(lambda: deliver(notification_id), robust=True)


def finalize(order, actor):
    if order.fulfillment_status == Status.SHIPPED:
        return
    ensure_preparing(order)
    lines = dict(order.lines.filter(qty__gt=0).values_list("pk", "qty"))
    parcels = list(parcel_query().filter(order=order))
    allocated = Counter()
    for parcel in parcels:
        items = list(parcel.items.all())
        if not items or not tracking_url(parcel.carrier, parcel.tracking_code) or not TRACKING_CODE.fullmatch(parcel.tracking_code):
            raise FulfillmentError("اطلاعات یک یا چند مرسوله ناقص است.")
        for item in items:
            allocated[item.order_item_id] += item.quantity
    if not lines or dict(allocated) != lines:
        raise FulfillmentError("ابتدا اطلاعات ارسال همه اقلام سفارش را ثبت کنید.")
    order.fulfillment_status = Status.SHIPPED
    order.shipped_at = timezone.now()
    order.save(update_fields=["fulfillment_status", "shipped_at"])
    notification, _ = ShipmentNotification.objects.get_or_create(
        order=order, defaults={"state": ShipmentNotification.State.SKIPPED if order.is_test else ShipmentNotification.State.PENDING,
                               "error": "test_order" if order.is_test else ""},
    )
    audit(order.pk, "finalized", actor)
    if notification.state == ShipmentNotification.State.PENDING:
        send_notification_after_commit(notification.pk)


def request_notification(order, actor, data, *, manual):
    if order.fulfillment_status != Status.SHIPPED:
        raise FulfillmentError("ارسال پیامک فقط برای سفارش نهایی‌شده امکان‌پذیر است.")
    notification = ShipmentNotification.objects.filter(order=order).first()
    if not manual and (not notification or notification.state != ShipmentNotification.State.FAILED):
        raise FulfillmentError("این پیامک در وضعیت قابل تلاش مجدد نیست.")
    state = notification.state if notification else None
    attempts = notification.attempts if notification else 0
    if manual:
        if state == ShipmentNotification.State.SENDING:
            raise FulfillmentError("ارسال قبلی در حال انجام است.")
        if (data["notificationState"], data["notificationAttempts"]) != (state, attempts):
            raise FulfillmentError("وضعیت پیامک تغییر کرده است. دوباره آن را بررسی و تأیید کنید.")
        if not smsir.template("ORDER_SHIPPED").enabled:
            raise FulfillmentError("شناسه قالب «ارسال سفارش» را در تنظیمات پیامک وارد کنید.")

    if notification:
        updates = {"state": ShipmentNotification.State.PENDING, "error": ""}
        if manual:
            updates["manually_requested"] = True
        changed = ShipmentNotification.objects.filter(pk=notification.pk, state=state, attempts=attempts).update(**updates)
        if not changed:
            raise FulfillmentError("وضعیت پیامک تغییر کرده است. دوباره آن را بررسی و تأیید کنید.")
    else:
        notification = ShipmentNotification.objects.create(order=order, manually_requested=True)
    audit(order.pk, "notification_manual_requested" if manual else "notification_requeued", actor,
          previous_state=state, previous_attempts=attempts)
    send_notification_after_commit(notification.pk)


@transaction.atomic
def change(order_id, actor, action, data, package_id=None):
    order = lock_order(order_id)
    if not eligible(order):
        raise FulfillmentError("این فاکتور قابل ارسال نیست.")
    if action == "prepare":
        prepare(order, actor)
    elif action == "finalize":
        finalize(order, actor)
    elif action == "save":
        save_package(order, actor, data, package_id)
    elif action == "delete":
        ensure_preparing(order)
        parcel = find_package(order, package_id)
        audit(order.pk, "package_deleted", actor, parcel.pk, before=package_snapshot(parcel))
        parcel.delete()
    elif action == "correct":
        if order.fulfillment_status != Status.SHIPPED:
            raise FulfillmentError("اصلاح کد رهگیری فقط برای ارسال نهایی‌شده است.")
        parcel = find_package(order, package_id)
        code = code_value(data["trackingCode"])
        if code != parcel.tracking_code:
            ensure_unique(order, parcel.carrier, code, parcel.pk)
            audit(order.pk, "tracking_corrected", actor, parcel.pk, before=parcel.tracking_code,
                  after=code, reason=data["reason"])
            parcel.tracking_code = code
            parcel.save(update_fields=["tracking_code", "updated_at"])
    elif action in ("retry", "resend"):
        request_notification(order, actor, data, manual=action == "resend")
    return order
