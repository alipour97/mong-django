"""
Storefront API v1 (<SITE_URL>/api/v1/...), a drop-in for the legacy
api.mong.ir so the unchanged Next.js frontend works against it.

Response shapes are checked against real responses saved in
contract_fixtures/. Data access and product rendering live in catalog.py.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import unquote

from django.db.models import Avg
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.site_settings import value as site_value
from apps.website.models import (
    Banner,
    Branch,
    Category,
    CategoryTag,
    City,
    Collection,
    CompanyInfo,
    Customer,
    CustomTheme,
    CustomThemePage,
    FileMedia,
    MediaAttachment,
    Outfit,
    PrimaryConfig,
    Product,
    ProductComment,
    ProductSlugAlias,
    ProductCommentLike,
    ProductTag,
    ProductVariant,
    Province,
    SelectedProduct,
    SiteSetting,
    Tag,
    Theme,
    ThemePage,
)

from apps.website import images as site_images
from apps.website import slugs

from . import catalog
from .envelope import MSG_FETCHED, MSG_FETCHED_ONE, MSG_NOT_FOUND, MSG_NOT_FOUND_REQUIRED, MSG_SENT, iso, jalali, not_found, ok, server_error

logger = logging.getLogger(__name__)


class PublicView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []


def _ids(request) -> list[int]:
    return [int(i) for i in (request.data.get("items") or []) if str(i).lstrip("-").isdigit()]


# -----------------------------------------------------------------------------
# Configs, company, theme
# -----------------------------------------------------------------------------
class AnalyticsSettingsView(PublicView):
    def get(self, request):
        response = ok({"clarityEnabled": site_value("general", "CLARITY_ENABLED") is True})
        response["Cache-Control"] = "no-store"
        return response


class TopBannerView(PublicView):
    def get(self, request):
        from apps.top_banner import load_top_banner

        response = ok({"result": load_top_banner()})
        response["Cache-Control"] = "no-store"
        return response


class PrimaryConfigGetConfigView(PublicView):
    """
    GET  PrimaryConfig/GetConfig/<key> -> {"id", "key", "value": <parsed JSON>}
    POST PrimaryConfig/Get {"key"}     -> [{"id", "key", "value": "<raw JSON string>"}]
    """

    def get(self, request, key: str = ""):
        pc = PrimaryConfig.objects.filter(key=key, is_deleted=False).first()
        if not pc:
            return server_error()
        raw = _config_value(pc)
        try:
            value = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            value = raw
        return ok({"id": pc.id, "key": pc.key, "value": value})

    def post(self, request, key: str = ""):
        key = key or request.data.get("key", "")
        rows = [{"id": pc.id, "key": pc.key, "value": _config_value(pc)} for pc in PrimaryConfig.objects.filter(key=key, is_deleted=False)]
        return ok(rows)


def _config_value(pc: PrimaryConfig) -> str:
    """The stored JSON with media URLs rewritten; the branches list comes from the Branch table."""
    raw = pc.value
    if pc.key == "businessDepartments" and raw:
        branches = Branch.objects.filter(show_on_site=True)
        if branches.exists():
            value = json.loads(raw)
            value["departmentList"] = [b.as_department() for b in branches]
            raw = json.dumps(value, ensure_ascii=False)
    return site_images.rewrite_media_in_text(raw)


def _company_media(record_id: int) -> dict | None:
    att = MediaAttachment.objects.filter(
        table=MediaAttachment.Table.COMPANY_INFOS, record_id=record_id, is_deleted=False
    ).order_by("-id").first()
    if not att:
        return None
    file_media = FileMedia.objects.filter(url=att.media_url, is_deleted=False).values_list("id", flat=True).first()
    return {
        "url": site_images.site_media_url(att.media_url), "mediaId": att.id, "fileMediaId": file_media,
        "alternative": att.alternative, "tooltipTitle": att.tooltip_title,
    }


class CompanyInfoView(PublicView):
    """GET CompanyInfo/GetCompanyInfo. Logo = company media record 1, favicon = record 2."""

    def get(self, request):
        info = CompanyInfo.objects.filter(is_deleted=False).first()
        setting = SiteSetting.objects.filter(is_deleted=False).first()
        phones = [p for p in (info.phone_numbers if info else "").split(",") if p.strip()]
        keywords = [k for k in (info.keywords if info else "").split(",") if k.strip()]
        return ok({
            "name": info.name if info else "",
            "description": info.description if info else "",
            "address": info.address if info else "",
            "phoneNumbers": phones,
            "postalCode": info.postal_code if info else "",
            "keywords": keywords,
            "webSiteLogo": _company_media(1),
            "favicon": _company_media(2),
            "minQty": float(setting.min_qty) if setting else 1.0,
        })


def _theme_colors(t) -> dict:
    return {
        "white": t.white_color, "whiteHover": t.white_hover_color, "primary1": t.primary1_color,
        "primary2": t.primary2_color, "secondary": t.secondary_color, "border": t.border_color,
        "cta": t.cta_color, "ctaHover": t.cta_hover_color, "ctaDisabled": t.cta_disabled_color,
        "focus": t.focus_color, "highlight": t.highlight_color or None, "alert": t.alert_color,
    }


class SettingGetDefaultThemeView(PublicView):
    """GET Setting/GetDefaultTheme -> pages per type + color palette of the active theme."""

    def get(self, request):
        setting = SiteSetting.objects.filter(is_deleted=False).first()
        if not setting or not setting.default_theme_id:
            return not_found()
        if setting.is_custom_theme:
            theme = CustomTheme.objects.filter(id=setting.default_theme_id).first()
            links = CustomThemePage.objects.filter(custom_theme_id=setting.default_theme_id, is_deleted=False)
        else:
            theme = Theme.objects.filter(id=setting.default_theme_id).first()
            links = ThemePage.objects.filter(theme_id=setting.default_theme_id, is_deleted=False)
        if not theme:
            return not_found()
        pages = {link.page.type: {"id": link.page.id, "key": link.page.key} for link in links.select_related("page")}
        return ok({"pages": pages, "color": _theme_colors(theme)})


class SortCriteriaGetAllView(PublicView):
    def get(self, request):
        return ok(catalog.SORT_CRITERIA, total_pages=1)


# -----------------------------------------------------------------------------
# Categories
# -----------------------------------------------------------------------------
class CategoryGetAllView(PublicView):
    def get(self, request):
        return ok({"categories": catalog.category_tree_dicts(), "banners": [], "sliders": []})


class CategoryGetByIdView(PublicView):
    def get(self, request, category_id: int):
        cat = Category.objects.filter(id=category_id, is_deleted=False).first()
        if not cat:
            return not_found()
        media = catalog.attachments(MediaAttachment.Table.CATEGORIES, [cat.id]).get(cat.id)
        tags = catalog.tags_for(CategoryTag, "category_id", [cat.id]).get(cat.id)
        data = catalog.category_dict(cat, media=media, tags=tags)
        data.update({
            "parentMapId": cat.parent_map_id or None,
            "created": iso(cat.created),
            "guide": catalog.category_guide(cat),
        })
        return ok(data)


class CategoryGetBreadCrumbsView(PublicView):
    def get(self, request, category_id: int):
        return ok(catalog.breadcrumb_items(category_id), message=MSG_SENT)


class CategoryGetSliderBannerSummariesView(PublicView):
    """POST Category/GetSliderBannerSummaries {"items": [banner ids]} -> active banners in that order."""

    def post(self, request):
        from apps.website.media import is_video_url, mobile_video_url, video_poster_url

        ids = _ids(request)
        found = Banner.objects.filter(id__in=ids, is_deleted=False, is_active=True).in_bulk()
        banners = []
        for b in (found[i] for i in ids if i in found):
            poster = video_poster_url(b.media_url)
            mobile = mobile_video_url(b.media_url)
            banners.append({
                "id": b.id, "mediaUrl": site_images.site_media_url(b.media_url), "link": b.link,
                "displayPriority": b.display_priority, "isBanner": b.is_banner,
                "isVideo": is_video_url(b.media_url),
                "posterUrl": site_images.site_media_url(poster) if poster else "",
                "mobileMediaUrl": site_images.site_media_url(mobile) if mobile else "",
                "showButton": b.show_button, "buttonText": b.button_text, "buttonSize": b.button_size,
            })
        return ok({"banners": banners, "sliders": []}, message=MSG_FETCHED_ONE)


class CategoryGetCategorySummariesView(PublicView):
    def post(self, request):
        ids = _ids(request)
        cats = Category.objects.filter(id__in=ids, is_deleted=False).in_bulk()
        media = catalog.attachments(MediaAttachment.Table.CATEGORIES, cats.keys())
        data = [{"id": c.id, "title": catalog.display_name(c.title), "slug": c.slug, "medias": media.get(c.id, [])} for c in (cats[i] for i in ids if i in cats)]
        return ok(data)


# -----------------------------------------------------------------------------
# Collections and outfits
# -----------------------------------------------------------------------------
def _collection_dict(c: Collection, media: list, media_key: str) -> dict:
    return {
        "id": c.id, "title": catalog.display_name(c.title), "inMainPage": c.in_main_page, "reduction": float(c.reduction),
        "beginningDate": jalali(c.beginning_date), "endDate": jalali(c.end_date),
        "displayPriority": c.display_priority, media_key: media,
    }


def _current_collections():
    now = timezone.now()
    return (
        Collection.objects.filter(is_deleted=False, is_active=True)
        .exclude(end_date__lt=now)
        .exclude(beginning_date__gt=now)
        .order_by("display_priority", "id")
    )


class CollectionGetCollectionSummariesView(PublicView):
    """POST Collection/GetCollectionSummaries {"items": [...]} -> running collections (all when items is empty)."""

    def post(self, request):
        ids = _ids(request)
        qs = _current_collections()
        if ids:
            qs = qs.filter(id__in=ids)
        cols = list(qs)
        media = catalog.attachments(MediaAttachment.Table.COLLECTIONS, [c.id for c in cols])
        return ok([_collection_dict(c, media.get(c.id, []), "medias") for c in cols])


class CollectionGetAllView(PublicView):
    def get(self, request):
        cols = list(Collection.objects.filter(is_deleted=False).order_by("display_priority", "id"))
        media = catalog.attachments(MediaAttachment.Table.COLLECTIONS, [c.id for c in cols])
        return ok([_collection_dict(c, media.get(c.id, []), "mediaAttachments") for c in cols])


class CollectionGetByIdView(PublicView):
    def get(self, request, collection_id: int):
        c = Collection.objects.filter(id=collection_id, is_deleted=False).first()
        if not c:
            return not_found()
        media = catalog.attachments(MediaAttachment.Table.COLLECTIONS, [c.id]).get(c.id, [])
        cats = Category.objects.filter(collection_links__collection=c, collection_links__is_deleted=False, is_deleted=False)
        data = _collection_dict(c, media, "mediaAttachments")
        data.update({
            "categoryCollectionFilters": [],
            "categoryFilters": [
                {"id": cat.id, "title": cat.title, "parentId": cat.parent_id, "isOnlineActive": cat.is_online_active}
                for cat in cats.order_by("id")
            ],
            "categoryCount": cats.count(),
            "hasProducts": c.product_links.filter(is_deleted=False).exists(),
        })
        return ok(data)


def _current_outfits():
    now = timezone.now()
    return Outfit.objects.filter(is_deleted=False, is_active=True).exclude(expiration_date__lt=now).exclude(start_date__gt=now)


def _outfit_dict(o: Outfit, media: list) -> dict:
    return {
        "id": o.id, "title": o.title, "medias": media, "description": o.description, "categoryId": o.category_id,
        "labelTitle": o.label_title, "startDate": jalali(o.start_date), "expirationDate": jalali(o.expiration_date),
    }


class OutfitGetOutfitSummariesView(PublicView):
    def post(self, request):
        ids = _ids(request)
        qs = _current_outfits()
        if ids:
            qs = qs.filter(id__in=ids)
        outfits = list(qs.order_by("id"))
        media = catalog.attachments(MediaAttachment.Table.OUTFITS, [o.id for o in outfits])
        data = [_outfit_dict(o, media.get(o.id, [])) for o in outfits]
        return ok(data, message=MSG_FETCHED if data else MSG_NOT_FOUND)


class OutfitGetAllView(PublicView):
    def get(self, request):
        outfits = list(_current_outfits().order_by("id"))
        if not outfits:
            return not_found([], http_status=404, message=MSG_NOT_FOUND_REQUIRED)
        media = catalog.attachments(MediaAttachment.Table.OUTFITS, [o.id for o in outfits])
        return ok([_outfit_dict(o, media.get(o.id, [])) for o in outfits])


class OutfitGetByIdView(PublicView):
    EMPTY = {"id": 0, "title": None, "medias": None, "description": None, "categoryId": None,
             "labelTitle": None, "startDate": None, "expirationDate": None}

    def get(self, request, outfit_id: int):
        o = _current_outfits().filter(id=outfit_id).first()
        if not o:
            return not_found(self.EMPTY, http_status=404, message=MSG_NOT_FOUND_REQUIRED)
        return ok(_outfit_dict(o, catalog.attachments(MediaAttachment.Table.OUTFITS, [o.id]).get(o.id, [])))


class OutfitGetProductsByIdView(PublicView):
    def get(self, request, outfit_id: int):
        o = _current_outfits().filter(id=outfit_id).first()
        if not o:
            return not_found([])
        ids = list(o.product_links.filter(is_deleted=False).values_list("product_id", flat=True))
        return ok(catalog.render_list(ids))


# -----------------------------------------------------------------------------
# Products
# -----------------------------------------------------------------------------
class ProductGetAllView(PublicView):
    """POST Product/GetAll with IProductFilterPayload."""

    def post(self, request):
        rows = catalog.filter_rows(request.data)
        page, total_pages = catalog.page_of(rows, request.data.get("pageNumber"), request.data.get("pageSize"))
        return ok(catalog.render_list([r.id for r in page]), total_pages=total_pages)


class ProductSearchView(PublicView):
    """POST Product/Search {"query", "size"}."""

    def post(self, request):
        rows = catalog.filter_rows({"search": request.data.get("query", ""), "sortCriteriaId": 2})
        page, total_pages = catalog.page_of(rows, 1, request.data.get("size") or 10)
        return ok(catalog.render_list([r.id for r in page]), total_pages=total_pages)


class ProductGetSelectedProductsView(PublicView):
    def get(self, request):
        selections = list(SelectedProduct.for_slider(request.query_params.get("slider")).filter(is_deleted=False).order_by("sorting_weight", "id"))
        bundle = catalog.ProductBundle.load([s.product_id for s in selections])
        data = []
        for s in selections:
            if s.product_id not in bundle.products:
                continue
            item = bundle.list_item(s.product_id)
            item.update({"selectedProductId": s.id, "sortingWeight": float(s.sorting_weight)})
            if s.color_id and item["details"]:
                item["details"][0]["defaultItemId"] = s.color_id
            data.append(item)
        return ok(data)


class ProductGetByIdView(PublicView):
    EMPTY = {
        "id": 0, "slug": None, "longDescriptionHtml": None, "shortDescriptionHtml": None, "barcode": "",
        "categoryId": 0, "parentCategoryId": None, "brandId": None, "productName": None, "ProductName_En": None,
        "mainImages": None, "productSizeGuid": None, "product_Base_Price": 0, "product_base_reduction": 0,
        "productBaseVat": 0, "reductionPercent": 0, "price": 0, "priceAfterReduction": 0, "reductionPrice": 0,
        "details": None, "description": None, "shortDesc": None, "commentCount": 0, "promotionLabel": None,
        "productFeatures": None, "breadcrumbs": None, "tags": None,
    }

    def get(self, request, product_id: int):
        bundle = catalog.ProductBundle.load([product_id])
        p = bundle.products.get(product_id)
        if not p or p.is_deleted:
            return not_found(self.EMPTY)
        from .payments import snapp_pdp_box  # payments imports this module

        # Outside the bundle, which may be cached: the gateway can be switched off at any time.
        return ok({**bundle.full_detail(product_id), "snappPay": snapp_pdp_box()})


class ProductSuggestView(PublicView):
    """
    POST Product/SuggestProduct {"categoryId", "productId", "excludeIds", "excludeVariantIds"} -> in-stock products of that category,
    newest first. A category with too few is topped up from its parent, then the parent's parent. productId and
    excludeIds/excludeVariantIds (the basket page sends what is already in the basket) are left out.
    """

    LIMIT = 12

    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        cat_id = catalog._safe_int(d.get("categoryId"))
        if not cat_id:
            return ok([])
        exclude = {i for i in (catalog._safe_int(x) for x in [d.get("productId"), *(d.get("excludeIds") or [])]) if i}
        variant_ids = {i for i in (catalog._safe_int(x) for x in d.get("excludeVariantIds") or []) if i}
        if variant_ids:  # basket rows saved before they carried productId
            exclude |= set(ProductVariant.objects.filter(id__in=variant_ids).values_list("product_id", flat=True))
        chain = [c.id for c in reversed(catalog.category_tree().ancestors(cat_id))] or [cat_id]
        picked: list[int] = []
        for cid in chain:
            for r in catalog.filter_rows({"filteredCategoryIds": [cid], "isInStock": True, "sortCriteriaId": 2}):
                if r.id not in exclude:
                    exclude.add(r.id)
                    picked.append(r.id)
                    if len(picked) >= self.LIMIT:
                        return ok(catalog.render_list(picked))
        return ok(catalog.render_list(picked))


class ProductGetFilterByCategoryView(PublicView):
    """GET Product/GetFilterByCategoryId?id=<category> -> price range, colors and sizes, brands, tags."""

    def get(self, request):
        cat_id = request.query_params.get("id")
        rows = catalog.filter_rows({"filteredCategoryIds": [cat_id]} if cat_id else {})
        if not rows:
            return ok({"fromPrice": 0, "toPrice": 0, "filteredValues": [], "brands": [], "tags": []})
        color_ids = set().union(*(r.color_ids for r in rows))
        size_names = set().union(*(r.size_names for r in rows))
        tag_ids = ProductTag.objects.filter(product_id__in=[r.id for r in rows], is_deleted=False).values("tag_id")

        return ok({
            "fromPrice": min(r.price_after for r in rows),
            "toPrice": max(r.price_after for r in rows),
            # Colors (hasColor) then sizes; the site splits them on hasColor.
            "filteredValues": catalog.color_families(color_ids) + catalog.size_options(size_names),
            "brands": catalog.brands_of(rows),
            "tags": [
                {"title": t.title, "parentId": t.parent_id, "parent": None, "tags": None, "id": t.id}
                for t in Tag.objects.filter(id__in=tag_ids, is_deleted=False).order_by("-id")
            ],
        })


class CommentGetByProductIdView(PublicView):
    def get(self, request, product_id: int):
        # Approved ones (status 1); imported rows have is_active off even when approved.
        comments = ProductComment.objects.filter(product_id=product_id, is_deleted=False, status=1).order_by("-id")
        likes: dict[int, list] = {}
        for like in ProductCommentLike.objects.filter(comment__in=comments, is_deleted=False):
            likes.setdefault(like.comment_id, []).append(
                {"id": like.id, "lastModifiedBy": None, "customerId": like.customer_id, "liked": like.liked,
                 "commentId": like.comment_id, "productComment": None})
        names = {c.id: f"{c.first_name} {c.last_name}".strip() for c in Customer.objects.filter(
            id__in={c.commenter_id for c in comments if c.commenter_id})}

        def commenter(c) -> str | None:
            # The site shows «ناشناس» for None.
            return None if c.is_anonymous or c.is_admin_comment else (names.get(c.commenter_id) or None)

        data = [
            {
                "id": c.id, "lastModifiedBy": None, "comment": c.comment, "score": float(c.score),
                "isAdminComment": c.is_admin_comment, "parentId": c.parent_id, "commenterId": c.commenter_id,
                "isBuyer": c.is_buyer, "commenterFullName": commenter(c), "productId": c.product_id, "isActive": True,
                "isAnonymous": c.is_anonymous, "parent": None, "productComments": [], "productCommentLikes": likes.get(c.id, []),
                "title": c.title, "commentMedias": [], "created": iso(c.created),
            }
            for c in comments
        ]
        avg = comments.aggregate(a=Avg("score"))["a"]
        return ok({"productComments": data, "averageScore": float(avg) if avg is not None else None}, message=MSG_FETCHED_ONE)


# -----------------------------------------------------------------------------
# Provinces / cities
# -----------------------------------------------------------------------------
class ProvinceGetAllView(PublicView):
    def get(self, request):
        return ok([
            {"id": p.id, "name": p.name, "countryId": p.country_id, "latitude": p.latitude, "longitude": p.longitude,
             "countryDto": None, "cityDtOs": None}
            for p in Province.objects.filter(is_deleted=False).order_by("id")
        ])


class CityGetAllView(PublicView):
    def get(self, request, province_id: int):
        return ok([
            {"id": c.id, "name": c.name, "provinceId": c.province_id, "latitude": c.latitude, "longitude": c.longitude,
             "provinceDto": None}
            for c in City.objects.filter(province_id=province_id, is_deleted=False).order_by("id")
        ])


# -----------------------------------------------------------------------------
# SearchEngine (served from the admin API host in the legacy system).
# These return raw values / schema.org JSON-LD, not the envelope.
# -----------------------------------------------------------------------------
def _slug(slug: str) -> str:
    return unquote(slug).strip()


def _by_slug(qs, slug: str, preferred=()):
    """
    The row with exactly this slug; else one whose slug is the same address
    spelled differently (ي/ی, invisible marks, encoding; see website/slugs.py),
    preferring ids in preferred, then the oldest.
    """
    exact = qs.filter(slug=_slug(slug)).first()
    if exact:
        return exact
    matches = list(qs.filter(slug_key=slugs.slug_key(slug)).order_by("id"))
    return next((m for m in matches if m.id in preferred), matches[0] if matches else None)


def _product_by_slug(slug: str) -> Product | None:
    listed = {r.id for r in catalog.listing_rows()}
    qs = catalog.on_sale(Product.objects.filter(is_deleted=False)).select_related("category", "brand")
    found = _by_slug(qs, slug, listed)
    if found:
        return found
    # An address the product had before (services/ai_slugs.py): the page sees the
    # current one in the meta's canonical and answers with a 301.
    alias = ProductSlugAlias.objects.filter(slug_key=slugs.slug_key(slug)).first()
    return qs.filter(pk=alias.product_id).first() if alias else None


def _category_by_slug(slug: str) -> Category | None:
    qs = Category.objects.filter(is_deleted=False)
    return _by_slug(qs, slug, set(catalog.category_tree().nodes))


def _toman(rial: int) -> str:
    return f"{int(rial) // 10:,}"


# Search snippets: Google shows about 60 characters of a title (the site appends
# " | مانگ") and about 160 of a description, so longer text is cut at a word.
SEO_TITLE_MAX = 54
SEO_DESCRIPTION_MAX = 160


# Words a cut title must not end on ("... فاق بلند با").
_DANGLING = {"با", "و", "از", "در", "به", "برای", "که", "یا", "تا", "بر", "را", "های", "ها", "مدل", "طرح", "یقه"}


def _clip(text: str, limit: int) -> str:
    """Cut at a «،» when one is far enough in, else at a word, never on a word that leaves the phrase open."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit + 1]
    comma = max(cut.rfind("،"), cut.rfind(","))
    if comma >= limit * 0.6:
        cut = cut[:comma]
    else:
        cut = cut.rsplit(" ", 1)[0]
    words = cut.rstrip(" ،,.-|:؛").split(" ")
    while len(words) > 1 and words[-1] in _DANGLING:
        words.pop()
    # "... با پاچه" of "با پاچه های گشاد": a phrase the cut opened but did not finish goes whole.
    opened = max((i for i, w in enumerate(words) if w in ("با", "و", "از", "در", "برای")), default=-1)
    if opened > 2 and len(words) - opened <= 2:
        words = words[:opened]
    while len(words) > 1 and words[-1] in _DANGLING:
        words.pop()
    return " ".join(words).rstrip(" ،,.-|:؛")


