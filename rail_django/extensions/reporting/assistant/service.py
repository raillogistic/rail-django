"""Ask, run, save: every path goes through ``validate_spec`` with the current user's rights."""

from __future__ import annotations

import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Iterator, Optional
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import connections, router, transaction
from django.utils import timezone
from django.utils.text import slugify

from rail_django.extensions.excel.builder import render_excel
from rail_django.security import EventType, security
from rail_django.utils.cache import shared_cache

from ..models import ReportingSavedQuery
from ..types import ReportingError
from .config import assistant_email_sender, assistant_provider, assistant_setting
from .email_template import render_share_email
from .prompt import build_improve_messages, build_messages
from .runner import empty_reason, inspect_values, run_spec
from .sources import allowed_sources
from .spec import MAX_LIMIT, describe, validate_spec

logger = logging.getLogger(__name__)

MAX_QUESTION = 1000
MAX_HISTORY = 10
MAX_TITLE = 140
MAX_SUBJECT = 200
MAX_SHARE_MESSAGE = 1000
MAX_RECIPIENTS = 20
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_RECIPIENT_SPLIT = re.compile(r"[,;\s]+")
IMPROVED_QUESTION = 600  # asked of the AI; up to MAX_QUESTION is accepted
MAX_INSPECT_STEPS = 2
BUSY_SECONDS = 300  # frees the place quickly if the server stops mid-question (timeout is 180s)
NOT_FOUND = "Cet état n'existe pas."


def _text(value: Any, maximum: int) -> str:
    # Half a character (« \ud800 ») is refused by the database: drop it.
    return value.replace("\x00", "").encode("utf-8", "ignore").decode().strip()[:maximum] if isinstance(value, str) else ""


def _json(value: Any) -> Any:
    """Amounts travel as text: a float would round the large ones."""
    if isinstance(value, Decimal):
        return str(value)
    return value.isoformat() if isinstance(value, (date, datetime)) else value


