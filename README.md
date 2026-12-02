# kz-mcp

[![CI](https://github.com/AlidarxD/kz-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/AlidarxD/kz-mcp/actions/workflows/ci.yml)
· Python 3.12 · MCP spec 2026-07-28 · stdio and stateless Streamable HTTP

An [MCP](https://modelcontextprotocol.io) server that gives any MCP client (Claude Desktop,
Claude Code, Cursor, …) access to Kazakhstan public data:

- **Legislation**: hybrid search over the Constitution and the Civil, Labour, Tax, Criminal and
  Administrative Offences codes, in Russian and Kazakh, with stable citation ids
- **Exchange rates**: official National Bank of Kazakhstan rates
- **Legal entities**: lookup by BIN in the State Database of Legal Entities (data.egov.kz open data)

The server makes **no LLM calls**: every tool is deterministic code or a local model, and the
client's LLM does the reasoning. Targets MCP spec **2026-07-28** (Python SDK `mcp` 2.x).

> Work in progress — see [docs/PLAN.md](docs/PLAN.md) for milestones.

## Quickstart

```bash
uv venv -p 3.12 && uv pip install -e ".[dev]"
kz-mcp                      # stdio server, bundled demo corpus
```

With the full legal index from [kz-law-llm](https://github.com/AlidarxD/kz-law-llm)
(expects a checkout with a built index next to this repo):

```bash
uv pip install -e ".[law]"
KZ_MCP_LAW_DATA_DIR=../kz-law-llm/data kz-mcp
```

### Claude Code

```bash
claude mcp add kz-mcp -- uv --directory /path/to/kz-mcp run kz-mcp
```

### Streamable HTTP

```bash
kz-mcp --transport http --host 0.0.0.0 --port 8000     # POST http://host:8000/mcp
claude mcp add --transport http kz-mcp https://mcp.example.kz/mcp \
  --header "Authorization: Bearer $KZ_MCP_TOKEN"
```

The HTTP transport is **stateless** (MCP 2026-07-28): no session lives in the process, so
replicas scale behind a plain load balancer and shared state (cache, rate-limit counters) lives
in Redis. Responses are JSON, not SSE.

| Layer | Behaviour |
|---|---|
| Rate limit | per client (token fingerprint, or remote address without a token), fixed one-minute window in Redis (`INCR` + `EXPIRE`), in-process fallback; `429` + `Retry-After` + `RateLimit-*` headers |
| Transport security | `Host` allow-list against DNS rebinding (automatic for localhost binds), request body limit → `413` |
| Authorization | OAuth 2.1 **resource server**: `401` with an RFC 9728 `WWW-Authenticate` challenge, protected-resource metadata at `/.well-known/oauth-protected-resource/mcp`, required scopes → `403` |
| Health | `GET /healthz` (not rate limited) |

Authorization modes (`KZ_MCP_AUTH_MODE`):

- `none` — open, for localhost.
- `static` — shared bearer tokens per client (`KZ_MCP_AUTH_STATIC_TOKENS='{"ci": "…"}'`, ≥ 32
  characters), compared as SHA-256 digests in constant time. For development and private
  deployments.
- `jwt` — access tokens from an external authorization server (Keycloak, Auth0, Entra ID …):
  signature against its JWKS (cached, refetched on an unknown `kid` at most once a minute),
  `iss`, `aud` (RFC 8707 resource indicator, defaults to `KZ_MCP_RESOURCE_SERVER_URL`), `exp`,
  `nbf`; scopes from `scope` or `scp`. `alg: none` and HMAC tokens are refused.

The server never issues tokens itself.

## Tools

| Tool | Description |
|---|---|
| `search_law(query, lang, code?, top_k)` | articles answering a question: code, article number, heading, snippet, adilet.zan.kz link, citation id |
| `get_law_article(code, article_number, lang)` | full current text of one article with a stable citation id |
| `exchange_rates(date?, currencies?)` | official NBK rates, KZT per unit |
| `company_by_bin(bin)` | legal entity by BIN (checksum validated before any request) |

External sources go through one fallback chain: cache (Redis or in-process) → live request
(timeouts, retries with exponential backoff + jitter) → last good copy → bundled snapshot.
Every result reports `source.status` = `live` / `cache` / `stale` / `snapshot`.
`KZ_MCP_OFFLINE=true` serves snapshots only.

Resources: `kzlaw://codes`, `kzlaw://codes/{code}/{lang}`. Prompts: `explain_article`,
`legal_question`, `compare_languages`.

## Configuration

Environment variables (prefix `KZ_MCP_`), see [.env.example](.env.example).

## Development

```bash
pytest --cov            # unit, contract, e2e
ruff check . && mypy
UPDATE_SNAPSHOTS=1 pytest tests/contract   # accept an intentional schema change
```

*Not legal advice. Always check the linked article on adilet.zan.kz.*
