# Security Guide

This document explains security features and how to configure them.

## Authentication

Rail Django supports JWT authentication. Tokens can be passed via the
`Authorization: Bearer <jwt>` header or via cookies if enabled.

Key settings:

```python
JWT_SECRET_KEY = "<secret>"  # defaults to SECRET_KEY
JWT_ACCESS_TOKEN_LIFETIME = 3600
JWT_REFRESH_TOKEN_LIFETIME = 86400
JWT_AUTH_COOKIE = "jwt"
JWT_REFRESH_COOKIE = "refresh_token"
JWT_ALLOW_COOKIE_AUTH = True
JWT_ENFORCE_CSRF = True
CSRF_COOKIE_NAME = "csrftoken"
```

Auth mutations (if enabled): `login`, `refresh_token`, `logout`, `register`.

Refresh tokens can be rotated and protected against reuse:

```python
JWT_ROTATE_REFRESH_TOKENS = True
JWT_REFRESH_REUSE_DETECTION = True
JWT_REFRESH_TOKEN_CACHE = "default"  # defaults to RAIL_DJANGO_SHARED_CACHE
JWT_REFRESH_GRACE_SECONDS = 30
RAIL_DJANGO_SHARED_CACHE = "default"  # cache shared by every web worker
```

Cookie policies can be set globally (`JWT_COOKIE_*`) or per cookie
(`JWT_AUTH_COOKIE_*`, `JWT_REFRESH_COOKIE_*`).

## Authorization

Authorization uses a hybrid RBAC system:

- Role definitions live in code (`rail_django.security.rbac.role_manager`).
- Assignments use Django `Group` records.
- The permission manager also checks GraphQLMeta guards (per model).
- Installed apps can define role definitions in `meta.yaml` (or `meta.json`)
  under a top-level `roles` key (additive with code-defined roles).

Auto-generated model queries enforce Django model permissions by default. The
required permission is built as `<app_label>.<codename>_<model>` with the
codename defaulting to `view`. Auto-generated CRUD mutations enforce
`add`/`change`/`delete` permissions by default. Configure `query_settings` or
`mutation_settings` to change or disable the default checks, or define
GraphQLMeta access guards per model.

Use GraphQLMeta to guard operations per model and to hide fields. See the
[GraphQLMeta guide](meta.md) for configuration examples and field-level rules.

### ABAC and hybrid authorization

RBAC can be combined with ABAC through the hybrid permission engine.
Enable and tune this behavior with `security_settings`:

```python
RAIL_DJANGO_GRAPHQL = {
    "security_settings": {
        "enable_abac": True,
        "hybrid_strategy": "rbac_then_abac",
        "abac_default_effect": "deny",
        "abac_cache_ttl_seconds": 60,
        "abac_audit_decisions": False,
    }
}
```

Available `hybrid_strategy` values:

- `rbac_and_abac`
- `rbac_or_abac`
- `abac_override`
- `rbac_then_abac`
- `most_restrictive`

You can define model-scoped ABAC policies in `GraphQLMeta.abac_policies`.
See [ABAC system](../library/security/abac.md) for full examples.

`abac_default_effect` applies when ABAC is enabled but no ABAC policy matches.
Use `deny` to fail closed, or `allow` to keep the RBAC result.

### Role definitions in `meta.yaml`

Place a `meta.yaml` file in the root of a Django app and define roles under
`roles` (the loader still supports `meta.json` for backward compatibility).
The loader scans installed apps at startup and registers each role with
`role_manager`. It does not override existing role definitions (for example,
system roles or GraphQLMeta roles with the same name).

Example (`apps/store/meta.yaml`):

```yaml
roles:
  catalog_viewer:
    description: Read-only access to the catalog.
    role_type: functional
    permissions:
      - store.view_product
      - store.view_category
  catalog_editor:
    description: Create and update catalog entries.
    role_type: business
    permissions:
      - store.view_product
      - store.add_product
      - store.change_product
    parent_roles:
      - catalog_viewer
  catalog_admin:
    description: Full control over catalog data.
    role_type: system
    permissions:
      - store.*
    parent_roles:
      - catalog_editor
    is_system_role: true
    max_users: 5
models: {}
```

