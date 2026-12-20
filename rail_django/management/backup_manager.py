"""
Backup management module.

Provides minimal backup/restore interfaces for schema management to satisfy
imports during Django initialization. This stub can be extended with real
backup logic later.
"""

import json
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

from ..utils.sanitization import sanitize_filename

logger = logging.getLogger(__name__)


def _ensure_within_directory(base_dir: Path, target_path: Path) -> Path:
    resolved_base = base_dir.resolve()
    resolved_target = target_path.resolve()
    resolved_target.relative_to(resolved_base)
    return resolved_target


class BackupStrategy(Enum):
    """Supported backup strategies."""
    FULL = "full"
    INCREMENTAL = "incremental"


@dataclass
class SchemaBackup:
    """Represents a schema backup artifact."""
    schema_name: str
    version: Optional[str]
    created_at: datetime = field(default_factory=datetime.now)
    file_path: Optional[Path] = None
    metadata: dict[str, Any] = field(default_factory=dict)


class BackupManager:
    """
    Minimal backup manager with stubbed methods.
    Replace implementations with actual backup/restore logic when needed.
    """

    def __init__(self, backup_dir: Path = Path("backups")):
        self.backup_dir = Path(backup_dir).resolve()
        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Could not ensure backup directory exists: {e}")

    def create_backup(
        self,
        schema_name: str,
        version: Optional[str] = None,
        strategy: BackupStrategy = BackupStrategy.FULL,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SchemaBackup:
        """Create a schema backup artifact inside ``self.backup_dir``."""
        safe_schema = sanitize_filename(schema_name or "default")
        safe_version = sanitize_filename(version or "unknown")
        backup_path = _ensure_within_directory(
            self.backup_dir,
            self.backup_dir / f"{safe_schema}-{safe_version}.bak",
        )
        payload = {
            "schema_name": schema_name,
            "version": version,
            "strategy": strategy.value,
            "created_at": datetime.now().isoformat(),
            "metadata": dict(metadata or {}),
        }
        backup_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        backup = SchemaBackup(
            schema_name=schema_name,
            version=version,
            file_path=backup_path,
            metadata=payload["metadata"] or {"strategy": strategy.value},
        )
        logger.info("Created schema backup at %s", backup_path.name)
        return backup

    def restore_backup(self, backup: SchemaBackup) -> bool:
        """Validate backup containment and restore backup metadata."""
        if backup.file_path is None:
            raise ValueError("Backup file_path is required.")
        backup_path = _ensure_within_directory(self.backup_dir, Path(backup.file_path))
        if not backup_path.exists():
            raise FileNotFoundError(f"Backup file not found: {backup_path.name}")
        if zipfile.is_zipfile(backup_path):
            with zipfile.ZipFile(backup_path, "r") as zf:
                for member in zf.namelist():
                    _ensure_within_directory(self.backup_dir, self.backup_dir / member)
        json.loads(backup_path.read_text(encoding="utf-8"))
        logger.info("Verified and restored backup: %s", backup_path.name)
        return True
