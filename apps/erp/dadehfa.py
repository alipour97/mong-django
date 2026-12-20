"""
The Dadehfa connector. Copies the shop's catalog, prices, stock, coupons and gift cards out of
DadehfaOnlineShop (SELECT only, apps/legacy/db.py) on the sync's schedule, and writes paid invoices there
(apps/erp/dadehfa_write.py). The site itself never reads it. The .NET service's jobs carry those invoices
to the ERP and keep stock/catalog fresh, so the service must stay running while the site is on this connector.
Prices come from the online department's valid list or the product's AccountingInfo,
joined by Products.MapId. This avoids ViewPriceOnline's incomplete validity checks.

The rules below were worked out against the shop's own API, row by row:

- on sale: active, saleable and priced. Which of those the site shows is the site's setting (categories,
  only_has_media_products).
- stock: all warehouses together (SiteSetting.min_qty is kept back by the storefront)
- price after discount: rounded to 10,000 rials
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from apps.legacy.db import fetch_all
from apps.site_settings import value as site_value
from apps.smsir import normalize_mobile
from apps.storefront.catalog import norm
from apps.website import slugs
from apps.website.models import Invoice, ProductVariant, SiteSetting

from . import dadehfa_write, specs, store
from .connector import Connector, Log
from .models import ErpCoupon, ErpGiftCard

PRICE_STEP = 10_000

READERS = 4  # the reader engine's pool holds 2 + 2


def _list_is_valid(row: dict, at: datetime) -> bool:
    if not row["IsActive"] or row["IsDeleted"]:
        return False
    today, clock = at.date(), at.time().replace(tzinfo=None)
    start = date.fromisoformat(str(row["FromDate"])[:10]) if row.get("FromDate") else date.min
    end = date.fromisoformat(str(row["ToDate"])[:10]) if row.get("ToDate") else date.max
    if not start <= today <= end:
        return False
    start_time = time.fromisoformat(str(row["FromTime"])) if row.get("FromTime") else time.min
    end_time = time.fromisoformat(str(row["ToTime"])) if row.get("ToTime") else time.max
    in_hours = start_time <= clock <= end_time if start_time <= end_time else clock >= start_time or clock <= end_time
    days = {d.strip().lower() for d in (row.get("ActiveDays") or "").split(",") if d.strip()}
    weekday = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[at.weekday()]
    return in_hours and (not days or weekday in days)


def _current_price_list_id() -> int | None:
    source = SiteSetting.objects.filter(is_deleted=False).values_list("dadehfa_price_source", flat=True).first()
    if source == "main":
        return None
    db = settings.DADEHFA_SALES_DB
    rows = fetch_all(f"""
        SELECT p.PricingListInfo_ID, p.IsActive, p.IsDeleted, p.FromDate, p.ToDate,
               p.FromTime, p.ToTime, p.ActiveDays
        FROM [{db}].Accounting.DepartmentInfo d
        JOIN [{db}].Product.PricingListInfo p ON p.PricingListInfo_ID = d.PricingListInfo_ID
        WHERE d.DepartmentInfo_ID = 13
    """)
    if rows and _list_is_valid(rows[0], timezone.localtime()):
        return int(rows[0]["PricingListInfo_ID"])
    return None


def _on_sale(price_list_id: int | None = None) -> str:
    db = settings.DADEHFA_SALES_DB
    list_join = (
        f"""LEFT JOIN [{db}].Product.PricingProductListItems online_price
            ON online_price.ProductMain_ID = TRY_CONVERT(bigint, p.MapId)
            AND online_price.PricingListInfo_ID = {int(price_list_id)} AND online_price.IsDeleted = 0"""
        if price_list_id is not None else
        "OUTER APPLY (SELECT CAST(NULL AS decimal(18,3)) AS Price, CAST(NULL AS decimal(18,3)) AS Discount) online_price"
    )
    return f"""
    FROM Products p
    LEFT JOIN [{db}].Product.AccountingInfo main_price
        ON main_price.ProductMain_ID = TRY_CONVERT(bigint, p.MapId)
    {list_join}
    WHERE p.IsDeleted = 0 AND p.IsActive = 1 AND p.IsSaleable = 1
        AND COALESCE(online_price.Price, main_price.SalePrice, p.Price) > 0
