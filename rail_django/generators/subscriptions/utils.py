"""
Internal utility functions for subscription generation.
"""

import copy
import re
import logging
from datetime import date, datetime
from typing import Any, Optional

import graphene
from django.contrib.auth.models import AnonymousUser
from django.db import models
from django.utils import timezone

from ...security.field_permissions import mask_sensitive_fields
from ...utils.hashing import short_hash

logger = logging.getLogger(__name__)

_GROUP_NAME_SAFE_RE = re.compile(r"[^0-9A-Za-z_.-]")


class RailSubscription(graphene.ObjectType):
    """
    Base class for Rail Django subscriptions.
    Replaces channels_graphql_ws.Subscription to remove dependency.
    """
    
    @classmethod
    def as_field(cls, args: dict[str, graphene.Argument]) -> graphene.Field:
        """
        Build the schema field.

        The consumer runs it twice: ``subscribe`` returns the groups to listen to, then
        ``publish`` returns the data for this user, or None to send nothing.
        """

        def resolver(root, info, **kwargs):
            context = info.context
            if getattr(context, "is_subscription", False):
                context.subscription_groups.update(cls.subscribe(root, info, **kwargs))
            elif getattr(context, "is_publication", False):
                return cls.publish(root, info, **kwargs)
            return None

        return graphene.Field(cls, args=args, resolver=resolver)

    @classmethod
    def broadcast(cls, group: str, payload: Any) -> None:
        """
        Broadcast a payload to a named group.
        Consumers listening to this group will trigger the 'publish' method.
        """
        try:
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync
            
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(
                    group,
                    {
                        "type": "graphql.subscription.broadcast",
                        "payload": payload,
                        "group": group
                    }
                )
        except ImportError:
            logger.warning("Channels not installed, cannot broadcast subscription")
        except Exception as e:
            logger.error(f"Failed to broadcast subscription event: {e}")


def _get_subscription_base() -> type:
    return RailSubscription


def _sanitize_group_name(value: str, max_length: int = 90) -> str:
    safe = _GROUP_NAME_SAFE_RE.sub("_", value)
    if len(safe) <= max_length:
        return safe
    digest = short_hash(safe, length=10)
    trimmed = safe[: max_length - 11]
    return f"{trimmed}-{digest}"


def _build_group_name(schema_name: str, model_label: str, event: str) -> str:
    base = f"rail_sub:{schema_name}:{model_label}:{event}"
    return _sanitize_group_name(base)


def _get_context_user(info: graphene.ResolveInfo) -> Any:
    context = getattr(info, "context", None)
    if context is None:
        return None
    if isinstance(context, dict):
        user = context.get("user")
        if user is not None: return user
        scope = context.get("scope")
        if isinstance(scope, dict): return scope.get("user")
        return None
    user = getattr(context, "user", None)
    if user is not None: return user
    scope = getattr(context, "scope", None)
    if isinstance(scope, dict): return scope.get("user")
    return None


def _coerce_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _apply_field_masks(
    instance: models.Model, info: graphene.ResolveInfo, model: type[models.Model]
) -> models.Model:
    masked_instance = copy.copy(instance)
    context_user = _get_context_user(info)
    if context_user is None:
        context_user = AnonymousUser()
    if getattr(context_user, "is_superuser", False):
        return masked_instance

    field_defs = list(masked_instance._meta.concrete_fields)
    snapshot: dict[str, Any] = {}
    for field in field_defs:
        if field.is_relation and (field.many_to_one or field.one_to_one):
            val = getattr(masked_instance, field.attname, None)
        else:
            val = getattr(masked_instance, field.name, None)
        snapshot[field.name] = val

    masked = mask_sensitive_fields(snapshot, context_user, model, instance=masked_instance)
    for field in field_defs:
        name = field.name
        attname = getattr(field, "attname", name)
        if name in masked:
            setattr(masked_instance, attname, masked[name])
        else:
            setattr(masked_instance, attname, None)
    return masked_instance


def _build_instance_from_payload(
    model: type[models.Model], payload: Any
) -> Optional[models.Model]:
    if not isinstance(payload, dict):
        return None
    instance = payload.get("instance")
    if isinstance(instance, model):
        return instance
    snapshot = payload.get("snapshot") or payload.get("instance_data") or payload.get("data")
    if isinstance(snapshot, dict):
        fields = {field.attname: field for field in model._meta.concrete_fields}
        instance = model()
        for key, value in snapshot.items():
            if key == "pk": key = model._meta.pk.attname
            if key in fields:
                setattr(instance, key, fields[key].to_python(value))
        if getattr(instance, "pk", None) is not None:
            instance._state.adding = False
        return instance
    pk = payload.get("pk") or payload.get("id") or payload.get("instance_id")
    if pk is not None:
        instance = model()
        setattr(instance, model._meta.pk.attname, pk)
        instance._state.adding = False
        return instance
    return None