_womens = catalog.womens


def _category_seo(cat: Category, leaves: list[Category]) -> tuple[str, str]:
    """The admin's title and description when written (Category.seo_title, seo_description), else made from the name."""
    item = _womens(catalog.category_label(cat))
    title = catalog.with_year(cat.seo_title.strip()) or f"خرید {item} | مدل‌های جدید {catalog.jalali_year()} و قیمت روز"
    description = catalog.with_year(cat.seo_description.strip())
    if not description:
        description = f"خرید آنلاین {item} با جدیدترین مدل‌ها، رنگ‌ها و سایزهای مختلف و قیمت روز در فروشگاه اینترنتی مانگ."
        kinds = [catalog.display_name(c.title) for c in leaves if c.id != cat.id][:3]
        if kinds:
            description += " شامل " + "، ".join(kinds) + "."
    return _clip(title, SEO_TITLE_MAX), _clip(description, SEO_DESCRIPTION_MAX)


def _product_seo_title(name: str, ai_title: str, category: str) -> str:
    """The AI title says what the item is ("کت زنانه توئیت ..."); the name is the model ("ولنتینا")."""
    if ai_title:
        ai_title = catalog.display_name(ai_title)
        title = f"{ai_title} مدل {name}"
        # The AI title alone when it already names the model ("دورس ... مدل 1982" for "دورس 1982"),
        # or rather than a cut model name.
        if set(name.split()) <= set(ai_title.split()) or len(title) > SEO_TITLE_MAX:
            title = ai_title
    else:
        title = f"خرید {name} | {_womens(category)}" if category else f"خرید {name}"
    return _clip(title, SEO_TITLE_MAX)


