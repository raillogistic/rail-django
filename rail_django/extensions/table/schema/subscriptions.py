"""Table v3 subscription resolvers."""

import graphene
from graphql import GraphQLError

from ..security.access import (
    can_read_table_model,
    get_table_permissions,
    resolve_table_model,
)
from ..services.subscription_manager import (
    can_emit,
    set_presence,
    subscription_health,
    subscribe,
)


def _authorize_table_subscription(info, app: str, model: str):
    user = getattr(getattr(info, "context", None), "user", None)
    if not user or not getattr(user, "is_authenticated", False) or getattr(
        user, "pk", None
    ) is None:
        raise GraphQLError("Authentication required.")
    try:
        model_cls = resolve_table_model(app, model)
    except LookupError as exc:
        raise GraphQLError(f"Model '{app}.{model}' not found.") from exc
    schema_name = getattr(getattr(info, "context", None), "schema_name", "default")
    permissions = get_table_permissions(user, model_cls)
    if not can_read_table_model(
        user,
        model_cls,
        schema_name=schema_name,
        operation="list",
        permission_snapshot=permissions,
    ):
        raise GraphQLError("Permission denied.")
    return user, str(user.pk)


class TableRowsChangedType(graphene.ObjectType):
    changeType = graphene.String(required=True)
    affectedIds = graphene.List(graphene.ID, required=True)
    updatedFields = graphene.List(graphene.String)
    invalidateCache = graphene.Boolean()


class TableUserPresenceType(graphene.ObjectType):
    userId = graphene.String(required=True)
    username = graphene.String(required=True)
    action = graphene.String(required=True)
    timestamp = graphene.String()
    subscriptionHealth = graphene.JSONString()


class TableSubscriptions(graphene.ObjectType):
    tableRowsChanged = graphene.Field(
        TableRowsChangedType,
        app=graphene.String(required=True),
        model=graphene.String(required=True),
    )
    tableUserPresence = graphene.Field(
        TableUserPresenceType,
        app=graphene.String(required=True),
        model=graphene.String(required=True),
    )

    def resolve_tableRowsChanged(self, info, app: str, model: str):
        _user, user_id = _authorize_table_subscription(info, app, model)
        subscribe(app, model, user_id)
        if not can_emit(app, model):
            return {
                "changeType": "THROTTLED",
                "affectedIds": [],
                "updatedFields": [],
                "invalidateCache": False,
            }
        return {
            "changeType": "NOOP",
            "affectedIds": [],
            "updatedFields": [],
            "invalidateCache": False,
        }

    def resolve_tableUserPresence(self, info, app: str, model: str):
        user, user_id = _authorize_table_subscription(info, app, model)
        username = getattr(user, "username", str(user_id))
        payload = set_presence(app, model, user_id, "VIEWING")
        return {
            "userId": user_id,
            "username": username,
            "action": payload["action"],
            "timestamp": payload["timestamp"],
            "subscriptionHealth": subscription_health(app, model),
        }
