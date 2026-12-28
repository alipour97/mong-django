"""
The scheduled syncs as one list, so the admin panel can show when each last ran and run one by hand.

Every run, from cron or from the panel, is a SyncRun row: when, how long, whether it worked and what it
changed (Persian lines the panel shows in a toast). The cron commands call run(); the panel calls start(),
which runs the job in a thread and returns at once, because a full read of the software takes longer than
a request may.

    erp       products, categories, prices, stock, coupons and gift cards from the sales software
    lebazai   approved photos and the AI copy of the products from LEBAZAI
    sales     every branch's sales for the best-seller sort, and the old site's new orders
    outbox    paid invoices to the sales software, and the payment hub's unclear payments when one is due

A job's state for the panel: "ok" when its last run worked and was on time, "late" when it has not run on
schedule (yellow), "error" when its last run failed (red). A run by hand counts like a scheduled one.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

from .models import SyncRun

logger = logging.getLogger(__name__)

KEEP = timedelta(days=7)  # outbox alone runs 1440 times a day
STUCK = timedelta(minutes=30)  # a run not finished after this has died with its process
MAX_LOG_CHARS = 60_000
MAX_TRACEBACK_CHARS = 30_000
LOG_FLUSH_INTERVAL = 1.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@dataclass(frozen=True)
class Job:
    key: str
    title: str
    direction: str  # "in": into the site, "out": from the site
    period: str  # how often cron runs it, for the panel
    every: timedelta  # a last automatic run older than twice this is late
    work: Callable[[Callable[[str], None]], list[str]]  # returns what changed, in Persian
    connector: str = ""  # "" for all connectors, or "dadehfa" / "samian"


class _RunLog:
    """Captures stdout/stderr/logger lines for a SyncRun and flushes them to DB while running."""

    def __init__(self, run_id: int, job_key: str, forward: Callable[[str], None] | None = None):
        self.run_id = run_id
        self.job_key = job_key
        self.forward = forward
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._size = 0
        self._last_flush = 0.0
        self._dirty = False

    def __call__(self, text: str) -> None:
        self.write(text if text.endswith("\n") else f"{text}\n")

    def write(self, text: str) -> int:
        if not text:
            return 0
        clean = _ANSI_RE.sub("", str(text))
        if not clean:
            return 0
        now = time.monotonic()
        should_flush = False
        with self._lock:
            self._chunks.append(clean)
            self._size += len(clean)
            if self._size > MAX_LOG_CHARS:
                joined = "".join(self._chunks)[-MAX_LOG_CHARS:]
                self._chunks = [joined]
                self._size = len(joined)
            self._dirty = True
            if now - self._last_flush >= LOG_FLUSH_INTERVAL:
                self._last_flush = now
                should_flush = True
        if self.forward:
            self.forward(clean.rstrip("\n"))
        if should_flush:
            self.flush()
        return len(text)

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            snapshot = "".join(self._chunks)
            self._dirty = False
            self._last_flush = time.monotonic()
        try:
            SyncRun.objects.filter(pk=self.run_id).update(log=snapshot)
        except Exception:
            pass  # never fail the sync job if a progress flush hits a transient DB issue

    def isatty(self) -> bool:
        return False

    def text(self) -> str:
        with self._lock:
            return "".join(self._chunks)


class _ThreadLogHandler(logging.Handler):
    """Forwards logging records emitted by the sync thread into its _RunLog."""

    def __init__(self, thread_id: int, collector: _RunLog):
        super().__init__(level=logging.INFO)
        self.thread_id = thread_id
        self.collector = collector
        self.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id:
            return
        try:
            self.collector.write(self.format(record) + "\n")
        except Exception:
            pass


def _stream(log):
    """Returns a file-like stream for call_command stdout/stderr."""
    if hasattr(log, "write"):
        return log

    class _Adapter:
        def write(self, text: str) -> int:
            if text and text.strip():
                log(text.rstrip("\n"))
            return len(text)

        def flush(self) -> None:
            pass

        def isatty(self) -> bool:
            return False

    return _Adapter()


def _erp(log) -> list[str]:
    from apps.storefront import catalog

    from .connector import get_connector

    connector = get_connector()
    if connector.name == "samian":  # its tables come first from the API; the connector builds the site from them
        from django.core.management import call_command

        stream = _stream(log)
        call_command("sync_samian_erp", skip_site_sync=True, stdout=stream, stderr=stream)
    r = connector.sync(log=log)
    catalog.clear_caches()
    return [
        f"قیمت {r.get('repriced', 0)} کالا تغییر کرد",
        f"موجودی {r.get('restocked', 0)} تنوع تغییر کرد",
        f"{r.get('came_on_sale', 0)} کالا به فروش آمد، {r.get('went_off_sale', 0)} کالا از فروش خارج شد",
        f"خوانده شد: {r.get('products', 0)} کالا، {r.get('variants', 0)} تنوع، "
        f"{r.get('coupons', 0)} کوپن، {r.get('gift_cards', 0)} کارت هدیه",
    ]


def _samian_catalog(log) -> list[str]:
    from django.core.management import call_command

    from apps.storefront import catalog

    stream = _stream(log)
    call_command("sync_samian_catalog", stdout=stream, stderr=stream)
    catalog.clear_caches()
    return ["کاتالوگ، دسته‌ها و محصولات سامیان همگام‌سازی شد"]


def _samian_customers(log) -> list[str]:
    from django.core.management import call_command

    stream = _stream(log)
    call_command("sync_samian_customers", stdout=stream, stderr=stream)
    return ["مشتریان و اطلاعات باشگاه از سامیان همگام‌سازی شد"]


def _lebazai(log) -> list[str]:
    from apps.storefront import catalog

    from . import lebazai

    images = lebazai.sync_images(log)
    profiles = lebazai.sync_profiles(log)
    catalog.clear_caches()
    lines = [f"{images['added']} عکس تازه، {images['moved']} جابه‌جا، {images['removed']} حذف",
             f"{images['built']} عکس دانلود و ساخته شد"]
    if images["failed"]:
        lines.append(f"{images['failed']} عکس دانلود نشد")
    lines.append(f"اطلاعات {profiles['saved']} کالا به‌روز شد، {profiles['missing']} کالا در LEBAZAI اطلاعات ندارد")
    return lines


def _site_sold() -> dict[int, float]:
    """Site product id -> units sold in the online shop's paid orders over the last BEST_SELLER_DAYS."""
    from datetime import datetime, time

    from django.db.models import Sum

    from apps.site_settings import value as site_value
    from apps.website.models import Invoice, InvoiceLine

    since_date = timezone.localdate() - timedelta(days=site_value("general", "BEST_SELLER_DAYS"))
    since = timezone.make_aware(datetime.combine(since_date, time.min))
    return {
        pid: float(qty or 0)
        for pid, qty in (
            InvoiceLine.objects.filter(
                invoice__state=Invoice.State.SUCCESSFUL,
                invoice__is_deleted=False,
                invoice__is_test=False,
                invoice__created__gte=since,
                product_id__isnull=False,
            )
            .values("product_id")
            .annotate(qty=Sum("qty"))
            .values_list("product_id", "qty")
        )
    }


