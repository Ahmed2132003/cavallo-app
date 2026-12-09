"""
Django settings for config project (Social Commerce Discovery Platform).

Part P-010 scope: base.py holds every setting that does NOT vary between
dev/staging/prod. Each environment module (dev.py, staging.py, prod.py)
does `from .base import *` and overrides only what differs for that
environment (DEBUG, ALLOWED_HOSTS, CORS, and prod's security headers).

Architecture rule: no app-specific business settings here — this file is
pure Django/DRF/Channels/Celery framework wiring. Project apps are added
to INSTALLED_APPS starting with the part that creates them (the first is
`core`, added in Part P-011).

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/
"""

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import environ

# config/settings/base.py -> config/settings/ -> config/ -> repo root.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DEBUG=(bool, False),
)
# Read .env for local (non-Docker) runs. Inside Docker Compose, real env
# vars are injected by the "env_file: .env" directive instead, and this
# call is a harmless no-op if the file isn't present.
environ.Env.read_env(BASE_DIR / ".env")


# ---------------------------------------------------------------------------
# Core / security
# ---------------------------------------------------------------------------
SECRET_KEY = env("SECRET_KEY")

# DEBUG and ALLOWED_HOSTS are environment-specific — set in dev.py /
# staging.py / prod.py, not here.


# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    # Part P-067: must be the very first app, and before
    # django.contrib.staticfiles specifically — this is what makes
    # daphne's own `runserver` management command replace Django's
    # built-in one, so `manage.py runserver` (used unchanged by
    # docker-compose.yml's web service) serves BOTH HTTP and WebSocket
    # upgrade requests via config.asgi.application, instead of only
    # HTTP. A plain Gunicorn/WSGI runserver setup cannot do this at
    # all — see daphne's own runserver command
    # (daphne/management/commands/runserver.py) for how the override
    # works. Keeps Django's autoreload behavior in dev, unlike running
    # `daphne` as a separate standalone process would.
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party
    "rest_framework",
    "rest_framework_simplejwt",
    # Part P-018: required for BLACKLIST_AFTER_ROTATION=True below, and
    # for LogoutView's explicit RefreshToken(...).blacklist() call.
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "channels",
    # Local apps
    "core",
    "accounts",
    "businesses",
    "categories",  # Part P-025: self-referencing category tree.
    "products",  # Part P-031: Product + ProductVariant (non-transactional).
    "moderation",  # Part P-036: ModerationQueue + Moderatable mixin.
    "content",
    "stories",  # Part P-046: Story (Moderatable, 24h expiry, fast_path).
    "social",
    "reports",
    "feed",  # Part P-059: model-less Home Feed query/aggregation layer.
    "search",  # Part P-063: Postgres full-text search infra (ADR-003).
    "ratings",  # Part P-109: Rating model + average_rating/ratings_count.
    "chat",
    "notifications",  # Part P-072 (early stub): send_push_notification() seam.
    "devices",  # Part P-081: FCM device-token registration.
    "analytics",  # Part P-084: daily BusinessDailyStats rollup.
    "monetization",  # Part P-086: Plan + FeaturedSubscription (Featured state).
    "payments",  # Part P-089: payment-side Subscription/Transaction/Invoice.
    "orders",  # Part BI-01: Merchant-Recorded Orders (no cart/checkout/payment).
]

# ---------------------------------------------------------------------------
# Custom user model — Part P-016. MUST be set before the first `migrate`
# ever runs against a database: swapping AUTH_USER_MODEL after real
# migrations/data exist is extremely painful, which is why accounts is
# the very first Phase 3 part, before anything else references User.
# See accounts/models.py's module docstring for the full field-to-role
# mapping (account_type, is_staff, is_superuser, is_moderator,
# is_business_verified) that Part P-019's permission system builds on.
# ---------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Part P-015: assigns/propagates request_id. Placed this early so
    # it's available for as much of the request/response cycle (and as
    # many other middlewares' own log lines) as possible.
    "core.middleware.RequestIdMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Part P-112: activates ar/en per request from Accept-Language so
    # gettext (Django/DRF's own messages and our catalogs) follows the
    # client. Must sit after SessionMiddleware and before CommonMiddleware.
    "django.middleware.locale.LocaleMiddleware",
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
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"


# ---------------------------------------------------------------------------
# Database — parsed from DATABASE_URL (see .env.example)
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases
# ---------------------------------------------------------------------------
DATABASES = {
    "default": env.db("DATABASE_URL"),
}


