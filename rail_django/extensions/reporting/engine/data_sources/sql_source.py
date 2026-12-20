"""
Raw SQL data source adapter.

This adapter executes raw SQL queries against the Django database connection,
returning results as lists of dictionaries. ORM operations (F, Q, annotate)
are **not** supported — filtering and ordering happen in the SQL itself.

Attributes:
    SqlDataSourceAdapter: Adapter for raw SQL-backed data sources.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from django.conf import settings
from django.db import connection, transaction

from ...types import ReportingError
from .base import DataSourceAdapter

logger = logging.getLogger(__name__)

_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_DEFAULT_SQL_MAX_ROWS = 10_000


def _normalize_sql(sql: str) -> str:
    return " ".join(str(sql or "").strip().rstrip(";").split())


def _get_allowed_sql_queries() -> set[str]:
    reporting_cfg = getattr(settings, "RAIL_DJANGO_REPORTING", None) or {}
    configured = reporting_cfg.get("sql_queries")
    if not configured:
        return set()
    values = configured.values() if isinstance(configured, dict) else configured
    return {_normalize_sql(item) for item in values if str(item or "").strip()}


def _validate_read_only_sql(sql: str) -> str:
    cleaned = str(sql or "").strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise ReportingError("La requete SQL est vide.")

    stripped = _SQL_BLOCK_COMMENT_RE.sub(" ", cleaned)
    stripped = _SQL_LINE_COMMENT_RE.sub(" ", stripped).strip()
    unquoted = re.sub(r"'(?:''|[^'])*'", "''", stripped)
    if ";" in unquoted:
        raise ReportingError("Les requetes SQL multiples sont interdites.")

    match = re.match(r"^\s*([A-Za-z_]+)\b", unquoted)
    first_keyword = match.group(1).upper() if match else ""
    if first_keyword not in {"SELECT", "WITH"}:
        raise ReportingError(
            "Seules les requetes SQL en lecture seule (SELECT/WITH) sont autorisees."
        )
    return cleaned


class SqlDataSourceAdapter(DataSourceAdapter):
    """
    Adapter pour les sources de type ``sql`` (requête SQL brute).

    Exécute une requête SQL paramétrée et retourne les résultats sous forme
    de liste de dictionnaires. Les filtres runtime sont injectés via des
    paramètres nommés dans la requête.

    Attributes:
        sql: Requête SQL configurée.
        params: Paramètres par défaut pour la requête.
    """

    def __init__(self, source_config: dict[str, Any]) -> None:
        """
        Initialise l'adapter SQL.

        Args:
            source_config: Doit contenir ``sql`` (requête) et optionnellement
                           ``params`` (dict de paramètres par défaut).

        Raises:
            ReportingError: Si aucune requête SQL n'est fournie.
        """
        super().__init__(source_config)
        self.sql = source_config.get("sql", "")
        self.params = source_config.get("params") or {}
        raw_max_rows = source_config.get(
            "max_rows",
            getattr(settings, "RAIL_DJANGO_REPORTING_SQL_MAX_ROWS", _DEFAULT_SQL_MAX_ROWS),
        )
        try:
            self.max_rows = max(1, min(int(raw_max_rows), 50_000))
        except (TypeError, ValueError):
            self.max_rows = _DEFAULT_SQL_MAX_ROWS
        if not self.sql:
            raise ReportingError(
                "Source SQL configuree sans requete. Renseignez 'metadata.sql'."
            )

    def get_base_queryset(self, context: Any = None) -> list[dict[str, Any]]:
        """
        Execute la requete SQL et retourne les resultats.
        Exige un superutilisateur et une requete enregistree en liste blanche.
        """
        if not context or not getattr(context, "user", None):
            raise ReportingError("Contexte manquant pour l'execution de la source SQL.")
        user = context.user
        if not getattr(user, "is_superuser", False):
            raise ReportingError(
                "Permission refusee : l'execution SQL brute exige un superutilisateur."
            )

        allowed_queries = _get_allowed_sql_queries()
        if not allowed_queries or _normalize_sql(self.sql) not in allowed_queries:
            raise ReportingError(
                "Requete SQL non autorisee : configurez RAIL_DJANGO_REPORTING['sql_queries']."
            )

        validated_sql = _validate_read_only_sql(self.sql)

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    if connection.vendor == "postgresql":
                        cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute(validated_sql, self.params)
                    columns = [col[0] for col in cursor.description or []]
                    rows = cursor.fetchmany(self.max_rows + 1)
                    if len(rows) > self.max_rows:
                        raise ReportingError(
                            f"La requete SQL depasse la limite maximale de {self.max_rows} lignes."
                        )
                    return [dict(zip(columns, row)) for row in rows]
        except ReportingError:
            raise
        except Exception as exc:
            logger.error("Erreur d'execution SQL reporting: %s", exc, exc_info=True)
            if getattr(settings, "DEBUG", False):
                raise ReportingError(
                    f"Erreur d'execution de la requete SQL: {exc}"
                ) from exc
            raise ReportingError("Erreur d'execution de la requete SQL.") from exc

    def get_model_class(self) -> None:
        """
        Les sources SQL n'ont pas de modèle Django associé.

        Returns:
            Toujours ``None``.
        """
        return None

    def validate_field_path(self, field_path: str) -> bool:
        """
        Valide un chemin de champ par rapport aux colonnes retournées.

        Pour les sources SQL, on accepte tout identifiant simple (sans ``__``
        traversal) car on ne connaît pas le schéma a priori. L'exécution
        échouera naturellement si la colonne n'existe pas.

        Args:
            field_path: Nom de colonne à valider.

        Returns:
            ``True`` si le champ est un identifiant simple valide.
        """
        if not field_path or not isinstance(field_path, str):
            return False
        if field_path.startswith("_"):
            return False
        # SQL sources don't support __ traversal
        if "__" in field_path:
            return False
        return field_path.isidentifier()

    def get_pk_field_name(self) -> str:
        """
        Retourne ``id`` comme champ PK par défaut pour les sources SQL.

        Returns:
            ``"id"``.
        """
        return "id"

    def supports_orm_operations(self) -> bool:
        """
        Les sources SQL ne supportent pas les opérations ORM.

        Returns:
            Toujours ``False``.
        """
        return False


__all__ = ["SqlDataSourceAdapter"]
