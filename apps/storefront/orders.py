"""
Cart, pre-invoice and the customer's orders (Invoice/*, ShipingMethod/*), as api.mong.ir.

The cart lives in the browser. At checkout the site posts it to Invoice/Add,
which (re)builds the customer's one pre-invoice: each line is a variant
(productVariantId), priced from the sales software and capped at the online
stock less the safety stock. Lines that are gone or short come back in
failedItems ({productVariantId: message}); a short line is kept at the stock
left. Delivery costs the method's fixed cost when its type includes costs.

Any failed line makes the whole request answer 409 with failedItems (the
pre-invoice is still saved with what is left), so the site always tells the
customer and drops those lines before paying. A pre-invoice gets its invoice
number when it is created (see assign_number).

The Invoice/* endpoints answer HTTP 200 with the status in statusCode, as the
old InvoiceController did: the site reads 403/409/404 there (with no
pre-invoice, statusCode 404 makes it push the guest cart to the server).

Gift cards and coupons are checked with the sales software (a connector that has
none refuses them), and take their amount off what the customer pays.

    POST Invoice/Add {productVariants: [{productVariantId, qty, name}], ShippingMethodId, description, gcNum?, serial?}
         -> {id, payableAmount, shippingMethodId, failedItems}
    GET  Invoice/GetLastPreInvoice | Invoice/SoftDelete/<id> | Invoice/GetAllCustomerInvoice?invoiceType=
    GET  Invoice/GetCustomerInvoiceById/<id>      POST Invoice/ClearCart
    GET  Coupon/Validation?serial=                GET  GiftCard/GetAll
    POST ShipingMethod/GetAllShipingMethod [{productVariantId, qty, name}]
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.erp import vouchers
from apps.erp.connector import Held, Refused
from apps.erp.store import online_stock
from apps.website.models import CARD_TRANSFER, City, Customer, CustomerAddress, Invoice, InvoiceLine, ProductVariant, Province, ShippingMethod, SiteSetting

from . import catalog, fulfillment
from .account import CustomerView, answer
from .envelope import MSG_FETCHED, _g2j, envelope, jalali
from .journey import change_checkout_stage

S = Invoice.State


def reply(data=None, status: int = 200, message: str | None = None):
    """Invoice/* style: always HTTP 200, the outcome in statusCode."""
    return envelope(data, status_code=status, message=message or MSG_FETCHED, http_status=200)

FIRST_IN_MONTH = 101
WITH_DELIVERY, BEFORE_REDUCTION = 1, 1  # SiteSetting.gift_card_use_type, coupon_calculation_type


def number_prefix(at) -> str:
    """Persian year without the thousands digit and the month: 1405/08 -> "40508"."""
    local = timezone.localtime(at)
    jy, jm, _ = _g2j(local.year, local.month, local.day)
    return f"{jy % 1000:03d}{jm:02d}"


def assign_number(inv: Invoice) -> str:
    """Gives the invoice the next number of its month (prefix + sequence from 101). Call inside a transaction."""
    if inv.number:
        return inv.number
    prefix = number_prefix(inv.created or timezone.now())
    # Lock the month's invoices so two payments at once cannot take the same number.
    taken = list(Invoice.objects.select_for_update().filter(number__startswith=prefix).values_list("number", flat=True))
    seqs = [int(n[len(prefix):]) for n in taken if n[len(prefix):].isdigit()]
    inv.number = f"{prefix}{max(seqs + [FIRST_IN_MONTH - 1]) + 1}"
    inv.save(update_fields=["number"])
    return inv.number


def _int(value) -> int | None:
    return int(value) if str(value if value is not None else "").lstrip("-").isdigit() else None


def _cart(raw) -> list[tuple[int, Decimal, str]]:
    """[(productVariantId, qty, name)] with repeated variants merged."""
    merged: dict[int, list] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        vid, qty = _int(item.get("productVariantId")), item.get("qty")
        try:
            qty = Decimal(str(qty))
        except Exception:
            continue
        if vid is None or qty <= 0:
            continue
        line = merged.setdefault(vid, [Decimal(0), str(item.get("name") or "")])
        line[0] += qty
    return [(vid, q, name) for vid, (q, name) in merged.items()]


def _bundle_for(variant_ids) -> tuple[catalog.ProductBundle, dict[int, tuple[int, catalog.Variant]]]:
    """The products of the given variants, and variant id -> (site product id, variant)."""
    wanted = set(variant_ids)
    pids = ProductVariant.objects.filter(id__in=wanted).values_list("product_id", flat=True)
    bundle = catalog.ProductBundle.load(set(pids))
    found = {}
    for pid in bundle.products:
        for v in bundle.visible_variants(pid):
            if v.id in wanted:
                found[v.id] = (pid, v)
    return bundle, found


# -----------------------------------------------------------------------------
# Shipping
# -----------------------------------------------------------------------------
def is_free_shipping(method: ShippingMethod | None, order_amount: int | None) -> bool:
    if not method or order_amount is None:
        return False
    return bool(
        method.free_shipping_enabled
        and method.free_shipping_threshold > 0
        and order_amount > method.free_shipping_threshold
    )


def delivery_cost(method: ShippingMethod | None, order_amount: int | None = None) -> int:
    if not method or not method.type or not method.type.include_costs:
        return 0
    if is_free_shipping(method, order_amount):
        return 0
    return method.fixed_cost


def _single_warehouse(cart) -> bool:
    """Whether one online warehouse has every cart line in stock (needed by methods that depend on the source)."""
    if not cart:
        return True
    stock: dict[int, dict[int, float]] = {}
    for variant, wh, qty in (
        online_stock().filter(variant_id__in=[v for v, _, _ in cart])
        .values("variant_id", "warehouse_id").annotate(q=Sum("qty")).values_list("variant_id", "warehouse_id", "q")
    ):
        stock.setdefault(wh, {})[variant] = float(qty or 0)
    return any(all(per_wh.get(v, 0) >= float(q) for v, q, _ in cart) for per_wh in stock.values())


def shipping_dict(m: ShippingMethod) -> dict:
    return {
        "id": m.id, "name": m.name, "fixedCost": m.fixed_cost, "insuranceCost": m.insurance_cost,
        "taxAmount": m.tax_amount, "variableFee": m.variable_fee, "description": m.description,
        "icon": catalog.absolute_url(catalog.site_images.site_media_url(m.icon)) if m.icon else "",
        "requiresInsurance": m.requires_insurance, "shippingMethodType": m.type.key if m.type else "",
        "shippingMethodTypeId": m.type_id or 0, "isDefault": m.is_default,
        "freeShippingEnabled": m.free_shipping_enabled, "freeShippingThreshold": m.free_shipping_threshold,
        "locations": [{"provinceId": loc.province_id, "cityId": loc.city_id} for loc in m.locations.filter(is_deleted=False)] or None,
    }


class ShippingMethodsView(CustomerView):
    def post(self, request):
        cart = _cart(request.data)
        one_source = _single_warehouse(cart)
        methods = ShippingMethod.objects.filter(is_deleted=False).select_related("type").order_by("id")
        data = [shipping_dict(m) for m in methods if one_source or not m.source_dependent]
        return answer(data)


# -----------------------------------------------------------------------------
# Pre-invoice
# -----------------------------------------------------------------------------
def _pre_invoice(customer, *, lock=False) -> Invoice | None:
    invoices = customer.invoices.filter(state=S.PRE_INVOICE, is_manual=False, is_deleted=False).order_by("-id")
    return (invoices.select_for_update() if lock else invoices).first()


def _manual_invoice_id_from_auth(request) -> int | None:
    claims = getattr(request, "auth", None)
    if isinstance(claims, dict):
        return _int(claims.get("manual_invoice_id"))
    return None


def _active_pre_invoice(request, *, lock=False) -> Invoice | None:
    manual_id = _manual_invoice_id_from_auth(request)
    if manual_id is not None:
        qs = request.user.invoices.filter(pk=manual_id, state=S.PRE_INVOICE, is_manual=True, is_deleted=False)
        return (qs.select_for_update() if lock else qs).first()
    return _pre_invoice(request.user, lock=lock)


class CheckoutStageView(CustomerView):
    def post(self, request):
        stage = request.data.get("stage")
        if stage not in (Invoice.CheckoutStage.CHECKOUT, Invoice.CheckoutStage.READY):
            return answer(None, 400, "مرحله خرید نامعتبر است.")
        manual_id = _manual_invoice_id_from_auth(request)
        invoice_id = _int(request.data.get("invoiceId"))
        if manual_id is not None:
            qs = request.user.invoices.filter(pk=manual_id, state=S.PRE_INVOICE, is_manual=True, is_deleted=False)
        else:
            qs = request.user.invoices.filter(state=S.PRE_INVOICE, is_manual=False, is_deleted=False)
            if invoice_id is not None:
                qs = qs.filter(pk=invoice_id)
        inv = qs.order_by("-id").first()
        if not inv:
            return answer(None, 404, "سبد خرید یافت نشد.")
        # Never let a delayed browser event overwrite a gateway outcome.
        allowed = [Invoice.CheckoutStage.CART, Invoice.CheckoutStage.CHECKOUT, Invoice.CheckoutStage.READY]
        change_checkout_stage(qs.filter(pk=inv.pk, checkout_stage__in=allowed), stage)
        return answer(True)


class AddView(CustomerView):
    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        customer = request.user
        method_id = _int(d.get("ShippingMethodId") or d.get("shippingMethodId"))
        method_id = method_id or None  # 0 means "not chosen yet"
        gift_number, serial = (d.get("gcNum") or "").strip(), (d.get("serial") or "").strip()
        if gift_number and serial:
            return reply(None, 400, "یا از کارت هدیه و یا از کوپن استفاده کنید.")
        if method_id and not (customer.first_name.strip() or customer.last_name.strip()):
            return reply(None, 403, "اجازه ایجاد فاکتور را ندارید. ابتدا اطلاعات پروفایل را تکمیل نمایید.")
        address = customer.addresses.filter(is_deleted=False).order_by("-is_default", "-id").first()
        if method_id and address is None:
            return reply(None, 409, "اجازه ایجاد فاکتور را ندارید. ابتدا آدرس خود را وارد نمایید.")
        method = None
        if method_id:
            method = ShippingMethod.objects.filter(id=method_id, is_deleted=False).select_related("type").first()
            if method is None:
                return reply(None, 404, "روش ارسال پیدا نشد.")
        cart = _cart(d.get("productVariants"))
        if not cart:
            return reply(None, 409, "سبد خرید خالی است، حداقل یک کالا انتخاب نمایید.")

        existing_pre = _active_pre_invoice(request)
        is_manual_order = bool(existing_pre and existing_pre.is_manual)
        manual_variants = set(existing_pre.lines.values_list("variant_id", flat=True)) if is_manual_order else set()

        bundle, found = _bundle_for([v for v, _, _ in cart])
        if is_manual_order:
            bundle = catalog.ProductBundle.load(
                ProductVariant.objects.filter(id__in=[v for v, _, _ in cart]).values_list("product_id", flat=True),
                with_images=True,
            )
            bundle.only_media = False
            bundle.min_qty = 0.0
            found = {
                v.id: (pid, v)
                for pid in bundle.products
                for v in bundle.visible_variants(pid)
                if v.id in {vid for vid, _, _ in cart}
            }
        listed = {r.id for r in catalog.listing_rows()}
        failed: dict[str, str] = {}
        lines: list[InvoiceLine] = []
        for vid, qty, name in cart:
            if vid not in found or (found[vid][0] not in listed and vid not in manual_variants):
                failed[str(vid)] = "کالای مورد نظر یافت نشد."
                continue
            pid, v = found[vid]
            pricing = bundle.pricing(pid)
            available = Decimal(str(bundle.variant_stock(pid, v)))
            if pricing.after <= 0 or available <= 0:
                failed[str(vid)] = "موجودی کالا به اتمام رسید."
                continue
            if qty > available:
                qty = available
                failed[str(vid)] = "موجودی کالا کم است."
            lines.append(InvoiceLine(
                product_id=pid, variant_id=vid, erp_ref=v.erp_ref, barcode=v.barcode, name=name or bundle.products[pid].title,
                color_id=v.color_id, color_name=v.color.name if v.color else "", color_value=v.color.value if v.color else "",
                size_name=v.size.name if v.size else "", qty=qty, price=pricing.base, reduction=Decimal(str(pricing.reduction)),
                price_after_reduction=pricing.after,
            ))
        if not lines:
            return reply({"id": 0, "payableAmount": 0, "shippingMethodId": method_id, "failedItems": failed},
                         409, "امکان ثبت فاکتور وجود ندارد. موجودی کالاهای سبد به اتمام رسیده است.")

        amount = sum(int(ln.price * ln.qty) for ln in lines)
        after = sum(int(ln.price_after_reduction * ln.qty) for ln in lines)
        delivery = delivery_cost(method, after)
        try:
            voucher = _voucher(gift_number, serial, customer, amount, after, delivery, getattr(existing_pre, "pk", None))
        except Refused as exc:
            return reply(None, 400, str(exc))
        with transaction.atomic():
            Customer.objects.select_for_update().get(pk=customer.pk)
            inv = _active_pre_invoice(request, lock=True) or Invoice(customer=customer)
            is_new = inv.pk is None
            inv.shipping_method, inv.address = method, address
            snapshot_address(inv, address)
            inv.amount, inv.reduction_amount, inv.delivery_amount, inv.deduction_amount = amount, amount - after, delivery, voucher.deduction
            inv.gift_card_number, inv.gift_card_id = gift_number, voucher.gift_card_id
            inv.coupon_serial, inv.coupon_id, inv.coupon_reduction = serial, voucher.coupon_id, voucher.coupon_reduction
            inv.payable_amount = after + delivery - voucher.deduction
            inv.description = str(d.get("description") or "")[:2000]
            inv.save()
            inv.lines.all().delete()
            for ln in lines:
                ln.invoice = inv
            InvoiceLine.objects.bulk_create(lines)
            if is_new or not inv.number:
                assign_number(inv)
        data = {"id": inv.id, "number": inv.number, "payableAmount": inv.payable_amount, "shippingMethodId": method_id,
                "failedItems": failed}
        if failed:
            return reply(data, 409, "موجودی بعضی از کالاهای سبد کافی نیست؛ آن‌ها از سبد حذف شدند. لطفا سبد را دوباره بررسی کنید.")
        return reply(data, message="فاکتور شما با موفقیت ثبت شد.")


@dataclass
class Voucher:
    deduction: int = 0
    gift_card_id: int | None = None
    coupon_id: int | None = None
    coupon_reduction: Decimal = Decimal(0)


def _voucher(gift_number: str, serial: str, customer, amount: int, after: int, delivery: int, invoice_id: int | None = None) -> Voucher:
    """What a gift card or coupon takes off, by the rules in SiteSetting."""
    if gift_number and serial:
        raise Refused("یا از کارت هدیه و یا از کوپن استفاده کنید.")
    setting = SiteSetting.objects.filter(is_deleted=False).first()
    if gift_number:
        card = vouchers.find_gift_card(gift_number, customer, invoice_id)
        if card.min_price > amount:
            raise Refused("مبلغ فاکتور کمتر از حد مجاز کارت هدیه میباشد.")
        with_delivery = setting is None or setting.gift_card_use_type == WITH_DELIVERY
        return Voucher(deduction=min(after + delivery if with_delivery else after, card.balance), gift_card_id=card.id)
    if serial:
        coupon = vouchers.find_coupon(serial, customer, invoice_id)
        if coupon.min_price > amount:
            raise Refused("مبلغ فاکتور کمتر از حد مجاز کوپن میباشد.")
        return Voucher(deduction=coupon_deduction(amount, after, coupon.reduction), coupon_id=coupon.id,
                       coupon_reduction=coupon.reduction)
    return Voucher()


def coupon_deduction(amount: int, after: int, reduction: Decimal) -> int:
    """A coupon is a percent of the goods, before or after their own discounts as SiteSetting says."""
    setting = SiteSetting.objects.filter(is_deleted=False).first()
    before = setting is not None and setting.coupon_calculation_type == BEFORE_REDUCTION
    return int((amount if before else after) * reduction / 100)


def snapshot_address(inv: Invoice, address: CustomerAddress | None = None) -> None:
    a = address or inv.address
    if not a:
        return
    prov = Province.objects.filter(id=a.province_id).values_list("name", flat=True).first() or ""
    cty = City.objects.filter(id=a.city_id).values_list("name", flat=True).first() or ""
    recip = f"{a.first_name} {a.last_name}".strip()
    if not recip and inv.customer:
        recip = f"{inv.customer.first_name} {inv.customer.last_name}".strip()
    inv.recipient_name = recip
    inv.recipient_mobile = a.mobile or (inv.customer.cellphone if inv.customer else "")
    inv.full_address = a.address or ""
    inv.postal_code = a.zip_code or ""
    inv.province_name = prov
    inv.city_name = cty


# -----------------------------------------------------------------------------
# Rendering
# -----------------------------------------------------------------------------
def _feature(feature_id: int, value_id, name: str, value: str = "", media=None) -> dict:
    return {"featureId": feature_id, "value": value, "name": name, "displayPriority": None, "tsCodeId": 0,
            "mediaAttachments": media, "id": value_id or 0, "created": None}


def _address(a: CustomerAddress | None, inv: Invoice | None = None) -> dict | None:
    if a is not None:
        province = Province.objects.filter(id=a.province_id).values_list("name", flat=True).first() or ""
        city = City.objects.filter(id=a.city_id).values_list("name", flat=True).first() or ""
        return {
            "id": a.id, "customerId": a.customer_id, "isDefault": a.is_default, "address": a.address,
            "provinceId": a.province_id, "provinceTitle": province, "cityId": a.city_id, "cityTitle": city,
            "isMyselfRecipient": a.is_myself_recipient, "firstName": a.first_name, "lastName": a.last_name,
            "zipCode": a.zip_code, "mobile": a.mobile, "title": a.title,
            "latitude": float(a.latitude) if a.latitude is not None else None,
            "longitude": float(a.longitude) if a.longitude is not None else None,
        }
    if inv and (inv.full_address or inv.recipient_name):
        parts = (inv.recipient_name or "").split(None, 1)
        first_name = parts[0] if parts else ""
        last_name = parts[1] if len(parts) > 1 else ""
        return {
            "id": 0, "customerId": inv.customer_id, "isDefault": False, "address": inv.full_address,
            "provinceId": 0, "provinceTitle": inv.province_name, "cityId": 0, "cityTitle": inv.city_name,
            "isMyselfRecipient": True, "firstName": first_name, "lastName": last_name,
            "zipCode": inv.postal_code, "mobile": inv.recipient_mobile, "title": "",
            "latitude": None, "longitude": None,
        }
    return None


def _customer(c) -> dict:
    return {"firstName": c.first_name, "lastName": c.last_name, "cellPhone": c.cellphone, "email": c.email,
            "isActive": c.is_active, "isTowFactorAuthentication": False, "nationalCode": c.national_code,
            "birthDate": c.birth_date.isoformat() if c.birth_date else None, "job": None, "id": c.id,
            "created": c.created.isoformat() if c.created else None}


def _lines(inv: Invoice, bundle=None) -> list[dict]:
    rows = list(inv.lines.all())
    if bundle is None:
        bundle = catalog.ProductBundle.load(ln.product_id for ln in rows)
        if inv.is_manual:
            bundle.only_media = False
            bundle.min_qty = 0.0
    stock = {}
    for pid in {ln.product_id for ln in rows} & bundle.products.keys():
        for v in bundle.visible_variants(pid):
            stock[v.id] = (pid, bundle.variant_stock(pid, v), v)
    out = []
    for ln in rows:
        p = bundle.products.get(ln.product_id)
        _, available, v = stock.get(ln.variant_id, (None, 0.0, None))
        images = bundle.color_images(ln.product_id, v) if v else []
        qty = float(ln.qty)
        out.append({
            "id": ln.id, "invoiceId": inv.id, "branchId": None, "productId": ln.product_id,
            "slug": p.slug if p else "", "name": ln.name,
            "variantFeatureValue": {
                "productVariantId": ln.variant_id, "featureValueDependencyId": 0, "id": ln.variant_id, "created": None,
                "productVariant": {"productId": ln.product_id, "price": ln.price, "reduction": float(ln.reduction), "discount": 0,
                                   "qty": available, "tax": 0, "vat": 0, "id": ln.variant_id, "created": None},
            },
            "qty": qty, "productQty": available, "image": images[0] if images else None,
            "price": ln.price, "totalPrice": int(ln.price * qty), "priceAfterReduction": ln.price_after_reduction,
            "totalPriceAfterReduction": int(ln.price_after_reduction * qty),
            "categoryId": p.category_id if p else None,
            "parentCategoryId": p.category.parent_id if p and p.category else None,
            "reductionPercent": float(ln.reduction), "reduction": float(ln.reduction),
            "reductionPrice": ln.price - ln.price_after_reduction,
            "parentFeatureValue": _feature(1, ln.color_id, ln.color_name, ln.color_value, images or None),
            "childFeatureValue": _feature(2, None, ln.size_name, ln.size_name) if ln.size_name else None,
        })
    return out


def full_invoice(inv: Invoice, bundle=None) -> dict:
    lines = _lines(inv, bundle)
    return {
        "id": inv.id, "created": inv.created.isoformat(), "customerId": inv.customer_id, "amount": inv.amount,
        "reduction": 0, "discount": inv.reduction_amount, "tax": 0, "vat": 0, "invoiceType": inv.state,
        "description": inv.description, "image": None, "customer": _customer(inv.customer),
        "customerAddressId": inv.address_id, "customerAddress": _address(inv.address, inv), "invoiceDetails": lines,
        "categoryId": lines[0]["categoryId"] if lines else None, "parentCategoryId": lines[0]["parentCategoryId"] if lines else None,
        "payableAmount": inv.payable_amount, "deliveryAmount": inv.delivery_amount, "shippingMethodId": inv.shipping_method_id,
        "deductionAmount": inv.deduction_amount, "giftCardId": inv.gift_card_id, "couponId": inv.coupon_id,
        "giftCard": {"gcNum": inv.gift_card_number, "gcBalance": inv.deduction_amount} if inv.gift_card_number else None,
        "coupon": {"serial": inv.coupon_serial, "reduction": float(inv.coupon_reduction)} if inv.coupon_serial else None,
    }


def invoice_summary(inv: Invoice, bundle=None) -> dict:
    m = inv.shipping_method
    lines = _lines(inv, bundle)
    transfer = next((p for p in inv.payments.all() if p.gateway == CARD_TRANSFER), None)
    return {
        "id": inv.id, "customerId": inv.customer_id, "amount": inv.amount, "payableAmount": inv.payable_amount,
        "finalAmount": inv.payable_amount, "totalAmountPayable": inv.payable_amount, "discount": inv.reduction_amount,
        "reductionAmount": inv.reduction_amount, "totalReductionAmounts": inv.reduction_amount + inv.deduction_amount,
        "amountAfterReduction": inv.amount - inv.reduction_amount, "hasDiscount": inv.reduction_amount > 0,
        "invoiceNumber": inv.number,
        "fulfillment": fulfillment.workflow(inv),
        "cardTransferStatus": (
            "pending" if transfer.verified_at is None else "approved" if transfer.is_success else "rejected"
        ) if transfer else None,
        "invoiceState": inv.state, "invoiceType": inv.state, "createDatePersian": jalali(inv.created, with_time=False),
        "shippingMethodId": inv.shipping_method_id or 0, "shippingMethodName": m.name if m else "",
        "shippingMethodType": m.type.key if m and m.type else "", "shippingMethodTypeId": m.type_id if m else 0,
        "shippingMethodTypeTitle": m.type.name if m and m.type else "", "deliveryAmount": inv.delivery_amount,
        "customerAddress": _address(inv.address, inv), "customer": _customer(inv.customer),
        "invoiceDetails": [
            {"invoiceId": inv.id, "name": ln["name"], "price": ln["price"], "totalPrice": ln["totalPrice"], "qty": ln["qty"],
             "productId": ln["productId"], "slug": ln["slug"], "image": ln["image"], "childFeatureValue": ln["childFeatureValue"],
             "parentFeatureValue": ln["parentFeatureValue"], "priceAfterReduction": ln["priceAfterReduction"],
             "reductionPrice": ln["reductionPrice"]}
            for ln in lines
        ],
        "reduction": 0, "snappPayToken": None, "snappPayTransactionId": None, "tax": 0, "taxAmount": 0, "variableAmount": 0,
        "vat": 0, "vatAmount": 0, "qty": sum(ln["qty"] for ln in lines),
    }


class CouponValidationView(CustomerView):
    def get(self, request):
        serial = (request.query_params.get("serial") or "").strip()
        try:
            coupon = vouchers.find_coupon(serial, request.user)
        except Held as exc:
            return answer({"reduction": float(exc.coupon.reduction), "valid": False, "minPrice": exc.coupon.min_price,
                           "maxPrice": exc.coupon.max_price,
                           "bankPortalEndTime": vouchers.left(exc.until)}, message=str(exc))
        except Refused as exc:
            return answer({"reduction": None, "valid": False, "minPrice": None, "maxPrice": None, "bankPortalEndTime": None}, message=str(exc))
        return answer({"reduction": float(coupon.reduction), "valid": True, "minPrice": coupon.min_price,
                       "maxPrice": coupon.max_price, "bankPortalEndTime": None},
                      message="میتوانید از این کوپن استفاده کنید.")


class GiftCardsView(CustomerView):
    def get(self, request):
        cards = vouchers.gift_cards(request.user)
        return answer([{
            "gcNum": c["GCNum"], "startDate": c["StartDate"], "expDate": c["ExpDate"], "gcBalance": c["GCBalance"],
            "isActive": c["IsActive"], "customerId": request.user.id, "useDepCode": c["UseDepCode"], "minPrice": None, "maxPrice": None,
            "minFactorPrice": c["MinFactorPrice"] or 0, "useCompelete": c["UseCompelete"], "bankPortalEndTime": c.get("Left"),
            "customer": _customer(request.user),
        } for c in cards])


class LastPreInvoiceView(CustomerView):
    def get(self, request):
        inv = _active_pre_invoice(request)
        if not inv:
            return reply(None, 404, "پیش فاکتوری وجود ندارد.")
        return reply(full_invoice(inv))


class DeletePreInvoiceView(CustomerView):
    def get(self, request, invoice_id: int):
        n = request.user.invoices.filter(id=invoice_id, state=S.PRE_INVOICE, is_manual=False, is_deleted=False).update(is_deleted=True)
        return reply(True, message="اطلاعات با موفقیت حذف شدند.") if n else reply(False, 400, "فاکتور یافت نشد")


class ClearCartView(CustomerView):
    def post(self, request):
        request.user.invoices.filter(state=S.PRE_INVOICE, is_manual=False, is_deleted=False).update(is_deleted=True)
        return reply(True, message="سبد خرید خالی شد.")


class CustomerInvoicesView(CustomerView):
    def get(self, request):
        qs = (request.user.invoices.filter(is_deleted=False)
              .select_related("shipping_method__type", "address", "customer").prefetch_related("payments", "lines"))
        if (kind := _int(request.query_params.get("invoiceType"))) is not None:
            if kind == S.PRE_INVOICE and request.query_params.get("includeSuspended") == "true":
                qs = qs.filter(state__in=(S.PRE_INVOICE, S.SUSPENDED))
            else:
                qs = qs.filter(state=kind)
        invoices = list(qs.order_by("-id"))
        bundle = catalog.ProductBundle.load(line.product_id for inv in invoices for line in inv.lines.all())
        rows = [invoice_summary(inv, bundle) for inv in invoices]
        return reply({
            "invoices": rows,
            "successfully": [r for r in rows if r["invoiceState"] == S.SUCCESSFUL],
            "preInvoice": [r for r in rows if r["invoiceState"] in (S.PRE_INVOICE, S.SUSPENDED)],
            "canceledInvoices": [r for r in rows if r["invoiceState"] == S.CANCELLED],
        })


class CustomerInvoiceView(CustomerView):
    def get(self, request, invoice_id: int):
        inv = (request.user.invoices.filter(id=invoice_id, is_deleted=False)
               .select_related("shipping_method__type", "address", "customer").prefetch_related("lines").first())
        if not inv:
            return reply(None, 404, "فاکتور یافت نشد")
        bundle = catalog.ProductBundle.load(line.product_id for line in inv.lines.all())
        response = reply({
            **full_invoice(inv, bundle), "invoiceNumber": inv.number,
            "fulfillment": fulfillment.workflow(inv), "shipments": fulfillment.customer_packages(inv, bundle),
        })
        response["Cache-Control"] = "private, no-store"
        return response


class PurchaseTotalView(CustomerView):
    def get(self, request, invoice_number: str):
        total = request.user.invoices.filter(
            number=invoice_number, state=S.SUCCESSFUL, paid_at__isnull=False,
            is_test=False, is_deleted=False,
        ).values("payable_amount", "delivery_amount").first()
        response = reply(total) if total is not None else reply(None, 404)
        response["Cache-Control"] = "private, no-store"
        return response
