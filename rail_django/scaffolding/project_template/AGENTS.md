# Rail-Django Project Agent Rules

## Mandatory Skill-First Rules
- **MANDATORY (`rail-stack`):** Before inspecting `rail_django/` internals or writing/editing models, `GraphQLMeta`, queries, filters, mutations, permissions, templates, or extensions, read the `rail-stack` skill (`SKILL.md`) first and open **only** the specific `references/*.md` file(s) needed for the current task.
- **Install skill if missing:** `npx skills add raillogistic/skills --skill rail-stack -g -y`
- **Source of truth:** Verify uncertain framework behavior directly in live `rail_django/` source code rather than outdated docs.

## Project Layout & Verification
- Domain apps live under `apps/`; schema & security settings live under `root/settings/`.
- Run `python manage.py check`, `python manage.py makemigrations --check --dry-run`, and targeted `python manage.py test apps.<app>` before finishing.
