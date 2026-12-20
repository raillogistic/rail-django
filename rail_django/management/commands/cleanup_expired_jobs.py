"""
Management command to prune expired TaskExecution rows and MediaExportJob archives.
"""

from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Delete expired background TaskExecution rows and expired MediaExportJob exports."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show how many expired records would be pruned without deleting.",
        )
        parser.add_argument(
            "--tasks-only",
            action="store_true",
            help="Only clean up expired TaskExecution rows.",
        )
        parser.add_argument(
            "--media-only",
            action="store_true",
            help="Only clean up expired MediaExportJob rows and archives.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = bool(options.get("dry_run"))
        tasks_only = bool(options.get("tasks_only"))
        media_only = bool(options.get("media_only"))

        run_tasks = tasks_only or not media_only
        run_media = media_only or not tasks_only
        now = timezone.now()

        if run_tasks:
            from rail_django.extensions.tasks.models import TaskExecution

            expired_tasks = TaskExecution.objects.filter(
                expires_at__isnull=False,
                expires_at__lte=now,
            )
            task_count = expired_tasks.count()
            if dry_run:
                self.stdout.write(
                    f"[DRY RUN] Would delete {task_count} expired TaskExecution row(s)."
                )
            else:
                deleted, _ = expired_tasks.delete()
                self.stdout.write(
                    self.style.SUCCESS(f"Deleted {deleted} expired TaskExecution row(s).")
                )

        if run_media:
            from rail_django.http.views.control_center import (
                _cleanup_expired_media_exports,
                _is_within_directory,
                _resolve_media_export_dir,
            )
            from rail_django.models import MediaExportJob

            expired_media = MediaExportJob.objects.filter(
                expires_at__isnull=False,
                expires_at__lte=now,
            )
            media_count = expired_media.count()
            if dry_run:
                export_dir = _resolve_media_export_dir()
                file_count = sum(
                    1
                    for job in expired_media.iterator(chunk_size=200)
                    if job.archive_path
                    and Path(job.archive_path).is_file()
                    and _is_within_directory(export_dir, Path(job.archive_path))
                )
                self.stdout.write(
                    f"[DRY RUN] Would delete {media_count} expired MediaExportJob row(s) "
                    f"and {file_count} archive file(s)."
                )
            else:
                _cleanup_expired_media_exports()
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Cleaned up {media_count} expired MediaExportJob row(s)."
                    )
                )
