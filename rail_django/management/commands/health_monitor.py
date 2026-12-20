"""
Management command for health monitoring.

This module is a backward-compatibility facade. The implementation lives
under ``rail_django.management.commands._health_monitor`` so the directory
name does not shadow this Django command module.
"""

from ._health_monitor.command import Command
from ._health_monitor.monitor import HealthMonitor

__all__ = ["Command", "HealthMonitor"]