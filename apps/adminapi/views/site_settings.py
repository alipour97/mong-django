from ipaddress import ip_address
import re
from urllib.parse import urlsplit

import requests
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction

from apps import smsir
from apps.adminapi.envelope import fail, ok
from apps.adminapi.models import SiteSettings
from apps.site_settings import SECTIONS, SMS_EVENTS, resolved, seal, value

from .auth import AdminView


def _field_data(key, field, overrides):
    value = resolved(key, field, overrides)
    data = {"key": key, "label": field.label, "kind": field.kind, "help": field.help}
    if field.kind == "secret":
        return {**data, "configured": bool(value)}
    if field.kind == "choice":
        data["choices"] = [{"value": value, "label": label} for value, label in field.choices]
    if field.kind == "integer":
        data.update(minimum=field.minimum, maximum=field.maximum)
    return {**data, "value": value}


def _result(section, overrides):
    fields = SECTIONS[section]

    def group(keys, title="", help_text=""):
        return {"title": title, "help": help_text,
                "fields": [_field_data(key, fields[key], overrides) for key in keys]}

    if section == "general":
        return [
            group(("CLARITY_ENABLED",), "تحلیل رفتار کاربران"),
            group(("ERP_CONNECTOR", "ERP_WRITES_ENABLED", "DADEHFA_CARD_TRANSFER_BANK_ID",
                   "DADEHFA_STOREFRONT_WAREHOUSE_IDS"), "نرم‌افزار فروش"),
            group((key for key in fields if key.startswith("SAMIAN_")), "اتصال سامیان"),
            group(("STOREFRONT_BRAND_IDS", "STOREFRONT_STOCK_WAREHOUSE_IDS", "BEST_SELLER_SOURCE",
                   "BEST_SELLER_DAYS", "VOUCHER_HOLD_MINUTES"), "فروشگاه"),
            group((key for key in fields if key.startswith("LEBAZAI_")), "اتصال LEBAZAI"),
        ]
    if section == "snapp":
        feed = ("SNAPPAY_MERCHANT_DOMAIN", "SNAPPAY_FEED_REQUIRE_KEY", "SNAPPAY_FEED_API_KEY")
        crawler = ("SNAPPAY_RESTRICT_IP", "SNAPPAY_CRAWLER_TOKEN", "SNAPPAY_ALLOWED_IPS")
        return [
            group((key for key in fields if key not in (*feed, *crawler)), "پرداخت"),
            group(feed, "خوراک جستجوی محصولات"),
            group(crawler, "دسترسی خزنده"),
        ]
    if section == "bank":
        return [
            group((key for key in fields if key.startswith("ZARINPAL_")), "زرین‌پال"),
            group((key for key in fields if key.startswith("MELLAT_")), "پیش‌فرض به‌پرداخت ملت",
                  "تنظیمات اختصاصی هر درگاه ملت در فهرست بالا اولویت دارد."),
        ]
    if section != "sms":
        return [group(fields)]

    groups = [group(("SMSIR_API_KEY",))]
    for event, (title, parameters) in SMS_EVENTS.items():
        prefix = f"SMSIR_{event}_"
        keys = [prefix + "TEMPLATE_ID", *(prefix + name.upper() + "_PARAMETER" for name, _, _ in parameters)]
        groups.append({**group(keys, title), "smsEvent": event})

    return groups


def _clean(field, value):
    if field.kind == "boolean" and type(value) is bool:
        return value
    if field.kind == "integer" and type(value) is int and field.minimum <= value <= field.maximum:
        return value
    if field.kind == "choice" and any(value == option for option, _ in field.choices):
        return value
    if field.kind in {"ids", "ips"} and isinstance(value, list) and len(value) <= 100:
        if field.kind == "ids" and all(type(item) is int and 0 < item <= field.maximum for item in value):
            return list(dict.fromkeys(value))
        if field.kind == "ips" and all(isinstance(item, str) for item in value):
            return list(dict.fromkeys(str(ip_address(item.strip())) for item in value))
    if field.kind in {"text", "secret", "url", "http_url", "parameter"} and isinstance(value, str):
        value = value if field.kind == "secret" else value.strip()
        if len(value) <= 512:
            if field.kind in {"url", "http_url"} and value:
                schemes = ["https"] if field.kind == "url" else ["https", "http"]
                URLValidator(schemes=schemes)(value)
                parts = urlsplit(value)
                if parts.username or parts.password or parts.query or parts.fragment:
                    raise ValueError
                return value.rstrip("/")
            if field.kind == "parameter" and (value or not field.optional) and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", value):
                raise ValueError
            return seal(value) if field.kind == "secret" else value
    raise ValueError


