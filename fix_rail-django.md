# `rail-django` Comprehensive Remediation Plan (`fix_rail-django.md`)

This plan addresses **every security vulnerability, runtime bug, performance bottleneck, query optimization opportunity, and architectural gap** identified in the `rail-django` audit.

Work is structured into **7 dependency-ordered phases** (Phase 0 through Phase 6) so shared security/scoping primitives are built once and reused everywhere—eliminating duplicate helpers, inconsistent guard semantics, and regressions.

---

## Non-Negotiable Implementation Principles

1. **Build shared primitives first (Phase 0):** Never patch the same defect in 6 places with 6 ad-hoc implementations. Consolidate client IP extraction, outbound SSRF validation, tenant+visibility queryset scoping, spreadsheet formula sanitization, and thread-safe `GraphQLMeta` lookup first.
2. **Fail closed on security errors:** Operation guards, ABAC operators, multitenancy isolation modes, GraphQL complexity analyzers, and cache/revocation checks must deny on unhandled errors or unimplemented modes rather than falling back to allow.
3. **Zero N+1 regressions when tightening authorization:** Adding permission/tenant checks to forward FK/O2O, reverse O2O, and prefetched relations must preserve Django's `select_related` / `prefetch_related` caches.
4. **Backward compatibility & explicit rollout flags:** Breaking security tightenings (e.g., `SqlDataSourceAdapter` allowlist, GraphQL complexity enabled by default, `isolation_mode="schema"` rejection) must document clear settings/migration paths and clear error messages.
5. **Test-first regression coverage:** Every work package adds targeted unit/integration regression tests under `tests/unit/` and `tests/integration/` and passes both `rail-django` checks and downstream `achat_backend` verification.

---

## Phase 0 — Foundational Shared Primitives & Packaging Fixes

Build core reusable helpers before touching downstream subsystems.

