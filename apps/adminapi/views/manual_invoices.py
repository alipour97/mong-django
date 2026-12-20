"""
Admin endpoints for creating and managing manual invoices with 24-hour customer links.

    GET  Invoice/Manual/SearchCustomer?q=
    GET  Invoice/Manual/SearchProducts?q=
    POST Invoice/Manual/Create
    GET  Invoice/Manual/<invoice_id>
    POST Invoice/Manual/<invoice_id>/SendSms
    POST Invoice/Manual/<invoice_id>/RegenerateLink
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps import smsir
from apps.erp.store import online_stock
from apps.site_settings import value as site_value
from apps.storefront import catalog
from apps.storefront.envelope import jalali
from apps.storefront.journey import record_status
from apps.storefront.manual_orders import (
    create_or_refresh_link,
    is_valid_mobile,
    load_manual_bundle,
    normalize_mobile,
    short_link_path,
    short_link_url,
    sms_message_text,
)
from apps.storefront.orders import S, assign_number, delivery_cost, snapshot_address
from apps.website.models import (
    City,
    Customer,
    CustomerAddress,
    Invoice,
    InvoiceLine,
    ManualInvoiceLink,
    Product,
    ProductVariant,
    Province,
    ShippingMethod,
)

from ..envelope import fail, ok
from ..paging import to_int
from .auth import AdminView

MAX_RESULTS = 20


def _link_payload(link: ManualInvoiceLink, *, is_new_customer: bool = False) -> dict:
    inv = link.invoice
    url = short_link_url(link.code)
    sms_configured = smsir.template("MANUAL_INVOICE").enabled
    return {
        "invoiceId": inv.id,
        "invoiceNumber": inv.number or str(inv.id),
        "invoiceState": inv.state,
        "code": link.code,
        "link": url,
        "smsText": sms_message_text(url),
        "expiresAt": link.expires_at.isoformat(),
        "expiresAtPersian": jalali(link.expires_at, with_time=True),
        "isExpired": link.is_expired,
        "smsSentAt": link.sms_sent_at.isoformat() if link.sms_sent_at else None,
        "smsSentAtPersian": jalali(link.sms_sent_at, with_time=True) if link.sms_sent_at else None,
        "smsSendCount": link.sms_send_count,
        "smsConfigured": sms_configured,
        "payableAmount": inv.payable_amount,
        "deliveryAmount": inv.delivery_amount,
        "amount": inv.amount,
        "reductionAmount": inv.reduction_amount,
        "customerId": inv.customer_id,
        "customerName": f"{inv.customer.first_name} {inv.customer.last_name}".strip(),
        "customerMobile": inv.customer.cellphone,
        "isNewCustomer": is_new_customer,
    }


class SearchCustomerView(AdminView):
    def get(self, request):
        raw = (request.query_params.get("q") or "").strip()
        if not raw:
            return ok({"result": []})
        digits = "".join(ch for ch in raw.translate(
            str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        ) if ch.isdigit())
        filters = Q(first_name__icontains=raw) | Q(last_name__icontains=raw) | Q(cellphone__icontains=raw)
        if digits:
            filters |= Q(cellphone__icontains=digits)
            if digits.startswith("9") and len(digits) >= 4:
                filters |= Q(cellphone__icontains="0" + digits)
            if digits.startswith("98") and len(digits) >= 6:
                filters |= Q(cellphone__icontains="0" + digits[2:])
        customers = list(
            Customer.objects.filter(is_deleted=False).filter(filters).order_by("-id")[:10]
        )
        addrs = {
            a.customer_id: a
            for a in CustomerAddress.objects.filter(
                customer_id__in=[c.id for c in customers], is_deleted=False
            ).order_by("-is_default", "-id")
        }
        items = []
        for c in customers:
            a = addrs.get(c.id)
            items.append({
                "customerId": c.id,
                "firstName": c.first_name or "",
                "lastName": c.last_name or "",
                "cellPhone": c.cellphone,
                "isActive": c.is_active,
                "hasAddress": bool(a),
                "defaultAddress": {
                    "id": a.id,
                    "provinceId": a.province_id,
                    "cityId": a.city_id,
                    "address": a.address,
                    "zipCode": a.zip_code,
                    "firstName": a.first_name,
                    "lastName": a.last_name,
                    "mobile": a.mobile,
                    "isMyselfRecipient": a.is_myself_recipient,
                } if a else None,
            })
        return ok({"result": items})


class SearchProductsView(AdminView):
    """
    Searches active, on-sale products by sub-code (Product.barcode), variant barcode, or title.
    INCLUDES products WITHOUT images so admins can add them to manual invoices.
    """

    def get(self, request):
        raw = (request.query_params.get("q") or "").strip()
        if not raw:
            return ok({"result": []})
        translated = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        variant_pids = list(
            ProductVariant.objects.filter(barcode__icontains=translated)
            .values_list("product_id", flat=True)[:50]
        )
        qs = (
            Product.objects.filter(is_deleted=False, is_active=True, on_sale=True)
            .filter(
                Q(barcode__icontains=translated)
                | Q(title__icontains=raw)
                | Q(id__in=variant_pids)
            )
            .order_by("id")[:60]
        )
        matched = list(qs)
        # Prioritize exact sub-code match, then prefix sub-code, then partial match
        low = translated.lower()
        matched.sort(key=lambda p: (
            0 if (p.barcode or "").lower() == low else
            1 if (p.barcode or "").lower().startswith(low) else
            2 if low in (p.barcode or "").lower() else 3,
            p.id,
        ))
        matched = matched[:MAX_RESULTS]
        pids = [p.id for p in matched]
        bundle = load_manual_bundle(pids)

        # Raw online stock per variant (for accurate display alongside safety-adjusted qty)
        raw_stock = {
            r["variant_id"]: float(r["total"] or 0)
            for r in online_stock().filter(variant__product_id__in=pids)
            .values("variant_id").annotate(total=Sum("qty"))
        }

        items = []
        for pid in pids:
            p = bundle.products.get(pid)
            if not p:
                continue
            pr = bundle.pricing(pid)
            main_imgs = bundle.main_images(pid)
            main_image = main_imgs[0]["mediaUrl"] if main_imgs else None
            colors_map: dict[int, dict] = {}
            for v in bundle.variants.get(pid, []):
                if not v.color:
                    continue
                c_imgs = bundle.color_images(pid, v)
                c_img_url = c_imgs[0]["mediaUrl"] if c_imgs else None
                c = colors_map.setdefault(v.color_id, {
                    "colorId": v.color_id,
                    "colorName": v.color.name,
                    "colorValue": v.color.value or "",
                    "image": c_img_url,
                    "hasImage": bool(c_img_url),
                    "sizes": [],
                })
                available = bundle.variant_stock(pid, v)
                real = raw_stock.get(v.id, 0.0)
                c["sizes"].append({
                    "productVariantId": v.id,
                    "barcode": v.barcode,
                    "sizeId": v.size_id,
                    "sizeName": v.size.name if v.size else "تک سایز",
                    "qty": available,
                    "realQty": real,
                })
            for c in colors_map.values():
                c["sizes"].sort(key=lambda s: (-s["qty"], s["productVariantId"]))
            items.append({
                "productId": p.id,
                "title": catalog.display_name(p.title),
                "subcode": p.barcode or "",
                "price": pr.base,
                "reduction": pr.reduction,
                "priceAfterReduction": pr.after,
                "hasImage": bool(main_image),
                "image": main_image,
                "colors": list(colors_map.values()),
            })
        return ok({"result": items})


class CreateManualInvoiceView(AdminView):
    @transaction.atomic
    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        customer_id = to_int(d.get("customerId"))
        raw_mobile = d.get("cellPhone")
        mobile = normalize_mobile(raw_mobile)
        first_name = str(d.get("firstName") or "").strip()
        last_name = str(d.get("lastName") or "").strip()
        description = str(d.get("description") or "")[:2000]
        shipping_method_id = to_int(d.get("shippingMethodId"))

        is_new_customer = False
        customer: Customer | None = None
        if customer_id:
            customer = Customer.objects.select_for_update().filter(id=customer_id, is_deleted=False).first()
            if not customer:
                return fail("مشتری انتخاب‌شده یافت نشد.", 404)
            if first_name and not customer.first_name:
                customer.first_name = first_name
            if last_name and not customer.last_name:
                customer.last_name = last_name
            if first_name or last_name:
                customer.last_modified = timezone.now()
                customer.save(update_fields=["first_name", "last_name", "last_modified"])
        else:
            if not is_valid_mobile(mobile):
                return fail("شماره موبایل مشتری معتبر نیست (مثال: 09123456789).", 400)
            customer = Customer.objects.select_for_update().filter(cellphone=mobile).first()
            if customer is None:
                now = timezone.now()
                customer = Customer.objects.create(
                    cellphone=mobile,
                    first_name=first_name,
                    last_name=last_name,
                    is_active=True,
                    created=now,
                    last_modified=now,
                    erp_customer_pending_at=now if site_value("general", "ERP_CONNECTOR") == "dadehfa" else None,
                )
                is_new_customer = True
            else:
                if customer.is_deleted:
                    customer.is_deleted = False
                    customer.is_active = True
                if first_name and not customer.first_name:
                    customer.first_name = first_name
                if last_name and not customer.last_name:
                    customer.last_name = last_name
                customer.last_modified = timezone.now()
                customer.save(update_fields=["is_deleted", "is_active", "first_name", "last_name", "last_modified"])

        # Validate items
        raw_items = d.get("items") if isinstance(d.get("items"), list) else []
        merged: dict[int, Decimal] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            vid = to_int(item.get("productVariantId"))
            if not vid:
                continue
            try:
                qty = Decimal(str(item.get("qty")))
            except (InvalidOperation, TypeError):
                return fail("تعداد کالا نامعتبر است.", 400)
            if qty <= 0 or qty != qty.to_integral_value():
                return fail("تعداد هر کالا باید عدد صحیح مثبت باشد.", 400)
            merged[vid] = merged.get(vid, Decimal(0)) + qty
        if not merged:
            return fail("حداقل یک کالا به فاکتور اضافه کنید.", 400)

        variant_pids = dict(
            ProductVariant.objects.filter(id__in=merged.keys()).values_list("id", "product_id")
        )
        bundle = load_manual_bundle(variant_pids.values())
        variants_by_id = {
            v.id: (pid, v)
            for pid in bundle.products
            for v in bundle.variants.get(pid, [])
            if v.id in merged
        }

        lines: list[InvoiceLine] = []
        for vid, qty in merged.items():
            found = variants_by_id.get(vid)
            if not found:
                return fail("یکی از تنوع‌های انتخاب‌شده یافت نشد یا غیرفعال است.", 400)
            pid, v = found
            p = bundle.products[pid]
            pricing = bundle.pricing(pid)
            if pricing.after <= 0:
                return fail(f"قیمت کالای «{p.title}» معتبر نیست.", 400)
            available = Decimal(str(bundle.variant_stock(pid, v)))
            if available < qty:
                return fail(
                    f"موجودی کالای «{p.title}» ({v.color.name if v.color else ''} / {v.size.name if v.size else ''}) کافی نیست (موجود: {int(available)}).",
                    409,
                )
            lines.append(InvoiceLine(
                product_id=pid,
                variant_id=vid,
                erp_ref=v.erp_ref,
                barcode=v.barcode,
                name=catalog.display_name(p.title),
                color_id=v.color_id,
                color_name=v.color.name if v.color else "",
                color_value=v.color.value if v.color else "",
                size_name=v.size.name if v.size else "",
                qty=qty,
                price=pricing.base,
                reduction=Decimal(str(pricing.reduction)),
                price_after_reduction=pricing.after,
            ))

        # Optional shipping method
        method = None
        if shipping_method_id:
            method = ShippingMethod.objects.filter(id=shipping_method_id, is_deleted=False).select_related("type").first()
            if not method:
                return fail("روش ارسال یافت نشد.", 404)

        # Optional address: if admin supplies a new address, make it the customer's default so /basket selects it immediately.
        addr_obj: CustomerAddress | None = None
        selected_address_id = to_int(d.get("addressId"))
        addr_data = d.get("address") if isinstance(d.get("address"), dict) else None
        if addr_data and (str(addr_data.get("address") or "").strip() or to_int(addr_data.get("provinceId"))):
            province = Province.objects.filter(id=to_int(addr_data.get("provinceId")), is_deleted=False).first()
            city = City.objects.filter(id=to_int(addr_data.get("cityId")), is_deleted=False).first()
            street = str(addr_data.get("address") or "").strip()
            if not province or not city or city.province_id != province.id or not street:
                return fail("برای ثبت آدرس، انتخاب استان، شهر و نوشتن نشانی الزامی است.", 400)
            zip_code = "".join(ch for ch in str(addr_data.get("zipCode") or "").translate(
                str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
            ) if ch.isdigit())[:10]
            if zip_code and len(zip_code) != 10:
                return fail("کد پستی باید ۱۰ رقم باشد.", 400)
            is_myself = bool(addr_data.get("isMyselfRecipient", True))
            rec_mobile = customer.cellphone if is_myself else normalize_mobile(addr_data.get("mobile"))
            if not is_myself and rec_mobile and not is_valid_mobile(rec_mobile):
                return fail("شماره موبایل گیرنده معتبر نیست.", 400)
            now = timezone.now()
            customer.addresses.filter(is_default=True).update(is_default=False)
            addr_obj = CustomerAddress.objects.create(
                customer=customer,
                province=province,
                city=city,
                address=street,
                zip_code=zip_code,
                first_name=(first_name or customer.first_name) if is_myself else str(addr_data.get("firstName") or "").strip(),
                last_name=(last_name or customer.last_name) if is_myself else str(addr_data.get("lastName") or "").strip(),
                mobile=rec_mobile or customer.cellphone,
                is_myself_recipient=is_myself,
                title=str(addr_data.get("title") or "آدرس فاکتور دستی").strip()[:255],
                is_default=True,
                created=now,
                last_modified=now,
            )
        elif selected_address_id:
            addr_obj = customer.addresses.filter(id=selected_address_id, is_deleted=False).first()
            if addr_obj and not addr_obj.is_default:
                customer.addresses.filter(is_default=True).update(is_default=False)
                addr_obj.is_default = True
                addr_obj.save(update_fields=["is_default"])

        amount = sum(int(ln.price * ln.qty) for ln in lines)
        after = sum(int(ln.price_after_reduction * ln.qty) for ln in lines)
        delivery = delivery_cost(method, after)

        inv = Invoice.objects.create(
            customer=customer,
            state=S.PRE_INVOICE,
            checkout_stage=Invoice.CheckoutStage.CHECKOUT,
            status_changed_at=timezone.now(),
            is_manual=True,
            created_by=request.user,
            shipping_method=method,
            address=addr_obj,
            amount=amount,
            reduction_amount=amount - after,
            delivery_amount=delivery,
            deduction_amount=0,
            payable_amount=after + delivery,
            description=description,
        )
        if addr_obj:
            snapshot_address(inv, addr_obj)
            inv.save(update_fields=[
                "recipient_name", "recipient_mobile", "full_address", "postal_code", "province_name", "city_name",
            ])
        for ln in lines:
            ln.invoice = inv
        InvoiceLine.objects.bulk_create(lines)
        assign_number(inv)
        record_status(inv, "ایجاد فاکتور دستی توسط ادمین")
        link = create_or_refresh_link(inv, request.user)
        return ok({"result": _link_payload(link, is_new_customer=is_new_customer)}, "فاکتور دستی با موفقیت ایجاد شد.")


class ManualInvoiceLinkInfoView(AdminView):
    def get(self, request, invoice_id: int):
        link = ManualInvoiceLink.objects.select_related("invoice__customer").filter(
            invoice_id=invoice_id, invoice__is_deleted=False
        ).first()
        if not link:
            return fail("لینک فاکتور دستی یافت نشد.", 404)
        return ok({"result": _link_payload(link)})


class RegenerateLinkView(AdminView):
    @transaction.atomic
    def post(self, request, invoice_id: int):
        inv = Invoice.objects.select_for_update().select_related("customer").filter(
            id=invoice_id, is_manual=True, is_deleted=False
        ).first()
        if not inv:
            return fail("فاکتور دستی یافت نشد.", 404)
        if inv.state != S.PRE_INVOICE:
            return fail("فقط برای فاکتورهای در انتظار پرداخت می‌توان لینک جدید ساخت.", 409)
        link = create_or_refresh_link(inv, request.user, rotate=True)
        return ok({"result": _link_payload(link)}, "لینک ۲۴ ساعته جدید ایجاد شد.")


class SendManualInvoiceSmsView(AdminView):
    def post(self, request, invoice_id: int):
        link = ManualInvoiceLink.objects.select_related("invoice__customer").filter(
            invoice_id=invoice_id, invoice__is_manual=True, invoice__is_deleted=False
        ).first()
        if not link:
            return fail("فاکتور دستی یافت نشد.", 404)
        if link.invoice.state != S.PRE_INVOICE:
            return fail("این فاکتور دیگر در انتظار پرداخت نیست.", 409)
        if link.is_expired:
            return fail("اعتبار لینک تمام شده است. ابتدا لینک ۲۴ ساعته جدید ایجاد کنید.", 409)

        mobile = normalize_mobile(link.invoice.customer.cellphone)
        if not is_valid_mobile(mobile):
            return fail("شماره موبایل مشتری معتبر نیست.", 400)

        link_path = short_link_path(link.code)
        outcome = smsir.send_manual_invoice(mobile, link_path)
        if outcome == "disabled":
            return fail(
                "شناسه الگوی پیامک فاکتور دستی در تنظیمات پنل (بخش تنظیمات پیامک) تعریف نشده است. می‌توانید فعلاً لینک یا متن پیامک را کپی کنید.",
                400,
            )
        if outcome == "missing_api_key":
            return fail("کلید API سامانه پیامکی تنظیم نشده است.", 400)
        if outcome != "accepted":
            return fail("ارسال پیامک با خطا مواجه شد. لطفاً مجدداً تلاش کنید یا لینک را کپی کنید.", 502)

        link.sms_sent_at = timezone.now()
        link.sms_send_count += 1
        link.save(update_fields=["sms_sent_at", "sms_send_count", "updated_at"])
        return ok({"result": _link_payload(link)}, "پیامک لینک سفارش با موفقیت ارسال شد.")