Notes:
- `role_type` supports `system`, `business`, and `functional` (default: `business`).
- Omit or leave `roles` empty if the app does not define roles.

## Policy engine

The access policy engine adds explicit allow/deny rules with precedence. Policies
are evaluated by priority (higher wins); ties resolve to deny. When a policy
matches, it overrides RBAC and field rules.

Example policy:

```python
from rail_django.security import AccessPolicy, PolicyEffect, policy_manager

policy_manager.register_policy(
    AccessPolicy(
        name="deny_tokens_for_contractors",
        effect=PolicyEffect.DENY,
        priority=50,
        roles=["contractor"],
        fields=["*token*"],
        operations=["read"],
        reason="Token values are not exposed to contractors.",
    )
)
```

## Permission caching

RBAC-only permission checks are cached per user/context. Hybrid ABAC checks
bypass the RBAC cache because ABAC can depend on request and runtime
attributes. Invalidation happens on group/role membership changes. Tune
behavior with:

```python
RAIL_DJANGO_GRAPHQL = {
    "security_settings": {
        "enable_permission_cache": True,
        "permission_cache_ttl_seconds": 300,
    }
}
```

## Field permissions

`rail_django.security.field_permissions` can hide or mask sensitive fields based
on roles, permissions, ownership, and policy overrides. Sensitive names like
`password` or `token` are masked by default.

Enable the GraphQL middleware that enforces field visibility and input writes:

```python
RAIL_DJANGO_GRAPHQL = {
    "middleware_settings": {
        "enable_field_permission_middleware": True,
    },
    "security_settings": {
        "field_permission_input_mode": "reject",  # or "strip"
    },
}
```

Input enforcement traverses nested mutation payloads (including `nested_*` inputs
and `create`/`update`/`set` structures) and applies related-model field rules.

### Classification tags

You can tag fields or models with classifications (for example, `pii`, `financial`) and
apply policies once per tag:

```python
from rail_django.core.meta import GraphQLMeta

class Customer(models.Model):
    email = models.EmailField()
    salary = models.DecimalField(max_digits=10, decimal_places=2)

    class GraphQLMeta(GraphQLMeta):
        classifications = GraphQLMeta.Classification(
            model=["pii"],
            fields={"salary": ["financial"]},
        )
```

Register policies per classification:

```python
from rail_django.security import AccessPolicy, PolicyEffect, policy_manager

policy_manager.register_classification_bundle(
    "pii",
    [
        AccessPolicy(
            name="mask_pii_for_non_admins",
            effect=PolicyEffect.ALLOW,
            priority=20,
            roles=["admin", "superadmin"],
            visibility="visible",
        ),
        AccessPolicy(
            name="mask_pii_default",
            effect=PolicyEffect.ALLOW,
            priority=10,
            visibility="masked",
            mask_value="***REDACTED***",
        ),
    ],
)
```

## Explain API and auditing

Use the permission explain query to debug decisions:

```graphql
query {
  explainPermission(permission: "project.update_own", modelName: "test_app.Project", objectId: "123") {
    allowed
    reason
    policyDecision { name effect priority reason }
    policyMatches { name effect }
  }
}
```

When permission audit logging is enabled, decisions are emitted via
`rail_django.extensions.audit` with context and policy metadata.

Enable permission auditing with:

```python
RAIL_DJANGO_GRAPHQL = {
    "security_settings": {
        "enable_permission_audit": True,
        "permission_audit_log_all": False,
        "permission_audit_log_denies": True,
    }
}
```

## Input validation

`rail_django.security.validation` provides a unified validation pipeline
that sanitizes strings, applies allowlisted HTML rules, and flags high-risk
patterns. You can wrap resolvers with `@validate_input` or use
`InputValidator.validate_payload` directly.

Auto-generated CRUD, bulk, and method mutations also call
`InputValidator.validate_and_sanitize` and run `model.full_clean()` before save,
so model validators and `clean()` hooks are enforced.

Recommended configuration:

