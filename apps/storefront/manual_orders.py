"""
Manual invoice short-link checkout (ManualOrder/<code>/*).

Lets a customer open a temporary 24-hour link created by an admin, fill any
missing profile/address/shipping fields, and pay using any active gateway
without signing in. Access is strictly scoped to the single linked Invoice.
"""
from __future__ import annotations

import re
import secrets
import string
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.parsers import MultiPartParser
from rest_framework.throttling import AnonRateThrottle

from apps import smsir
from apps.adminapi.paging import to_int
from apps.erp import store as erp_store
from apps.erp.connector import Refused
from apps.payhub import service as hub
from apps.payhub import snapppay
from apps.website.models import (
    CARD_TRANSFER,
    BankGateway,
    City,
    Customer,
    CustomerAddress,
    Invoice,
    ManualInvoiceLink,
    ProductVariant,
    Province,
    ShippingMethod,
)

from . import catalog, payments
from .account import answer
from .card_transfers import PENDING_MESSAGE, _notify as notify_card_transfer, _receipt_image
from .envelope import jalali
from .journey import change_checkout_stage, record_status
from .orders import S, _single_warehouse, delivery_cost, shipping_dict, snapshot_address
from .views import PublicView

LINK_TTL = timedelta(hours=24)
CODE_LENGTH = 8
CODE_ALPHABET = string.ascii_letters + string.digits
SMS_TEMPLATE_BODY = "مشتری گرامی. سفارش مورد نظر شما ایجاد و با مراجعه به لینک زیر میتوانید خرید خود را کامل کنید"
MSG_INVALID_MOBILE = "شماره موبایل معتبر نیست."
MSG_NOT_FOUND = "لینک سفارش یافت نشد یا نامعتبر است."
MSG_EXPIRED = "اعتبار این لینک ۲۴ ساعته به پایان رسیده است. لطفاً با پشتیبانی مانگ تماس بگیرید."


class ManualOrderThrottle(AnonRateThrottle):
    rate = "60/min"


def normalize_mobile(value) -> str:
    cleaned = "".join(ch for ch in str(value or "").translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    ) if ch.isdigit() or ch == "+")
    return smsir.normalize_mobile(cleaned)


def is_valid_mobile(mobile: str) -> bool:
    return bool(re.fullmatch(r"09[0-9]{9}", mobile))


def short_link_path(code: str) -> str:
    """Path segment passed to SMS.ir templates whose domain prefix is fixed (e.g. https://mong.ir/#LINK#)."""
    return f"o/{code}"


def short_link_url(code: str) -> str:
    """Full short link built from SITE_URL (e.g. https://dev.mong.ir/o/<code> or https://mong.ir/o/<code>)."""
    return f"{settings.SITE_URL.rstrip('/')}/{short_link_path(code)}"


def sms_message_text(link_or_code: str) -> str:
    value = (link_or_code or "").strip()
    if value.startswith(("http://", "https://")):
        url = value
    elif value.startswith("o/"):
        url = f"{settings.SITE_URL.rstrip('/')}/{value}"
    else:
        url = short_link_url(value)
    return f"{SMS_TEMPLATE_BODY}\n{url}"


def generate_unique_code() -> str:
    for _ in range(20):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if not ManualInvoiceLink.objects.filter(code=code).exists():
            return code
    raise RuntimeError("Could not allocate a unique manual invoice link code")


def create_or_refresh_link(invoice: Invoice, admin_user=None, *, rotate: bool = False) -> ManualInvoiceLink:
    now = timezone.now()
    link = ManualInvoiceLink.objects.filter(invoice=invoice).first()
    if link is None:
        return ManualInvoiceLink.objects.create(
            invoice=invoice,
            code=generate_unique_code(),
            expires_at=now + LINK_TTL,
            created_by=admin_user,
        )
    if rotate:
        link.code = generate_unique_code()
    link.expires_at = now + LINK_TTL
    if admin_user is not None:
        link.created_by = admin_user
    link.save(update_fields=["code", "expires_at", "created_by", "updated_at"])
    return link


def load_manual_bundle(product_ids) -> catalog.ProductBundle:
    """Loads products INCLUDING those with no photos (only_media=False) and without safety stock deduction (min_qty=0)."""
    bundle = catalog.ProductBundle.load(product_ids, with_images=True)
    bundle.only_media = False
    bundle.min_qty = 0.0
    return bundle


