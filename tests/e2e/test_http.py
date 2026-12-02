"""Run `python -m kz_mcp --transport http` and drive it with the MCP client SDK over HTTP."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

pytestmark = [pytest.mark.anyio, pytest.mark.e2e]

TOKEN = "e2e-" + "k" * 40


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def server_url() -> Iterator[str]:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("KZ_MCP_")}
    env |= {
        "KZ_MCP_RETRIEVER": "fixture",
        "KZ_MCP_OFFLINE": "true",
        "KZ_MCP_LOG_LEVEL": "WARNING",
        "KZ_MCP_AUTH_MODE": "static",
        "KZ_MCP_RESOURCE_SERVER_URL": f"{base}/mcp",
        "KZ_MCP_AUTH_STATIC_TOKENS": f'{{"e2e": "{TOKEN}"}}',
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "kz_mcp", "--transport", "http", "--port", str(port)],
        env=env,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            proc.kill()
            pytest.fail(
                f"server did not start: {proc.stderr.read().decode() if proc.stderr else ''}"
            )
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


async def test_authorized_client_calls_tools(server_url: str) -> None:
    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {TOKEN}"})
    async with Client(streamable_http_client(f"{server_url}/mcp", http_client=http)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"search_law", "get_law_article", "exchange_rates", "company_by_bin"} <= names

        found = await client.call_tool("search_law", {"query": "распитие алкогольных напитков"})
        assert found.structured_content["results"][0]["citation_id"] == "kz-law:K1400000235:ru:440"

        rates = await client.call_tool("exchange_rates", {"currencies": ["USD"]})
        assert rates.structured_content["source"]["status"] == "snapshot"


def test_anonymous_request_is_challenged(server_url: str) -> None:
    r = httpx.post(f"{server_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]
    meta = httpx.get(f"{server_url}/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == f"{server_url}/mcp"
