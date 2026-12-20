"""
Task mutations and decorator.
"""

import inspect
import logging
import uuid
from typing import Any, Callable, Optional, Union, get_args, get_origin

import graphene
from django.db import transaction
from django.utils import timezone
from graphene.types.generic import GenericScalar
from graphql import GraphQLError

from .models import TaskExecution, TaskStatus
from .config import get_task_settings
from .utils import (
    _authentication_required,
    _get_context_user,
    _resolve_schema_name,
    _snapshot_context,
    _safe_json_payload,
    _update_task_execution,
)
from .executor import _schedule_task_execution, _call_task_callable
from .queries import TaskExecutionPayloadType

logger = logging.getLogger(__name__)


def _resolve_call_mode(signature: inspect.Signature) -> str:
    params = [
        param
        for param in signature.parameters.values()
        if param.kind
        in (
            param.POSITIONAL_ONLY,
            param.POSITIONAL_OR_KEYWORD,
            param.KEYWORD_ONLY,
        )
    ]
    if params and params[0].name == "info":
        return "info"
    if len(params) >= 2 and params[0].name in {"root", "parent", "self"}:
        if params[1].name == "info":
            return "root_info"
    return "kwargs"


def _callable_path(func: Callable[..., Any]) -> Optional[str]:
    qualname = getattr(func, "__qualname__", "")
    if "<locals>" in qualname:
        return None
    return f"{func.__module__}.{qualname}"


def _convert_annotation_to_graphene(annotation: Any) -> type[graphene.Scalar]:
    if annotation is inspect.Parameter.empty:
        return graphene.String

    origin = get_origin(annotation)
    if origin is not None:
        if origin in {list, tuple, set, dict}:
            return GenericScalar
        if origin is Union:
            args = [arg for arg in get_args(annotation) if arg is not type(None)]
            if args:
                return _convert_annotation_to_graphene(args[0])

    if isinstance(annotation, str):
        lowered = annotation.lower()
        if lowered in {"int", "integer"}:
            return graphene.Int
        if lowered in {"float"}:
            return graphene.Float
        if lowered in {"bool", "boolean"}:
            return graphene.Boolean
        if lowered in {"dict", "mapping", "list", "tuple", "set", "any"}:
            return GenericScalar
        return graphene.String

    try:
        if issubclass(annotation, graphene.Scalar):
            return annotation
    except Exception:
        pass

    type_mapping = {
        str: graphene.String,
        int: graphene.Int,
        float: graphene.Float,
        bool: graphene.Boolean,
        dict: GenericScalar,
        list: GenericScalar,
        Any: GenericScalar,
    }
    return type_mapping.get(annotation, graphene.String)


def task_mutation(
    *,
    name: Optional[str] = None,
    track_progress: bool = True,
    max_retries: Optional[int] = None,
    queue: Optional[str] = None,
):
    """
    Turn a function into a mutation that runs it in the background.

    ``max_retries`` runs the whole function again after a failure, including the work it
    already did: set it only for a function that is safe to repeat.
    """
    def decorator(func: Callable[..., Any]):
        signature = inspect.signature(func)
        call_mode = _resolve_call_mode(signature)

        arguments: dict[str, Any] = {}
        for param in signature.parameters.values():
            if param.name in {"root", "info"}:
                continue
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            gql_type = _convert_annotation_to_graphene(param.annotation)
            if param.default is inspect.Parameter.empty:
                arguments[param.name] = gql_type(required=True)
            else:
                arguments[param.name] = gql_type(default_value=param.default)

        arguments_type = type("Arguments", (), arguments)
        task_name = name or func.__name__

        class TaskMutation(graphene.Mutation):
            Arguments = arguments_type

            task_id = graphene.ID(required=True)
            status = graphene.String(required=True)
            task = graphene.Field(TaskExecutionPayloadType)
            error = graphene.String()

            @staticmethod
            def mutate(root, info, **kwargs):
                schema_name = _resolve_schema_name(info)
                settings_obj = get_task_settings(schema_name)
                if not settings_obj.enabled:
                    raise GraphQLError("Task orchestration is disabled.")

                user = _get_context_user(getattr(info, "context", None))
                if _authentication_required(schema_name) and (
                    not user or not getattr(user, "is_authenticated", False)
                ):
                    raise GraphQLError("Authentication required.")

                track_db = bool(settings_obj.track_in_database)
                context_payload = _snapshot_context(info, schema_name, track_progress)
                context_payload["call_mode"] = call_mode
                context_payload["track_in_database"] = track_db
                if queue:
                    context_payload["queue"] = str(queue)
                metadata = {
                    "schema_name": schema_name,
                    "payload": _safe_json_payload(kwargs),
                }
                if context_payload.get("user_id") is not None:
                    metadata["user_id"] = context_payload.get("user_id")
                if context_payload.get("tenant_id") is not None:
                    metadata["tenant_id"] = context_payload.get("tenant_id")

                retries = max_retries if max_retries is not None else settings_obj.max_retries
                max_retries_value = max(0, int(retries or 0))
                context_payload["max_retries"] = max_retries_value

                if track_db:
                    task = TaskExecution.objects.create(
                        name=task_name,
                        status=TaskStatus.PENDING,
                        progress=0,
                        metadata=metadata,
                        owner_id=context_payload.get("user_id"),
                        max_retries=max_retries_value,
                    )
                    task_id_str = str(task.id)
                    initial_status = task.status
                else:
                    task = None
                    task_id_str = str(uuid.uuid4())
                    initial_status = TaskStatus.PENDING

                func_path = _callable_path(func)
                payload = _safe_json_payload(kwargs)

                schedule_error: Optional[str] = None

                def _enqueue():
                    nonlocal schedule_error
                    error = _schedule_task_execution(
                        task_id=task_id_str,
                        schema_name=schema_name,
                        func=func,
                        func_path=func_path,
                        payload=payload,
                        context_payload=context_payload,
                        backend=settings_obj.backend,
                        default_queue=(str(queue) if queue else settings_obj.default_queue),
                    )
                    if error:
                        schedule_error = error
                        if track_db:
                            _update_task_execution(
                                task_id_str,
                                schema_name=schema_name,
                                status=TaskStatus.FAILED,
                                error=error,
                                completed_at=timezone.now(),
                            )

                if settings_obj.backend == "sync":
                    _enqueue()
                else:
                    try:
                        transaction.on_commit(_enqueue)
                    except Exception:
                        _enqueue()

                if track_db and task is not None and settings_obj.backend == "sync":
                    task.refresh_from_db()
                    initial_status = task.status

                return TaskMutation(
                    task_id=task_id_str,
                    status=initial_status,
                    task=task,
                    error=schedule_error,
                )

        return TaskMutation.Field(description=(func.__doc__ or None))

    return decorator