def _product_description(name: str, ai_title: str, category: str, price: int, colors: list, sizes: list) -> str:
    """For a product without LEBAZAI's meta description: what it is, its price, colors and sizes."""
    what = catalog.display_name(ai_title) if ai_title else (f"{_womens(category)} {name}" if category else name)
    text = f"خرید آنلاین {what} از مانگ با قیمت {_toman(price)} تومان."
    if colors:
        text += f" رنگ‌ها: {'، '.join(colors[:4])}."
    if sizes:
        text += f" سایزها: {'، '.join(sizes[:6])}."
    return _clip(text, SEO_DESCRIPTION_MAX)


class SearchEngineIndexView(PublicView):
    def get(self, request, entity_type: str, slug: str):
        if entity_type == "product":
            p = _product_by_slug(slug)
            return Response(p.id if p else 0)
        if entity_type == "category":
            c = _category_by_slug(slug)
            return Response(c.id if c else 0)
        return Response(0)


class ProductAddressView(PublicView):
    """The short share link /p/<id> asks here for the product's current address."""

    def get(self, request, product_id: int):
        p = catalog.on_sale(Product.objects.filter(is_deleted=False, pk=product_id)).only("slug").first()
        if not p:
            return Response(None, status=404)
        return Response({"slug": p.slug})