```python
RAIL_DJANGO_GRAPHQL = {
    "security_settings": {
        "enable_input_validation": True,
        "enable_sql_injection_protection": True,
        "enable_xss_protection": True,
        "input_allow_html": False,
        "input_allowed_html_tags": ["p", "br", "strong", "em", "u", "ul", "li"],
        "input_allowed_html_attributes": {"*": ["class"], "a": ["href", "title"]},
        "input_max_string_length": 10000,
        "input_truncate_long_strings": False,
        "input_failure_severity": "high",
        "input_pattern_scan_limit": 10000,
    }
}
```

`input_failure_severity` accepts `low`, `medium`, `high`, or `critical` to control
which issues fail the request.

## Reporting datasets

Reporting dataset queries enforce field allowlists and default filters:

- `mode = "records"` respects `metadata.record_fields` (or `metadata.fields`) as
  the explicit allowlist for record selection.
- When `allow_ad_hoc` is false, record fields are restricted to dataset
  dimensions/metrics plus `metadata.allowed_fields`.
- When `allow_ad_hoc` is true and `metadata.allowed_fields` is empty, any valid
  model field is allowed; otherwise, record fields remain allowlisted.
- `default_filters` are always merged into dataset previews and `run_query`
  executions and cannot be bypassed by user specs.

## Persisted queries

Persisted queries can be enforced with an allowlist to reduce the attack
surface for arbitrary query text:

```python
RAIL_DJANGO_GRAPHQL = {
    "persisted_query_settings": {
        "enabled": True,
        "enforce_allowlist": True,
        "allowlist": {
            "<sha256>": "query { me { id } }",
        },
    }
}
```

When `enforce_allowlist` is false, allowlist entries are treated as pre-registered
queries and unknown hashes return `PERSISTED_QUERY_NOT_FOUND` so clients can
register them when `allow_unregistered` is enabled.

## Query-specific audit and limits

You can scope audit logging and query guardrails to named queries instead of
applying them to every read operation.

```python
GRAPHQL_ENABLE_AUDIT_LOGGING = True
AUDIT_STORE_IN_DATABASE = True

RAIL_DJANGO_GRAPHQL = {
    "security_settings": {
        # Mutations are always audited. Queries are audited only when the root
        # field name or GraphQL operation name appears here.
        "audited_query_fields": ["me", "CustomerSearch"],
        # Optional: run the depth and size limits only for these root query field
        # names or operation names. Empty means every operation.
        "limited_query_fields": ["me", "CustomerSearch"],
    }
}
```

If both lists are empty, Rail Django audits mutations only, and applies the query
limits to every operation.

## Rate limiting

Rate limiting is centralized in `rail_django.rate_limiting` and applied in:

- Django middleware: `GraphQLRateLimitMiddleware` for GraphQL requests
- Graphene middleware: root operation checks for GraphQL requests
- Schema REST API endpoints

Configure it with `RAIL_DJANGO_RATE_LIMITING`:

```python
RAIL_DJANGO_RATE_LIMITING = {
    "enabled": True,
    "contexts": {
        "graphql": {
            "enabled": True,
            "rules": [
                {"name": "user_minute", "scope": "user_or_ip", "limit": 600, "window_seconds": 60},
                {"name": "user_hour", "scope": "user_or_ip", "limit": 36000, "window_seconds": 3600},
                {"name": "ip_hour_backstop", "scope": "ip", "limit": 500000, "window_seconds": 3600},
            ],
        },
        "graphql_login": {
            "enabled": True,
            "rules": [
                {"name": "login_ip", "scope": "ip", "limit": 60, "window_seconds": 900},
            ],
        },
        "schema_api": {
            "enabled": True,
            "rules": [
                {"name": "schema_api_minute", "scope": "user_or_ip", "limit": 120, "window_seconds": 60},
            ],
        },
    },
}
```

Notes:

- Scopes: `user`, `ip`, `user_or_ip`, `user_ip`, `global`.
- GraphQL limits are enforced once per request (root field), not per field.
- The limiter uses Django cache; configure a shared backend in production.
- The project template also applies Nginx `limit_req` rules so edge rate
  limiting rejects bursts before they reach Django. Keep the framework limiter
  enabled for user-aware and login-aware limits.
