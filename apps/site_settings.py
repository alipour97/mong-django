"""Operator settings shared by the panel, web processes and scheduled jobs."""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from types import SimpleNamespace

from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings


@dataclass(frozen=True)
class Field:
    label: str
    kind: str = "text"
    fallback: object = ""
    minimum: int = 0
    maximum: int = 2_147_483_647
    help: str = ""
    choices: tuple = ()
    optional: bool = False


# Each SMS event has a fixed set of values supplied by the application. A manager
# can name those values to match the provider's pattern.
SMS_EVENTS = {
    "OTP": ("کد ورود", (("code", "کد ورود", "SMSIR_OTP_PARAM"),)),
    "INVOICE": ("فاکتور پرداخت‌شده (برای مدیران)", (("invoice", "شماره فاکتور", "SMSIR_INVOICE_PARAM"),)),
    "CARD_TRANSFER_RECEIVED": ("دریافت رسید کارت‌به‌کارت", (("invoice", "شماره فاکتور", "SMSIR_CARD_TRANSFER_PARAM"),)),
    "CARD_TRANSFER_APPROVED": ("تأیید کارت‌به‌کارت", (("invoice", "شماره فاکتور", "SMSIR_CARD_TRANSFER_PARAM"),)),
    "ORDER_SHIPPED": ("ارسال سفارش", (
        ("invoice", "شماره فاکتور", "SMSIR_ORDER_SHIPPED_INVOICE_PARAM"),
        ("order_id", "شناسه پیگیری سفارش", "SMSIR_ORDER_SHIPPED_URL_PARAM"),
    )),
    "MANUAL_INVOICE": ("لینک پرداخت فاکتور دستی", (
        ("link", "لینک تکمیل سفارش", "SMSIR_MANUAL_INVOICE_PARAM"),
    )),
}

