"""What the AI report assistant may read in the store. A column absent from here cannot be read."""

from django.db.models import F
from rail_django.extensions.reporting.assistant import (
    ReportSource,
    SourceField,
    register_source,
)

from .models import Order, Product

register_source(
    ReportSource(
        code="products",
        title="Products",
        model=Product,
        scopes=("store",),
        access=lambda user: user.has_perm("store.view_product"),
        always_group_by=("currency",),
        # The AI only knows what `description`, `help` and `examples` tell it.
        description="One row per product of the catalog. Sales are in orders",
        examples=(
            (
                "products out of stock",
                {"columns": ["sku", "name", "category"], "filters": [{"field": "stock", "op": "eq", "value": 0}]},
            ),
        ),
        fields=(
            SourceField("sku", "SKU", help="Unique product code."),
            SourceField("name", "Product", help="Commercial name."),
            SourceField("category", "Category", path="category__name", help="Product family."),
            SourceField("currency", "Currency", help="Currency of the price."),
            SourceField("price", "Price", help="Current unit selling price."),
            SourceField("stock", "Stock", path="inventory_count", help="Units in stock; 0 = out of stock."),
            SourceField("is_active", "Active", help="No = withdrawn from sale."),
        ),
    )
)

register_source(
    ReportSource(
        code="orders",
        title="Orders",
        model=Order,
        scopes=("store",),
        # Amounts need their own permission. Customer details (PII) are left out on purpose.
        access=lambda user: user.has_perms(["store.view_order", "store.view_financials"]),
        annotate=lambda queryset, user: queryset.annotate(
            balance=F("total_amount") - F("paid_amount")
        ),
        # Amounts in different currencies are never added together.
        always_group_by=("currency",),
        description="One row per order. For sales, leave out draft, cancelled and refunded",
        examples=(
            (
                "sales per month this year",
                {
                    "columns": ["placed_at.month"],
                    "measures": [{"function": "sum", "field": "total"}],
                    "filters": [
                        {"field": "status", "op": "in", "value": ["placed", "paid", "fulfilled"]},
                        {"field": "placed_at", "op": "period", "value": "this_year"},
                    ],
                    "sort": [{"by": "placed_at_month"}],
                },
            ),
        ),
        fields=(
            SourceField("number", "Order number", path="order_number", help="Unique order number."),
            SourceField("status", "Status", help="paid = paid, not shipped yet; fulfilled = shipped."),
            SourceField("placed_at", "Placed on", help="Date of the sale, for any period."),
            SourceField("currency", "Currency", help="Currency of the amounts."),
            SourceField("total", "Total", path="total_amount", help="Full amount, tax and shipping included."),
            SourceField("paid", "Paid", path="paid_amount", help="Amount already received."),
            SourceField("balance", "Balance due", kind="money", help="Total minus paid; 0 = settled."),
        ),
    )
)
