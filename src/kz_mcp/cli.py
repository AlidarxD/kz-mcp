"""`kz-mcp` command line entry point."""

from __future__ import annotations

import argparse
import logging
import sys

from kz_mcp import __version__


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kz-mcp", description=__doc__)
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="stdio for local clients; http for stateless Streamable HTTP",
    )
    parser.add_argument("--host", help="HTTP bind address (default KZ_MCP_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP port (default KZ_MCP_PORT or 8000)")
    parser.add_argument("--version", action="version", version=f"kz-mcp {__version__}")
    args = parser.parse_args(argv)

    from kz_mcp.settings import Settings

    overrides = {k: v for k, v in {"host": args.host, "port": args.port}.items() if v is not None}
    settings = Settings(**overrides)
    # stdout carries the protocol in stdio mode: logs go to stderr only.
    logging.basicConfig(
        level=settings.log_level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.transport == "stdio":
        from kz_mcp.server import build_server

        build_server(settings).run("stdio")
        return

    import uvicorn

    from kz_mcp.http_app import build_http_app

    uvicorn.run(
        build_http_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
        server_header=False,
    )
