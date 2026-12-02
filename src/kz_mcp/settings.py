"""Runtime configuration from environment variables (prefix KZ_MCP_) or a local .env file."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _http_url(value: str) -> str:
    """Validate as an http(s) URL but keep the exact string: issuer and audience comparisons are
    exact, and pydantic's URL type would append "/" to a path-less URL."""
    AnyHttpUrl(value)
    return value


HttpUrlStr = Annotated[str, AfterValidator(_http_url)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KZ_MCP_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Legal retrieval
    retriever: Literal["auto", "kz-law", "fixture"] = Field(
        "auto",
        description="auto: kz-law when its index is available, otherwise the bundled fixture",
    )
    law_data_dir: Path | None = Field(
        None, description="kz-law-llm data directory (chunks/ and qdrant/)"
    )
    law_method: Literal[
        "bm25", "dense", "hybrid", "bm25+rerank", "dense+rerank", "hybrid+rerank"
    ] = "hybrid+rerank"
    law_embedding_model: str = "e5-base-int8"
    law_qdrant_url: str | None = None
    law_models_cache_dir: Path | None = None
    law_onnx_threads: int | None = None
    law_warmup: bool = Field(False, description="Load retrieval models at startup")

    # Upstream HTTP
    http_timeout_s: float = Field(10.0, gt=0, le=60)
    http_connect_timeout_s: float = Field(5.0, gt=0, le=30)
    http_retries: int = Field(3, ge=1, le=6, description="Attempts per upstream request")
    offline: bool = Field(False, description="Serve bundled snapshots only, no network")

    # Cache
    redis_url: str | None = Field(None, description="redis://…; in-process cache if unset")
    cache_prefix: str = "kzmcp:"
    rates_ttl_s: int = Field(3600, description="Today's and tomorrow's rates")
    rates_history_ttl_s: int = Field(30 * 86400, description="Rates of past days")
    company_ttl_s: int = 86400
    stale_ttl_s: int = Field(7 * 86400, description="Last good copy kept for outages")

    # Streamable HTTP transport (stateless)
    host: str = "127.0.0.1"
    port: int = Field(8000, ge=1, le=65535)
    http_path: str = Field("/mcp", pattern=r"^/[A-Za-z0-9/_-]*$")
    max_request_bytes: int = Field(
        64 * 1024, ge=1024, le=4 * 1024 * 1024, description="Largest accepted JSON-RPC body"
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        description="Host header allow-list (DNS rebinding protection), e.g. mcp.example.kz:*; "
        "localhost binds get a safe default",
    )

    # Authorization (HTTP only): OAuth 2.1 resource server
    auth_mode: Literal["none", "static", "jwt"] = Field(
        "none", description="none: open; static: shared bearer tokens (dev); jwt: JWKS-verified"
    )
    resource_server_url: HttpUrlStr | None = Field(
        None, description="Public URL of the MCP endpoint; the RFC 8707 audience of tokens"
    )
    auth_issuer_url: HttpUrlStr | None = Field(
        None, description="Authorization server advertised in protected-resource metadata"
    )
    auth_jwks_url: HttpUrlStr | None = Field(None, description="JWKS of the issuer (jwt mode)")
    auth_audience: str | None = Field(None, description="Expected `aud`; resource URL if unset")
    auth_algorithms: list[str] = Field(default_factory=lambda: ["RS256", "ES256"])
    auth_required_scopes: list[str] = Field(default_factory=list)
    auth_static_tokens: dict[str, SecretStr] = Field(
        default_factory=dict,
        description='static mode: {"client_id": "token"} as JSON; at least 32 characters each',
    )

    # Rate limiting (HTTP only), per client: bearer token or, without one, remote address
    rate_limit_per_minute: int = Field(120, ge=0, description="0 disables rate limiting")

    @model_validator(mode="after")
    def _check_auth(self) -> Settings:
        if self.auth_mode == "none":
            return self
        if self.resource_server_url is None:
            raise ValueError("auth requires KZ_MCP_RESOURCE_SERVER_URL")
        if self.auth_mode == "jwt" and (self.auth_issuer_url is None or self.auth_jwks_url is None):
            raise ValueError("jwt auth requires KZ_MCP_AUTH_ISSUER_URL and KZ_MCP_AUTH_JWKS_URL")
        if self.auth_mode == "static":
            if not self.auth_static_tokens:
                raise ValueError("static auth requires KZ_MCP_AUTH_STATIC_TOKENS")
            if any(len(t.get_secret_value()) < 32 for t in self.auth_static_tokens.values()):
                raise ValueError("static tokens must be at least 32 characters")
        return self
