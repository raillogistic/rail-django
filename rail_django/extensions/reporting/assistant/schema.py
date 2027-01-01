"""GraphQL entry points of the report assistant."""

from __future__ import annotations

import logging
from typing import Any, Callable

import graphene
from graphene.types.generic import GenericScalar

from ..types import ReportingError
from .service import ReportAssistant

logger = logging.getLogger(__name__)


class ReportAssistantPayload(graphene.ObjectType):
    """``data`` on success, ``message`` in French otherwise."""

    ok = graphene.Boolean(required=True)
    message = graphene.String()
    data = GenericScalar()


def _answer(work: Callable[[], Any]) -> ReportAssistantPayload:
    try:
        return ReportAssistantPayload(ok=True, data=work())
    except ReportingError as error:
        return ReportAssistantPayload(ok=False, message=str(error))
    except Exception:
        # The detail may name tables or columns: it stays in the server's log.
        logger.exception("Report assistant failed")
        return ReportAssistantPayload(ok=False, message="Une erreur est survenue.")


class ReportAssistantAsk(graphene.Mutation):
    Output = ReportAssistantPayload

    class Arguments:
        scope = graphene.String(required=True)
        question = graphene.String(required=True)
        history = graphene.List(graphene.NonNull(GenericScalar), description="Earlier exchanges: {question, answer}.")
        spec = GenericScalar()

    def mutate(self, info, scope, question, history=None, spec=None):
        return _answer(lambda: ReportAssistant(info.context, scope).ask(question, history, spec))


class ReportAssistantImprove(graphene.Mutation):
    """Reword a question before it is asked."""

    Output = ReportAssistantPayload

    class Arguments:
        scope = graphene.String(required=True)
        question = graphene.String(required=True)
        history = graphene.List(graphene.NonNull(GenericScalar), description="Earlier exchanges: {question, answer}.")
        spec = GenericScalar()

    def mutate(self, info, scope, question, history=None, spec=None):
        return _answer(lambda: ReportAssistant(info.context, scope).improve(question, history, spec))


class ReportAssistantSave(graphene.Mutation):
    """Save a reviewed report, or rename one when ``spec`` is left out."""

    Output = ReportAssistantPayload

    class Arguments:
        scope = graphene.String(required=True)
        title = graphene.String(required=True)
        spec = GenericScalar()
        question = graphene.String()
        id = graphene.ID()

    def mutate(self, info, scope, title, spec=None, question="", id=None):
        assistant = ReportAssistant(info.context, scope)
        return _answer(lambda: assistant.rename(id, title) if id and spec is None else assistant.save(title, spec, question, id))


class ReportAssistantDelete(graphene.Mutation):
    Output = ReportAssistantPayload

    class Arguments:
        scope = graphene.String(required=True)
        id = graphene.ID(required=True)

    def mutate(self, info, scope, id):
        return _answer(lambda: ReportAssistant(info.context, scope).delete(id))


class ReportAssistantShare(graphene.Mutation):
    """Execute a report and send it by email as a formatted message with Excel attachment."""

    Output = ReportAssistantPayload

    class Arguments:
        scope = graphene.String(required=True)
        recipients = graphene.List(graphene.NonNull(graphene.String), required=True)
        title = graphene.String()
        subject = graphene.String()
        message = graphene.String()
        spec = GenericScalar()
        id = graphene.ID()

    def mutate(self, info, scope, recipients, title="", subject="", message="", spec=None, id=None):
        return _answer(
            lambda: ReportAssistant(info.context, scope).share_by_email(
                recipients=recipients,
                title=title,
                raw=spec,
                pk=id,
                message=message,
                subject=subject,
            )
        )


class ReportAssistantQuery(graphene.ObjectType):
    report_assistant = graphene.Field(ReportAssistantPayload, scope=graphene.String(required=True), required=True)
    report_assistant_open = graphene.Field(
        ReportAssistantPayload, scope=graphene.String(required=True), id=graphene.ID(required=True), required=True
    )
    report_assistant_run = graphene.Field(
        ReportAssistantPayload, scope=graphene.String(required=True), spec=GenericScalar(required=True), required=True
    )

    def resolve_report_assistant(self, info, scope):
        """Whether the assistant is available here, and the user's own reports."""
        return _answer(lambda: ReportAssistant(info.context, scope).state())

    def resolve_report_assistant_open(self, info, scope, id):
        """Run one of the user's own reports again."""
        return _answer(lambda: ReportAssistant(info.context, scope).open(id))

    def resolve_report_assistant_run(self, info, scope, spec):
        """Re-run a reviewed or tweaked report spec without calling the AI."""
        return _answer(lambda: ReportAssistant(info.context, scope).run(spec))


class ReportAssistantMutation(graphene.ObjectType):
    report_assistant_ask = ReportAssistantAsk.Field()
    report_assistant_improve = ReportAssistantImprove.Field()
    report_assistant_save = ReportAssistantSave.Field()
    report_assistant_delete = ReportAssistantDelete.Field()
    report_assistant_share = ReportAssistantShare.Field()


__all__ = ["ReportAssistantMutation", "ReportAssistantQuery"]