# ---------------------------------------------------------------------------
# Cache / Channels layer — both point at the same Redis instance in dev
# ---------------------------------------------------------------------------
REDIS_URL = env("REDIS_URL")


def _redis_url_with_db(base_url, db_index):
    """
    Return a copy of a Redis URL with its logical DB index replaced.

    Rebuilds the URL's path as "/{db_index}" via urllib.parse rather than
    string-splicing, so this is robust regardless of whether base_url
    already ends in "/N" or has no path/auth/query component at all.
    """
    parts = urlsplit(base_url)
    new_path = f"/{db_index}"
    return urlunsplit(
        (parts.scheme, parts.netloc, new_path, parts.query, parts.fragment)
    )


# ---------------------------------------------------------------------------
# Cache — Part P-014. django-redis, pointed at a Redis DB index distinct
# from Celery's broker/result backend (CELERY_BROKER_URL below), so cache
# keys and Celery's broker/task metadata never collide in the same Redis
# keyspace.
#
# Redis logical DB index convention for this project (also documented in
# .env.example and CONFIG.md):
#   DB 0  — Celery broker/result backend. Still points at plain REDIS_URL,
#           unchanged.
#   DB 1  — Django cache framework (Part P-014). Index is read from
#           REDIS_CACHE_DB rather than hardcoded.
#   DB 2  — Channels layer (Part P-067). Index is read from
#           REDIS_CHANNELS_DB rather than hardcoded. This used to share
#           DB 0 with Celery (a TODO left open by P-014, see the old
#           comment this replaces) — moved onto its own index by this
#           part so a WebSocket group-send/group-membership key can never
#           collide with a Celery broker key in the same Redis keyspace.
#   DB 3+ — reserved for future parts.
# ---------------------------------------------------------------------------
REDIS_CACHE_DB = env.int("REDIS_CACHE_DB", default=1)
REDIS_CACHE_URL = _redis_url_with_db(REDIS_URL, REDIS_CACHE_DB)

REDIS_CHANNELS_DB = env.int("REDIS_CHANNELS_DB", default=2)
REDIS_CHANNELS_URL = _redis_url_with_db(REDIS_URL, REDIS_CHANNELS_DB)

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_CACHE_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
    }
}

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [REDIS_CHANNELS_URL],
        },
    }
}


# ---------------------------------------------------------------------------
# Celery — broker/result backend both on Redis in dev
# ---------------------------------------------------------------------------
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"


