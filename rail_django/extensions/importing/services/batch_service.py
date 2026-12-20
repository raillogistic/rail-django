"""Batch persistence service for import lifecycle storage."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from ..models import ImportBatch, ImportBatchStatus, ImportRow, ImportRowStatus
from ..types import ImportRowPatch
from .access_control import _has_permission, _to_user_id


def create_import_batch(
    *,
    app_label: str,
    model_name: str,
    template_id: str,
    template_version: str,
    uploaded_by_user_id: str,
    file_name: str,
    file_format: str,
) -> ImportBatch:
    return ImportBatch.objects.create(
        app_label=app_label,
        model_name=model_name,
        template_id=template_id,
        template_version=template_version,
        uploaded_by_user_id=uploaded_by_user_id,
        file_name=file_name,
        file_format=file_format,
        status=ImportBatchStatus.UPLOADED,
    )


def get_import_batch(batch_id: str, *, include_relations: bool = False) -> ImportBatch | None:
    qs = ImportBatch.objects
    if include_relations:
        qs = qs.select_related().prefetch_related("rows", "issues", "simulation_snapshots")
    return qs.filter(id=batch_id).first()


def list_import_batches(
    *,
    page: int = 1,
    per_page: int = 50,
    app_label: str | None = None,
    model_name: str | None = None,
    status: str | None = None,
    user: Any = None,
) -> tuple[int, list[ImportBatch]]:
    """List batches, limited to the models ``user`` may import when given."""
    safe_page = max(1, page)
    safe_per_page = max(1, min(per_page, 200))

    queryset = ImportBatch.objects.only(
        "id",
        "app_label",
        "model_name",
        "template_id",
        "template_version",
        "uploaded_by_user_id",
        "status",
        "total_rows",
        "valid_rows",
        "invalid_rows",
        "create_rows",
        "update_rows",
        "committed_rows",
        "created_at",
        "updated_at",
        "submitted_at",
        "committed_at",
    ).order_by("-updated_at", "-created_at")
    if app_label:
        queryset = queryset.filter(app_label=app_label)
    if model_name:
        queryset = queryset.filter(model_name=model_name)
    if status:
        queryset = queryset.filter(status=status)

    if user is not None and not getattr(user, "is_superuser", False):
        owner_id = _to_user_id(user)
        if not owner_id:
            return 0, []
        queryset = queryset.filter(uploaded_by_user_id=owner_id)
        models = ImportBatch.objects.order_by().values_list("app_label", "model_name")
        allowed = Q(pk__in=[])
        for batch_app, batch_model in models.distinct():
            if _has_permission(user, batch_app, batch_model):
                allowed |= Q(app_label=batch_app, model_name=batch_model)
        queryset = queryset.filter(allowed)

    total = queryset.count()
    start = max(0, (safe_page - 1) * safe_per_page)
    end = start + safe_per_page
    return total, list(queryset[start:end])


@transaction.atomic
def patch_import_rows(batch: ImportBatch, patches: Iterable[ImportRowPatch]) -> list[ImportRow]:
    patch_list = list(patches)
    if not patch_list:
        return []
    edited_by_row = {patch["row_number"]: patch["edited_values"] for patch in patch_list}
    rows_by_number = {
        row.row_number: row
        for row in ImportRow.objects.select_for_update().filter(
            batch=batch,
            row_number__in=list(edited_by_row.keys()),
        )
    }
    now = timezone.now()
    touched_rows: list[ImportRow] = []
    for patch in patch_list:
        row = rows_by_number.get(patch["row_number"])
        if row is None:
            continue
        row.edited_values = patch["edited_values"]
        row.updated_at = now
        touched_rows.append(row)

    if touched_rows:
        ImportRow.objects.bulk_update(
            touched_rows, ["edited_values", "updated_at"], batch_size=500
        )
        batch.status = ImportBatchStatus.REVIEWING
        batch.save(update_fields=["status", "updated_at"])

    return touched_rows


def recompute_batch_counters(batch: ImportBatch) -> ImportBatch:
    counters = ImportRow.objects.filter(batch=batch).aggregate(
        total_rows=Count("id"),
        valid_rows=Count("id", filter=Q(status=ImportRowStatus.VALID)),
        invalid_rows=Count("id", filter=Q(status=ImportRowStatus.INVALID)),
        create_rows=Count("id", filter=Q(action="CREATE")),
        update_rows=Count("id", filter=Q(action="UPDATE")),
    )

    batch.total_rows = counters["total_rows"] or 0
    batch.valid_rows = counters["valid_rows"] or 0
    batch.invalid_rows = counters["invalid_rows"] or 0
    batch.create_rows = counters["create_rows"] or 0
    batch.update_rows = counters["update_rows"] or 0
    batch.save(
        update_fields=[
            "total_rows",
            "valid_rows",
            "invalid_rows",
            "create_rows",
            "update_rows",
            "updated_at",
        ]
    )
    return batch
