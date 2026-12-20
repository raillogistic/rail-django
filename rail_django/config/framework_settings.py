"""
Base settings for projects using rail-django framework.
Users import * from this file in their project's settings.py.
"""

import copy
import json
import os
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from rail_django.config.defaults import ENVIRONMENT_DEFAULTS, LIBRARY_DEFAULTS, merge_settings

# Build paths inside the project like this: BASE_DIR / 'subdir'.
# This BASE_DIR is a placeholder; the project's settings.py will redefine it
# relative to itself, but we provide a stable fallback here.
BASE_DIR = Path(__file__).resolve().parents[2]

# SECURITY WARNING: keep the secret key used in production secret!
# Default fallback key - projects MUST override this or set env var.
DEFAULT_INSECURE_SECRET_KEY = "django-insecure-framework-default-key-change-me"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", DEFAULT_INSECURE_SECRET_KEY)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "False").lower() == "true"
ENVIRONMENT = os.environ.get("ENVIRONMENT", "").strip().lower()
IS_PRODUCTION_ENV = ENVIRONMENT in {"prod", "production"}
IS_TESTING = any(arg in sys.argv for arg in ("test", "pytest")) or "pytest" in sys.modules
_REQUIRE_PRODUCTION_SAFETY = IS_PRODUCTION_ENV or (not DEBUG and not IS_TESTING)

def _split_env_list(raw_value: str) -> list[str]:
    if not raw_value:
        return []
    return [item.strip() for item in raw_value.split(",") if item.strip()]


ALLOWED_HOSTS = _split_env_list(
    os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
)

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party apps
    "graphene_django",
    "django_filters",
    "corsheaders",
    # Framework apps
    "rail_django",
]


def _should_include_rail_test_apps() -> bool:
    argv_tokens = [str(arg).lower() for arg in sys.argv]
    argv0_name = Path(sys.argv[0]).name.lower() if sys.argv else ""
    is_test_run = any(arg in {"test", "pytest", "py.test"} for arg in argv_tokens)
    if not is_test_run and "pytest" not in argv0_name:
        return False
    repo_root = Path(__file__).resolve().parents[2]
    return (repo_root / "examples" / "test_app").is_dir() and (
        repo_root / "tests"
    ).is_dir()


if _should_include_rail_test_apps():
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    examples_path = repo_root / "examples"
    if examples_path.is_dir() and str(examples_path) not in sys.path:
        sys.path.insert(0, str(examples_path))
    for app_name in ("test_app", "tests"):
        if app_name not in INSTALLED_APPS:
            INSTALLED_APPS.append(app_name)
    MIGRATION_MODULES = {"test_app": None, "tests": None}

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "rail_django.security.middleware.context.SecurityContextMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "rail_django.middleware.performance.GraphQLPerformanceMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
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

# Database
# https://docs.djangoproject.com/en/5.0/ref/settings/#databases
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}


def _sqlite_json_valid(value):
    if value is None:
        return 0
    try:
        json.loads(value)
        return 1
    except (TypeError, ValueError):
        return 0


def _sqlite_json(value):
    if value is None:
        return None
    try:
        json.loads(value)
        return value
    except (TypeError, ValueError):
        return None


def _register_sqlite_functions(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    connection.connection.create_function("JSON", 1, _sqlite_json)
    connection.connection.create_function("JSON_VALID", 1, _sqlite_json_valid)


connection_created.connect(_register_sqlite_functions)

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "static/"
ROOT_URLCONF = "rail_django.urls"

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# GraphQL settings
GRAPHENE = {
    "MIDDLEWARE": [],
}
if DEBUG:
    GRAPHENE["MIDDLEWARE"].append("graphene_django.debug.DjangoDebugMiddleware")

# Schema management API defaults (can be overridden per project)
GRAPHQL_SCHEMA_API_AUTH_REQUIRED = True

# CORS settings
CORS_ALLOW_ALL_ORIGINS = (
    os.environ.get("CORS_ALLOW_ALL_ORIGINS", "False").lower() == "true"
)
CORS_ALLOWED_ORIGINS = _split_env_list(os.environ.get("CORS_ALLOWED_ORIGINS", ""))


def _validate_production_safety() -> None:
    """Fail fast on insecure defaults when running in production mode."""
    if not _REQUIRE_PRODUCTION_SAFETY:
        return
    if IS_PRODUCTION_ENV and DEBUG:
        raise ImproperlyConfigured("DJANGO_DEBUG must be False in production.")
    if SECRET_KEY == DEFAULT_INSECURE_SECRET_KEY:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong secret in production."
        )
    if CORS_ALLOW_ALL_ORIGINS:
        raise ImproperlyConfigured(
            "CORS_ALLOW_ALL_ORIGINS cannot be enabled in production."
        )


