"""
MFA Manager implementation.
"""

import logging
import secrets
import time
import warnings
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone as django_timezone

from ...utils.cache import shared_cache
from .models import MFADevice, MFABackupCode, TrustedDevice

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser

logger = logging.getLogger(__name__)


class MFAManager:
    """
    Gestionnaire pour les opérations MFA.
    """

    def __init__(self):
        """Initialise le gestionnaire MFA."""
        self._setting_overrides: dict[str, Any] = {}

    def _get_mfa_setting(self, key: str, default: Any) -> Any:
        if key in self._setting_overrides:
            return self._setting_overrides[key]
        return getattr(settings, key, default)

    @property
    def totp_validity_window(self) -> int:
        return int(self._get_mfa_setting("MFA_TOTP_VALIDITY_WINDOW", 1))

    @totp_validity_window.setter
    def totp_validity_window(self, value: int) -> None:
        self._setting_overrides["MFA_TOTP_VALIDITY_WINDOW"] = int(value)

    @property
    def backup_codes_count(self) -> int:
        return int(self._get_mfa_setting("MFA_BACKUP_CODES_COUNT", 10))

    @backup_codes_count.setter
    def backup_codes_count(self, value: int) -> None:
        self._setting_overrides["MFA_BACKUP_CODES_COUNT"] = int(value)

    @property
    def trusted_device_duration(self) -> int:
        return int(self._get_mfa_setting("MFA_TRUSTED_DEVICE_DURATION", 30))

    @trusted_device_duration.setter
    def trusted_device_duration(self, value: int) -> None:
        self._setting_overrides["MFA_TRUSTED_DEVICE_DURATION"] = int(value)

    @property
    def sms_token_length(self) -> int:
        return int(self._get_mfa_setting("MFA_SMS_TOKEN_LENGTH", 6))

    @sms_token_length.setter
    def sms_token_length(self, value: int) -> None:
        self._setting_overrides["MFA_SMS_TOKEN_LENGTH"] = int(value)

    @property
    def sms_token_validity(self) -> int:
        return int(self._get_mfa_setting("MFA_SMS_TOKEN_VALIDITY", 300))

    @sms_token_validity.setter
    def sms_token_validity(self, value: int) -> None:
        self._setting_overrides["MFA_SMS_TOKEN_VALIDITY"] = int(value)

    @property
    def sms_max_attempts(self) -> int:
        return int(self._get_mfa_setting("MFA_SMS_MAX_ATTEMPTS", 5))

    @sms_max_attempts.setter
    def sms_max_attempts(self, value: int) -> None:
        self._setting_overrides["MFA_SMS_MAX_ATTEMPTS"] = int(value)

    @property
    def max_attempts(self) -> int:
        return int(self._get_mfa_setting("MFA_MAX_ATTEMPTS", 5))

    @property
    def lockout_seconds(self) -> int:
        return int(self._get_mfa_setting("MFA_LOCKOUT_SECONDS", 300))

    @staticmethod
    def _attempt_cache_key(user_id: int, device_id: Optional[int]) -> str:
        return f"mfa:attempts:{user_id}:{device_id or 'all'}"

    def _is_locked_out(self, user_id: int, device_id: Optional[int]) -> bool:
        try:
            state = shared_cache().get(self._attempt_cache_key(user_id, device_id))
            if isinstance(state, dict):
                return int(state.get("count", 0)) >= self.max_attempts
        except Exception:
            return False
        return False

    def _record_failure(self, user_id: int, device_id: Optional[int]) -> None:
        try:
            cache_obj = shared_cache()
            key = self._attempt_cache_key(user_id, device_id)
            now = time.time()
            state = cache_obj.get(key)
            if isinstance(state, dict) and state.get("expires_at", 0) > now:
                count = int(state.get("count", 0)) + 1
                expires_at = float(state["expires_at"])
                ttl = max(1, int(expires_at - now))
            else:
                count = 1
                ttl = max(1, self.lockout_seconds)
                expires_at = now + ttl
            cache_obj.set(key, {"count": count, "expires_at": expires_at}, timeout=ttl)
        except Exception:
            pass

    def _clear_failures(self, user_id: int, device_id: Optional[int]) -> None:
        try:
            shared_cache().delete(self._attempt_cache_key(user_id, device_id))
        except Exception:
            pass

    def setup_totp_device(
        self, user: "AbstractUser", device_name: str
    ) -> tuple[MFADevice, str]:
        """
        Configure un appareil TOTP pour l'utilisateur.

        Args:
            user: Utilisateur
            device_name: Nom de l'appareil

        Returns:
            Tuple (appareil MFA, QR code en base64)
        """
        import pyotp

        # Générer une clé secrète
        secret_key = pyotp.random_base32()

        # Créer l'appareil MFA
        device = MFADevice.objects.create(
            user=user,
            device_name=device_name,
            device_type="totp",
            secret_key=secret_key,
            is_active=False,  # Sera activé après vérification
        )

        # Générer le QR code
        qr_code = device.generate_qr_code()

        return device, qr_code

    def verify_and_activate_totp_device(self, device: MFADevice, token: str) -> bool:
        """
        Vérifie et active un appareil TOTP.

        Args:
            device: Appareil MFA à activer
            token: Token de vérification

        Returns:
            True si l'activation a réussi
        """
        # The same code finishes the login right after: do not mark it as used here.
        if device.verify_token(
            token, valid_window=self.totp_validity_window, enforce_replay=False
        ):
            device.is_active = True
            device.last_used = django_timezone.now()
            device.save()

            # Générer les codes de récupération si aucun n'existe
            if not device.backup_codes.exists():
                self.generate_backup_codes(device)

            return True

        return False

    def setup_sms_device(
        self, user: "AbstractUser", phone_number: str, device_name: str
    ) -> MFADevice:
        """
        Configure un appareil SMS pour l'utilisateur.

        Args:
            user: Utilisateur
            phone_number: Numéro de téléphone
            device_name: Nom de l'appareil

        Returns:
            Appareil MFA créé
        """
        device = MFADevice.objects.create(
            user=user,
            device_name=device_name,
            device_type="sms",
            phone_number=phone_number,
            secret_key="",  # Pas de clé secrète pour SMS
            is_active=True,
        )

        return device

    def send_sms_token(self, device: MFADevice) -> bool:
        """
        Envoie un token SMS à l'utilisateur.

        Args:
            device: Appareil SMS

        Returns:
            True si l'envoi a réussi
        """
        if device.device_type != "sms" or not device.phone_number:
            return False

        # Générer un token aléatoire
        token = "".join(
            [str(secrets.randbelow(10)) for _ in range(self.sms_token_length)]
        )

        if not self._send_sms(device.phone_number, token):
            return False

        ttl = max(1, self.sms_token_validity)
        shared_cache().set(
            self._sms_cache_key(device.user_id, device.id),
            {"token": token, "attempts": 0, "expires_at": time.time() + ttl},
            timeout=ttl,
        )
        return True

    def verify_mfa_token(
        self, user: "AbstractUser", token: str, device_id: Optional[int] = None
    ) -> bool:
        """
        Vérifie un token MFA pour l'utilisateur.

        Args:
            user: Utilisateur
            token: Token à vérifier
            device_id: ID de l'appareil spécifique (optionnel)

        Returns:
            True si le token est valide
        """
        if not token or self._is_locked_out(user.id, device_id):
            return False

        if (
            len(token) == 8
            and token.isdigit()
            and self._consume_backup_code(user, token, device_id)
        ):
            self._clear_failures(user.id, device_id)
            return True

        devices = user.mfa_devices.filter(is_active=True)
        if device_id:
            devices = devices.filter(id=device_id)

        for device in devices:
            if device.device_type == "sms":
                key = self._sms_cache_key(user.id, device.id)
                stored = shared_cache().get(key)
                if not stored:
                    continue
                if secrets.compare_digest(stored["token"], token):
                    shared_cache().delete(key)
                    self._clear_failures(user.id, device_id)
                    device.last_used = django_timezone.now()
                    device.save(update_fields=["last_used"])
                    return True
                stored["attempts"] = int(stored.get("attempts", 0)) + 1
                expires_at = stored.get("expires_at")
                remaining_ttl = (
                    int(expires_at - time.time())
                    if isinstance(expires_at, (int, float))
                    else self.sms_token_validity
                )
                if stored["attempts"] >= self.sms_max_attempts or remaining_ttl <= 0:
                    shared_cache().delete(key)
                else:
                    shared_cache().set(key, stored, timeout=max(1, remaining_ttl))
                continue

            if device.device_type == "totp" and device.verify_token(
                token, valid_window=self.totp_validity_window, enforce_replay=True
            ):
                self._clear_failures(user.id, device_id)
                device.last_used = django_timezone.now()
                device.save(update_fields=["last_used"])
                return True

        self._record_failure(user.id, device_id)
        return False

    def is_mfa_required(self, user: "AbstractUser") -> bool:
        """
        Détermine si MFA est requis pour l'utilisateur.

        Args:
            user: Utilisateur

        Returns:
            True si MFA est requis
        """
        # Vérifier si l'utilisateur a des appareils MFA actifs
        has_active_devices = user.mfa_devices.filter(is_active=True).exists()

        # Vérifier la politique MFA globale
        mfa_required_for_all = getattr(settings, "MFA_REQUIRED_FOR_ALL_USERS", False)
        mfa_required_for_staff = getattr(settings, "MFA_REQUIRED_FOR_STAFF", False)

        if mfa_required_for_all:
            return True

        if mfa_required_for_staff and (user.is_staff or user.is_superuser):
            return True

        return has_active_devices

    def is_device_trusted(self, user: "AbstractUser", device_fingerprint: str) -> bool:
        """
        Vérifie si un appareil est de confiance.
        Deprecated: TrustedDevice flow is not integrated into GraphQL login.
        """
        warnings.warn(
            "MFAManager.is_device_trusted is deprecated and not enforced by login flows.",
            DeprecationWarning,
            stacklevel=2,
        )
        try:
            trusted_device = TrustedDevice.objects.get(
                user=user, device_fingerprint=device_fingerprint, is_active=True
            )

            if trusted_device.is_expired():
                trusted_device.is_active = False
                trusted_device.save()
                return False

            return True
        except TrustedDevice.DoesNotExist:
            return False

    def add_trusted_device(
        self,
        user: "AbstractUser",
        device_fingerprint: str,
        device_name: str,
        ip_address: str,
        user_agent: str,
    ) -> TrustedDevice:
        """
        Ajoute un appareil de confiance.
        Deprecated: TrustedDevice flow is not integrated into GraphQL login.
        """
        warnings.warn(
            "MFAManager.add_trusted_device is deprecated and not enforced by login flows.",
            DeprecationWarning,
            stacklevel=2,
        )
        expires_at = django_timezone.now() + timedelta(
            days=self.trusted_device_duration
        )

        trusted_device = TrustedDevice.objects.create(
            user=user,
            device_fingerprint=device_fingerprint,
            device_name=device_name,
            ip_address=ip_address,
            user_agent=user_agent,
            expires_at=expires_at,
        )

        return trusted_device

    def generate_device_fingerprint(self, ip_address: str, user_agent: str) -> str:
        """
        Génère une empreinte d'appareil.
        Deprecated: TrustedDevice flow is not integrated into GraphQL login.
        """
        warnings.warn(
            "MFAManager.generate_device_fingerprint is deprecated and not enforced by login flows.",
            DeprecationWarning,
            stacklevel=2,
        )
        import hashlib

        fingerprint_data = f"{ip_address}:{user_agent}"
        return hashlib.sha256(fingerprint_data.encode()).hexdigest()

    def get_backup_codes(self, user: "AbstractUser") -> list[str]:
        """
        Récupère les codes de récupération non utilisés de l'utilisateur.

        Args:
            user: Utilisateur

        Returns:
            Liste des codes de récupération
        """
        # Backup codes are deliberately shown only when generated.
        return []

    def regenerate_backup_codes(self, user: "AbstractUser") -> list[str]:
        """
        Régénère les codes de récupération pour l'utilisateur.

        Args:
            user: Utilisateur

        Returns:
            Nouveaux codes de récupération
        """
        # Supprimer les anciens codes
        backup_device = user.mfa_devices.filter(device_type="backup").first()

        if backup_device:
            backup_device.backup_codes.all().delete()
        else:
            backup_device = MFADevice.objects.create(
                user=user,
                device_name="Codes de récupération",
                device_type="backup",
                secret_key="",
                is_active=True,
            )

        # Générer de nouveaux codes
        return self.generate_backup_codes(backup_device)

    def generate_backup_codes(self, device: MFADevice) -> list[str]:
        """
        Génère des codes de récupération pour un appareil.

        Args:
            device: Appareil MFA

        Returns:
            Liste des codes générés
        """
        codes = []

        for _ in range(self.backup_codes_count):
            # Générer un code de 8 caractères
            code = "".join([str(secrets.randbelow(10)) for _ in range(8)])
            codes.append(code)

            MFABackupCode.objects.create(device=device, code=make_password(code))

        return codes

    @staticmethod
    def _sms_cache_key(user_id: int, device_id: int) -> str:
        return f"mfa:sms:{user_id}:{device_id}"

    def _consume_backup_code(
        self, user: "AbstractUser", token: str, device_id: Optional[int]
    ) -> bool:
        with transaction.atomic():
            codes = MFABackupCode.objects.select_for_update().filter(
                device__user=user,
                device__is_active=True,
                is_used=False,
            )
            if device_id:
                codes = codes.filter(device_id=device_id)

            for backup_code in codes:
                if check_password(token, backup_code.code):
                    backup_code.is_used = True
                    backup_code.save(update_fields=["is_used"])
                    MFADevice.objects.filter(pk=backup_code.device_id).update(
                        last_used=django_timezone.now()
                    )
                    return True
        return False

    def _send_sms(self, phone_number: str, token: str) -> bool:
        """
        Envoie un SMS avec le token.

        Args:
            phone_number: Numéro de téléphone
            token: Token à envoyer

        Returns:
            True si l'envoi a réussi
        """
        # Cette méthode doit être implémentée selon le fournisseur SMS choisi
        # (Twilio, AWS SNS, etc.)

        try:
            # Exemple avec Twilio (nécessite configuration)
            sms_provider = getattr(settings, "MFA_SMS_PROVIDER", None)

            if sms_provider == "twilio":
                return self._send_sms_twilio(phone_number, token)
            elif sms_provider == "aws_sns":
                return self._send_sms_aws(phone_number, token)
            elif getattr(settings, "DEBUG", False) and getattr(
                settings, "MFA_SMS_LOG_TOKENS", False
            ):
                logger.debug("Development SMS token for %s: %s", phone_number, token)
                return True
            else:
                logger.error("No MFA SMS provider is configured")
                return False

        except Exception as e:
            logger.error(f"Erreur lors de l'envoi SMS: {e}")
            return False

    def _send_sms_twilio(self, phone_number: str, token: str) -> bool:
        """
        Envoie un SMS via Twilio.

        Args:
            phone_number: Numéro de téléphone
            token: Token à envoyer

        Returns:
            True si l'envoi a réussi
        """
        try:
            from twilio.rest import Client

            account_sid = getattr(settings, "TWILIO_ACCOUNT_SID", "")
            auth_token = getattr(settings, "TWILIO_AUTH_TOKEN", "")
            from_number = getattr(settings, "TWILIO_FROM_NUMBER", "")

            client = Client(account_sid, auth_token)

            message = client.messages.create(
                body=f"Votre code de vérification: {token}",
                from_=from_number,
                to=phone_number,
            )

            return message.sid is not None

        except Exception as e:
            logger.error(f"Erreur Twilio: {e}")
            return False

    def _send_sms_aws(self, phone_number: str, token: str) -> bool:
        """
        Envoie un SMS via AWS SNS.

        Args:
            phone_number: Numéro de téléphone
            token: Token à envoyer

        Returns:
            True si l'envoi a réussi
        """
        try:
            import boto3

            sns = boto3.client("sns")

            response = sns.publish(
                PhoneNumber=phone_number, Message=f"Votre code de vérification: {token}"
            )

            return response["ResponseMetadata"]["HTTPStatusCode"] == 200

        except Exception as e:
            logger.error(f"Erreur AWS SNS: {e}")
            return False


# Instance globale du gestionnaire MFA
mfa_manager = MFAManager()
