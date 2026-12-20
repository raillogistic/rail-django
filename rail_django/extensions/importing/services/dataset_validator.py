"""Dataset-level validation for duplicate keys and target checks."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from ..constants import ImportIssueCode
from ..models import (
    ImportBatch,
    ImportBatchStatus,
    ImportIssue,
    ImportIssueSeverity,
    ImportIssueStage,
    ImportRow,
)
from ..types import ImportTemplateDescriptor
from .batch_service import recompute_batch_counters
from .row_validator import find_targets, sync_row_issue_state


def _lookup_payload(row) -> dict[str, Any]:
    if isinstance(row.normalized_values, dict):
        return row.normalized_values
    if isinstance(row.edited_values, dict):
        return row.edited_values
    return {}


@transaction.atomic
def validate_dataset(
    *,
    batch: ImportBatch,
    descriptor: ImportTemplateDescriptor,
) -> list[ImportIssue]:
    """Run dataset-level validations and persist issues."""
    model = apps.get_model(batch.app_label, batch.model_name)
    rows = list(batch.rows.all().order_by("row_number"))
    matching_key_fields = descriptor["matching_key_fields"]

    ImportIssue.objects.filter(batch=batch, stage=ImportIssueStage.VALIDATE).delete()
    new_issues: list[ImportIssue] = []

    duplicates: dict[str, list] = defaultdict(list)
    for row in rows:
        if row.matching_key:
            duplicates[row.matching_key].append(row)

    for matching_key, duplicate_rows in duplicates.items():
        if len(duplicate_rows) < 2:
            continue
        for row in duplicate_rows:
            new_issues.append(
                ImportIssue(
                    batch=batch,
                    row=row,
                    row_number=row.row_number,
                    field_path=",".join(matching_key_fields),
                    code=ImportIssueCode.DUPLICATE_MATCHING_KEY,
                    severity=ImportIssueSeverity.ERROR,
                    message=f"Duplicate matching key '{matching_key}' in batch.",
                    stage=ImportIssueStage.VALIDATE,
                )
            )

    changed = []
    targets = find_targets(
        model, matching_key_fields, [_lookup_payload(row) for row in rows]
    )
    for row, (_matching_key, action, target_id) in zip(rows, targets):
        if (row.action, row.target_record_id) != (action, target_id):
            row.action, row.target_record_id = action, target_id
            row.updated_at = timezone.now()
            changed.append(row)
    ImportRow.objects.bulk_update(
        changed, ["action", "target_record_id", "updated_at"], batch_size=500
    )

    if new_issues:
        ImportIssue.objects.bulk_create(new_issues)

    sync_row_issue_state(batch)
    recompute_batch_counters(batch)
    batch.status = (
        ImportBatchStatus.VALIDATION_FAILED if batch.invalid_rows > 0 else ImportBatchStatus.VALIDATED
    )
    batch.save(update_fields=["status", "updated_at"])

    return list(
        ImportIssue.objects.filter(batch=batch, stage=ImportIssueStage.VALIDATE).order_by(
            "row_number", "created_at"
        )
    )
