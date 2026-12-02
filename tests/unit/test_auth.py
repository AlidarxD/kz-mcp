from __future__ import annotations

import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr, ValidationError

from kz_mcp.auth import JWKSCache, JWTVerifier, StaticTokenVerifier, build_token_verifier
from kz_mcp.settings import Settings

pytestmark = pytest.mark.anyio

ISSUER = "https://auth.example.kz"
AUDIENCE = "https://mcp.example.kz/mcp"
TOKEN_A = "a" * 40
TOKEN_B = "b" * 40


class KeyServer:
    """JWKS endpoint backed by locally generated RSA keys; counts fetches."""

    def __init__(self) -> None:
        self.keys: dict[str, rsa.RSAPrivateKey] = {}
        self.fetches = 0

    def add_key(self, kid: str) -> rsa.RSAPrivateKey:
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return self.keys[kid]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.fetches += 1
        jwks = []
        for kid, key in self.keys.items():
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            jwks.append(jwk | {"kid": kid, "use": "sig", "alg": "RS256"})
        return httpx.Response(200, json={"keys": jwks})

    def sign(self, kid: str, **overrides: Any) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "user-42",
            "client_id": "claude-desktop",
            "scope": "kzmcp:read kzmcp:law",
            "iat": now,
            "exp": now + 300,
        } | overrides
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, self.keys[kid], algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def keys() -> KeyServer:
    ks = KeyServer()
    ks.add_key("k1")
    return ks


@pytest.fixture
def verifier(keys: KeyServer) -> JWTVerifier:
    http = httpx.AsyncClient(transport=httpx.MockTransport(keys.handler))
    jwks = JWKSCache("https://auth.example.kz/jwks", http, min_refresh_s=0)
    return JWTVerifier(ISSUER, AUDIENCE, jwks, algorithms=["RS256"])


async def test_static_tokens_map_to_clients() -> None:
    v = StaticTokenVerifier({"ci": SecretStr(TOKEN_A), "ops": SecretStr(TOKEN_B)}, ["read"])
    token = await v.verify_token(TOKEN_B)
    assert token is not None
    assert (token.client_id, token.scopes) == ("ops", ["read"])
    assert await v.verify_token("c" * 40) is None
    assert await v.verify_token("") is None


async def test_valid_jwt_yields_client_subject_and_scopes(
    keys: KeyServer, verifier: JWTVerifier
) -> None:
    token = await verifier.verify_token(keys.sign("k1"))
    assert token is not None
    assert token.client_id == "claude-desktop"
    assert token.subject == "user-42"
    assert token.scopes == ["kzmcp:read", "kzmcp:law"]
    assert token.resource == AUDIENCE
    assert token.claims == {"iss": ISSUER}


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "https://other.example.kz/mcp"},
        {"iss": "https://evil.example.kz"},
        {"exp": int(time.time()) - 3600},
        {"nbf": int(time.time()) + 3600},
        {"sub": None},
        {"exp": None},
    ],
    ids=["audience", "issuer", "expired", "not-yet-valid", "no-sub", "no-exp"],
)
async def test_invalid_claims_are_rejected(
    keys: KeyServer, verifier: JWTVerifier, overrides: dict[str, Any]
) -> None:
    assert await verifier.verify_token(keys.sign("k1", **overrides)) is None


async def test_token_signed_by_unknown_key_is_rejected(
    keys: KeyServer, verifier: JWTVerifier
) -> None:
    rogue = KeyServer()
    rogue.add_key("k1")  # same kid, different key
    assert await verifier.verify_token(rogue.sign("k1")) is None


async def test_unsigned_and_garbage_tokens_are_rejected(verifier: JWTVerifier) -> None:
    unsigned = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "x"}, key="", algorithm="none")
    assert await verifier.verify_token(unsigned) is None
    assert await verifier.verify_token("not-a-jwt") is None
    hs = jwt.encode({"sub": "x"}, "s" * 32, algorithm="HS256", headers={"kid": "k1"})
    assert await verifier.verify_token(hs) is None  # algorithm confusion


async def test_key_rotation_refetches_jwks_once(keys: KeyServer, verifier: JWTVerifier) -> None:
    assert await verifier.verify_token(keys.sign("k1")) is not None
    assert keys.fetches == 1
    keys.add_key("k2")
    assert await verifier.verify_token(keys.sign("k2")) is not None
    assert keys.fetches == 2
    assert await verifier.verify_token(keys.sign("k1")) is not None
    assert keys.fetches == 2  # cached


async def test_unknown_kid_refresh_is_throttled(keys: KeyServer) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(keys.handler))
    jwks = JWKSCache("https://auth.example.kz/jwks", http, min_refresh_s=60)
    v = JWTVerifier(ISSUER, AUDIENCE, jwks, algorithms=["RS256"])
    assert await v.verify_token(keys.sign("k1")) is not None
    for _ in range(5):
        forged = jwt.encode({"sub": "x"}, keys.keys["k1"], algorithm="RS256", headers={"kid": "zz"})
        assert await v.verify_token(forged) is None
    assert keys.fetches == 1


async def test_jwks_outage_rejects_instead_of_crashing() -> None:
    def down(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http = httpx.AsyncClient(transport=httpx.MockTransport(down))
    v = JWTVerifier(ISSUER, AUDIENCE, JWKSCache("https://x/jwks", http), algorithms=["RS256"])
    ks = KeyServer()
    ks.add_key("k1")
    assert await v.verify_token(ks.sign("k1")) is None


def test_settings_validate_auth_configuration() -> None:
    base: dict[str, Any] = {"_env_file": None}
    with pytest.raises(ValidationError, match="RESOURCE_SERVER_URL"):
        Settings(auth_mode="static", **base)
    with pytest.raises(ValidationError, match="ISSUER_URL"):
        Settings(auth_mode="jwt", resource_server_url=AUDIENCE, **base)
    with pytest.raises(ValidationError, match="at least 32"):
        Settings(
            auth_mode="static",
            resource_server_url=AUDIENCE,
            auth_static_tokens={"ci": "short"},
            **base,
        )
    s = Settings(
        auth_mode="jwt",
        resource_server_url=AUDIENCE,
        auth_issuer_url=ISSUER,
        auth_jwks_url=ISSUER + "/jwks",
        **base,
    )
    assert s.auth_issuer_url == ISSUER  # no trailing slash added
    assert isinstance(build_token_verifier(s), JWTVerifier)
    assert build_token_verifier(Settings(**base)) is None