def _get_link(code: str, *, lock: bool = False) -> ManualInvoiceLink | None:
    if not code or not re.fullmatch(r"[A-Za-z0-9]{6,16}", code):
        return None
    qs = ManualInvoiceLink.objects.select_related(
        "invoice__customer", "invoice__shipping_method__type", "invoice__address",
    ).prefetch_related("invoice__lines", "invoice__payments")
    if lock:
        qs = qs.select_for_update()
    return qs.filter(code=code, invoice__is_manual=True, invoice__is_deleted=False).first()


def _active_gateways() -> list[dict]:
    gateways = []
    for key in payments.SUPPORTED:
        if (gateway := payments._active(key)) and payments._enabled(key):
            gateways.append((gateway, {
                "id": gateway.id,
                "name": gateway.bank.name,
                "iconUrl": payments._icon_url(gateway.bank.icon),
                "gatewayKey": key,
            }))
    if (gateway := payments._active(CARD_TRANSFER)) and gateway.card_number:
        gateways.append((gateway, {
            "id": gateway.id,
            "name": gateway.bank.name,
            "iconUrl": "",
            "gatewayKey": CARD_TRANSFER,
            "cardNumber": gateway.card_number,
            "instructions": gateway.instructions,
        }))
    gateways.sort(key=lambda item: (item[0].display_priority is None, item[0].display_priority or 0))
    return [payload for _, payload in gateways]


def _card_transfer_status(inv: Invoice) -> str | None:
    transfer = next((p for p in inv.payments.all() if p.gateway == CARD_TRANSFER), None)
    if not transfer:
        return None
    if transfer.verified_at is None:
        return "pending"
    return "approved" if transfer.is_success else "rejected"


def _order_status(link: ManualInvoiceLink) -> str:
    inv = link.invoice
    if inv.state == S.SUCCESSFUL:
        return "paid"
    if inv.state == S.CANCELLED:
        return "cancelled"
    if inv.state == S.SUSPENDED and _card_transfer_status(inv) == "pending":
        return "pending_card_transfer"
    if link.is_expired:
        return "expired"
    return "active"


def _missing_flags(inv: Invoice) -> dict:
    c = inv.customer
    has_name = bool((c.first_name or "").strip() and (c.last_name or "").strip())
    has_address = bool((inv.full_address or "").strip() and (inv.province_name or "").strip() and (inv.city_name or "").strip())
    if not has_address and inv.address_id:
        addr = inv.address
        has_address = bool(addr and addr.address.strip() and addr.province_id and addr.city_id)
    has_shipping = bool(inv.shipping_method_id)
    return {
        "name": not has_name,
        "address": not has_address,
        "shipping": not has_shipping,
    }


def _address_payload(inv: Invoice) -> dict:
    a = inv.address
    province_id = a.province_id if a else None
    city_id = a.city_id if a else None
    province_title = (
        Province.objects.filter(id=province_id).values_list("name", flat=True).first() or ""
        if province_id else inv.province_name
    )
    city_title = (
        City.objects.filter(id=city_id).values_list("name", flat=True).first() or ""
        if city_id else inv.city_name
    )
    recip_parts = (inv.recipient_name or "").split(None, 1)
    return {
        "provinceId": province_id,
        "provinceTitle": province_title or "",
        "cityId": city_id,
        "cityTitle": city_title or "",
        "address": (a.address if a else "") or inv.full_address or "",
        "zipCode": (a.zip_code if a else "") or inv.postal_code or "",
        "firstName": (a.first_name if a else "") or (recip_parts[0] if recip_parts else ""),
        "lastName": (a.last_name if a else "") or (recip_parts[1] if len(recip_parts) > 1 else ""),
        "mobile": (a.mobile if a else "") or inv.recipient_mobile or "",
        "isMyselfRecipient": a.is_myself_recipient if a else True,
        "title": a.title if a else "",
    }


