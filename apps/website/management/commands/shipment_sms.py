from django.core.management.base import BaseCommand, CommandError

from apps.storefront import shipment_notifications as outbox
from apps.website.models import ShipmentNotification


class Command(BaseCommand):
    help = "Dispatch shipment notices or reconcile an uncertain SMS.ir response after manual verification."

    def add_arguments(self, parser):
        parser.add_argument("--order", type=int, help="Website invoice primary key to reconcile")
        parser.add_argument("--provider-result", choices=("accepted", "unsent"))

    def handle(self, *args, **options):
        order_id, result = options["order"], options["provider_result"]
        if order_id is None and result is None:
            outbox.dispatch()
            return
        if order_id is None or result is None:
            raise CommandError("--order and --provider-result are required together.")
        job = ShipmentNotification.objects.filter(order_id=order_id).first()
        state = outbox.State.SENT if result == "accepted" else outbox.State.FAILED
        if not job or not outbox.finish(
            job.pk, state, "provider_confirmed_" + result, expected=outbox.State.REVIEW,
            expected_attempt=job.attempts,
        ):
            raise CommandError("There is no notice awaiting reconciliation for this order.")
        self.stdout.write(self.style.SUCCESS(f"Notice reconciled as {state}."))