def _validate(section, overrides):
    fields = SECTIONS[section]

    def get(key):
        return resolved(key, fields[key], overrides)

    if section == "general" and "SAMIAN_BASE_URL" in overrides:
        import os
        from django.conf import settings as django_settings
        from apps.samian.config import SamianSettings

        if not get("SAMIAN_BASE_URL"):
            raise ValueError
        allow_prod = (
            getattr(django_settings, "SAMIAN_ALLOW_PRODUCTION", False)
            or os.getenv("SAMIAN_ALLOW_PRODUCTION", "False").lower() in ("true", "1")
        )
        SamianSettings(base_url=get("SAMIAN_BASE_URL"), allow_production_server=allow_prod)
    if section == "bank" and "MELLAT_TERMINAL_ID" in overrides:
        from apps.payhub.mellat import positive_long

        terminal = get("MELLAT_TERMINAL_ID")
        if terminal and not positive_long(terminal):
            raise ValueError("شماره ترمینال ملت باید یک عدد صحیح مثبت باشد.")
    if section != "sms":
        return
    for event, (label, parameters) in SMS_EVENTS.items():
        prefix = f"SMSIR_{event}_"
        names = [value.upper() for name, _, _ in parameters
                 if (value := get(prefix + name.upper() + "_PARAMETER"))]
        if len(names) != len(set(names)):
            raise ValueError(f"نام پارامترهای الگوی «{label}» باید متفاوت باشد.")


class SmsTemplatePreviewView(AdminView):
    def get(self, request, event):
        if event not in SMS_EVENTS:
            return fail("الگوی پیامک یافت نشد.", 404)
        pattern = smsir.template(event)
        if not pattern.enabled:
            return fail("برای این پیام شناسه الگو تنظیم نشده است.", 404)
        examples = {"code": "1234", "invoice": "14050123", "order_id": "4567", "link": "o/Ab3kX9q2"}
        parameters = [
            {"name": pattern.parameters[key], "label": label, "example": examples[key]}
            for key, label, _ in SMS_EVENTS[event][1] if key in pattern.parameters
        ]
        result = {"templateId": pattern.template_id, "parameters": parameters}
        api_key = value("sms", "SMSIR_API_KEY")
        if not api_key:
            result["notice"] = "برای دریافت متن الگو، کلید SMS.ir را ثبت کنید."
            return ok({"result": result})
        try:
            text = smsir.provider_template(pattern.template_id, api_key)
        except (requests.RequestException, ValueError):
            result["notice"] = "متن الگو از SMS.ir دریافت نشد. شناسه الگو و دسترسی کلید API را بررسی کنید."
            return ok({"result": result})
        example_by_name = {row["name"].upper(): row["example"] for row in parameters}
        slots = re.findall(r"#([A-Za-z0-9_]+)#", text)
        if {name.upper() for name in slots} != example_by_name.keys():
            result["notice"] = "نام پارامترهای ارسالی با نام‌های درج‌شده در متن الگو یکسان نیست."
        preview = re.sub(r"#([A-Za-z0-9_]+)#", lambda match: example_by_name.get(
            match[1].upper(), match[0]), text)
        result.update(text=text, preview=preview)
        return ok({"result": result})


class SiteSettingsView(AdminView):
    def get(self, request, section):
        if section not in SECTIONS:
            return fail("بخش تنظیمات یافت نشد.", 404)
        overrides = SiteSettings.objects.filter(pk=section).values_list("values", flat=True).first() or {}
        return ok({"result": _result(section, overrides)})

    @transaction.atomic
    def patch(self, request, section):
        fields = SECTIONS.get(section)
        if fields is None:
            return fail("بخش تنظیمات یافت نشد.", 404)
        if not isinstance(request.data, dict) or request.data.keys() - fields.keys():
            return fail("فیلد تنظیمات معتبر نیست.")
        cleaned = {}
        for key, value in request.data.items():
            field = fields[key]
            try:
                cleaned[key] = _clean(field, value)
            except (ValueError, ValidationError):
                return fail(f"مقدار «{field.label}» معتبر نیست.")
        record, _ = SiteSettings.objects.select_for_update().get_or_create(pk=section)
        overrides = {**record.values, **cleaned}
        try:
            _validate(section, overrides)
        except ValueError as exc:
            transaction.set_rollback(True)
            message = "نشانی سامیان برای این محیط معتبر نیست." if section == "general" else str(exc)
            return fail(message)
        record.values = overrides
        record.save(update_fields=["values"])
        return ok({"result": _result(section, overrides)}, "تنظیمات ذخیره شد.")
