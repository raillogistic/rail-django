"""A legitimate signed refresh credential must not be treated as SQL text."""

from datetime import datetime, timedelta, timezone
import jwt
import pytest
from django.test import override_settings
from rail_django.security.validation.sanitizer import InputSanitizer
from rail_django.security.validation.types import InputValidationSettings

TEST_KEY = "refresh-validator-test-key-only-0000000000"


def signed_token(*, expired=False, token_type="refresh"):
    """Produce deterministic synthetic signatures containing the SQL comment marker."""
    for nonce in range(2000):
        token = jwt.encode({"type": token_type, "exp": datetime.now(timezone.utc)+timedelta(hours=-1 if expired else 1), "nonce": nonce}, TEST_KEY, algorithm="HS256")
        if "--" in token.rsplit(".", 1)[-1]:
            return token
    raise AssertionError("No synthetic comment-marker signature found")


@pytest.mark.parametrize("field", ["refresh_token", "refreshToken", "input.refreshToken"])
@override_settings(JWT_SECRET_KEY=TEST_KEY)
def test_valid_refresh_signature_is_preserved(field):
    """Verify the full signature/type/expiry before exempting only the credential."""
    token = signed_token()
    result = InputSanitizer(InputValidationSettings()).sanitize_string(token, field=field)
    assert result.is_valid
    assert result.sanitized_value == token


def test_ordinary_text_is_accepted_and_injection_payloads_are_not():
    sanitizer = InputSanitizer(InputValidationSettings())
    for value in ["Union Transport", "Mise a jour -- urgent", "Please update", "zone = 4"]:
        assert sanitizer.sanitize_string(value, field="name").is_valid, value
    for value in ["' OR 1=1 --", "x UNION SELECT password", '<img src=x onerror=alert(1)>']:
        assert not sanitizer.sanitize_string(value, field="name").is_valid, value
