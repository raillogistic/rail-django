"""
Task execution logic and backend integration.
"""

import atexit
import inspect
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Callable, Optional

import graphene
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections
from django.utils import timezone
from graphene.types.generic import GenericScalar

from ...config_proxy import get_setting

from ...generators.subscriptions.utils import RailSubscription
from .models import TaskExecution, TaskStatus
from .config import get_task_settings
from .utils import (
    _update_task_execution,
    _safe_json_value,
    _build_task_group,
    _resolve_schema_name,
    _task_is_expired,
    _task_access_allowed,
)

logger = logging.getLogger(__name__)

_TASK_SUBSCRIPTION_CLASS: Optional[type] = None
_TASK_EXECUTOR: Optional[ThreadPoolExecutor] = None
_TASK_EXECUTOR_WORKERS: int = 0
_TASK_EXECUTOR_LOCK = threading.Lock()
_CANCELED_TASK_IDS: set[str] = set()
_CANCELED_LOCK = threading.Lock()


class TaskCanceledError(Exception):
    """Raised when a background task is cooperatively canceled."""


def _shutdown_task_executor() -> None:
    global _TASK_EXECUTOR, _TASK_EXECUTOR_WORKERS
    with _TASK_EXECUTOR_LOCK:
        executor = _TASK_EXECUTOR
        _TASK_EXECUTOR = None
        _TASK_EXECUTOR_WORKERS = 0
    if executor is not None:
        try:
            executor.shutdown(wait=False)
        except Exception:
            pass


def _get_task_executor(schema_name: str) -> ThreadPoolExecutor:
    global _TASK_EXECUTOR, _TASK_EXECUTOR_WORKERS
    raw_workers = get_setting("task_settings.max_workers", 4, schema_name)
    try:
        max_workers = max(1, min(64, int(raw_workers or 4)))
    except (TypeError, ValueError):
        max_workers = 4
    with _TASK_EXECUTOR_LOCK:
        if _TASK_EXECUTOR is None or _TASK_EXECUTOR_WORKERS != max_workers:
            if _TASK_EXECUTOR is not None:
                try:
                    _TASK_EXECUTOR.shutdown(wait=False)
                except Exception:
                    pass
            _TASK_EXECUTOR = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="rail-task-worker",
            )
            _TASK_EXECUTOR_WORKERS = max_workers
            atexit.register(_shutdown_task_executor)
        return _TASK_EXECUTOR


