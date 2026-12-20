"""
RoleManager - Central class for role-based access control.

This module provides the RoleManager class that orchestrates all RBAC
functionality including role management, permission evaluation, and caching.
"""

import logging
import uuid
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

from django.apps import apps as django_apps
from django.core.cache import cache, caches
from django.db import models
from django.db.utils import OperationalError, ProgrammingError

from ...utils.cache import shared_cache
from rail_django.config_proxy import get_setting

from .evaluation import PermissionEvaluationMixin
from .types import PermissionContext, RoleDefinition, RoleType

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser, Group

logger = logging.getLogger(__name__)

_USER_ROLES_CACHE_ATTR = "_rail_rbac_user_roles_cache"
# Same name as ``field_permissions.manager.VISIBILITY_CACHE_ATTR`` (import cycle).
_FIELD_VISIBILITY_CACHE_ATTR = "_rail_field_visibility_cache"
_USER_EFFECTIVE_PERMISSIONS_CACHE_ATTR = "_rail_rbac_effective_permissions_cache"


def _get_group_model():
    """Lazy import to avoid AppRegistryNotReady during Django setup."""
    from django.contrib.auth.models import Group

    return Group


def _get_permission_model():
    """Lazy import to avoid AppRegistryNotReady during Django setup."""
    from django.contrib.auth.models import Permission

    return Permission