# ---------------------------------------------------------------------------
# Celery Beat schedule — Part P-039. Architecture Section 17 names
# check_moderation_sla the single most important background job in the
# system: without it, a moderation backlog is silently invisible until
# someone happens to check the queue, and a fast_path (Story) item can
# expire on its own 24h TTL before a human ever reviews it. Every 5
# minutes is deliberately tight relative to the 30-minute fast_path
# threshold, so a breach is caught within one Beat tick of crossing it.
# ---------------------------------------------------------------------------
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    "check-moderation-sla": {
        "task": "moderation.check_moderation_sla",
        "schedule": 300.0,  # every 5 minutes, in seconds
    },
    # Part P-048. Bookkeeping/cleanup sweep only — see
    # stories/tasks.py's module docstring: this job NEVER gates Story
    # visibility (that's StoryPublicListView's live query, Section 9).
    # 20 minutes chosen as the midpoint of the spec's 15-30 minute
    # range — no real-time pressure on this specific value since
    # visibility never depends on it.
    "expire-stale-stories": {
        "task": "stories.expire_stale_stories",
        "schedule": 1200.0,  # every 20 minutes, in seconds
    },
    # Part P-084, rescheduled by Part AN2. Rollup into
    # analytics.BusinessDailyStats. Every 15 minutes (CELERY_TIMEZONE =
    # "UTC"), and a scheduled run now refreshes TODAY as well as
    # YESTERDAY, so a late event lands within one tick and the current
    # day stays current. Re-running a day is idempotent (update_or_create
    # keyed on business + date). See analytics/tasks.py.
    "compute-business-daily-stats": {
        "task": "analytics.compute_daily_stats",
        "schedule": crontab(minute="*/15"),
    },
    # Part P-088. Daily Featured-subscription expiry sweep at 00:30 UTC
    # (CELERY_TIMEZONE = "UTC"), shortly after P-084's 00:15 analytics
    # rollup (they share no data). Daily is enough: Featured status needs
    # no second-level precision. See monetization/tasks.py.
    "expire-featured-subscriptions": {
        "task": "monetization.expire_featured_subscriptions",
        "schedule": crontab(hour=0, minute=30),
    },
    # Part P-091. Daily payment reconciliation at 01:00 UTC
    # (CELERY_TIMEZONE = "UTC"): safety net for Paymob webhooks that never
    # arrived (payments pending > 1 hour are checked against the gateway
    # and processed through the SAME code as the webhook). Runs after the
    # 00:30 Featured expiry sweep; they do not interact. See
    # payments/tasks.py.
    "reconcile-pending-payments": {
        "task": "payments.reconcile_pending_transactions",
        "schedule": crontab(hour=1, minute=0),
    },
    # Part BE-08. Frequent, so a paid pending plan starts quickly.
    "expire-storage-subscriptions": {
        "task": "monetization.expire_subscriptions",
        "schedule": crontab(minute="*/15"),
    },
    "send-subscription-reminders": {
        "task": "monetization.send_subscription_reminders",
        "schedule": crontab(minute=10),
    },
}

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env.str("EMAIL_HOST", default="")
EMAIL_PORT = int(env.str("EMAIL_PORT", default="") or 587)
EMAIL_HOST_USER = env.str("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env.str("EMAIL_HOST_PASSWORD", default="")
from django.core.exceptions import ImproperlyConfigured  # noqa: E402


def _email_flag(name, default):
    # str -> strip -> lowercase -> in ("1","true","yes","on"); blank = default.
    raw = env.str(name, default="").strip().lower()
    return default if raw == "" else raw in ("1", "true", "yes", "on")


EMAIL_USE_SSL = _email_flag("EMAIL_USE_SSL", False)
# STARTTLS (port 587) is the default; it is off by default when SSL is on.
EMAIL_USE_TLS = _email_flag("EMAIL_USE_TLS", not EMAIL_USE_SSL)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise ImproperlyConfigured(
        "EMAIL_USE_TLS and EMAIL_USE_SSL are mutually exclusive; set only one."
    )
EMAIL_TIMEOUT = int(env.str("EMAIL_TIMEOUT", default="") or 10)
# Only dev.py reads this: false (default) = console backend, true = the real
# SMTP backend configured above. staging/prod always use SMTP regardless.
EMAIL_USE_REAL_SMTP = _email_flag("EMAIL_USE_REAL_SMTP", False)
# Gmail (and most providers) reject a From address that differs from the
# authenticated user, so when DEFAULT_FROM_EMAIL is blank, fall back to
# EMAIL_HOST_USER, then to the old placeholder.
DEFAULT_FROM_EMAIL = (
    env.str("DEFAULT_FROM_EMAIL", default="").strip()
    or EMAIL_HOST_USER
    or "noreply@localhost"
)

# ---------------------------------------------------------------------------
# DRF / JWT
# ---------------------------------------------------------------------------


def _num_proxies(default):
    """
    REST_FRAMEWORK NUM_PROXIES from the NUM_PROXIES env var (Task P2.5).

    = number of trusted reverse proxies in front of Django. DRF's
    get_ident() then takes the client IP from X-Forwarded-For counting
    from the RIGHT, so a client cannot forge it. 0 = ignore the header and
    use REMOTE_ADDR only. Unset in DRF would trust the whole header, which
    a client can rotate to dodge per-IP throttles, so it is always set
    explicitly here. Blank/unset env value = `default`.
    """
    raw = env.str("NUM_PROXIES", default="").strip()
    return int(raw) if raw else default


REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    # Part P-012: every DRF error response is reshaped into the
    # {"error": {"code", "message", "fields"}} envelope Flutter's P-004
    # error interceptor expects. This shape is a locked contract — see
    # core/exceptions.py's module docstring before changing it.
    "EXCEPTION_HANDLER": "core.exceptions.custom_exception_handler",
    # Part P-018: architecture Section 10 — login endpoint needs strict,
    # dedicated throttling against brute force. This "login" scope is
    # applied ONLY to accounts.views.LoginView via its own
    # throttle_classes (accounts/throttles.py) — it deliberately is NOT
    # added to DEFAULT_THROTTLE_CLASSES, so no other endpoint is
    # affected. General API-wide throttling (all other endpoints) is a
    # separate, later, Phase-wide concern per this part's own scope note.
    "DEFAULT_THROTTLE_RATES": {
        "login": "5/min",
    },
    # Task P2.5: see _num_proxies() above. prod.py overrides the default (1).
    "NUM_PROXIES": _num_proxies(default=0),
}

