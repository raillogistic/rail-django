# Data access update (December 2026)

Behavior changes to check when you upgrade.

## Queries

- A nested list (`category { posts }`), its count and its stats now follow the same
  rules as `postList`: view permission, `list` operation guard and custom `list`
  resolver. Group queries follow the `list` resolver too. A user without access gets
  `null` and an error for that field.
- Nested lists above `query_settings.max_nested_list_results` (default `2000`) are
  refused. Set it to `0` to remove the limit.
- Filtering, sorting or grouping on a field the user sees hidden or masked returns
  `Field not available`.
- An invalid regex, an unknown operator or an unknown saved filter returns an error.
  It used to be ignored, which returned every row.
- Lists are always ordered by the primary key last, so pages never overlap.
- Field permission rules written with Django names (`cost_price`) now also apply to
  nested objects and mutation results.

## Mutations

- `read_only` fields are ignored in nested and bulk payloads.
- Bulk operations save everything or nothing, and accept relation operations.
- `disconnect` refuses a child that belongs to another parent.
- A missing `price`, `cost`, `salary`... is reported to users who may write it. Only
  users who may not write the field get the fallback value.
- On PostgreSQL, updates and model actions lock the row first.

## Login and sessions

- Logout, password change and deactivation end sessions on the server. After changing
  a password, the user must log in again on every device.
- `JWT_USER_CACHE_TIMEOUT` is gone: the user is read from the database per request.
- With several workers, set `RAIL_DJANGO_SHARED_CACHE` (see
  [authentication](../security/authentication.md#several-web-workers)).
- Every `login` and `verifyMfaLogin` in a request counts towards the login limit. A
  refusal is a GraphQL error with code `RATE_LIMITED`, no longer an HTTP 429.

## Imports and forms

- Importing needs the add or change permission; viewing or being staff is not enough.
  Rows follow the same rules as the create and update mutations.
- Values are checked against the model: choices, length, format, existing relation.
- `formData` and `modelFormInitialData` need read access to the record. Fields the
  user sees hidden or masked are left out.

## Files

- `/api/v1/media/` serves a file only to users who may read the record holding it.
  Files no record holds are limited to superusers.
- Only images, PDF and plain text open in the browser; the rest is downloaded.

## Reporting

- Filters written in a dataset or a metric apply to any field. An invalid one is an
  error; it used to be ignored.
- Metrics on different relations no longer multiply each other, so some totals go
  down to their correct value.
- Python sources must be listed in `RAIL_DJANGO_REPORTING["python_callables"]`.
- Reporting roles inherit upwards (viewer, author, admin). Only administrators may
  use the generated `ReportingDataset` mutations; authors use the studio.

## Other

- `persisted_query_settings.enforce_allowlist` now also refuses queries sent without
  a hash, on every transport. An empty allowlist refuses everything.
- The `saveTableView` and `scheduleTableExport` mutations are removed: saved views
  could not be read back and exports were never produced.

## Roles

- Syncing roles to Django groups only adds permissions. To take a permission away
  from an existing group, remove it from the role **and** from the group.
- Permission decisions are invalidated when a user, group or membership changes.
  Projects no longer need `rail_django.security` in `INSTALLED_APPS` for this.

## Exports

- `require_field_permissions` is now `True` by default, and masked fields are refused.
- `presets` apply without other filters and in background exports.
- Numbers are exported as numbers.