class ReportAssistant:
    """Everything one user may do in one scope."""

    def __init__(self, request: Any, scope: str):
        self.request = request
        self.user = getattr(request, "user", None)
        self.scope = scope if isinstance(scope, str) else ""
        self.sources = allowed_sources(self.user, self.scope)

    def _require_access(self) -> None:
        if not self.sources:
            raise ReportingError("Vous n'avez accès à aucune donnée pour ces états.")

    def _audit(self, action: str, event: EventType = EventType.DATA_READ, **context: Any) -> None:
        security.emit(event, request=self.request, action=action, resource_type="report_assistant", resource_name=self.scope, context=context)

    @contextmanager
    def _one_at_a_time(self) -> Iterator[Any]:
        """Hold this user's row: a cache shared through files cannot count parallel requests."""
        users = get_user_model()._base_manager
        with transaction.atomic(using=router.db_for_write(users.model)):
            users = users.using(router.db_for_write(users.model))
            no_key = connections[users.db].features.has_select_for_no_key_update
            list(users.select_for_update(no_key=no_key).filter(pk=self.user.pk).values_list("pk"))
            yield shared_cache()

    def _count(self, cache: Any, name: str, maximum: int, seconds: int, message: str) -> None:
        """Refuse what exceeds ``maximum`` per period. Call it inside ``_one_at_a_time``."""
        key = f"rail:report_assistant:{name}:{self.user.pk}:{int(time.time() // seconds)}"
        used = (cache.get(key) or 0) + 1
        if used > maximum:
            raise ReportingError(message)
        cache.set(key, used, timeout=seconds)

    def _count_run(self) -> None:
        maximum = assistant_setting("runs_per_minute")
        with self._one_at_a_time() as cache:
            self._count(cache, "run", maximum, 60, f"Limite de {maximum} états par minute atteinte. Patientez un instant.")

    def _count_share(self) -> None:
        maximum = assistant_setting("shares_per_hour")
        with self._one_at_a_time() as cache:
            self._count(cache, "share", maximum, 3600, f"Limite de {maximum} envois par heure atteinte. Réessayez plus tard.")

    @contextmanager
    def _question(self) -> Iterator[None]:
        """Count a question and hold the user's only place while the AI answers."""
        maximum, busy = assistant_setting("questions_per_hour"), f"rail:report_assistant:busy:{self.user.pk}"
        with self._one_at_a_time() as cache:
            if cache.get(busy):
                raise ReportingError("Votre demande précédente est encore en cours. Attendez sa réponse.")
            self._count(
                cache, "question", maximum, 3600,
                f"Limite de {maximum} questions par heure atteinte. Réessayez plus tard ; vos états enregistrés restent disponibles.",
            )
            cache.set(busy, True, timeout=BUSY_SECONDS)
        try:
            yield
        finally:
            cache.delete(busy)

    def state(self) -> dict:
        return {
            "enabled": bool(self.sources) and assistant_provider() is not None,
            "valueInspectionEnabled": bool(assistant_setting("allow_value_inspection")),
            "sources": [source.title for source in self.sources.values()],
            "sourceDetails": [
                {
                    "code": source.code,
                    "title": source.title,
                    "description": source.description,
                    "examples": [question for question, _ in source.examples[:3]],
                }
                for source in self.sources.values()
            ],
            "saved": [self._saved_json(item) for item in self._saved()],
        }

    # --- Running ---------------------------------------------------------------------

    def _result(self, raw: Any) -> dict:
        spec = validate_spec(raw, self.user, self.scope)
        result = run_spec(spec, self.user)
        # Without columns, an empty selection still gives one row of zeros.
        if not result["rows"] or (not spec.columns and not any(result["rows"][0])):
            result["notice"] = empty_reason(spec, self.user)
        result["rows"] = [[_json(value) for value in row] for row in result["rows"]]
        result["total"] = result["total"] and [_json(value) for value in result["total"]]
        return {"spec": spec.clean, "summary": describe(spec), "result": result}

    def run(self, raw: Any) -> dict:
        self._require_access()
        self._count_run()
        answer = self._result(raw)
        self._audit("report_assistant.run", spec=answer["spec"])
        return answer

    def ask(self, question: Any, history: Any = None, current: Any = None) -> dict:
        """Build the report asked for, or return the AI's question or refusal."""
        provider, request = self._request(question, history, current)
        allow_inspection = bool(assistant_setting("allow_value_inspection"))
        messages = build_messages(self.sources, self.user, *request, allow_inspection=allow_inspection)
        return self._exchange(provider, "report_assistant.ask", request[0], messages, self._read, allow_inspection=allow_inspection)

    def improve(self, question: Any, history: Any = None, current: Any = None) -> dict:
        """Reword the question with the vocabulary of the sources. Nothing is run."""
        provider, request = self._request(question, history, current)
        messages = build_improve_messages(self.sources, self.user, *request, IMPROVED_QUESTION)
        return self._exchange(provider, "report_assistant.improve", request[0], messages, self._read_improved)

    def _request(self, question: Any, history: Any, current: Any) -> tuple[Callable[[list[dict]], dict], tuple[str, list[dict], Optional[dict], date]]:
        """Check what the page sent and resolve the provider once."""
        self._require_access()
        provider = assistant_provider()
        if provider is None:
            raise ReportingError("L'assistant n'est pas configuré.")
        question = _text(question, MAX_QUESTION + 1)
        if not question or len(question) > MAX_QUESTION:
            raise ReportingError(f"Écrivez votre demande ({MAX_QUESTION} caractères au plus).")
        history = [
            {"demande": text, "ta_reponse": _text(item.get("answer"), MAX_QUESTION)}
            for item in (history if isinstance(history, list) else [])[-MAX_HISTORY:]
            if isinstance(item, dict) and (text := _text(item.get("question"), MAX_QUESTION))
        ]
        if current is not None:
            try:
                current = validate_spec(current, self.user, self.scope).clean
            except ReportingError:
                current = None
        zone = ZoneInfo(assistant_setting("time_zone") or settings.TIME_ZONE)
        return provider, (question, history, current, timezone.localdate(timezone=zone))

    def _exchange(
        self,
        provider: Callable[[list[dict]], dict],
        action: str,
        question: str,
        messages: list[dict],
        read: Callable[[Any], dict],
        *,
        allow_inspection: bool = False,
    ) -> dict:
        """Call the AI and check its answer, one question at a time for each user."""
        with self._question():
            return self._converse(provider, action, question, messages, read, allow_inspection=allow_inspection)

    def _converse(
        self,
        provider: Callable[[list[dict]], dict],
        action: str,
        question: str,
        messages: list[dict],
        read: Callable[[Any], dict],
        *,
        allow_inspection: bool = False,
    ) -> dict:
        """Supports up to ``MAX_INSPECT_STEPS`` label-inspection turns and 1 validation retry."""
        inspects_used = 0
        retries_used = 0
        for _turn in range(MAX_INSPECT_STEPS + 3):
            try:
                answer = provider(messages)
            except Exception as exc:
                logger.exception("Report assistant: the AI did not answer")
                raise ReportingError("L'IA n'a pas répondu. Réessayez dans un instant.") from exc
            try:
                if isinstance(answer, dict) and answer.get("action") == "inspect":
                    if not allow_inspection:
                        raise ReportingError("La consultation des valeurs n'est pas activée.")
                    if inspects_used >= MAX_INSPECT_STEPS:
                        raise ReportingError("Limite d'inspections atteinte : réponds maintenant avec 'report', 'question' ou 'refuse'.")
                    inspected = inspect_values(answer, self.user, self.scope, self.sources)
                    inspects_used += 1
                    self._audit(
                        "report_assistant.inspect",
                        source=inspected["source"],
                        fields=inspected["fields"],
                        count=inspected["count"],
                        truncated=inspected["truncated"],
                    )
                    messages = [
                        *messages,
                        {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False, default=str)[:2000]},
                        {
                            "role": "user",
                            "content": "Valeurs distinctes trouvées (libellés uniquement) : "
                            + json.dumps(inspected, ensure_ascii=False)
                            + "\nConstruis maintenant l'état final (\"action\": \"report\") ou affine avec une dernière inspection si nécessaire.",
                        },
                    ]
                    continue
                reply = read(answer)
                self._audit(action, question=question, answer=reply.get("action") or reply.get("question"), spec=reply.get("spec"))
                return reply
            except ReportingError as error:
                self._audit("report_assistant.refused", EventType.QUERY_VALIDATION_FAILED, question=question, reason=str(error))
                retries_used += 1
                if retries_used >= 2:
                    raise ReportingError(f"Je n'ai pas réussi à traiter cette demande. {error}") from error
                messages = [
                    *messages,
                    {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False, default=str)[:4000]},
                    {"role": "user", "content": f"Réponse refusée : {error} Corrige et renvoie tout l'objet JSON."},
                ]
        raise ReportingError("Je n'ai pas réussi à traiter cette demande.")

    def _read(self, answer: Any) -> dict:
        if not isinstance(answer, dict) or answer.get("action") not in ("report", "question", "refuse"):
            raise ReportingError("Réponse illisible.")
        message = _text(answer.get("message"), 1000)
        if answer["action"] != "report":
            return {"action": answer["action"], "message": message or "Pouvez-vous préciser votre demande ?"}
        return {"action": "report", "message": message, "title": _text(answer.get("title"), MAX_TITLE) or "Nouvel état", **self._result(answer.get("spec"))}

    def _read_improved(self, answer: Any) -> dict:
        question = _text(answer.get("question"), MAX_QUESTION + 1) if isinstance(answer, dict) else ""
        if not question or len(question) > MAX_QUESTION:
            raise ReportingError("Réponse vide ou trop longue.")
        return {"question": question, "message": _text(answer.get("message"), 500)}

    # --- Saved reports, private to their author ----------------------------------------

    def _saved(self) -> Any:
        return ReportingSavedQuery.objects.filter(owner_id=self.user.pk, scope=self.scope) if self.sources else ReportingSavedQuery.objects.none()

    def _own(self, pk: Any) -> ReportingSavedQuery:
        item = self._saved().filter(pk=int(pk)).first() if str(pk).isdecimal() and len(str(pk)) < 19 else None
        if item is None:
            raise ReportingError(NOT_FOUND)
        return item

    @staticmethod
    def _saved_json(item: ReportingSavedQuery) -> dict:
        return {"id": str(item.pk), "title": item.title, "question": item.question, "updatedAt": item.updated_at.isoformat()}

    def open(self, pk: Any) -> dict:
        item = self._own(pk)
        return {**self._saved_json(item), **self.run(item.spec)}

    def save(self, title: Any, raw: Any, question: Any = "", pk: Any = None) -> dict:
        self._require_access()
        title = _text(title, MAX_TITLE)
        if not title:
            raise ReportingError("Donnez un titre à l'état.")
        item = self._own(pk) if pk else None
        if item is None:
            if self._saved().count() >= assistant_setting("saved_per_user"):
                raise ReportingError("Vous avez trop d'états enregistrés : supprimez-en un.")
            item = ReportingSavedQuery(owner_id=self.user.pk, scope=self.scope)
        item.title, item.question = title, _text(question, MAX_QUESTION) or item.question
        item.spec = validate_spec(raw, self.user, self.scope).clean
        item.save()
        self._audit("report_assistant.save", EventType.DATA_UPDATE if pk else EventType.DATA_CREATE, id=item.pk, title=title, spec=item.spec)
        return self._saved_json(item)

    def rename(self, pk: Any, title: Any) -> dict:
        item = self._own(pk)
        item.title = _text(title, MAX_TITLE)
        if not item.title:
            raise ReportingError("Donnez un titre à l'état.")
        item.save(update_fields=["title", "updated_at"])
        return self._saved_json(item)

    def delete(self, pk: Any) -> None:
        item = self._own(pk)
        self._audit("report_assistant.delete", EventType.DATA_DELETE, id=item.pk, title=item.title)
        item.delete()

    def _export_data(self, title: str, raw: Any) -> dict[str, Any]:
        spec = validate_spec(raw, self.user, self.scope)
        result = run_spec(spec, self.user, maximum=MAX_LIMIT)
        summary_lines = describe(spec)
        rows = [[("Oui" if value else "Non") if isinstance(value, bool) else value for value in row] for row in result["rows"]]
        sheet = [[column["label"] for column in result["columns"]], *rows]
        if result["total"]:
            total = ["" if value is None else value for value in result["total"]]
            sheet.append([total[0] if total[0] != "" else "TOTAL", *total[1:]])
        criteria = [["État", title], *[line.split(" : ", 1) for line in summary_lines], ["Lignes", len(rows)]]
        truncated_notice = ""
        if result["truncated"]:
            truncated_notice = f"Résultat tronqué : seules les {MAX_LIMIT} premières lignes figurent ici. Ajoutez un filtre."
            sheet.append([truncated_notice])
            criteria.append(["Attention", truncated_notice])
        return {
            "spec": spec,
            "result": result,
            "summary_lines": summary_lines,
            "rows": rows,
            "truncated_notice": truncated_notice,
            "sheets": {"État": sheet, "Critères": [["Critère", "Valeur"], *criteria]},
        }

    def _build_workbook(self, title: str, raw: Any, *, item_id: Any = None) -> tuple[str, dict[str, list[list]]]:
        self._require_access()
        self._count_run()
        exported = self._export_data(title, raw)
        self._audit(
            "report_assistant.export",
            EventType.DATA_EXPORT,
            id=item_id,
            title=title,
            rows=len(exported["rows"]),
            spec=exported["spec"].clean,
        )
        return title, exported["sheets"]

    def workbook(self, pk: Any) -> tuple[str, dict[str, list[list]]]:
        """Sheets of a saved report, recomputed now with the reader's current rights."""
        item = self._own(pk)
        return self._build_workbook(item.title, item.spec, item_id=item.pk)

    def workbook_for_spec(self, raw: Any, title: Any = "État") -> tuple[str, dict[str, list[list]]]:
        """Sheets of an unsaved preview spec, validated and executed with the caller's current rights."""
        safe_title = _text(title, MAX_TITLE) or "État"
        return self._build_workbook(safe_title, raw)

    @staticmethod
    def _parse_recipients(recipients: Any) -> list[str]:
        raw_items: list[str] = []
        if isinstance(recipients, str):
            raw_items = [part for part in _RECIPIENT_SPLIT.split(recipients) if part]
        elif isinstance(recipients, (list, tuple)):
            for entry in recipients:
                if isinstance(entry, str):
                    raw_items.extend(part for part in _RECIPIENT_SPLIT.split(entry) if part)
        cleaned: list[str] = []
        seen: set[str] = set()
        for candidate in raw_items:
            address = candidate.strip()
            if not address:
                continue
            if "\r" in address or "\n" in address:
                raise ReportingError(f"Adresse e-mail invalide : {address[:80]}")
            try:
                validate_email(address)
            except ValidationError as exc:
                raise ReportingError(f"Adresse e-mail invalide : {address[:80]}") from exc
            lowered = address.lower()
            if lowered not in seen:
                seen.add(lowered)
                cleaned.append(address)
        if not cleaned:
            raise ReportingError("Indiquez au moins une adresse e-mail valide.")
        if len(cleaned) > MAX_RECIPIENTS:
            raise ReportingError(f"Maximum {MAX_RECIPIENTS} destinataires par envoi.")
        return cleaned

    def share_by_email(
        self,
        recipients: Any,
        title: Any = "",
        raw: Any = None,
        pk: Any = None,
        message: Any = "",
        subject: Any = "",
    ) -> dict[str, Any]:
        """Execute a report with caller rights and send a formatted email with the Excel attachment."""
        self._require_access()
        recipient_list = self._parse_recipients(recipients)
        item = self._own(pk) if pk else None
        effective_spec = raw if raw is not None else (item.spec if item is not None else None)
        if effective_spec is None:
            raise ReportingError("Aucun état à partager.")
        safe_title = _text(title, MAX_TITLE) or (item.title if item is not None else "État")
        safe_subject = " ".join(_text(subject, MAX_SUBJECT).splitlines()).strip() or f"État partagé : {safe_title}"
        safe_message = _text(message, MAX_SHARE_MESSAGE)

        self._count_run()
        self._count_share()
        exported = self._export_data(safe_title, effective_spec)
        xlsx_bytes = render_excel(exported["sheets"], config={"date_format": "DD/MM/YYYY"})
        filename = f"{slugify(safe_title)[:80] or 'etat'}.xlsx"

        zone_name = assistant_setting("time_zone") or settings.TIME_ZONE
        generated_at = timezone.localtime(timezone.now(), ZoneInfo(zone_name))
        sender_name = (self.user.get_full_name() or getattr(self.user, "username", "") or "Un utilisateur").strip()
        raw_sender_email = (getattr(self.user, "email", "") or "").strip()
        reply_to: Optional[list[str]] = None
        if raw_sender_email and "\r" not in raw_sender_email and "\n" not in raw_sender_email:
            try:
                validate_email(raw_sender_email)
                reply_to = [raw_sender_email]
            except ValidationError:
                reply_to = None

        app_name = assistant_setting("app_name") or "Assistant d'états IA"
        app_url = assistant_setting("app_url") or getattr(settings, "APP_URL", "")
        signature = assistant_setting("email_signature") or app_name

        text_body, html_body = render_share_email(
            title=safe_title,
            sender_name=sender_name,
            generated_at=generated_at,
            summary_lines=exported["summary_lines"],
            columns=exported["result"]["columns"],
            rows=exported["result"]["rows"],
            total=exported["result"]["total"],
            filename=filename,
            file_size_bytes=len(xlsx_bytes),
            message=safe_message,
            truncated_notice=exported["truncated_notice"],
            app_name=app_name,
            app_url=app_url,
            signature=signature,
        )

        attachments = [(filename, xlsx_bytes, XLSX_CONTENT_TYPE)]
        sender = assistant_email_sender()
        try:
            if sender is not None:
                sender(
                    recipients=recipient_list,
                    subject=safe_subject,
                    body=text_body,
                    html_body=html_body,
                    attachments=attachments,
                    reply_to=reply_to,
                    metadata={
                        "scope": self.scope,
                        "title": safe_title,
                        "user": self.user,
                        "item_id": item.pk if item is not None else None,
                    },
                )
            else:
                email_msg = EmailMultiAlternatives(
                    subject=safe_subject,
                    body=text_body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=recipient_list,
                    reply_to=reply_to,
                )
                email_msg.attach_alternative(html_body, "text/html")
                for att_name, att_content, att_type in attachments:
                    email_msg.attach(att_name, att_content, att_type)
                email_msg.send(fail_silently=False)
        except ReportingError:
            raise
        except Exception as exc:
            logger.exception("Report assistant: email share failed")
            raise ReportingError("L'envoi de l'e-mail a échoué. Vérifiez la configuration SMTP ou réessayez.") from exc

        self._audit(
            "report_assistant.share",
            EventType.DATA_EXPORT,
            id=item.pk if item is not None else None,
            title=safe_title,
            recipients=recipient_list,
            rows=len(exported["rows"]),
            spec=exported["spec"].clean,
        )
        return {
            "recipients": recipient_list,
            "filename": filename,
            "rows": len(exported["rows"]),
            "truncated": bool(exported["result"]["truncated"]),
        }


__all__ = ["ReportAssistant"]