SECTIONS = {
    "general": {
        "CLARITY_ENABLED": Field("فعال‌سازی Microsoft Clarity", "boolean", False,
                                 help="در صورت فعال بودن، تگ Clarity پس از بارگذاری صفحهٔ فروشگاه اجرا می‌شود."),
        "ERP_CONNECTOR": Field("نرم‌افزار فروش", "choice", choices=(("dadehfa", "داده‌فا"), ("samian", "سامیان")),
                               help="منبع همگام‌سازی سایت. ارسال سفارش و مشتری فعلاً برای داده‌فا در دسترس است."),
        "ERP_WRITES_ENABLED": Field("ارسال سفارش و مشتری به داده‌فا", "boolean",
                                    help="سفارش‌های پرداخت‌شده و مشتری‌های جدید از صف ارسال می‌شوند."),
        "DADEHFA_CARD_TRANSFER_BANK_ID": Field("شناسه بانک کارت‌به‌کارت در داده‌فا", "integer",
                                               help="صفر یعنی استفاده از بانک پیش‌فرض داده‌فا."),
        "DADEHFA_STOREFRONT_WAREHOUSE_IDS": Field("انبارهای فروش آنلاین داده‌فا", "ids"),
        "SAMIAN_BASE_URL": Field("نشانی وب‌سرویس سامیان", "http_url",
                                 help="در محیط توسعه از نشانی سامیان روی پورت ۸۰۸۷ استفاده کنید."),
        "SAMIAN_USERNAME": Field("نام کاربری سامیان"),
        "SAMIAN_PASSWORD": Field("رمز سامیان", "secret"),
        "SAMIAN_TIMEOUT": Field("مهلت پاسخ سامیان (ثانیه)", "integer", minimum=1, maximum=600),
        "SAMIAN_CLUB_ID": Field("شناسه باشگاه مشتریان مانگ در سامیان", "integer", 14051, minimum=1),
        "SAMIAN_BRAND_IDS": Field("شناسه برندها در سامیان", "ids"),
        "STOREFRONT_BRAND_IDS": Field("شناسه برندهای فروشگاه", "ids"),
        "STOREFRONT_STOCK_WAREHOUSE_IDS": Field("انبارهای پیش‌فرض فروش آنلاین سامیان", "ids",
                                                help="انبارهای فعال در تنظیمات شعب اولویت دارند."),
        "BEST_SELLER_SOURCE": Field("منبع محاسبه پرفروش‌ترین‌ها", "choice", "erp",
                                    choices=(("erp", "نرم‌افزار فروش (کل فروش شعب و سایت)"),
                                             ("site", "فقط فروشگاه اینترنتی")),
                                    help="تعیین می‌کند مرتب‌سازی پرفروش‌ترین بر اساس کل فروش نرم‌افزار فروش باشد یا فقط سفارش‌های پرداخت‌شده سایت."),
        "BEST_SELLER_DAYS": Field("بازه محاسبه پرفروش‌ترین‌ها (روز)", "integer", minimum=1, maximum=3650),
        "VOUCHER_HOLD_MINUTES": Field("زمان رزرو کد تخفیف و کارت هدیه (دقیقه)", "integer", maximum=1440),
        "LEBAZAI_API_URL": Field("نشانی سرویس LEBAZAI", "url"),
        "LEBAZAI_API_KEY": Field("کلید سرویس LEBAZAI", "secret"),
        "LEBAZAI_IMAGE_BRAND": Field("نام برند تصاویر در LEBAZAI"),
    },
    "snapp": {
        "SNAPPAY_IS_STAGE": Field("محیط آزمایشی اسنپ‌پی", "boolean",
                                  help="نشانی API باید با محیط انتخاب‌شده مطابقت داشته باشد."),
        "SNAPPAY_BASE_URL": Field("نشانی API اسنپ‌پی", "url"),
        "SNAPPAY_CLIENT_ID": Field("شناسه کلاینت"),
        "SNAPPAY_CLIENT_SECRET": Field("کلید محرمانه کلاینت", "secret"),
        "SNAPPAY_USERNAME": Field("نام کاربری پذیرنده"),
        "SNAPPAY_PASSWORD": Field("رمز عبور پذیرنده", "secret"),
        "PAYHUB_SNAPP_RETURN_URL": Field("نشانی بازگشت اسنپ‌پی", "http_url",
                                         help="دامنه ثبت‌شده نزد اسنپ‌پی که در سرور به هاب پرداخت متصل و مجاز شده است."),
        "SNAPPAY_COMMISSION_TYPE": Field("کد نوع کمیسیون", "integer"),
        "SNAPPAY_TRANSACTION_ID_START": Field("عدد پایه شناسه تراکنش", "integer",
                                               minimum=10_000, maximum=9_999_999_999,
                                               help="عدد پایه به شناسه پرداخت اضافه می‌شود. شناسه‌های استفاده‌شده کنار گذاشته می‌شوند."),
        "SNAPPAY_MERCHANT_DOMAIN": Field("دامنه پذیرنده برای جستجوی محصولات"),
        "SNAPPAY_FEED_REQUIRE_KEY": Field("الزام کلید برای خوراک جستجوی محصولات", "boolean"),
        "SNAPPAY_FEED_API_KEY": Field("کلید خوراک جستجوی محصولات", "secret"),
        "SNAPPAY_RESTRICT_IP": Field("محدودسازی خزنده اسنپ‌پی", "boolean", False),
        "SNAPPAY_CRAWLER_TOKEN": Field("توکن اختصاصی خزنده", "secret"),
        "SNAPPAY_ALLOWED_IPS": Field("آدرس‌های IP مجاز اضافی خزنده", "ips", []),
    },
    "bank": {
        "MELLAT_TERMINAL_ID": Field("شماره ترمینال پیش‌فرض ملت"),
        "MELLAT_USERNAME": Field("نام کاربری پیش‌فرض ملت"),
        "MELLAT_PASSWORD": Field("رمز پیش‌فرض ملت", "secret"),
        "MELLAT_SANDBOX": Field("محیط آزمایشی پیش‌فرض ملت", "boolean"),
        "ZARINPAL_MERCHANT_ID": Field("کد پذیرنده پیش‌فرض زرین‌پال", "secret",
                                      help="کد اختصاصی ثبت‌شده روی هر درگاه اولویت دارد."),
        "ZARINPAL_SANDBOX": Field("محیط آزمایشی زرین‌پال", "boolean"),
        "ZARINPAL_STARTPAY_BASE_URL": Field("نشانی اختصاصی صفحه پرداخت زرین‌پال", "url",
                                           help="با خالی گذاشتن این فیلد، صفحه استاندارد زرین‌پال باز می‌شود."),
    },
    "sms": {
        "SMSIR_API_KEY": Field("کلید API پیامک", "secret"),
    },
}

for event, (_, parameters) in SMS_EVENTS.items():
    SECTIONS["sms"][f"SMSIR_{event}_TEMPLATE_ID"] = Field("شناسه الگوی تأییدشده", "integer")
    for name, label, legacy_key in parameters:
        optional = event == "ORDER_SHIPPED" and name == "order_id"
        SECTIONS["sms"][f"SMSIR_{event}_{name.upper()}_PARAMETER"] = Field(
            f"نام پارامتر «{label}»", "parameter", legacy_key, optional=optional,
            help="اگر لینک در متن قالب ثابت است، این فیلد را خالی بگذارید." if optional else "",
        )


def _cipher():
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"mong:site-settings:{key}".encode()).digest()))
        for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
    ])


def seal(value: str) -> str:
    return _cipher().encrypt(value.encode()).decode() if value else ""


def unseal(value: str) -> str:
    return _cipher().decrypt(value.encode()).decode() if value else ""


def default_value(key: str, field: Field):
    if field.kind == "parameter":
        return getattr(settings, field.fallback)
    return getattr(settings, key, field.fallback)


def resolved(key: str, field: Field, overrides: dict):
    if key not in overrides:
        return default_value(key, field)
    value = overrides[key]
    if field.kind == "secret" and value:
        return unseal(value)
    return value


def current(section: str, *keys: str) -> SimpleNamespace:
    from apps.adminapi.models import SiteSettings

    fields = SECTIONS[section]
    overrides = SiteSettings.objects.filter(pk=section).values_list("values", flat=True).first() or {}
    return SimpleNamespace(**{key: resolved(key, fields[key], overrides) for key in keys})


def value(section: str, key: str):
    return getattr(current(section, key), key)
