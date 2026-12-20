"""Error report generation for import issues."""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path

from django.conf import settings

from rail_django.utils.sanitization import sanitize_spreadsheet_value

from ..models import ImportBatch


REPORT_DIRECTORY = "import-reports"


def _report_directory() -> Path:
    media_root = getattr(settings, "MEDIA_ROOT", "") or tempfile.gettempdir()
    report_dir = Path(media_root) / REPORT_DIRECTORY
    report_dir.mkdir(parents=True, exist_ok=True)
    return report_dir


def generate_error_report(batch: ImportBatch) -> str:
    """Generate CSV issue report for a batch and return report path."""
    report_dir = _report_directory()
    file_name = f"import-errors-{batch.id}.csv"
    file_path = report_dir / file_name

    with file_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "rowNumber",
                "fieldPath",
                "code",
                "severity",
                "stage",
                "message",
                "suggestedFix",
            ]
        )
        for issue in batch.issues.all().order_by("row_number", "created_at"):
            writer.writerow(
                [
                    issue.row_number or "",
                    sanitize_spreadsheet_value(issue.field_path or ""),
                    sanitize_spreadsheet_value(issue.code),
                    sanitize_spreadsheet_value(issue.severity),
                    sanitize_spreadsheet_value(issue.stage),
                    sanitize_spreadsheet_value(issue.message),
                    sanitize_spreadsheet_value(issue.suggested_fix or ""),
                ]
            )

    batch.error_report_path = str(file_path)
    batch.save(update_fields=["error_report_path", "updated_at"])
    return str(file_path)

