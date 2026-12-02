"""Streamable HTTP application: stateless MCP endpoint, auth, rate limiting, health check.

Request path, outermost first:

    RateLimitMiddleware  per-client budget (token fingerprint or remote address) → 429
    TransportSecurity    Host header allow-list (DNS rebinding), body size limit → 421 / 413
    Bearer auth          token verifier, RFC 9728 challenge → 401 / 403 (when enabled)
    MCP handler          stateless Streamable HTTP, JSON responses

Stateless mode (MCP 2026-07-28) keeps no session in the process, so replicas can sit behind a
plain load balancer; shared state (cache, rate-limit counters) lives in Redis.
"""

from __future__ import annotations

from mcp.server.auth.provider import TokenVerifier
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from kz_mcp import __version__
from kz_mcp.auth import build_token_verifier
from kz_mcp.ratelimit import Counter, RateLimitMiddleware, build_counter
from kz_mcp.retrieval import LawRetriever
from kz_mcp.server import build_server
from kz_mcp.services import Services
from kz_mcp.settings import Settings


def transport_security(settings: Settings) -> TransportSecuritySettings | None:
    """Explicit allow-list when configured; otherwise the SDK protects localhost binds and
    leaves other binds to the reverse proxy in front of them."""
    if not settings.allowed_hosts:
        return None
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=[f"https://{h.removesuffix(':*')}" for h in settings.allowed_hosts],
    )


async def healthz(_request: Request) -> Response:
    return JSONResponse({"status": "ok", "version": __version__})


def build_http_app(
    settings: Settings,
    retriever: LawRetriever | None = None,
    services: Services | None = None,
    token_verifier: TokenVerifier | None = None,
    counter: Counter | None = None,
) -> ASGIApp:
    verifier = token_verifier or build_token_verifier(settings)
    server = build_server(settings, retriever, services, token_verifier=verifier)

    server.custom_route("/healthz", methods=["GET"], include_in_schema=False)(healthz)

    app = server.streamable_http_app(
        streamable_http_path=settings.http_path,
        stateless_http=True,
        json_response=True,
        max_request_body_size=settings.max_request_bytes,
        transport_security=transport_security(settings),
        host=settings.host,
    )
    return RateLimitMiddleware(
        app,
        counter or build_counter(settings.redis_url, settings.cache_prefix),
        per_minute=settings.rate_limit_per_minute,
        paths=(settings.http_path,),
    )
