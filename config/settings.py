"""
Django settings for mong_samian project.
"""
from pathlib import Path
from urllib.parse import unquote, urlsplit
import os
import re
import sys
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env file
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() in ("true", "1", "yes")

# The one address of the site (backend, panel and storefront behind one domain).
# Moving to a new domain or VPS means changing SITE_URL in the root .env only;
# the frontend reads the same file (mong_front/next.config.ts).
SITE_URL = os.getenv("SITE_URL", "http://localhost:8800").rstrip("/")
SITE_HOST = urlsplit(SITE_URL).hostname or "localhost"

ALLOWED_HOSTS = [h.strip() for h in os.getenv("DJANGO_ALLOWED_HOSTS", "").split(",") if h.strip()]
for host in (SITE_HOST, "localhost", "127.0.0.1", "0.0.0.0", "testserver"):
    if host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(host)

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Third party apps
    "rest_framework",
    "rest_framework_simplejwt",
    "corsheaders",

    # Local apps
    "apps.erp",
    "apps.samian",
    "apps.storefront",
    "apps.legacy",
    "apps.website",
    "apps.adminapi",
    "apps.payhub",
]

MIDDLEWARE = [
    "config.timing.RequestTiming",
    "config.robots.ApiNoIndexMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# PostgreSQL when DATABASE_URL is set (Runflare); SQLite otherwise.
DATABASE_URL = os.getenv("DATABASE_URL", "")
if DATABASE_URL:
    _db = urlsplit(DATABASE_URL)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _db.path.lstrip("/"),
            "USER": unquote(_db.username or ""),
            "PASSWORD": unquote(_db.password or ""),
            "HOST": _db.hostname or "",
            "PORT": _db.port or 5432,
            # Under ASGI each request has its own connection, so CONN_MAX_AGE keeps nothing: a pool does.
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": {"pool": {"min_size": 2, "max_size": int(os.getenv("DB_POOL_SIZE", "8")), "timeout": 20}},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            # WAL lets the site read while a sync writes; timeout waits for locks instead of failing.
            "OPTIONS": {"timeout": 30, "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"},
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "fa-ir"
TIME_ZONE = "Asia/Tehran"
USE_I18N = True
USE_TZ = True

# Public site address, used to turn local media paths into absolute URLs when
# answering. The database keeps only relative paths (/media/..., /img/...).
# Where this service answers; differs from SITE_URL when the API has its own address.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/") or SITE_URL
# Where /media/, /img/ and /cdn/ are served from; set to a CDN address to move them there.
PUBLIC_MEDIA_BASE_URL = os.getenv("PUBLIC_MEDIA_BASE_URL", "").rstrip("/") or PUBLIC_BASE_URL
for _url in (PUBLIC_BASE_URL, PUBLIC_MEDIA_BASE_URL):
    if (_host := urlsplit(_url).hostname) and _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)
# Hosts whose URLs are ours: stored as relative paths. Old domains go in OLD_SITE_HOSTS
# so URLs saved under them are recognised (strip_hardcoded_domains, uploads, panel saves).
OWN_HOSTS = {
    h.strip().lower() for h in [SITE_HOST, urlsplit(PUBLIC_MEDIA_BASE_URL).hostname or "",
                                *os.getenv("OLD_SITE_HOSTS", "samian.mong.ir,us.mong.ir").split(","),
                                *os.getenv("SITE_ALIAS_HOSTS", "").split(",")]
    if h.strip()
}
# URL path of the pre-built images. nginx serves /img/ statically (deploy/nginx/);
# until that block is installed use /api/img, which nginx already passes to Django.
PUBLIC_IMG_PATH = os.getenv("PUBLIC_IMG_PATH", "/img").rstrip("/")
# Local mirror of the legacy cdn.mong.ir files
LEGACY_CDN_ROOT = os.getenv("LEGACY_CDN_ROOT", "/mnt/sda2/cdn.samian.mong.ir/public_html/wwwroot")

# Static files (CSS, JavaScript, Images)
# Matching Nginx config: location /static-backend/ -> /mnt/sda2/mong_samian/static/
STATIC_URL = "/static-backend/"
STATIC_ROOT = BASE_DIR / "static"
# The Django admin's files come straight from the packages, so no collectstatic after an upload.
WHITENOISE_USE_FINDERS = True