# ---------------------------------------------------------------------------
# Simple JWT — Part P-018. Architecture Section 14: refresh-token
# ROTATION with reuse detection (a rotated-away refresh token being
# reused is the theft signal). ROTATE_REFRESH_TOKENS + BLACKLIST_AFTER_
# ROTATION together give exactly that: every successful /auth/refresh/
# call issues a brand-new refresh token AND blacklists the one that was
# just used, so presenting that same old token again fails.
#
# Lifetimes: read from env (JWT_ACCESS_TTL_MINUTES / JWT_REFRESH_TTL_DAYS
# — both already reserved in .env.example since Part P-003). Access
# defaults to 15 minutes; refresh defaults to 14 days, the midpoint of
# architecture Section 14's specified 7-30 day range — a reasonable
# default, not the only valid choice, so it's env-overridable rather
# than hardcoded.
# ---------------------------------------------------------------------------
from datetime import timedelta  # noqa: E402

JWT_ACCESS_TTL_MINUTES = env.int("JWT_ACCESS_TTL_MINUTES", default=15)
JWT_REFRESH_TTL_DAYS = env.int("JWT_REFRESH_TTL_DAYS", default=14)

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=JWT_ACCESS_TTL_MINUTES),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=JWT_REFRESH_TTL_DAYS),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}


# ---------------------------------------------------------------------------
# Password reset throttle rates — Task P2.5 (see accounts/throttles.py).
# DRF format "N/period" (second|minute|hour|day). Each endpoint has two
# independent layers: per client IP and per (normalized, hashed) email.
# A blank/unset env var falls back to the default below.
# ---------------------------------------------------------------------------
def _rate(name, default):
    return env.str(name, default="").strip() or default


PASSWORD_RESET_REQUEST_IDENTIFIER_RATE = _rate(
    "PASSWORD_RESET_REQUEST_IDENTIFIER_RATE", "5/hour"
)
PASSWORD_RESET_REQUEST_IP_RATE = _rate("PASSWORD_RESET_REQUEST_IP_RATE", "20/hour")
PASSWORD_RESET_VERIFY_IDENTIFIER_RATE = _rate(
    "PASSWORD_RESET_VERIFY_IDENTIFIER_RATE", "10/hour"
)
PASSWORD_RESET_VERIFY_IP_RATE = _rate("PASSWORD_RESET_VERIFY_IP_RATE", "30/hour")
PASSWORD_RESET_CONFIRM_IDENTIFIER_RATE = _rate(
    "PASSWORD_RESET_CONFIRM_IDENTIFIER_RATE", "5/hour"
)
PASSWORD_RESET_CONFIRM_IP_RATE = _rate("PASSWORD_RESET_CONFIRM_IP_RATE", "20/hour")

