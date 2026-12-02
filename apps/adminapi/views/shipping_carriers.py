from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from rest_framework import serializers

from apps.website.models import ShippingCarrier

from ..envelope import fail, ok
from .auth import AdminView


TRACKING_PLACEHOLDER = "{tracking_code}"
https_url = URLValidator(schemes=["https"])


def secure_url(url):
    https_url(url)
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValidationError("نشانی رهگیری نباید نام کاربری یا رمز داشته باشد.")
    return parts


class CarrierInput(serializers.ModelSerializer):
    code = serializers.RegexField(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,23}\Z", max_length=24)
    trackingUrl = serializers.CharField(source="tracking_url", max_length=512)
    trackingUrlTemplate = serializers.CharField(source="tracking_url_template", max_length=512,
                                                 allow_blank=True, required=False)
    active = serializers.BooleanField(source="is_active", required=False)

    class Meta:
        model = ShippingCarrier
        fields = ("id", "code", "name", "trackingUrl", "trackingUrlTemplate", "active")

    def validate(self, attrs):
        if "code" in attrs:
            attrs["code"] = attrs["code"].upper()
            if self.instance and attrs["code"] != self.instance.code:
                raise serializers.ValidationError("شناسه شرکت پس از ثبت قابل تغییر نیست.")
        old = self.instance
        base = attrs.get("tracking_url", old.tracking_url if old else "")
        template = attrs.get("tracking_url_template", old.tracking_url_template if old else "")
        try:
            base_host = secure_url(base).netloc
            if template:
                sample = template.replace(TRACKING_PLACEHOLDER, "123456")
                if template.count(TRACKING_PLACEHOLDER) != 1 or "{" in sample or "}" in sample:
                    raise ValidationError("در نشانی مستقیم، محل کد رهگیری را با {tracking_code} مشخص کنید.")
                if secure_url(sample).netloc != base_host or urlsplit(template).netloc != base_host:
                    raise ValidationError("نشانی مستقیم رهگیری باید روی همان دامنه باشد.")
        except (ValidationError, ValueError) as exc:
            detail = exc.messages[0] if isinstance(exc, ValidationError) else "نشانی رهگیری معتبر نیست."
            raise serializers.ValidationError(detail) from exc
        return attrs


class ShippingCarriersView(AdminView):
    def get(self, request):
        return ok({"result": CarrierInput(ShippingCarrier.objects.all(), many=True).data})

    def post(self, request):
        return self.save(request)

    @transaction.atomic
    def patch(self, request, carrier_id):
        carrier = ShippingCarrier.objects.select_for_update().filter(pk=carrier_id).first()
        if not carrier:
            return fail("شرکت حمل‌ونقل پیدا نشد.", 404)
        return self.save(request, carrier)

    def save(self, request, carrier=None):
        form = CarrierInput(carrier, data=request.data, partial=carrier is not None)
        if not form.is_valid():
            errors = next(iter(form.errors.values()))
            return fail(str(errors[0]), data=form.errors)
        try:
            with transaction.atomic():
                form.save()
        except IntegrityError:
            return fail("شرکتی با این شناسه قبلاً ثبت شده است.", 409)
        return ok({"result": form.data}, "شرکت حمل‌ونقل ذخیره شد.")
