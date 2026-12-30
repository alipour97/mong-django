"""
URL Configuration for mong_samian.
"""
from django.contrib import admin
from apps.storefront.searchwise_feed import SearchwiseFeedView
from django.urls import path, include
from django.conf import settings

from apps.site_settings import value as site_value
from django.conf.urls.static import static
from django.http import JsonResponse

def health_check(request):
    return JsonResponse({
        "status": "healthy",
        "service": "mong_backend",
        "erp": site_value('general', 'ERP_CONNECTOR'),
    })

from apps.website.media import cdn_file, media_file
from apps.website.views import image_variant
from config.robots import robots_txt
from django.urls import re_path

urlpatterns = [
    path("robots.txt", robots_txt, name="robots-txt"),
    # /admin is the Next.js admin panel (nginx); Django admin lives here
    path("django-admin/", admin.site.urls),
    path("api/health/", health_check, name="health-check"),
    path("api/v1/", include("apps.storefront.urls")),
    path("api/admin/v1/", include("apps.adminapi.urls")),
    # The payment hub: its routes sit at the root, as on Mong.Pay (apps/payhub/urls.py)
    path("", include("apps.payhub.urls")),
    # SnappPay Crawler Feed & API (Legacy and Modern endpoints, handles both snappay and SnappPay)
    re_path(r"^api/[Ss]napp[Pp]?ay/", include("apps.storefront.snappay_urls")),
    re_path(r"^api/v1/[Ss]napp[Pp]?ay/", include("apps.storefront.snappay_urls")),
    # SnappPay search, in the SearchWise WooCommerce plugin's shape (apps/storefront/searchwise_feed.py)
    re_path(r"^(?:api/)?wp-json/v1/product/feed/?$", SearchwiseFeedView.as_view(), name="searchwise-feed"),
    re_path(r"^(?:api/)?img/(?P<key>.+)$", image_variant),
    re_path(r"^(?:api/)?media/(?P<path>.+)$", media_file),
    re_path(r"^(?:api/)?cdn/(?P<path>.+)$", cdn_file),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
