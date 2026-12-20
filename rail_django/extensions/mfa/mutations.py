"""
MFA GraphQL mutations.
"""

import logging
import secrets

import graphene
from django.conf import settings
from django.contrib.auth import get_user_model
from .manager import mfa_manager
from .models import MFADevice
from ..auth.jwt import JWTManager

logger = logging.getLogger(__name__)


def _resolve_setup_user(info, ephemeral_token):
    """
    Return the user who may enrol an authenticator, else None.

    The login's ephemeral token proves the password only, so it may enrol a first
    device but never add one next to an existing device: that would skip MFA.
    """
    user = info.context.user
    if user.is_authenticated or not ephemeral_token:
        return user if user.is_authenticated else None
    payload = JWTManager.verify_ephemeral_token(ephemeral_token)
    if not payload:
        return None
    user = get_user_model()._default_manager.filter(
        pk=payload["user_id"], is_active=True
    ).first()
    if user is None or user.mfa_devices.filter(is_active=True).exists():
        return None
    return user


class SetupMFAMutation(graphene.Mutation):
    """
    Mutation pour initialiser la configuration MFA.
    """
    class Arguments:
        method = graphene.String(required=True)
        ephemeral_token = graphene.String(required=False)

    secret = graphene.String()
    qr_code_url = graphene.String()
    backup_codes = graphene.List(graphene.String)
    ok = graphene.Boolean()
    errors = graphene.List(graphene.String)

    def mutate(self, info, method, ephemeral_token=None):
        user = _resolve_setup_user(info, ephemeral_token)
        if user is None:
            return SetupMFAMutation(ok=False, errors=["Authentification requise"])

        if method != "totp":
            return SetupMFAMutation(ok=False, errors=["Methode non supportee"])

        try:
            # Clean up pending devices
            MFADevice.objects.filter(user=user, is_active=False, device_type="totp").delete()

            device_name = "Default Device"
            device, qr_code_base64 = mfa_manager.setup_totp_device(user, device_name)

            # Generate backup codes immediately so they are available
            codes = mfa_manager.generate_backup_codes(device)

            qr_code_url = f"data:image/png;base64,{qr_code_base64}"

            return SetupMFAMutation(
                ok=True,
                secret=device.get_plain_secret(),
                qr_code_url=qr_code_url,
                backup_codes=codes,
                errors=[]
            )
        except Exception:
            logger.exception("MFA setup failed for user %s", getattr(user, "pk", None))
            return SetupMFAMutation(
                ok=False, errors=["Erreur interne lors de l'initialisation MFA"]
            )


class VerifyMFASetupMutation(graphene.Mutation):
    """
    Mutation pour valider la configuration MFA.
    """
    class Arguments:
        code = graphene.String(required=True)
        secret = graphene.String(required=True)
        ephemeral_token = graphene.String(required=False)

    ok = graphene.Boolean()
    errors = graphene.List(graphene.String)

    def mutate(self, info, code, secret, ephemeral_token=None):
        user = _resolve_setup_user(info, ephemeral_token)
        if user is None:
            return VerifyMFASetupMutation(ok=False, errors=["Authentification requise"])

        try:
            pending_devices = MFADevice.objects.filter(
                user=user, is_active=False, device_type="totp"
            )
            device = None
            for candidate in pending_devices:
                plain = candidate.get_plain_secret()
                if plain and secrets.compare_digest(plain, secret):
                    device = candidate
                    break
            if device is None:
                return VerifyMFASetupMutation(
                    ok=False, errors=["Session de configuration invalide"]
                )

            if mfa_manager.verify_and_activate_totp_device(device, code):
                return VerifyMFASetupMutation(ok=True, errors=[])
            return VerifyMFASetupMutation(ok=False, errors=["Code invalide"])

        except Exception:
            logger.exception(
                "MFA setup verification failed for user %s", getattr(user, "pk", None)
            )
            return VerifyMFASetupMutation(
                ok=False, errors=["Erreur interne lors de la validation MFA"]
            )


class DisableMFAMutation(graphene.Mutation):
    """
    Mutation pour desactiver le MFA.
    """
    class Arguments:
        password = graphene.String(required=True)

    ok = graphene.Boolean()
    errors = graphene.List(graphene.String)

    def mutate(self, info, password):
        user = info.context.user
        if not user.is_authenticated:
            return DisableMFAMutation(ok=False, errors=["Authentification requise"])

        if not user.check_password(password):
            return DisableMFAMutation(ok=False, errors=["Mot de passe incorrect"])

        mfa_required_for_all = getattr(settings, "MFA_REQUIRED_FOR_ALL_USERS", False)
        mfa_required_for_staff = getattr(settings, "MFA_REQUIRED_FOR_STAFF", False)
        if mfa_required_for_all or (
            mfa_required_for_staff and (user.is_staff or user.is_superuser)
        ):
            return DisableMFAMutation(
                ok=False,
                errors=["La politique de securite exige l'activation du MFA"],
            )

        try:
            user.mfa_devices.all().delete()
            return DisableMFAMutation(ok=True, errors=[])
        except Exception:
            logger.exception(
                "Failed to disable MFA for user %s", getattr(user, "pk", None)
            )
            return DisableMFAMutation(
                ok=False, errors=["Erreur interne lors de la desactivation MFA"]
            )


class MFAMutations(graphene.ObjectType):
    """Mutations MFA."""

    setup_mfa = SetupMFAMutation.Field()
    verify_mfa_setup = VerifyMFASetupMutation.Field()
    disable_mfa = DisableMFAMutation.Field()


# Aliases for compatibility with imports
SetupTOTPMutation = SetupMFAMutation
VerifyTOTPMutation = VerifyMFASetupMutation

