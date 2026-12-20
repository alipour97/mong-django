"""Site-wide top announcement banner settings stored in SiteSettings."""
from __future__ import annotations

from django.db import transaction

SECTION = "top_banner"
MAX_TEXT_LENGTH = 160
DEVICES = ("desktop", "mobile")
SLOTS = ("left", "center", "right")

SLOT_LABELS = {
    "left": "چپ",
    "center": "وسط",
    "right": "راست",
}

DEVICE_LABELS = {
    "desktop": "دسکتاپ",
    "mobile": "موبایل",
}


def default_top_banner() -> dict:
    return {
        "enabled": False,
        "desktop": {slot: {"enabled": False, "text": ""} for slot in SLOTS},
        "mobile": {slot: {"enabled": False, "text": ""} for slot in SLOTS},
    }


def _normalize(raw: object) -> dict:
    data = default_top_banner()
    if not isinstance(raw, dict):
        return data
    if isinstance(raw.get("enabled"), bool):
        data["enabled"] = raw["enabled"]
    for device in DEVICES:
        raw_device = raw.get(device)
        if not isinstance(raw_device, dict):
            continue
        for slot in SLOTS:
            raw_slot = raw_device.get(slot)
            if not isinstance(raw_slot, dict):
                continue
            enabled = raw_slot.get("enabled")
            text = raw_slot.get("text")
            if isinstance(enabled, bool):
                data[device][slot]["enabled"] = enabled
            if isinstance(text, str):
                data[device][slot]["text"] = text.strip()[:MAX_TEXT_LENGTH]
    return data


def clean_top_banner(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("ساختار تنظیمات تاپ بنر معتبر نیست.")
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("وضعیت فعال‌سازی کلی تاپ بنر نامعتبر است.")

    cleaned: dict = {"enabled": enabled}
    for device in DEVICES:
        raw_device = payload.get(device)
        if not isinstance(raw_device, dict):
            raise ValueError(f"تنظیمات بخش {DEVICE_LABELS[device]} نامعتبر است.")
        cleaned_device = {}
        for slot in SLOTS:
            raw_slot = raw_device.get(slot)
            if not isinstance(raw_slot, dict):
                raise ValueError(
                    f"تنظیمات کادر {SLOT_LABELS[slot]} در {DEVICE_LABELS[device]} نامعتبر است."
                )
            slot_enabled = raw_slot.get("enabled")
            slot_text = raw_slot.get("text", "")
            if not isinstance(slot_enabled, bool):
                raise ValueError(
                    f"وضعیت نمایش کادر {SLOT_LABELS[slot]} در {DEVICE_LABELS[device]} نامعتبر است."
                )
            if not isinstance(slot_text, str):
                raise ValueError(
                    f"متن کادر {SLOT_LABELS[slot]} در {DEVICE_LABELS[device]} نامعتبر است."
                )
            trimmed = slot_text.strip()
            if len(trimmed) > MAX_TEXT_LENGTH:
                raise ValueError(
                    f"متن کادر {SLOT_LABELS[slot]} در {DEVICE_LABELS[device]} باید حداکثر {MAX_TEXT_LENGTH} کاراکتر باشد."
                )
            cleaned_device[slot] = {
                "enabled": slot_enabled,
                "text": trimmed,
            }
        cleaned[device] = cleaned_device
    return cleaned


def load_top_banner() -> dict:
    from apps.adminapi.models import SiteSettings

    raw = SiteSettings.objects.filter(pk=SECTION).values_list("values", flat=True).first()
    return _normalize(raw)


@transaction.atomic
def save_top_banner(payload: object) -> dict:
    from apps.adminapi.models import SiteSettings

    cleaned = clean_top_banner(payload)
    record, _ = SiteSettings.objects.select_for_update().get_or_create(pk=SECTION)
    record.values = cleaned
    record.save(update_fields=["values"])
    return cleaned