def serialize_manual_order(link: ManualInvoiceLink) -> dict:
    inv = link.invoice
    c = inv.customer
    lines = list(inv.lines.all())
    bundle = load_manual_bundle(ln.product_id for ln in lines)

    variant_map: dict[int, tuple[int, catalog.Variant, float]] = {}
    for pid in {ln.product_id for ln in lines} & bundle.products.keys():
        for v in bundle.visible_variants(pid):
            variant_map[v.id] = (pid, v, bundle.variant_stock(pid, v))

    cart_for_shipping = [(ln.variant_id, ln.qty, ln.name) for ln in lines]
    one_source = _single_warehouse(cart_for_shipping)
    methods = ShippingMethod.objects.filter(is_deleted=False).select_related("type").order_by("id")
    shipping_methods = [shipping_dict(m) for m in methods if one_source or not m.source_dependent]

    items = []
    stock_errors = []
    for ln in lines:
        p = bundle.products.get(ln.product_id)
        found = variant_map.get(ln.variant_id)
        images = bundle.color_images(ln.product_id, found[1]) if found else []
        available = found[2] if found else 0.0
        qty = float(ln.qty)
        issue = None
        if inv.state == S.PRE_INVOICE and (not found or available < qty):
            issue = "موجودی این کالا در حال حاضر کافی نیست." if available > 0 else "موجودی این کالا به اتمام رسیده است."
            stock_errors.append(issue)
        image_url = images[0]["mediaUrl"] if images else None
        items.append({
            "id": ln.id,
            "productId": ln.product_id,
            "variantId": ln.variant_id,
            "barcode": ln.barcode,
            "productCode": p.barcode if p else "",
            "slug": p.slug if p else "",
            "name": ln.name or (p.title if p else ""),
            "colorId": ln.color_id,
            "colorName": ln.color_name or "-",
            "colorValue": ln.color_value or "",
            "sizeName": ln.size_name or "-",
            "qty": qty,
            "availableQty": available,
            "stockIssue": issue,
            "price": ln.price,
            "reduction": float(ln.reduction),
            "priceAfterReduction": ln.price_after_reduction,
            "totalPrice": round(ln.price * qty),
            "totalPriceAfterReduction": round(ln.price_after_reduction * qty),
            "hasImage": bool(image_url),
            "image": image_url,
        })

    status = _order_status(link)
    return {
        "code": link.code,
        "status": status,
        "expiresAt": link.expires_at.isoformat(),
        "expiresAtPersian": jalali(link.expires_at, with_time=True),
        "invoiceId": inv.id,
        "invoiceNumber": inv.number or str(inv.id),
        "invoiceState": inv.state,
        "createdAtPersian": jalali(inv.created, with_time=True),
        "paidAtPersian": jalali(inv.paid_at, with_time=True) if inv.paid_at else None,
        "description": inv.description or "",
        "amount": inv.amount,
        "reductionAmount": inv.reduction_amount,
        "amountAfterReduction": inv.amount - inv.reduction_amount,
        "deliveryAmount": inv.delivery_amount,
        "deductionAmount": inv.deduction_amount,
        "payableAmount": inv.payable_amount,
        "shippingMethodId": inv.shipping_method_id,
        "shippingMethodName": inv.shipping_method.name if inv.shipping_method else "",
        "customer": {
            "firstName": c.first_name or "",
            "lastName": c.last_name or "",
            "cellPhone": c.cellphone or "",
        },
        "address": _address_payload(inv),
        "missing": _missing_flags(inv),
        "hasStockIssue": bool(stock_errors),
        "items": items,
        "shippingMethods": shipping_methods,
        "gateways": _active_gateways() if status == "active" else [],
        "cardTransferStatus": _card_transfer_status(inv),
    }


def _recompute_totals(inv: Invoice) -> None:
    lines = list(inv.lines.all())
    amount = sum(int(ln.price * ln.qty) for ln in lines)
    after = sum(int(ln.price_after_reduction * ln.qty) for ln in lines)
    delivery = delivery_cost(inv.shipping_method, after)
    inv.amount = amount
    inv.reduction_amount = amount - after
    inv.delivery_amount = delivery
    inv.payable_amount = max(0, after + delivery - inv.deduction_amount)


def _out_of_stock_manual(inv: Invoice) -> bool:
    lines = list(inv.lines.all())
    stock = dict(
        erp_store.online_stock().filter(variant__in=[ln.variant_id for ln in lines])
        .values("variant_id").annotate(total=Sum("qty")).values_list("variant_id", "total")
    )
    known = set(ProductVariant.objects.filter(id__in=[ln.variant_id for ln in lines]).values_list("id", flat=True))
    return any(ln.variant_id in known and stock.get(ln.variant_id, Decimal(0)) < ln.qty for ln in lines)