# ---------------------------------------------------------------------------
# Logging — Part P-015. Every log line is JSON, and every line emitted
# while a request is in flight carries that request's request_id (set
# by core.middleware.RequestIdMiddleware, injected into the record by
# core.logging_utils.RequestIdFilter). Outside of a request (a Celery
# task, a management command) request_id falls back to "no-request"
# rather than crashing — see RequestIdFilter's docstring.
# LOG_LEVEL is read from env, not hardcoded, so it can be turned up in
# a specific environment without a code change.
# ---------------------------------------------------------------------------
LOG_LEVEL = env("LOG_LEVEL", default="INFO")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {
            "()": "core.logging_utils.RequestIdFilter",
        },
    },
    "formatters": {
        "json": {
            "()": "pythonjsonlogger.json.JsonFormatter",
            "format": "%(asctime)s %(levelname)s %(name)s %(request_id)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["request_id"],
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        # Django's own request/error logging (500s, security warnings,
        # etc.) — routed through the same JSON console handler instead
        # of Django's default plain-text/mail-admins config, so it's
        # request_id-tagged and machine-parseable like everything else.
        "django": {
            "handlers": ["console"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
    },
}


# ---------------------------------------------------------------------------
# Sentry (Part P-105) - this file only READS the values. sentry_sdk.init()
# is called from staging.py and prod.py (via config.sentry.init_sentry),
# never here, so dev and the pytest run (config.settings.test inherits dev)
# can never send events even if .env holds a real SENTRY_DSN. An empty
# SENTRY_DSN means Sentry is disabled.
# ---------------------------------------------------------------------------
SENTRY_DSN = env("SENTRY_DSN", default="")


# ---------------------------------------------------------------------------
# Password validation
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"  # noqa: E501
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ---------------------------------------------------------------------------
# Internationalization
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en"
LANGUAGES = [
    ("en", "English"),
    ("ar", "Arabic"),
]
# Part P-112: project catalogs (compiled .mo files are committed - the
# Docker image has no GNU gettext; see core/i18n_tools.py).
LOCALE_PATHS = [BASE_DIR / "locale"]
TIME_ZONE = "UTC"

# ---------------------------------------------------------------------------
# Part BI-02 - view tracking (analytics app).
# ANALYTICS_REEL_MIN_WATCH_MS: a reel view below this watch time is ignored.
# Throttle rates apply to POST /api/v1/analytics/events/views/ only.
# ANALYTICS_VIEWER_KEY_SALT: blank = fall back to SECRET_KEY. Changing it
# changes every viewer_key, so it breaks Unique View continuity.
# ---------------------------------------------------------------------------
ANALYTICS_REEL_MIN_WATCH_MS = env.int("ANALYTICS_REEL_MIN_WATCH_MS", default=3000)
ANALYTICS_VIEW_EVENT_ANON_RATE = _rate("ANALYTICS_VIEW_EVENT_ANON_RATE", "60/min")
ANALYTICS_VIEW_EVENT_USER_RATE = _rate("ANALYTICS_VIEW_EVENT_USER_RATE", "120/min")
ANALYTICS_VIEWER_KEY_SALT = env.str("ANALYTICS_VIEWER_KEY_SALT", default="")
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Static / media
# Architecture rule: no local-disk media storage, ever — not even as a
# dev placeholder. Part P-013 wires the "default" (media) storage to a
# provider-agnostic S3-compatible backend (core/storage_backends.py),
# reading connection details from the OBJECT_STORAGE_* env vars below.
# In dev/test these default to the MinIO container added in P-013's
# docker-compose.yml; staging/prod will point at a real provider once
# architecture Section 7 item 2 is resolved — a pure env-var change,
# no code change, since core/storage_backends.py reads only these vars.
# ---------------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Reel video upload ceiling (bytes). Was a hard-coded 100 MB, which rejected
# ordinary phone videos. Override with REEL_MAX_UPLOAD_BYTES in .env.
# NOTE: a reverse proxy in front of Django (nginx: client_max_body_size,
# Cloudflare plan limits, ...) must allow at least this much too.
REEL_MAX_UPLOAD_BYTES = env.int("REEL_MAX_UPLOAD_BYTES", default=2 * 1024 * 1024 * 1024)

OBJECT_STORAGE_PROVIDER = env("OBJECT_STORAGE_PROVIDER", default="")
OBJECT_STORAGE_BUCKET = env("OBJECT_STORAGE_BUCKET", default="")
OBJECT_STORAGE_KEY = env("OBJECT_STORAGE_KEY", default="")
OBJECT_STORAGE_SECRET = env("OBJECT_STORAGE_SECRET", default="")
OBJECT_STORAGE_REGION = env("OBJECT_STORAGE_REGION", default="")
OBJECT_STORAGE_ENDPOINT_URL = env("OBJECT_STORAGE_ENDPOINT_URL", default=None)

# PART P-033-HOTFIX: separate public-facing endpoint used ONLY when
# generating presigned URLs handed back to API clients (Flutter app,
# browsers, etc.). OBJECT_STORAGE_ENDPOINT_URL above remains the
# INTERNAL endpoint used for the backend's own upload/write calls to
# the storage service (e.g. Docker's internal "minio" hostname) and
# must never be changed for this purpose. When left unset, falls back
# to OBJECT_STORAGE_ENDPOINT_URL's value (no behavior change for any
# environment that hasn't set this yet).
OBJECT_STORAGE_PUBLIC_ENDPOINT_URL = env(
    "OBJECT_STORAGE_PUBLIC_ENDPOINT_URL", default=None
)

OBJECT_STORAGE_USE_SSL = env.bool("OBJECT_STORAGE_USE_SSL", default=True)
# Resolved once here so every consumer (core.storage_backends.MediaStorage)
# reads a single already-defaulted value instead of repeating the
# fallback logic itself.
OBJECT_STORAGE_PUBLIC_ENDPOINT_URL = (
    OBJECT_STORAGE_PUBLIC_ENDPOINT_URL or OBJECT_STORAGE_ENDPOINT_URL
)

# Chat video size cap, in MB (chat/serializers.py reads it). Chat videos are
# accepted in any common video format, so this one env var is the only knob
# that bounds an upload. Keep it in sync with the Flutter client
# (chat_thread_screen.dart `_maxVideoBytes`) and make sure the reverse proxy
# allows it too (nginx `client_max_body_size`, gunicorn `--timeout`).
CHAT_VIDEO_MAX_MB = env.int("CHAT_VIDEO_MAX_MB", default=1024)

# Part P-081: Firebase Cloud Messaging. Blank until the Firebase project
# exists (architecture Section 7 item 4); blank means pushes are skipped
# with a log line (see notifications.services._get_firebase_app).
FCM_PROJECT_ID = env("FCM_PROJECT_ID", default="")
FCM_SERVICE_ACCOUNT_JSON_PATH = env("FCM_SERVICE_ACCOUNT_JSON_PATH", default="")

# Part XPAY1: payments. The gateway is chosen by a dotted path so the
# provider can be swapped without touching calling code. XPay values stay
# blank until the test-mode credentials exist (architecture Section 7 item
# 3); blank means XPayGateway.initiate_payment() raises PaymentGatewayError
# and every webhook is rejected.
PAYMENT_GATEWAY = env("PAYMENT_GATEWAY", default="payments.gateways.xpay.XPayGateway")
# Dashboard -> Developer -> API Keys: "sk_test_..." in test mode,
# "sk_live_..." once the account is approved for live payments. Server-side
# only; never in the app.
XPAY_SECRET_KEY = env("XPAY_SECRET_KEY", default="")
# Dashboard -> Developers -> Webhooks -> the endpoint's signing secret
# ("whsec_..."). XPay shows it once, when the endpoint is created.
XPAY_WEBHOOK_SECRET = env("XPAY_WEBHOOK_SECRET", default="")
# Same host for test and live; the key's prefix decides the mode.
XPAY_BASE_URL = env("XPAY_BASE_URL", default="https://api.xpay.app")
# Where the payer lands after a successful payment. Blank = XPay's own
# confirmation page (no return page needed to take a payment).
XPAY_REDIRECT_URL = env("XPAY_REDIRECT_URL", default="")
# Optional: where XPay sends the payer when an attempt fails on its page
# (declined card, rejected 3DS, local-method timeout).
XPAY_CANCEL_URL = env("XPAY_CANCEL_URL", default="")
XPAY_TIMEOUT_SECONDS = env.int("XPAY_TIMEOUT_SECONDS", default=15)
# How long a payment link stays payable.
XPAY_LINK_TTL_MINUTES = env.int("XPAY_LINK_TTL_MINUTES", default=30)
# Name prefix of the per-checkout product a payment link's price hangs on.
XPAY_PRODUCT_NAME = env("XPAY_PRODUCT_NAME", default="Cavallo subscription")

# ---------------------------------------------------------------------------
# Part BE-03 - Infinity (custom storage plan) pricing (D4 / D4b). Read at call
# time by monetization.services.calculate_custom_price(). Decimal on purpose
# (no float rounding). A blank/unset env var falls back to the default.
# ---------------------------------------------------------------------------
from decimal import Decimal  # noqa: E402

CUSTOM_MIN_GB = Decimal(_rate("CUSTOM_MIN_GB", "13"))
CUSTOM_MAX_GB = Decimal(_rate("CUSTOM_MAX_GB", "500"))
CUSTOM_PRICE_PER_GB = Decimal(_rate("CUSTOM_PRICE_PER_GB", "31.5"))
CUSTOM_MIN_PRICE = Decimal(_rate("CUSTOM_MIN_PRICE", "500"))

STORAGES = {
    "default": {
        "BACKEND": "core.storage_backends.MediaStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# BE-09: destructive storage purge. Off until explicitly enabled.
import os  # noqa: E402

from celery.schedules import crontab  # noqa: E402

STORAGE_PURGE_ENABLED = os.environ.get("STORAGE_PURGE_ENABLED", "").lower() == "true"
CELERY_BEAT_SCHEDULE["purge-expired-free-trials"] = {
    "task": "monetization.purge_expired_free_trials",
    "schedule": crontab(hour=1, minute=20),
}