_validate_production_safety()

# Load library defaults into Django settings (merge production defaults when not DEBUG/testing)
RAIL_DJANGO_GRAPHQL = copy.deepcopy(LIBRARY_DEFAULTS)
if _REQUIRE_PRODUCTION_SAFETY:
    RAIL_DJANGO_GRAPHQL = merge_settings(
        RAIL_DJANGO_GRAPHQL,
        copy.deepcopy(ENVIRONMENT_DEFAULTS.get("production", {})),
    )
if DEBUG or (IS_TESTING and not IS_PRODUCTION_ENV):
    RAIL_DJANGO_GRAPHQL.setdefault("schema_settings", {})["enable_introspection"] = True

# Metadata deploy version configuration
RAIL_METADATA_DEPLOY_VERSION = {
    "mode": os.environ.get("RAIL_METADATA_DEPLOY_VERSION_MODE", "command"),
    "key": os.environ.get("RAIL_METADATA_DEPLOY_VERSION_KEY", "default"),
}

# Environment overrides for limits
if os.environ.get("RAIL_MAX_FILTER_DEPTH"):
    try:
        RAIL_DJANGO_GRAPHQL.setdefault("filtering_settings", {})[
            "max_filter_depth"
        ] = int(os.environ["RAIL_MAX_FILTER_DEPTH"])
    except (TypeError, ValueError):
        pass

if DEBUG:
    RAIL_DJANGO_GRAPHQL.setdefault("security_settings", {})[
        "enable_query_depth_limiting"
    ] = False
APPEND_SLASH = True

# Audit logging defaults
AUDIT_STORE_IN_DATABASE = True

# Security Event Bus
SECURITY_EVENT_ASYNC = not IS_TESTING  # Keep async at runtime; avoid SQLite table locks from daemon thread in tests
SECURITY_METRICS_ENABLED = False  # Enable Prometheus metrics sink

# Audit Storage
AUDIT_STORE_IN_FILE = True
AUDIT_FILE_LOGGER_NAME = "audit"
AUDIT_WEBHOOK_URL = None  # e.g., "https://siem.example.com/webhook"
AUDIT_RETENTION_DAYS = 90

# Control Center media export defaults
MEDIA_EXPORT_MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2GB
MEDIA_EXPORT_RETENTION_HOURS = 24
MEDIA_EXPORT_POLL_INTERVAL_SECONDS = 2

# Control Center capacity dashboard defaults
CAPACITY_STORAGE_COST_PER_GB_MONTH = 0.10
CAPACITY_SCAN_MAX_FILES = 50000

# Redaction
AUDIT_REDACTION_FIELDS = [
    "password", "token", "secret", "key", "credential",
    "authorization", "ssn", "credit_card", "cvv",
]
AUDIT_REDACTION_MASK = "***REDACTED***"

# Anomaly Detection (requires Redis)
SECURITY_REDIS_URL = None  # e.g., "redis://localhost:6379/0"
SECURITY_REDIS_PREFIX = "rail:security:"
SECURITY_ANOMALY_THRESHOLDS = {
    "login_failure_per_ip": 10,
    "login_failure_per_user": 5,
    "login_failure_window": 300,  # seconds
    "rate_limit_per_ip": 100,
    "rate_limit_window": 60,
    "auto_block_enabled": True,
    "block_duration": 3600,  # seconds
}