"""


def after_discount(price: int, reduction: float) -> int:
    return int(round(price * (1 - reduction / 100) / PRICE_STEP)) * PRICE_STEP


def _rial(value) -> int:
    return round(value or 0)


def _moment(value):
    """SQL Server's empty dates are 0001-01-01 and 9999-12-31; naive values are Tehran time."""
    if value is None or value.year <= 1 or value.year >= 9999:
        return None
    return timezone.make_aware(value) if timezone.is_naive(value) else value


def _text(value) -> str:
    return str(value or "").strip()


def _brands() -> list[dict]:
    return [{"id": r["Id"], "title": _text(r["Title"])} for r in fetch_all("SELECT Id, Title FROM Brands WHERE IsDeleted = 0")]


def _categories() -> list[dict]:
    """What the shop calls them and how they nest. Whether one is on the site, its slug and its copy are the site's."""
    rows = fetch_all("SELECT Id, ParentId, Title, Slug, HasManualSlug, GroupLevel, Created FROM Categories1 WHERE IsDeleted = 0")
    ids = {r["Id"] for r in rows}
    return [{
        "id": r["Id"], "title": _text(r["Title"]), "parent_id": r["ParentId"] if r["ParentId"] in ids else None, "group_level": r["GroupLevel"],
        "new": {"slug": _text(r["Slug"]), "slug_key": slugs.slug_key(_text(r["Slug"])), "has_manual_slug": bool(r["HasManualSlug"]),
                "is_online_active": False, "created": _moment(r["Created"])},
    } for r in rows]


def _products(brand_ids: set[int], category_ids: set[int], price_list_id: int | None = None) -> list[dict]:
    rows = fetch_all(f"""
        SELECT p.Id, p.Title, p.Slug, p.HasManualSlug, p.CategoryId, p.BrandId, p.Barcode,
               COALESCE(online_price.Price, main_price.SalePrice, p.Price) AS Price,
               COALESCE(online_price.Discount, main_price.Reduction, p.Reduction) AS Reduction, p.VAT, p.Created,
               p.ShortDesc, p.ProductSeasonTitle, p.ProductStyleTitle
        {_on_sale(price_list_id)}""")
    products = []
    for p in rows:
        price, reduction = _rial(p["Price"]), float(p["Reduction"] or 0)
        slug = _text(p["Slug"])
        products.append({
            "id": p["Id"], "erp_id": p["Id"], "on_sale": True, "is_active": True, "is_saleable": True, "title": _text(p["Title"]),
            "barcode": _text(p["Barcode"])[:64], "category_id": p["CategoryId"] if p["CategoryId"] in category_ids else None,
            "brand_id": p["BrandId"] if p["BrandId"] in brand_ids else None, "price": price,
            "reduction": Decimal(str(reduction)).quantize(Decimal("0.001")), "sale_price": after_discount(price, reduction),
            "vat": Decimal(str(p["VAT"] or 0)).quantize(Decimal("0.001")),
            # The spec table (season, fit, length, style), from the old site's columns (erp/specs.py).
            "attributes": specs.dadehfa(_text(p["ShortDesc"]), _text(p["ProductSeasonTitle"]), _text(p["ProductStyleTitle"])),
            "new": {"slug": slug, "slug_key": slugs.slug_key(slug), "has_manual_slug": bool(p["HasManualSlug"]), "created": _moment(p["Created"])},
        })
    return products


def _variants(price_list_id: int | None = None) -> list[store.VariantRow]:
    values = {r["Id"]: r for r in fetch_all("SELECT Id, Name, Value, DisplayPriority FROM FeatureValues")}
    latest: dict[int, dict] = {}
    for row in fetch_all(f"""
            SELECT v.ProductId AS pid, v.Id AS vid, f.Id AS ref, v.Barcode AS barcode,
                   d.ParentFeatureValueId AS color, d.ChildFeatureValueId AS size
            FROM ProductVariants v
            JOIN VariantFeatureValues f ON f.ProductVariantId = v.Id AND f.IsDeleted = 0
            JOIN FeatureValueDependencies d ON d.Id = f.FeatureValueDependencyId AND d.IsDeleted = 0
            WHERE v.IsDeleted = 0 AND v.ProductId IN (SELECT p.Id {_on_sale(price_list_id)}) ORDER BY f.Id"""):
        latest[row["vid"]] = row  # a variant's newest link is the one invoices use
    rows = []
    for v in latest.values():
        color, size = values.get(v["color"]), values.get(v["size"])
        rows.append(store.VariantRow(
            id=v["vid"], product_id=v["pid"], erp_ref=v["ref"], barcode=_text(v["barcode"]),
            color_id=color["Id"] if color else None, color_name=(color["Name"] or "") if color else "",
            color_value=(color["Value"] or "") if color else "", color_priority=(color["DisplayPriority"] or 0) if color else 0,
            color_family=(color["Name"] or "") if color else "",
            size_id=size["Id"] if size else None, size_name=(size["Name"] or "") if size else "",
            size_value=(size["Value"] or "") if size else "", size_priority=(size["DisplayPriority"] or 0) if size else 0,
        ))
    return rows