def _sales(log) -> list[str]:
    from io import StringIO

    from apps.site_settings import value as site_value
    from apps.storefront import catalog
    from apps.website.models import Product

    from .connector import get_connector

    connector = get_connector()
    lines = []
    if connector.name == "samian":
        from django.core.management import call_command

        stream = _stream(log)
        call_command("sync_samian_sales", stdout=stream, stderr=stream)
        lines.append("فروش شعب از سامیان دریافت شد")
    source = site_value("general", "BEST_SELLER_SOURCE")
    sold = _site_sold() if source == "site" else connector.sold()
    if sold is not None:
        changed = [Product(id=pid, sold=sold.get(pid, 0.0))
                   for pid, held in Product.objects.values_list("id", "sold") if held != sold.get(pid, 0.0)]
        Product.objects.bulk_update(changed, ["sold"], batch_size=2000)
        catalog.clear_caches()
        lines.append(f"فروش {len(changed)} کالا به‌روز شد ({sum(1 for n in sold.values() if n > 0)} کالا فروش دارند)")
        log(f"sales ({source}): {len(changed)} products changed")
    if connector.name == "dadehfa":  # the old site still sells; its new orders join the panel's numbers
        from .management.commands.import_dadehfa_orders import Command as ImportOrders

        importer = ImportOrders(stdout=StringIO())
        importer.handle(new=True)
        lines.append(f"{importer.new_invoices} سفارش تازه از سایت قدیم")
    return lines


def _outbox(log) -> list[str]:
    from apps.payhub import service as payhub

    from . import outbox

    looked = payhub.reconcile_if_due()
    r = outbox.run(log)
    lines = [f"{r['sent']} فاکتور به نرم‌افزار فروش رفت"]
    if r["failed"]:
        lines.append(f"{r['failed']} فاکتور نرفت (علت در صفحهٔ فاکتور)")
    if r["taken"]:
        lines.append(f"{r['taken']} فاکتور را نرم‌افزار فروش برداشت")
    if looked:
        lines.append(f"{looked} پرداخت نامعلوم بررسی شد")
    return lines


def _customers(log) -> list[str]:
    from . import customer_sync

    return customer_sync.run(log)


