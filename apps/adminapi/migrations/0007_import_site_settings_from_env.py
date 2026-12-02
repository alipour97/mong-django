"""Copy explicitly configured legacy environment values without replacing panel edits."""
import base64
import hashlib
import os

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import migrations


GROUPS = {
    "general": """
        ERP_CONNECTOR ERP_WRITES_ENABLED DADEHFA_CARD_TRANSFER_BANK_ID
        DADEHFA_STOREFRONT_WAREHOUSE_IDS SAMIAN_BASE_URL SAMIAN_USERNAME SAMIAN_PASSWORD
        SAMIAN_TIMEOUT SAMIAN_BRAND_IDS STOREFRONT_BRAND_IDS STOREFRONT_STOCK_WAREHOUSE_IDS
        BEST_SELLER_DAYS VOUCHER_HOLD_MINUTES LEBAZAI_API_URL LEBAZAI_API_KEY LEBAZAI_IMAGE_BRAND
    """,
    "snapp": """
        SNAPPAY_BASE_URL SNAPPAY_IS_STAGE SNAPPAY_CLIENT_ID SNAPPAY_CLIENT_SECRET SNAPPAY_USERNAME
        SNAPPAY_PASSWORD PAYHUB_SNAPP_RETURN_URL SNAPPAY_COMMISSION_TYPE SNAPPAY_TRANSACTION_ID_START
        SNAPPAY_MERCHANT_DOMAIN SNAPPAY_FEED_REQUIRE_KEY SNAPPAY_FEED_API_KEY SNAPPAY_RESTRICT_IP
        SNAPPAY_CRAWLER_TOKEN SNAPPAY_ALLOWED_IPS
    """,
    "bank": """
        ZARINPAL_MERCHANT_ID ZARINPAL_SANDBOX ZARINPAL_STARTPAY_BASE_URL
        MELLAT_TERMINAL_ID MELLAT_USERNAME MELLAT_PASSWORD MELLAT_SANDBOX
    """,
    "sms": "SMSIR_API_KEY SMSIR_OTP_TEMPLATE_ID SMSIR_INVOICE_TEMPLATE_ID SMSIR_CARD_TRANSFER_RECEIVED_TEMPLATE_ID "
           "SMSIR_CARD_TRANSFER_APPROVED_TEMPLATE_ID SMSIR_ORDER_SHIPPED_TEMPLATE_ID",
}
ALIASES = {
    "ZARINPAL_MERCHANT_ID": ("ZARINPAL_KEY",),
    "SMSIR_API_KEY": ("SMS_KEY",),
    "SNAPPAY_BASE_URL": ("SNAPPAY_BASE_URL", "SNAPPAY_STAGE_URL"),
    "SNAPPAY_IS_STAGE": ("SNAPPAY_BASE_URL", "SNAPPAY_STAGE_URL"),
    "SAMIAN_BASE_URL": ("SAMIAN_BASE_URL", "SAMIAN_API_URL"),
}
SMS_PARAMETERS = {
    "SMSIR_OTP_CODE_PARAMETER": "SMSIR_OTP_PARAM",
    "SMSIR_INVOICE_INVOICE_PARAMETER": "SMSIR_INVOICE_PARAM",
    "SMSIR_CARD_TRANSFER_RECEIVED_INVOICE_PARAMETER": "SMSIR_CARD_TRANSFER_PARAM",
    "SMSIR_CARD_TRANSFER_APPROVED_INVOICE_PARAMETER": "SMSIR_CARD_TRANSFER_PARAM",
    "SMSIR_ORDER_SHIPPED_INVOICE_PARAMETER": "SMSIR_ORDER_SHIPPED_INVOICE_PARAM",
    "SMSIR_ORDER_SHIPPED_ORDER_ID_PARAMETER": "SMSIR_ORDER_SHIPPED_URL_PARAM",
}
SECRETS = {
    "SAMIAN_PASSWORD", "LEBAZAI_API_KEY", "SNAPPAY_CLIENT_SECRET", "SNAPPAY_PASSWORD",
    "SNAPPAY_FEED_API_KEY", "SNAPPAY_CRAWLER_TOKEN", "ZARINPAL_MERCHANT_ID", "MELLAT_PASSWORD", "SMSIR_API_KEY",
}


def import_settings(apps, schema_editor):
    if not getattr(settings, "IMPORT_SITE_SETTINGS_FROM_ENV", True):
        return

    model = apps.get_model("adminapi", "SiteSettings")
    rows = model.objects.using(schema_editor.connection.alias)
    material = hashlib.sha256(f"mong:site-settings:{settings.SECRET_KEY}".encode()).digest()
    cipher = Fernet(base64.urlsafe_b64encode(material))

    for section, keys in GROUPS.items():
        record = rows.select_for_update().filter(pk=section).first()
        existing = record.values if record else {}
        values = {}
        settings_keys = {key: key for key in keys.split()}
        if section == "sms":
            settings_keys.update(SMS_PARAMETERS)

        for key, django_key in settings_keys.items():
            env_keys = ALIASES.get(key, (django_key,))
            if key in existing or not any(name in os.environ for name in env_keys):
                continue
            value = getattr(settings, django_key)
            values[key] = cipher.encrypt(value.encode()).decode() if key in SECRETS and value else value

        if values:
            if record:
                record.values = {**record.values, **values}
                record.save(update_fields=["values"], using=schema_editor.connection.alias)
            else:
                rows.create(section=section, values=values)


class Migration(migrations.Migration):
    dependencies = [("adminapi", "0006_sitesettings")]
    operations = [migrations.RunPython(import_settings, migrations.RunPython.noop)]
