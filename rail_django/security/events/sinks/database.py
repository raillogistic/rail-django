import ipaddress
import json
import logging
import threading
from typing import TYPE_CHECKING
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from .base import EventSink

if TYPE_CHECKING:
    from ..types import SecurityEvent

logger = logging.getLogger(__name__)


def _normalize_client_ip(raw_ip: str | None) -> str | None:
    """Normalize a client IP value for GenericIPAddressField compatibility."""
    if raw_ip is None:
        return None

    candidate = str(raw_ip).strip()
    if not candidate:
        return None

    lowered = candidate.lower()
    if lowered in {"unknown", "none", "null", "-", "n/a"}:
        return None

    # X-Forwarded-For values can carry a list; keep the first hop.
    if "," in candidate:
        candidate = candidate.split(",", 1)[0].strip()

    # Handle common forms like "1.2.3.4:12345" or "[2001:db8::1]:443".
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1:candidate.index("]")].strip()
    elif candidate.count(":") == 1 and "." in candidate:
        host, _sep, _port = candidate.partition(":")
        candidate = host.strip()

    # Drop IPv6 zone id if present (e.g. "fe80::1%lo0").
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0].strip()

    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _bulk_create_isolated(audit_model, batch_to_flush: list) -> None:
    """Use a savepoint when writing inside an outer transaction without touching DB for mocks."""
    db_alias = getattr(getattr(audit_model, "objects", None), "db", None)
    if isinstance(db_alias, str) and transaction.get_connection(db_alias).in_atomic_block:
        with transaction.atomic(using=db_alias):
            audit_model.objects.bulk_create(batch_to_flush)
        return
    audit_model.objects.bulk_create(batch_to_flush)


class DatabaseSink(EventSink):
    """Writes events to the AuditEventModel."""

    def __init__(self, batch_size: int = 1):
        self.batch_size = max(1, int(batch_size or 1))
        self._buffer: list = []
        self._lock = threading.Lock()

    def write(self, event: "SecurityEvent") -> None:
        from rail_django.extensions.audit.models import get_audit_event_model

        try:
            AuditEvent = get_audit_event_model()
            additional_data = json.loads(
                json.dumps(
                    {
                        "correlation_id": event.correlation_id,
                        "outcome": event.outcome.value,
                        "action": event.action,
                        "resource": event.resource.to_dict() if event.resource else None,
                        "operation_name": event.operation_name,
                        "operation_type": event.operation_type,
                        "schema_name": event.schema_name,
                        "context": event.context,
                        "risk_score": event.risk_score,
                    },
                    cls=DjangoJSONEncoder,
                    default=str,
                )
            )
            record = AuditEvent(
                event_type=event.event_type.value,
                severity=event.severity.value,
                user_id=str(event.user_id) if event.user_id is not None else None,
                username=event.username,
                client_ip=_normalize_client_ip(event.client_ip),
                user_agent=event.user_agent[:500] if event.user_agent else None,
                timestamp=event.timestamp,
                request_path=event.request_path,
                request_method=event.request_method,
                additional_data=additional_data,
                session_id=event.session_id,
                success=event.outcome.value == "success",
                error_message=event.error_message,
            )
            batch_to_flush: list = []
            with self._lock:
                self._buffer.append(record)
                if len(self._buffer) >= self.batch_size:
                    batch_to_flush = self._buffer
                    self._buffer = []
            if batch_to_flush:
                # Isolate sink writes in a savepoint so audit errors never roll back a mutation.
                _bulk_create_isolated(AuditEvent, batch_to_flush)
        except Exception as e:
            logger.error(f"Failed to write event to database: {e}")

    def flush(self) -> None:
        from rail_django.extensions.audit.models import get_audit_event_model

        with self._lock:
            if not self._buffer:
                return
            batch_to_flush = self._buffer
            self._buffer = []
        try:
            AuditEvent = get_audit_event_model()
            _bulk_create_isolated(AuditEvent, batch_to_flush)
        except Exception as e:
            logger.error(f"Failed to flush buffered audit events: {e}")

    def close(self) -> None:
        self.flush()
