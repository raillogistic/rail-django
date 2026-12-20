"""Unit tests for canonical client IP extraction and outbound SSRF validation."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase, override_settings

from rail_django.core.middleware.auth import AuthenticationMiddleware
from rail_django.core.rate_limiting import _get_client_ip as rate_limit_get_client_ip
from rail_django.core.security import _extract_client_ip_from_request
from rail_django.graphql.views.utils import _get_request_ip
from rail_django.middleware.auth.utils import get_client_ip as auth_mw_get_client_ip
from rail_django.security.abac.attributes import EnvironmentAttributeProvider
from rail_django.security.context import get_client_ip as security_context_get_client_ip
from rail_django.utils.network import (
    SSRFError,
    get_client_ip,
    get_rate_limit_identifier,
    safe_http_request,
    validate_outbound_url,
)


class ClientIPExtractionTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(RAIL_DJANGO_TRUSTED_PROXIES=["203.0.113.10"])
    def test_untrusted_remote_addr_ignores_forwarded_and_real_ip_headers(self):
        request = self.factory.get(
            "/graphql/",
            REMOTE_ADDR="198.51.100.77",
            HTTP_X_FORWARDED_FOR="1.2.3.4, 198.51.100.44",
            HTTP_X_REAL_IP="9.9.9.9",
        )
        self.assertEqual(get_client_ip(request), "198.51.100.77")
        self.assertEqual(EnvironmentAttributeProvider._get_client_ip(request), "198.51.100.77")
        self.assertEqual(rate_limit_get_client_ip(request), "198.51.100.77")
        self.assertEqual(_get_request_ip(request), "198.51.100.77")
        self.assertEqual(security_context_get_client_ip(request), "198.51.100.77")
        self.assertEqual(auth_mw_get_client_ip(request), "198.51.100.77")
        self.assertEqual(_extract_client_ip_from_request(request), "198.51.100.77")

    @override_settings(RAIL_DJANGO_TRUSTED_PROXIES=["203.0.113.10", "10.0.0.0/8"])
    def test_trusted_proxy_walks_xff_right_to_left_blocking_leftmost_spoof(self):
        request = self.factory.get(
            "/graphql/",
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR="1.2.3.4, 198.51.100.44, 10.12.0.5",
        )
        self.assertEqual(get_client_ip(request), "198.51.100.44")
        self.assertEqual(EnvironmentAttributeProvider._get_client_ip(request), "198.51.100.44")
        self.assertEqual(rate_limit_get_client_ip(request), "198.51.100.44")
        self.assertEqual(_get_request_ip(request), "198.51.100.44")
        self.assertEqual(security_context_get_client_ip(request), "198.51.100.44")
        self.assertEqual(auth_mw_get_client_ip(request), "198.51.100.44")
        self.assertEqual(_extract_client_ip_from_request(request), "198.51.100.44")

    @override_settings(RAIL_DJANGO_TRUSTED_PROXIES=["203.0.113.10"])
    def test_empty_remote_addr_ignores_untrusted_x_real_ip(self):
        request = self.factory.get(
            "/graphql/",
            REMOTE_ADDR="",
            HTTP_X_FORWARDED_FOR="198.51.100.44",
            HTTP_X_REAL_IP="198.51.100.99",
        )
        self.assertEqual(get_client_ip(request, default="unknown"), "unknown")
        self.assertIsNone(rate_limit_get_client_ip(request))
        self.assertEqual(_get_request_ip(request), "")
        self.assertEqual(security_context_get_client_ip(request), "unknown")
        self.assertEqual(auth_mw_get_client_ip(request), "Unknown")
        self.assertEqual(_extract_client_ip_from_request(request), "unknown")

    @override_settings(RAIL_DJANGO_TRUSTED_PROXIES=["203.0.113.10"])
    def test_rate_limit_identifier_uses_canonical_ip_for_anonymous_user(self):
        request = self.factory.get(
            "/graphql/",
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR="1.1.1.1, 198.51.100.55",
        )
        request.user = AnonymousUser()
        self.assertEqual(
            get_rate_limit_identifier(request, ["203.0.113.10"]),
            "ip:198.51.100.55",
        )

    @override_settings(RAIL_DJANGO_TRUSTED_PROXIES=["203.0.113.10"])
    def test_auth_middleware_uses_canonical_client_ip_for_block_check(self):
        request = self.factory.get(
            "/graphql/",
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR="1.2.3.4, 198.51.100.88",
        )
        request.user = AnonymousUser()
        info = SimpleNamespace(context=request)
        mw = AuthenticationMiddleware()
        mw.settings.enable_authentication_middleware = True
        fake_detector = MagicMock()
        fake_detector.is_ip_blocked.return_value = False
        from unittest.mock import patch

        with patch(
            "rail_django.core.middleware.auth.get_anomaly_detector",
            return_value=fake_detector,
        ):
            mw.resolve(lambda *a, **kw: "ok", None, info)
        fake_detector.is_ip_blocked.assert_called_once_with("198.51.100.88")


class OutboundSSRFGuardTests(SimpleTestCase):
    def test_validate_outbound_url_rejects_unsafe_schemes_and_credentials(self):
        for bad_url in (
            "",
            "http://example.com/webhook",
            "file:///etc/passwd",
            "https://user:pass@example.com/webhook",
            "https://example.com/webhook\nHost: evil",
        ):
            with self.assertRaises(SSRFError):
                validate_outbound_url(bad_url, resolver=lambda h, p: ["93.184.216.34"])

    def test_validate_outbound_url_rejects_private_loopback_and_metadata_ips(self):
        for bad_ip in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "::1",
            "::ffff:169.254.169.254",
        ):
            with self.assertRaises(SSRFError):
                validate_outbound_url(
                    "https://hooks.example.com/event",
                    resolver=lambda h, p, ip=bad_ip: [ip],
                )

    def test_validate_outbound_url_enforces_host_allowlist(self):
        with self.assertRaises(SSRFError):
            validate_outbound_url(
                "https://evil.example.com/hook",
                allowed_hosts=["hooks.example.com"],
                resolver=lambda h, p: ["93.184.216.34"],
            )
        url, ips = validate_outbound_url(
            "https://hooks.example.com/hook",
            allowed_hosts=["hooks.example.com"],
            resolver=lambda h, p: ["93.184.216.34"],
        )
        self.assertEqual(url, "https://hooks.example.com/hook")
        self.assertEqual(ips, ["93.184.216.34"])

    def test_safe_http_request_blocks_redirects_by_default(self):
        session = MagicMock()
        session.request.return_value = SimpleNamespace(
            status_code=302,
            headers={"Location": "https://other.example.com/hook"},
        )
        with self.assertRaises(SSRFError):
            safe_http_request(
                "POST",
                "https://hooks.example.com/hook",
                session=session,
                resolver=lambda h, p: ["93.184.216.34"],
            )
        self.assertEqual(session.request.call_args.kwargs["allow_redirects"], False)

    def test_safe_http_request_revalidates_redirect_targets_and_strips_auth(self):
        session = MagicMock()
        session.request.side_effect = [
            SimpleNamespace(
                status_code=302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        ]
        with self.assertRaises(SSRFError):
            safe_http_request(
                "POST",
                "https://hooks.example.com/hook",
                allow_http=True,
                max_redirects=2,
                session=session,
                resolver=lambda h, p: (
                    ["169.254.169.254"] if h == "169.254.169.254" else ["93.184.216.34"]
                ),
            )

        session.reset_mock()
        session.request.side_effect = [
            SimpleNamespace(
                status_code=302,
                headers={"Location": "https://cdn.example.org/final"},
            ),
            SimpleNamespace(status_code=200, headers={}),
        ]
        resp = safe_http_request(
            "POST",
            "https://hooks.example.com/hook",
            max_redirects=1,
            headers={"Authorization": "Bearer secret", "X-Custom": "1"},
            session=session,
            resolver=lambda h, p: ["93.184.216.34"],
        )
        self.assertEqual(resp.status_code, 200)
        second_headers = session.request.call_args_list[1].kwargs["headers"]
        self.assertNotIn("Authorization", second_headers)
        self.assertEqual(second_headers["X-Custom"], "1")


class InternalWebhookHostTests(SimpleTestCase):
    @override_settings(DEBUG=False, RAIL_DJANGO_INTERNAL_WEBHOOK_HOSTS=["siem.local"])
    def test_listed_internal_host_may_use_http_and_private_address(self):
        from rail_django.utils.network import webhook_url_rules

        rules = webhook_url_rules("http://siem.local/hook")
        validate_outbound_url(
            "http://siem.local/hook", resolver=lambda host, port: ["10.0.0.5"], **rules
        )
        other = webhook_url_rules("http://other.local/hook")
        with self.assertRaises(SSRFError):
            validate_outbound_url(
                "http://other.local/hook", resolver=lambda host, port: ["10.0.0.5"], **other
            )
