"""CSV/XLSX parser with import limits and header validation."""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from datetime import date, datetime, time
from pathlib import Path
import re
from typing import Any
import zipfile

from django.conf import settings

from ..constants import ImportIssueCode
from ..types import ParsedImportFile
from .errors import ImportServiceError

try:
    from openpyxl import load_workbook
except Exception:  # pragma: no cover
    load_workbook = None

_MAX_ZIP_ENTRIES = 200
_MAX_ZIP_RATIO = 100
_MAX_XML_ENTRY_BYTES = 10 * 1024 * 1024
_XML_DANGEROUS_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _read_uploaded_file(
    uploaded_file: Any, *, max_file_size_bytes: int | None = None
) -> bytes:
    if uploaded_file is None:
        raise ImportServiceError(
            ImportIssueCode.INVALID_FILE_FORMAT,
            "Missing uploaded file.",
        )
    if isinstance(uploaded_file, str):
        return uploaded_file.encode("utf-8")
    if isinstance(uploaded_file, (bytes, bytearray)):
        return bytes(uploaded_file)
    if isinstance(uploaded_file, Mapping):
        for key in ("file", "originFileObj", "raw", "value"):
            nested = uploaded_file.get(key)
            if hasattr(nested, "read"):
                uploaded_file = nested
                break
        else:
            raise ImportServiceError(
                ImportIssueCode.INVALID_FILE_FORMAT,
                "Uploaded file payload is invalid. Expected a binary uploaded file.",
            )
    if max_file_size_bytes is not None:
        declared_size = getattr(uploaded_file, "size", None)
        if isinstance(declared_size, int) and declared_size > max_file_size_bytes:
            raise ImportServiceError(
                ImportIssueCode.FILE_TOO_LARGE,
                f"Uploaded file exceeds {max_file_size_bytes} bytes.",
            )
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    if not hasattr(uploaded_file, "read"):
        raise ImportServiceError(
            ImportIssueCode.INVALID_FILE_FORMAT,
            "Uploaded file payload is invalid. Expected a readable file object.",
        )
    if max_file_size_bytes is not None:
        try:
            content = uploaded_file.read(max_file_size_bytes + 1)
        except TypeError:
            content = uploaded_file.read()
    else:
        content = uploaded_file.read()
    if isinstance(content, str):
        raw = content.encode("utf-8")
    else:
        raw = bytes(content or b"")
    if max_file_size_bytes is not None and len(raw) > max_file_size_bytes:
        raise ImportServiceError(
            ImportIssueCode.FILE_TOO_LARGE,
            f"Uploaded file exceeds {max_file_size_bytes} bytes.",
        )
    return raw


def _validate_size(content: bytes, max_file_size_bytes: int) -> None:
    if len(content) > max_file_size_bytes:
        raise ImportServiceError(
            ImportIssueCode.FILE_TOO_LARGE,
            f"Uploaded file exceeds {max_file_size_bytes} bytes.",
        )


