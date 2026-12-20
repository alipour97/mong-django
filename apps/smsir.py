"""Send approved SMS.ir patterns and retrieve their metadata."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import requests

from apps.site_settings import SMS_EVENTS, current, value

logger = logging.getLogger(__name__)

BASE_URL = "https://api.sms.ir/v1/"


def normalize_mobile(mobile: str) -> str:
    mobile = (mobile or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if mobile.startswith("+98"):
        return "0" + mobile[3:]
    if mobile.startswith("0098"):
        return "0" + mobile[4:]
    if mobile.startswith("98") and len(mobile) == 12:
        return "0" + mobile[2:]
    if mobile and not mobile.startswith("0"):
        return "0" + mobile
    return mobile


def _log_attempt(mobile: str, template_id: int, accepted: bool, result: str, http_status: int | None = None) -> None:
    # Logging must not change the outcome of sending a message, even inside a transaction.
    from django.db import DatabaseError, transaction
    from apps.adminapi.models import SmsLog

    try:
        with transaction.atomic():
            SmsLog.objects.create(mobile=mobile[:32], template_id=template_id, accepted=accepted,
                                  result=result, http_status=http_status)
    except DatabaseError:
        logger.exception("Could not save SMS log")


def verify_outcome(mobile: str, template_id: int, params: dict[str, str]) -> str:
    """Distinguish explicit refusal from responses that cannot establish acceptance."""
    mobile = normalize_mobile(mobile)
    payload = {
        "mobile": mobile,
        "templateId": template_id,
        "parameters": [{"name": name, "value": str(item)} for name, item in params.items()],
    }
    api_key = value("sms", "SMSIR_API_KEY")
    if not api_key:
        logger.error("sms.ir API key is not configured")
        _log_attempt(mobile, template_id, False, "missing_api_key")
        return "missing_api_key"
    try:
        resp = requests.post(
            BASE_URL + "send/verify", json=payload, timeout=15,
            headers={"x-api-key": api_key, "Accept": "application/json"},
        )
        body = resp.json() if resp.content else {}
        if not isinstance(body, dict):
            raise ValueError("Invalid SMS.ir response")
    except (requests.RequestException, ValueError) as exc:
        logger.warning("sms.ir verify failed: %s", exc)
        _log_attempt(mobile, template_id, False, "request_or_response_error")
        return "request_or_response_error"
    ok = resp.ok and body.get("status") == 1
    if not ok:
        logger.warning("sms.ir verify rejected (template %s): HTTP %s %s", template_id, resp.status_code, body.get("message"))
    result = "accepted" if ok else "rejected"
    if not ok and (resp.status_code >= 500 or body.get("status") in (None, 1)):
        result = "request_or_response_error"
    _log_attempt(mobile, template_id, ok, result, resp.status_code)
    return result


def provider_template(template_id: int, api_key: str) -> str:
    response = requests.get(
        f"{BASE_URL}templates/{template_id}",
        headers={"x-api-key": api_key, "Accept": "application/json"},
        timeout=8,
        allow_redirects=False,
    )
    response.raise_for_status()
    body = response.json()
    data = body.get("data") if isinstance(body, dict) and body.get("status") == 1 else None
    text = data.get("templateText") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("SMS.ir did not return template text")
    return text


def send_verify(mobile: str, template_id: int, params: dict[str, str]) -> bool:
    return verify_outcome(mobile, template_id, params) == "accepted"


@dataclass(frozen=True)
class Template:
    template_id: int
    parameters: dict[str, str]

    @property
    def enabled(self) -> bool:
        return bool(self.template_id)

    def outcome(self, mobile: str, **values: str) -> str:
        return verify_outcome(mobile, self.template_id, self._params(values)) if self.template_id else "disabled"

    def send(self, mobile: str, **values: str) -> bool:
        return bool(self.template_id and send_verify(mobile, self.template_id, self._params(values)))

    def _params(self, values: dict) -> dict:
        return {provider_name: values[name] for name, provider_name in self.parameters.items()}


def template(event: str) -> Template:
    prefix = f"SMSIR_{event}_"
    id_key = prefix + "TEMPLATE_ID"
    names = {name: prefix + name.upper() + "_PARAMETER" for name, _, _ in SMS_EVENTS[event][1]}
    config = current("sms", id_key, *names.values())
    return Template(getattr(config, id_key),
                    {name: label for name, key in names.items() if (label := getattr(config, key))})


def send_otp(mobile: str, code: str) -> bool:
    return template("OTP").send(mobile, code=code)


def send_invoice(mobile: str, number: str) -> bool:
    return template("INVOICE").send(mobile, invoice=number)


def send_manual_invoice(mobile: str, link: str) -> str:
    return template("MANUAL_INVOICE").outcome(mobile, link=link)
