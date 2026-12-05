from decimal import Decimal

from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from apps.storefront import fulfillment
from apps.website.models import Invoice, Shipment, ShipmentNotification

from ..envelope import fail, ok
from ..models import AdminRole
from .auth import AdminView


class PackageItemInput(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))


class TrackingCodeField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class PackageInput(serializers.Serializer):
    carrierCode = serializers.CharField(max_length=24)
    trackingCode = TrackingCodeField(max_length=120)
    branchId = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    items = PackageItemInput(many=True, allow_empty=False)


class CorrectionInput(serializers.Serializer):
    trackingCode = TrackingCodeField(max_length=120)
    reason = serializers.CharField(max_length=500)


class ResendInput(serializers.Serializer):
    notificationState = serializers.ChoiceField(choices=ShipmentNotification.State.values, allow_null=True)
    notificationAttempts = serializers.IntegerField(min_value=0, max_value=2**31 - 1)


def can_manage(user):
    return bool(user.role and not user.role.is_deleted and user.role.role_type == AdminRole.Type.ADMIN)


class FulfillmentView(AdminView):
    def get(self, request, order_id):
        order = Invoice.objects.filter(fulfillment.ELIGIBLE, pk=order_id).select_related("shipping_method__type").first()
        if not order:
            return fail("سفارش قابل ارسال یافت نشد.", 404)
        return ok({"result": fulfillment.panel(order, can_manage=can_manage(request.user))})

    def post(self, request, order_id):
        if not can_manage(request.user):
            raise PermissionDenied("مدیریت ارسال فقط برای نقش ادمین مجاز است.")
        if not isinstance(request.data, dict):
            return fail("اطلاعات ارسال معتبر نیست.")
        action = request.data.get("action")
        if action not in ("prepare", "save", "delete", "finalize", "correct", "retry", "resend"):
            return fail("عملیات ارسال معتبر نیست.")
        package_id = request.data.get("shipmentId")
        if package_id is not None and (type(package_id) is not int or not 0 < package_id < 2**63):
            return fail("شناسه مرسوله معتبر نیست.")
        data = {}
        serializer = {"save": PackageInput, "correct": CorrectionInput, "resend": ResendInput}.get(action)
        if serializer:
            form = serializer(data=request.data)
            if not form.is_valid():
                message = ("اطلاعات وضعیت فعلی پیامک معتبر نیست." if action == "resend"
                           else "تعداد، روش ارسال، کد رهگیری یا دلیل اصلاح را بررسی کنید.")
                return fail(message)
            data = form.validated_data
        try:
            order = fulfillment.change(order_id, request.user, action, data, package_id)
        except (Invoice.DoesNotExist, Shipment.DoesNotExist):
            return fail("فاکتور یا مرسوله یافت نشد.", 404)
        except fulfillment.FulfillmentError as exc:
            return fail(str(exc), 409)
        return ok({"result": fulfillment.panel(order, can_manage=True)})
