# Report assistant

A user asks for a report in plain language, reviews it, refines it, then saves it and
exports it to Excel. The AI never writes SQL or code: it fills in a small form made of
names from a catalogue you declare. The server checks that form at every run, with the
rights of the person who asks.

## Add it to an application

1. Register the API and the function that calls your AI:

```python
RAIL_DJANGO_GRAPHQL = {"schema_settings": {
    "query_extensions": ["rail_django.extensions.reporting.assistant.schema.ReportAssistantQuery"],
    "mutation_extensions": ["rail_django.extensions.reporting.assistant.schema.ReportAssistantMutation"],
}}

RAIL_DJANGO_REPORTING = {"assistant": {
    "provider": "apps.ai.ask",          # messages -> dict (the JSON object of the AI)
    "available": "apps.ai.is_ready",    # optional: () -> bool
    "time_zone": "Africa/Algiers",      # days and months of the users; default TIME_ZONE
    "questions_per_hour": 20,           # per user, one at a time
    "runs_per_minute": 30,              # per user: saved reports opened or exported
}}
```

2. Declare what may be questioned in `<app>/report_sources.py` (loaded at startup):

```python
from rail_django.extensions.reporting.assistant import ReportSource, SourceField, register_source

register_source(ReportSource(
    code="invoices",
    title="Factures",
    model=Invoice,
    scopes=("finance",),
    access=lambda user: user.groups.filter(name="accountant").exists(),
    annotate=lambda queryset, user: queryset.annotate(remaining=F("amount") - F("paid")),
    always_group_by=("currency",),
    description="Une ligne par facture client. « Dettes », « impayés » = remaining > 0",
    examples=(
        ("les dettes par client", {
            "columns": ["customer"], "measures": [{"function": "sum", "field": "remaining"}],
            "filters": [{"field": "remaining", "op": "gt", "value": 0}],
            "sort": [{"by": "remaining_sum", "direction": "desc"}],
        }),
    ),
    fields=(
        SourceField("customer", "Client", path="customer__name", help="Nom du client."),
        SourceField("date", "Date", help="Date de la facture, pas du paiement."),
        SourceField("currency", "Devise", help="Devise de la facture."),
        SourceField("remaining", "Reste à payer", kind="money", help="0 = facture soldée."),
    ),
))
```

3. Run `python manage.py migrate` (table `ReportingSavedQuery`) and place
   `<ReportAssistant scope="finance" />` from rail-react in a page.

A scope is one place where the assistant appears. A source may belong to several.

## Get good answers

The AI knows nothing of your business except what the source tells it:

- `description`: what one row is, the words users say and what they mean here, the usual
  filters, and which other source to prefer for another need.
- `access` on a column hides it from users of the source who must not read it.
- An empty report names the filter that matches nothing. On PostgreSQL, text filters ignore case and accents.
- `help` on every column: meaning of each status, what an empty value means, which date or
  amount to use by default. The codes of a `choice` are listed for you.
- `examples`: real requests with the right form. The form is checked with the user's rights
  before it is shown to the AI; a wrong one is silently left out, so test them.
- Let the model reason if it can: it is the job of your `provider` function.

« Améliorer la demande » rewrites the user's text with the vocabulary of the sources. It runs
nothing, and counts as one question.

A report grouped by month, quarter or year can show the periods as columns (`"pivot":
"date.month"`), followed by the total and the average per period. Periods without any record
count as zero; those before the first or after the last one are not counted.

## Rules a source must follow

The startup stops when one is broken:

- `access(user)` is required and must return exactly `True`.
- The model must have `filter_reporting_queryset(queryset, user)`: the rows of this user.
- A path may follow foreign keys, never a to-many relation. It would multiply the amounts
  and skip the row limits of the other table.
- **A path through a foreign key shows that column for every visible row, without the row
  rule of the other table.** Only declare columns that may be read with the record.
- `annotate` must not join a to-many relation either: use a subquery. This one cannot be
  checked for you.

Columns hidden from the user by field permissions leave the catalogue by themselves.

## What protects the data

- Form: closed lists of sources, columns, functions and operators; no regex, formula or
  SQL; values checked by type; unknown keys refused.
- Query: always a `SELECT`, 10 seconds at most, in a transaction that is rolled back and,
  on PostgreSQL, read-only for the database itself.
- Load: one question at a time per user, and a limit on questions and on reports run. They are
  counted under a lock on the user's row, so parallel requests cannot pass them.
- Size: 200 rows on screen, 5,000 in Excel, with a notice when rows are left out.
- Saved reports hold the form, never data. Only their author can open them, and they are
  checked again with the author's current rights.
- The AI provider receives the question, earlier exchanges of the conversation, and the
  names and choices of the columns. It never receives rows or amounts.
- Questions, runs, saves, exports and refusals go to the audit log.