# Media files
# Matching Nginx config: location /media/ -> /mnt/sda2/mong_samian/media/
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", BASE_DIR / "media"))  # the persistent disk on Runflare

# Logs: one file a day next to the media, on the persistent disk (/app/public/logs on Runflare),
# kept 30 days. Also on the console, which Runflare's log tab shows.
LOGS_DIR = Path(os.getenv("LOGS_DIR") or MEDIA_ROOT.parent / "logs")
LOGS_DIR.mkdir(parents=True, exist_ok=True)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "line": {"format": "%(asctime)s %(levelname)s [%(process)d] %(name)s: %(message)s"},
    },
    "handlers": {
        "file": {"class": "config.logs.DailyFileHandler", "directory": str(LOGS_DIR), "formatter": "line"},
        "console": {"class": "logging.StreamHandler", "formatter": "line"},
    },
    "root": {"handlers": ["file", "console"], "level": LOG_LEVEL},
    "loggers": {
        # Requests that failed (4xx as WARNING, 5xx with the traceback as ERROR).
        "django": {"level": "INFO"},
        "django.server": {"level": "WARNING"},
        "django.utils.autoreload": {"level": "WARNING"},
        "django.db.backends": {"level": "WARNING"},
        "urllib3": {"level": "WARNING"},
        "PIL": {"level": "WARNING"},
    },
}
if sys.argv[1:2] == ["test"]:  # tests log their expected failures; keep them out of the files and the output
    LOGGING["handlers"] = {"null": {"class": "logging.NullHandler"}}
    LOGGING["root"]["handlers"] = ["null"]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
TEST_RUNNER = "config.test_runner.SiteTestRunner"

# CORS Configuration
CORS_ALLOW_ALL_ORIGINS = DEBUG
# Other addresses the storefront answers on, e.g. "mong.ir,www.mong.ir" while the domain moves to this site and
# "new.mong.ir" after it (a page still open there keeps working until it redirects). Comma-separated hosts.
SITE_ALIAS_HOSTS = [h.strip().lower() for h in os.getenv("SITE_ALIAS_HOSTS", "").split(",") if h.strip()]
CORS_ALLOWED_ORIGINS = list(dict.fromkeys([
    "http://localhost:3000",
    "http://localhost:3300",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3300",
    SITE_URL,
    f"https://{SITE_HOST}",
    f"http://{SITE_HOST}",
    *(f"https://{h}" for h in SITE_ALIAS_HOSTS),
]))
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys([SITE_URL, f"https://{SITE_HOST}", PUBLIC_BASE_URL,
                                           *(f"https://{h}" for h in SITE_ALIAS_HOSTS)]))
CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "companyid",
    "auth",  # the site sends "auth: true" on signed-in requests
]

# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.AllowAny",
    ),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
}

# Runflare's proxy ends TLS in front of the service.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Cache Configuration
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "mong-samian-cache",
        "TIMEOUT": 86400,
    }
}

# -----------------------------------------------------------------------------
# Samian ERP Integration Settings
# -----------------------------------------------------------------------------
# Development server MUST be 8087 (Port 8086 is strictly reserved for production)
SAMIAN_BASE_URL = (os.getenv("SAMIAN_BASE_URL") or os.getenv("SAMIAN_API_URL") or "http://78.109.198.8:8087").rstrip("/")
SAMIAN_API_URL = os.getenv("SAMIAN_API_URL", SAMIAN_BASE_URL).rstrip("/")
SAMIAN_USERNAME = os.getenv("SAMIAN_USERNAME", "")
SAMIAN_PASSWORD = os.getenv("SAMIAN_PASSWORD", "")
SAMIAN_TIMEOUT = int(os.getenv("SAMIAN_TIMEOUT", "60"))
SAMIAN_STORE_RAW_DATA = os.getenv("SAMIAN_STORE_RAW_DATA", "False").lower() in ("true", "1")

