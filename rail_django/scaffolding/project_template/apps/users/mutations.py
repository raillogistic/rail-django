import datetime
import json
import logging
import secrets
import time

import graphene
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import OperationalError, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from graphene.types.generic import GenericScalar

from .models import PasswordResetOTP, UserSettings

User = get_user_model()
logger = logging.getLogger(__name__)


class SimplePayload(graphene.ObjectType):
    ok = graphene.Boolean(required=True)
    errors = graphene.List(graphene.String)


class ChangePasswordPayload(SimplePayload):
    token = graphene.String()
    refresh_token = graphene.String()


class UpsertUserTableConfigPayload(graphene.ObjectType):
    ok = graphene.Boolean(required=True)
    errors = graphene.List(graphene.String)
    settings_id = graphene.ID()
    table_configs = GenericScalar()
    table_config = GenericScalar()


def _decode_json_object(value, field_name):
    if value is None:
        return {}

    decoded = value
    if isinstance(value, str):
        raw_value = value.strip()
        if not raw_value:
            return {}
        try:
            decoded = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field_name} must be valid JSON.") from exc

    if not isinstance(decoded, dict):
        raise ValueError(f"{field_name} must be a JSON object.")

    return decoded


def _is_sqlite_lock_error(error):
    return "database is locked" in str(error).lower()


def _upsert_table_config_with_retry(user, table_key, parsed_config):
    max_attempts = 3

    for attempt in range(max_attempts):
        try:
            with transaction.atomic():
                settings_obj, _ = (
                    UserSettings.objects.select_for_update().get_or_create(user=user)
                )

                try:
                    current_configs = _decode_json_object(
                        settings_obj.table_configs, "tableConfigs"
                    )
                except ValueError:
                    current_configs = {}

                current_configs[table_key] = parsed_config
                settings_obj.table_configs = current_configs
                settings_obj.save(update_fields=["table_configs"])

            return settings_obj, current_configs
        except OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= max_attempts - 1:
                raise
            # Exponential backoff for transient SQLite write locks.
            time.sleep(0.05 * (2**attempt))

    raise OperationalError("database is locked")


def _verify_reset_code(user, code, *, consume=False):
    max_attempts = getattr(settings, "PASSWORD_RESET_MAX_ATTEMPTS", 5)

    with transaction.atomic():
        otp = (
            PasswordResetOTP.objects.select_for_update()
            .filter(user=user, is_used=False, expires_at__gt=timezone.now())
            .order_by("-created_at")
            .first()
        )
        if not otp or otp.failed_attempts >= max_attempts:
            return False

        if not check_password(code, otp.code):
            otp.failed_attempts += 1
            if otp.failed_attempts >= max_attempts:
                otp.is_used = True
            otp.save(update_fields=["failed_attempts", "is_used"])
            return False

        if consume:
            otp.is_used = True
            otp.save(update_fields=["is_used"])
        return True


class ChangePasswordMutation(graphene.Mutation):
    class Arguments:
        old_password = graphene.String(required=True)
        new_password = graphene.String(required=True)

    Output = ChangePasswordPayload

    def mutate(self, info, old_password, new_password):
        user = info.context.user
        if not user or not user.is_authenticated:
            return ChangePasswordPayload(ok=False, errors=["Vous devez être connecté."])

        if not user.check_password(old_password):
            return ChangePasswordPayload(
                ok=False, errors=["L'ancien mot de passe est incorrect."]
            )

        try:
            validate_password(new_password, user)
        except ValidationError as e:
            return ChangePasswordPayload(ok=False, errors=e.messages)

        user.set_password(new_password)
        user.save()

        # Re-issue tokens immediately because changing the password rotates the JWT pwd stamp.
        from rail_django.extensions.auth.cookies import set_auth_cookies
        from rail_django.extensions.auth.jwt import JWTManager

        token_data = JWTManager.generate_token(user)
        set_auth_cookies(
            info.context,
            access_token=token_data.get("token"),
            refresh_token=token_data.get("refresh_token"),
        )

        return ChangePasswordPayload(
            ok=True,
            errors=[],
            token=token_data.get("token"),
            refresh_token=None,
        )


