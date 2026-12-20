"""
Performance monitor for tracking query execution metrics.
"""

import logging
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from django.db import connection

from .config import QueryOptimizationConfig

logger = logging.getLogger(__name__)


@dataclass
class PerformanceMetrics:
    """Performance metrics for query execution."""

    execution_time: float = 0.0
    query_count: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    complexity_score: int = 0
    memory_usage: int = 0


class _QueryCountWrapper:
    """Lightweight DB execute wrapper counting queries even when DEBUG=False."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, execute, sql, params, many, context):
        self.count += 1
        return execute(sql, params, many, context)


class PerformanceMonitor:
    """Monitors and tracks GraphQL query performance."""

    def __init__(
        self,
        config: QueryOptimizationConfig,
        max_tracked_queries: int = 1000,
        max_entries_per_query: int = 500,
    ):
        self.config = config
        self.max_tracked_queries = max(1, int(max_tracked_queries))
        self.max_entries_per_query = max(1, int(max_entries_per_query))
        self._lock = threading.RLock()
        self.metrics: OrderedDict[str, deque[PerformanceMetrics]] = OrderedDict()

    def _append_metric(self, query_name: str, metrics: PerformanceMetrics) -> None:
        with self._lock:
            bucket = self.metrics.get(query_name)
            if bucket is None:
                while len(self.metrics) >= self.max_tracked_queries:
                    self.metrics.popitem(last=False)
                bucket = deque(maxlen=self.max_entries_per_query)
                self.metrics[query_name] = bucket
            else:
                self.metrics.move_to_end(query_name)
            bucket.append(metrics)

    @contextmanager
    def monitor_query(self, query_name: str):
        """Context manager capturing query execution time and DB query count."""
        ctx = self.start_monitoring(query_name)
        try:
            yield ctx
        finally:
            self.end_monitoring(ctx)

    def start_monitoring(self, query_name: str) -> dict[str, Any]:
        """Start monitoring a query execution."""
        if not self.config.enable_performance_monitoring:
            return {}

        counter = _QueryCounterWrapper_ref = _QueryCountWrapper()
        attached = False
        try:
            connection.execute_wrappers.append(counter)
            attached = True
        except Exception:
            attached = False

        return {
            "start_time": time.time(),
            "initial_query_count": len(connection.queries),
            "query_counter": counter if attached else None,
            "query_name": query_name,
        }

    def end_monitoring(self, context: dict[str, Any]) -> PerformanceMetrics:
        """End monitoring and record metrics."""
        if not self.config.enable_performance_monitoring or not context:
            return PerformanceMetrics()

        counter = context.get("query_counter")
        if counter is not None:
            try:
                connection.execute_wrappers.remove(counter)
            except ValueError:
                pass
            query_count = counter.count
        else:
            query_count = len(connection.queries) - context["initial_query_count"]

        end_time = time.time()
        execution_time = end_time - context["start_time"]

        metrics = PerformanceMetrics(
            execution_time=execution_time, query_count=query_count
        )

        # Store metrics
        query_name = context["query_name"]
        self._append_metric(query_name, metrics)

        # Log slow queries
        if (
            self.config.log_slow_queries
            and execution_time > self.config.slow_query_threshold
        ):
            logger.warning(
                f"Slow query detected: {query_name} took {execution_time:.2f}s "
                f"with {query_count} database queries"
            )

        return metrics

    def record_query_performance(
        self,
        query_name: str,
        execution_time: float,
        cache_hit: bool = False,
        error: str = None,
        query_count: int = None,
    ) -> None:
        """Record query performance metrics."""
        if not self.config.enable_performance_monitoring:
            return

        # Create performance metrics
        metrics = PerformanceMetrics(
            execution_time=execution_time,
            query_count=query_count or 0,
            cache_hits=1 if cache_hit else 0,
            cache_misses=0 if cache_hit else 1,
        )

        # Store metrics
        self._append_metric(query_name, metrics)

        # Log slow queries
        if (
            self.config.log_slow_queries
            and execution_time > self.config.slow_query_threshold
        ):
            logger.warning(
                f"Slow query detected: {query_name} took {execution_time:.2f}s"
                + (f" (cache hit)" if cache_hit else "")
                + (f" - Error: {error}" if error else "")
            )

        # Log errors
        if error:
            logger.error(f"Query error in {query_name}: {error}", exc_info=True)

    def get_performance_stats(self, query_name: str = None) -> dict[str, Any]:
        """Get performance statistics."""
        with self._lock:
            if query_name:
                query_metrics = list(self.metrics.get(query_name, ()))
                if not query_metrics:
                    return {}

                return {
                    "query_name": query_name,
                    "total_executions": len(query_metrics),
                    "avg_execution_time": sum(m.execution_time for m in query_metrics)
                    / len(query_metrics),
                    "avg_query_count": sum(m.query_count for m in query_metrics)
                    / len(query_metrics),
                    "max_execution_time": max(m.execution_time for m in query_metrics),
                    "min_execution_time": min(m.execution_time for m in query_metrics),
                }
            else:
                all_metrics = []
                for metrics_list in self.metrics.values():
                    all_metrics.extend(metrics_list)

                if not all_metrics:
                    return {}

                return {
                    "total_queries": len(all_metrics),
                    "avg_execution_time": sum(m.execution_time for m in all_metrics)
                    / len(all_metrics),
                    "avg_query_count": sum(m.query_count for m in all_metrics)
                    / len(all_metrics),
                    "slow_queries": len(
                        [
                            m
                            for m in all_metrics
                            if m.execution_time > self.config.slow_query_threshold
                        ]
                    ),
                }


_performance_monitor = PerformanceMonitor(QueryOptimizationConfig())
_monitor_by_schema: dict[str, PerformanceMonitor] = {}
_monitor_lock = threading.Lock()


def get_performance_monitor(schema_name: Optional[str] = None) -> PerformanceMonitor:
    """Get a performance monitor instance."""
    if not schema_name:
        return _performance_monitor

    with _monitor_lock:
        if schema_name not in _monitor_by_schema:
            from .optimizer import _build_optimizer_config
            config = _build_optimizer_config(schema_name)
            _monitor_by_schema[schema_name] = PerformanceMonitor(config)

        return _monitor_by_schema[schema_name]
