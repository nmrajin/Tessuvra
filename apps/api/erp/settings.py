import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit
from uuid import UUID

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator, validate_email

BASE_DIR = Path(__file__).resolve().parent.parent
DEBUG = os.getenv("DJANGO_DEBUG", "0") == "1"
ERP_ENFORCE_RUNTIME_ROLE = not DEBUG
ERP_REQUIRE_CONFIG_REVIEW = not DEBUG or os.getenv("ERP_REQUIRE_CONFIG_REVIEW") == "1"
ERP_REQUIRE_ADMIN_MFA = os.getenv("ERP_REQUIRE_ADMIN_MFA", "0" if DEBUG else "1") == "1"
ERP_MFA_ENCRYPTION_KEYS = list(filter(None, os.getenv("ERP_MFA_ENCRYPTION_KEYS", "").split(",")))
ERP_MFA_ALLOW_DEVELOPMENT_KEY = DEBUG
try:
    for key in ERP_MFA_ENCRYPTION_KEYS:
        Fernet(key)
except (ValueError, TypeError):
    raise ImproperlyConfigured("ERP_MFA_ENCRYPTION_KEYS contains an invalid Fernet key.") from None
if not DEBUG and not ERP_MFA_ENCRYPTION_KEYS:
    raise ImproperlyConfigured("Set ERP_MFA_ENCRYPTION_KEYS outside development.")
ERP_DEPLOYMENT_MODE = os.getenv("ERP_DEPLOYMENT_MODE", "saas" if DEBUG else "")
if ERP_DEPLOYMENT_MODE not in {"saas", "standalone"}:
    raise ImproperlyConfigured("Set ERP_DEPLOYMENT_MODE to saas or standalone.")
ERP_STANDALONE_TENANT_ID = None
if ERP_DEPLOYMENT_MODE == "standalone":
    try:
        ERP_STANDALONE_TENANT_ID = UUID(os.environ["ERP_STANDALONE_TENANT_ID"])
    except (KeyError, ValueError):
        raise ImproperlyConfigured(
            "Standalone mode requires ERP_STANDALONE_TENANT_ID (UUID)."
        ) from None
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY is required outside development.")
    SECRET_KEY = "development-only-tessuvra-do-not-deploy"
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "foundation",
    "masters",
    "purchasing",
    "accounting",
    "sales",
    "drf_spectacular",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "foundation.middleware.SecuritySessionMiddleware",
    "foundation.middleware.TenantContextMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "erp.urls"
WSGI_APPLICATION = "erp.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "foundation" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "foundation.context_processors.admin_tenants",
            ]
        },
    }
]
database_url = os.getenv("DATABASE_URL", "")
if database_url:
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("DATABASE_URL must use PostgreSQL.")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "localhost",
            "PORT": parsed.port or 5432,
            "OPTIONS": {
                "connect_timeout": 5,
                **{k: v[0] for k, v in parse_qs(parsed.query).items() if k == "sslmode"},
            },
        }
    }
elif DEBUG and os.getenv("ERP_ALLOW_SQLITE") == "1":
    # Explicit convenience only. CI and the deployment use PostgreSQL.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / os.getenv("ERP_SQLITE_PATH", "development.sqlite3"),
        }
    }
else:
    raise ImproperlyConfigured("Set DATABASE_URL (or explicitly enable development SQLite).")
AUTH_USER_MODEL = "foundation.User"
AUTHENTICATION_BACKENDS = ["foundation.authentication.LimitedModelBackend"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SESSION_COOKIE_AGE = 8 * 60 * 60
ERP_SESSION_IDLE_SECONDS = 30 * 60
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
CSRF_FAILURE_VIEW = "foundation.csrf.failure"
CSRF_TRUSTED_ORIGINS = list(filter(None, os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",")))
SECURE_SSL_REDIRECT = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
DATA_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1000
SECURE_REFERRER_POLICY = "same-origin"
SECURE_HSTS_SECONDS = 0 if DEBUG else 3600
if os.getenv("ERP_TRUST_PROXY", "0") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
if not DEBUG:
    if not os.getenv("DJANGO_ALLOWED_HOSTS") or "*" in ALLOWED_HOSTS:
        raise ImproperlyConfigured(
            "Production requires explicit DJANGO_ALLOWED_HOSTS without wildcard *."
        )
    if len(SECRET_KEY) < 50:
        raise ImproperlyConfigured(
            "Use an independent DJANGO_SECRET_KEY of at least 50 characters."
        )
