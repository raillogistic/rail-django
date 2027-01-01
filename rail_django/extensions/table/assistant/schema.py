"""GraphQL payload and mutations for Table AI Search."""

from __future__ import annotations

import logging
from typing import Any, Callable

import graphene
from graphene.types.generic import GenericScalar

from .config import TableAiError
from .service import TableAiAssistant

logger = logging.getLogger(__name__)


class TableAiPayload(graphene.ObjectType):
    """Consistent ``{ ok, message, data }`` envelope for Table AI Search."""

    ok = graphene.Boolean(required=True)
    message = graphene.String()
    data = GenericScalar()


def _execute(work: Callable[[], Any]) -> TableAiPayload:
    try:
        return TableAiPayload(ok=True, data=work())
    except TableAiError as error:
        return TableAiPayload(ok=False, message=str(error))
    except Exception:
        logger.exception("Table AI search failed")
        return TableAiPayload(ok=False, message="Une erreur est survenue lors de la recherche IA.")


def _schema_name(info: Any) -> str:
    return getattr(getattr(info, "context", None), "schema_name", "default") or "default"


class TableAiSearchMutation(graphene.Mutation):
    Output = TableAiPayload

    class Arguments:
        app = graphene.String(required=True)
        model = graphene.String(required=True)
        question = graphene.String(required=True)
        history = graphene.List(graphene.NonNull(GenericScalar))
        currentWhere = GenericScalar()
        currentOrderBy = graphene.List(graphene.NonNull(graphene.String))
        fixedWhere = GenericScalar()

    def mutate(
        self,
        info,
        app,
        model,
        question,
        history=None,
        currentWhere=None,
        currentOrderBy=None,
        fixedWhere=None,
    ):
        return _execute(
            lambda: TableAiAssistant(
                info.context, app, model, schema_name=_schema_name(info)
            ).ask(
                question,
                history=history,
                current_where=currentWhere,
                current_order_by=currentOrderBy,
                fixed_where=fixedWhere,
            )
        )


class TableAiImproveMutation(graphene.Mutation):
    Output = TableAiPayload

    class Arguments:
        app = graphene.String(required=True)
        model = graphene.String(required=True)
        question = graphene.String(required=True)
        history = graphene.List(graphene.NonNull(GenericScalar))
        currentWhere = GenericScalar()
        fixedWhere = GenericScalar()

    def mutate(
        self,
        info,
        app,
        model,
        question,
        history=None,
        currentWhere=None,
        fixedWhere=None,
    ):
        return _execute(
            lambda: TableAiAssistant(
                info.context, app, model, schema_name=_schema_name(info)
            ).improve(
                question,
                history=history,
                current_where=currentWhere,
                fixed_where=fixedWhere,
            )
        )


def resolve_table_ai_state(info: Any, app: str, model: str) -> TableAiPayload:
    return _execute(
        lambda: TableAiAssistant(
            info.context, app, model, schema_name=_schema_name(info)
        ).state()
    )


__all__ = [
    "TableAiImproveMutation",
    "TableAiPayload",
    "TableAiSearchMutation",
    "resolve_table_ai_state",
]