# -----------------------------------------------------------------------------
# Legacy website database (DadehfaOnlineShop) - READ ONLY, used for data import
# -----------------------------------------------------------------------------
DADEHFA_DB = {
    "HOST": os.getenv("DADEHFA_DB_HOST", ""),
    "PORT": os.getenv("DADEHFA_DB_PORT", "1433"),
    "NAME": os.getenv("DADEHFA_DB_NAME", "DadehfaOnlineShop"),
    "USER": os.getenv("DADEHFA_DB_USER", ""),
    "PASSWORD": os.getenv("DADEHFA_DB_PASSWORD", ""),
}
# The sales software's own database beside it, read for every branch's sales (same login, SELECT on two tables).
DADEHFA_SALES_DB = re.sub(r"\W", "", os.getenv("DADEHFA_SALES_DB", "PTCERPNew"))

# Only these Samian brands belong to the Mong website (مانگ, توليد). Syncs skip everything else.
SAMIAN_BRAND_IDS = [int(x) for x in os.getenv("SAMIAN_BRAND_IDS", "140430,14041").split(",") if x.strip()]

# Storefront rules carried over from the legacy site:
# - listing shows only these website brands (website.Brand ids for مانگ, توليد)
# - stock is the sum of the online-sale warehouses: مرواريد(3) گلسار(2) انبار توليد(17) ستارخان شيراز(26) زيگورات(28) پارك سنتر اهواز(29)
STOREFRONT_BRAND_IDS = [int(x) for x in os.getenv("STOREFRONT_BRAND_IDS", "15,1").split(",") if x.strip()]
# «پرفروش‌ترین»: Mong units sold in this many days, in every branch (Lebaza's included).
BEST_SELLER_DAYS = int(os.getenv("BEST_SELLER_DAYS", "90"))
STOREFRONT_STOCK_WAREHOUSE_IDS = [
    int(x) for x in os.getenv("STOREFRONT_STOCK_WAREHOUSE_IDS", "2,3,17,26,28,29").split(",") if x.strip()
]

# Dadehfa warehouse ids differ from Samian's. Only Mong physical branches:
# Golsar, Morvarid, Sattarkhan Shiraz, Ziggurat, Park Center Ahvaz.
# Excludes Pasdaran (10), Negar (17), Lebaza (50), department stores and Simorgh.
DADEHFA_STOREFRONT_WAREHOUSE_IDS = [
    int(x) for x in os.getenv("DADEHFA_STOREFRONT_WAREHOUSE_IDS", "2,3,16,27,28").split(",") if x.strip()
]

# The sales software this site sells through, and what is needed to reach it (apps/erp)
ERP_CONNECTOR = os.getenv("ERP_CONNECTOR", "dadehfa")
ERP_CONNECTORS = {"samian": "apps.erp.samian.SamianConnector", "dadehfa": "apps.erp.dadehfa.DadehfaConnector"}
# Off until the writing code is reviewed and a real test order is agreed: paid orders wait in the site.
ERP_WRITES_ENABLED = os.getenv("ERP_WRITES_ENABLED", "false").lower() in ("1", "true", "yes")
DADEHFA_CARD_TRANSFER_BANK_ID = int(os.getenv("DADEHFA_CARD_TRANSFER_BANK_ID") or 0)
# How long a gift card or coupon stays out of reach while its order is in a payment page; 0 for no hold.
VOUCHER_HOLD_MINUTES = int(os.getenv("VOUCHER_HOLD_MINUTES", "11"))
# Measures every API request (config/timing.py). For a debugging session, not for leaving on.
REQUEST_TIMING = os.getenv("REQUEST_TIMING", "false").lower() in ("1", "true", "yes")
REQUEST_TIMING_FILE = os.getenv("REQUEST_TIMING_FILE") or str(MEDIA_ROOT.parent / "timing.log")
LEBAZAI_API_URL = os.getenv("LEBAZAI_API_URL", "https://office.lebazacenter.com/api").rstrip("/")
LEBAZAI_API_KEY = os.getenv("LEBAZAI_API_KEY", "")
LEBAZAI_IMAGE_BRAND = os.getenv("LEBAZAI_IMAGE_BRAND", "mong")
# A login of its own for the invoice write, limited to the tables it needs. Never the reading one.
# Falls back to DADEHFA_DB_USER / DADEHFA_DB_PASSWORD if DADEHFA_WRITE_DB_* are not set.
DADEHFA_WRITE_DB_USER = os.getenv("DADEHFA_WRITE_DB_USER") or os.getenv("DADEHFA_DB_USER", "")
DADEHFA_WRITE_DB_PASSWORD = os.getenv("DADEHFA_WRITE_DB_PASSWORD") or os.getenv("DADEHFA_DB_PASSWORD", "")
# Off unless set: a sysadmin login (sa) may write only where someone chose it, as on a local machine.
DADEHFA_ALLOW_SYSADMIN = os.getenv("DADEHFA_ALLOW_SYSADMIN", "false").lower() in ("1", "true", "yes")

