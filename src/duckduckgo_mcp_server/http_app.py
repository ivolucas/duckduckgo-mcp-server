"""ASGI app that serves the SSE and/or Streamable HTTP transports."""
from duckduckgo_mcp_server.config import SSE_PATH, STREAMABLE_HTTP_PATH


def build_http_app(mcp, transports, host, transport_security):
    """Combine the SSE and Streamable HTTP apps for the requested transports."""
    from starlette.applications import Starlette
    from starlette.middleware.cors import CORSMiddleware
    from starlette.routing import BaseRoute, Route

    # SSE and Streamable HTTP app setup
    sse_app = mcp.sse_app(
        host=host, sse_path=SSE_PATH, transport_security=transport_security
    )
    http_app = mcp.streamable_http_app(
        host=host,
        streamable_http_path=STREAMABLE_HTTP_PATH,
        transport_security=transport_security,
    )

    # Create combined routes with proper deduplication
    combined_routes: list[BaseRoute] = []
    added_routes: set[tuple[str, tuple[str, ...]]] = set()

    def _route_key(route: Route) -> tuple[str, tuple[str, ...]]:
        methods = tuple(sorted(route.methods or ["GET"]))
        return (route.path, methods)

    for app_routes in [
        sse_app.routes if "sse" in transports else [],
        http_app.routes if "streamable-http" in transports else [],
    ]:
        for route in app_routes:
            if isinstance(route, Route):
                key = _route_key(route)
                if key not in added_routes:
                    combined_routes.append(route)
                    added_routes.add(key)
            else:
                combined_routes.append(route)

    # Combine lifespan contexts when both transports are active
    sse_lifespan = sse_app.router.lifespan_context
    http_lifespan = http_app.router.lifespan_context

    if "streamable-http" in transports and "sse" in transports:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _combined_lifespan(app):
            async with sse_lifespan(app):
                async with http_lifespan(app):
                    yield

        lifespan = _combined_lifespan
    elif "streamable-http" in transports:
        lifespan = http_lifespan
    else:
        lifespan = sse_lifespan

    app = Starlette(routes=combined_routes, lifespan=lifespan)

    # Add CORS middleware for browser-based MCP clients
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )

    return app