def _stock_rows(price_list_id: int | None = None) -> list[store.StockRow]:
    return [store.StockRow(r["vid"], r["warehouse"], r["title"] or "", r["qty"]) for r in fetch_all(f"""
        SELECT w.ProductVariantId AS vid, w.WarehouseId AS warehouse, h.WarehouseTitle AS title, SUM(w.Qty) AS qty
        FROM VariantWarehouses w
        JOIN ProductVariants v ON v.Id = w.ProductVariantId
        LEFT JOIN Warehouses h ON h.Id = w.WarehouseId
        WHERE w.IsDeleted = 0 AND v.IsDeleted = 0 AND v.ProductId IN (SELECT p.Id {_on_sale(price_list_id)})
        GROUP BY w.ProductVariantId, w.WarehouseId, h.WarehouseTitle
        HAVING SUM(w.Qty) > 0""")]


def _coupons() -> list[ErpCoupon]:
    rows = fetch_all("""
        SELECT c.Id, c.CustomerId, c.Serial, c.Reduction, c.ExpiredDate, c.IsUsed, c.UsedDate, c.MinPrice, c.MaxPrice, c.IsActive,
               c.BankPortalEndTime, c.Created, u.FirstName, u.LastName
        FROM Coupons c LEFT JOIN Customers u ON u.Id = c.CustomerId
        WHERE c.IsDeleted = 0""")
    general = {r["Serial"] for r in rows if r["CustomerId"] is None}
    taken = {r["Serial"] for r in rows if r["CustomerId"] is not None and r["IsUsed"]}
    return [ErpCoupon(
        id=r["Id"], customer_erp_id=r["CustomerId"], serial=r["Serial"], reduction=r["Reduction"] or 0, min_price=_rial(r["MinPrice"]),
        max_price=None if r["MaxPrice"] is None else _rial(r["MaxPrice"]), expires=_moment(r["ExpiredDate"]), used_at=_moment(r["UsedDate"]), is_active=bool(r["IsActive"]),
        is_used=bool(r["IsUsed"] or (r["CustomerId"] is None and r["Serial"] in taken)), held_until=_moment(r["BankPortalEndTime"]),
        created=_moment(r["Created"]), first_name=_text(r["FirstName"]), last_name=_text(r["LastName"]),
        # A general coupon stands for its customers' copies in the panel, and counts as used once one of them is.
        listed=r["CustomerId"] is None or r["Serial"] not in general,
        search_text=norm(f"{r['Serial']} {r['FirstName'] or ''} {r['LastName'] or ''}"),
    ) for r in rows]