# Admin panel API (apps/adminapi)
ADMIN_TOKEN_MINUTES = int(os.getenv("ADMIN_TOKEN_MINUTES", "600"))

# sms.ir (apps/smsir.py): sign-in codes through the approved verify template
SMSIR_API_KEY = os.getenv("SMS_KEY", "")
SMSIR_OTP_TEMPLATE_ID = int(os.getenv("SMSIR_OTP_TEMPLATE_ID", "214177"))
SMSIR_OTP_PARAM = os.getenv("SMSIR_OTP_PARAM", "TOKEN")
SMSIR_INVOICE_TEMPLATE_ID = int(os.getenv("SMSIR_INVOICE_TEMPLATE_ID", "725839"))
SMSIR_INVOICE_PARAM = os.getenv("SMSIR_INVOICE_PARAM", "INVOICE")
SMSIR_CARD_TRANSFER_PARAM = os.getenv("SMSIR_CARD_TRANSFER_PARAM", "ORDER")
SMSIR_CARD_TRANSFER_RECEIVED_TEMPLATE_ID = int(os.getenv("SMSIR_CARD_TRANSFER_RECEIVED_TEMPLATE_ID", "159473") or 0)
SMSIR_CARD_TRANSFER_APPROVED_TEMPLATE_ID = int(os.getenv("SMSIR_CARD_TRANSFER_APPROVED_TEMPLATE_ID", "594290") or 0)

SMSIR_ORDER_SHIPPED_TEMPLATE_ID = int(os.getenv("SMSIR_ORDER_SHIPPED_TEMPLATE_ID", "0") or 0)
SMSIR_ORDER_SHIPPED_INVOICE_PARAM = os.getenv("SMSIR_ORDER_SHIPPED_INVOICE_PARAM", "INVOICE")
SMSIR_ORDER_SHIPPED_URL_PARAM = os.getenv("SMSIR_ORDER_SHIPPED_URL_PARAM", "")

SMSIR_MANUAL_INVOICE_TEMPLATE_ID = int(os.getenv("SMSIR_MANUAL_INVOICE_TEMPLATE_ID", "189339") or 0)
SMSIR_MANUAL_INVOICE_PARAM = os.getenv("SMSIR_MANUAL_INVOICE_PARAM", "LINK")