def _parse_csv(content: bytes, *, max_rows: int) -> tuple[list[str], list[dict[str, Any]]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")

    # Excel writes ";" where the comma is the decimal separator, as in French.
    header_line = text.partition("\n")[0]
    delimiter = max(",;\t", key=header_line.count)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    headers = [str(header).strip() for header in (reader.fieldnames or []) if header]
    if not headers:
        raise ImportServiceError(
            ImportIssueCode.MISSING_REQUIRED_COLUMN,
            "CSV header row is missing.",
        )

    rows: list[dict[str, Any]] = []
    for row in reader:
        if len(rows) >= max_rows:
            raise ImportServiceError(
                ImportIssueCode.ROW_LIMIT_EXCEEDED,
                f"File exceeds row limit of {max_rows}.",
            )
        normalized: dict[str, Any] = {}
        for key in headers:
            normalized[key] = row.get(key)
        if any(value not in (None, "") for value in normalized.values()):
            rows.append(normalized)
    return headers, rows


def _plain_cell(value: Any) -> Any:
    """Rows are stored as JSON, which has no date type."""
    if isinstance(value, datetime) and value.time() == time.min:
        value = value.date()
    return value.isoformat() if isinstance(value, (date, time)) else value


def _validate_xlsx_archive(content: bytes, *, max_compressed_bytes: int) -> None:
    if getattr(settings, "RAIL_DJANGO_IMPORTING_REQUIRE_DEFUSEDXML", False):
        try:
            import defusedxml  # type: ignore  # noqa: F401
        except ImportError as exc:
            raise ImportServiceError(
                ImportIssueCode.INVALID_FILE_FORMAT,
                "XLSX parsing requires defusedxml when strict XML validation is enabled.",
            ) from exc

    max_uncompressed = max(max_compressed_bytes * 10, 50 * 1024 * 1024)
    try:
        with zipfile.ZipFile(io.BytesIO(content), "r") as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_ZIP_ENTRIES:
                raise ImportServiceError(
                    ImportIssueCode.FILE_TOO_LARGE,
                    "XLSX archive exceeds maximum entry count.",
                )
            total_uncompressed = 0
            for info in infos:
                if info.flag_bits & 0x1:
                    raise ImportServiceError(
                        ImportIssueCode.INVALID_FILE_FORMAT,
                        "Encrypted XLSX archives are not supported.",
                    )
                if ".." in Path(info.filename).parts or info.filename.startswith(("/", "\\")):
                    raise ImportServiceError(
                        ImportIssueCode.INVALID_FILE_FORMAT,
                        "Unsafe entry path in XLSX archive.",
                    )
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > max_uncompressed:
                    raise ImportServiceError(
                        ImportIssueCode.FILE_TOO_LARGE,
                        "XLSX uncompressed size exceeds safety limit.",
                    )
                if info.compress_size > 0 and info.file_size > 1024 * 1024:
                    if (info.file_size / info.compress_size) > _MAX_ZIP_RATIO:
                        raise ImportServiceError(
                            ImportIssueCode.FILE_TOO_LARGE,
                            "XLSX compression ratio exceeds safety limit.",
                        )
                lower_name = info.filename.lower()
                if lower_name.endswith((".xml", ".rels")):
                    if info.file_size > _MAX_XML_ENTRY_BYTES:
                        raise ImportServiceError(
                            ImportIssueCode.FILE_TOO_LARGE,
                            "XLSX XML entry exceeds safety limit.",
                        )
                    with archive.open(info, "r") as entry_handle:
                        xml_bytes = entry_handle.read(_MAX_XML_ENTRY_BYTES + 1)
                    if len(xml_bytes) > _MAX_XML_ENTRY_BYTES:
                        raise ImportServiceError(
                            ImportIssueCode.FILE_TOO_LARGE,
                            "XLSX XML entry exceeds safety limit.",
                        )
                    if _XML_DANGEROUS_RE.search(xml_bytes):
                        raise ImportServiceError(
                            ImportIssueCode.INVALID_FILE_FORMAT,
                            "Forbidden DTD/ENTITY declaration in XLSX archive.",
                        )
    except ImportServiceError:
        raise
    except zipfile.BadZipFile as exc:
        raise ImportServiceError(
            ImportIssueCode.INVALID_FILE_FORMAT,
            "Uploaded XLSX file is not a valid archive.",
        ) from exc


def _parse_xlsx(
    content: bytes, *, max_rows: int, max_file_size_bytes: int = 10 * 1024 * 1024
) -> tuple[list[str], list[dict[str, Any]]]:
    if load_workbook is None:
        raise ImportServiceError(
            ImportIssueCode.INVALID_FILE_FORMAT,
            "XLSX parsing is unavailable because openpyxl is not installed.",
        )

    _validate_xlsx_archive(content, max_compressed_bytes=max_file_size_bytes)
    workbook = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    try:
        sheet = workbook.active
        header_row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), None)
        indexed_headers: list[tuple[int, str]] = []
        for column_index, header_value in enumerate(header_row or []):
            if header_value is None:
                continue
            header_name = str(header_value).strip()
            if not header_name:
                continue
            indexed_headers.append((column_index, header_name))
        if not indexed_headers:
            raise ImportServiceError(
                ImportIssueCode.MISSING_REQUIRED_COLUMN,
                "XLSX header row is missing.",
            )
        headers = [header_name for _column_index, header_name in indexed_headers]

        rows: list[dict[str, Any]] = []
        for values in sheet.iter_rows(min_row=2, values_only=True):
            if len(rows) >= max_rows:
                raise ImportServiceError(
                    ImportIssueCode.ROW_LIMIT_EXCEEDED,
                    f"File exceeds row limit of {max_rows}.",
                )
            row = {
                header_name: _plain_cell(values[column_index])
                if column_index < len(values)
                else None
                for column_index, header_name in indexed_headers
            }
            if any(value not in (None, "") for value in row.values()):
                rows.append(row)
        return headers, rows
    finally:
        workbook.close()


def parse_uploaded_file(
    uploaded_file: Any,
    *,
    file_format: str,
    max_rows: int,
    max_file_size_bytes: int,
) -> ParsedImportFile:
    content = _read_uploaded_file(
        uploaded_file, max_file_size_bytes=max_file_size_bytes
    )
    _validate_size(content, max_file_size_bytes=max_file_size_bytes)

    normalized_format = str(file_format).upper()
    if normalized_format == "CSV":
        headers, rows = _parse_csv(content, max_rows=max_rows)
    elif normalized_format == "XLSX":
        headers, rows = _parse_xlsx(
            content, max_rows=max_rows, max_file_size_bytes=max_file_size_bytes
        )
    else:
        raise ImportServiceError(
            ImportIssueCode.INVALID_FILE_FORMAT,
            f"Unsupported file format '{file_format}'.",
        )

    return ParsedImportFile(
        headers=headers,
        rows=rows,
        file_format=normalized_format,
        file_name=getattr(uploaded_file, "name", "upload"),
        file_size_bytes=len(content),
    )