# AI style tags that read as product facts; the rest (age group, formality score…) stay internal.
_PUBLIC_AI_TAGS = {"نوع", "مناسبت", "طرح"}  # season and style are in the spec table


def _branch_names() -> list[str]:
    """The shops on the branches page: the Branch table, else the admin's stored list."""
    titles = list(Branch.objects.filter(show_on_site=True).order_by("display_order", "id").values_list("title", flat=True))
    if titles:
        return [t for t in titles if t.strip()]
    pc = PrimaryConfig.objects.filter(key="businessDepartments", is_deleted=False).first()
    try:
        departments = (json.loads(pc.value) if pc and pc.value else {}).get("departmentList") or []
    except (json.JSONDecodeError, AttributeError):
        return []
    return [d.get("depTitle", "").strip() for d in departments if isinstance(d, dict) and d.get("depTitle", "").strip()]


class HomeGuideView(PublicView):
    """GET SearchEngine/home/guide -> the home page's "درباره مانگ" box (catalog.home_guide), or null."""

    def get(self, request):
        return Response(catalog.home_guide(_branch_names()))


class SearchEngineMetaView(PublicView):
    def get(self, request, entity_type: str, slug: str):
        if entity_type == "product":
            return self._product(slug)
        if entity_type == "category":
            return self._category(slug)
        if entity_type == "blog":
            from . import blog

            a = blog.find_visible(slug)
            return Response(blog.seo_meta(a)) if a else Response(None, status=404)
        return Response(None, status=404)

    def _product(self, slug):
        p = _product_by_slug(slug)
        if not p:
            return Response(None, status=404)
        bundle = catalog.ProductBundle.load([p.id])
        pr = bundle.pricing(p.id)
        images = bundle.main_images(p.id)
        category = catalog.display_name(p.category.title) if p.category else ""
        ai = getattr(p, "ai_profile", None)
        product_name = catalog.display_name(p.title)
        ai_title = ai.title if ai and ai.title else ""
        meta_desc = ai.meta_description if ai and ai.meta_description else catalog.readable(p.short_desc)
        reviews = ProductComment.objects.filter(product=p, is_deleted=False, status=1).count()
        url = f"/products-item/{p.slug}"

        # The search phrases, then LEBAZAI's short selling points, which the page keeps out of sight. The AI's style
        # tags stay out: they are internal labels ("4 — نیمه‌رسمی", "میانسال، مسن").
        keywords = list(ai.search_keywords) if ai and ai.search_keywords else []
        if not keywords:
            keywords = [t["title"] for t in catalog.tags_for(ProductTag, "product_id", [p.id]).get(p.id, [])]
        keywords += [b.strip() for b in (ai.summary_bullets if ai and ai.summary_bullets else []) if isinstance(b, str)]
        keywords = list(dict.fromkeys(k for k in keywords if k))
        keywords_str = ", ".join(keywords) if keywords else ""

        data = {
            "context": "https://schema.org/",
            "type": "Product",
            "name": product_name,
            "alternateName": ai_title or None,
            # For the <title> only; the page drops it before writing the JSON-LD.
            "seoTitle": _product_seo_title(product_name, ai_title, category),
            "image": [i["mediaUrl"] for i in images if not i["isVideo"]],
            "video": [i["mediaUrl"] for i in images if i["isVideo"]],
            "description": None,  # below, once the colors and sizes are known
            "keywords": keywords_str,
            "canonical": url,
            "brand": {"type": "Brand", "name": catalog.MONG_BRAND["title"]},
            "sku": p.barcode,
            "offers": {
                "type": "Offer",
                "url": url,
                "priceCurrency": "IRR",
                "price": int(pr.after),  # schema.org wants a bare number; "69,800,000" is invalid
                "availability": "https://schema.org/InStock" if bundle.in_stock(p.id) else "https://schema.org/OutOfStock",
                "itemCondition": "https://schema.org/NewCondition",
                "shippingDetails": catalog.SHIPPING_DETAILS,
                "hasMerchantReturnPolicy": catalog.RETURN_POLICY,
            },
        }
        # A product without a photo is not a listing Google accepts ("image" is required): the page
        # leaves its Product schema out and asks not to be indexed until LEBAZAI brings photos.
        if not data["image"]:
            data["noindex"] = True
        variants = bundle.visible_variants(p.id)
        colors = list(dict.fromkeys(v.color.name for v in variants if v.color))
        sizes = list(dict.fromkeys(v.size.name for v in variants if v.size))
        if colors:
            data["color"] = "، ".join(colors)
        if sizes:
            data["size"] = sizes
        data["description"] = meta_desc or _product_description(product_name, ai_title, category, pr.after, colors, sizes)
        # The spec table, then the AI's facts it does not cover (type, occasion, pattern).
        facts = [{"type": "PropertyValue", "name": f["label"], "value": f["value"]} for f in catalog.product_specs(p, ai)]
        facts += [
            {"type": "PropertyValue", "name": t["label"], "value": t["value"]}
            for t in (ai.tags if ai and ai.tags else [])
            if t.get("label") in _PUBLIC_AI_TAGS and t.get("value")
        ]
        if facts:
            data["additionalProperty"] = facts
        # Google rejects a rating built from zero reviews, which sinks the whole Product snippet.
        if reviews:
            data["aggregateRating"] = {
                "type": "AggregateRating",
                "ratingValue": f"{float(p.overall_score_average or 0):.2f}",
                "reviewCount": str(reviews),
            }
        return Response(data)

    def _category(self, slug):
        cat = _category_by_slug(slug)
        if not cat:
            return Response(None, status=404)
        everything = list(Category.objects.filter(is_deleted=False).only("id", "parent_id", "title", "slug", "is_online_active"))
        kids: dict = {}
        for c in everything:
            kids.setdefault(c.parent_id, []).append(c)
        below, stack = [], [cat.id]
        while stack:
            for c in kids.get(stack.pop(), []):
                below.append(c)
                stack.append(c.id)
        online_parents = {c.parent_id for c in below if c.is_online_active}
        leaves = sorted((c for c in below if c.is_online_active and c.id not in online_parents), key=lambda c: c.id)
        seo_title, description = _category_seo(cat, leaves)
        # "کیف" under "کیف" lists what its parent lists: the parent's address is the one to index.
        home = catalog.same_name_parent(cat) or cat
        return Response({
            "context": "https://schema.org/",
            "type": "ItemList",
            "name": catalog.display_name(cat.title),
            "seoTitle": seo_title,  # for the <title> only; the page drops it before writing the JSON-LD
            # The page's H1: what people search ("مانتو زنانه", "پوشاک زنانه"), not the
            # ERP's short name ("مانتو"). Also dropped before the JSON-LD.
            "h1": _womens(catalog.category_label(cat)),
            "description": description,
            "url": f"/products-category/{cat.slug}",
            "canonical": f"/products-category/{home.slug}",
            "numberOfItems": len(leaves),
            "itemListOrder": "https://schema.org/ItemListOrderAscending",
            "itemListElement": [
                {"type": "ListItem", "position": i, "name": catalog.display_name(c.title), "url": f"/products-category/{c.slug}"}
                for i, c in enumerate(leaves, start=1)
            ],
        })


