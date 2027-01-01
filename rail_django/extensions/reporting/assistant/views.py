"""Excel files of saved and previewed report assistant reports."""

from __future__ import annotations

import json

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.urls import path
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.views import View

from ...auth.decorators import jwt_optional
from ...excel.access import _resolve_request_user
from ...excel.builder import render_excel
from ..types import ReportingError
from .service import NOT_FOUND, ReportAssistant

CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _excel_response(title: str, sheets: dict[str, list[list]]) -> HttpResponse:
    response = HttpResponse(render_excel(sheets, config={"date_format": "DD/MM/YYYY"}), content_type=CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{slugify(title)[:80] or "etat"}.xlsx"'
    return response


@method_decorator(jwt_optional, name="dispatch")
class ReportAssistantExcelView(View):
    http_method_names = ["get"]

    def get(self, request: HttpRequest, scope: str, pk: int) -> HttpResponse:
        user = _resolve_request_user(request)
        if not user or not user.is_authenticated:
            return JsonResponse({"error": "Authentification requise."}, status=401)
        request.user = user
        try:
            title, sheets = ReportAssistant(request, scope).workbook(pk)
        except ReportingError as error:
            return JsonResponse({"error": "Export refusé", "detail": str(error)}, status=404 if str(error) == NOT_FOUND else 400)
        return _excel_response(title, sheets)


@method_decorator(jwt_optional, name="dispatch")
class ReportAssistantExportSpecView(View):
    """Export an unsaved preview spec directly after strict server-side validation."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, scope: str) -> HttpResponse:
        user = _resolve_request_user(request)
        if not user or not user.is_authenticated:
            return JsonResponse({"error": "Authentification requise."}, status=401)
        request.user = user
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({"error": "Export refusé", "detail": "Requête JSON invalide."}, status=400)
        if not isinstance(body, dict) or "spec" not in body:
            return JsonResponse({"error": "Export refusé", "detail": "Spécification d'état manquante."}, status=400)
        try:
            title, sheets = ReportAssistant(request, scope).workbook_for_spec(body["spec"], body.get("title", "État"))
        except ReportingError as error:
            return JsonResponse({"error": "Export refusé", "detail": str(error)}, status=400)
        return _excel_response(title, sheets)


def report_assistant_urlpatterns() -> list:
    return [
        path("report-assistant/<slug:scope>/excel/", ReportAssistantExportSpecView.as_view(), name="report-assistant-export-spec"),
        path("report-assistant/<slug:scope>/<int:pk>/excel/", ReportAssistantExcelView.as_view(), name="report-assistant-excel"),
    ]


__all__ = ["report_assistant_urlpatterns"]