- Legacy settings are still supported when `RAIL_DJANGO_RATE_LIMITING` is unset
  (`security_settings.enable_rate_limiting`, `rate_limit_requests_per_minute`,
  `rate_limit_requests_per_hour`, `GRAPHQL_REQUESTS_LIMIT`,
  `AUTH_LOGIN_ATTEMPTS_LIMIT`, and `GRAPHQL_SCHEMA_API_RATE_LIMIT`).

## Introspection and GraphiQL

Introspection cache entries are scoped to the schema version, exact query,
variables, selected operation and authenticated user. Authorization is checked
before a cache lookup. A `__type` response must never be reused for another
selection or type name.

Production should disable introspection and GraphiQL:

```python
RAIL_DJANGO_GRAPHQL = {
    "schema_settings": {
        "enable_introspection": False,
        "enable_graphiql": False,
    }
}
```

If you need GraphiQL in production, keep it behind superuser auth and
optionally restrict hosts:

```python
RAIL_DJANGO_GRAPHQL_SCHEMAS = {
    "graphiql": {
        "schema_settings": {
            "enable_graphiql": True,
            "enable_introspection": True,
            "authentication_required": True,
            "graphiql_superuser_only": True,
            "graphiql_allowed_hosts": [],
        }
    }
}
```

The `DjangoDebug` field is only exposed when `DEBUG=True`.

When introspection is disabled, `security_settings.introspection_roles`
allows specific roles (or superusers) to access it. Authentication is enforced
at the middleware layer when `schema_settings.authentication_required = True`.

## CORS and CSRF

The library uses `django-cors-headers` when configured. Do not leave
`CORS_ALLOW_ALL_ORIGINS = True` in production. If you use cookie auth, do not
`csrf_exempt` sensitive endpoints. Cookie-based JWT auth enforces CSRF by
default outside DEBUG (`JWT_ENFORCE_CSRF`).

Rail Django also exposes a default CSRF bootstrap endpoint at `/csrf/`. The
endpoint returns JSON with a `csrfToken` field and sets the CSRF cookie so SPA
clients can prime cookie-based auth flows before making GraphQL requests.

## Audit logging

Audit events are emitted by `rail_django.extensions.audit`. Configure:

```python
GRAPHQL_ENABLE_AUDIT_LOGGING = True
AUDIT_STORE_IN_DATABASE = True
AUDIT_STORE_IN_FILE = True
AUDIT_WEBHOOK_URL = None
AUDIT_REDACTION_FIELDS = ["password", "token", "secret"]
AUDIT_REDACTION_MASK = "***REDACTED***"
AUDIT_REDACT_ERROR_MESSAGES = True
AUDIT_RETENTION_DAYS = 90
AUDIT_RETENTION_RUN_INTERVAL = 3600
AUDIT_RETENTION_HOOK = None  # Optional dotted path or callable
```

`AUDIT_STORE_IN_DATABASE` defaults to `True`. With audit logging enabled, Rail
Django stores all mutation audit events in the configured sinks. Query audit
events are stored only for the query names listed in
`security_settings.audited_query_fields`.

## Webhooks

Model webhooks can include sensitive fields, so prefer explicit allowlists and
redaction:

```python
RAIL_DJANGO_GRAPHQL = {
    "webhook_settings": {
        "enabled": True,
        "endpoints": [
            {
                "name": "orders",
                "url": "https://example.com/webhooks/orders",
                "include_models": ["shop.Order"],
                "signing_secret": "rotate-this",
            },
        ],
        "include_fields": {"shop.order": ["id", "status", "total"]},
        "redact_fields": ["email", "token"],
    }
}
```

When a signing secret is configured, each request includes an HMAC SHA256
signature in the `X-Rail-Signature` header.

If you use `auth_token_path` to fetch tokens, treat auth secrets and tokens as
sensitive data and rotate them regularly.

## Generic table authorization

Table v3 permissions are restricted by the model's operation guards, including
bulk edits, previews, deletion and export. Bootstrap checks current list access
before returning cached metadata. Row queries apply a custom `list` resolver
before counting and pagination. Models with a custom list resolver do not reuse
table row or bootstrap caches, so changes to membership-based scopes take effect
on the next request.

## Recommended Django security settings

See `rail_django.security_config.SecurityConfig.get_recommended_django_settings()`
for a hardened baseline (HSTS, secure cookies, strict CSRF).
