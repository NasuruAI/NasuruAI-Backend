"""
Django settings for the Nasuru agency platform.

Environment-driven (django-environ) so the same image runs in dev, staging and
production. Never put real secrets in this file — they belong in the env.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

import environ
from corsheaders.defaults import default_headers
from django.core.exceptions import ImproperlyConfigured

from config import guards as _guards

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    CORS_ALLOWED_ORIGINS=(list, ["http://localhost:3000"]),
    USE_R2=(bool, False),
    SENTRY_DSN=(str, ""),
    ENVIRONMENT=(str, "local"),
)
environ.Env.read_env(BASE_DIR / ".env")

ENVIRONMENT = env("ENVIRONMENT")  # local | staging | production
DEBUG = env("DJANGO_DEBUG")
SECRET_KEY = env("DJANGO_SECRET_KEY", default="dev-only-insecure-key-change-me")
ALLOWED_HOSTS = env("DJANGO_ALLOWED_HOSTS")

# Fernet key used to encrypt payment gateway credentials at rest (plan §5.1).
# Generate with:  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")

# Bypass the platform access fee check for all students.
# Useful for local development and testing. Never enable in production.
BYPASS_ACCESS_FEE = env.bool("BYPASS_ACCESS_FEE", default=False)

# --------------------------------------------------------------------------
# Applications
# --------------------------------------------------------------------------
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "django_celery_results",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",
]

LOCAL_APPS = [
    "apps.core",
    "apps.accounts",
    "apps.schools",
    "apps.forms_engine",
    "apps.applications",
    "apps.payments",
    "apps.referrals",
    "apps.notifications",
    "apps.blog",
    # Nasuru AI
    "apps.taskq",
    "apps.sources",
    "apps.candidates",
    "apps.rules",
    "apps.pathways",
    "apps.billing",
    "apps.ingestion",
    "apps.jobs",
    "apps.answerpacks",
    "apps.catalogue",
    "apps.notify",
    "apps.tracking",
    "apps.guidance",
    "apps.coaching",
    "apps.gamification",
    "apps.ops",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # OTP middleware must sit after auth: it gates the Django admin behind TOTP.
    "django_otp.middleware.OTPMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.AuditContextMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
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

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://nasuru:nasuru@localhost:5432/nasuru",
    )
}
DATABASES["default"]["ATOMIC_REQUESTS"] = True
DATABASES["default"]["CONN_MAX_AGE"] = env.int("CONN_MAX_AGE", default=60)
# A transaction-mode connection pooler (Neon's `-pooler` endpoint, pgBouncer)
# does not support named server-side cursors: Django opens a portal on one
# backend and the pooler routes the next statement to another, so `.iterator()`
# and the admin's chunked querysets fail with "portal ... does not exist".
# Disable server-side cursors whenever the URL points at a pooler; a direct
# connection (local Postgres) keeps them. Overridable via the env var.
DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = env.bool(
    "DISABLE_SERVER_SIDE_CURSORS",
    default="pooler" in env("DATABASE_URL", default=""),
)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "accounts.User"

# --------------------------------------------------------------------------
# Auth / passwords
# --------------------------------------------------------------------------
AUTHENTICATION_BACKENDS = ["apps.accounts.backends.EmailBackend"]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Shown in the user's authenticator app beside the account name.
MFA_ISSUER_NAME = env("MFA_ISSUER_NAME", default="Nasuru")

# Phone sign-up (US-001). Numbers typed without a country code are read in this
# region. SMS goes through PHONE_OTP_SMS_BACKEND: "console" logs the code
# (development only; refused when deployed), "termii" sends on Termii's DND
# route. WhatsApp codes use the notifications WhatsApp account and an approved
# authentication template.
PHONE_DEFAULT_REGION = env("PHONE_DEFAULT_REGION", default="NG")
PHONE_OTP_SMS_BACKEND = env("PHONE_OTP_SMS_BACKEND", default="console")
TERMII_API_KEY = env("TERMII_API_KEY", default="")
TERMII_SENDER_ID = env("TERMII_SENDER_ID", default="Nasuru")
TERMII_BASE_URL = env("TERMII_BASE_URL", default="https://api.ng.termii.com")

# WhatsApp notifications through Zoho CPaaS (apps.notifications.whatsapp).
# Businesses may only start a WhatsApp conversation with an approved template,
# so every notification is a template. ZOHO_WHATSAPP_TEMPLATES maps each kind
# of notification to its Zoho template key, as JSON; "general" is required
# (fields: name, title, message, link) and covers every kind without its own.
# The channel is offered to users only when the key, sender and general
# template are all set.
ZOHO_WHATSAPP_API_KEY = env("ZOHO_WHATSAPP_API_KEY", default="")
ZOHO_WHATSAPP_FROM = env("ZOHO_WHATSAPP_FROM", default="")
ZOHO_WHATSAPP_API_URL = env("ZOHO_WHATSAPP_API_URL", default="https://cpaas.zoho.com/v1.1/whatsapp")
ZOHO_WHATSAPP_TEMPLATES = env.json("ZOHO_WHATSAPP_TEMPLATES", default={})
# Sign-in codes go out on the "otp" template when it is set: a Zoho template of
# type Authentication, the only kind Meta allows to carry a code. Until then the
# general template carries them. ZOHO_WHATSAPP_OTP_FIELD is its code field.
ZOHO_WHATSAPP_OTP_FIELD = env("ZOHO_WHATSAPP_OTP_FIELD", default="code")

WHATSAPP_OTP_TEMPLATE = env("WHATSAPP_OTP_TEMPLATE", default="")
WHATSAPP_OTP_TEMPLATE_LANGUAGE = env("WHATSAPP_OTP_TEMPLATE_LANGUAGE", default="en")

# Read-only inbox connection (US-504): a Google OAuth client with only the
# gmail.readonly scope enabled. Without it, connecting is reported unavailable.
GOOGLE_OAUTH_CLIENT_ID = env("GOOGLE_OAUTH_CLIENT_ID", default="")
GOOGLE_OAUTH_CLIENT_SECRET = env("GOOGLE_OAUTH_CLIENT_SECRET", default="")
GOOGLE_OAUTH_REDIRECT_URI = env(
    "GOOGLE_OAUTH_REDIRECT_URI", default="http://localhost:3000/ai/inbox/callback"
)
INBOX_FIRST_SYNC_DAYS = env.int("INBOX_FIRST_SYNC_DAYS", default=14)

# --------------------------------------------------------------------------
# I18N — Nigeria-based operation
# --------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True

DEFAULT_CURRENCY = "NGN"

# Approve payments without contacting a gateway, so the app can be demonstrated
# and developed without live keys. See apps/payments/gateways/mock.py — this
# flag alone is not enough: the adapter also requires DEBUG and a non-production
# ENVIRONMENT, and refuses to construct otherwise.
PAYMENTS_MOCK_MODE = env.bool("PAYMENTS_MOCK_MODE", default=False)

if PAYMENTS_MOCK_MODE and (ENVIRONMENT == "production" or not DEBUG):
    # Fail at startup rather than at the first payment. A misconfigured deploy
    # that silently gave everyone free access would be discovered from the
    # revenue, eventually.
    raise ImproperlyConfigured(
        "PAYMENTS_MOCK_MODE cannot be enabled with ENVIRONMENT=production or DEBUG=False."
    )

# --------------------------------------------------------------------------
# Static & media
# --------------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES: dict[str, dict[str, Any]] = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

if env("USE_R2"):
    # Student documents (passports, transcripts) never live on local disk in
    # a deployed environment.
    #
    # Cloudflare R2. It speaks the S3 API — that is how any Django app talks to
    # it — but it is not AWS S3, and three of the usual S3 settings are wrong
    # here rather than merely unnecessary:
    #
    #   * No ACLs. R2 has no concept of them; buckets are private, and access is
    #     granted by API token or a public bucket binding. Sending an ACL header
    #     is rejected, so `default_acl` must stay None.
    #   * No SSE header. R2 encrypts every object at rest with AES-256
    #     automatically and does not accept `x-amz-server-side-encryption`.
    #     The encryption claim on the landing page and in the privacy policy is
    #     satisfied by the platform, not by a header we set.
    #   * region_name is always "auto". R2 has no regions in the S3 sense;
    #     where data physically sits is chosen by the bucket's jurisdiction and
    #     location hint at creation time, not per request.
    R2_ACCOUNT_ID = env("R2_ACCOUNT_ID")
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": env("R2_BUCKET_NAME"),
            # `or` rather than a default=: django-environ returns "" for a
            # variable that is present but blank, and `R2_ENDPOINT_URL=` on its
            # own line is the normal way to leave it unset. Without this, an
            # empty value silently fell through to boto3's AWS default endpoint.
            "endpoint_url": (
                env("R2_ENDPOINT_URL", default="") or f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
            ),
            "access_key": env("R2_ACCESS_KEY_ID"),
            "secret_key": env("R2_SECRET_ACCESS_KEY"),
            "region_name": "auto",
            "signature_version": "s3v4",
            "default_acl": None,
            "querystring_auth": True,
            "querystring_expire": 900,  # signed URLs expire in 15 minutes
            "file_overwrite": False,
            # R2 charges no egress, but a document URL is still a capability:
            # it is signed and short-lived, never a permanent public link.
            "addressing_style": "virtual",
        },
    }

FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 25 * 1024 * 1024
MAX_DOCUMENT_UPLOAD_BYTES = env.int("MAX_DOCUMENT_UPLOAD_BYTES", default=20 * 1024 * 1024)

# --------------------------------------------------------------------------
# DRF
# --------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.DefaultPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Surfaces the error code in the body so clients can branch on it — see
    # apps.core.exceptions.
    "EXCEPTION_HANDLER": "apps.core.exceptions.exception_handler",
    "DEFAULT_THROTTLE_CLASSES": (
        "rest_framework.throttling.ScopedRateThrottle",
        # Scoped throttles only cover views that declare a scope, which left
        # roughly 79 endpoints unlimited. These two are the floor under
        # everything (docs/enterprise-readiness.md §C, "Rate limiting").
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "signup": "5/hour",
        "login": "10/hour",
        "password_reset": "5/hour",
        "upload": "60/hour",
        # Brute-forcing a 6-digit code is only expensive if the attempts are
        # capped; 10/hour makes the search space unusable.
        "mfa": "10/hour",
        # Phone sign-in codes, per IP. The per-number limit (5 an hour) is in
        # apps.accounts.phone_auth; these stop one address cycling numbers.
        "phone_otp": "20/hour",
        "phone_verify": "30/hour",
        # Each WhatsApp test is a paid template message to a real phone.
        "whatsapp_test": "5/hour",
        # A manual inbox sync calls Google; the hourly beat does the rest.
        "inbox_sync": "6/hour",
        # A blanket ceiling for everything else. Generous enough that no real
        # session notices, low enough that scripted enumeration does.
        "user": "1000/hour",
        "anon": "100/hour",
        # Each AI assist is a real model call the agency pays for. 40/hour is
        # more than a writer working normally will reach, and it stops a stuck
        # retry loop in the composer from spending the month's budget.
        "blog_ai": "40/hour",
        # A hard ceiling on comment submission, above the editable per-IP limit
        # in the blog settings. Two limits doing two jobs: this one protects the
        # database, that one enforces an editorial policy.
        "blog_comment": "20/hour",
        # Nasuru AI offer checks (B10): each can be a model call, and nobody
        # checks 30 offers in an hour by hand.
        "offer_check": "30/hour",
        # The free, no-account offer checker (web.md §3): anonymous and a paid
        # model step, so tighter than the signed-in one and keyed by IP.
        "public_offer_check": "10/hour",
        "scam_report": "20/day",
        # Pairing codes are 6 digits: attempts must be scarce to keep guessing useless.
        "extension_pair": "10/hour",
        # Each is a model call per request (B22): generous for a person, a wall for a script.
        "guide_ask": "30/hour",
        "help_ask": "40/hour",
        "coaching_answer": "60/hour",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=14),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Nasuru Agency Platform API",
    "DESCRIPTION": "Student recruitment platform — forms, checklists, payments, referrals.",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    # Several models have a "status" or "purpose" field with different choices.
    # Naming them explicitly keeps the generated client's types readable
    # instead of "Status399Enum".
    "ENUM_NAME_OVERRIDES": {
        "PaymentStatusEnum": "apps.payments.models.PAYMENT_STATUS_CHOICES",
        "PaymentPurposeEnum": "apps.payments.models.PAYMENT_PURPOSE_CHOICES",
        "GatewayEnum": "apps.payments.models.GATEWAY_CHOICES",
        "RefundStatusEnum": "apps.payments.models.REFUND_STATUS_CHOICES",
        "WebhookStatusEnum": "apps.payments.models.WEBHOOK_STATUS_CHOICES",
        "ApplicationStatusEnum": "apps.applications.models.APPLICATION_STATUS_CHOICES",
        "ChecklistItemStatusEnum": "apps.applications.models.CHECKLIST_ITEM_STATUS_CHOICES",
        "DocumentUploadStatusEnum": "apps.applications.models.DOCUMENT_UPLOAD_STATUS_CHOICES",
        "DocumentOriginEnum": "apps.applications.serializers.DOCUMENT_ORIGINS",
        # Forms and requirement sets share one draft/published/archived
        # lifecycle by design, so they share one enum name.
        "PublishStatusEnum": "apps.forms_engine.models.FORM_STATUS_CHOICES",
        "FormAudienceEnum": "apps.forms_engine.models.FORM_AUDIENCE_CHOICES",
        "FormPurposeEnum": "apps.forms_engine.models.FORM_PURPOSE_CHOICES",
        "SubmissionStatusEnum": "apps.forms_engine.models.SUBMISSION_STATUS_CHOICES",
        "ReferralPayoutStatusEnum": "apps.referrals.models.REFERRAL_PAYOUT_STATUS_CHOICES",
        "ReferralRewardStatusEnum": "apps.referrals.models.REFERRAL_REWARD_STATUS_CHOICES",
        "ReferralTriggerEnum": "apps.referrals.models.REFERRAL_TRIGGER_CHOICES",
        "ReferralOwnerTypeEnum": "apps.referrals.models.REFERRAL_OWNER_TYPE_CHOICES",
        "UserRoleEnum": "apps.accounts.models.USER_ROLE_CHOICES",
        "StudentStageEnum": "apps.accounts.models.STUDENT_STAGE_CHOICES",
        "StudentSourceEnum": "apps.accounts.models.STUDENT_SOURCE_CHOICES",
        "RequirementEvidenceEnum": "apps.schools.models.REQUIREMENT_EVIDENCE_CHOICES",
        "RequirementPriorityEnum": "apps.schools.models.REQUIREMENT_PRIORITY_CHOICES",
        "SchoolKindEnum": "apps.schools.models.SCHOOL_KIND_CHOICES",
        "ProgrammeLevelEnum": "apps.schools.models.PROGRAMME_LEVEL_CHOICES",
        "NotificationStatusEnum": "apps.notifications.models.NOTIFICATION_STATUS_CHOICES",
        "NotificationCategoryEnum": "apps.notifications.models.NOTIFICATION_CATEGORY_CHOICES",
        "NotificationChannelEnum": "apps.notifications.models.NOTIFICATION_CHANNEL_CHOICES",
        "CommentStatusEnum": "apps.blog.comments.Comment.Status",
        # Nasuru AI. CI runs `check --deploy --fail-level WARNING`, so every
        # colliding choice set is named here rather than left as "Kind527Enum".
        "SourceKindEnum": "apps.sources.models.Source.Kind",
        "ProfileFactKindEnum": "apps.candidates.models.ProfileFact.Kind",
        "ProfileFactStatusEnum": "apps.candidates.models.ProfileFact.Status",
        "DocumentKindEnum": "apps.candidates.models.CandidateDocument.Kind",
        "GeneratedDocumentKindEnum": "apps.answerpacks.models.GeneratedDocument.Kind",
        "ApplicationKindEnum": "apps.tracking.models.Application.Kind",
        "ApplicationStateEnum": "apps.tracking.models.State",
        "InterviewKindEnum": "apps.coaching.models.Kind",
        "CredentialRequestStatusEnum": "apps.guidance.models.CredentialRequest.Status",
        "EligibilityStatusEnum": "apps.rules.models.EligibilityResult.Status",
        # Offer checks and funds checks share one checking/done/failed lifecycle.
        "CheckStatusEnum": "apps.jobs.models.OfferCheck.Status",
        "AnswerPackStatusEnum": "apps.answerpacks.models.AnswerPack.Status",
        # Queued / being written / ready / failed: written answers for any page.
        "PageAnswersStatusEnum": "apps.answerpacks.models.PageAnswers.Status",
        "ScamReportStatusEnum": "apps.jobs.models.ScamReport.Status",
        "HandoffStatusEnum": "apps.catalogue.models.AgencyHandoff.Status",
        "InboxConnectionStatusEnum": "apps.tracking.models.InboxConnection.Status",
        "RequirementKindEnum": "apps.catalogue.models.Requirement.Kind",
        "StudyProgrammeLevelEnum": "apps.schools.models.Programme.StudyLevel",
        # Admissibility checks and scholarship eligibility checks share one
        # pass/fail/unknown outcome vocabulary.
        "CheckOutcomeEnum": ["pass", "fail", "unknown"],
    },
}

CORS_ALLOWED_ORIGINS = env("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = True
# Browsers only send headers the preflight allows. Without Idempotency-Key here
# every idempotent write from the web app (facts, destination, plan, uploads)
# is refused before it leaves the browser.
CORS_ALLOW_HEADERS = (*default_headers, "idempotency-key")

# --------------------------------------------------------------------------
# Celery
# --------------------------------------------------------------------------
CELERY_BROKER_URL = env("REDIS_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = "django-db"
CELERY_CACHE_BACKEND = "django-cache"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 10 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 9 * 60
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Redeliver a task whose worker process died mid-run. Safe because every
# Nasuru AI task is claimed through the ledger (apps.taskq.worker), and the
# agency's own tasks are idempotent (webhook events are keyed).
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_BROKER_TRANSPORT_OPTIONS = {
    # Longer than the longest task's hard limit, or Redis redelivers a task
    # that is still running (docs/nasuru-ai/job-queue.md §10.2).
    "visibility_timeout": 2 * 60 * 60,
    "queue_order_strategy": "priority",
    "priority_steps": list(range(10)),
}
CELERY_WORKER_MAX_TASKS_PER_CHILD = 200
# Periodic work. The DatabaseScheduler copies these into its tables on start.
CELERY_BEAT_SCHEDULE = {
    # Fallback relay pass. The `taskq_relay` command is the primary; this keeps
    # tasks moving if it isn't running. Leader-locked, so overlap is harmless.
    "taskq-relay-tick": {"task": "taskq.relay_tick", "schedule": 10.0},
    "taskq-prune": {"task": "taskq.prune", "schedule": 6 * 60 * 60.0},
    # The change-watch: enqueue a check for each source that is due.
    "sources-schedule-checks": {"task": "sources.schedule_checks", "schedule": 15 * 60.0},
    # Coverage: once a day, follow each route guide's links out to new official
    # detail pages and add the on-topic ones to the route's Q&A corpus.
    "sources-schedule-discovery": {"task": "sources.schedule_discovery", "schedule": 24 * 60 * 60.0},
    "billing-expire-ended": {"task": "billing.expire_ended", "schedule": 60 * 60.0},
    "ingestion-schedule-polls": {"task": "ingestion.schedule_polls", "schedule": 15 * 60.0},
    # Nasuru AI notifications (job-queue.md §8): hand due rows to the queue;
    # recover rows a crashed worker left mid-send.
    "notify-dispatch-due": {"task": "notify.dispatch_due", "schedule": 60.0},
    "notify-sweep": {"task": "notify.sweep", "schedule": 5 * 60.0},
    # The document vault (B16).
    "candidates-expiry-reminders": {"task": "candidates.expiry_reminders", "schedule": 24 * 60 * 60.0},
    # Study applications: reminders before each programme's deadline, on every
    # channel the student chose (WhatsApp included).
    "applications-deadline-reminders": {
        "task": "applications.deadline_reminders",
        "schedule": 6 * 60 * 60.0,
    },
    "candidates-expire-uploads": {"task": "candidates.expire_uploads", "schedule": 60 * 60.0},
    "candidates-expire-exports": {"task": "candidates.expire_exports", "schedule": 24 * 60 * 60.0},
    # Staff operations (B20): the nightly ATS regression (M3-10).
    "ops-nightly-ats-regression": {"task": "ops.nightly_ats_regression", "schedule": 24 * 60 * 60.0},
    # Phone sign-in codes (US-001) are useless after an hour; keep a day for support.
    "accounts-purge-phone-codes": {"task": "accounts.purge_phone_codes", "schedule": 24 * 60 * 60.0},
    # New matching jobs (US-204): one digest a day at most, keyed per day.
    "jobs-job-alert-digests": {"task": "jobs.job_alert_digests", "schedule": 24 * 60 * 60.0},
    # Read-only inboxes (US-504): emails become board suggestions, never moves.
    "tracking-inbox-sync": {"task": "tracking.inbox_sync", "schedule": 60 * 60.0},
}

# --------------------------------------------------------------------------
# Durable task queue (apps.taskq; docs/nasuru-ai/job-queue.md)
# --------------------------------------------------------------------------
TASKQ_REDIS_URL = env("TASKQ_REDIS_URL", default="") or CELERY_BROKER_URL
TASKQ_REDIS_PREFIX = env("TASKQ_REDIS_PREFIX", default="taskq:")
TASKQ_RELAY_BATCH = 200
TASKQ_REDISPATCH_AFTER_SECONDS = 60
TASKQ_INTERACTIVE_LAG_LIMIT_SECONDS = 5
TASKQ_KEEP_SUCCEEDED_DAYS = 14
TASKQ_KEEP_DEAD_DAYS = 90

# Sources and freshness (apps.sources; docs/nasuru-ai/architecture.md §10)
SOURCES_USER_AGENT = env(
    "SOURCES_USER_AGENT", default="NasuruAI-freshness/1.0 (+https://nasuru.com/ai/trust; data@nasuru.com)"
)
SOURCES_FETCH_TIMEOUT_SECONDS = 30
SOURCES_REQUESTS_PER_SECOND_PER_HOST = 0.5
SOURCES_RATE_LIMIT_ENABLED = env.bool("SOURCES_RATE_LIMIT_ENABLED", default=True)
# When a live official page is behind a WAF that blocks us (a challenge page or
# a 403), fall back to the page's Internet Archive snapshot so the knowledge
# base still gets the real content. See apps/sources/fetch.py.
SOURCES_WAYBACK_FALLBACK = env.bool("SOURCES_WAYBACK_FALLBACK", default=True)

# Job ingestion (apps.ingestion)
INGESTION_USER_AGENT = env(
    "INGESTION_USER_AGENT", default="NasuruAI-jobs/1.0 (+https://nasuru.com/ai/trust; data@nasuru.com)"
)
INGESTION_TIMEOUT_SECONDS = 30
INGESTION_REQUESTS_PER_SECOND_PER_HOST = 1.0
INGESTION_RATE_LIMIT_ENABLED = env.bool("INGESTION_RATE_LIMIT_ENABLED", default=True)
ADZUNA_APP_ID = env("ADZUNA_APP_ID", default="")
ADZUNA_APP_KEY = env("ADZUNA_APP_KEY", default="")
# Jobs and verification (B9): the UK company register. Without a key the
# "company is real" check falls back to the sponsor registers.
COMPANIES_HOUSE_API_KEY = env("COMPANIES_HOUSE_API_KEY", default="")
# Push notifications (B15): Firebase Cloud Messaging HTTP v1. Without both,
# push is simply not offered.
FCM_PROJECT_ID = env("FCM_PROJECT_ID", default="")
FCM_SERVICE_ACCOUNT_JSON = env("FCM_SERVICE_ACCOUNT_JSON", default="")
# Non-urgent messages per person per channel per day; more wait for tomorrow.
NOTIFY_DAILY_CAP = env.int("NOTIFY_DAILY_CAP", default=10)
# The document vault (B16): every candidate file is encrypted with the
# candidate's own data key, wrapped by this master key (base64 of 32 random
# bytes). The id is stored with each wrapped key, so the master key can be
# rotated. Without a key, development derives one from SECRET_KEY; production
# refuses to store or read documents.
VAULT_MASTER_KEY = env("VAULT_MASTER_KEY", default="")
VAULT_MASTER_KEY_ID = env("VAULT_MASTER_KEY_ID", default="v1")
# During a rotation: "v1:<base64>,…" kept readable until `vault_rewrap` has run.
VAULT_PREVIOUS_MASTER_KEYS = env("VAULT_PREVIOUS_MASTER_KEYS", default="")
VAULT_ALLOW_DERIVED_KEY = env.bool("VAULT_ALLOW_DERIVED_KEY", default=DEBUG)
CELERY_TIMEZONE = TIME_ZONE

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env("REDIS_URL", default="redis://localhost:6379/1"),
    }
}

# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------
EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Nasuru <no-reply@nasuru.com>")
FRONTEND_BASE_URL = env("FRONTEND_BASE_URL", default="http://localhost:3000")

# Zeptomail configuration
ZEPTOMAIL_API_KEY = env("ZEPTOMAIL_API_KEY", default="")
ZEPTOMAIL_API_URL = env("ZEPTOMAIL_API_URL", default="https://cpaas.zoho.com/v1.1/email")

# --------------------------------------------------------------------------
# Payments (plan §5) — keys themselves live in PaymentGatewayConfig, encrypted.
# --------------------------------------------------------------------------
PAYSTACK_WEBHOOK_IP_ALLOWLIST = [
    "52.31.139.75",
    "52.49.173.169",
    "52.214.14.220",
]
# The access fee lives in the database (apps.payments.pricing.Pricing), because
# it is a business decision and changing it should not need a deploy — and more
# importantly, so the gateway and every page that quotes a price cannot disagree.
#
# These two are the SEED for the very first row only. After that the row is the
# source of truth and these are ignored, so do not expect editing them to change
# anything on a running deployment.
ACCESS_FEE_AMOUNT = env.str("ACCESS_FEE_AMOUNT", default="5000.00")
ACCESS_FEE_CURRENCY = env.str("ACCESS_FEE_CURRENCY", default="NGN")

# --------------------------------------------------------------------------
# Blog and SEO
# --------------------------------------------------------------------------
# Blog AI drafting runs through the shared gateway client (apps.core.llm), the
# same AI_LLM_BACKEND / AI_GATEWAY_API_KEY as the rest of the product. Without a
# key the composer still works — it simply has no assist, and /api/admin/blog/ai/
# reports that plainly instead of failing mid-request.

# --------------------------------------------------------------------------
# Nasuru AI (docs/nasuru-ai/architecture.md)
# --------------------------------------------------------------------------
# "vercel" | "fake" — the Vercel AI Gateway (OpenAI-compatible) is the one
# production backend; "fake" returns scripted responses and never touches the
# network (tests, and local work without a key).
# Help & support: where the help assistant sends people who want a person.
SUPPORT_WHATSAPP_NUMBER = env("SUPPORT_WHATSAPP_NUMBER", default="+234 812 934 1700")
SUPPORT_EMAIL = env("SUPPORT_EMAIL", default="support@nasuru.com")
SUPPORT_HOURS = env("SUPPORT_HOURS", default="Monday to Saturday, 8am to 5pm (West Africa Time)")

AI_LLM_BACKEND = env("AI_LLM_BACKEND", default="vercel")
# Call sites name a tier; this maps tiers to models. Models are gateway IDs in
# "provider/model" form. See apps/core/llm.py.
AI_MODELS = {
    "extract": env("AI_MODEL_EXTRACT", default="openai/gpt-4o-mini"),
    "write": env("AI_MODEL_WRITE", default="openai/gpt-4o-mini"),
    "judge": env("AI_MODEL_JUDGE", default="openai/gpt-4o-mini"),
}
# Vercel AI Gateway (when AI_LLM_BACKEND="vercel")
AI_GATEWAY_API_KEY = env("AI_GATEWAY_API_KEY", default="")
AI_GATEWAY_BASE_URL = env("AI_GATEWAY_BASE_URL", default="https://ai-gateway.vercel.sh/v1")
AI_LLM_TIMEOUT_SECONDS = env.int("AI_LLM_TIMEOUT_SECONDS", default=60)
# Written answers are checked by the judge tier before they're shown
# (architecture §7). Off only to save cost in development.
AI_GROUNDING_JUDGE = env.bool("AI_GROUNDING_JUDGE", default=True)
# The job queue owns retries; SDK retries stay off so attempts don't multiply.
AI_LLM_SDK_RETRIES = env.int("AI_LLM_SDK_RETRIES", default=0)
# Oldest mobile app version the API still serves; older apps show "update".
AI_MIN_APP_VERSION = env("AI_MIN_APP_VERSION", default="1.0.0")

# Canonical, absolute origin for the public site. Sitemaps, RSS, canonical tags
# and JSON-LD all need an absolute URL, and getting this wrong splits a page's
# ranking between two hostnames — so it is a setting, never derived from the
# request Host header.
SITE_BASE_URL = env("SITE_BASE_URL", default=FRONTEND_BASE_URL).rstrip("/")
SITE_NAME = env("SITE_NAME", default="Nasuru")

# --------------------------------------------------------------------------
# Security
# --------------------------------------------------------------------------
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

if env("SENTRY_DSN"):
    import sentry_sdk

    sentry_sdk.init(
        dsn=env("SENTRY_DSN"),
        environment=ENVIRONMENT,
        traces_sample_rate=0.1,
        send_default_pii=False,  # never ship student PII to Sentry (NDPR, §10)
    )

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {"format": "{levelname} {asctime} {name} {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "verbose"},
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.db.backends": {"level": "WARNING", "handlers": ["console"], "propagate": False},
        "apps": {"level": env("LOG_LEVEL", default="INFO"), "handlers": ["console"], "propagate": False},
    },
}

# The Django admin's path. Set a non-obvious one per deployed environment, so
# the login page is not the first thing an automated scan finds.
ADMIN_URL = env("ADMIN_URL", default="admin/").strip("/") + "/"

# --------------------------------------------------------------------------
# Deployment guard: a deployed process with insecure settings does not start.
# --------------------------------------------------------------------------
if ENVIRONMENT in _guards.DEPLOYED:
    _problems = _guards.insecure_settings(globals())
    if _problems:
        raise ImproperlyConfigured(
            f"Refusing to start with ENVIRONMENT={ENVIRONMENT}:\n  - " + "\n  - ".join(_problems)
        )