class RequestPasswordResetMutation(graphene.Mutation):
    class Arguments:
        email = graphene.String(required=True)

    Output = SimplePayload

    def mutate(self, info, email):
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            # Return success even if user not found to prevent enumeration
            return SimplePayload(ok=True, errors=[])

        code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = timezone.now() + datetime.timedelta(minutes=15)

        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            PasswordResetOTP.objects.filter(user=user, is_used=False).update(
                is_used=True
            )
            otp = PasswordResetOTP.objects.create(
                user=user,
                code=make_password(code),
                expires_at=expires_at,
            )

        # Send email
        context = {
            "code": code,
            "site_name": "Rail Logistics",
        }
        message = render_to_string(
            "registration/password_reset_email_code.txt", context
        )

        try:
            send_mail(
                "Réinitialisation de mot de passe",
                message,
                settings.DEFAULT_FROM_EMAIL,
                [email],
                fail_silently=False,
            )
        except Exception:
            otp.is_used = True
            otp.save(update_fields=["is_used"])
            logger.exception("Unable to send a password-reset email")
            return SimplePayload(ok=False, errors=["Unable to send reset email."])

        return SimplePayload(ok=True, errors=[])


class ValidateResetCodeMutation(graphene.Mutation):
    class Arguments:
        email = graphene.String(required=True)
        code = graphene.String(required=True)

    Output = SimplePayload

    def mutate(self, info, email, code):
        user = User.objects.filter(email__iexact=email).first()
        if user and _verify_reset_code(user, code):
            return SimplePayload(ok=True, errors=[])
        return SimplePayload(ok=False, errors=["Code invalide ou expiré."])


class ConfirmPasswordResetMutation(graphene.Mutation):
    class Arguments:
        email = graphene.String(required=True)
        code = graphene.String(required=True)
        new_password = graphene.String(required=True)

    Output = SimplePayload

    def mutate(self, info, email, code, new_password):
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return SimplePayload(ok=False, errors=["Code invalide ou expiré."])

        try:
            validate_password(new_password, user)
        except ValidationError as e:
            return SimplePayload(ok=False, errors=e.messages)

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            if not _verify_reset_code(user, code, consume=True):
                return SimplePayload(ok=False, errors=["Code invalide ou expiré."])
            user.set_password(new_password)
            user.save(update_fields=["password"])
            PasswordResetOTP.objects.filter(user=user).update(is_used=True)

        return SimplePayload(ok=True, errors=[])


class UpsertUserTableConfigMutation(graphene.Mutation):
    class Arguments:
        key = graphene.String(required=True)
        table_config = GenericScalar(required=True)

    Output = UpsertUserTableConfigPayload

    def mutate(self, info, key, table_config):
        user = info.context.user
        if not user or not user.is_authenticated:
            return UpsertUserTableConfigPayload(
                ok=False, errors=["Authentication required."]
            )

        table_key = (key or "").strip()
        if not table_key:
            return UpsertUserTableConfigPayload(
                ok=False, errors=["Parameter 'key' is required."]
            )

        try:
            parsed_config = _decode_json_object(table_config, "tableConfig")
        except ValueError as exc:
            return UpsertUserTableConfigPayload(ok=False, errors=[str(exc)])

        try:
            settings_obj, current_configs = _upsert_table_config_with_retry(
                user, table_key, parsed_config
            )
        except OperationalError as exc:
            if _is_sqlite_lock_error(exc):
                return UpsertUserTableConfigPayload(
                    ok=False,
                    errors=["Database is busy, please retry in a moment."],
                )
            raise

        return UpsertUserTableConfigPayload(
            ok=True,
            errors=[],
            settings_id=str(settings_obj.pk),
            table_configs=current_configs,
            table_config=parsed_config,
        )


class UsersMutations(graphene.ObjectType):
    change_password = ChangePasswordMutation.Field()
    request_password_reset = RequestPasswordResetMutation.Field()
    validate_reset_code = ValidateResetCodeMutation.Field()
    confirm_password_reset = ConfirmPasswordResetMutation.Field()
    upsert_user_table_config = UpsertUserTableConfigMutation.Field()