def _gift_cards() -> list[ErpGiftCard]:
    rows = fetch_all("""
        SELECT c.Id, c.GCNum, c.StartDate, c.ExpDate, c.GCBalance, c.IsActive, c.CustomerId, c.UseDepCode, c.MinFactorPrice, c.GiftGroupMapId,
               c.CustomerMapId, c.UseCompelete, c.BankPortalEndTime, c.Created,
               COALESCE(NULLIF(LTRIM(RTRIM(u.CellPhone)), ''), c.CustomerMobile) AS Mobile, u.FirstName, u.LastName,
               (SELECT COUNT(*) FROM Invoices i WHERE i.GiftCardId = c.Id AND i.InvoiceType = 3 AND i.IsDeleted = 0) AS InvoiceCount
        FROM GiftCards c LEFT JOIN Customers u ON u.Id = c.CustomerId
        WHERE c.IsDeleted = 0""")
    return [ErpGiftCard(
        id=r["Id"], number=_text(r["GCNum"]), customer_erp_id=r["CustomerId"], mobile=normalize_mobile(_text(r["Mobile"])), balance=_rial(r["GCBalance"]),
        min_price=_rial(r["MinFactorPrice"]), starts=_moment(r["StartDate"]), expires=_moment(r["ExpDate"]), is_active=bool(r["IsActive"]),
        use_whole=bool(r["UseCompelete"]), use_dep_code=bool(r["UseDepCode"]), held_until=_moment(r["BankPortalEndTime"]),
        created=_moment(r["Created"]), gift_group_map_id=_text(r["GiftGroupMapId"]), customer_map_id=_text(r["CustomerMapId"]),
        first_name=_text(r["FirstName"]), last_name=_text(r["LastName"]), invoice_count=r["InvoiceCount"] or 0,
        search_text=norm(f"{r['GCNum']} {r['CustomerId'] or ''} {r['FirstName'] or ''} {r['LastName'] or ''} {r['Mobile'] or ''}"),
    ) for r in rows]


def read() -> store.Read:
    """The queries do not wait on each other, so they run side by side: the read is as long as its longest one."""
    price_list_id = _current_price_list_id()
    out = store.Read(brands=_brands(), categories=_categories())
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        products = pool.submit(_products, {b["id"] for b in out.brands}, {c["id"] for c in out.categories}, price_list_id)
        variants, stock = pool.submit(_variants, price_list_id), pool.submit(_stock_rows, price_list_id)
        coupons, gift_cards = pool.submit(_coupons), pool.submit(_gift_cards)
        out.products = products.result()
        on_sale = {p["id"] for p in out.products}
        out.variants = [v for v in variants.result() if v.product_id in on_sale]
        ids = {v.id for v in out.variants}
        out.stock = [row for row in stock.result() if row.variant_id in ids]
        out.coupons, out.gift_cards = coupons.result(), gift_cards.result()
    return out


def sold_by_barcode() -> dict[str, float]:
    """
    Net units sold of each barcode in every branch over the last BEST_SELLER_DAYS in the sales software:
    its point-of-sale transactions (online sales become one too), returns counted negative.
    Status 2 is a finished sale.
    """
    db = settings.DADEHFA_SALES_DB
    since = datetime.combine(timezone.localdate() - timedelta(days=site_value("general", "BEST_SELLER_DAYS")), time.min)
    rows = fetch_all(f"""
        SELECT i.BarCode AS barcode, SUM(i.K_Amount) AS qty
        FROM [{db}].dbo.tblPosTransactionsItems i
        JOIN [{db}].dbo.tblPosTransactions t ON t.tblPosTransactions_ID = i.Transactions_ID
        WHERE i.IsDeleted = 0 AND t.IsDeleted = 0 AND t.Status = 2 AND t.[Date] >= :since
        GROUP BY i.BarCode""", {"since": since})
    return {_text(r["barcode"]): float(r["qty"] or 0) for r in rows if r["barcode"]}


class DadehfaConnector(Connector):
    name = "dadehfa"
    all_warehouses = True
    holds_stock = True

    def sync(self, *, force: bool = False, log: Log) -> dict:
        result = store.apply(read(), force=force)
        log(f"erp: {result}")
        return result

    def push(self, invoice) -> None:
        dadehfa_write.push(invoice)

    def sold(self) -> dict[int, float]:
        by_barcode = sold_by_barcode()
        sold: dict[int, float] = {}
        for pid, barcode in ProductVariant.objects.exclude(barcode="").values_list("product_id", "barcode"):
            if barcode in by_barcode:
                sold[pid] = sold.get(pid, 0.0) + by_barcode[barcode]
        return sold

    def follow(self, log: Log) -> None:
        sent = dict(Invoice.objects.filter(erp_invoice_id__isnull=False, erp_taken_at__isnull=True).values_list("erp_invoice_id", "pk"))
        if not sent:
            return
        ids = ",".join(str(int(i)) for i in sent)
        taken = [r["Id"] for r in fetch_all(f"SELECT Id FROM Invoices WHERE MapId IS NOT NULL AND Id IN ({ids})")]
        Invoice.objects.filter(pk__in=[sent[i] for i in taken]).update(erp_taken_at=timezone.now())
        log(f"{len(taken)} of {len(sent)} sent invoices are in the ERP")
