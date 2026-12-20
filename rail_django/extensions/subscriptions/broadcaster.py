"""
Broadcast model events to subscription groups.
"""

from __future__ import annotations

import logging
import json
import re
from datetime import date, datetime, time
from typing import Any, Dict, Optional

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

logger = logging.getLogger(__name__)

_SIGNALS_CONNECTED = False
_SENSITIVE_SNAPSHOT_RE = re.compile(
    r"(?:password|secret|token|api_key|private_key|credential|otp|totp|session|salt|signature|ssn|credit_card|cvv|passcode)",
    re.IGNORECASE,
)


def _snapshot_instance(instance) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for field in instance._meta.concrete_fields:
        key = getattr(field, "attname", field.name)
        if _SENSITIVE_SNAPSHOT_RE.search(field.name) or _SENSITIVE_SNAPSHOT_RE.search(key):
            continue
        try:
            value = field.value_from_object(instance)
            if isinstance(value, (date, datetime, time)):
                value = value.isoformat()
            try:
                data[key] = json.loads(json.dumps(value, cls=DjangoJSONEncoder))
            except TypeError:
                data[key] = field.value_to_string(instance)
        except Exception:
            data[key] = getattr(instance, key, None)
    return data


def ensure_broadcast_signals() -> None:
    global _SIGNALS_CONNECTED
    if _SIGNALS_CONNECTED:
        return

    post_save.connect(
        _handle_post_save,
        dispatch_uid="rail_django_subscription_post_save",
    )
    post_delete.connect(
        _handle_post_delete,
        dispatch_uid="rail_django_subscription_post_delete",
    )
    _SIGNALS_CONNECTED = True


def _handle_post_save(sender, instance, created: bool, **kwargs) -> None:
    if kwargs.get("raw"):
        return
    event = "created" if created else "updated"
    _schedule_events(instance, [event, "changed"], deleted=False)


def _handle_post_delete(sender, instance, **kwargs) -> None:
    if kwargs.get("raw"):
        return
    _schedule_events(instance, ["deleted", "changed"], deleted=True)


def _schedule_events(instance, events: list[str], *, deleted: bool = False) -> None:
    from .registry import iter_subscriptions_for_model

    targets = [
        (event, list(iter_subscriptions_for_model(instance.__class__, event)))
        for event in events
    ]
    targets = [(event, subs) for event, subs in targets if subs]
    if not targets:
        return

    snapshot = _snapshot_instance(instance)
    pk_str = str(instance.pk) if instance.pk is not None else None
    ts_str = timezone.now().isoformat()
    for event, subscriptions in targets:
        _schedule_broadcast(
            instance,
            event,
            deleted=deleted,
            subscriptions=subscriptions,
            snapshot=snapshot,
            pk_str=pk_str,
            ts_str=ts_str,
        )


def _schedule_broadcast(
    instance,
    event: str,
    *,
    deleted: bool = False,
    subscriptions: Optional[list] = None,
    snapshot: Optional[dict[str, Any]] = None,
    pk_str: Optional[str] = None,
    ts_str: Optional[str] = None,
) -> None:
    if subscriptions is None:
        from .registry import iter_subscriptions_for_model

        subscriptions = list(iter_subscriptions_for_model(instance.__class__, event))
    if not subscriptions:
        return

    payload = {
        "event": event,
        "pk": pk_str if pk_str is not None else (str(instance.pk) if instance.pk is not None else None),
        "snapshot": snapshot if snapshot is not None else _snapshot_instance(instance),
        "timestamp": ts_str or timezone.now().isoformat(),
        "deleted": deleted,
    }

    def _broadcast() -> None:
        for schema_name, subscription_class in subscriptions:
            try:
                group_name = getattr(subscription_class, "group_name", None)
                subscription_class.broadcast(
                    group=group_name,
                    payload=payload,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to broadcast %s event for %s in schema '%s': %s",
                    event,
                    instance.__class__.__name__,
                    schema_name,
                    exc,
                )

    try:
        transaction.on_commit(_broadcast)
    except Exception:
        _broadcast()
