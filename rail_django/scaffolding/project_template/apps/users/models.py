from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import UniqueConstraint
from typing import Optional
from django.utils import timezone
import datetime

from rail_django.core.meta import GraphQLMeta as GraphQLMetaBase

from .access_control import (
    USER_ROLES,
    can_update_own_settings,
    profile_operations,
    user_operations,
    settings_operations,
)

# Local import of Magazin from stock app


class User(AbstractUser):
    """
    Custom user model extending Django's AbstractUser.
    """

    def __str__(self) -> str:
        return self.username

    @property
    def desc(self) -> str:
        return self.username

    class GraphQLMeta(GraphQLMetaBase):
        access = GraphQLMetaBase.AccessControl(
            roles=USER_ROLES,
            operations=user_operations(),
        )


class UserProfile(models.Model):
    """
    User profile model with OneToOne relationship to User.

    Stores optional user details like bio, birth date, and phone number.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    bio = models.TextField(blank=True, help_text="User biography")
    birth_date = models.DateField(null=True, blank=True, help_text="User birth date")
    phone_number = models.CharField(
        max_length=20, blank=True, help_text="User phone number"
    )

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"

    class GraphQLMeta(GraphQLMetaBase):
        access = GraphQLMetaBase.AccessControl(
            roles=USER_ROLES,
            operations=profile_operations(),
        )

    def __str__(self) -> str:
        return f"Profile for {self.user.username}"


from rail_django.generators.pipeline.base import OperationFilteredStep


class _BindCurrentUserSettingsStep(OperationFilteredStep):
    """Bind UserSettings.user strictly from the authenticated request user on create."""

    order = 49
    name = "bind_current_user"
    allowed_operations = ("create",)

    def execute(self, ctx):
        user = getattr(ctx, "user", None)
        if user and getattr(user, "is_authenticated", False):
            user_id = getattr(user, "id", None) or getattr(user, "pk", None)
            if user_id is not None:
                data = dict(ctx.input_data or {})
                data.pop("user", None)
                data["user_id"] = user_id
                ctx.input_data = data
        return ctx


class UserSettings(models.Model):
    """
    User settings model with OneToOne relationship to User.

    Stores user preferences for the frontend UI.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="settings")
    theme = models.CharField(max_length=50, default="default", help_text="UI Theme")
    mode = models.CharField(
        max_length=20, default="light", help_text="UI Mode (light/dark)"
    )
    layout = models.CharField(max_length=20, default="vertical", help_text="UI Layout")
    sidebar_collapse_mode = models.CharField(
        max_length=20, default="offcanvas", help_text="Sidebar collapse mode"
    )
    font_size = models.CharField(max_length=10, default="md", help_text="Font size")
    font_family = models.CharField(
        max_length=50, default="inter", help_text="Font family"
    )
    table_configs = models.JSONField(
        default=dict,
        blank=True,
        help_text="Table configurations keyed by table identifier (app-model-path)",
    )

    class Meta:
        verbose_name = "User Settings"
        verbose_name_plural = "User Settings"

    class GraphQLMeta(GraphQLMetaBase):
        fields = GraphQLMetaBase.Fields(read_only=["user"])
        access = GraphQLMetaBase.AccessControl(
            roles=USER_ROLES,
            operations=settings_operations(),
            fields=[
                GraphQLMetaBase.FieldGuard(
                    field="theme",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="mode",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="layout",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="sidebar_collapse_mode",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="font_size",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="font_family",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
                GraphQLMetaBase.FieldGuard(
                    field="table_configs",
                    access="write",
                    visibility="visible",
                    condition=can_update_own_settings,
                ),
            ],
        )
        pipeline = GraphQLMetaBase.Pipeline(
            skip_steps=["model_permission", "abac_permission"],
            create_steps=[_BindCurrentUserSettingsStep],
        )

    def __str__(self) -> str:
        return f"Settings for {self.user.username}"


class PasswordResetOTP(models.Model):
    """
    Model to store one-time passwords for password reset.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reset_codes")
    code = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    failed_attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["user", "is_used", "expires_at"])]

    def is_valid(self):
        return not self.is_used and self.expires_at > timezone.now()

    def __str__(self):
        return f"Reset code for {self.user.username}"
