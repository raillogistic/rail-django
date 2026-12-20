# Platform security update (December 2026)

Behavior changes to check when you upgrade. Run `python manage.py migrate`.

## Accounts and rights

- The `register` mutation is off. Set `schema_settings.enable_registration` to `True`
  to let anyone create an account.
- Changing a schema through `/api/v1/schemas/` or `/api/v1/management/` needs a
  superuser or the permissions in `GRAPHQL_SCHEMA_API_REQUIRED_PERMISSIONS`. Staff
  users can still read. The detailed list needs staff.
- `healthStatus`, `schemaHealth`, `systemMetrics` and `performance` need a staff user,
  unless `HEALTH_DIAGNOSTICS_PUBLIC` is on.
- `myPermissions` reports what the API allows: the operation guard, else the Django
  permission. A guard condition that depends on the record counts as met.

## Files

- PDF and Excel templates return 404 for a record the user cannot see (tenant and custom
  `retrieve` resolver). A template without `roles`, `permissions` or `guard` follows the
  rule for reading the record.
- Export, PDF and Excel job files are deleted by the next job once they expire.
- Set `VIRUS_SCANNING_ENABLED = True` to scan GraphQL uploads with ClamAV. A file that
  cannot be checked is refused.

## Queries and text

- Text is stored as typed: `Tuyau <DN50>` and `l'eau & le gaz` are no longer cut or
  changed. Pages must escape it when they show it, as React and Django templates do.
- Depth and size limits apply to every operation: `performance_settings.max_query_depth`
  (10), `security_settings.max_field_count` (1000), `max_aliases` (200) and
  `max_batch_size` (10). List names in `limited_query_fields` to limit only those.
- `performance_settings.query_timeout` (30 seconds, `0` for none) stops a query between
  two fields. One slow SQL statement still runs to its end: use the database's own
  statement timeout for that.
- The text of an unexpected error goes to the log; the client gets "Internal server
  error". Raise `GraphQLError`, `ValidationError`, `PermissionDenied` or `ValueError` for
  messages meant for the user.

## Audit and blocking

- Audit events hold a hash of the session key. Keys stored before are hashed by a
  migration, but stay readable in old `audit.log` files: delete those files, or end the
  open sessions.
- `python manage.py audit_management cleanup` uses `AUDIT_RETENTION_DAYS`. Schedule it:
  nothing deletes old events by itself.
- Set `RAIL_DJANGO_TRUSTED_PROXIES` to your proxy's address. Without it, failed logins
  seen through a proxy do not block the address, because it is shared by everyone.

## Webhooks, subscriptions, tasks

- Without `include_models`, webhooks skip the models of Django and Rail Django (sessions,
  users, permissions). List them by name to send them.
- Webhooks, their auth URLs and `AUDIT_WEBHOOK_URL` must use https and a public address
  (http is accepted only with `DEBUG`). For an internal server, list its host name in
  `RAIL_DJANGO_INTERNAL_WEBHOOK_HOSTS`, e.g. `["siem.local"]`.
- An open subscription reloads its user at most every 5 seconds, so removed rights take
  up to 5 seconds to apply there. `GRAPHQL_SUBSCRIPTION_USER_CACHE_TTL = 0` makes it immediate.
- Subscription events follow the rights of the single-record query. A deletion is not
  announced to ordinary users when the model has a custom `retrieve` or `list` resolver.
- A failed task is not run again unless `max_retries` is set.
- `multitenancy_settings.isolation_mode` other than `row` raises an error: it separated
  nothing.
