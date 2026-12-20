"""
Integration regression tests for WP-1.5:
Middleware stack order, global complexity enforcement on queries & mutations,
GraphQLAuthenticationMiddleware session preservation & path scoping, @jwt_optional CSRF,
get_authenticated_user_type field preservation, MultiSchemaGraphQLView batch/introspection/bearer,
and fail-closed GraphQLSecurityMiddleware.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import graphene
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.test.client import RequestFactory
from graphene_django import DjangoObjectType
from graphql import GraphQLError

from rail_django.core.execution import RailExecutionContext
from rail_django.core.middleware.auth import AuthenticationMiddleware, FieldPermissionMiddleware
from rail_django.core.middleware.performance import QueryComplexityMiddleware
from rail_django.core.middleware.security import AccessGuardMiddleware, GraphQLAuditMiddleware
from rail_django.core.middleware.stack import DEFAULT_MIDDLEWARE
from rail_django.core.security import AuthenticationManager, AuthorizationManager
from rail_django.extensions.auth.cookies import delete_auth_cookies
from rail_django.extensions.auth.decorators import jwt_optional
from rail_django.extensions.auth.jwt import JWTManager
from rail_django.extensions.auth.queries import (
    _authenticated_user_type_cache,
    get_authenticated_user_type,
)
from rail_django.extensions.rate_limiting import SecurityQuery
from rail_django.graphql.views.multi_schema.authentication import AuthenticationMixin
from rail_django.graphql.views.multi_schema.view import MultiSchemaGraphQLView
from rail_django.middleware.auth.authentication import GraphQLAuthenticationMiddleware
from rail_django.security.graphql import create_security_middleware
from rail_django.security.graphql.config import SecurityConfig
from rail_django.testing import override_rail_settings
from test_app.models import Category

User = get_user_model()


class WP15GraphQLDoSAndAuthIntegrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="wp15_int", email="int@example.com", password="pw123!"
        )

    def tearDown(self):
        cache.clear()

    def test_middleware_order_and_complexity_enforced_globally_on_mutations_and_queries(self):
        # Complexity & AccessGuard must precede FieldPermission, TenantContext, GraphQLAudit
        idx = {mw: i for i, mw in enumerate(DEFAULT_MIDDLEWARE)}
        self.assertLess(idx[QueryComplexityMiddleware], idx[FieldPermissionMiddleware])
        self.assertLess(idx[QueryComplexityMiddleware], idx[GraphQLAuditMiddleware])
        self.assertLess(idx[AccessGuardMiddleware], idx[FieldPermissionMiddleware])

        class Node(graphene.ObjectType):
            name = graphene.String()
            child = graphene.Field(lambda: Node)

            def resolve_child(self, info):
                return Node(name="leaf")

        class DoMutation(graphene.Mutation):
            node = graphene.Field(Node)

            def mutate(self, info):
                return DoMutation(node=Node(name="mut"))

        class Query(graphene.ObjectType):
            item = graphene.Field(Node)

            def resolve_item(self, info):
                return Node(name="root")

        class Mutation(graphene.ObjectType):
            do_it = DoMutation.Field()

        schema = graphene.Schema(query=Query, mutation=Mutation)
        with override_rail_settings(
            schema_settings={
                "wp15_depth_test": {
                    "security_settings": {"enable_query_depth_limiting": True},
                    "performance_settings": {"max_query_depth": 2},
                }
            }
        ):
            q_mw = QueryComplexityMiddleware(schema_name="wp15_depth_test")
            # Deep query rejected globally (no limited_query_fields required)
            deep_query = schema.execute(
                "{ item { child { name } } }",
                middleware=[q_mw],
                execution_context_class=RailExecutionContext,
            )
            self.assertTrue(deep_query.errors)

            # Deep mutation ALSO rejected globally
            deep_mut = schema.execute(
                "mutation { doIt { node { child { name } } } }",
                middleware=[q_mw],
                execution_context_class=RailExecutionContext,
            )
            self.assertTrue(deep_mut.errors)

            # Shallow query passes
            ok_query = schema.execute(
                "{ item { name } }",
                middleware=[q_mw],
                execution_context_class=RailExecutionContext,
            )
            self.assertFalse(ok_query.errors)

        # SecurityQuery.resolve_rate_limiting accepts (root, info)
        info = SimpleNamespace(context=SimpleNamespace(schema_name=None))
        rl_info = SecurityQuery.resolve_rate_limiting(None, info)
        self.assertIsNotNone(rl_info)

    def test_auth_middleware_paths_session_preservation_and_cookie_deletion(self):
        mw = GraphQLAuthenticationMiddleware(lambda r: HttpResponse())
        # Non-GraphQL JSON POST body containing "query" must NOT be intercepted
        rest_req = RequestFactory().post(
            "/api/orders/",
            data=json.dumps({"query": "not graphql"}),
            content_type="application/json",
        )
        rest_req.user = self.user
        self.assertFalse(mw._is_graphql_request(rest_req))
        self.assertIsNone(mw.process_request(rest_req))

        # Session-authenticated user on /graphql/ without JWT is preserved (not overwritten with AnonymousUser)
        gql_req = RequestFactory().post("/graphql/", data="{}", content_type="application/json")
        gql_req.user = self.user
        mw.process_request(gql_req)
        self.assertEqual(gql_req.user, self.user)
        self.assertEqual(gql_req.auth_method, "session")

        # delete_auth_cookies propagates path, domain, samesite on response
        resp = HttpResponse("ok")
        with override_settings(
            JWT_AUTH_COOKIE_DOMAIN=".example.com",
            JWT_AUTH_COOKIE_PATH="/api",
            JWT_AUTH_COOKIE_SAMESITE="Strict",
        ):
            delete_auth_cookies(gql_req)
            mw.process_response(gql_req, resp)
            jwt_cookie = resp.cookies["jwt"]
            self.assertEqual(jwt_cookie["domain"], ".example.com")
            self.assertEqual(jwt_cookie["path"], "/api")
            self.assertEqual(jwt_cookie["samesite"], "Strict")

    def test_jwt_optional_csrf_user_type_fields_and_core_security(self):
        @jwt_optional
        def view(request):
            return HttpResponse("ok")

        # Unsafe POST with cookie/no bearer fails CSRF when enforced
        rf = RequestFactory(enforce_csrf_checks=True)
        bad_post = rf.post("/v/")
        bad_res = view(bad_post)
        self.assertEqual(bad_res.status_code, 403)

        # Valid Authorization: Bearer skips CSRF
        tok = JWTManager.generate_token(self.user)["token"]
        bearer_post = rf.post("/v/", HTTP_AUTHORIZATION=f"Bearer {tok}")
        ok_res = view(bearer_post)
        self.assertEqual(ok_res.status_code, 200)
        self.assertEqual(bearer_post.user, self.user)

        # AuthenticationManager._authenticate_token & AuthorizationManager.check_field_permission
        auth_mgr = AuthenticationManager()
        self.assertEqual(auth_mgr._authenticate_token(tok), self.user)
        authz = AuthorizationManager()
        self.user.is_superuser = False
        self.assertFalse(authz.check_field_permission(self.user, "test_app.Category", "name", "read"))

        # get_authenticated_user_type preserves Meta.fields instead of __all__
        class RestrictedUserType(DjangoObjectType):
            class Meta:
                model = User
                fields = ("id", "username")

        _authenticated_user_type_cache.clear()
        auth_user_type = get_authenticated_user_type(RestrictedUserType)
        field_names = set(auth_user_type._meta.fields.keys())
        self.assertNotIn("password", field_names)
        self.assertIn("username", field_names)

    def test_multischema_view_bearer_batch_limit_introspection_and_ip_check(self):
        tok = JWTManager.generate_token(self.user)["token"]
        req_bearer = RequestFactory().post(
            "/graphql/", HTTP_AUTHORIZATION=f"bearer {tok}"
        )
        mixin = AuthenticationMixin()
        with patch(
            "rail_django.graphql.views.multi_schema.authentication._is_test_graphql_endpoint_request",
            return_value=False,
        ), patch(
            "rail_django.graphql.views.multi_schema.authentication._get_effective_schema_settings",
            return_value={"authentication_required": True},
        ):
            self.assertTrue(
                mixin._check_authentication(
                    req_bearer,
                    SimpleNamespace(name="default", settings={"authentication_required": True}),
                )
            )
        self.assertEqual(req_bearer.user, self.user)

        # Batch size enforcement on MultiSchemaGraphQLView.parse_body
        class DummyQ(graphene.ObjectType):
            ping = graphene.String()

        view = MultiSchemaGraphQLView(schema=graphene.Schema(query=DummyQ), batch=True)
        with override_rail_settings(
            global_settings={"security_settings": {"max_batch_size": 2}}
        ):
            too_many = RequestFactory().post(
                "/graphql/",
                data=json.dumps([{"query": "{a}"}, {"query": "{b}"}, {"query": "{c}"}]),
                content_type="application/json",
            )
            with self.assertRaises(Exception):
                view.parse_body(too_many)

        # Introspection wired via _allow_introspection in execute_graphql_request
        with patch.object(view, "_allow_introspection", return_value=False), patch.object(
            view, "_get_schema_info", return_value={"name": "default"}
        ), patch.object(view, "_get_schema_name", return_value="default"):
            res = view.execute_graphql_request(
                RequestFactory().post("/graphql/"),
                {},
                "{ __schema { types { name } } }",
                None,
                None,
            )
            self.assertTrue(res.errors)

        # GraphQLSecurityMiddleware fails closed on unexpected exception
        sec_mw = create_security_middleware(SecurityConfig())
        root_info = SimpleNamespace(
            path=SimpleNamespace(prev=None),
            context=RequestFactory().post("/graphql/"),
            operation=SimpleNamespace(operation=SimpleNamespace(value="query")),
            fragments={},
            schema=None,
            variable_values={},
        )
        with patch(
            "rail_django.security.graphql.middleware.GraphQLSecurityAnalyzer.analyze_query",
            side_effect=RuntimeError("boom"),
        ), patch("rail_django.security.graphql.middleware.security.emit"):
            with self.assertRaises(GraphQLError):
                sec_mw(lambda r, i: "ok", None, root_info)

        # AuthenticationMiddleware runs IP block check only once per request
        calls = []
        auth_mw = AuthenticationMiddleware()
        req = RequestFactory().post("/graphql/")
        req.user = self.user
        info = SimpleNamespace(context=req)
        detector = SimpleNamespace(is_ip_blocked=lambda ip: calls.append(ip) or False)
        with patch("rail_django.core.middleware.auth.get_anomaly_detector", return_value=detector):
            auth_mw.resolve(lambda r, i: "1", None, info)
            auth_mw.resolve(lambda r, i: "2", None, info)
        self.assertEqual(len(calls), 1)
