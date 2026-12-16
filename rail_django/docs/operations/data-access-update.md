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

## Roles

- Syncing roles to Django groups only adds permissions. To take a permission away
  from an existing group, remove it from the role **and** from the group.
- Permission decisions are invalidated when a user, group or membership changes.
  Projects no longer need `rail_django.security` in `INSTALLED_APPS` for this.

## Exports

- `require_field_permissions` is now `True` by default, and masked fields are refused.
- `presets` apply without other filters and in background exports.
- Numbers are exported as numbers.
