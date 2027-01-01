"""Private reports saved from the report assistant."""

from __future__ import annotations

from django.conf import settings
from django.db import models


class ReportingSavedQuery(models.Model):
    """
    A checked report form. It holds no data and is checked again at each run.

    Kept out of the generated GraphQL API (`_SYSTEM_EXCLUDED_MODEL_NAMES`): only the
    assistant reads and writes it, always through the owner.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", verbose_name="Auteur"
    )
    scope = models.CharField(max_length=60, verbose_name="Application")
    title = models.CharField(max_length=140, verbose_name="Titre")
    question = models.TextField(blank=True, verbose_name="Demande")
    spec = models.JSONField(default=dict, verbose_name="Forme")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Creation")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Mise a jour")

    class Meta:
        app_label = "rail_django"
        verbose_name = "Etat enregistre"
        verbose_name_plural = "Etats enregistres"
        ordering = ["title", "pk"]
        indexes = [models.Index(fields=["owner", "scope"], name="rail_savedquery_owner_scope")]

    @classmethod
    def filter_reporting_queryset(cls, queryset: models.QuerySet, user) -> models.QuerySet:
        """A BI dataset built on this table shows each reader their own reports only."""
        return queryset.filter(owner_id=getattr(user, "pk", None))

    def __str__(self) -> str:
        return self.title


__all__ = ["ReportingSavedQuery"]
