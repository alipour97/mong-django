"""
Paid orders on their way to the sales software. An order waits here until the connector has
taken it, so a failure or a closed door loses nothing: the next run sends it again.
"""
from __future__ import annotations

import logging
import threading

from django.db import close_old_connections
from django.utils import timezone

from apps.website.models import Invoice

from .connector import Log, get_connector

logger = logging.getLogger(__name__)


def waiting():
    return Invoice.objects.filter(state=Invoice.State.SUCCESSFUL, is_deleted=False, erp_sent_at__isnull=True).order_by("id")


def send(invoice: Invoice) -> bool | None:
    try:
        get_connector().push(invoice)
    except Exception as exc:  # the order stays queued and the panel shows why
        logger.exception("invoice %s not sent", invoice.pk)
        Invoice.objects.filter(pk=invoice.pk).update(erp_error=str(exc)[:2000], last_modified=timezone.now())
        return False
    return True if Invoice.objects.filter(pk=invoice.pk, erp_sent_at__isnull=False).exists() else None


def send_soon(invoice_id: int) -> None:
    """The customer's redirect must not wait on the software; the scheduled run is the safety net."""

    def run():
        close_old_connections()
        try:
            invoice = waiting().filter(pk=invoice_id).first()
            if invoice:
                send(invoice)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def run(log: Log) -> dict:
    connector = get_connector()
    sent = failed = 0
    for invoice in waiting():
        result = send(invoice)
        if result is True:
            sent += 1
        elif result is False:
            failed += 1
    before = Invoice.objects.filter(erp_taken_at__isnull=False).count()
    connector.follow(log)
    taken = Invoice.objects.filter(erp_taken_at__isnull=False).count() - before
    log(f"outbox: {sent} handed over, {failed} failed, {taken} taken")
    return {"sent": sent, "failed": failed, "taken": taken}
