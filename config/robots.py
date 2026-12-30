"""
Crawl-budget protection for the API/media host (e.g. newapi.mong.ir).

- Serves /robots.txt (200 OK) so Googlebot stops wasting ~40% of domain crawl
  budget on JSON API endpoints while keeping product images (/img/, /media/,
  /cdn/) and SnappPay/SearchWise feeds fully crawlable.
- Adds X-Robots-Tag: noindex, nofollow to API/admin/payment endpoints (never
  to images/media, which must stay indexable for Google Images & Merchant
  Listings).
"""
from __future__ import annotations

from django.http import HttpResponse

ROBOTS_TXT = "\n".join([
    "User-agent: *",
    "Allow: /img/",
    "Allow: /media/",
    "Allow: /cdn/",
    "Allow: /api/snappay/",
    "Allow: /api/SnappPay/",
    "Allow: /api/v1/snappay/",
    "Allow: /api/v1/SnappPay/",
    "Allow: /wp-json/",
    "Disallow: /api/",
    "Disallow: /django-admin/",
    "Disallow: /mellat/",
    "",
])

_NOINDEX_PREFIXES = ("/api/", "/django-admin/", "/mellat/", "/wp-json/")


def robots_txt(_request):
    response = HttpResponse(ROBOTS_TXT, content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "public, max-age=3600"
    return response


class ApiNoIndexMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith(_NOINDEX_PREFIXES):
            response.setdefault("X-Robots-Tag", "noindex, nofollow")
        return response
