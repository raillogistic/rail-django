"""
Unit & DB-backed security regression tests for WP-1.5:
MFA encryption/replay/lockout, ephemeral JTIs, JWT lifetimes/revocation,
atomic & fail-closed rate limiting, Redis ZSET uniqueness, and GraphQL DoS/sanitizer/correlation.
"""

import time
import warnings
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.test.client import RequestFactory
from django.utils import timezone
from graphql import build_schema, parse, validate, get_introspection_query
from graphql.language.ast import DocumentNode

from rail_django.core.middleware.performance import (
    QueryComplexityMiddleware,
    RateLimitingMiddleware,
)
from rail_django.core.rate_limiting import RateLimiter, _consume
from rail_django.extensions.auth.jwt import JWTManager, RefreshTokenStore, get_refresh_token_store
from rail_django.extensions.auth.mutations import RevokeSessionMutation, VerifyMFALoginMutation
from rail_django.extensions.mfa.manager import MFAManager
from rail_django.extensions.mfa.models import MFADevice, decrypt_mfa_secret, encrypt_mfa_secret
from rail_django.extensions.mfa.mutations import (
    DisableMFAMutation,
    SetupMFAMutation,
    VerifyMFASetupMutation,
)
from rail_django.security.anomaly.backends.redis import RedisAnomalyBackend
from rail_django.security.context import SecurityContext
from rail_django.security.decorators import audit
from rail_django.security.events.types import EventType
from rail_django.security.graphql.analyzer import GraphQLSecurityAnalyzer, SecurityConfig
from rail_django.security.graphql.rules import QueryComplexityValidationRule
from rail_django.security.validation.sanitizer import InputSanitizer, InputValidationSettings
from rail_django.testing import override_rail_settings

User = get_user_model()


