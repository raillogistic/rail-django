"""
Audit extension - provides AuditEventModel for storing security events.

For logging events, use the security API:

    from rail_django.security import security, EventType
    security.emit(EventType.AUTH_LOGIN_SUCCESS, request=request)
"""

from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from ...security.events.types import EventType
from .models import AuditEventModel, get_audit_event_model
from .graphql import LogFrontendAuditMutation


class _AuditLogger:
    def get_security_report(self, hours: int = 24) -> dict:
        """Count logins, blocked requests and their main sources over the last hours."""
        events = get_audit_event_model().objects.filter(
            timestamp__gte=timezone.now() - timedelta(hours=hours)
        )
        failed = events.filter(event_type=EventType.AUTH_LOGIN_FAILURE.value)

        def top(field: str) -> list[dict]:
            return list(
                failed.exclude(**{f"{field}__isnull": True})
                .values(field)
                .annotate(count=Count("id"))
                .order_by("-count")[:10]
            )

        counts = events.aggregate(
            total_events=Count("id"),
            successful_logins=Count(
                "id", filter=Q(event_type=EventType.AUTH_LOGIN_SUCCESS.value)
            ),
            failed_logins=Count(
                "id", filter=Q(event_type=EventType.AUTH_LOGIN_FAILURE.value)
            ),
            suspicious_activities=Count(
                "id",
                filter=Q(event_type__startswith="query.blocked")
                | Q(event_type=EventType.QUERY_INJECTION_ATTEMPT.value),
            ),
            rate_limited_requests=Count(
                "id", filter=Q(event_type=EventType.RATE_LIMIT_EXCEEDED.value)
            ),
        )
        return {
            "period_hours": hours,
            **counts,
            "top_failed_ips": top("client_ip"),
            "top_targeted_users": top("username"),
        }


audit_logger = _AuditLogger()

__all__ = [
    "AuditEventModel",
    "get_audit_event_model",
    "LogFrontendAuditMutation",
    "audit_logger",
]