class SearchEngineBreadcrumbsView(PublicView):
    def get(self, request, entity_type: str, slug: str):
        if entity_type == "product":
            p = _product_by_slug(slug)
            if not p:
                return Response(None, status=404)
            items = catalog.breadcrumb_items(p.category_id)
            url = f"/products-item/{p.slug}"
            items.append({"position": len(items) + 1, "name": catalog.display_name(p.title), "url": url, "item": url})
        elif entity_type == "category":
            c = _category_by_slug(slug)
            if not c:
                return Response(None, status=404)
            items = catalog.breadcrumb_items(c.id)
        elif entity_type == "blog":
            from . import blog

            a = blog.find_visible(slug)
            if not a:
                return Response(None, status=404)
            items = blog.breadcrumbs(a)
        else:
            return Response(None, status=404)
        return Response({
            "context": "https://schema.org/",
            "type": "BreadcrumbList",
            "itemListElement": [{"type": "ListItem", **i} for i in items],
        })


class SearchEngineSiteMapsView(PublicView):
    def get(self, request):
        timestamp = timezone.now()
        now = iso(timestamp)
        rows = catalog.listing_rows()
        listed = Product.objects.filter(id__in=[r.id for r in rows]).values_list(
            "slug", "last_modified", "created", "ai_profile__ai_updated_at",
        )
        tree = catalog.category_tree()

        from . import blog
        from apps.storefront.snappay_logger import log_snappay_access

        def item(loc, modified):
            return {"urlLocation": loc, "lastModified": iso(modified) or now, "changeFrequency": "daily", "priority": 0.8}

        def product_item(slug, *dates):
            modified = max((date for date in dates if date is not None and date <= timestamp), default=None)
            return {**item(slug, modified), "lastModified": iso(modified)}

        entity_type = request.query_params.get("entityType")
        data = {
            "blog": {"entityType": "blog", "lastCacheTime": now, "items": blog.sitemap_items(item)},
            "product": {"entityType": "product", "lastCacheTime": now,
                        "items": [product_item(slug, lm, cr, ai_at) for slug, lm, cr, ai_at in listed if slug]},
            "category": {"entityType": "category", "lastCacheTime": now,
                         "items": [item(c.slug, None) for c in tree.nodes.values()
                                   if c.parent_id and c.slug and not catalog.same_name_parent(c, tree)]},
        }
        if entity_type in data:
            data = {entity_type: data[entity_type]}

        count = len(listed) if not entity_type or entity_type == "product" else len(data.get(entity_type, {}).get("items", []))
        log_snappay_access(
            method_name="Method 1: Sitemap (/sitemap.xml)",
            request=request,
            status_code=200,
            items_count=count,
            user_agent=request.META.get("HTTP_X_CALLER_UA"),
            params={"entityType": entity_type or "all"},
        )

        return Response(data)
