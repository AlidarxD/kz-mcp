"""The HTTP application in process: auth challenges, metadata, limits, MCP over JSON."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from kz_mcp.auth import StaticTokenVerifier
from kz_mcp.http_app import build_http_app
from kz_mcp.ratelimit import MemoryCounter
from kz_mcp.retrieval import FixtureRetriever
from kz_mcp.settings import Settings

RESOURCE = "http://testserver/mcp"
TOKEN = "t" * 40
HEADERS = {
    "accept": "application/json, text/event-stream",
    "content-type": "application/json",
    "mcp-protocol-version": "2025-11-25",
}


def rpc(method: str, params: dict[str, Any] | None = None, id_: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


INIT = rpc(
    "initialize",
    {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
)


def make_client(**overrides: Any) -> TestClient:
    settings = Settings(_env_file=None, retriever="fixture", **overrides)  # type: ignore[call-arg]
    verifier = None
    if settings.auth_mode == "static":
        verifier = StaticTokenVerifier(settings.auth_static_tokens, settings.auth_required_scopes)
    app = build_http_app(
        settings, FixtureRetriever(), token_verifier=verifier, counter=MemoryCounter()
    )
    return TestClient(app, base_url="http://testserver")


@pytest.fixture
def open_client() -> Iterator[TestClient]:
    with make_client(allowed_hosts=["testserver"]) as c:
        yield c


@pytest.fixture
def auth_client() -> Iterator[TestClient]:
    with make_client(
        allowed_hosts=["testserver"],
        auth_mode="static",
        resource_server_url=RESOURCE,
        auth_issuer_url="https://auth.example.kz",
        auth_static_tokens={"ci": SecretStr(TOKEN)},
        auth_required_scopes=[],
    ) as c:
        yield c


def test_health_check(open_client: TestClient) -> None:
    r = open_client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_tools_call_over_stateless_http(open_client: TestClient) -> None:
    assert open_client.post("/mcp", json=INIT, headers=HEADERS).status_code == 200
    r = open_client.post(
        "/mcp",
        json=rpc("tools/call", {"name": "search_law", "arguments": {"query": "распитие"}}, 2),
        headers=HEADERS,
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    result = r.json()["result"]
    assert result["structuredContent"]["results"][0]["citation_id"].startswith("kz-law:")
    assert "mcp-session-id" not in r.headers  # stateless: nothing to pin to a replica


def test_missing_token_gets_rfc9728_challenge(auth_client: TestClient) -> None:
    r = auth_client.post("/mcp", json=INIT, headers=HEADERS)
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer")
    assert "resource_metadata=" in challenge
    assert "/.well-known/oauth-protected-resource/mcp" in challenge


def test_wrong_token_is_rejected(auth_client: TestClient) -> None:
    r = auth_client.post(
        "/mcp", json=INIT, headers=HEADERS | {"authorization": "Bearer " + "x" * 40}
    )
    assert r.status_code == 401


def test_valid_token_is_accepted(auth_client: TestClient) -> None:
    r = auth_client.post("/mcp", json=INIT, headers=HEADERS | {"authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    assert r.json()["result"]["serverInfo"]["name"] == "kz-mcp"


def test_protected_resource_metadata(auth_client: TestClient) -> None:
    r = auth_client.get("/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    meta = r.json()
    assert meta["resource"] == RESOURCE
    assert meta["authorization_servers"] == ["https://auth.example.kz"]


def test_rate_limit_answers_429_with_retry_after() -> None:
    with make_client(allowed_hosts=["testserver"], rate_limit_per_minute=3) as c:
        codes = [c.post("/mcp", json=INIT, headers=HEADERS).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        r = c.post("/mcp", json=INIT, headers=HEADERS)
        assert r.status_code == 429
        assert int(r.headers["retry-after"]) >= 1
        assert r.headers["ratelimit-remaining"] == "0"
        assert r.json()["error"]["code"] == -32000
        assert c.get("/healthz").status_code == 200  # not counted


def test_rate_limit_budget_is_per_token() -> None:
    tokens = {"a": SecretStr("a" * 40), "b": SecretStr("b" * 40)}
    with make_client(
        allowed_hosts=["testserver"],
        rate_limit_per_minute=2,
        auth_mode="static",
        resource_server_url=RESOURCE,
        auth_static_tokens=tokens,
    ) as c:
        a = HEADERS | {"authorization": "Bearer " + "a" * 40}
        b = HEADERS | {"authorization": "Bearer " + "b" * 40}
        assert [c.post("/mcp", json=INIT, headers=a).status_code for _ in range(3)] == [
            200,
            200,
            429,
        ]
        assert c.post("/mcp", json=INIT, headers=b).status_code == 200


def test_oversized_body_is_rejected(open_client: TestClient) -> None:
    big = rpc("tools/call", {"name": "search_law", "arguments": {"query": "x" * 100_000}})
    r = open_client.post("/mcp", content=json.dumps(big), headers=HEADERS)
    assert r.status_code == 413


def test_unknown_host_header_is_rejected(open_client: TestClient) -> None:
    r = open_client.post("/mcp", json=INIT, headers=HEADERS | {"host": "evil.example"})
    assert r.status_code in (403, 421)
