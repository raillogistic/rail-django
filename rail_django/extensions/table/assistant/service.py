"""Service orchestrating Table AI Search, value inspection, and prompt enhancement."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from datetime import date
from typing import Any, Callable, Iterator, Optional
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections, router, transaction
from django.utils import timezone

from ....security import EventType, security
from ....utils.cache import shared_cache
from ..security.access import (
    can_read_table_model,
    get_table_permissions,
    resolve_table_model,
)
from .config import TableAiError, table_ai_provider, table_ai_setting
from .prompt import build_improve_messages, build_search_messages
from .schema_context import ModelAiContext, build_model_context
from .validator import inspect_model_values, sample_data_context, validate_and_dry_run

logger = logging.getLogger(__name__)

MAX_QUESTION = 1000
MAX_HISTORY = 10
MAX_INSPECT_STEPS = 2
BUSY_SECONDS = 300

_EXCLUDED_SYSTEM_MODELS = frozenset({"logentry", "reportingsavedquery", "session", "contenttype"})


def _text(value: Any, maximum: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").encode("utf-8", "ignore").decode().strip()[:maximum]


class TableAiAssistant:
    """AI search assistant bound to one table ``(app, model)`` and the caller's permissions."""

    def __init__(self, request: Any, app: str, model: str, *, schema_name: str = "default"):
        self.request = request
        self.user = getattr(request, "user", None)
        self.app = (app or "").strip()
        self.model = (model or "").strip()
        self.schema_name = schema_name or getattr(request, "schema_name", "default") or "default"
        self._model_cls = None
        self._context: Optional[ModelAiContext] = None
        self._permissions = None

    def _resolve_and_authorize(self) -> tuple[Any, Any]:
        if not self.user or not getattr(self.user, "is_authenticated", False):
            raise TableAiError("Authentification requise pour utiliser la recherche IA.")
        try:
            model_cls = resolve_table_model(self.app, self.model)
        except Exception as exc:
            raise TableAiError("Modèle introuvable.") from exc

        if model_cls._meta.model_name.lower() in _EXCLUDED_SYSTEM_MODELS:
            raise TableAiError("La recherche IA n'est pas disponible pour ce modèle.")

        excluded = set(
            (getattr(settings, "RAIL_DJANGO_GRAPHQL", None) or {}).get("excluded_models") or []
        )
        full_label = f"{model_cls._meta.app_label}.{model_cls.__name__}"
        if full_label in excluded or model_cls._meta.label_lower in {e.lower() for e in excluded}:
            raise TableAiError("La recherche IA n'est pas disponible pour ce modèle.")

        permissions = get_table_permissions(self.user, model_cls)
        if not can_read_table_model(
            self.user,
            model_cls,
            schema_name=self.schema_name,
            operation="list",
            permission_snapshot=permissions,
        ):
            raise TableAiError("Vous n'avez pas accès à cette table.")

        self._model_cls = model_cls
        self._permissions = permissions
        return model_cls, permissions

    def _get_context(self) -> ModelAiContext:
        if self._context is None:
            model_cls, _ = self._resolve_and_authorize()
            self._context = build_model_context(model_cls, self.user, schema_name=self.schema_name)
        return self._context

    def _audit(self, action: str, event: EventType = EventType.DATA_READ, **context: Any) -> None:
        security.emit(
            event,
            request=self.request,
            action=action,
            resource_type="table_assistant",
            resource_name=f"{self.app}.{self.model}",
            context=context,
        )

    @contextmanager
    def _one_at_a_time(self) -> Iterator[Any]:
        users = get_user_model()._base_manager
        with transaction.atomic(using=router.db_for_write(users.model)):
            users = users.using(router.db_for_write(users.model))
            no_key = connections[users.db].features.has_select_for_no_key_update
            list(users.select_for_update(no_key=no_key).filter(pk=self.user.pk).values_list("pk"))
            yield shared_cache()

    @contextmanager
    def _question_slot(self) -> Iterator[None]:
        maximum = int(table_ai_setting("questions_per_hour") or 20)
        busy_key = f"rail:table_assistant:busy:{self.user.pk}"
        with self._one_at_a_time() as cache:
            if cache.get(busy_key):
                raise TableAiError("Votre recherche IA précédente est encore en cours. Patientez un instant.")
            count_key = f"rail:table_assistant:question:{self.user.pk}:{int(time.time() // 3600)}"
            used = (cache.get(count_key) or 0) + 1
            if used > maximum:
                raise TableAiError(f"Limite de {maximum} recherches IA par heure atteinte. Réessayez plus tard.")
            cache.set(count_key, used, timeout=3600)
            cache.set(busy_key, True, timeout=BUSY_SECONDS)
        try:
            yield
        finally:
            shared_cache().delete(busy_key)

    def _today(self) -> date:
        zone = ZoneInfo(table_ai_setting("time_zone") or settings.TIME_ZONE)
        return timezone.localdate(timezone=zone)

    def state(self) -> dict[str, Any]:
        """Availability, data-inspection status, and schema-derived examples for this table."""
        if not self.user or not getattr(self.user, "is_authenticated", False):
            return {
                "enabled": False,
                "valueInspectionEnabled": False,
                "modelLabel": self.model,
                "modelLabelPlural": self.model,
                "canExport": False,
                "supportsQuick": False,
                "examples": [],
            }
        try:
            context = self._get_context()
        except TableAiError:
            return {
                "enabled": False,
                "valueInspectionEnabled": False,
                "modelLabel": self.model,
                "modelLabelPlural": self.model,
                "canExport": False,
                "supportsQuick": False,
                "examples": [],
            }
        provider = table_ai_provider()
        return {
            "enabled": provider is not None and (bool(context.fields) or bool(context.relations)),
            "valueInspectionEnabled": bool(table_ai_setting("allow_value_inspection")),
            "modelLabel": context.verbose_name,
            "modelLabelPlural": context.verbose_name_plural,
            "canExport": bool(getattr(self._permissions, "can_export", False)),
            "supportsQuick": context.supports_quick,
            "examples": list(context.examples),
        }

    def _prepare_request(
        self,
        question: Any,
        history: Any,
        current_where: Any,
    ) -> tuple[Callable[[list[dict]], dict], ModelAiContext, str, list[dict[str, str]], Optional[dict[str, Any]]]:
        context = self._get_context()
        provider = table_ai_provider()
        if provider is None:
            raise TableAiError("L'assistant IA n'est pas configuré ou est désactivé.")
        clean_q = _text(question, MAX_QUESTION + 1)
        if not clean_q or len(clean_q) > MAX_QUESTION:
            raise TableAiError(f"Écrivez votre recherche ({MAX_QUESTION} caractères au plus).")
        clean_history = [
            {"demande": q, "reponse": _text(item.get("answer"), MAX_QUESTION)}
            for item in (history if isinstance(history, list) else [])[-MAX_HISTORY:]
            if isinstance(item, dict) and (q := _text(item.get("question"), MAX_QUESTION))
        ]
        safe_where = current_where if isinstance(current_where, dict) and current_where else None
        return provider, context, clean_q, clean_history, safe_where

    def ask(
        self,
        question: Any,
        history: Any = None,
        current_where: Any = None,
        current_order_by: Any = None,
        fixed_where: Any = None,
    ) -> dict[str, Any]:
        provider, context, clean_q, clean_history, safe_where = self._prepare_request(
            question, history, current_where
        )
        safe_order = (
            [str(x).strip() for x in current_order_by if isinstance(x, str) and x.strip()][:4]
            if isinstance(current_order_by, list)
            else None
        )
        allow_inspection = bool(table_ai_setting("allow_value_inspection"))
        messages = build_search_messages(
            context,
            clean_q,
            clean_history,
            safe_where,
            safe_order,
            self._today(),
            allow_inspection=allow_inspection,
        )

        with self._question_slot():
            reply = self._converse_search(
                provider,
                context,
                messages,
                fixed_where=fixed_where if isinstance(fixed_where, dict) else None,
                allow_inspection=allow_inspection,
            )

        self._audit(
            "table_assistant.ask",
            question=clean_q,
            reply_action=reply.get("action"),
            match_count=reply.get("matchCount"),
        )
        return reply

    def improve(
        self,
        question: Any,
        history: Any = None,
        current_where: Any = None,
        fixed_where: Any = None,
    ) -> dict[str, Any]:
        provider, context, clean_q, clean_history, safe_where = self._prepare_request(
            question, history, current_where
        )
        allow_inspection = bool(table_ai_setting("allow_value_inspection"))
        data_sample = (
            sample_data_context(
                context,
                self.user,
                request=self.request,
                fixed_where=fixed_where if isinstance(fixed_where, dict) else None,
                schema_name=self.schema_name,
            )
            if allow_inspection
            else None
        )
        messages = build_improve_messages(
            context,
            clean_q,
            clean_history,
            safe_where,
            self._today(),
            data_sample=data_sample,
        )

        with self._question_slot():
            raw = self._call_provider(provider, messages)
            result = self._parse_improved(raw)

        self._audit(
            "table_assistant.improve",
            question=clean_q,
            used_data_sample=bool(data_sample),
        )
        return result

    def _call_provider(self, provider: Callable[[list[dict]], dict], messages: list[dict[str, str]]) -> dict[str, Any]:
        try:
            raw = provider(messages)
        except Exception as exc:
            logger.warning("Table AI provider failed for %s.%s: %s", self.app, self.model, exc)
            raise TableAiError("L'assistant IA n'a pas pu répondre. Réessayez dans un instant.") from exc
        if not isinstance(raw, dict):
            raise TableAiError("L'assistant IA a renvoyé une réponse invalide.")
        return raw

    def _converse_search(
        self,
        provider: Callable[[list[dict]], dict],
        context: ModelAiContext,
        messages: list[dict[str, str]],
        *,
        fixed_where: Optional[dict[str, Any]],
        allow_inspection: bool,
    ) -> dict[str, Any]:
        convo = list(messages)
        inspections = 0
        retried = False
        zero_retried = False

        while True:
            raw = self._call_provider(provider, convo)
            action = raw.get("action")

            if action == "inspect":
                if not allow_inspection:
                    raise TableAiError("La consultation des valeurs en base est désactivée.")
                if inspections >= MAX_INSPECT_STEPS:
                    convo.append({"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)})
                    convo.append({
                        "role": "user",
                        "content": (
                            "Limite d'inspection atteinte. Produis maintenant ta réponse finale "
                            "avec action='search', 'question' ou 'refuse'."
                        ),
                    })
                    inspections += 1
                    if inspections > MAX_INSPECT_STEPS + 1:
                        raise TableAiError("L'assistant n'a pas pu conclure la recherche.")
                    continue
                try:
                    inspected = inspect_model_values(
                        context,
                        raw,
                        self.user,
                        request=self.request,
                        fixed_where=fixed_where,
                        schema_name=self.schema_name,
                    )
                    self._audit("table_assistant.inspect", fields=raw.get("fields"), search=raw.get("search"))
                    convo.append({"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)})
                    convo.append({
                        "role": "user",
                        "content": (
                            "Voici les valeurs distinctes réelles visibles pour cet utilisateur : "
                            + json.dumps(inspected, ensure_ascii=False)
                            + "\nConstruis maintenant ta réponse JSON finale (action='search', 'question' ou 'refuse')."
                        ),
                    })
                    inspections += 1
                    continue
                except TableAiError as err:
                    if retried:
                        raise
                    retried = True
                    convo.append({"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)})
                    convo.append({
                        "role": "user",
                        "content": f"Erreur d'inspection : {err}. Corrige les noms de champs ou réponds directement.",
                    })
                    continue

            try:
                parsed = self._parse_search_reply(context, raw, fixed_where=fixed_where)
                if (
                    parsed.get("action") == "search"
                    and parsed.get("matchCount") == 0
                    and allow_inspection
                    and not zero_retried
                    and inspections < MAX_INSPECT_STEPS
                    and context.inspectable_paths
                ):
                    zero_retried = True
                    convo.append({"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)})
                    convo.append({
                        "role": "user",
                        "content": (
                            "Ce filtre renvoie 0 ligne dans la table. Avant de confirmer 0 résultat, "
                            "vérifie si les libellés sont dans une relation enfant (ex: linesSome) ou "
                            "s'il y a un écart d'accent/libellé en appelant action='inspect' avec search='', "
                            "ou confirme ta réponse finale si 0 résultat est attendu."
                        ),
                    })
                    continue
                return parsed
            except TableAiError as err:
                if retried:
                    raise
                retried = True
                convo.append({"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)})
                convo.append({
                    "role": "user",
                    "content": (
                        f"Ce filtre a été rejeté par la validation : {err}\n"
                        "Corrige ta réponse JSON en utilisant uniquement les champs, relations et opérateurs du schéma."
                    ),
                })

    def _parse_search_reply(
        self,
        context: ModelAiContext,
        raw: dict[str, Any],
        *,
        fixed_where: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        action = raw.get("action")
        reply_text = _text(raw.get("reply"), MAX_QUESTION)

        if action == "question":
            if not reply_text:
                raise TableAiError("La question de clarification est vide.")
            raw_sugg = raw.get("suggestions")
            suggestions = [
                s for item in (raw_sugg if isinstance(raw_sugg, list) else [])[:4]
                if (s := _text(item, 140))
            ]
            return {"action": "question", "reply": reply_text, "suggestions": suggestions}

        if action == "refuse":
            return {
                "action": "refuse",
                "reply": reply_text or "Cette demande ne peut pas être traitée sur cette table.",
            }

        if action != "search":
            raise TableAiError("Action de réponse IA inattendue.")

        validated = validate_and_dry_run(
            context,
            raw,
            self.user,
            request=self.request,
            fixed_where=fixed_where,
            schema_name=self.schema_name,
        )
        suggested_name = _text(raw.get("suggestedName"), 80) or validated.summary[:80]
        return {
            "action": "search",
            "reply": reply_text or f"Filtre appliqué : {validated.summary}.",
            "suggestedName": suggested_name,
            "summary": validated.summary,
            "matchCount": validated.match_count,
            "where": validated.where,
            "orderBy": validated.order_by,
            "presets": validated.presets,
            "quick": validated.quick,
        }

    def _parse_improved(self, raw: dict[str, Any]) -> dict[str, Any]:
        improved = _text(raw.get("improved") or raw.get("question"), 600)
        if not improved:
            raise TableAiError("Impossible d'améliorer cette demande.")
        explanation = _text(raw.get("explanation") or raw.get("reason"), 400)
        raw_sugg = raw.get("suggestions")
        suggestions = [
            s for item in (raw_sugg if isinstance(raw_sugg, list) else [])[:3]
            if (s := _text(item, 200))
        ]
        return {
            "improved": improved,
            "explanation": explanation,
            "suggestions": suggestions,
        }


__all__ = ["TableAiAssistant"]
