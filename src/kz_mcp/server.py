"""Server assembly: tools, resources and prompts on one `MCPServer`."""

from __future__ import annotations

from typing import Any

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from pydantic import ConfigDict

from kz_mcp import __version__, prompts, resources
from kz_mcp.retrieval import LawRetriever, build_retriever
from kz_mcp.services import Services
from kz_mcp.settings import Settings
from kz_mcp.tools import company, law, rates

INSTRUCTIONS = """\
Tools over Kazakhstan public data. Legislation: search_law finds articles of the
Constitution and the Civil, Labour, Tax, Criminal and Administrative Offences codes in
Russian (ru) or Kazakh (kk); get_law_article returns the full current text. Always cite
articles by citation_id and url, answer only from returned text, and say when the
retrieved articles do not answer the question. exchange_rates gives official National
Bank rates; company_by_bin looks up a legal entity by BIN. Results from external sources
carry `source.status`: mention it when the data is a stale or snapshot copy. Nothing here
is legal advice."""


def harden_input_schemas(server: MCPServer) -> None:
    """Reject unknown tool arguments (the SDK ignores them by default) and advertise it
    with `additionalProperties: false`, so schemas are strict on both sides."""
    for tool in server._tool_manager.list_tools():
        base: Any = tool.fn_metadata.arg_model
        strict = type(
            base.__name__,
            (base,),
            {
                "model_config": ConfigDict(extra="forbid", arbitrary_types_allowed=True),
                "__module__": base.__module__,
            },
        )
        tool.fn_metadata.arg_model = strict
        tool.parameters["additionalProperties"] = False


def auth_settings(settings: Settings) -> AuthSettings:
    if settings.resource_server_url is None:
        raise ValueError("auth requires resource_server_url")
    return AuthSettings(
        issuer_url=settings.auth_issuer_url or settings.resource_server_url,
        resource_server_url=settings.resource_server_url,
        required_scopes=settings.auth_required_scopes or None,
        # The JWT verifier checks `aud` itself; static tokens are not bound to a resource.
        validate_token_resource=False,
    )


def build_server(
    settings: Settings | None = None,
    retriever: LawRetriever | None = None,
    services: Services | None = None,
    token_verifier: TokenVerifier | None = None,
) -> MCPServer:
    """Assemble the server. `token_verifier` (HTTP only) turns on bearer authentication."""
    settings = settings or Settings()
    retriever = retriever or build_retriever(settings)
    svc = services or Services(settings)
    server = MCPServer(
        name="kz-mcp",
        title="Kazakhstan public data",
        description="Legislation, exchange rates and registry data of the Republic of Kazakhstan",
        instructions=INSTRUCTIONS,
        version=__version__,
        website_url="https://github.com/AlidarXD/kz-mcp",
        log_level=settings.log_level,
        lifespan=lambda _app: svc.lifespan(),
        token_verifier=token_verifier,
        auth=auth_settings(settings) if token_verifier else None,
    )
    law.register(server, retriever)
    rates.register(server, svc)
    company.register(server, svc)
    resources.register(server, retriever)
    prompts.register(server)
    harden_input_schemas(server)
    return server