JOBS = {job.key: job for job in (
    Job("samian_catalog", "کاتالوگ و محصولات از سامیان", "in", "هر شب", timedelta(days=1), _samian_catalog, connector="samian"),
    Job("erp", "کالا، قیمت، موجودی، کوپن و کارت هدیه", "in", "هر ۵ دقیقه", timedelta(minutes=5), _erp),
    Job("lebazai", "عکس و اطلاعات محصولات از LEBAZAI", "in", "هر شب", timedelta(days=1), _lebazai),
    Job("sales", "داده‌های فروش", "in", "هر ساعت", timedelta(hours=1), _sales),
    Job("samian_customers", "مشتریان و باشگاه از سامیان", "in", "هر شب", timedelta(days=1), _samian_customers, connector="samian"),
    Job("outbox", "ارسال فاکتورهای پرداخت‌شده", "out", "هر دقیقه", timedelta(minutes=1), _outbox),
    Job("customers", "ارسال حساب مشتریان به داده‌فا", "out", "هر دقیقه", timedelta(minutes=1), _customers, connector="dadehfa"),
)}


def _work(run: SyncRun, log=None) -> SyncRun:
    job = JOBS[run.job]
    collector = _RunLog(run.pk, run.job, forward=log)
    handler = _ThreadLogHandler(threading.get_ident(), collector)
    captured_loggers = [logging.getLogger(name) for name in ("apps.samian", "apps.erp", "apps.website")]
    for lg in captured_loggers:
        lg.addHandler(handler)

    began = time.monotonic()
    try:
        run.changes = job.work(collector)
        run.ok = True
    except Exception as exc:
        logger.exception("sync %s failed", run.job)
        tb = traceback.format_exc()
        run.ok = False
        run.error = str(exc)[:4000]
        run.traceback = tb[:MAX_TRACEBACK_CHARS]
    finally:
        for lg in captured_loggers:
            lg.removeHandler(handler)
    run.log = collector.text()
    run.finished_at = timezone.now()
    logger.info("sync %s (%s) %s in %.1fs: %s", run.job, run.trigger, "ok" if run.ok else "failed",
                time.monotonic() - began, "; ".join(run.changes) or run.error)
    run.save()
    SyncRun.objects.filter(job=run.job, started_at__lt=timezone.now() - KEEP).delete()
    return run


def run(key: str, *, trigger: str = SyncRun.Trigger.AUTO, log=None, by: str = "") -> SyncRun:
    """Runs a job here and now (cron). Never raises: a failure is in the row it returns."""
    return _work(SyncRun.objects.create(job=key, trigger=trigger, by=by), log)


def is_running(run: SyncRun | None) -> bool:
    return run is not None and run.ok is None and run.started_at >= timezone.now() - STUCK


def running(key: str) -> SyncRun | None:
    return (SyncRun.objects.filter(job=key, ok__isnull=True, started_at__gte=timezone.now() - STUCK)
            .order_by("-id").first())


def cancel(*, key: str | None = None, run_id: int | None = None, by: str = "") -> SyncRun | None:
    """Marks a stuck/running SyncRun as stopped so the job can be started again."""
    qs = SyncRun.objects.filter(ok__isnull=True)
    if run_id is not None:
        qs = qs.filter(pk=run_id)
    elif key:
        qs = qs.filter(job=key)
    else:
        return None
    target = qs.order_by("-id").first()
    msg = f"توسط مدیر ({by}) متوقف و آزاد شد (یا سرور حین اجرا ریستارت شده بود)." if by else "متوقف و آزاد شد."
    qs.update(ok=False, finished_at=timezone.now(), error=msg)
    if target is None:
        return None
    target.refresh_from_db()
    return target


def start(key: str, *, by: str = "", background: bool = True) -> SyncRun:
    """Starts a job by hand; one already on its way is returned instead of a second one."""
    current = running(key)
    if current:
        return current
    row = SyncRun.objects.create(job=key, trigger=SyncRun.Trigger.MANUAL, by=by)
    if not background:
        return _work(row)

    def go():
        close_old_connections()
        try:
            _work(row)
        finally:
            close_old_connections()

    threading.Thread(target=go, daemon=True).start()
    return row


def seconds(run: SyncRun) -> float | None:
    return round((run.finished_at - run.started_at).total_seconds(), 1) if run.finished_at else None


def last(key: str, trigger: str | None = None) -> SyncRun | None:
    rows = SyncRun.objects.filter(job=key)
    if trigger:
        rows = rows.filter(trigger=trigger)
    return rows.order_by("-id").first()


def last_finished(key: str) -> SyncRun | None:
    return SyncRun.objects.filter(job=key, ok__isnull=False).order_by("-id").first()


def state(job: Job, finished: SyncRun | None) -> str:
    if finished is not None and not finished.ok:
        return "error"
    if finished is None or finished.started_at < timezone.now() - 2 * job.every - timedelta(minutes=5):
        return "late"
    return "ok"


def worst(states) -> str:
    states = set(states)
    return "error" if "error" in states else "late" if "late" in states else "ok"