# -----------------------------------------------------------------------------
# Public short-link endpoints (no login required, scoped to single invoice)
# -----------------------------------------------------------------------------
class ManualOrderSessionView(PublicView):
    """Issues a 24-hour customer JWT scoped to this manual invoice so the existing /basket page opens logged in."""

    throttle_classes = [ManualOrderThrottle]

    def post(self, request, code: str):
        from .account import issue_token

        link = _get_link(code)
        if not link:
            return answer(None, 404, MSG_NOT_FOUND)
        inv = link.invoice
        if inv.state == S.SUCCESSFUL:
            return answer({"status": "paid", "invoiceNumber": inv.number or str(inv.id)}, 409, "این سفارش قبلاً پرداخت شده است.")
        if inv.state == S.CANCELLED:
            return answer({"status": "cancelled", "invoiceNumber": inv.number or str(inv.id)}, 409, "این سفارش لغو شده است.")
        if inv.state == S.SUSPENDED and _card_transfer_status(inv) == "pending":
            return answer({"status": "pending_card_transfer", "invoiceNumber": inv.number or str(inv.id)}, 409, "رسید کارت‌به‌کارت این سفارش در انتظار بررسی است.")
        if link.is_expired:
            return answer({"status": "expired", "invoiceNumber": inv.number or str(inv.id)}, 410, MSG_EXPIRED)

        customer = inv.customer
        if not customer.is_active:
            return answer(None, 403, "دسترسی این حساب کاربری مسدود شده است.")

        ttl_hours = max(1, min(24, int((link.expires_at - timezone.now()).total_seconds() // 3600) + 1))
        token_data = issue_token(customer, hours=ttl_hours, manual_invoice_id=inv.id)
        response = answer({
            **token_data,
            "status": "active",
            "invoiceId": inv.id,
            "invoiceNumber": inv.number or str(inv.id),
            "redirectTo": "/basket?tab=1",
        }, message="نشست سفارش ایجاد شد.")
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Referrer-Policy"] = "no-referrer"
        return response


class ManualOrderDetailView(PublicView):
    throttle_classes = [ManualOrderThrottle]

    def get(self, request, code: str):
        link = _get_link(code)
        if not link:
            return answer(None, 404, MSG_NOT_FOUND)
        response = answer(serialize_manual_order(link))
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Referrer-Policy"] = "no-referrer"
        return response


class ManualOrderUpdateDetailsView(PublicView):
    throttle_classes = [ManualOrderThrottle]

    @transaction.atomic
    def post(self, request, code: str):
        link = _get_link(code, lock=True)
        if not link:
            return answer(None, 404, MSG_NOT_FOUND)
        inv = Invoice.objects.select_for_update().select_related("customer", "shipping_method__type", "address").get(pk=link.invoice_id)
        if inv.state != S.PRE_INVOICE:
            return answer(None, 409, "این سفارش دیگر قابل ویرایش نیست.")
        if link.is_expired:
            return answer(None, 410, MSG_EXPIRED)

        d = request.data if isinstance(request.data, dict) else {}
        customer: Customer = Customer.objects.select_for_update().get(pk=inv.customer_id)

        # Customer name (required to complete order; updates profile when provided)
        if "firstName" in d or "lastName" in d:
            first = str(d.get("firstName") if "firstName" in d else customer.first_name).strip()
            last = str(d.get("lastName") if "lastName" in d else customer.last_name).strip()
            if "firstName" in d and "lastName" in d and (not first or not last):
                return answer(None, 400, "وارد کردن نام و نام خانوادگی الزامی است.")
            changed = []
            if first and first != customer.first_name:
                customer.first_name = first
                changed.append("first_name")
            if last and last != customer.last_name:
                customer.last_name = last
                changed.append("last_name")
            if changed:
                customer.last_modified = timezone.now()
                customer.save(update_fields=[*changed, "last_modified"])

        # Address (creates or updates a CustomerAddress record and snapshots it on Invoice)
        if isinstance(d.get("address"), dict):
            ad = d["address"]
            province = Province.objects.filter(id=to_int(ad.get("provinceId")), is_deleted=False).first()
            city = City.objects.filter(id=to_int(ad.get("cityId")), is_deleted=False).first()
            street = str(ad.get("address") or "").strip()
            if not province or not city or city.province_id != province.id:
                return answer(None, 400, "استان و شهر را انتخاب کنید.")
            if not street:
                return answer(None, 400, "نشانی دقیق پستی الزامی است.")
            zip_code = "".join(ch for ch in str(ad.get("zipCode") or "").translate(
                str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
            ) if ch.isdigit())[:10]
            if zip_code and len(zip_code) != 10:
                return answer(None, 400, "کد پستی باید ۱۰ رقم باشد.")
            is_myself = bool(ad.get("isMyselfRecipient", True))
            rec_first = customer.first_name if is_myself else str(ad.get("firstName") or "").strip()
            rec_last = customer.last_name if is_myself else str(ad.get("lastName") or "").strip()
            rec_mobile = customer.cellphone if is_myself else normalize_mobile(ad.get("mobile"))
            if not is_myself and not is_valid_mobile(rec_mobile):
                return answer(None, 400, "شماره موبایل گیرنده معتبر نیست.")

            addr = inv.address
            if addr is None or addr.customer_id != customer.id:
                addr = CustomerAddress(customer=customer, created=timezone.now())
                if not customer.addresses.filter(is_deleted=False, is_default=True).exists():
                    addr.is_default = True
            addr.province = province
            addr.city = city
            addr.address = street
            addr.zip_code = zip_code
            addr.first_name = rec_first or customer.first_name
            addr.last_name = rec_last or customer.last_name
            addr.mobile = rec_mobile or customer.cellphone
            addr.is_myself_recipient = is_myself
            addr.title = str(ad.get("title") or addr.title or "آدرس سفارش").strip()[:255]
            addr.last_modified = timezone.now()
            addr.save()
            inv.address = addr
            snapshot_address(inv, addr)

        # Shipping method
        if "shippingMethodId" in d and d.get("shippingMethodId"):
            mid = to_int(d.get("shippingMethodId"))
            method = ShippingMethod.objects.filter(id=mid, is_deleted=False).select_related("type").first()
            if not method:
                return answer(None, 404, "روش ارسال انتخاب‌شده یافت نشد.")
            inv.shipping_method = method

        if "description" in d:
            inv.description = str(d.get("description") or "")[:2000]

        _recompute_totals(inv)
        inv.save()

        missing = _missing_flags(inv)
        if not any(missing.values()):
            change_checkout_stage(Invoice.objects.filter(pk=inv.pk, state=S.PRE_INVOICE), Invoice.CheckoutStage.READY)

        link.refresh_from_db()
        response = answer(serialize_manual_order(link), message="اطلاعات سفارش ذخیره شد.")
        response["Cache-Control"] = "private, no-store"
        return response


class ManualOrderSnappEligibleView(PublicView):
    throttle_classes = [ManualOrderThrottle]

    def get(self, request, code: str):
        link = _get_link(code)
        if not link or link.is_expired or link.invoice.state != S.PRE_INVOICE:
            return answer(payments.NOT_ELIGIBLE)
        if not payments._enabled(payments.SNAPPPAY):
            return answer(payments.NOT_ELIGIBLE)
        return answer(payments._eligibility(link.invoice.payable_amount))


class ManualOrderPayView(PublicView):
    throttle_classes = [ManualOrderThrottle]

    def post(self, request, code: str):
        link = _get_link(code)
        if not link:
            return answer(None, 404, MSG_NOT_FOUND)
        inv = link.invoice
        if inv.state != S.PRE_INVOICE:
            return answer(None, 409, "این سفارش قبلاً پرداخت یا لغو شده است.")
        if link.is_expired:
            return answer(None, 410, MSG_EXPIRED)

        missing = _missing_flags(inv)
        if missing["name"]:
            return answer(None, 400, "لطفاً ابتدا نام و نام خانوادگی خود را تکمیل کنید.")
        if missing["address"]:
            return answer(None, 400, "لطفاً ابتدا آدرس تحویل سفارش را ثبت کنید.")
        if missing["shipping"]:
            return answer(None, 400, "لطفاً روش ارسال را انتخاب کنید.")
        if _out_of_stock_manual(inv):
            return answer(None, 409, "موجودی یکی از کالاهای این سفارش کافی نیست. لطفاً با پشتیبانی تماس بگیرید.")
        if inv.payable_amount <= 0:
            return answer(None, 400, "این فاکتور مبلغی برای پرداخت آنلاین ندارد.")

        d = request.data if isinstance(request.data, dict) else {}
        gateway_id = to_int(d.get("gatewayId"))
        g = BankGateway.objects.filter(id=gateway_id, is_deleted=False, removed_at__isnull=True).select_related("bank").first()
        key = g.bank.key if g else None
        if key not in payments.SUPPORTED or not payments._enabled(key):
            return answer(None, 400, "درگاه پرداخت انتخاب‌شده فعال نیست.")

        if key == payments.SNAPPPAY:
            if inv.gift_card_number:
                return answer(None, 409, "امکان استفاده همزمان از کارت هدیه و اعتبار اسنپ‌پی وجود ندارد.")
            if not snapppay.configured():
                return answer(None, 400, "درگاه اسنپ‌پی فعال نیست.")

        change_checkout_stage(Invoice.objects.filter(pk=inv.pk, state=S.PRE_INVOICE), Invoice.CheckoutStage.PAYING)
        try:
            url = payments._start_payment(inv, key)
        except hub.Refused as exc:
            change_checkout_stage(
                Invoice.objects.filter(pk=inv.pk, state=S.PRE_INVOICE, checkout_stage=Invoice.CheckoutStage.PAYING),
                Invoice.CheckoutStage.FAILED,
            )
            return answer(None, 502, exc.message)
        except Exception:
            change_checkout_stage(
                Invoice.objects.filter(pk=inv.pk, state=S.PRE_INVOICE, checkout_stage=Invoice.CheckoutStage.PAYING),
                Invoice.CheckoutStage.FAILED,
            )
            return answer(None, 502, hub.CONNECTION_FAILED)
        return answer({"url": url}, message="در حال انتقال به درگاه پرداخت...")


class ManualOrderCardTransferView(PublicView):
    throttle_classes = [ManualOrderThrottle]
    parser_classes = [MultiPartParser]

    @transaction.atomic
    def post(self, request, code: str):
        link = _get_link(code, lock=True)
        if not link:
            return answer(None, 404, MSG_NOT_FOUND)
        inv = Invoice.objects.select_for_update().select_related("customer").get(pk=link.invoice_id)
        if inv.state == S.SUSPENDED and inv.payments.filter(gateway=CARD_TRANSFER, verified_at__isnull=True).exists():
            return answer({"invoiceNumber": inv.number or str(inv.pk)}, message=PENDING_MESSAGE)
        if inv.state != S.PRE_INVOICE or inv.payable_amount <= 0:
            return answer(None, 409, "امکان ثبت رسید برای این فاکتور وجود ندارد.")
        if link.is_expired:
            return answer(None, 410, MSG_EXPIRED)

        missing = _missing_flags(inv)
        if missing["name"] or missing["address"] or missing["shipping"]:
            return answer(None, 400, "ابتدا مشخصات، آدرس و روش ارسال را تکمیل کنید.")

        gateway_id = request.data.get("gatewayId", "")
        if not str(gateway_id).isascii() or not str(gateway_id).isdecimal():
            return answer(None, 400, "روش پرداخت کارت‌به‌کارت معتبر نیست.")
        gateway = (BankGateway.objects.filter(pk=gateway_id, bank__key=CARD_TRANSFER, is_deleted=False, removed_at__isnull=True)
                   .exclude(card_number="").first())
        if not gateway:
            return answer(None, 409, "روش پرداخت کارت‌به‌کارت فعال نیست.")
        if str(request.data.get("amount")) != str(inv.payable_amount):
            return answer(None, 409, "مبلغ فاکتور تغییر کرده است. لطفاً صفحه را تازه‌سازی کنید.")
        try:
            image = _receipt_image(request.FILES.get("receipt"))
        except ValueError as exc:
            return answer(None, 400, str(exc))
        from apps.website.models import CardTransferReceipt, InvoicePayment

        payment = InvoicePayment.objects.create(
            invoice=inv, gateway=CARD_TRANSFER, amount=inv.payable_amount,
            reference=f"card-transfer-{inv.pk}",
        )
        CardTransferReceipt.objects.create(payment=payment, image=image)
        inv.state = S.SUSPENDED
        inv.status_changed_at = timezone.now()
        inv.save(update_fields=["state", "status_changed_at", "last_modified"])
        record_status(inv, "ارسال رسید کارت‌به‌کارت (فاکتور دستی)")
        notify_card_transfer("CARD_TRANSFER_RECEIVED", inv, include_admins=True)
        return answer({"invoiceNumber": inv.number or str(inv.pk)}, message=PENDING_MESSAGE)