class RoleManager(PermissionEvaluationMixin):
    """
    Central manager for role-based access control.

    Provides role registration/retrieval, permission evaluation with caching,
    policy engine integration, and role assignment via Django groups.
    """

    def __init__(self):
        """Initialize the role manager with default configuration and system roles."""
        self._roles_cache: dict[str, RoleDefinition] = {}
        self._permissions_cache: dict = {}
        self._role_hierarchy: dict[str, list[str]] = {}
        self._model_roles_registry: set[str] = set()
        # role name -> permission keys last synced to its Django group in this process
        self._synced_group_permissions: dict[str, set[tuple[str, str]]] = {}
        self._owner_resolvers: dict[str, Callable[[PermissionContext], bool]] = {}
        self._assignment_resolvers: dict[str, Callable[[PermissionContext], bool]] = {}
        self._context_resolver_version = 1

        self._setting_overrides: dict[str, Any] = {}
        self._permission_cache_prefix = "rail:rbac:perm"
        self._permission_cache_version_prefix = "rail:rbac:ver"

        # Predefined system roles
        self.system_roles: dict[str, RoleDefinition] = {
            "superadmin": RoleDefinition(
                name="superadmin",
                description="Super administrateur avec tous les droits",
                role_type=RoleType.SYSTEM,
                permissions=["*"],
                is_system_role=True,
                max_users=5,
            ),
            "admin": RoleDefinition(
                name="admin",
                description="Administrateur systeme",
                role_type=RoleType.SYSTEM,
                permissions=[
                    "user.create", "user.read", "user.update", "user.delete",
                    "role.create", "role.read", "role.update", "role.delete",
                    "system.configure", "audit.read",
                ],
                is_system_role=True,
                max_users=10,
            ),
            "manager": RoleDefinition(
                name="manager",
                description="Gestionnaire metier",
                role_type=RoleType.BUSINESS,
                permissions=[
                    "user.read", "user.update",
                    "project.create", "project.read", "project.update", "project.delete",
                    "report.read", "report.create",
                ],
            ),
            "employee": RoleDefinition(
                name="employee",
                description="Employe standard",
                role_type=RoleType.BUSINESS,
                permissions=[
                    "user.read_own", "user.update_own",
                    "project.read", "project.update_assigned",
                    "task.create", "task.read", "task.update_own",
                ],
            ),
            "viewer": RoleDefinition(
                name="viewer",
                description="Utilisateur en lecture seule",
                role_type=RoleType.FUNCTIONAL,
                permissions=["user.read_own", "project.read_assigned", "task.read_assigned"],
            ),
        }

    # --- Role Registration ---

    def _ensure_group_for_role(self, role_name: str, force: bool = False) -> None:
        """Ensure a Django Group exists for a role name and has its Django perms."""
        if not role_name:
            return
        if not django_apps.ready:
            return
        # Roles are re-registered once per model meta; skip the DB when nothing changed.
        if (
            not force
            and role_name in self._synced_group_permissions
            and self._synced_group_permissions[role_name]
            == self._get_role_django_permission_keys(role_name)
        ):
            return
        try:
            group_model = _get_group_model()
            group_model.objects.get_or_create(name=role_name)
            self._sync_group_permissions_for_role(role_name)
        except (OperationalError, ProgrammingError):
            # Auth tables may not be migrated yet during early startup.
            logger.debug("Skipping group sync for role '%s' (DB not ready)", role_name)
        except Exception as exc:
            logger.warning(
                "Failed to ensure Django group for role '%s': %s", role_name, exc
            )

    def _get_role_django_permission_keys(self, role_name: str) -> set[tuple[str, str]]:
        """Return Django permission keys derived from a role and its parents."""
        role_def = self.get_role_definition(role_name)
        if not role_def:
            return set()

        permissions = set(role_def.permissions or [])
        permissions.update(self._get_inherited_permissions(role_name))

        django_permissions: set[tuple[str, str]] = set()
        for permission in permissions:
            token = str(permission or "").strip()
            if not token or token == "*" or "." not in token or "*" in token:
                continue
            app_label, codename = token.split(".", 1)
            app_label = app_label.strip()
            codename = codename.strip()
            if not app_label or not codename:
                continue
            django_permissions.add((app_label, codename))
        return django_permissions

    def _sync_group_permissions_for_role(self, role_name: str) -> None:
        """Grant a role's Django permissions to its group."""
        role_def = self.get_role_definition(role_name)
        if not role_def or not django_apps.ready:
            return

        group_model = _get_group_model()
        permission_model = _get_permission_model()
        group, _ = group_model.objects.get_or_create(name=role_name)

        permission_keys = self._get_role_django_permission_keys(role_name)
        found: dict[tuple[str, str], int] = {}
        if permission_keys:
            # One query instead of one per permission; the cross product is filtered below.
            for perm_id, app_label, codename in permission_model.objects.filter(
                content_type__app_label__in={app for app, _ in permission_keys},
                codename__in={code for _, code in permission_keys},
            ).values_list("id", "content_type__app_label", "codename"):
                found.setdefault((app_label, codename), perm_id)

        permission_ids = [found[key] for key in sorted(permission_keys) if key in found]
        missing_permissions = [
            f"{app_label}.{codename}"
            for app_label, codename in sorted(permission_keys)
            if (app_label, codename) not in found
        ]

        if missing_permissions:
            logger.debug(
                "Permissions not found while syncing role '%s': %s",
                role_name,
                ", ".join(missing_permissions),
            )

        # Only add: permissions granted by an administrator must survive a deploy.
        group.permissions.add(*permission_ids)
        self._synced_group_permissions[role_name] = permission_keys

    def sync_roles_to_groups(self) -> None:
        """Synchronize all known RBAC role names to Django groups."""
        role_names = set(self.system_roles.keys()) | set(self._roles_cache.keys())
        for role_name in role_names:
            # post_migrate/flush may have wiped groups, so always hit the DB here.
            self._ensure_group_for_role(role_name, force=True)

    def register_role(self, role_definition: RoleDefinition) -> None:
        """Register a new role definition. Skips if role already exists."""
        if role_definition.name in self._roles_cache:
            logger.debug("Le role '%s' est deja enregistre", role_definition.name)
            self._ensure_group_for_role(role_definition.name)
            return
        if role_definition.name in self.system_roles:
            logger.debug("Le role '%s' est deja enregistre", role_definition.name)
            self._ensure_group_for_role(role_definition.name)
            return
        self._roles_cache[role_definition.name] = role_definition
        if role_definition.parent_roles:
            self._role_hierarchy[role_definition.name] = role_definition.parent_roles
        logger.info(f"Role '{role_definition.name}' enregistre")
        self._ensure_group_for_role(role_definition.name)

    def register_default_model_roles(self, model_class: type[models.Model]) -> None:
        """Create default CRUD roles (viewer, editor, manager) for a Django model."""
        if not model_class or model_class._meta.abstract or model_class._meta.auto_created:
            return
        model_label = model_class._meta.label_lower
        if model_label in self._model_roles_registry:
            return

        app_label = model_class._meta.app_label
        model_name = model_class._meta.model_name
        base_role_name = model_label.replace(".", "_")

        permissions = {
            "view": f"{app_label}.view_{model_name}",
            "add": f"{app_label}.add_{model_name}",
            "change": f"{app_label}.change_{model_name}",
            "delete": f"{app_label}.delete_{model_name}",
        }

        default_roles = [
            RoleDefinition(
                name=f"{base_role_name}_viewer",
                description=f"Lecture du modele {model_label}",
                role_type=RoleType.BUSINESS,
                permissions=[permissions["view"]],
            ),
            RoleDefinition(
                name=f"{base_role_name}_editor",
                description=f"Gestion de base du modele {model_label}",
                role_type=RoleType.BUSINESS,
                permissions=[permissions["view"], permissions["add"], permissions["change"]],
            ),
            RoleDefinition(
                name=f"{base_role_name}_manager",
                description=f"Administration complete du modele {model_label}",
                role_type=RoleType.BUSINESS,
                permissions=[permissions["view"], permissions["add"], permissions["change"], permissions["delete"]],
            ),
        ]
        for role_def in default_roles:
            self.register_role(role_def)
        self._model_roles_registry.add(model_label)

    def get_role_definition(self, role_name: str) -> Optional[RoleDefinition]:
        """Get the definition of a role by name."""
        if role_name in self.system_roles:
            return self.system_roles[role_name]
        return self._roles_cache.get(role_name)

    # --- User Role Management ---

    def get_user_roles(self, user: "AbstractUser") -> list[str]:
        """Get role names assigned to a user from Django groups and system flags."""
        if not user or not getattr(user, "is_authenticated", False):
            return []
        if getattr(user, "pk", None) is None:
            return []
        cached_roles = getattr(user, _USER_ROLES_CACHE_ATTR, None)
        if cached_roles is not None:
            return list(cached_roles)
        roles = list(user.groups.values_list("name", flat=True))
        if user.is_superuser:
            roles.append("superadmin")
        elif user.is_staff:
            roles.append("admin")
        setattr(user, _USER_ROLES_CACHE_ATTR, tuple(roles))
        return roles

    def get_effective_permissions(
        self, user: "AbstractUser", context: PermissionContext = None
    ) -> set[str]:
        """Get all effective permissions for a user (roles + inherited + Django perms)."""
        if not user or not getattr(user, "is_authenticated", False):
            return set()
        if getattr(user, "pk", None) is None:
            return set()
        cached_permissions = getattr(user, _USER_EFFECTIVE_PERMISSIONS_CACHE_ATTR, None)
        if cached_permissions is not None:
            return set(cached_permissions)

        permissions = set()
        user_roles = self.get_user_roles(user)

        for role_name in user_roles:
            role_def = self.get_role_definition(role_name)
            if role_def:
                permissions.update(role_def.permissions)
                parent_permissions = self._get_inherited_permissions(role_name)
                permissions.update(parent_permissions)

        django_permissions = user.get_all_permissions()
        permissions.update(django_permissions)
        setattr(user, _USER_EFFECTIVE_PERMISSIONS_CACHE_ATTR, frozenset(permissions))
        return permissions

    def _get_inherited_permissions(
        self, role_name: str, visited: Optional[set[str]] = None
    ) -> set[str]:
        """Get permissions inherited from parent roles."""
        permissions = set()
        if visited is None:
            visited = set()
        if role_name in visited:
            logger.warning("Cycle detected in role hierarchy: %s", role_name)
            return permissions
        visited.add(role_name)

        if role_name in self._role_hierarchy:
            for parent_role in self._role_hierarchy[role_name]:
                parent_def = self.get_role_definition(parent_role)
                if parent_def:
                    permissions.update(parent_def.permissions)
                    permissions.update(self._get_inherited_permissions(parent_role, visited))
        
        visited.remove(role_name)
        return permissions

    def _permission_in_effective_permissions(
        self, permission: str, effective_permissions: set[str]
    ) -> bool:
        """Check if a permission matches the effective permissions (supports wildcards)."""
        if permission in effective_permissions:
            return True
        if "*" in effective_permissions:
            return True
        for perm in effective_permissions:
            if perm.endswith("*"):
                prefix = perm[:-1]
                if permission.startswith(prefix):
                    return True
        return False

    def assign_role_to_user(self, user: "AbstractUser", role_name: str) -> None:
        """Assign a role to a user via Django groups."""
        role_def = self.get_role_definition(role_name)
        if not role_def:
            raise ValueError(f"Role '{role_name}' non trouve")

        group_model = _get_group_model()
        group, created = group_model.objects.get_or_create(name=role_name)
        self._sync_group_permissions_for_role(role_name)

        if role_def.max_users:
            current_count = group.user_set.count()
            if current_count >= role_def.max_users and not group.user_set.filter(id=user.id).exists():
                raise ValueError(f"Limite d'utilisateurs atteinte pour le role '{role_name}'")

        user.groups.add(group)
        self.invalidate_user_cache(user)
        logger.info(f"Role '{role_name}' assigne a l'utilisateur {user.username}")

    def remove_role_from_user(self, user: "AbstractUser", role_name: str) -> None:
        """Remove a role from a user."""
        group_model = _get_group_model()
        try:
            group = group_model.objects.get(name=role_name)
            user.groups.remove(group)
            self.invalidate_user_cache(user)
            logger.info(f"Role '{role_name}' retire de l'utilisateur {user.username}")
        except group_model.DoesNotExist:
            logger.warning(f"Groupe '{role_name}' non trouve")

    # --- Permission Caching ---

    def _get_cache_version(self, user_id: Optional[int]) -> str:
        """Get the current cache version for a user."""
        if not user_id:
            return ""
        cache_key = f"{self._permission_cache_version_prefix}:{user_id}"
        version = cache.get(cache_key)
        if version is None:
            version = shared_cache().get(cache_key)
            if version is None:
                return self._new_cache_version(cache_key)
            self._remember_version(cache_key, version)
        return version

    @staticmethod
    def _remember_version(cache_key: str, version: str) -> None:
        """
        Keep a version shared by every worker in the local cache for one second, so
        a request with many permission checks reads the shared cache once.
        """
        if shared_cache() is not caches["default"]:
            cache.set(cache_key, version, timeout=1)

    @classmethod
    def _new_cache_version(cls, cache_key: str) -> str:
        """
        Store a version never used before. A counter restarting at 1 after the key
        expired or was evicted would bring revoked decisions back.
        """
        version = uuid.uuid4().hex
        shared_cache().set(cache_key, version, timeout=None)
        cls._remember_version(cache_key, version)
        return version

    def bump_user_cache_version(self, user_id: Optional[int]) -> None:
        """Change the cache version for a user, invalidating cached permissions."""
        if user_id:
            self._new_cache_version(f"{self._permission_cache_version_prefix}:{user_id}")

    def invalidate_user_cache(self, user: "AbstractUser") -> None:
        """Invalidate all cached permissions for a user."""
        user_id = getattr(user, "id", None)
        for attr_name in (
            _USER_ROLES_CACHE_ATTR,
            _FIELD_VISIBILITY_CACHE_ATTR,
            _USER_EFFECTIVE_PERMISSIONS_CACHE_ATTR,
            "_perm_cache",
            "_user_perm_cache",
            "_group_perm_cache",
        ):
            if hasattr(user, attr_name):
                delattr(user, attr_name)
        self.bump_user_cache_version(user_id)

    def _dynamic_setting(self, override_key: str, setting_path: str, default: Any) -> Any:
        if override_key in self._setting_overrides:
            return self._setting_overrides[override_key]
        return get_setting(setting_path, default)

    @property
    def _permission_cache_enabled(self) -> bool:
        return bool(
            self._dynamic_setting(
                "permission_cache_enabled", "security_settings.enable_permission_cache", True
            )
        )

    @_permission_cache_enabled.setter
    def _permission_cache_enabled(self, value: bool) -> None:
        self._setting_overrides["permission_cache_enabled"] = bool(value)

    @property
    def _permission_cache_ttl(self) -> int:
        return int(
            self._dynamic_setting(
                "permission_cache_ttl",
                "security_settings.permission_cache_ttl_seconds",
                300,
            )
        )

    @_permission_cache_ttl.setter
    def _permission_cache_ttl(self, value: int) -> None:
        self._setting_overrides["permission_cache_ttl"] = int(value)

    @property
    def _policy_engine_enabled(self) -> bool:
        return bool(
            self._dynamic_setting(
                "policy_engine_enabled", "security_settings.enable_policy_engine", True
            )
        )

    @_policy_engine_enabled.setter
    def _policy_engine_enabled(self, value: bool) -> None:
        self._setting_overrides["policy_engine_enabled"] = bool(value)

    @property
    def _permission_audit_enabled(self) -> bool:
        return bool(
            self._dynamic_setting(
                "permission_audit_enabled", "security_settings.enable_permission_audit", False
            )
        )

    @_permission_audit_enabled.setter
    def _permission_audit_enabled(self, value: bool) -> None:
        self._setting_overrides["permission_audit_enabled"] = bool(value)

    @property
    def _permission_audit_log_all(self) -> bool:
        return bool(
            self._dynamic_setting(
                "permission_audit_log_all", "security_settings.permission_audit_log_all", False
            )
        )

    @_permission_audit_log_all.setter
    def _permission_audit_log_all(self, value: bool) -> None:
        self._setting_overrides["permission_audit_log_all"] = bool(value)

    @property
    def _permission_audit_log_denies(self) -> bool:
        return bool(
            self._dynamic_setting(
                "permission_audit_log_denies",
                "security_settings.permission_audit_log_denies",
                True,
            )
        )

    @_permission_audit_log_denies.setter
    def _permission_audit_log_denies(self, value: bool) -> None:
        self._setting_overrides["permission_audit_log_denies"] = bool(value)

    def invalidate_cache(self, user: "AbstractUser") -> None:
        """Backward-compatible alias used by project helpers."""
        self.invalidate_user_cache(user)

    def _build_permission_cache_key(
        self, user_id: Optional[int], permission: str, context: Optional[PermissionContext]
    ) -> Optional[str]:
        """Build a cache key for a permission check."""
        if not self._permission_cache_enabled or not user_id:
            return None
        from ..policies import policy_manager
        from rail_django.config_proxy import get_setting

        schema_name = None
        if context is not None and isinstance(context.additional_context, dict):
            request = context.additional_context.get(
                "request"
            ) or context.additional_context.get("context")
            schema_name = getattr(request, "schema_name", None)
            if schema_name:
                schema_name = str(schema_name)

        hybrid_enabled = bool(
            get_setting(
                "security_settings.enable_abac",
                False,
                schema_name=schema_name,
            )
        )
        if hybrid_enabled:
            # ABAC decisions can depend on request and runtime attributes, so the
            # RBAC permission cache is not safe for hybrid evaluations. Checked
            # first so no cache backend round trip is spent on an unused key.
            return None
        if self._policy_engine_enabled and policy_manager.list_policies():
            return None
        version = self._get_cache_version(user_id)
        policy_version = policy_manager.get_version()
        resolver_version = self._context_resolver_version
        hybrid_strategy = str(
            get_setting(
                "security_settings.hybrid_strategy",
                "rbac_then_abac",
                schema_name=schema_name,
            )
        )
        abac_default_effect = str(
            get_setting(
                "security_settings.abac_default_effect",
                "deny",
                schema_name=schema_name,
            )
        )
        abac_version = 0
        if hybrid_enabled:
            try:
                from ..abac import abac_engine

                abac_version = int(abac_engine.get_version())
            except Exception:
                abac_version = 0

        model_label = ""
        object_id = ""
        operation = ""
        org_id = ""
        dept_id = ""
        proj_id = ""
        tenant_id = ""
        if context is not None:
            model_class = context.model_class
            if model_class is None and context.object_instance is not None:
                model_class = context.object_instance.__class__
            if model_class is not None:
                model_label = self._normalize_model_key(model_class)
            object_id = str(context.object_id or getattr(context.object_instance, "pk", "") or "")
            operation = str(context.operation or "")
            org_id = str(getattr(context, "organization_id", "") or "")
            dept_id = str(getattr(context, "department_id", "") or "")
            proj_id = str(getattr(context, "project_id", "") or "")
            req = None
            if isinstance(context.additional_context, dict):
                req = context.additional_context.get(
                    "request"
                ) or context.additional_context.get("context")
            tenant_val = None
            if isinstance(context.additional_context, dict):
                tenant_val = context.additional_context.get("tenant_id")
            if tenant_val is None and req is not None:
                tenant_val = getattr(req, "tenant_id", None)
            tenant_id = str(tenant_val or "")
            is_contextual = permission.endswith("_own") or permission.endswith("_assigned")
            if is_contextual and not object_id:
                return None

        return (
            f"{self._permission_cache_prefix}:{user_id}:{version}:{policy_version}:"
            f"{permission}:{model_label}:{object_id}:{operation}:{resolver_version}:"
            f"{org_id}:{dept_id}:{proj_id}:{tenant_id}:"
            f"{int(hybrid_enabled)}:{hybrid_strategy}:{abac_default_effect}:{abac_version}"
        )

    def _get_cached_permission(self, cache_key: Optional[str]) -> Optional[bool]:
        """Retrieve a cached permission decision."""
        if not cache_key:
            return None
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and "allowed" in cached:
            return bool(cached["allowed"])
        return None

    def _set_cached_permission(self, cache_key: Optional[str], allowed: bool) -> None:
        """Store a permission decision in the cache."""
        if not cache_key or not self._permission_cache_ttl:
            return
        cache.set(cache_key, {"allowed": bool(allowed)}, timeout=self._permission_cache_ttl)


# Global singleton instance
role_manager = RoleManager()

# Register system roles
for _role_name, _role_def in role_manager.system_roles.items():
    role_manager.register_role(_role_def)

__all__ = ["RoleManager", "role_manager"]
