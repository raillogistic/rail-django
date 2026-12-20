import json
import logging
from typing import TYPE_CHECKING, Optional
from django.core.serializers.json import DjangoJSONEncoder
from .base import EventSink

if TYPE_CHECKING:
    from ..types import SecurityEvent

logger = logging.getLogger(__name__)


class WebhookSink(EventSink):
    """Sends events to external webhook."""

    def __init__(
        self,
        url: str,
        timeout: int = 5,
        headers: Optional[dict] = None,
        min_severity: str = "warning"
    ):
        self.url = url
        self.timeout = timeout
        self.headers = headers or {"Content-Type": "application/json"}
        self.min_severity = min_severity
        self._severity_order = ["debug", "info", "warning", "error", "critical"]

    def _should_send(self, event: "SecurityEvent") -> bool:
        try:
            event_level = self._severity_order.index(event.severity.value)
            min_level = self._severity_order.index(self.min_severity)
            return event_level >= min_level
        except ValueError:
            return True  # Default to sending if severity not found

    def write(self, event: "SecurityEvent") -> None:
        if not self._should_send(event):
            return

        try:
            from rail_django.utils.network import safe_http_request, webhook_url_rules

            headers = dict(self.headers or {})
            headers.setdefault("Content-Type", "application/json")
            response = safe_http_request(
                "POST",
                self.url,
                data=json.dumps(event.to_dict(), cls=DjangoJSONEncoder).encode("utf-8"),
                headers=headers,
                timeout=self.timeout,
                max_redirects=0,
                **webhook_url_rules(self.url),
            )
            if response.status_code >= 400:
                raise RuntimeError(f"Webhook returned HTTP {response.status_code}")
        except Exception as e:
            logger.warning(f"Failed to send event to webhook: {e}")
