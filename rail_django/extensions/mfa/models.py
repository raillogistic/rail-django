"""
MFA database models.
"""

import base64
import hashlib
import secrets
from io import BytesIO
from typing import TYPE_CHECKING, Any, Optional

import pyotp
import qrcode
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

_MFA_SECRET_PREFIX = "enc:"


def _get_mfa_fernet() -> Fernet:
    raw_key = getattr(settings, "RAIL_DJANGO_MFA_ENCRYPTION_KEY", None)
    if raw_key:
        key_bytes = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
        return Fernet(key_bytes)
    secret = str(getattr(settings, "SECRET_KEY", "") or "").encode("utf-8")
    digest = hashlib.sha256(b"rail_django.mfa.secret:" + secret).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_mfa_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    if plaintext.startswith(_MFA_SECRET_PREFIX):
        return plaintext
    token = _get_mfa_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{_MFA_SECRET_PREFIX}{token}"


def decrypt_mfa_secret(stored: str) -> str:
    if not stored:
        return ""
    if not stored.startswith(_MFA_SECRET_PREFIX):
        return stored
    payload = stored[len(_MFA_SECRET_PREFIX) :].encode("ascii")
    try:
        return _get_mfa_fernet().decrypt(payload).decode("utf-8")
    except InvalidToken:
        return ""

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser


class MFADevice(models.Model):
    """
    Appareil d'authentification multi-facteurs.
    """

    DEVICE_TYPES = (
        ("totp", "TOTP (Google Authenticator)"),
        ("sms", "SMS"),
        ("backup", "Codes de récupération"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mfa_devices",
        verbose_name="Utilisateur",
    )
    device_name = models.CharField(max_length=100, verbose_name="Nom de l'appareil")
    device_type = models.CharField(
        max_length=20, choices=DEVICE_TYPES, verbose_name="Type d'appareil"
    )
    secret_key = models.CharField(
        max_length=255, blank=True, verbose_name="Clé secrète"
    )
    last_totp_step = models.BigIntegerField(
        null=True, blank=True, verbose_name="Dernier pas TOTP"
    )
    phone_number = models.CharField(
        max_length=30, blank=True, verbose_name="Numéro de téléphone"
    )
    is_active = models.BooleanField(default=False, verbose_name="Est actif")
    is_primary = models.BooleanField(default=False, verbose_name="Appareil principal")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Créé le")
    last_used = models.DateTimeField(
        null=True, blank=True, verbose_name="Dernière utilisation"
    )

    class Meta:
        app_label = "rail_django"
        db_table = "rail_django_mfadevice"
        verbose_name = "Appareil MFA"
        verbose_name_plural = "Appareils MFA"

    def __str__(self) -> str:
        return f"{self.device_name} ({self.get_device_type_display()})"

    def get_plain_secret(self) -> str:
        """Return the decrypted TOTP secret key (with plaintext fallback)."""
        return decrypt_mfa_secret(self.secret_key or "")

    def set_plain_secret(self, secret: str) -> None:
        """Encrypt and assign the secret key."""
        self.secret_key = encrypt_mfa_secret(secret) if secret else ""

    def save(self, *args, **kwargs):
        if self.secret_key and not str(self.secret_key).startswith(_MFA_SECRET_PREFIX):
            self.secret_key = encrypt_mfa_secret(str(self.secret_key))
        super().save(*args, **kwargs)

    def verify_token(
        self, token: str, *, valid_window: int = 0, enforce_replay: bool = True
    ) -> bool:
        """Vérifie un token TOTP avec protection contre le rejeu sur la même fenêtre."""
        plain_secret = self.get_plain_secret()
        if self.device_type != "totp" or not plain_secret or not token:
            return False

        try:
            totp = pyotp.TOTP(plain_secret)
            token_str = str(token).strip()
            now_ts = timezone.now().timestamp()
            current_step = int(now_ts // totp.interval)
            matched_step: Optional[int] = None
            for offset in range(-int(valid_window), int(valid_window) + 1):
                candidate_step = current_step + offset
                if candidate_step < 0:
                    continue
                expected = totp.at(candidate_step * totp.interval)
                if secrets.compare_digest(expected, token_str):
                    matched_step = candidate_step
                    break
            if matched_step is None:
                return False

            if enforce_replay:
                if self.last_totp_step is not None and matched_step <= self.last_totp_step:
                    return False
                if self.pk is not None:
                    claimed = (
                        MFADevice.objects.filter(pk=self.pk)
                        .filter(
                            Q(last_totp_step__isnull=True)
                            | Q(last_totp_step__lt=matched_step)
                        )
                        .update(last_totp_step=matched_step, last_used=timezone.now())
                    )
                    if claimed != 1:
                        return False
                self.last_totp_step = matched_step
            return True
        except (TypeError, ValueError):
            return False

    def generate_qr_code(self) -> str:
        """Génère un QR code pour l'appareil TOTP en base64."""
        plain_secret = self.get_plain_secret()
        if self.device_type != "totp" or not plain_secret:
            return ""

        issuer_name = getattr(settings, "MFA_ISSUER_NAME", "Rail Django")
        totp = pyotp.TOTP(plain_secret)
        provisioning_uri = totp.provisioning_uri(
            name=self.user.email, issuer_name=issuer_name
        )

        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(provisioning_uri)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")
        buffered = BytesIO()
        img.save(buffered, format="PNG")
        return base64.b64encode(buffered.getvalue()).decode()


class MFABackupCode(models.Model):
    """
    Code de récupération pour MFA.
    """

    device = models.ForeignKey(
        MFADevice,
        on_delete=models.CASCADE,
        related_name="backup_codes",
        verbose_name="Appareil MFA",
    )
    code = models.CharField(max_length=128, verbose_name="Code de récupération")
    is_used = models.BooleanField(default=False, verbose_name="Est utilisé")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Créé le")

    class Meta:
        app_label = "rail_django"
        db_table = "rail_django_mfabackupcode"
        verbose_name = "Code de récupération"
        verbose_name_plural = "Codes de récupération"

    def __str__(self) -> str:
        return f"Code pour {self.device.user.email}"


class TrustedDevice(models.Model):
    """
    Appareil de confiance pour l'utilisateur.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="trusted_devices",
        verbose_name="Utilisateur",
    )
    device_fingerprint = models.CharField(
        max_length=255, db_index=True, verbose_name="Empreinte de l'appareil"
    )
    device_name = models.CharField(max_length=100, verbose_name="Nom de l'appareil")
    ip_address = models.GenericIPAddressField(verbose_name="Adresse IP")
    user_agent = models.TextField(verbose_name="User agent")
    expires_at = models.DateTimeField(verbose_name="Expire le")
    is_active = models.BooleanField(default=True, verbose_name="Est actif")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Créé le")

    class Meta:
        app_label = "rail_django"
        db_table = "rail_django_trusteddevice"
        verbose_name = "Appareil de confiance"
        verbose_name_plural = "Appareils de confiance"

    def __str__(self) -> str:
        return f"{self.device_name} ({self.user.email})"

    def is_expired(self) -> bool:
        """Vérifie si l'appareil de confiance est expiré."""
        return timezone.now() > self.expires_at
