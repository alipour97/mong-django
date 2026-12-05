"""Transactional outbox for the SMS.ir shipment notice."""
import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps import smsir
from apps.website.models import Invoice, ShipmentNotification
from .fulfillment import audit

logger = logging.getLogger(__name__)
State = ShipmentNotification.State
STALE = timedelta(minutes=5)


@transaction.atomic
def finish(job_id, state, result, *, expected=State.SENDING, expected_attempt=None):
    jobs = ShipmentNotification.objects.filter(pk=job_id, state=expected)
    if expected_attempt is not None:
        jobs = jobs.filter(attempts=expected_attempt)
    changed = jobs.update(state=state, error=result)
    if not changed:
        return False
    job = ShipmentNotification.objects.get(pk=job_id)
    if state == State.SENT:
        Invoice.objects.filter(pk=job.order_id).update(shipment_notification_sent_at=timezone.now())
    audit(job.order_id, "notification_" + state, result=result, attempt=job.attempts)
    return True


def deliver(job_id):
    pattern = smsir.template("ORDER_SHIPPED")
    if not pattern.enabled:
        return False
    with transaction.atomic():
        claimed = ShipmentNotification.objects.filter(pk=job_id, state=State.PENDING).update(
            state=State.SENDING, attempted_at=timezone.now(), attempts=F("attempts") + 1,
        )
        if not claimed:
            return False
        job = ShipmentNotification.objects.select_related("order__customer").get(pk=job_id)
    order = job.order
    if (order.state != Invoice.State.SUCCESSFUL or order.is_deleted or (order.is_test and not job.manually_requested)
            or order.fulfillment_status != Invoice.Fulfillment.SHIPPED):
        return finish(job_id, State.SKIPPED, "ineligible_order", expected_attempt=job.attempts)
    mobile = smsir.normalize_mobile(order.customer.cellphone)
    if not re.fullmatch(r"09[0-9]{9}", mobile):
        return finish(job_id, State.FAILED, "invalid_customer_mobile", expected_attempt=job.attempts)
    try:
        outcome = pattern.outcome(mobile, invoice=order.number, order_id=str(order.pk))
    except Exception:
        logger.exception("Could not determine SMS.ir result for shipment notice %s", job_id)
        outcome = "request_or_response_error"
    state = {
        "accepted": State.SENT,
        "rejected": State.FAILED,
        "missing_api_key": State.FAILED,
    }.get(outcome, State.REVIEW)
    return finish(job_id, state, outcome, expected_attempt=job.attempts)


def dispatch(limit=50):
    stale = ShipmentNotification.objects.filter(state=State.SENDING, attempted_at__lt=timezone.now() - STALE)
    for job_id, attempts in stale.order_by("attempted_at").values_list("pk", "attempts")[:limit]:
        finish(job_id, State.REVIEW, "stale_claim", expected_attempt=attempts)
    pending = ShipmentNotification.objects.filter(state=State.PENDING).order_by("pk")
    for job_id in pending.values_list("pk", flat=True)[:limit]:
        deliver(job_id)
