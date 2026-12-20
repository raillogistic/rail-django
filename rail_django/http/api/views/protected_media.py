"""Protected MEDIA_ROOT file delivery for authenticated frontend clients."""

import mimetypes
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.http import FileResponse, Http404, HttpResponse
from graphql import GraphQLError

from rail_django.extensions.exporting.security import export_resolve_info
from rail_django.extensions.importing.models import ImportBatch
from rail_django.extensions.importing.services import (
    require_batch_access,
    require_import_access,
)
from rail_django.extensions.importing.services.error_report import REPORT_DIRECTORY
from rail_django.generators.related_access import get_visible_instance
from rail_django.security.field_permissions import is_path_readable
from rail_django.utils.sanitization import sanitize_filename

from .base import BaseAPIView

_SAFE_INLINE_TYPES = {
    "application/pdf",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/plain",
}


_FILE_FIELDS_CACHE: tuple[str, int, list[models.FileField]] | None = None


class ProtectedMediaAPIView(BaseAPIView):
    """Serve MEDIA_ROOT files through the authenticated schema API."""

    auth_required = True
    ignore_schema_api_auth_setting = True
    rate_limit_enabled = True
    http_method_names = ["get", "options"]

    @staticmethod
    def _resolve_media_root() -> Path | None:
        configured = str(getattr(settings, "MEDIA_ROOT", "") or "").strip()
        if not configured:
            return None
        try:
            return Path(configured).expanduser().resolve()
        except Exception:
            return None

    @staticmethod
    def _normalize_relative_path(raw_path: str) -> Path | None:
        text = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
        if not text:
            return None

        segments = [
            segment
            for segment in text.split("/")
            if segment and segment not in {".", ".."}
        ]
        if not segments:
            return None
        return Path(*segments)

    def _can_open(self, request, name: str, media_root: Path) -> bool:
        """
        Allow a file to users who may read the record and the field holding it.

        A file that no record holds (an old version, another user's export) is
        limited to superusers. Exports have their own download endpoints.
        """
        user = request.user
        if user.is_superuser:
            return True
        directory, _, report = name.partition("/")
        if directory == REPORT_DIRECTORY:
            return self._can_open_import_report(user, report)

        schema_name = getattr(request, "schema_name", None) or "default"
        info = export_resolve_info(request)
        for field in self._file_fields(name, media_root):
            model = field.model
            holders = model._default_manager.filter(**{field.name: name})
            for pk in holders.values_list("pk", flat=True)[:20]:
                if isinstance(user, model) and pk == user.pk:
                    return True
                try:
                    if get_visible_instance(
                        info, model, pk, schema_name
                    ) and is_path_readable(user, model, field.name):
                        return True
                except GraphQLError:
                    continue
        return False

    @staticmethod
    def _can_open_import_report(user, report: str) -> bool:
        batch_id = report.removeprefix("import-errors-").removesuffix(".csv")
        try:
            batch = ImportBatch.objects.filter(pk=batch_id).first()
            if batch is None:
                return False
            require_batch_access(user, batch)
        except (ValidationError, PermissionDenied):
            return False
        return True

    @staticmethod
    def _file_fields(name: str, media_root: Path) -> list[models.FileField]:
        """File fields stored under MEDIA_ROOT, the most likely holder first."""
        global _FILE_FIELDS_CACHE
        all_models = getattr(apps, "all_models", None) or {}
        model_count = sum(len(app_models) for app_models in all_models.values())
        cached = _FILE_FIELDS_CACHE
        if cached is not None and cached[0] == str(media_root) and cached[1] == model_count:
            fields = cached[2]
        else:
            fields = []
            for model in apps.get_models():
                for field in model._meta.local_fields:
                    if not isinstance(field, models.FileField):
                        continue
                    location = getattr(field.storage, "location", None)
                    if location and Path(location).resolve() == media_root:
                        fields.append(field)
            _FILE_FIELDS_CACHE = (str(media_root), model_count, fields)

        def is_unlikely(field: models.FileField) -> bool:
            prefix = field.upload_to if isinstance(field.upload_to, str) else ""
            return not prefix or not name.startswith(prefix.partition("%")[0])

        return sorted(fields, key=is_unlikely)

    def get(self, request, file_path: str) -> HttpResponse:
        media_root = self._resolve_media_root()
        if media_root is None or not media_root.exists() or not media_root.is_dir():
            return self.error_response("Media root not available", status=404)

        relative_path = self._normalize_relative_path(file_path)
        if relative_path is None:
            raise Http404("File not found")

        resolved_file = (media_root / relative_path).resolve()
        try:
            resolved_file.relative_to(media_root)
        except ValueError as exc:
            raise Http404("File not found") from exc

        if not resolved_file.is_file():
            raise Http404("File not found")

        if not self._can_open(request, relative_path.as_posix(), media_root):
            raise Http404("File not found")

        content_type, _ = mimetypes.guess_type(str(resolved_file))
        response = FileResponse(
            open(resolved_file, "rb"),
            content_type=content_type or "application/octet-stream",
        )
        # An uploaded page opened in the browser would run its scripts as this site.
        disposition = "inline" if content_type in _SAFE_INLINE_TYPES else "attachment"
        safe_filename = sanitize_filename(resolved_file.name).replace('"', "")
        response["Content-Disposition"] = (
            f'{disposition}; filename="{safe_filename}"'
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