class WP15MFAJWTDoSRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="wp15_user", email="wp15@example.com", password="pw123!"
        )
        self.other = User.objects.create_user(
            username="wp15_other", email="other15@example.com", password="pw123!"
        )
        self.staff = User.objects.create_user(
            username="wp15_staff", email="staff15@example.com", password="pw123!", is_staff=True
        )

    def tearDown(self):
        cache.clear()

    def test_mfa_secret_encryption_at_rest_and_totp_replay_protection(self):
        raw_secret = pyotp.random_base32()
        device = MFADevice.objects.create(
            user=self.user,
            device_name="Phone",
            device_type="totp",
            secret_key=raw_secret,
            is_active=True,
        )
        device.full_clean()
        self.assertTrue(device.secret_key.startswith("enc:"))
        self.assertEqual(device.get_plain_secret(), raw_secret)

        # Backward-compatible read when stored plaintext
        self.assertEqual(decrypt_mfa_secret(raw_secret), raw_secret)
        self.assertTrue(encrypt_mfa_secret(raw_secret).startswith("enc:"))

        # Same TOTP code in the same 30s time step works once, then replay is rejected
        totp = pyotp.TOTP(raw_secret)
        code = totp.now()
        self.assertTrue(device.verify_token(code, valid_window=1))
        self.assertFalse(device.verify_token(code, valid_window=1))

    def test_mfa_mutations_setup_verify_disable_policy_and_masked_errors(self):
        req = RequestFactory().post("/graphql/")
        req.user = self.user
        info = SimpleNamespace(context=req)

        setup_res = SetupMFAMutation().mutate(info, method="totp")
        self.assertTrue(setup_res.ok, setup_res.errors)
        raw_secret = setup_res.secret
        self.assertFalse(raw_secret.startswith("enc:"))

        code = pyotp.TOTP(raw_secret).now()
        verify_res = VerifyMFASetupMutation().mutate(info, code=code, secret=raw_secret)
        self.assertTrue(verify_res.ok, verify_res.errors)

        # Disable blocked when policy mandates MFA for staff/all
        with override_settings(MFA_REQUIRED_FOR_ALL_USERS=True):
            dis_res = DisableMFAMutation().mutate(info, password="pw123!")
            self.assertFalse(dis_res.ok)
            self.assertEqual(MFADevice.objects.filter(user=self.user, is_active=True).count(), 1)

        with override_settings(MFA_REQUIRED_FOR_ALL_USERS=False, MFA_REQUIRED_FOR_STAFF=True):
            staff_req = RequestFactory().post("/graphql/")
            staff_req.user = self.staff
            staff_res = DisableMFAMutation().mutate(
                SimpleNamespace(context=staff_req), password="pw123!"
            )
            self.assertFalse(staff_res.ok)

        # Raw exception strings masked on setup
        with patch(
            "rail_django.extensions.mfa.mutations.mfa_manager.setup_totp_device",
            side_effect=RuntimeError("sensitive db dsn password"),
        ):
            err_res = SetupMFAMutation().mutate(info, method="totp")
            self.assertFalse(err_res.ok)
            self.assertNotIn("sensitive db dsn", err_res.errors[0])

    def test_mfa_manager_dynamic_settings_sms_ttl_and_lockout_and_deprecation(self):
        with override_settings(MFA_MAX_ATTEMPTS=2, MFA_LOCKOUT_SECONDS=60):
            mgr = MFAManager()
            self.assertEqual(mgr.max_attempts, 2)
            raw_secret = pyotp.random_base32()
            MFADevice.objects.create(
                user=self.user,
                device_name="TOTP",
                device_type="totp",
                secret_key=raw_secret,
                is_active=True,
            )
            # Two wrong attempts trigger lockout before valid TOTP works
            self.assertFalse(mgr.verify_mfa_token(self.user, "000000"))
            self.assertFalse(mgr.verify_mfa_token(self.user, "000001"))
            self.assertFalse(mgr.verify_mfa_token(self.user, pyotp.TOTP(raw_secret).now()))

        # SMS failed attempt preserves remaining TTL instead of extending to full window
        sms_dev = MFADevice.objects.create(
            user=self.other,
            device_name="SMS",
            device_type="sms",
            phone_number="+15550001",
            is_active=True,
        )
        fake_cache = {}

        class MemCache:
            def get(self, k, default=None):
                entry = fake_cache.get(k)
                return entry[0] if entry else default

            def set(self, k, v, timeout=None):
                fake_cache[k] = (v, timeout)

            def delete(self, k):
                fake_cache.pop(k, None)

        mem = MemCache()
        with patch("rail_django.extensions.mfa.manager.shared_cache", return_value=mem):
            with override_settings(MFA_SMS_TOKEN_VALIDITY=120, MFA_MAX_ATTEMPTS=10):
                mgr = MFAManager()
                with patch.object(mgr, "_send_sms", return_value=True):
                    self.assertTrue(mgr.send_sms_token(sms_dev))
                key = mgr._sms_cache_key(self.other.id, sms_dev.id)
                stored, _ = fake_cache[key]
                stored["expires_at"] = time.time() + 15
                self.assertFalse(mgr.verify_mfa_token(self.other, "wrong"))
                _, new_ttl = fake_cache[key]
                self.assertLessEqual(new_ttl, 16)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mgr.is_device_trusted(self.user, "fp")
            self.assertTrue(any(issubclass(w.category, DeprecationWarning) for w in caught))

    def test_ephemeral_token_single_use_pwd_stamp_and_failure_revocation(self):
        raw_secret = pyotp.random_base32()
        MFADevice.objects.create(
            user=self.user,
            device_name="TOTP",
            device_type="totp",
            secret_key=raw_secret,
            is_active=True,
        )
        eph = JWTManager.generate_ephemeral_token(self.user)
        payload = JWTManager.verify_ephemeral_token(eph)
        self.assertIsNotNone(payload)
        self.assertIn("jti", payload)
        self.assertIn("pwd", payload)

        # Password change invalidates ephemeral token user load
        eph_pwd = JWTManager.generate_ephemeral_token(self.other)
        self.other.set_password("new_pw_999!")
        self.other.save()
        req = RequestFactory().post("/graphql/")
        res_pwd = VerifyMFALoginMutation().mutate(
            SimpleNamespace(context=req), code="123456", ephemeral_token=eph_pwd
        )
        self.assertFalse(res_pwd.ok)

        # Failed attempts lock out ephemeral JTI
        with override_settings(MFA_EPHEMERAL_MAX_ATTEMPTS=2, MFA_MAX_ATTEMPTS=10):
            eph_fail = JWTManager.generate_ephemeral_token(self.user)
            self.assertFalse(
                VerifyMFALoginMutation().mutate(
                    SimpleNamespace(context=req), code="000000", ephemeral_token=eph_fail
                ).ok
            )
            self.assertFalse(
                VerifyMFALoginMutation().mutate(
                    SimpleNamespace(context=req), code="000000", ephemeral_token=eph_fail
                ).ok
            )
            self.assertIsNone(JWTManager.verify_ephemeral_token(eph_fail))

        # Single-use consumption on valid verification
        cache.clear()
        code = pyotp.TOTP(raw_secret).now()
        ok_res = VerifyMFALoginMutation().mutate(
            SimpleNamespace(context=req), code=code, ephemeral_token=eph
        )
        self.assertTrue(ok_res.ok, ok_res.errors)
        replay_res = VerifyMFALoginMutation().mutate(
            SimpleNamespace(context=req), code=code, ephemeral_token=eph
        )
        self.assertFalse(replay_res.ok)

    def test_jwt_lifetimes_fail_closed_fallback_bound_and_session_ownership(self):
        self.assertLess(
            JWTManager.get_jwt_expiration(), JWTManager.get_refresh_expiration()
        )
        tokens = JWTManager.generate_token(self.user)
        access_payload = JWTManager.verify_token(tokens["token"], expected_type="access")
        self.assertIsNotNone(access_payload)
        sid = access_payload["sid"]

        # Non-owner cannot revoke another user's session
        other_req = RequestFactory().post("/graphql/")
        other_req.user = self.other
        deny = RevokeSessionMutation().mutate(SimpleNamespace(context=other_req), session_id=sid)
        self.assertFalse(deny.ok)

        # Owner can revoke
        owner_req = RequestFactory().post("/graphql/")
        owner_req.user = self.user
        allow = RevokeSessionMutation().mutate(SimpleNamespace(context=owner_req), session_id=sid)
        self.assertTrue(allow.ok, allow.errors)

        # Fail closed when cache revocation check raises
        with patch.object(
            get_refresh_token_store(),
            "is_family_revoked",
            side_effect=RuntimeError("redis down"),
        ):
            self.assertTrue(JWTManager._is_revoked(access_payload))

        # Bounded _fallback_store
        store = RefreshTokenStore()
        store._cache = None
        store._fallback_max_entries = 5
        for i in range(8):
            store._cache_set(f"k{i}", i, ttl=60)
        self.assertLessEqual(len(store._fallback_store), 5)

    def test_atomic_rate_limiter_fail_closed_login_aliases_and_redis_zset_uniqueness(self):
        key = "unit:rl:atomic"
        self.assertTrue(_consume(key, limit=2, window_seconds=60, cost=1))
        self.assertTrue(_consume(key, limit=2, window_seconds=60, cost=1))
        self.assertFalse(_consume(key, limit=2, window_seconds=60, cost=1))

        with patch("rail_django.core.rate_limiting.cache.add", side_effect=RuntimeError("down")):
            self.assertFalse(_consume("unit:rl:failclosed", 5, 60, 1, fail_closed=True))
            self.assertTrue(_consume("unit:rl:failopen", 5, 60, 1, fail_closed=False))

        # Alias billing and verifyMfaLogin login-scope throttling
        mw = RateLimitingMiddleware()
        mw.rate_limiter = RateLimiter()
        req = RequestFactory().post("/graphql/")
        req.user = self.user
        mw.rate_limiter.check("graphql", request=req, cost=299)
        info_alias1 = SimpleNamespace(
            context=req, field_name="posts", path=SimpleNamespace(prev=None)
        )
        info_alias2 = SimpleNamespace(
            context=req, field_name="posts", path=SimpleNamespace(prev=None)
        )
        # First invocation deduplicates HTTP check (total 299 -> allowed)
        self.assertEqual(mw.resolve(lambda r, i: "ok", None, info_alias1), "ok")
        # Second root alias in same request charges 1 -> 300 (allowed)
        self.assertEqual(mw.resolve(lambda r, i: "ok", None, info_alias2), "ok")
        # Third root alias -> 301 > 300 -> blocked
        with self.assertRaises(PermissionError):
            mw.resolve(lambda r, i: "ok", None, info_alias2)
        self.assertTrue(mw._is_login_field(SimpleNamespace(field_name="verifyMfaLogin")))
        self.assertTrue(mw._is_login_field(SimpleNamespace(field_name="refreshToken")))

        # Redis ZSET unique members
        class FakePipe:
            def __init__(self):
                self.zadds = []

            def zremrangebyscore(self, *a):
                return self

            def zadd(self, k, mapping):
                self.zadds.append(mapping)
                return self

            def zcard(self, *a):
                return self

            def expire(self, *a):
                return self

            def execute(self):
                return [0, 1, len(self.zadds), True]

        pipe = FakePipe()
        backend = RedisAnomalyBackend(redis_client=SimpleNamespace(pipeline=lambda: pipe))
        backend.increment_counter("k")
        backend.increment_counter("k")
        members = [list(m.keys())[0] for m in pipe.zadds]
        self.assertEqual(len(set(members)), 2)

    def test_analyzer_cycles_diamonds_vars_aliases_rules_sanitizer_and_context(self):
        sdl = """
        type Item { id: ID! name: String items(first: Int): [Item] }
        type Query { items(first: Int): [Item] }
        """
        schema = build_schema(sdl)
        analyzer = GraphQLSecurityAnalyzer(
            SecurityConfig(
                max_query_depth=4,
                max_query_complexity=50,
                max_field_count=50,
                max_aliases=2,
                enable_introspection=True,
            )
        )

        # Fragment cycle does not raise RecursionError
        cycle_doc = parse("fragment A on Item { ...B } fragment B on Item { ...A } query { items { ...A } }")
        cycle_res = analyzer.analyze_query(cycle_doc, schema)
        self.assertTrue(any("cycle" in r.lower() for r in cycle_res.blocked_reasons))

        # Diamond fragment explosion memoizes safely without exponential blowup
        diamond_parts = ["query { items { ...F0 } }", "fragment F0 on Item { id ...F1 ...F1 }"]
        for i in range(1, 20):
            diamond_parts.append(f"fragment F{i} on Item {{ id ...F{i+1} ...F{i+1} }}")
        diamond_parts.append("fragment F20 on Item { id }")
        t0 = time.monotonic()
        diamond_res = analyzer.analyze_query(parse("\n".join(diamond_parts)), schema)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertGreater(diamond_res.field_count, 100)

        # Variable pagination multiplier + alias cap
        var_doc = parse("query ($n: Int) { a: items(first: $n) { b: name c: id } d: items(first: 1) { id } }")
        res_var = analyzer.analyze_query(var_doc, schema, variables={"n": 100})
        self.assertGreater(res_var.complexity, 10)
        self.assertTrue(any("alias" in r.lower() for r in res_var.blocked_reasons))

        # The standard introspection query passes, a recursive one does not
        standard = analyzer.analyze_query(parse(get_introspection_query()), schema)
        self.assertFalse(any("profondeur" in r.lower() for r in standard.blocked_reasons))
        nested = "name"
        for _ in range(8):
            nested = f"fields {{ type {{ {nested} }} }}"
        intro_doc = parse(f"query {{ __schema {{ types {{ {nested} }} }} }}")
        intro_res = analyzer.analyze_query(intro_doc, schema)
        self.assertTrue(any("profondeur" in r.lower() for r in intro_res.blocked_reasons))

        # QueryComplexityValidationRule accepts ValidationContext
        rule_cls = type("TestComplexityRule", (QueryComplexityValidationRule,), {"analyzer": analyzer})
        errs = validate(
            schema,
            parse("{ a: items { id } b: items { id } c: items { id } }"),
            rules=(rule_cls,),
        )
        self.assertTrue(errs)

        # Sanitizer keeps text as typed and reports, without refusing, oversized scan input
        sanitizer = InputSanitizer(
            InputValidationSettings(
                allow_html=False, pattern_scan_limit=10, max_string_length=500
            )
        )
        xss_res = sanitizer.sanitize_string("<b>test</b>")
        self.assertEqual(xss_res.sanitized_value, "<b>test</b>")
        lt_res = sanitizer.sanitize_string("a < b")
        self.assertEqual(lt_res.sanitized_value, "a < b")
        long_res = sanitizer.sanitize_string("x" * 25)
        self.assertTrue(long_res.is_valid)
        self.assertTrue(any(i.code == "SCAN_LIMIT_EXCEEDED" for i in long_res.issues))

        # Correlation ID validation & @audit direct HttpRequest
        bad_req = RequestFactory().get("/", HTTP_X_CORRELATION_ID="bad\r\ninject header!")
        good_req = RequestFactory().get("/", HTTP_X_CORRELATION_ID="trace-123_abc.1")
        self.assertNotEqual(SecurityContext.from_request(bad_req).correlation_id, "bad\r\ninject header!")
        self.assertEqual(SecurityContext.from_request(good_req).correlation_id, "trace-123_abc.1")

        seen_requests = []

        @audit(EventType.DATA_READ)
        def my_resolver(root, info):
            return "ok"

        with patch("rail_django.security.decorators.security.emit", side_effect=lambda *a, **kw: seen_requests.append(kw.get("request"))):
            my_resolver(None, SimpleNamespace(context=good_req))
        self.assertEqual(seen_requests, [good_req])
