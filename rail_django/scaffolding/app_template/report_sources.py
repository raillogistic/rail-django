"""What the AI report assistant may read in this app (loaded at startup).

Nothing is readable until you declare it. The model needs a classmethod
`filter_reporting_queryset(cls, queryset, user)` returning the rows of this user.
Rules: docs/extensions/report-assistant.md

from rail_django.extensions.reporting.assistant import ReportSource, SourceField, register_source

from .models import Invoice

register_source(ReportSource(
    code="invoices",
    title="Invoices",
    model=Invoice,
    scopes=("finance",),  # <ReportAssistant scope="finance" />
    access=lambda user: user.has_perm("billing.view_invoice"),
    # The AI only knows what `description`, `help` and `examples` tell it.
    description="One row per invoice. Unpaid = status sent",
    examples=(("unpaid invoices", {"columns": ["customer", "amount"], "filters": [{"field": "status", "op": "eq", "value": "sent"}]}),),
    fields=(
        SourceField("customer", "Customer", path="customer__name", help="Name of the customer."),
        SourceField("status", "Status", help="sent = waiting for payment."),
        SourceField("date", "Date", help="Invoice date, not payment date."),
        SourceField("amount", "Amount", help="Full amount, tax included."),
    ),
))
"""