def cancel_task(task_id: str, *, schema_name: str = "default") -> bool:
    """Cooperatively cancel a task by marking it canceled."""
    tid = str(task_id)
    with _CANCELED_LOCK:
        _CANCELED_TASK_IDS.add(tid)
    updated = TaskExecution.objects.filter(
        pk=tid,
        status__in=[TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRYING],
    ).update(
        status=TaskStatus.CANCELED,
        completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if updated:
        _update_task_execution(tid, schema_name=schema_name, status=TaskStatus.CANCELED)
    return bool(updated)


def _is_task_canceled(task_id: str, *, track_in_database: bool = True) -> bool:
    tid = str(task_id)
    with _CANCELED_LOCK:
        if tid in _CANCELED_TASK_IDS:
            return True
    if not track_in_database:
        return False
    return TaskExecution.objects.filter(pk=tid, status=TaskStatus.CANCELED).exists()


class TaskExecutionHandle:
    def __init__(
        self,
        task_id: str,
        schema_name: str,
        *,
        track_progress: bool = True,
        track_in_database: bool = True,
    ):
        self.task_id = str(task_id)
        self.schema_name = schema_name
        self.track_progress = track_progress
        self.track_in_database = track_in_database

    def is_canceled(self) -> bool:
        return _is_task_canceled(self.task_id, track_in_database=self.track_in_database)

    def raise_if_canceled(self) -> None:
        if self.is_canceled():
            raise TaskCanceledError(f"Task {self.task_id} was canceled.")

    def update_progress(self, progress: int, message: Optional[str] = None) -> None:
        if not self.track_progress or not self.track_in_database:
            return
        metadata_update: Optional[dict[str, Any]] = None
        if message is not None:
            task = TaskExecution.objects.filter(pk=self.task_id).only("metadata").first()
            metadata = {}
            if task and isinstance(task.metadata, dict):
                metadata = dict(task.metadata)
            metadata["progress_message"] = str(message)
            metadata_update = metadata
        updates: dict[str, Any] = {"progress": progress}
        if metadata_update is not None:
            updates["metadata"] = metadata_update
        _update_task_execution(
            self.task_id,
            schema_name=self.schema_name,
            **updates,
        )


def _get_task_subscription_class() -> Optional[type]:
    global _TASK_SUBSCRIPTION_CLASS
    if _TASK_SUBSCRIPTION_CLASS is not None:
        return _TASK_SUBSCRIPTION_CLASS

    from .queries import TaskExecutionPayloadType

    class TaskUpdatedSubscription(RailSubscription):
        task_id = graphene.ID(required=True)
        status = graphene.String(required=True)
        progress = graphene.Int()
        progress_message = graphene.String()
        result = GenericScalar()
        error = graphene.String()
        task = graphene.Field(TaskExecutionPayloadType)

        @staticmethod
        def subscribe(root, info, task_id: str):
            schema_name = _resolve_schema_name(info)
            task = TaskExecution.objects.filter(pk=task_id).first()
            if not task or _task_is_expired(task):
                raise Exception("Task not found.")
            if not _task_access_allowed(info.context, task, schema_name):
                raise Exception("Task not found.")
            return [_build_task_group(schema_name, task_id)]

        @staticmethod
        def publish(payload, info, task_id: str):
            task = TaskExecution.objects.filter(pk=task_id).first()
            if not task or _task_is_expired(task):
                return None
            schema_name = _resolve_schema_name(info)
            if not _task_access_allowed(info.context, task, schema_name):
                return None
            return {
                "task_id": str(task.id),
                "status": task.status,
                "progress": task.progress,
                "progress_message": (
                    task.metadata.get("progress_message")
                    if isinstance(task.metadata, dict)
                    else None
                ),
                "result": task.result,
                "error": task.error,
                "task": task,
            }

    _TASK_SUBSCRIPTION_CLASS = TaskUpdatedSubscription
    return TaskUpdatedSubscription


def _build_task_context(payload: dict[str, Any], task_id: str) -> SimpleNamespace:
    schema_name = payload.get("schema_name") or "default"
    user_id = payload.get("user_id")
    tenant_id = payload.get("tenant_id")
    headers = payload.get("headers") or {}
    track_progress = bool(payload.get("track_progress", True))
    track_in_database = bool(payload.get("track_in_database", True))

    user = None
    if user_id:
        try:
            user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        except Exception:
            user = None

    task_handle = TaskExecutionHandle(
        task_id=task_id,
        schema_name=schema_name,
        track_progress=track_progress,
        track_in_database=track_in_database,
    )
    context = SimpleNamespace(
        user=user,
        schema_name=schema_name,
        tenant_id=tenant_id,
        headers=headers,
        task=task_handle,
    )
    return SimpleNamespace(context=context)


def _call_task_callable(
    func: Callable[..., Any],
    info: Any,
    payload: dict[str, Any],
    mode: str,
):
    if mode == "root_info":
        return func(None, info, **payload)
    if mode == "info":
        return func(info, **payload)
    return func(**payload)


def _import_callable(path: str) -> Optional[Callable[..., Any]]:
    try:
        from django.utils.module_loading import import_string
        return import_string(path)
    except Exception:
        return None


def _execute_task(
    task_id: str,
    func: Optional[Callable[..., Any]],
    func_path: Optional[str],
    payload: dict[str, Any],
    context_payload: dict[str, Any],
) -> None:
    close_old_connections()
    schema_name = context_payload.get("schema_name") or "default"
    settings_obj = get_task_settings(schema_name)
    track_db = bool(
        context_payload.get("track_in_database", settings_obj.track_in_database)
    )
    attempts = 0
    raw_retries = context_payload.get("max_retries", settings_obj.max_retries)
    try:
        max_retries = max(0, int(raw_retries))
    except (TypeError, ValueError):
        max_retries = settings_obj.max_retries
    try:
        while True:
            if _is_task_canceled(task_id, track_in_database=track_db):
                return
            attempts += 1
            now = timezone.now()
            if track_db:
                _update_task_execution(
                    task_id,
                    schema_name=schema_name,
                    status=TaskStatus.RUNNING,
                    started_at=now,
                    attempts=attempts,
                )

            try:
                callable_target = func or _import_callable(func_path or "")
                if callable_target is None:
                    raise RuntimeError("Task callable is not available.")
                info = _build_task_context(context_payload, task_id)
                call_mode = context_payload.get("call_mode", "root_info")
                result = _call_task_callable(callable_target, info, payload, call_mode)
                if _is_task_canceled(task_id, track_in_database=track_db):
                    return
                result_value = _safe_json_value(result)
                completed_at = timezone.now()
                expires_at = None
                if settings_obj.result_ttl_seconds:
                    expires_at = completed_at + timedelta(seconds=settings_obj.result_ttl_seconds)
                if track_db:
                    _update_task_execution(
                        task_id,
                        schema_name=schema_name,
                        status=TaskStatus.SUCCESS,
                        progress=100,
                        result=result_value,
                        completed_at=completed_at,
                        expires_at=expires_at,
                        error=None,
                    )
                return
            except TaskCanceledError:
                if track_db:
                    _update_task_execution(
                        task_id,
                        schema_name=schema_name,
                        status=TaskStatus.CANCELED,
                        completed_at=timezone.now(),
                    )
                return
            except Exception as exc:
                if _is_task_canceled(task_id, track_in_database=track_db):
                    return
                error_text = str(exc)
                if attempts <= max_retries:
                    if track_db:
                        _update_task_execution(
                            task_id,
                            schema_name=schema_name,
                            status=TaskStatus.RETRYING,
                            error=error_text,
                        )
                    if settings_obj.retry_backoff:
                        delay = min(60, 2 ** (attempts - 1))
                        time.sleep(delay)
                    continue
                completed_at = timezone.now()
                expires_at = None
                if settings_obj.result_ttl_seconds:
                    expires_at = completed_at + timedelta(seconds=settings_obj.result_ttl_seconds)
                if track_db:
                    _update_task_execution(
                        task_id,
                        schema_name=schema_name,
                        status=TaskStatus.FAILED,
                        error=error_text,
                        completed_at=completed_at,
                        expires_at=expires_at,
                    )
                return
    finally:
        with _CANCELED_LOCK:
            _CANCELED_TASK_IDS.discard(str(task_id))
        close_old_connections()


def _execute_task_in_thread(
    task_id: str,
    func: Optional[Callable[..., Any]],
    func_path: Optional[str],
    payload: dict[str, Any],
    context_payload: dict[str, Any],
) -> None:
    try:
        _execute_task(task_id, func, func_path, payload, context_payload)
    finally:
        connections.close_all()


def _schedule_task_execution(
    *,
    task_id: str,
    schema_name: str,
    func: Callable[..., Any],
    func_path: Optional[str],
    payload: dict[str, Any],
    context_payload: dict[str, Any],
    backend: str,
    default_queue: str,
) -> Optional[str]:
    if backend == "sync":
        _execute_task(task_id, func, func_path, payload, context_payload)
        return None

    if backend == "thread":
        executor = _get_task_executor(schema_name)
        executor.submit(
            _execute_task_in_thread,
            task_id,
            func,
            func_path,
            payload,
            context_payload,
        )
        return None

    if backend == "celery":
        if task_execute_task is None:
            return "Celery backend not available"
        if not func_path:
            return "Celery backend requires an importable task function."
        task_execute_task.apply_async(
            args=[task_id, func_path, payload, context_payload],
            queue=default_queue,
        )
        return None

    if backend == "dramatiq":
        if task_execute_actor is None:
            return "Dramatiq backend not available"
        if not func_path:
            return "Dramatiq backend requires an importable task function."
        task_execute_actor.send(task_id, func_path, payload, context_payload)
        return None

    if backend == "django_q":
        try:
            from django_q.tasks import async_task
            async_task(_execute_task, task_id, None, func_path, payload, context_payload)
            return None
        except ImportError:
            return "Django Q backend not available"

    return f"Unknown task backend '{backend}'"


# Backend wrappers
try:
    from celery import shared_task
except Exception:
    shared_task = None

if shared_task:
    @shared_task(name="rail_django.task_execute")
    def task_execute_task(task_id: str, func_path: str, payload: dict, context_payload: dict):
        _execute_task(task_id, None, func_path, payload, context_payload)
else:
    task_execute_task = None

try:
    import dramatiq
except Exception:
    dramatiq = None

if dramatiq:
    @dramatiq.actor
    def task_execute_actor(task_id: str, func_path: str, payload: dict, context_payload: dict):
        _execute_task(task_id, None, func_path, payload, context_payload)
else:
    task_execute_actor = None