# Online payment. SITE_URL is the storefront the customer returns to after paying.
# (SITE_URL, defined at the top, is also the storefront the customer returns to after paying.)
ZARINPAL_MERCHANT_ID = os.getenv("ZARINPAL_KEY", "")
# Behpardakht IPG 1.38: the official development host is selected by default.
MELLAT_SANDBOX = os.getenv("MELLAT_SANDBOX", "true").strip().lower() not in ("0", "false", "no", "off")
MELLAT_TERMINAL_ID = os.getenv("MELLAT_TERMINAL_ID", "").strip()
MELLAT_USERNAME = os.getenv("MELLAT_USERNAME", "")
MELLAT_PASSWORD = os.getenv("MELLAT_PASSWORD", "")
ZARINPAL_SANDBOX = os.getenv("ZARINPAL_SANDBOX", "false").lower() in ("1", "true", "yes")
# A branded StartPay address. Empty (the default): Zarinpal's own payment.zarinpal.com/pg/StartPay.
# Not checkout.mong.ir: that is a Zarinpal personal-link domain and answers 404 for /pg/StartPay/<authority>.
ZARINPAL_STARTPAY_BASE_URL = os.getenv("ZARINPAL_STARTPAY_BASE_URL", "").rstrip("/")
# SnappPay is offered only once its address is set: SNAPPAY_BASE_URL in production, SNAPPAY_STAGE_URL until then.
SNAPPAY_BASE_URL = (os.getenv("SNAPPAY_BASE_URL") or os.getenv("SNAPPAY_STAGE_URL", "")).rstrip("/")
SNAPPAY_IS_STAGE = not os.getenv("SNAPPAY_BASE_URL")
SNAPPAY_CLIENT_ID = os.getenv("SNAPPAY_CLIENT_ID", "")
SNAPPAY_CLIENT_SECRET = os.getenv("SNAPPAY_CLIENT_SECRET", "")
SNAPPAY_USERNAME = os.getenv("SNAPPAY_USERNAME", "")
SNAPPAY_PASSWORD = os.getenv("SNAPPAY_PASSWORD", "")
SNAPPAY_COMMISSION_TYPE = int(os.getenv("SNAPPAY_COMMISSION_TYPE", "100"))  # the document's default, one category
SNAPPAY_TRANSACTION_ID_START = int(os.getenv("SNAPPAY_TRANSACTION_ID_START", "50000000"))  # 5-10 digits, unique
# The product search feed (/wp-json/v1/product/feed) is open unless SNAPPAY_FEED_REQUIRE_KEY=true. Then the
# x-api-key header must equal SNAPPAY_FEED_API_KEY; with no key set it is checked with SearchWise's server for
# SNAPPAY_MERCHANT_DOMAIN (default: SITE_URL's host).
SNAPPAY_FEED_REQUIRE_KEY = os.getenv("SNAPPAY_FEED_REQUIRE_KEY", "false").strip().lower() in ("1", "true", "yes", "on")
SNAPPAY_FEED_API_KEY = os.getenv("SNAPPAY_FEED_API_KEY", "")
SNAPPAY_MERCHANT_DOMAIN = os.getenv("SNAPPAY_MERCHANT_DOMAIN", "")
SNAPPAY_RESTRICT_IP = os.getenv("SNAPPAY_RESTRICT_IP", "false").strip().lower() in ("1", "true", "yes", "on")
SNAPPAY_CRAWLER_TOKEN = os.getenv("SNAPPAY_CRAWLER_TOKEN", "")
SNAPPAY_ALLOWED_IPS = [ip.strip() for ip in os.getenv("SNAPPAY_ALLOWED_IPS", "").split(",") if ip.strip()]

# The payment hub (apps.payhub): one service for both sites. PAYHUB_PUBLIC_URL is the address both gateways
# send the customer back to, so its domain must be the one registered with SnappPay and Zarinpal.
PAYHUB_PUBLIC_URL = os.getenv("PAYHUB_PUBLIC_URL", SITE_URL).rstrip("/")
if (_hub_host := urlsplit(PAYHUB_PUBLIC_URL).hostname) and _hub_host not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_hub_host)
# SnappPay's returnURL alone may sit on another domain: the one registered with SnappPay (https://pay.mong.ir),
# pointed at this service like payhub.mong.ir (or at the frontend, which passes /api/SnappPay/CallBack/... on to
# this hub: front/src/app/api/SnappPay/CallBack). Zarinpal stays on PAYHUB_PUBLIC_URL.
PAYHUB_SNAPP_RETURN_URL = os.getenv("PAYHUB_SNAPP_RETURN_URL", "https://pay.mong.ir").rstrip("/")
if (_snapp_host := urlsplit(PAYHUB_SNAPP_RETURN_URL).hostname) and _snapp_host not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_snapp_host)
PAYHUB_ALLOWED_API_IPS = [h.strip() for h in os.getenv("PAYHUB_ALLOWED_API_IPS", "").split(",") if h.strip()]
PAYHUB_ACCEPT_KEY = os.getenv("PAYHUB_ACCEPT_KEY", "")  # SnappPayForward.Key on Mong.Pay
PAYHUB_ALLOWED_CALLBACK_HOSTS = [h.strip().lower() for h in os.getenv("PAYHUB_ALLOWED_CALLBACK_HOSTS", "api.mong.ir,api.mongnew.ir").split(",") if h.strip()]
PAYHUB_OLD_HUB_URL = os.getenv("PAYHUB_OLD_HUB_URL", "https://zarinpal.mong.ir").rstrip("/")  # fallback relay hub: Mong.Pay on Plesk
