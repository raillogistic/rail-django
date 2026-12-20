"""
GraphQLRateLimitMiddleware implementation.
"""

import json
import logging
from typing import Optional

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.utils.deprecation import MiddlewareMixin

from ...core.services import get_rate_limiter

logger = logging.getLogger(__name__)


class GraphQLRateLimitMiddleware(MiddlewareMixin):
    """
    Middleware de limitation de dÇ¸bit spÇ¸cifique aux requÇºtes d'authentification GraphQL.
    """

    def __init__(self, get_response=None):
        super().__init__(get_response)
        self.get_response = get_response
        self.rate_limiter = get_rate_limiter()
        self.debug_mode = getattr(settings, "DEBUG", False)

    def process_request(self, request: HttpRequest) -> Optional[HttpResponse]:
        if not self._is_graphql_request(request): return None
        
        # Check DEBUG at runtime to allow overriding in tests
        if getattr(settings, "DEBUG", False):
            logger.info("Rate limiting bypassed for GraphQL request (DEBUG=True)")
            return None

        result = self.rate_limiter.check("graphql", request=request)
        if not result.allowed:
            return self._create_rate_limit_response(
                "Trop de requÇºtes GraphQL",
                retry_after=result.retry_after,
                request=request,
            )

        return None

    def _is_graphql_request(self, request: HttpRequest) -> bool:
        graphql_endpoints = getattr(settings, "GRAPHQL_ENDPOINTS", ["/graphql/", "/graphql"])
        return any(request.path.startswith(endpoint) for endpoint in graphql_endpoints)

    def _create_rate_limit_response(
        self,
        message: str,
        retry_after: Optional[int] = None,
        request: Optional[HttpRequest] = None,
    ) -> HttpResponse:
        try:
            from ...security import security
            if request is not None:
                security.rate_limited(request, limit_type="graphql_auth")
        except Exception: pass
        response = HttpResponse(json.dumps({"errors": [{"message": message, "code": "RATE_LIMITED"}]}), content_type="application/json", status=429)
        if retry_after is not None: response["Retry-After"] = str(int(retry_after))
        return response
