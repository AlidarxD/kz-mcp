"""Bearer-token verification for the Streamable HTTP transport.

kz-mcp is an OAuth 2.1 *resource server*: it never issues tokens, it only checks them. The
SDK's bearer middleware calls `verify_token` and answers 401 with an RFC 9728
`WWW-Authenticate: Bearer resource_metadata=…` challenge when it returns `None`.

- `StaticTokenVerifier`: shared secrets per client, for local development and private
  deployments. Tokens are compared as SHA-256 digests in constant time.
- `JWTVerifier`: access tokens signed by an external authorization server. Keys come from its
  JWKS over HTTP (cached, refreshed on an unknown `kid` at most once per minute); `iss`, `aud`,
  `exp` and `nbf` are checked and scopes are read from `scope` (RFC 9068) or `scp`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Mapping
from typing import Any

import anyio
import httpx
import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier
from pydantic import SecretStr

from kz_mcp.settings import Settings

log = logging.getLogger(__name__)


def token_fingerprint(token: str) -> str:
    """Short stable id of a secret, safe to log and to use as a cache key."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


class StaticTokenVerifier:
    def __init__(self, tokens: Mapping[str, SecretStr], scopes: list[str] | None = None) -> None:
        self._digests = [
            (client_id, hashlib.sha256(secret.get_secret_value().encode()).digest())
            for client_id, secret in tokens.items()
        ]
        self._scopes = list(scopes or [])

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hashlib.sha256(token.encode()).digest()
        match = None
        # Compare against every entry so timing does not reveal which one matched.
        for client_id, expected in self._digests:
            if hmac.compare_digest(digest, expected):
                match = client_id
        if match is None:
            return None
        return AccessToken(token=token, client_id=match, scopes=self._scopes, subject=match)


class JWKSCache:
    """JWKS of one issuer, fetched lazily and refreshed on an unknown key id."""

    def __init__(
        self,
        url: str,
        http: httpx.AsyncClient,
        ttl_s: float = 600.0,
        min_refresh_s: float = 60.0,
    ) -> None:
        self._url = url
        self._http = http
        self._ttl = ttl_s
        self._min_refresh = min_refresh_s
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = float("-inf")
        self._lock = anyio.Lock()

    async def _refresh(self) -> None:
        response = await self._http.get(self._url)
        response.raise_for_status()
        keyset = jwt.PyJWKSet.from_dict(response.json())
        self._keys = {k.key_id: k for k in keyset.keys if k.key_id}
        self._fetched_at = time.monotonic()

    async def get(self, kid: str) -> jwt.PyJWK | None:
        async with self._lock:
            age = time.monotonic() - self._fetched_at
            if age > self._ttl or (kid not in self._keys and age > self._min_refresh):
                try:
                    await self._refresh()
                except (httpx.HTTPError, jwt.PyJWKSetError, ValueError) as exc:
                    log.warning("JWKS refresh failed: %s", exc)
            return self._keys.get(kid)


class JWTVerifier:
    def __init__(
        self,
        issuer: str,
        audience: str,
        jwks: JWKSCache,
        algorithms: list[str],
        leeway_s: int = 30,
    ) -> None:
        self._issuer = issuer
        self._audience = audience
        self._jwks = jwks
        self._algorithms = algorithms
        self._leeway = leeway_s

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            return None
        kid = header.get("kid")
        if not isinstance(kid, str) or header.get("alg") not in self._algorithms:
            return None
        key = await self._jwks.get(kid)
        if key is None:
            return None
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=self._algorithms,
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            log.info("rejected token %s: %s", token_fingerprint(token), exc)
            return None
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or claims["sub"]),
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            resource=self._audience,
            subject=str(claims["sub"]),
            claims={k: claims[k] for k in ("iss", "act") if k in claims},
        )


def _scopes(claims: Mapping[str, Any]) -> list[str]:
    raw = claims.get("scope", claims.get("scp", []))
    if isinstance(raw, str):
        return raw.split()
    if isinstance(raw, list):
        return [str(s) for s in raw]
    return []


def build_token_verifier(
    settings: Settings, http: httpx.AsyncClient | None = None
) -> TokenVerifier | None:
    if settings.auth_mode == "static":
        return StaticTokenVerifier(settings.auth_static_tokens, settings.auth_required_scopes)
    if settings.auth_mode == "jwt":
        if not (settings.auth_issuer_url and settings.auth_jwks_url):
            raise ValueError("jwt auth requires an issuer URL and a JWKS URL")
        client = http or httpx.AsyncClient(timeout=httpx.Timeout(5.0))
        audience = settings.auth_audience or str(settings.resource_server_url)
        return JWTVerifier(
            issuer=str(settings.auth_issuer_url),
            audience=audience,
            jwks=JWKSCache(str(settings.auth_jwks_url), client),
            algorithms=settings.auth_algorithms,
        )
    return None
