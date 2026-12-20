"""
Health Checker for Django GraphQL Auto

This module provides the HealthChecker class for comprehensive health monitoring
of the GraphQL application including schema validation, database connectivity,
cache system status, and performance metrics.
"""

import copy
import logging
import os
from pathlib import Path
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import psutil
from django.conf import settings
from django.core.cache import cache
from django.db import connections

from .types import HealthStatus, SystemMetrics
from .utils import count_active_connections, generate_recommendations, get_database_info

logger = logging.getLogger(__name__)


class HealthChecker:
    """
    Comprehensive health checking system for GraphQL application.

    Provides health checks for:
    - GraphQL schema validation
    - Database connectivity
    - Cache system status
    - System resources
    - Performance metrics
    """

    _process_start_time = time.time()
    _cache_lock = threading.RLock()
    _system_metrics_cache: Optional[SystemMetrics] = None
    _system_metrics_cache_ts: float = 0.0
    _health_report_cache: Optional[Dict[str, Any]] = None
    _health_report_cache_ts: float = 0.0

    def __init__(self) -> None:
        """Initialize the health checker with process start time."""
        self.start_time = self._process_start_time
        self._cache_stats = {"hits": 0, "misses": 0}

    def _resolve_cache_ttl(
        self, ttl_seconds: Optional[float], setting_name: str, default: float
    ) -> float:
        """Resolve cache TTL from parameter, settings, or default."""
        if ttl_seconds is None:
            ttl_seconds = getattr(settings, setting_name, default)
        try:
            ttl_value = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl_value = 0.0
        return max(0.0, ttl_value)

    def _get_cached_system_metrics(self, ttl_seconds: float) -> Optional[SystemMetrics]:
        """Get cached system metrics if still valid."""
        if ttl_seconds <= 0:
            return None
        now = time.monotonic()
        cache_owner = type(self)
        with cache_owner._cache_lock:
            cached = cache_owner._system_metrics_cache
            if cached and (now - cache_owner._system_metrics_cache_ts) <= ttl_seconds:
                return cached
        return None

    def _set_cached_system_metrics(self, metrics: SystemMetrics) -> None:
        """Store system metrics in cache."""
        cache_owner = type(self)
        with cache_owner._cache_lock:
            cache_owner._system_metrics_cache = SystemMetrics(**asdict(metrics))
            cache_owner._system_metrics_cache_ts = time.monotonic()

    def _get_cached_health_report(self, ttl_seconds: float) -> Optional[Dict[str, Any]]:
        """Get cached health report if still valid."""
        if ttl_seconds <= 0:
            return None
        now = time.monotonic()
        cache_owner = type(self)
        with cache_owner._cache_lock:
            cached = cache_owner._health_report_cache
            if cached and (now - cache_owner._health_report_cache_ts) <= ttl_seconds:
                return cached
        return None

    def _set_cached_health_report(self, report: Dict[str, Any]) -> None:
        """Store health report in cache."""
        cache_owner = type(self)
        with cache_owner._cache_lock:
            cache_owner._health_report_cache = copy.deepcopy(report)
            cache_owner._health_report_cache_ts = time.monotonic()

    def _get_health_schema_candidates(self) -> List[str]:
        """
        Resolve candidate schema names to validate for schema health.

        Priority:
        1. `HEALTH_CHECK_SCHEMA_NAME` (explicit override)
        2. Enabled schemas from the schema registry
        3. Enabled schemas from `RAIL_DJANGO_GRAPHQL_SCHEMAS`
        4. Conventional fallbacks (`gql`, `default`)
        """
        candidates: List[str] = []

        configured_name = getattr(settings, "HEALTH_CHECK_SCHEMA_NAME", None)
        if isinstance(configured_name, str):
            configured_name = configured_name.strip()
            if configured_name:
                candidates.append(configured_name)

        try:
            from rail_django.core.registry import schema_registry

            schema_registry.discover_schemas()
            enabled_names = schema_registry.get_schema_names(enabled_only=True)
            all_names = schema_registry.get_schema_names(enabled_only=False)
            for schema_name in [*enabled_names, *all_names]:
                if isinstance(schema_name, str) and schema_name:
                    candidates.append(schema_name)
        except Exception as e:
            logger.debug("Unable to resolve schema candidates from registry: %s", e)

        schema_configs = getattr(settings, "RAIL_DJANGO_GRAPHQL_SCHEMAS", {})
        if isinstance(schema_configs, dict):
            for schema_name, schema_config in schema_configs.items():
                if not isinstance(schema_name, str) or not schema_name:
                    continue
                if isinstance(schema_config, dict) and not schema_config.get("enabled", True):
                    continue
                candidates.append(schema_name)

        candidates.extend(["gql", "default"])

        deduped: List[str] = []
        for candidate in candidates:
            if candidate not in deduped:
                deduped.append(candidate)
        return deduped

    def check_schema_health(self) -> HealthStatus:
        """Check GraphQL schema health and validation."""
        start_time = time.time()

        try:
            from rail_django.core.schema import get_schema
            schema = None
            resolved_schema_name = "default"
            last_error: Optional[Exception] = None

            for candidate in self._get_health_schema_candidates():
                try:
                    schema = get_schema(candidate)
                    resolved_schema_name = candidate
                    break
                except Exception as e:
                    last_error = e
                    logger.debug(
                        "Health schema candidate '%s' failed to load: %s",
                        candidate,
                        e,
                    )

            if not schema:
                message = "GraphQL schema not found or not initialized"
                if last_error:
                    message = f"Schema health check failed: {str(last_error)}"
                return HealthStatus(
                    component="schema",
                    status="unhealthy",
                    message=message,
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                )

            try:
                simple_query = "{ __typename }"
                result = schema.execute(simple_query)

                if result.errors:
                    return HealthStatus(
                        component="schema",
                        status="degraded",
                        message=f"Schema validation errors: {[str(e) for e in result.errors]}",
                        response_time_ms=(time.time() - start_time) * 1000,
                        timestamp=datetime.now(timezone.utc),
                        details={"errors": [str(e) for e in result.errors]},
                    )

                # Fast type count without querying
                type_count = len(schema.graphql_schema.type_map) if hasattr(schema, 'graphql_schema') else 0
                return HealthStatus(
                    component="schema",
                    status="healthy",
                    message=(
                        f"Schema '{resolved_schema_name}' validation successful "
                        f"with {type_count} types"
                    ),
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                    details={
                        "schema_name": resolved_schema_name,
                        "type_count": type_count,
                    },
                )

            except Exception as e:
                return HealthStatus(
                    component="schema",
                    status="unhealthy",
                    message=f"Schema validation failed: {str(e)}",
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                    details={"error": str(e)},
                )

        except Exception as e:
            return HealthStatus(
                component="schema",
                status="unhealthy",
                message=f"Schema health check failed: {str(e)}",
                response_time_ms=(time.time() - start_time) * 1000,
                timestamp=datetime.now(timezone.utc),
                details={"error": str(e)},
            )

    def check_database_health(self) -> List[HealthStatus]:
        """Check database connectivity for all configured databases."""
        health_statuses = []

        for db_alias in connections:
            start_time = time.time()

            try:
                conn = connections[db_alias]
                with conn.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    result = cursor.fetchone()

                if result and result[0] == 1:
                    db_info = get_database_info(conn, db_alias)
                    health_statuses.append(
                        HealthStatus(
                            component=f"database_{db_alias}",
                            status="healthy",
                            message=f"Database {db_alias} connection successful",
                            response_time_ms=(time.time() - start_time) * 1000,
                            timestamp=datetime.now(timezone.utc),
                            details=db_info,
                        )
                    )
                else:
                    health_statuses.append(
                        HealthStatus(
                            component=f"database_{db_alias}",
                            status="unhealthy",
                            message=f"Database {db_alias} query returned unexpected result",
                            response_time_ms=(time.time() - start_time) * 1000,
                            timestamp=datetime.now(timezone.utc),
                        )
                    )

            except Exception as e:
                error_msg = (
                    str(e)
                    if getattr(settings, "DEBUG", False)
                    else "Connection failed"
                )
                health_statuses.append(
                    HealthStatus(
                        component=f"database_{db_alias}",
                        status="unhealthy",
                        message=f"Database {db_alias} connection failed: {error_msg}",
                        response_time_ms=(time.time() - start_time) * 1000,
                        timestamp=datetime.now(timezone.utc),
                        details={"error": error_msg},
                    )
                )

        return health_statuses

    def check_readiness(self) -> HealthStatus:
        """Lightweight DB connectivity probe (`SELECT 1`) for unauthenticated readiness checks."""
        start_time = time.time()
        try:
            conn = connections["default"]
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
            if row and row[0] == 1:
                return HealthStatus(
                    component="database_default",
                    status="healthy",
                    message="Database readiness check succeeded",
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                )
            return HealthStatus(
                component="database_default",
                status="unhealthy",
                message="Database readiness probe returned unexpected result",
                response_time_ms=(time.time() - start_time) * 1000,
                timestamp=datetime.now(timezone.utc),
            )
        except Exception as e:
            error_msg = (
                str(e) if getattr(settings, "DEBUG", False) else "Database unavailable"
            )
            return HealthStatus(
                component="database_default",
                status="unhealthy",
                message=f"Database readiness check failed: {error_msg}",
                response_time_ms=(time.time() - start_time) * 1000,
                timestamp=datetime.now(timezone.utc),
            )

    def check_cache_health(self) -> List[HealthStatus]:
        """Probe configured Django cache backend health with a short-lived roundtrip key."""
        start_time = time.time()
        probe_key = f"rail_django:health_probe:{os.getpid()}:{threading.get_ident()}"
        probe_value = "ok"
        try:
            cache.set(probe_key, probe_value, timeout=5)
            fetched = cache.get(probe_key)
            cache.delete(probe_key)
            if fetched == probe_value:
                return [
                    HealthStatus(
                        component="cache_default",
                        status="healthy",
                        message="Cache roundtrip probe succeeded",
                        response_time_ms=(time.time() - start_time) * 1000,
                        timestamp=datetime.now(timezone.utc),
                        details={"telemetry_available": False},
                    )
                ]
            return [
                HealthStatus(
                    component="cache_default",
                    status="degraded",
                    message="Cache roundtrip probe mismatch",
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                    details={"telemetry_available": False},
                )
            ]
        except Exception as e:
            error_msg = (
                str(e) if getattr(settings, "DEBUG", False) else "Cache backend error"
            )
            return [
                HealthStatus(
                    component="cache_default",
                    status="unhealthy",
                    message=f"Cache probe failed: {error_msg}",
                    response_time_ms=(time.time() - start_time) * 1000,
                    timestamp=datetime.now(timezone.utc),
                    details={"error": error_msg, "telemetry_available": False},
                )
            ]

    def get_system_metrics(
        self, *, use_cache: bool = True, ttl_seconds: Optional[float] = None
    ) -> SystemMetrics:
        """Get comprehensive system performance metrics."""
        ttl_value = self._resolve_cache_ttl(
            ttl_seconds, "HEALTH_METRICS_CACHE_TTL_SECONDS", 5.0
        )
        if use_cache:
            cached = self._get_cached_system_metrics(ttl_value)
            if cached:
                return SystemMetrics(**asdict(cached))

        start_time = time.perf_counter()
        try:
            cpu_percent = psutil.cpu_percent(interval=0.0)
            memory = psutil.virtual_memory()
            disk_root = Path.cwd().anchor or "/"
            disk = psutil.disk_usage(disk_root)

            metrics = SystemMetrics(
                cpu_usage_percent=cpu_percent,
                memory_usage_percent=memory.percent,
                memory_used_mb=memory.used / (1024 * 1024),
                memory_available_mb=memory.available / (1024 * 1024),
                disk_usage_percent=(disk.used / disk.total) * 100 if disk.total else 0.0,
                active_connections=count_active_connections(),
                cache_hit_rate=0.0,
                uptime_seconds=time.time() - self.start_time,
                collection_time_ms=(time.perf_counter() - start_time) * 1000,
            )
            if use_cache and ttl_value > 0:
                self._set_cached_system_metrics(metrics)
            return metrics

        except Exception as e:
            logger.error(f"Failed to get system metrics: {e}")
            metrics = SystemMetrics(
                cpu_usage_percent=0.0,
                memory_usage_percent=0.0,
                memory_used_mb=0.0,
                memory_available_mb=0.0,
                disk_usage_percent=0.0,
                active_connections=0,
                cache_hit_rate=0.0,
                uptime_seconds=time.time() - self.start_time,
                collection_time_ms=(time.perf_counter() - start_time) * 1000,
            )
            if use_cache and ttl_value > 0:
                self._set_cached_system_metrics(metrics)
            return metrics

    def get_comprehensive_health_report(
        self, *, use_cache: bool = True, ttl_seconds: Optional[float] = None
    ) -> Dict[str, Any]:
        """Generate a comprehensive health report without holding `_cache_lock` during I/O."""
        ttl_value = self._resolve_cache_ttl(
            ttl_seconds, "HEALTH_REPORT_CACHE_TTL_SECONDS", 5.0
        )
        if use_cache:
            cached_report = self._get_cached_health_report(ttl_value)
            if cached_report:
                return copy.deepcopy(cached_report)

        report = self._generate_and_cache_report(ttl_value, use_cache=False)
        if use_cache and ttl_value > 0:
            self._set_cached_health_report(report)
        return report

    def _generate_and_cache_report(self, ttl_value: float, use_cache: bool) -> Dict[str, Any]:
        report_start_time = time.perf_counter()

        schema_health = self.check_schema_health()
        database_health = self.check_database_health()
        cache_health = self.check_cache_health()
        system_metrics = self.get_system_metrics(use_cache=use_cache)

        all_statuses = [schema_health] + database_health + cache_health

        healthy_count = sum(1 for s in all_statuses if s.status == "healthy")
        degraded_count = sum(1 for s in all_statuses if s.status == "degraded")
        unhealthy_count = sum(1 for s in all_statuses if s.status == "unhealthy")

        if unhealthy_count > 0:
            overall_status = "unhealthy"
        elif degraded_count > 0:
            overall_status = "degraded"
        else:
            overall_status = "healthy"

        report = {
            "overall_status": overall_status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "report_generation_time_ms": (time.perf_counter() - report_start_time) * 1000,
            "summary": {
                "total_components": len(all_statuses),
                "healthy": healthy_count,
                "degraded": degraded_count,
                "unhealthy": unhealthy_count,
            },
            "components": {
                "schema": schema_health.to_dict(),
                "databases": [status.to_dict() for status in database_health],
                "caches": [status.to_dict() for status in cache_health],
            },
            "system_metrics": asdict(system_metrics),
            "recommendations": generate_recommendations(all_statuses, system_metrics),
        }
        
        # Note: We skip calling _set_cached_health_report here because it acquires the lock again,
        # which would cause a deadlock since we already hold _cache_lock.
        # Instead, we directly update the cache variables.
        if use_cache and ttl_value > 0:
            cache_owner = type(self)
            cache_owner._health_report_cache = copy.deepcopy(report)
            cache_owner._health_report_cache_ts = time.monotonic()

        return report

    def summarize_report(self, comprehensive: Dict[str, Any]) -> Dict[str, Any]:
        """Summarize a comprehensive report into lightweight counters."""
        summary = comprehensive.get("summary", {})
        return {
            "overall_status": comprehensive.get("overall_status"),
            "timestamp": comprehensive.get("timestamp"),
            "report_generation_time_ms": comprehensive.get("report_generation_time_ms"),
            "healthy_components": summary.get("healthy", 0),
            "degraded_components": summary.get("degraded", 0),
            "unhealthy_components": summary.get("unhealthy", 0),
            "total_components": summary.get("total_components", 0),
            "components": comprehensive.get("components", {}),
            "system_metrics": comprehensive.get("system_metrics", {}),
            "recommendations": comprehensive.get("recommendations", []),
        }


# Global health checker instance
health_checker = HealthChecker()
