"""
JWT token management for authentication.

This module provides classes and functions for generating, verifying,
and refreshing JWT tokens used in authentication flows.
"""

import logging
import threading
import time
import uuid
from datetime import timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Optional

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.crypto import constant_time_compare

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser

logger = logging.getLogger(__name__)


def _refresh_cache_alias() -> str:
    return getattr(
        settings,
        "JWT_REFRESH_TOKEN_CACHE",
        getattr(settings, "RAIL_DJANGO_SHARED_CACHE", "default"),
    )


class RefreshTokenStore:
    """
    Cache-backed store for refresh token rotation and reuse detection.

    This class manages refresh token families to support token rotation
    and detect token reuse attacks. It uses Django's cache framework
    with a fallback to in-memory storage.

    Attributes:
        enable_rotation: Whether to rotate refresh tokens on each use.
        enable_reuse_detection: Whether to detect and prevent token reuse.
        cache_alias: The Django cache alias to use.

    Example:
        store = RefreshTokenStore()
        if store.is_family_revoked(family_id):
            raise SecurityError("Token family has been revoked")
    """

    def __init__(self):
        """Initialize the refresh token store with settings from Django config."""
        self.enable_rotation = bool(
            getattr(settings, "JWT_ROTATE_REFRESH_TOKENS", True)
        )
        self.enable_reuse_detection = bool(
            getattr(settings, "JWT_REFRESH_REUSE_DETECTION", True)
        )
        self.grace_seconds = int(getattr(settings, "JWT_REFRESH_GRACE_SECONDS", 30))
        self.cache_alias = _refresh_cache_alias()
        self._cache = self._resolve_cache()
        self._fallback_store: dict[str, dict[str, Any]] = {}
        self._fallback_max_entries = int(
            getattr(settings, "JWT_FALLBACK_STORE_MAX_ENTRIES", 10000)
        )
        self._fallback_lock = threading.RLock()

    def _resolve_cache(self):
        """
        Resolve the Django cache backend.

        Returns:
            The cache backend or None if unavailable.
        """
        try:
            from django.core.cache import caches

            return caches[self.cache_alias]
        except Exception:
            return None

    def _cache_get(self, key: str) -> Any:
        """
        Get a value from cache with fallback support.

        Args:
            key: The cache key.

        Returns:
            The cached value or None if not found or expired.
        """
        if self._cache is not None:
            return self._cache.get(key)
        with self._fallback_lock:
            entry = self._fallback_store.get(key)
            if not entry:
                return None
            expires_at = entry.get("expires_at")
            if expires_at is not None and expires_at <= time.time():
                self._fallback_store.pop(key, None)
                return None
            return entry.get("value")

    def _cache_set(self, key: str, value: Any, ttl: Optional[int]) -> None:
        """
        Set a value in cache with fallback support.

        Args:
            key: The cache key.
            value: The value to cache.
            ttl: Time-to-live in seconds (or None for no expiration).
        """
        if self._cache is not None:
            self._cache.set(key, value, timeout=ttl)
            return
        expires_at = None
        if ttl and ttl > 0:
            expires_at = time.time() + ttl
        with self._fallback_lock:
            now = time.time()
            if len(self._fallback_store) >= self._fallback_max_entries:
                expired_keys = [
                    k
                    for k, entry in self._fallback_store.items()
                    if entry.get("expires_at") is not None and entry["expires_at"] <= now
                ]
                for k in expired_keys:
                    self._fallback_store.pop(k, None)
                while len(self._fallback_store) >= self._fallback_max_entries:
                    oldest_key = next(iter(self._fallback_store))
                    self._fallback_store.pop(oldest_key, None)
            self._fallback_store[key] = {"value": value, "expires_at": expires_at}

    def _cache_add(self, key: str, value: Any, ttl: Optional[int]) -> bool:
        """Set a value only when the key is free. Returns False when it was taken."""
        if self._cache is not None:
            return bool(self._cache.add(key, value, timeout=ttl))
        with self._fallback_lock:
            if self._cache_get(key) is not None:
                return False
            self._cache_set(key, value, ttl)
            return True

    def _revoked_key(self, family_id: str) -> str:
        """Generate the cache key for a revoked family."""
        return f"jwt:refresh:revoked:{family_id}"

    def is_family_revoked(self, family_id: str) -> bool:
        """
        Check if a token family has been revoked.

        Args:
            family_id: The unique identifier for the token family.

        Returns:
            True if the family has been revoked, False otherwise.
        """
        return bool(self._cache_get(self._revoked_key(family_id)))

    def revoke_family(self, family_id: str, ttl: Optional[int]) -> None:
        """
        Revoke an entire token family.

        This is typically called when token reuse is detected, to invalidate
        all tokens in the compromised family.

        Args:
            family_id: The unique identifier for the token family.
            ttl: Time-to-live for the revocation marker.
        """
        owner_id = self.get_family_owner(family_id)
        self._cache_set(self._revoked_key(family_id), True, ttl)
        if owner_id is not None:
            families_key = f"jwt:user:families:{owner_id}"
            existing = self._cache_get(families_key)
            if isinstance(existing, dict) and family_id in existing:
                updated = {k: v for k, v in existing.items() if k != family_id}
                self._cache_set(families_key, updated, ttl)

    def revoke_user(self, user_id: Any, ttl: Optional[int]) -> None:
        """Reject every token issued to the user until now."""
        self._cache_set(f"jwt:user:revoked:{user_id}", time.time(), ttl)
        self._cache_set(f"jwt:user:families:{user_id}", {}, ttl)

    def user_revoked_at(self, user_id: Any) -> Optional[float]:
        """Return when the user's sessions were last revoked, if ever."""
        return self._cache_get(f"jwt:user:revoked:{user_id}")

    def register_family(
        self,
        family_id: str,
        user_id: Any,
        ttl: Optional[int],
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Persist session family ownership and index it for active session listing."""
        if family_id and user_id is not None:
            self._cache_set(f"jwt:family:owner:{family_id}", str(user_id), ttl)
            families_key = f"jwt:user:families:{user_id}"
            existing = self._cache_get(families_key)
            entries: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
            now_ts = time.time()
            prior = entries.get(family_id) if isinstance(entries.get(family_id), dict) else {}
            meta = metadata or {}
            entries[family_id] = {
                "id": family_id,
                "created_at": prior.get("created_at") or meta.get("created_at") or now_ts,
                "last_activity": now_ts,
                "expires_at": now_ts + ttl if ttl and ttl > 0 else None,
                "ip_address": meta.get("ip_address") or prior.get("ip_address") or "",
                "user_agent": meta.get("user_agent") or prior.get("user_agent") or "",
            }
            self._cache_set(families_key, entries, ttl)

    def get_user_families(self, user_id: Any) -> list[dict[str, Any]]:
        """Return active, non-revoked session families for the given user."""
        if user_id is None:
            return []
        families_key = f"jwt:user:families:{user_id}"
        existing = self._cache_get(families_key)
        if not isinstance(existing, dict):
            return []
        now_ts = time.time()
        revoked_at = self.user_revoked_at(user_id)
        active: list[dict[str, Any]] = []
        kept: dict[str, Any] = {}
        for family_id, info in existing.items():
            if not isinstance(info, dict):
                continue
            expires_at = info.get("expires_at")
            created_at = info.get("created_at") or 0
            if expires_at is not None and expires_at <= now_ts:
                continue
            if self.is_family_revoked(family_id):
                continue
            if revoked_at is not None and created_at <= revoked_at:
                continue
            kept[family_id] = info
            active.append({"id": family_id, **info})
        if len(kept) != len(existing):
            self._cache_set(families_key, kept, None)
        active.sort(key=lambda item: float(item.get("last_activity") or 0), reverse=True)
        return active

    def get_family_owner(self, family_id: str) -> Optional[str]:
        """Return the user ID owning the session family, or None if unknown/expired."""
        if not family_id:
            return None
        val = self._cache_get(f"jwt:family:owner:{family_id}")
        return str(val) if val is not None else None

    def consume_ephemeral_jti(self, jti: str, ttl: Optional[int] = 300) -> bool:
        """Atomically consume a single-use ephemeral token identifier."""
        if not jti:
            return False
        if self.is_ephemeral_jti_revoked(jti):
            return False
        return self._cache_add(f"jwt:ephemeral:used:{jti}", True, ttl)

    def is_ephemeral_jti_consumed(self, jti: str) -> bool:
        return bool(jti and self._cache_get(f"jwt:ephemeral:used:{jti}"))

    def is_ephemeral_jti_revoked(self, jti: str) -> bool:
        return bool(jti and self._cache_get(f"jwt:ephemeral:revoked:{jti}"))

    def record_ephemeral_failure(
        self, jti: str, max_attempts: int = 5, ttl: int = 300
    ) -> bool:
        """Increment ephemeral failure counter and revoke JTI when threshold reached."""
        if not jti:
            return False
        fail_key = f"jwt:ephemeral:fails:{jti}"
        current = int(self._cache_get(fail_key) or 0) + 1
        self._cache_set(fail_key, current, ttl)
        if current >= max_attempts:
            self._cache_set(f"jwt:ephemeral:revoked:{jti}", True, ttl)
            return True
        return False

    def use(self, token_id: str, ttl: Optional[int]) -> bool:
        """
        Record the use of a refresh token. Returns False when it was stolen.

        The same token is accepted again for ``grace_seconds``: two browser tabs
        often refresh at the same moment.
        """
        key = f"jwt:refresh:used:{token_id}"
        now = time.time()
        if self._cache_add(key, now, ttl):
            return True
        first_use = self._cache_get(key)
        return first_use is None or now - first_use <= self.grace_seconds


@lru_cache(maxsize=8)
def _get_refresh_token_store(
    enable_rotation: bool, enable_reuse_detection: bool, cache_alias: str
) -> RefreshTokenStore:
    return RefreshTokenStore()


def get_refresh_token_store() -> RefreshTokenStore:
    """
    Get a RefreshTokenStore instance.

    Returns:
        A process-local singleton configured with current settings.
    """
    return _get_refresh_token_store(
        bool(getattr(settings, "JWT_ROTATE_REFRESH_TOKENS", True)),
        bool(getattr(settings, "JWT_REFRESH_REUSE_DETECTION", True)),
        _refresh_cache_alias(),
    )


class JWTManager:
    """
    Manager for JWT token operations.

    This class provides static methods for generating, verifying, and
    refreshing JWT tokens. It handles both access tokens and refresh
    tokens with configurable expiration times.

    Example:
        # Generate tokens for a user
        token_data = JWTManager.generate_token(user)
        access_token = token_data['token']
        refresh_token = token_data['refresh_token']

        # Verify a token
        payload = JWTManager.verify_token(access_token)
        if payload:
            user_id = payload['user_id']

        # Refresh an access token
        new_tokens = JWTManager.refresh_token(refresh_token)
    """

    @staticmethod
    def get_jwt_secret() -> str:
        """
        Retrieve the JWT secret key from Django settings.

        Returns:
            The JWT secret key, falling back to Django's SECRET_KEY.
        """
        return getattr(settings, "JWT_SECRET_KEY", settings.SECRET_KEY)

    @staticmethod
    def get_jwt_expiration() -> int:
        """
        Retrieve the access token expiration duration in seconds.

        Supports non-expiring tokens when configured with 0 or None.

        Returns:
            The expiration duration in seconds.
        """
        lifetime = getattr(settings, "JWT_ACCESS_TOKEN_LIFETIME", 3600)
        # Normalize types that might be timedelta
        if isinstance(lifetime, timedelta):
            lifetime_seconds = int(lifetime.total_seconds())
        else:
            lifetime_seconds = int(lifetime)
        return lifetime_seconds

    @staticmethod
    def get_refresh_expiration() -> int:
        """
        Retrieve the refresh token expiration duration in seconds.

        Returns:
            The expiration duration in seconds.
        """
        lifetime = getattr(settings, "JWT_REFRESH_TOKEN_LIFETIME", 86400 * 7)
        if isinstance(lifetime, timedelta):
            lifetime_seconds = int(lifetime.total_seconds())
        else:
            lifetime_seconds = int(lifetime)
        return lifetime_seconds

    @classmethod
    def _revocation_ttl(cls) -> Optional[int]:
        """Keep a revocation as long as the longest-lived token it must block."""
        access_lifetime = cls.get_jwt_expiration()
        if access_lifetime <= 0:
            return None
        return max(access_lifetime, cls.get_refresh_expiration())

    @staticmethod
    def _password_stamp(user: "AbstractUser") -> str:
        """Short keyed hash of the password: tokens die when the password changes."""
        get_hash = getattr(user, "get_session_auth_hash", None)
        return get_hash()[:16] if callable(get_hash) else ""

    @classmethod
    def _is_revoked(cls, payload: dict[str, Any]) -> bool:
        store = get_refresh_token_store()
        family_id = payload.get("family") or payload.get("sid")
        try:
            if family_id and store.is_family_revoked(family_id):
                return True
            revoked_at = store.user_revoked_at(payload.get("user_id"))
        except Exception as exc:
            logger.error("Session revocation could not be checked: %s", exc)
            return bool(getattr(settings, "JWT_FAIL_CLOSED_ON_CACHE_ERROR", True))
        return revoked_at is not None and float(payload.get("iat") or 0) <= revoked_at

    @classmethod
    def _load_user(cls, payload: dict[str, Any]) -> Optional["AbstractUser"]:
        """Return the token's user if still active with the same password."""
        user_id = payload.get("user_id") or payload.get("sub")
        if not user_id:
            return None
        user = get_user_model()._default_manager.filter(pk=user_id).first()
        if user is None or not getattr(user, "is_active", True):
            return None
        # Tokens issued before this claim existed have no stamp; they expire by themselves.
        stamp = payload.get("pwd")
        if stamp is not None and not constant_time_compare(
            stamp, cls._password_stamp(user)
        ):
            return None
        return user

    @classmethod
    def authenticate(
        cls, token: str
    ) -> Optional[tuple["AbstractUser", dict[str, Any]]]:
        """Return ``(user, payload)`` for a usable access token, else None."""
        payload = cls.verify_token(token, expected_type="access")
        user = cls._load_user(payload) if payload else None
        return (user, payload) if user is not None else None

    @classmethod
    def revoke_session(cls, session_id: str) -> None:
        """End one session: its access and refresh tokens stop working."""
        get_refresh_token_store().revoke_family(session_id, cls._revocation_ttl())

    @classmethod
    def revoke_all(cls, user: "AbstractUser") -> None:
        """End every session of the user, on every device."""
        get_refresh_token_store().revoke_user(user.pk, cls._revocation_ttl())

    @classmethod
    def generate_ephemeral_token(cls, user: "AbstractUser", **extra_claims) -> str:
        """
        Generate a short-lived ephemeral token for MFA verification.

        Args:
            user: The Django user instance.
            **extra_claims: Additional claims to include in the token.

        Returns:
            The ephemeral token string.
        """
        now = timezone.now()
        # Ephemeral tokens are short-lived (e.g. 5 minutes)
        expiration = now + timedelta(seconds=300)

        payload = {
            "user_id": user.id,
            "username": user.username,
            "iat": now.timestamp(),
            "exp": expiration,
            "type": "ephemeral_mfa",
            "jti": uuid.uuid4().hex,
            "pwd": cls._password_stamp(user),
        }

        if extra_claims:
            payload.update(extra_claims)

        return jwt.encode(payload, cls.get_jwt_secret(), algorithm="HS256")

    @classmethod
    def verify_ephemeral_token(cls, token: str) -> Optional[dict[str, Any]]:
        """
        Verify an ephemeral MFA token.

        Args:
            token: The token string.

        Returns:
            The decoded payload if valid, None otherwise.
        """
        payload = cls.verify_token(token, expected_type="ephemeral_mfa")
        if not payload:
            return None
        jti = payload.get("jti")
        if not jti:
            return None
        store = get_refresh_token_store()
        if store.is_ephemeral_jti_consumed(jti) or store.is_ephemeral_jti_revoked(jti):
            return None
        return payload

    @classmethod
    def consume_ephemeral_token(cls, payload: dict[str, Any]) -> bool:
        """Atomically mark an ephemeral token as consumed."""
        jti = (payload or {}).get("jti")
        if not jti:
            return False
        exp = payload.get("exp")
        ttl = 300
        if isinstance(exp, (int, float)):
            ttl = max(1, int(exp - time.time()))
        return get_refresh_token_store().consume_ephemeral_jti(jti, ttl=ttl)

    @classmethod
    def record_ephemeral_failure(cls, payload: dict[str, Any]) -> bool:
        """Record a failed MFA verification against an ephemeral token."""
        jti = (payload or {}).get("jti")
        if not jti:
            return False
        max_attempts = int(getattr(settings, "MFA_EPHEMERAL_MAX_ATTEMPTS", 5))
        return get_refresh_token_store().record_ephemeral_failure(
            jti, max_attempts=max_attempts, ttl=300
        )

    @classmethod
    def generate_token(
        cls,
        user: "AbstractUser",
        *,
        refresh_family: Optional[str] = None,
        include_refresh: bool = True,
    ) -> dict[str, Any]:
        """
        Generate a JWT token for the user.

        Args:
            user: The Django user instance.
            refresh_family: Session identifier to keep when refreshing.
            include_refresh: When False, return access token only.

        Returns:
            A dictionary containing:
            - token: The access token string
            - refresh_token: The refresh token string (or None)
            - expires_at: The expiration datetime (or None for non-expiring)
            - permissions: List of user permissions
        """
        # Import here to avoid circular imports
        from .utils import _get_effective_permissions, _get_user_roles

        now = timezone.now()
        access_lifetime = cls.get_jwt_expiration()
        refresh_lifetime = cls.get_refresh_expiration()

        # If access_lifetime is 0 or negative, treat as non-expiring (no 'exp')
        expiration = (
            None if access_lifetime <= 0 else now + timedelta(seconds=access_lifetime)
        )
        refresh_expiration = (
            now + timedelta(seconds=refresh_lifetime) if include_refresh else None
        )
        permission_snapshot = _get_effective_permissions(user)
        role_snapshot = _get_user_roles(user)

        # Sub-second precision: a login right after "revoke all" must stay valid.
        issued_at = now.timestamp()
        password_stamp = cls._password_stamp(user)
        session_id = refresh_family or (uuid.uuid4().hex if include_refresh else None)
        payload = {
            "user_id": user.id,
            "username": user.username,
            "iat": issued_at,
            "type": "access",
            "roles": role_snapshot,
            "pwd": password_stamp,
        }
        if session_id:
            payload["sid"] = session_id
            get_refresh_token_store().register_family(
                session_id, user.id, refresh_lifetime
            )
        if getattr(settings, "JWT_INCLUDE_PERMISSIONS", True):
            payload["permissions"] = permission_snapshot
        # Only include 'exp' if token should expire
        if expiration is not None:
            payload["exp"] = expiration

        token = jwt.encode(payload, cls.get_jwt_secret(), algorithm="HS256")

        refresh_token = None
        if include_refresh:
            refresh_payload = {
                "user_id": user.id,
                "exp": refresh_expiration,
                "iat": issued_at,
                "type": "refresh",
                "family": session_id,
                "jti": uuid.uuid4().hex,
                "pwd": password_stamp,
            }
            refresh_token = jwt.encode(
                refresh_payload, cls.get_jwt_secret(), algorithm="HS256"
            )

        return {
            "token": token,
            "refresh_token": refresh_token,
            "expires_at": expiration,
            "roles": role_snapshot,
            "permissions": permission_snapshot,
        }

    @classmethod
    def verify_token(
        cls, token: str, expected_type: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """
        Verify and decode a JWT token.

        Args:
            token: The JWT token to verify.
            expected_type: If provided, verify the token type matches.

        Returns:
            The decoded payload dictionary, or None if the token is invalid.
        """
        try:
            payload = jwt.decode(token, cls.get_jwt_secret(), algorithms=["HS256"])
            if expected_type and payload.get("type") != expected_type:
                logger.warning(
                    "Token JWT refused: expected type '%s', got '%s'",
                    expected_type,
                    payload.get("type"),
                )
                return None
            if cls._is_revoked(payload):
                logger.warning("Token JWT refused: session revoked")
                return None
            return payload
        except jwt.ExpiredSignatureError:
            logger.warning("Token JWT expire")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(f"Token JWT invalide: {e}")
            return None

    @classmethod
    def revoke_token(cls, token: str) -> bool:
        """
        Revoke a refresh token (and its family).

        Args:
            token: The refresh token string.

        Returns:
            True if revocation was successful (or token was already invalid), False on error.
        """
        try:
            payload = cls.verify_token(token, expected_type="refresh")
            if not payload:
                # Token already invalid/expired
                return True

            family_id = payload.get("family")
            if not family_id:
                return False

            cls.revoke_session(family_id)
            return True
        except Exception as e:
            logger.error(f"Error revoking token: {e}")
            return False

    @classmethod
    def refresh_token(cls, refresh_token: str) -> Optional[dict[str, Any]]:
        """
        Refresh an access token from a refresh token.

        This method validates the refresh token, checks for reuse attacks,
        and generates a new access token (and optionally a new refresh token
        if rotation is enabled).

        Args:
            refresh_token: The refresh token string.

        Returns:
            A dictionary containing new token data, or None if invalid.
        """
        payload = cls.verify_token(refresh_token, expected_type="refresh")
        if not payload or payload.get("type") != "refresh":
            return None

        store = get_refresh_token_store()
        rotation_enabled = bool(store.enable_rotation)
        reuse_detection = bool(store.enable_reuse_detection and store.enable_rotation)
        family_id = payload.get("family")
        token_id = payload.get("jti")

        user = cls._load_user(payload)
        if user is None:
            logger.warning(
                "Refresh token refused: user %s missing, inactive or password changed",
                payload.get("user_id"),
            )
            return None

        if reuse_detection:
            if not family_id or not token_id:
                logger.warning("Refresh token missing family/jti")
                return None
            if not store.use(token_id, cls.get_refresh_expiration()):
                cls.revoke_session(family_id)
                logger.warning("Refresh token reuse detected")
                return None

        if rotation_enabled:
            return cls.generate_token(user, refresh_family=family_id)

        token_data = cls.generate_token(
            user, refresh_family=family_id, include_refresh=False
        )
        token_data["refresh_token"] = refresh_token
        return token_data