ERP_PUBLIC_ORIGIN = os.getenv("ERP_PUBLIC_ORIGIN", "").rstrip("/")
EMAIL_HOST = os.getenv("ERP_EMAIL_HOST", "")
EMAIL_HOST_USER = os.getenv("ERP_EMAIL_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("ERP_EMAIL_PASSWORD", "")
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.getenv("ERP_EMAIL_FROM", "")
PASSWORD_RESET_TIMEOUT = 30 * 60
if EMAIL_HOST:
    email_security = os.getenv("ERP_EMAIL_SECURITY", "tls")
    if email_security not in ({"tls", "ssl", "plain"} if DEBUG else {"tls", "ssl"}):
        raise ImproperlyConfigured("Set ERP_EMAIL_SECURITY to tls or ssl for SMTP.")
    EMAIL_USE_TLS = email_security == "tls"
    EMAIL_USE_SSL = email_security == "ssl"
    try:
        EMAIL_PORT = int(os.getenv("ERP_EMAIL_PORT") or (465 if EMAIL_USE_SSL else 587))
        validate_email(DEFAULT_FROM_EMAIL)
        URLValidator(schemes=["http", "https"] if DEBUG else ["https"])(ERP_PUBLIC_ORIGIN)
        origin = urlsplit(ERP_PUBLIC_ORIGIN)
        if (
            origin.username is not None
            or origin.path
            or "?" in ERP_PUBLIC_ORIGIN
            or "#" in ERP_PUBLIC_ORIGIN
            or not (1 <= EMAIL_PORT <= 65535)
        ):
            raise ValueError
        _origin_port = origin.port
    except (ValidationError, ValueError):
        raise ImproperlyConfigured(
            "SMTP needs ERP_EMAIL_FROM, a valid port and an origin in ERP_PUBLIC_ORIGIN."
        ) from None

REST_FRAMEWORK = {
    "NUM_PROXIES": 1 if os.getenv("ERP_TRUST_PROXY", "0") == "1" else 0,
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "EXCEPTION_HANDLER": "foundation.api.exception_handler",
    "DEFAULT_THROTTLE_RATES": {
        "login": "20/min",
        "security": "20/min",
        "invitation": "20/min",
        "password_reset": "12/min",
        "invitation_email": "12/min",
    },
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Tessuvra business API",
    "ENUM_NAME_OVERRIDES": {
        "FinanceAccountKindEnum": [
            ("asset", "Asset"),
            ("liability", "Liability"),
            ("equity", "Equity"),
            ("income", "Income"),
            ("expense", "Expense"),
        ],
        "ItemKindEnum": [("stock", "Stock item"), ("service", "Service")],
        "OpeningRowKindEnum": [("invoice", "Unpaid invoice"), ("credit", "Supplier credit")],
        "CustomerOpeningRowKindEnum": [
            ("invoice", "Unpaid invoice"),
            ("credit", "Customer credit"),
        ],
        "CompanyAccessRoleEnum": ["admin", "member"],
        "ConfigurationRevisionStatusEnum": ["draft", "published"],
        "CompanyPermissionEnum": "foundation.schema.PERMISSION_CHOICES",
        "SalesOrderStatusEnum": ["confirmed", "cancelled"],
        "PayableKindEnum": [
            ("bill", "Supplier bill"),
            ("credit", "Supplier credit note"),
            ("payment", "Supplier payment"),
            ("refund", "Supplier refund"),
            ("apply_credit", "Supplier credit application"),
            ("service_credit", "Supplier service credit"),
        ],
        "PayablePostKindEnum": [
            ("bill", "Supplier bill"),
            ("credit", "Supplier credit note"),
            ("payment", "Supplier payment"),
        ],
        "ReceivableKindEnum": [
            ("invoice", "Customer invoice"),
            ("collection", "Customer collection"),
            ("credit", "Customer credit note"),
            ("refund", "Customer refund"),
            ("apply_credit", "Customer credit application"),
            ("service_credit", "Customer service credit"),
        ],
        "JournalStatusEnum": [("draft", "Draft"), ("posted", "Posted"), ("cancelled", "Cancelled")],
        "RequisitionStatusEnum": [
            ("draft", "Draft"),
            ("submitted", "Awaiting approval"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("cancelled", "Cancelled"),
        ],
        "OrderStatusEnum": [("issued", "Issued"), ("cancelled", "Cancelled")],
        "StockMovementKindEnum": [
            ("receipt", "Receipt"),
            ("reversal", "Reversal"),
            ("stock_out", "Stock out"),
            ("stock_in", "Stock in"),
            ("undo_out", "Reversal out"),
            ("undo_in", "Reversal in"),
        ],
        "StockDocumentKindEnum": [
            ("transfer", "Warehouse transfer"),
            ("issue", "Stock issue"),
            ("supplier_return", "Supplier return"),
            ("customer_return", "Customer return"),
            ("opening", "Opening stock"),
            ("count", "Stock count adjustment"),
        ],
        "StockCorrectionKindEnum": [
            ("opening", "Opening stock"),
            ("count", "Stock count adjustment"),
        ],
        "StockCommandKindEnum": [
            ("transfer", "Warehouse transfer"),
            ("issue", "Stock issue"),
            ("supplier_return", "Supplier return"),
        ],
    },
    "VERSION": "1.0.0",
    "COMPONENT_SPLIT_REQUEST": True,
}
