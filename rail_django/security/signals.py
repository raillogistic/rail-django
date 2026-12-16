"""
Signal hooks for security-related cache invalidation.
"""

import logging

from django.contrib.auth import get_user_model
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete

from .rbac import role_manager

logger = logging.getLogger(__name__)

_signals_connected = False


def connect_permission_cache_signals() -> None:
    global _signals_connected
    if _signals_connected:
        return

    try:
        user_model = get_user_model()
    except Exception as exc:
        logger.warning("Failed to load user model for permission cache signals: %s", exc)
        return

    try:
        m2m_changed.connect(
            _user_groups_changed, sender=user_model.groups.through
        )
    except Exception as exc:
        logger.warning("Failed to connect group membership signals: %s", exc)

    try:
        m2m_changed.connect(
            _user_permissions_changed, sender=user_model.user_permissions.through
        )
    except Exception as exc:
        logger.warning("Failed to connect user permission signals: %s", exc)

    try:
        from django.contrib.auth.models import Group

        m2m_changed.connect(
            _group_permissions_changed, sender=Group.permissions.through
        )
    except Exception as exc:
        logger.debug("Group permission signals unavailable: %s", exc)
    else:
        # Deleting a group removes its memberships without any m2m signal.
        pre_delete.connect(_group_deleting, sender=Group)
        post_delete.connect(_group_deleted, sender=Group)

    post_save.connect(_user_saved, sender=user_model)

    _signals_connected = True


_REMOVED_USERS_ATTR = "_rail_removed_user_ids"


def _bump(user_ids) -> None:
    for user_id in user_ids:
        role_manager.bump_user_cache_version(user_id)


def _invalidate_membership(instance, action, reverse, pk_set) -> None:
    """
    Invalidate the users touched by a membership change made from either side.

    ``user.groups.remove(group)`` sends the user as ``instance``;
    ``group.user_set.remove(user)`` sends the group, and the users in ``pk_set``.
    """
    if not reverse:
        if action in {"post_add", "post_remove", "post_clear"}:
            role_manager.invalidate_user_cache(instance)
    elif action in {"post_add", "post_remove"}:
        _bump(pk_set or ())
    elif action == "pre_clear":
        setattr(instance, _REMOVED_USERS_ATTR, _member_ids(instance))
    elif action == "post_clear":
        _bump(instance.__dict__.pop(_REMOVED_USERS_ATTR, ()))


def _member_ids(instance) -> list:
    return list(instance.user_set.values_list("pk", flat=True))


def _user_groups_changed(
    sender, instance, action, reverse=False, pk_set=None, **kwargs
) -> None:
    _invalidate_membership(instance, action, reverse, pk_set)


def _user_permissions_changed(
    sender, instance, action, reverse=False, pk_set=None, **kwargs
) -> None:
    _invalidate_membership(instance, action, reverse, pk_set)


def _group_permissions_changed(
    sender, instance, action, reverse=False, pk_set=None, **kwargs
) -> None:
    if action not in {"post_add", "post_remove", "post_clear", "pre_clear"}:
        return
    if not reverse:
        if action != "pre_clear":
            _bump(_member_ids(instance))
        return
    # ``permission.group_set``: the groups are on the other side.
    if action == "pre_clear":
        pk_set = set(instance.group_set.values_list("pk", flat=True))
        instance.__dict__[_REMOVED_USERS_ATTR] = _members_of_groups(pk_set)
    elif action == "post_clear":
        _bump(instance.__dict__.pop(_REMOVED_USERS_ATTR, ()))
    else:
        _bump(_members_of_groups(pk_set or ()))


def _members_of_groups(group_ids) -> list:
    return list(
        get_user_model()
        .objects.filter(groups__in=group_ids)
        .values_list("pk", flat=True)
        .distinct()
    )


def _user_saved(sender, instance, **kwargs) -> None:
    # is_superuser, is_staff and is_active change the decisions too.
    role_manager.bump_user_cache_version(instance.pk)


def _group_deleting(sender, instance, **kwargs) -> None:
    instance.__dict__[_REMOVED_USERS_ATTR] = _member_ids(instance)


def _group_deleted(sender, instance, **kwargs) -> None:
    _bump(instance.__dict__.pop(_REMOVED_USERS_ATTR, ()))