### WP-0.1: Canonical Client IP & Outbound SSRF Guard (`utils/network.py`)
- **Targets:**
  - [network.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/utils/network.py#L1-L48)
  - Callers to migrate:
    - [attributes.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/abac/attributes.py#L190-L198)
    - [rate_limiting.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/rate_limiting.py#L171-L192)
    - [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/graphql/views/utils.py#L133-L158)
    - [context.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/context.py#L62-L93)
    - [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/middleware/auth/utils.py#L18-L49)
    - [security.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/security.py#L40-L63)
    - [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/auth.py#L66-L77)
- **Changes:**
  1. Add `get_client_ip(request, trusted_proxies=None) -> str` in `utils/network.py`:
     - Default `trusted_proxies` from `settings.RAIL_DJANGO_TRUSTED_PROXIES` (or `[]`).
     - Read `remote_addr = request.META.get("REMOTE_ADDR", "").strip()`.
     - If `remote_addr` is not in `trusted_proxies`, return `remote_addr or "unknown"` (never read `X-Forwarded-For` or `X-Real-IP`).
     - If `remote_addr` IS a trusted proxy, parse `HTTP_X_FORWARDED_FOR` into stripped entries and walk **right-to-left**, skipping entries matching `is_trusted_proxy(hop, trusted_proxies)`, returning the first non-trusted valid IP (falling back to leftmost valid IP only if all hops are trusted, or `remote_addr`).
     - Remove untrusted `HTTP_X_REAL_IP` fallback across all 4 callers.
  2. Replace all 7 duplicated IP extraction implementations (including `EnvironmentAttributeProvider._get_client_ip`) with `get_client_ip(...)`.
  3. Add `validate_outbound_url(url: str, *, allow_http: bool = False, allowed_hosts: Iterable[str] | None = None, block_private_ips: bool = True) -> tuple[str, list[str]]` in `utils/network.py`:
     - Parse URL with `urllib.parse.urlsplit`; require `scheme in ("https",)` (or `("http", "https")` only when `allow_http=True`).
     - Reject credentials in URL (`parsed.username`/`parsed.password`), empty hostnames, and hosts outside `allowed_hosts` (if provided).
     - Resolve DNS via `socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)` and verify every resolved IP has `ip.is_global` (rejecting loopback, RFC1918 private, link-local/`169.254.169.254`, multicast, reserved, unspecified, and IPv4-mapped IPv6 private addresses).
     - Provide a helper `safe_http_request(...)` / validated `requests.Session` adapter that pins the resolved IP (preventing DNS rebinding) and sets `allow_redirects=False` (or manually re-validates every 30x redirect hop up to a small max).
- **Tests:** `tests/unit/test_network_security.py` — XFF leftmost forgery behind trusted proxy, untrusted direct caller with XFF, multi-proxy chains, IPv4/IPv6 CIDR proxies, private/link-local/IPv4-mapped-IPv6 SSRF rejection, redirect blocking.

### WP-0.2: Unified Tenant + Visibility Queryset Scoping (`generators/related_access.py`)
- **Targets:**
  - [related_access.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/related_access.py#L1-L180)
- **Changes:**
  1. Introduce `TENANT_SCOPED_HINT = "rail_tenant_scoped"` alongside `SCOPED_HINT = "rail_scoped"`.
  2. Update `scope_to_visible(queryset, info, model, *, schema_name: str = "default", operation: str = "list", apply_tenant: bool = True)`:
     - Apply `TenantApplicator(schema_name).apply_tenant_scope(...)` when `apply_tenant=True` and `TENANT_SCOPED_HINT` is not set on `queryset._hints`, then mark `TENANT_SCOPED_HINT`.
     - Apply `graphql_meta.apply_custom_resolver("list", ...)` when present and `SCOPED_HINT` is not set, then mark `SCOPED_HINT`.
  3. Update `scoped_prefetch_queryset(info, model, *, schema_name: str = "default", operation: str = "read")`:
     - Run `ensure_list_access(info, model, schema_name)` (so unauthorized prefetches fail fast or return `model._default_manager.none()` cleanly if field-level errors should be isolated—define explicit behavior matching resolver).
     - Start from `model._default_manager.all()` (never `.objects`).
     - Apply both tenant scoping AND custom `list` resolver whenever either is active, tagging both `TENANT_SCOPED_HINT` and `SCOPED_HINT`.
     - Return `None` only when neither multitenancy nor custom `list` resolver applies.
  4. Update `related_scope(...)` so when BOTH `SCOPED_HINT` and `TENANT_SCOPED_HINT` are already present on a prefetched queryset, it returns the queryset **without calling `.filter(...)`** (preserving `_result_cache` and eliminating the N+1!).
  5. Add `get_visible_queryset(info, model, *, schema_name: str = "default", operation: str = "list")` for reuse across `table/`, `templating/`, `excel/`, `importing/`, `form/`, `metadata/`, `exporting/`, `grouping/`, and `filters/`.
- **Tests:** `tests/integration/test_unified_scoping_and_prefetch.py` — verify tenant + custom `list` resolver + `prefetch_related` executes in 2 queries (zero N+1) and excludes foreign-tenant / out-of-scope rows.

### WP-0.3: Thread-Safe `GraphQLMeta` MRO Fix, `config_proxy` Safety & Shared Formula Sanitizer
- **Targets:**
  - [graphql_meta.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/meta/graphql_meta.py#L382-L395)
  - [config_proxy.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/config_proxy.py#L24-L86), [config_proxy.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/config_proxy.py#L173-L296)
  - [sanitization.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/utils/sanitization.py)
  - [pyproject.toml](file:///c:/Users/khale/Projects/libraries/rail-django/pyproject.toml#L27-L44)
  - `rail_django/scaffolding/app_template/apps.py` -> `apps.py-tpl`
- **Changes:**
  1. **`get_model_graphql_meta`:** Replace `if not hasattr(model_class, "_graphql_meta_instance"):` with `"_graphql_meta_instance" not in model_class.__dict__` guarded by a module-level `threading.RLock()` (double-checked locking) so subclasses never inherit a parent's `GraphQLMeta` and concurrent first calls never double-register rules.
  2. **`config_proxy.py`:**
     - Add `_MISSING = object()` sentinel in `_get_nested_value` so explicit `None` schema overrides are respected instead of falling back to defaults.
     - Guard `_SETTINGS_CACHE` and `_RUNTIME_SCHEMA_SETTINGS` reads/writes/clears with a `threading.RLock()`.
     - Deep-copy mutable dict/list values returned from `SettingsProxy.get()` (or cache immutable copies) so callers cannot mutate global `LIBRARY_DEFAULTS`; deep-merge section dicts across tiers when fetching a whole settings section.
  3. **Shared formula sanitizer:** Add `sanitize_spreadsheet_value(value: Any) -> Any` in `rail_django/utils/sanitization.py` (prefixing strings whose `.lstrip()` starts with `=`, `+`, `-`, `@`, `\t`, `\r` with `'`, handling leading whitespace/control chars). Export for reuse by `exporting/`, `reporting/`, `excel/`, and `importing/`.
  4. **Packaging:** Add `"packaging>=23.0"` to `pyproject.toml` `dependencies`; rename `rail_django/scaffolding/app_template/apps.py` to `apps.py-tpl` (updating `rail_admin.py` template handling if needed) so `python -m compileall rail_django` exits `0`.
- **Tests:** `tests/unit/test_core_primitives.py` — model subclass `GraphQLMeta` isolation & thread-safety, `config_proxy` `None` override + mutation isolation, formula sanitizer edge cases.

---

## Phase 1 — Core GraphQL Access Control, Auth, MFA, RBAC/ABAC & DoS Hardening (P0 Security)

### WP-1.1: Forward FK/O2O, Reverse O2O, Related `filters` JSON & Grouping/Relay/Subscription Access Control
- **Targets:**
  - [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L140-L194), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L289-L386), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L468-L508), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L626-L879)
  - [grouping.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/grouping.py#L35-L59), [grouping.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/grouping.py#L132-L256)
  - [list.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/list.py#L182-L198)
  - [ordering.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/ordering.py#L15), [ordering.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/ordering.py#L60-L133)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/base.py#L164-L203)
- **Changes:**
  1. **Forward FK/O2O & Reverse O2O resolvers (`objects.py`):**
     - Attach scoped resolvers to `ForeignKey`, `OneToOneField`, and reverse `OneToOneRel`.
     - Check `ensure_list_access` / `enforce_view_permission(..., "retrieve")` (memoized per `(model, request)`).
     - For a loaded related object (from `select_related` cache or lazy load), verify tenant match (`ensure_tenant_access` / `filter_result_for_tenant`), `graphql_meta.ensure_operation_access("retrieve", info=info, instance=obj)`, and if a custom `retrieve`/`list` resolver exists on `related_model`, verify membership via a request-scoped batched visibility set (avoiding N+1) or scoped `Prefetch`/`filter(pk=obj.pk).exists()` fallback. Return `None` (or raise on denied model permission) when hidden.
  2. **Related-field `filters` JSON (`objects.py:350, 500, 626, 744, 871`):**
     - Enforce `check_paths_readable(user, related_model, filters)` and `filter_set.is_valid()` (raising `GraphQLError` or returning empty on invalid filters).
     - Cache `ModelFilterGenerator(schema_name=self.schema_name).generate_filter_set(related_model)` per `(schema_name, related_model)` instead of instantiating per row with default `"default"`.
     - Ensure `filters` is never silently ignored when `enable_dataloader=True`.
  3. **`rowPermissions` fail-closed (`objects.py:152-173`):** Fail closed (`can_update=False, can_delete=False`) on error instead of failing open.
  4. **Grouping (`grouping.py`):**
     - Scope FK label `in_bulk(related_ids)` via `get_visible_queryset(info, related_model, schema_name=self.schema_name)`.
     - Reject reverse `ManyToOneRel`/`ManyToManyRel` in `group_by` validation; honor `include` argument or explicitly remove unsupported `include` arg.
  5. **Relay (`list.py:182-198`):** Apply custom `list` resolver, filter readability checks, and field masks in Relay mode.
  6. **Ordering (`ordering.py`):**
     - Replace `DEFAULT_ORDERING_FALLBACK = ["-id"]` with `f"-{model._meta.pk.name}"`.
     - Reject `order_by: ["?"]` unless explicitly allowed; cap relation hop depth (e.g., `max_ordering_depth=2`) and block to-many relation ordering by default when `GraphQLMeta.ordering.allowed` is unconfigured.
     - Fix property ordering NULL sort (`safe_prop_value`): keep NULLs last for both ascending and descending order.
  7. **`SavedFilter` (`queries/base.py:177-203`):**
     - Scope `SavedFilter` by `tenant_id` (when multitenancy enabled) and match `model._meta.label_lower` (with backward-compatible migration/fallback for `model.__name__`).
     - Make `use_count`/`last_used_at` SQL `UPDATE` opt-in (`query_settings.track_saved_filter_usage = False` by default or deferred/async) so read-only queries work on read replicas.
- **Tests:** `tests/integration/test_relation_and_query_security.py`.

### WP-1.2: Filter Traversal Scoping & Field-Permission Enforcement
- **Targets:**
  - [field_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/field_applicator.py#L20-L120), [field_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/field_applicator.py#L219-L294)
  - [relation_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/relation_applicator.py#L126-L326)
  - [aggregation_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/aggregation_applicator.py#L122-L145)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/base.py#L148-L245)
  - [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/field_permissions/utils.py#L552-L668)
  - [security.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/security.py#L76-L92)
- **Changes:**
  1. Replace every `related_model._base_manager.all()` in `_build_relation_q`, `relation_aggregate`, `_build_subquery_filter_q`, `_build_exists_filter_q`, and `_build_conditional_aggregation_q` with `get_visible_queryset(info, related_model, schema_name=self.schema_name, operation="list")` (enforcing `ensure_list_access`, `_default_manager`, tenant scoping, and custom `list` resolver).
  2. In `_build_field_q` (`field_applicator.py:55-120`), validate `_is_filter_field_allowed(model, base_field_name)` and `_require_allowed_relation` **before** branching to `_rel`, `_some`, `_every`, `_none`, `_agg`, `_cond_agg`, `_count`, `ArrayField`, `@property`, `_date_trunc`, and `_date_extract`; also route `_build_date_trunc_filter_q` and `_build_date_extract_filter_q` through `_resolve_filter_path` so excluded/forbidden paths cannot bypass validation.
  3. Update `is_path_readable` / `check_where_readable` (`field_permissions/utils.py:552-668`) to also verify model-level view/list access on every traversed related model.
  4. Filter configured `GraphQLMeta.filtering.quick` fields (`applicator/base.py:234-236`) through `is_path_readable(user, model, field)`.
  5. Fix `_rel` to-many detection (`field_applicator.py:49-64`): strip `_rel` suffix before calling `_is_to_many(model, base_name)` so to-many `_rel` filters use `Exists()` / `.distinct()` and never duplicate parent rows.
  6. Fix `_cond_agg` annotation name collisions (`aggregation_applicator.py:133`): include `target_field` + deterministic short hash of the filter clause in the annotation alias.
  7. Strengthen `validate_regex_pattern` (`filters/security.py:76-92`): replace the 6-string denylist with structural catastrophic-backtracking detection (nested quantifiers `(...[+*?]){...}`, overlapping alternations under quantifiers, backreferences, and strict max length).
- **Tests:** `tests/integration/test_filter_security_and_correctness.py`.

### WP-1.3: Method, Nested & Bulk Mutation Security and Bug Fixes
- **Targets:**
  - [methods.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/mutations/methods.py#L247-L271), [methods.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/mutations/methods.py#L485-L508)
  - [permissions.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/pipeline/steps/permissions.py#L44-L71)
  - [lookup.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/pipeline/steps/lookup.py#L69), [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/pipeline/utils.py#L41), [builder.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/pipeline/builder.py#L174-L211)
  - [handler.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/nested/handler.py#L486-L731), [create.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/nested/create.py#L77-L139), [update.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/nested/update.py#L61-L119)
  - [limits.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/mutations/limits.py#L22-L48)
  - [bulk.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/mutations/bulk.py#L71-L345), [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/mutations/utils.py#L347-L390)
  - [decorators.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/decorators.py#L230-L244), [decorators.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/decorators.py#L491-L513), [mutation_permissions.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/mutation_permissions.py#L222-L231)
- **Changes:**
  1. **Method mutations:** Call `self._enforce_model_permission(info, model, guard_operation, graphql_meta)` and ABAC check in both `convert_method_to_mutation` and `generate_method_mutation`. Add `roles`/`access_resolver`/`match` support to `@action_form` for parity with `@mutation`/`@confirm_action`. Align `evaluate_mutation_access` default/docstring.
  2. **`ModelPermissionStep`:** Skip Django codename check when `graphql_meta._operation_guards` defines `operation` or `"*"` (matching `related_access.py` and `MutationGenerator`).
  3. **Pipeline fixes:**
     - Wire `UpdatedByStep` into `build_update_pipeline`.
     - Remove `value.replace('""', '"')` in `sanitize_input_data` (`pipeline/utils.py:41`) so string inputs are not silently corrupted.
     - Move `lock_row` inside the tenant/visibility-scoped lookup queryset (never lock via `_base_manager` before tenant verification), and combine lock with lookup to save a DB round-trip.
  4. **Nested mutations:**
     - In `handle_update` (`handler.py:682-715`), verify child `obj` is already attached to parent `instance` (reverse FK: `getattr(obj, fk_attname) == instance.pk`; M2M: `manager.filter(pk=obj.pk).exists()`), raising `PermissionDenied`/`ValidationError` otherwise.
     - In `handle_connect` (`handler.py:486-506`), reject stealing a reverse-FK child whose FK is already set to a *different* non-null parent unless explicitly opted in via `FieldRelationConfig`.
     - In `create.py:77-98` & `update.py:105-119`, restrict `regular_fields` strictly to concrete editable `model._meta` fields (reject arbitrary attributes/properties); normalize `*_id` attnames to their relation field so `_assert_relation_operation_allowed` and tenant checks always run.
     - Enforce `FieldRelationConfig.<op>.require_permission`, `input_validator.validate_and_sanitize`, enum normalization, and `auto_populate_created_by` in nested creates/updates.
     - In `limits.py:22-48`, read `max_nested_list_items` and `max_nested_nodes` from `handler.mutation_settings` (with `MutationGeneratorSettings.from_schema(schema_name)` fallback) rather than `info.context.mutation_generator`.
     - In `handler.py:668`, do not mutate caller `item_data` in place and pass parent linkage internally without triggering user-level `connect` denial on the child's back-reference FK.
     - Do not convert unexpected exceptions into `ValidationError` (`create.py:137-139`, `update.py:89-90`); let `BasePipelineMutation` sanitize unexpected errors.
  5. **Bulk mutations (`bulk.py`):**
     - Call `check_bulk_size_limit`, `_validate_nested_limits`, `auto_populate_created_by`, and `ABACPermissionStep` across `bulkCreate`/`bulkUpdate`/`bulkDelete`.
     - Deduplicate `ids` in `bulkDelete` before comparing `len(instances) != len(unique_ids)`.
     - Fix broken `..security.audit_logging` import in `mutations/utils.py:347-357`.
     - Fix `@register_schema` (`core/decorators.py:491-513`) to forward `version`, `auto_discovery`, and `schema_class`.
- **Tests:** `tests/integration/test_mutation_security_regressions.py`.

### WP-1.4: Field Permissions, Multitenancy, RBAC & ABAC Hardening
- **Targets:**
  - [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/auth.py#L62-L85), [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/auth.py#L223-L224), [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/auth.py#L344), [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/auth.py#L460-L535)
  - [defaults.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/field_permissions/defaults.py#L215-L223), [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/field_permissions/manager.py#L94-L105), [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/field_permissions/manager.py#L393-L465)
  - [applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/multitenancy/applicator.py#L128-L288), [resolver.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/multitenancy/resolver.py#L104-L139), [middleware.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/multitenancy/middleware.py#L19-L27)
  - [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/abac/manager.py#L54-L64), [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/abac/manager.py#L159-L182), [engine.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/abac/engine.py#L119-L132)
  - [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/rbac/manager.py#L69-L92), [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/rbac/manager.py#L532-L551), [evaluation.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/rbac/evaluation.py#L152-L182)
- **Changes:**
  1. **`FieldPermissionMiddleware` (`core/middleware/auth.py`):**
     - Fix `"strip"` mode: write modified `target_payload` back into `payload_dict` (or `payload_dict["data"]`) AND replace nested list/dict entries with the return value of recursive `_check_payload(...)`.
     - Track nested sub-operation (`"create"` vs `"update"`) per branch (`create`/`update` keys in unified relation input) instead of reusing outer `operation`.
     - For non-null relations marked `FieldVisibility.MASKED`, do NOT return the unmasked `result` object — raise `PermissionDenied`/`GraphQLError` (or return `None` if nullable) and log a schema-config warning if a non-null GraphQL field is configured `MASKED`.
     - Scope `_resolve_instance` through `TenantApplicator` and batch instance lookups for bulk/nested updates.
  2. **`field_permissions` manager & defaults:**
     - In `defaults.py:215-223`, use `get_user_model().__name__` (or model class) and register a fallback lower-priority `MASKED` rule alongside the `is_owner_or_admin` `VISIBLE` rule.
     - Pass `additional_context=context.request_context` to `PermissionContext` (`manager.py:94-105`), include `operation_type` in the visibility cache key (`manager.py:402`), and remove/implement dead `apply_field_filtering` (`manager.py:599-607`).
  3. **Multitenancy (`extensions/multitenancy/`):**
     - Fail closed (`ImproperlyConfigured`) if `isolation_mode != "row"` until PostgreSQL schema isolation is implemented.
     - In `apply_tenant_to_input`, strip/validate both `tenant_field.path` AND `f"{tenant_field.path}_id"`; for indirect `tenant_field` paths (e.g., `order__tenant`), verify that the referenced parent FK (`order`/`order_id`) belongs to the active tenant.
     - In `filter_result_for_tenant`, inspect each item's own `__class__` (grouping by class for batched checks) rather than `result[0].__class__`.
     - In `resolver.py`, scope cached `request._rail_tenant_by_schema[schema_name]` instead of a single schema-less `request.tenant_id`.
     - Cache `MultitenancySettings` per schema/request in `TenantContextMiddleware` and run resolution once at root field instead of per GraphQL field.
  4. **ABAC & RBAC:**
     - In `register_graphql_meta_policies`, automatically inject `resource_conditions["model_label"] = MatchCondition(EQ, model_label)`.
     - In `engine.py:128-132`, return `False` immediately inside `except Exception:` (before applying `condition.negate`) so errors never flip to `True`.
     - In `rbac/manager.py:532-551`, include `organization_id`, `department_id`, `project_id`, and `tenant_id` in `_build_permission_cache_key`, bypass cache when request-dependent `policy_manager` policies exist, and read dynamic settings lazily instead of snapshotting in `__init__`.
     - In `rbac/evaluation.py:152, 182`, compare `getattr(obj, "owner_id", None)` / `assigned_to_id` before falling back to relation attribute to avoid extra `User` SQL queries.
- **Tests:** `tests/unit/test_field_perm_abac_rbac_tenant_security.py`.

### WP-1.5: Auth, JWT, MFA, Rate Limiting & GraphQL DoS Protection
- **Targets:**
  - [jwt.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/jwt.py#L66-L185), [jwt.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/jwt.py#L249-L376), [cookies.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/cookies.py#L121-L135), [decorators.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/decorators.py#L114-L116), [queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/queries.py#L197-L206), [mutations.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/mutations.py#L182-L264), [mutations.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/auth/mutations.py#L586-L617)
  - [manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/mfa/manager.py#L151-L304), [models.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/mfa/models.py#L40-L42), [mutations.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/mfa/mutations.py#L75-L137)
  - [authentication.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/middleware/auth/authentication.py#L73-L116), [rate_limiting.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/middleware/auth/rate_limiting.py#L38-L55)
  - [rate_limiting.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/rate_limiting.py#L226-L263), [rate_limiting.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/rate_limiting.py#L189)
  - [performance.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/performance.py#L135-L255), [performance.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/performance.py#L167-L252), [execution.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/execution.py#L41-L83), [stack.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/middleware/stack.py#L44-L58)
  - [analyzer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/graphql/analyzer.py#L140-L350), [middleware.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/graphql/middleware.py#L85-L86), [rules.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/graphql/rules.py#L14-L38)
  - [view.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/graphql/views/multi_schema/view.py#L281-L314), [authentication.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/graphql/views/multi_schema/authentication.py#L82)
- **Changes:**
  1. **MFA & Ephemeral Tokens:**
     - Add `jti` + `pwd` stamp to `generate_ephemeral_token`; consume `jti` atomically on success in `VerifyMFALoginMutation`; cap failed attempts per `jti` (default 5) before revoking it.
     - In `MFAManager.verify_mfa_token`, add per-user/device lockout counters for TOTP and backup codes, track last-accepted TOTP time-step (`last_totp_step`) to prevent 90s replay, stop resetting SMS TTL on failed attempts, read settings dynamically (not at import time), encrypt `MFADevice.secret_key` at rest (Fernet derived from `SECRET_KEY` or `RAIL_DJANGO_MFA_ENCRYPTION_KEY` with backward-compatible read migration), wire `TrustedDevice` verification into the login flow (or explicitly deprecate/remove dead methods), and block `DisableMFAMutation` when MFA is policy-mandated (plus require current password or valid MFA code).
     - Mask raw exception strings in MFA mutations (`mutations.py:75, 112, 137`).
  2. **Sessions, JWT & Middleware:**
     - Persist `user_id` ownership for session families in `RefreshTokenStore` and enforce `owner_id == user.pk or user.is_superuser` in `RevokeSessionMutation`.
     - Align `JWT_ACCESS_TOKEN_LIFETIME` (default 15m–1h) < `JWT_REFRESH_TOKEN_LIFETIME` (default 7d) across `jwt.py` and `cookies.py`; make `_is_revoked` fail closed (configurable) on cache errors; cap/evict `RefreshTokenStore._fallback_store`.
     - Pass `domain`, `path`, and `samesite` from `_resolve_cookie_policy` into `response.delete_cookie(...)` on logout (`middleware/auth/authentication.py:91-93`).
     - Fix `GraphQLAuthenticationMiddleware`: only intercept configured GraphQL endpoint paths (never sniff arbitrary POST bodies for `"query"`/`"mutation"`), and never overwrite an existing authenticated session user with `AnonymousUser()` when no JWT header/cookie is present.
     - Fix `@jwt_optional` (`extensions/auth/decorators.py:114-116`): do not apply `@csrf_exempt` when authenticating via cookies/session (enforce CSRF unless valid `Authorization: Bearer` header authenticated the request).
     - Fix `get_authenticated_user_type` (`extensions/auth/queries.py:197-206`): preserve `base_type._meta.fields` instead of resetting `fields = "__all__"`.
     - Fix case-insensitive `"bearer "` parsing in `multi_schema/authentication.py:82`.
     - Clean up dead/broken core auth & introspection helpers: implement or deprecate `AuthenticationManager._authenticate_token` (`core/security.py:100-108`), fix malformed permission string `f"{model_name}.{action}_{field_name}"` (`core/security.py:154`), fix `AuthenticationMiddleware` (`core/middleware/auth.py:80-82`) to check `not getattr(info.context, "user", None) or not info.context.user.is_authenticated` instead of `not hasattr(...)`, and wire or remove unused `_allow_introspection` (`graphql/views/multi_schema/introspection.py:78-94`).
  3. **Rate Limiting & Middleware Ordering:**
     - Make `core/rate_limiting.py:_consume` atomic (`cache.add(key, 0, timeout)` + `new_count = cache.incr(key, cost)` + check `new_count > limit`, or Redis Lua script); fail closed for auth/login scopes when cache fails; charge per root field/alias instead of deduplicating 500 aliases as cost 1; throttle `login`, `verifyMfaLogin`, `verifyMfaSetup`, `disableMfa`, and `refreshToken` under `graphql_login`.
     - Remove `self._current_request` instance state from `GraphQLRateLimitMiddleware` (pass `request` explicitly).
     - Fix `resolve_rate_limiting(root, info)` missing `root` parameter (`extensions/rate_limiting.py:189`).
     - Move `AuthenticationMiddleware`'s `detector.is_ip_blocked` check to run **once per request** (at root field / HTTP middleware) using `get_client_ip()` with `try/except` fallback, and use unique ZSET members (`f"{now}:{uuid4().hex}"`) in `RedisAnomalyBackend.increment_counter`.
     - Reorder `DEFAULT_MIDDLEWARE` (`core/middleware/stack.py:44-58`) so `QueryComplexityMiddleware` and `AccessGuardMiddleware` run **before** `FieldPermissionMiddleware`, `TenantContextMiddleware`, and `GraphQLAuditMiddleware`.
  4. **GraphQL DoS Protection:**
     - Enable `QueryComplexityMiddleware` globally by default for both queries AND mutations/subscriptions (using `limited_query_fields` only as an optional narrowing filter when explicitly set); update `RailExecutionContext.execute_operation` (`core/execution.py:41-83`) so it validates mutations/subscriptions too and never silently strips `QueryComplexityMiddleware` on non-query operations; remove the broken line-splitting fallback in `core/performance.py:167-179` and replace `max_field_count=1_000_000` with sane configurable defaults (e.g., `max_field_count=200`, `max_aliases=50`, `max_operation_count=10`).
     - In `GraphQLSecurityAnalyzer._analyze_selection_set`: add `visited_fragments` cycle detection + memoization cache `(fragment_name, depth)` to prevent `RecursionError` and $O(2^N)$ diamond blowups; resolve `VariableNode` values for pagination multipliers; cap aliases; enforce depth even on introspection queries; fail closed in `security/graphql/middleware.py:85-86`.
     - Enforce `max_batch_size` (default e.g. `10`) in `MultiSchemaGraphQLView.parse_body` (`view.py:308-314`).
     - Fix `QueryComplexityValidationRule` (`security/graphql/rules.py:14-38`) to accept `context: ValidationContext` in `__init__` for `graphql-core` v3.
     - Fix `@audit` decorator (`security/decorators.py:26-28`) to accept `info.context` directly when it is an `HttpRequest`; sanitize/validate `X-Correlation-ID` (`^[A-Za-z0-9._-]{1,128}$`); remove `html.unescape` after `html.escape` and scan full input (or enforce max length) in `security/validation/sanitizer.py`.
- **Tests:** `tests/unit/test_mfa_jwt_dos_rate_limiting.py`, `tests/integration/test_graphql_dos_and_auth.py`.

---

## Phase 2 — Data Extensions Security & Bug Fixes (`reporting`, `metadata`, `form`, `table`, `importing`, `templating`, `excel`, `exporting`)

### WP-2.1: Reporting Security (PDF SSRF/LFI, Raw SQL, Studio Authz) & Engine/Schedule Bugs
- **Targets:**
  - [pdf_renderer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/renderers/pdf_renderer.py#L75-L158), [export_job.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/models/export_job.py#L122-L165), [export_job.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/models/export_job.py#L284-L311)
  - [sql_source.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/engine/data_sources/sql_source.py#L57-L84)
  - [studio.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/studio.py#L130-L764)
  - [template.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/models/template.py#L161-L280)
  - [dataset.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/models/dataset.py#L203-L308)
  - [schedule.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/models/schedule.py#L147-L310)
  - [postgres_engine.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/engine/postgres_engine.py#L49-L99)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/engine/base.py#L103-L125)
  - [csv_renderer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/renderers/csv_renderer.py#L85-L115), [xlsx_renderer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/reporting/renderers/xlsx_renderer.py#L114-L128)
- **Changes:**
  1. **PDF Renderer SSRF/LFI:** Strictly allowlist `page_size` (`A3`, `A4`, `A5`, `Letter`, `Legal`) and `orientation` (`portrait`, `landscape`) in `PdfRenderer._build_html` and `ReportingExportJob.clean()`; pass a restricted WeasyPrint `url_fetcher` blocking all external/file fetches (reporting HTML is self-contained inline CSS).
  2. **`SqlDataSourceAdapter`:**
     - Gate raw SQL behind `RAIL_DJANGO_REPORTING["sql_queries"]` named allowlist (matching `python_callables`); require `is_superuser`.
     - Execute inside a read-only transaction (`SET TRANSACTION READ ONLY` on PostgreSQL, or configured read-only DB alias) and reject statements not starting with `SELECT`/`WITH`.
     - Replace `cursor.fetchall()` with `cursor.fetchmany(max_rows + 1)` and mask raw DB exceptions unless `DEBUG=True`.
  3. **Reporting Studio & Templates:**
     - Filter `list_datasets`/`list_visualizations`/`list_reports` via `dataset_is_visible_to_user` / `report_is_visible_to_user`.
     - In `build_dataset`/`build_visualization`/`build_report`/`delete_*`, enforce `origin == STUDIO`, visibility check, and owner/admin check (prevent overwriting `CATALOG` or hijacking `allowed_roles`); avoid double-calling `build_dataset`/`build_report` on save and memoize `_schema()` per service call.
     - Rewrite `ReportingVisualizationTemplate._resolve_config()` to walk the parsed dict/list recursively (never string-replace inside serialized JSON) and validate dataset visibility + bound fields in `instantiate()`.
     - Pass execution context into `ReportingDataset.materialize()`, scope `ReportingSchedule` queries via `resolve_visible_queryset`.
  4. **Engine & Schedule Bugs:**
     - In `PostgresDatasetExecutionEngine._build_annotations()`, delegate `POSTGRES_AGGREGATIONS` (`string_agg`, `array_agg`, `jsonb_agg`, `bool_and`, `bool_or`, `bit_*`) to `QueryBuilderMixin._build_postgres_aggregation()` / `super()`.
     - In `DatasetExecutionEngineBase._load_model()`, return `None` early when `not self._source_adapter.supports_orm_operations()`.
     - Add `owner`/`created_by` user (or explicit `system_initiated=True` flag) to `ReportingSchedule` so `_run_export()` succeeds; preserve `RunStatus.SKIPPED` in `run_now()`; wire `notification_targets` dispatch (email/webhook via SSRF-safe helper) in `_run_alert()`.
     - Stop storing 10,000 raw rows in `ReportingExportJob.payload` once the rendered file is saved (store summary metadata only).
  5. **Spreadsheet Sanitization:** Apply `sanitize_spreadsheet_value()` to headers and cells in `csv_renderer.py` and `xlsx_renderer.py`.
- **Tests:** `tests/integration/test_reporting_security_and_engine.py`.

### WP-2.2: Metadata Cache Poisoning & Form/Metadata Enumeration Fixes
- **Targets:**
  - [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/metadata/utils.py#L15-L285)
  - [field_extractor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/metadata/field_extractor.py#L278-L822)
  - [extractor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/metadata/extractor.py#L135-L279)
  - [queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/metadata/queries.py#L450-L484)
  - [queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/form/schema/queries.py#L109-L351)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/form/extractors/base.py#L76-L77), [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/form/extractors/base.py#L397-L456)
  - [permission_extractor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/form/extractors/permission_extractor.py#L152-L157)
  - [cache.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/form/utils/cache.py#L34-L51)
- **Changes:**
  1. **Fix `metadata_static` cache split (`metadata/utils.py`):**
     - Move `fields`, `relationships`, `filters`, `relation_filters` into the per-user overlay OR strip user/instance-dependent properties (`readable`, `writable`, `visibility`, `fsm_transitions`, custom-field filtering) from `metadata_static` and recompute them per `(user, instance)` on read.
     - Include `schema_name` and `tenant_id` in both `metadata` and `form` cache keys.
     - Pass `instance=instance` (not `None`) in `field_extractor.py:741` when `object_id` is provided.
     - Load `object_id` via `get_visible_instance()` in `metadata/extractor.py:135-139` and `form/extractors/base.py:76-77`.
     - Move `inspect.getmembers` template discovery out of `_extract_templates()` cache-miss path to one-time app startup/registry cache.
  2. **Lock down `FormQuery` & `modelDetailContract`:**
     - Enforce authentication / `user_can_discover_model()` in `form_config`, `form_configs`, `form_type_definitions`, `model_form_contract`, `model_form_submit_contract`, `model_form_contract_pages`, and `resolve_modelDetailContract`.
     - Return `"contract": None` when `model_readable` is `False` (`metadata/queries.py:478-483`).
     - In `form/extractors/base.py:401-405`, verify `related_qs.filter(pk=related_obj.pk).exists()` for to-one nested relations and apply `get_visible_queryset` in `_visible_related`.
     - Reuse the instance returned by `get_visible_instance()` in `resolve_form_data` / `resolve_model_form_initial_data` (avoiding double DB fetch).
     - Fail closed (`{"guarded": True, "allowed": False}`) on guard exceptions in `form/extractors/permission_extractor.py:156-157`.
- **Tests:** `tests/integration/test_metadata_cache_and_form_security.py` (explicitly test `DEBUG=False` with admin warming cache followed by restricted user).

### WP-2.3: Table, Importing, Templating, Excel & Exporting Hardening
- **Targets:**
  - `table/`: [data_resolver.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/services/data_resolver.py#L162-L229), [bulk_edit.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/services/bulk_edit.py#L26-L93), [action_executor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/services/action_executor.py#L92-L125), [table_config_extractor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/extraction/table_config_extractor.py#L14-L42), [access.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/security/access.py#L81-L126), [subscriptions.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/schema/subscriptions.py#L40-L69), [store.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/table/cache/store.py#L7-L27)
  - `importing/`: [access_control.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/access_control.py#L24-L32), [file_parser.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/file_parser.py#L49-L153), [batch_service.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/batch_service.py#L38-L112), [commit_service.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/commit_service.py#L149-L254), [row_validator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/row_validator.py#L135-L274), [error_report.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/error_report.py#L44-L54), [views.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/views.py#L138-L150)
  - `templating/` & `excel/` & `exporting/`: [config.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/templating/config.py#L301-L331), [views.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/templating/views.py#L140-L316), [views.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/views.py#L145-L192), [jobs.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/jobs.py#L76-L353), [styles.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/builder/styles.py#L33-L187), [worksheet.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/builder/worksheet.py#L88-L103), [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/exporting/exporter/base.py#L172-L185), [csv_export.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/exporting/exporter/csv_export.py#L55-L56), [excel_export.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/exporting/exporter/excel_export.py#L71-L282)
- **Changes:**
  1. **`table/`:**
     - Apply `get_visible_queryset` (including tenant scoping) in `data_resolver.py`, `preview_bulk_edit`, `apply_bulk_edit`, and `action_executor.py`.
     - Enforce per-instance `graphql_meta.ensure_operation_access("update"/"delete", info=info, instance=row)` and consistent rate-limit/payload/row-count caps in `apply_bulk_edit` and `execute_table_action`.
     - Fix `if visible_fields is not None:` in `table_config_extractor.py:14, 18` (so `[]` hides all fields instead of exposing all); fail closed on guard exceptions in `table/security/access.py:125-126`.
     - Require authentication + `can_read_table_model` + valid `(app, model)` in `TableSubscriptions` and bound in-memory presence/subscription maps.
     - Replace unbounded dict in `table/cache/store.py` with Django's `cache` backend, include `tenant_id` in cache keys, and invalidate prefixes on `apply_bulk_edit` / `execute_table_action`.
  2. **`importing/`:**
     - Enforce batch ownership (`batch.uploaded_by_user_id == str(user.id)` or superuser) + tenant boundary across all batch queries/mutations/error-reports, and evaluate `GraphQLMeta` operation guards in `require_import_access`.
     - Scope `find_targets`, `commit_service` update lookups, and XLSX FK dropdown choices (`views.py:138-150`) via `get_visible_queryset`.
     - Fix `file_parser.py`: check `uploaded_file.size` and stream-read at most `max_file_size_bytes + 1` bytes; inspect XLSX ZIP central directory (`zipfile.ZipFile`) to cap uncompressed size, compression ratio (e.g., max 100×), and entry count; require `defusedxml` when parsing XLSX; close `openpyxl` workbook in `finally:`.
     - Fix `commit_service.py`: use `locked` consistently instead of stale unlocked `batch`.
     - Apply `sanitize_spreadsheet_value()` to `error_report.py` CSV cells.
  3. **`templating/`, `excel/` & `exporting/`:**
     - Authorize model access **before** `pk` lookup in `templating/views.py` and `excel/views.py`, and load target records via `get_visible_instance()` (including tenant + custom `retrieve` resolver).
     - Harden WeasyPrint `_build_safe_url_fetcher()` (`templating/config.py:301-331`) using WP-0.1's `validate_outbound_url` + redirect blocking / per-hop IP validation.
     - Cap `?merge_pks` (default `max_merge_pks=50`) and batch-fetch via `get_visible_queryset(...).filter(pk__in=merge_pks)`.
     - Propagate `client_data` and `tenant_id` into `generate_excel_async()` payloads, `_run_excel_job()`, and `_build_excel_cache_key()`.
     - Apply `sanitize_spreadsheet_value()` to `excel/builder/` cells and `exporting/` user-supplied column titles (`csv_export.py`, `excel_export.py`).
- **Tests:** `tests/integration/test_table_import_template_export_security.py`.

---

## Phase 3 — Platform, HTTP Endpoints, Async Subsystems, Observability & Scaffolding

### WP-3.1: Lock Down Health, Performance, Schema REST & Protected Media Endpoints
- **Targets:**
  - [queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/health/queries.py#L30-L367), [checker.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/health/checker.py#L248-L369), [health.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/views/health.py#L142-L280), [monitor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/management/commands/health_monitor/monitor.py#L280-L318)
  - [views.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/middleware/performance/views.py#L14-L36)
  - [schema_detail.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/schema_detail.py#L19-L56), [schema_list.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/schema_list.py#L18-L37), [schema_management.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/schema_management.py#L59-L116), [schema_ops.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/schema_ops.py#L45-L70)
  - [protected_media.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/protected_media.py#L79-L154), [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/api/views/base.py#L33)
  - [control_center.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/views/control_center.py#L231-L254)
- **Changes:**
  1. Require `is_authenticated and (is_staff or is_superuser)` in every `HealthQuery` & `PerformanceQuery` resolver and in `GraphQLPerformanceView`; sanitize/strip literals from stored `query_text` in `PerformanceMetricsCollector`; never expose raw `str(e)` when `DEBUG=False`; validate & cap `limit` query params (`max=500`).
  2. Enforce `self._require_admin(request)` on `SchemaDetailAPIView.get`, `SchemaListAPIView.get(?format=detailed)`, and `SchemaDiscoveryAPIView.get`; hide raw `str(e)` on 500s when `DEBUG=False`.
  3. Keep unauthenticated `/health/live/` & `/health/ready/` minimal (`SELECT 1` only; no `pg_stat_activity`, `SELECT version()`, or schema discovery under `_cache_lock`); release `_cache_lock` during I/O; fix `psutil.disk_usage` for Windows (`Path.cwd().anchor`); implement real cache health probe (or suppress `low_cache_hit_rate` alerts when telemetry is unavailable); bound `HealthMonitor.alert_history`; parse GraphQL properly in `HealthAPIView.post()`.
  4. In `ProtectedMediaAPIView`: decouple auth from `GRAPHQL_SCHEMA_API_AUTH_REQUIRED` (default `auth_required = True`), enable rate limiting, cache `_file_fields` metadata per app registry state, sanitize `Content-Disposition` filename (RFC 6266 / strip quotes & CR/LF), and optimize lookup ordering.
  5. In `control_center.py:231-254`, stop walking the entire media tree synchronously on directory listing (compute folder size asynchronously/on-demand or cache with TTL).
- **Tests:** `tests/integration/test_endpoints_security.py`.

### WP-3.2: Webhooks, Subscriptions, Tasks, Async Jobs, Audit, Observability & Virus Scanner
- **Targets:**
  - `webhooks/`: [dispatcher.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/webhooks/dispatcher.py#L58-L407), [auth.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/webhooks/auth.py#L18-L58), [signals.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/webhooks/signals.py#L35-L64), [apps.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/apps.py)
  - `subscriptions/`: [generator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/subscriptions/generator.py#L113-L249), [evaluator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/subscriptions/evaluator.py#L43-L194), [broadcaster.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/subscriptions/broadcaster.py#L22-L104), [consumer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/subscriptions/consumer.py#L25-L224)
  - `tasks/` & `async_jobs`: [executor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/tasks/executor.py#L70-L264), [mutations.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/tasks/mutations.py#L134-L164), [utils.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/tasks/utils.py#L54-L198), [queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/tasks/queries.py#L33-L113), [views.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/tasks/views.py#L18-L28), [async_jobs.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/async_jobs.py#L81-L138)
  - `audit/` & `security/events/`: [__init__.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/audit/__init__.py#L14-L19), [models.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/audit/models.py#L13), [graphql.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/audit/graphql.py#L13-L102), [bus.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/events/bus.py#L70-L156), [database.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/events/sinks/database.py#L49-L84), [webhook.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/security/events/sinks/webhook.py#L43-L49), [audit.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/http/views/audit.py#L166-L675)
  - `observability` & `virus_scanner` & `plugins`: [observability.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/observability.py#L18-L103), [virus_scanner.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/virus_scanner.py#L61-L467), [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/plugins/base.py#L167-L181)
- **Changes:**
  1. **Webhooks:**
     - Enforce WP-0.1 `validate_outbound_url` + `allow_redirects=False` on `WebhookEndpoint.url`, `auth_url`, and `WebhookSink.url`.
     - Short-circuit signal handler on cached `enabled` flag before `copy.copy(instance)` / `transaction.on_commit`; auto-wire `ensure_webhook_signals()` in `AppConfig.ready()` when enabled.
     - Fix allowlist intersection bug (`dispatcher.py:110-121`): evaluate `_matches_any(global_include)` AND `_matches_any(endpoint_include)` independently.
     - Bound thread-pool queue with backpressure/graceful `atexit` shutdown; cache OAuth tokens in `webhooks/auth.py` with TTL; serialize plain dicts (not frozen dataclasses) to external `async_task_path`.
  2. **Subscriptions:**
     - Apply `get_visible_queryset` (tenant + custom `list` resolver) and `check_where_readable` in `publish()`; align `ensure_model_permission` with `OperationGuard` overrides.
     - Validate regexes via WP-1.2 `validate_regex_pattern` in `evaluator.py:101-105`; teach `_evaluate_filter_dict` to evaluate Prisma-style nested `where` dicts for `deleted` events.
     - Strip sensitive/password/secret fields (or broadcast PK + minimal non-sensitive metadata) before pushing to shared channel layer; snapshot once per signal (not twice).
     - Guard `self.channel_layer is None` in `consumer.py:176-184`; add configurable `connection_init` timeout; close/unsubscribe when JWT expires; reduce O(N) broadcast DB amplification (`consumer.py:202-210`) by caching authenticated user/session state per WebSocket connection (with short TTL + JWT exp validation) and reusing cached schema instances; support `app_label` disambiguation for subscription field names.
     - Fix `get_task_subscription_field()` (`tasks/utils.py:190-198`): add `task_id` argument + subscribe/publish dispatcher and return `None` instead of `RailSubscription.SKIP`.
  3. **Background Tasks & Async Jobs:**
     - Replace unbounded `threading.Thread` with a bounded `ThreadPoolExecutor` (`max_workers` configurable) and always run `close_old_connections()` / `connections.close_all()` in `finally:`.
     - Enforce authentication & `tenant_id` isolation in `task_mutation.mutate`, `_task_access_allowed`, `_filter_queryset_for_user`, `TaskStatusView` (also support JWT auth + return uniform 404 on denied access), and `async_jobs.job_access_allowed`.
     - Filter `is_active=True` in `async_jobs.build_job_request()`; guard `JobCache.update_job()` against TOCTOU; validate UUID in `tasks/queries.py:71`; honor `track_in_database=False`; add task cancellation + a cleanup management command (`cleanup_expired_jobs`) pruning expired `TaskExecution` rows and expired `MediaExportJob` files/rows.
  4. **Audit & Security Event Bus:**
     - Implement `_AuditLogger.get_security_report()` against `AuditEventModel` (fixing `audit_management summary` and `/audit/security-report/`).
     - Add migration `0010_auditeventmodel_user_id_charfield.py` changing `AuditEventModel.user_id` from `IntegerField` to `CharField(max_length=128, null=True, blank=True, db_index=True)` for UUID/string PK support.
     - Harden `LogFrontendAuditMutation`: ignore client-supplied `roles` (derive from `user`), cap severity to `INFO`/`WARNING`, cap `metadata` JSON size, and rate-limit.
     - Decouple `WebhookSink` onto its own worker/executor so slow HTTP calls never stall `DatabaseSink`; implement actual batched `bulk_create` flushing in `DatabaseSink`; use substring/pattern matching in `EventRedactor._redact_dict`; remove server filesystem `path` from 404 JSON in `LogViewerAPIView`; remove `@csrf_exempt` on GET-only audit views and cap `hours` query param; stream `audit_management export` with `.iterator()`.
  5. **Observability, Virus Scanner & Plugins:**
     - Implement `get_name()` on `SentryIntegrationPlugin` and `OpenTelemetryIntegrationPlugin`; migrate Sentry to `sentry_sdk.get_isolation_scope()` / `set_tag`; attach/detach OTel context tokens and set `StatusCode.ERROR` on errors.
     - Harden `virus_scanner.py`: generate quarantine filenames with UUID + sanitized `Path(file.name).name`, verify `.resolve().relative_to(quarantine_dir.resolve())` on both write and `delete_quarantine_file()`, pass `--` before `file_path`, pass `self.clamd_socket` if set, cache scanner version, close temp file before scanning/unlinking (Windows fix), and enforce `ThreatDetected`/quarantine per docstring.
     - Add thread lock + `importlib.import_module` in `PluginManager.load_plugins()`.
- **Tests:** `tests/unit/test_webhooks_subscriptions_tasks_observability.py`.

### WP-3.3: Production Defaults, Scaffolding & Management Commands
- **Targets:**
  - [framework_settings.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/config/framework_settings.py#L24-L30), [framework_settings.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/config/framework_settings.py#L197-L217)
  - [Dockerfile.prod](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/Dockerfile.prod#L37-L70), [entrypoint.sh](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/entrypoint.sh#L37-L46), [base.py-tpl](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/root/settings/base.py-tpl#L178-L579), [.env.prod-tpl](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/.env.prod-tpl#L24-L25), [production.py-tpl](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/root/settings/production.py-tpl#L290-L318), [signals.py-tpl](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/scaffolding/project_template/root/signals.py-tpl#L77-L124)
  - [backup_manager.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/management/backup_manager.py#L48-L69), [setup_security_command.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/management/commands/setup_security_command.py#L138), [security_check.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/management/commands/security_check.py#L37-L142)
- **Changes:**
  1. In `framework_settings.py`: apply `ENVIRONMENT_DEFAULTS["production"]` whenever `not DEBUG` (disabling introspection/GraphiQL, enabling auth & rate limiting), and reject `DEFAULT_INSECURE_SECRET_KEY` whenever `not DEBUG`.
  2. In scaffolding templates: add non-root `USER` to `Dockerfile.prod`; configure Redis `CHANNEL_LAYERS` in `production.py-tpl`; set `SESSION_COOKIE_SAMESITE=Lax` / `CSRF_COOKIE_SAMESITE=Lax` in `.env.prod-tpl`; remove `allowed_origins = ["*"]` from `base.py-tpl`; log to stdout/stderr in multi-worker production instead of `RotatingFileHandler`; wrap scaffolded audit signals in `transaction.on_commit` and skip `raw=True`.
  3. Fix `setup_security_command.py:138` (`__import__("jwt")`), align `security_check.py` middleware path checks with `production.py-tpl`, remove/implement `--fix`, resolve `health_monitor.py` vs `health_monitor/` shadowing, and validate path containment + implement or deprecate `BackupManager`.

---

## Phase 4 — Schema Builder, Type/Filter Generation & Caching Bugs

### WP-4.1: Schema Build Correctness, Concurrency & Type Collision Fixes
- **Targets:**
  - [generator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/generator.py#L251-L618)
  - [relations.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/relations.py#L52-L164)
  - [generator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/generator.py#L63-L163)
  - [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L103-L970)
  - [inputs.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/inputs.py#L55-L66)
  - [registry.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/registry/registry.py#L258-L277)
  - [registration.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/schema/registration.py#L34-L87), [builder.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/schema/builder.py#L128-L470)
  - [extensions.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/core/schema/extensions.py#L465-L489)
  - [schema_validator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/validation/schema_validator.py#L94-L312)
- **Changes:**
  1. Include `relation_type` in `RelationInputTypeGenerator` GraphQL type name (`{Parent}{Target}{RelKind}RelationInput`) to prevent FK+M2M collisions; unify recursive `WhereInput` type or include depth suffix when distinct field sets are generated; add optional `app_label` prefixing / collision detection when two apps define identically named models.
  2. Copy `FIELD_TYPE_MAP` and `INPUT_FIELD_TYPE_MAP` onto `self` in `TypeGenerator.__init__` so per-schema overrides never leak across schemas.
  3. Merge (instead of overwrite) `type_attrs["Meta"]` at `objects.py:957-970` so `convert_choices_to_enum=False` and `interfaces=(graphene.relay.Node,)` are preserved.
  4. Check `field.primary_key` instead of `field_name == "id"` in `types/inputs.py:55-66`.
  5. Preserve `app_label.model_name` matching in `SchemaRegistry.get_models_for_schema`; invalidate `_cached_validation_settings` in `RegistrationMixin`; pass `model_list` as an explicit parameter to `rebuild_schema()` under `self._lock` instead of monkey-patching `self._discover_models`; align `_raw_settings` shape in `invalidate_configuration()` vs `_refresh_settings_if_needed()`.
  6. Unify `SchemaBuilder.get_middleware()` with `DEFAULT_MIDDLEWARE` (`core/middleware/stack.py`); make `SchemaValidator` use a local `ValidationErrorHandler` per call (thread-safe) and implement DFS cycle detection in `_check_circular_references`.
  7. Fix mojibake strings in `objects.py:218` and `optimization/decorators.py:34, 38, 70`.

### WP-4.2: `QueryCache`, `PersistedQueries` & Bounded In-Memory State
- **Targets:**
  - [cache.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/optimization/cache.py#L45-L70), [decorators.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/optimization/decorators.py#L16-L33), [monitor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/optimization/monitor.py#L35-L98)
  - [query_cache.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/query_cache.py#L22-L42)
  - [persisted_queries.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/persisted_queries.py#L60-L288)
  - [performance_metrics.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/performance_metrics.py#L109-L356)
  - [hooks.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/debugging/debug_hooks/hooks.py#L39-L477), [tracker.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/debugging/error_tracking/tracker.py#L47-L153), [monitor.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/debugging/performance_monitor/monitor.py#L49-L84)
- **Changes:**
  1. **`QueryCache` key fix:** Replace `str(operation)` with `graphql.print_ast(operation)` + sorted `print_ast` of referenced `info.fragments` + `tenant_id`. Wire or deprecate no-op `enable_caching` param in `optimize_query()`.
  2. **`PersistedQueries`:** Fix line 161 (`if settings.allow_unregistered:` — do NOT allow unregistered queries when `allow_unregistered=False` and `allowlist_hashes` is empty); cache `allowlist_path` reads by `(path, mtime)` to eliminate per-request disk I/O; guard `_STORE_BY_ALIAS` with a lock and key by `(alias, ttl)`.
  3. **Bound all in-memory stores (OOM prevention):**
     - Replace unbounded dicts/lists with `collections.OrderedDict` LRU caps / `collections.deque(maxlen=...)` under locks in `PerformanceMetricsCollector`, `optimization/monitor.py` (and switch its query-count tracking from `len(connection.queries)` to `connection.execute_wrapper(...)` so production `DEBUG=False` metrics are accurate), `InMemoryQueryCacheBackend`, `PersistedQueryStore._fallback_store`, `RefreshTokenStore._fallback_store`, and `debugging/` modules.
     - In `PerformanceMetricsCollector`: parse/analyze query **once outside `self._lock`**, protect `_distribution_cache` reads with `self._lock`.
     - In `debugging/`: recursively redact nested variables (`input.password`, etc.), guard `ear_avg == 0` in `ErrorTracker.get_error_trends`, and disable background system-monitor thread by default in `PerformanceMonitor.__init__`.
- **Tests:** `tests/unit/test_schema_builder_and_caches.py`.

---

## Phase 5 — Query & ORM Performance Optimizations (P2 High-Impact Speedups)

### WP-5.1: Eliminate Prefetch/DataLoader/Stats/RowPermissions N+1s
- **Targets:**
  - [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L50-L60), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L140-L194), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L324-L337), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L452-L508), [objects.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/objects.py#L619-L902)
  - [optimizer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/optimization/optimizer.py#L112-L250), [analyzer.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/optimization/analyzer.py#L134-L525)
  - [dataloaders.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/types/dataloaders.py#L19-L62)
- **Changes:**
  1. Use WP-0.2 `scoped_prefetch_queryset` inside `QueryOptimizer._scoped_prefetches` (using `_default_manager` instead of `.objects`), ensuring `scope_related()` returns already-evaluated `_prefetched_objects_cache` lists directly without re-filtering.
  2. Replace `queryset.count()` on prefetched `GenericRelation` (`objects.py:768-774`) with `len(...)` when `_result_cache` is populated.
  3. Remove synchronous `Promise.get()` (`_resolve_promise` in `objects.py:50-60`): default to scoped `prefetch_related` for synchronous Graphene execution (or use true deferred/async DataLoader execution when running async schema execution).
  4. Optimize `<relation>_stats`: inspect `info` selection set to compute **only** requested aggregate functions on requested fields, and batch-annotate across parent PKs (mirroring `prefetch_relation_counts`).
  5. Optimize `resolve_row_permissions`: evaluate only `update` and `delete` model permissions + `OperationGuard` directly (no `ModelSchemaExtractor()` + full `_extract_mutations()` instantiation per row).
  6. Fix `QueryAnalyzer` (`optimization/analyzer.py`):
     - Track `visited_fragments` in `_extract_requested_fields` and `_walk_selection_set` (preventing fragment-cycle `RecursionError`), and honor `@skip`/`@include` directives.
     - Qualify `only()` fields on `select_related` targets (`fk__field`) and preserve columns declared/required by `FieldGuard`/`OperationGuard` or `GraphQLMeta` properties to prevent deferred-column N+1 reloads.
     - Lazily initialize default singletons in `core/performance.py:303-304` instead of import time.
- **Tests:** `tests/integration/test_query_count_benchmarks.py` using `assertNumQueries` to assert constant query counts ($O(1)$) across 1 vs 25 parent rows for prefetched M2M, reverse FK, forward FK, `_count`, `_stats`, and `rowPermissions`.

### WP-5.2: Smart Pagination, Filter Query Plans & History Query Fixes
- **Targets:**
  - [pagination.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/pagination.py#L161-L525)
  - [generator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/queries/generator.py#L232-L315)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/base.py#L287-L369), [field_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/field_applicator.py#L251-L294), [field_applicator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/applicator/field_applicator.py#L677-L686)
  - [quick_filter.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/filters/mixins/quick_filter.py#L70-L191)
- **Changes:**
  1. **Pagination (`pagination.py`):**
     - Pass `result_model` (not `model`) to `optimize_queryset`, `QueryContext`, `QueryOrderingHelper`, and `_apply_field_masks`; add `count_is_estimated: False` to `EmptyPaginatedResult`.
     - Inspect `requested_fields` for `page_info__total_count` and `page_info__page_count`: when neither is requested, automatically use the `skip_count` `LIMIT per_page + 1` fast path (eliminating `SELECT COUNT(*)` completely).
     - Move `optimize_queryset` **after** `_resolve_total_count` and run it **only** when `load_items=True` (eliminating unnecessary `select_related` joins on `COUNT(*)` and AST work on count-only queries).
     - When `count_is_estimated=True`, do **not** clamp `page = min(page, page_count)` (which locks out newly inserted tail pages when `reltuples` is stale); allow fetching the requested page directly and update `has_next_page` via `per_page + 1` peek.
     - Remove redundant `QueryGenerator._apply_field_masks` (`generator.py:232-242`) or ensure it does not mutate ORM `attname`s redundantly with `FieldPermissionMiddleware`.
     - Handle Postgres `distinct_on` ordering alignment explicitly (prepend `distinct_on` fields to `order_by` if missing) and surface clear `GraphQLError` on unsupported backends instead of silently returning unfiltered rows.
  2. **Filter Query Plans:**
     - Apply all database-level `where` clauses **before** evaluating `@property` filters (`applicator/base.py:287-369`, `field_applicator.py:251-294`) so selective queries narrow rows in SQL first.
     - Omit `SearchRank` annotation when `rank_threshold` is `None` (`field_applicator.py:677-686`) so `SearchVector(*fields)` is computed once.
     - Add configurable `quick_search_strategy` (`icontains` | `trigram` | `full_text`) and cap auto-discovered `quick` fields (e.g., max 6 indexed/short `CharField`s; exclude unbounded `TextField` unless explicitly declared in `GraphQLMeta.filtering.quick`).
- **Tests:** `tests/integration/test_pagination_and_filter_query_plans.py` (`assertNumQueries` proving 1 SQL query when `totalCount` is unselected, plus `HistoricalModel` pagination tests).

### WP-5.3: Batching in Nested Mutations, Exporting, Excel & Importing
- **Targets:**
  - [handler.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/generators/nested/handler.py#L476-L566)
  - [base.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/exporting/exporter/base.py#L172-L185), [excel_export.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/exporting/exporter/excel_export.py#L71-L282)
  - [styles.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/builder/styles.py#L132-L187), [worksheet.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/excel/builder/worksheet.py#L88-L103)
  - [batch_service.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/batch_service.py#L38-L112), [commit_service.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/commit_service.py#L174-L228), [row_validator.py](file:///c:/Users/khale/Projects/libraries/rail-django/rail_django/extensions/importing/services/row_validator.py#L135-L144)
- **Changes:**
  1. In `nested/handler.py`: batch `handle_connect` and `handle_disconnect` via `_resolve_related_instances()` + `manager.add(*objs)` / `manager.remove(*objs)`.
  2. In `exporting/exporter/base.py:172-185`: replace full-table `set(scoped.values_list("pk", flat=True))` with scoped `Prefetch(path, queryset=self._scope_queryset(...))`; enable `write_only=True` streaming option for large Excel exports and replace full-queryset RAM buffering in `excel_export.py:266-282` (`group_by`) with `order_by(group_field).iterator(chunk_size=...)` streaming.
  3. In `excel/builder/`: cache immutable `Font`/`PatternFill`/`Alignment`/`Border` instances per style key instead of allocating per cell.
  4. In `importing/` & `table/`: make `get_import_batch(..., include_relations=False)` opt-in; batch `patch_import_rows()` via `bulk_update`; batch FK existence validation in `row_validator.py` and pre-fetch update targets in chunked `Q` batches in `commit_service.py`; batch validated row updates in `table/services/bulk_edit.py:87-93` with chunked `bulk_update` where hooks/signals permit (and enforce a max bulk-edit row cap).

---

## Phase 6 — End-to-End Verification & Downstream Compatibility Gate

Run full verification in both `rail-django` and the consuming `achat` workspace:

1. **Syntax & Import Check:**
   ```powershell
   python -m compileall -q rail_django
   ```
   *(Must exit `0` with zero errors once `apps.py-tpl` is renamed.)*
2. **Unit & Integration Test Suites (`rail-django`):**
   ```powershell
   pytest -m unit
   pytest -m integration
   DJANGO_SETTINGS_MODULE=rail_django.config.framework_settings python -m django test tests.unit
   ```
   *(Ensure `pytest` is installed in the test environment or dev extras `[project.optional-dependencies] dev = ["pytest", "pytest-django"]` in `pyproject.toml`.)*
3. **Migration Check (`rail-django`):**
   ```powershell
   DJANGO_SETTINGS_MODULE=rail_django.config.framework_settings python -m django makemigrations --check --dry-run rail_django
   ```
4. **Downstream Regression Gate (`achat_backend` & `achat_frontend`):**
   ```powershell
   # In c:\Users\khale\Projects\achat\achat_backend
   python manage.py check
   python manage.py test

   # In c:\Users\khale\Projects\achat\achat_frontend (if schema output changes)
   npm run check:architecture
   npm run check:encoding
   npm run test:unit
   npm run build
   ```

---

## Master Traceability Checklist (Audit Coverage = 100%)

| Audit Finding | Work Package | Status |
|---|---|---|
| Forward FK/O2O & reverse O2O authz/tenant bypass (`objects.py`) | WP-1.1 | `[x]` |
| Filter traversal `_base_manager`, `_is_filter_field_allowed`, `quick` (`filters/`) | WP-1.2 | `[x]` |
| Method mutations missing `_enforce_model_permission` & ABAC (`methods.py`) | WP-1.3 | `[x]` |
| Nested mutation IDOR, hijack, mass assignment, `limits.py`, raw errors | WP-1.3 | `[x]` |
| Reporting PDF HTML/CSS injection → SSRF/LFI (`pdf_renderer.py`) | WP-2.1 | `[x]` |
| `metadata_static` cross-user/instance cache poisoning (`metadata/utils.py`) | WP-2.2 | `[x]` |
| `SqlDataSourceAdapter` unrestricted non-read-only SQL (`sql_source.py`) | WP-2.1 | `[x]` |
| MFA brute-force, ephemeral token replay, plaintext secret, `verifyMfaLogin` throttling | WP-1.5 | `[x]` |
| `X-Forwarded-For` leftmost-hop spoofing (7 copies + ABAC) | WP-0.1 | `[x]` |
| GraphQL DoS defaults off, fragment cycle/diamond, unbounded batching, broken v3 rule | WP-1.5 | `[x]` |
| Webhook & audit-sink SSRF + redirects | WP-0.1, WP-3.2 | `[x]` |
| Unauthenticated `HealthQuery`, `PerformanceQuery`, `GraphQLPerformanceView` | WP-3.1 | `[x]` |
| `VirusScanner` quarantine path traversal, arbitrary delete, CLI flag injection, Windows bug | WP-3.2 | `[x]` |
| `FieldPermissionMiddleware` `"strip"` bypass, non-null masked relations, `User.email` rule | WP-1.4 | `[x]` |
| `RevokeSessionMutation` cross-user IDOR | WP-1.5 | `[x]` |
| Multitenancy `"schema"` silent bypass, indirect/`*_id` input, heterogeneous list, schema-less cache | WP-1.4 | `[x]` |
| Missing tenant scoping in `table`, `templating`, `excel`, `importing`, `form`, `metadata` | WP-0.2, WP-2.2, WP-2.3 | `[x]` |
| ABAC global model policy leak, `negate=True` fail-open, RBAC cache poisoning | WP-1.4 | `[x]` |
| Unauthenticated `FormQuery` & `modelDetailContract` contract leak | WP-2.2 | `[x]` |
| Reporting Studio authz/ownership bypass, template JSON injection, `materialize` context | WP-2.1 | `[x]` |
| Non-admin Schema API disclosure & raw `str(e)` leaks | WP-3.1 | `[x]` |
| Importing cross-user/tenant batch IDOR & unbounded upload / XLSX zip bomb | WP-2.3 | `[x]` |
| Subscriptions row-scoping bypass, ReDoS, cleartext snapshot, `channel_layer=None`, deleted nested filters | WP-3.2 | `[x]` |
| Tasks unbounded threads, DB connection leaks, anonymous IDOR, tenant bypass, broken task subscription | WP-3.2 | `[x]` |
| Related `filters` JSON, grouping FK labels, `order_by=["?"]`, Relay skips, `SavedFilter` tenant/writes | WP-1.1 | `[x]` |
| Bulk mutations missing size/nested limits, `CreatedByStep`, ABAC, duplicate ID delete | WP-1.3 | `[x]` |
| WeasyPrint redirect SSRF & unbounded `?merge_pks` | WP-0.1, WP-2.3 | `[x]` |
| Insecure `framework_settings`, `Dockerfile.prod` root, `.env.prod-tpl` SameSite, `InMemoryChannelLayer` | WP-3.3 | `[x]` |
| CSV/Excel formula injection (`reporting`, `excel`, `exporting` headers, `importing` error reports) | WP-0.3, WP-2.1, WP-2.3 | `[x]` |
| Fail-open guards in `table`/`form`, `visible_fields=[]`, unauthenticated `TableSubscriptions` | WP-2.2, WP-2.3 | `[x]` |
| JWT lifetimes, logout cookie attrs, `GraphQLAuthenticationMiddleware` session wipe, `@jwt_optional` CSRF | WP-1.5 | `[x]` |
| Rate limiter TOCTOU, alias flooding, `self._current_request`, `resolve_rate_limiting(info)` | WP-1.5 | `[x]` |
| `get_model_graphql_meta` MRO subclass bug & thread safety | WP-0.3 | `[x]` |
| `QueryCache` `str(operation)` collision & `PersistedQueries` `allow_unregistered=False` + disk I/O | WP-4.2 | `[x]` |
| Non-instantiable Sentry/OTel plugins (`get_name`, Sentry v2, OTel context) | WP-3.2 | `[x]` |
| `PostgresDatasetExecutionEngine` breaking `POSTGRES_AGGREGATIONS` | WP-2.1 | `[x]` |
| `ReportingSchedule` broken exports/alerts & non-ORM `_load_model` crash | WP-2.1 | `[x]` |
| `ModelPermissionStep` & `SubscriptionGenerator` ignoring `OperationGuard` | WP-1.3, WP-3.2 | `[x]` |
| Historical `pagination.py` `result_model` & stale `reltuples` page clamping | WP-5.2 | `[x]` |
| Schema build type collisions, mutable `FIELD_TYPE_MAP`, `Meta` overwrite, `builder._lock` race | WP-4.1 | `[x]` |
| `sanitize_input_data` `""` corruption, non-`id` PKs, to-many `_rel` duplicates, `_cond_agg` collision | WP-1.1, WP-1.2, WP-1.3, WP-4.1 | `[x]` |
| Undeclared `packaging` dependency & stub `audit_logger` breaking audit reports | WP-0.3, WP-3.2 | `[x]` |
| `config_proxy` mutable leaks & `None` override; Excel async `client_data`; `commit_service` stale `batch` | WP-0.3, WP-2.3 | `[x]` |
| `AuthenticationMiddleware` per-field Redis call & `TenantContextMiddleware` per-field settings storm | WP-1.4, WP-1.5 | `[x]` |
| Unbounded in-memory caches/metrics/debug stores & `PerformanceMetricsCollector` lock contention | WP-4.2 | `[x]` |
| `scope_related` breaking `prefetch_related` (N+1) & synchronous `Promise.get()` DataLoader N+1 | WP-0.2, WP-5.1 | `[x]` |
| Pagination unconditional `SELECT COUNT(*)`, `<relation>_stats`/`rowPermissions` N+1, RBAC `*_id` | WP-1.4, WP-5.1, WP-5.2 | `[x]` |
| Property filter order, duplicate `SearchVector`, `quick` `icontains` tuning, `only()` guard safety | WP-5.1, WP-5.2 | `[x]` |
| `exporting/` full-table PK materialization, `excel` style allocation, `importing` & nested batching | WP-5.3 | `[x]` |
| `ProtectedMediaAPIView` scan/rate-limit/header, `control_center` sync media walk, heavy `/health/ready/` | WP-3.1 | `[x]` |
| Webhook allowlist intersection, OAuth token cache, disabled-signal overhead, async dataclass serialization | WP-3.2 | `[x]` |
| Audit `user_id` UUID migration, `LogFrontendAuditMutation`, `EventBus` sink isolation, `DatabaseSink` batching | WP-3.2 | `[x]` |
| `setup_security_command` `PyJWT`, `security_check.py` mismatches, `BackupManager`, `apps.py-tpl` | WP-0.3, WP-3.3 | `[x]` |
