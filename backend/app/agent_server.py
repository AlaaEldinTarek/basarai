"""Stateless Streamable HTTP transport. Request identity never spans calls."""

import json
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import settings
from app.services import agent_reads, brands, connections
from app.services.errors import NotFoundError, ServiceError

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
PERMISSIONS = {
    "list_brands": "brands:read",
    "get_brand": "brands:read",
    "list_generation_options": "brands:read",
    "list_generations": "generations:read",
    "get_generation": "generations:read",
}


def failure(code, message, retryable=False):
    body = {"code": code, "message": message, "retryable": retryable}
    return CallToolResult(
        isError=True,
        structuredContent=body,
        content=[TextContent(type="text", text=message)],
    )


async def invoke(ctx, name, handler, **kwargs):
    conn = ctx.request_context.request.state.agent
    if PERMISSIONS[name] not in conn["scopes"]:
        return failure("INSUFFICIENT_SCOPE", "Permission required")
    try:
        data = await run_in_threadpool(handler, conn["user_id"], **kwargs)
        body = jsonable_encoder(data)
        content = [TextContent(type="text", text=json.dumps(body, ensure_ascii=False))]
        if kwargs.get("include_preview"):
            images = await run_in_threadpool(
                lambda: list(agent_reads.previews(kwargs["brand_id"], body))
            )
            for identifier, data in images:
                content.extend(
                    [
                        TextContent(type="text", text="Preview " + identifier),
                        ImageContent(type="image", mimeType="image/jpeg", data=data),
                    ]
                )
        return CallToolResult(structuredContent=body, content=content)
    except NotFoundError:
        return failure("NOT_FOUND", "Not found")
    except ServiceError as e:
        return failure(e.code, e.message, e.status_code >= 500)
    except (ValueError, TypeError):
        return failure("VALIDATION_ERROR", "Invalid arguments")
    except Exception:
        return failure("SERVICE_UNAVAILABLE", "Service unavailable", True)


def register(server):
    @server.tool(annotations=READ)
    async def list_brands(ctx: Context) -> CallToolResult:
        """List your Brands with Agent Access enabled."""

        def read(user):
            return {"brands": brands.list_brands(user, for_agent=True)}

        return await invoke(ctx, "list_brands", read)

    @server.tool(annotations=READ)
    async def get_brand(ctx: Context, brand_id: UUID) -> CallToolResult:
        """Read a Brand and its Brand Kit."""
        return await invoke(ctx, "get_brand", agent_reads.brand, brand_id=brand_id)

    @server.tool(annotations=READ)
    async def list_generation_options(ctx: Context, brand_id: UUID) -> CallToolResult:
        """Discover providers, platform presets, logo modes and generation availability."""
        return await invoke(
            ctx, "list_generation_options", agent_reads.options, brand_id=brand_id
        )

    @server.tool(annotations=READ)
    async def list_generations(
        ctx: Context,
        brand_id: UUID,
        provider: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        include_preview: bool = False,
    ) -> CallToolResult:
        """List finished Generations. Optionally include up to four JPEG previews."""
        return await invoke(
            ctx,
            "list_generations",
            agent_reads.history,
            brand_id=brand_id,
            provider=provider,
            status=status,
            cursor=cursor,
            include_preview=include_preview,
        )

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, idempotentHint=True, openWorldHint=False
        )
    )
    async def get_generation(
        ctx: Context, brand_id: UUID, generation_id: UUID, include_preview: bool = True
    ) -> CallToolResult:
        """Get a Generation with a fresh signed link and an optional JPEG preview."""
        return await invoke(
            ctx,
            "get_generation",
            agent_reads.detail,
            brand_id=brand_id,
            generation_id=generation_id,
            include_preview=include_preview,
        )


class Endpoint:
    def __init__(self, server):
        self.server = server

    async def __call__(self, scope, receive, send):
        req = Request(scope, receive)
        resource = settings.MCP_RESOURCE_URL
        metadata = (
            resource.removesuffix("/mcp") + "/.well-known/oauth-protected-resource/mcp"
        )

        async def reject(status, code, required=None):
            headers = {}
            if status in (401, 403):
                challenge = f'Bearer resource_metadata="{metadata}", error="{code}"'
                if required:
                    challenge += f', scope="{required}"'
                headers["WWW-Authenticate"] = challenge
            await JSONResponse({"error": code}, status_code=status, headers=headers)(
                scope, receive, send
            )

        if req.headers.get("origin") not in (None, resource.removesuffix("/mcp")):
            return await reject(403, "invalid_origin")
        scheme, _, token = req.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return await reject(401, "invalid_token")
        try:
            conn = await connections.authenticate(token)
        except connections.Unavailable:
            return await reject(503, "temporarily_unavailable")
        if not conn:
            return await reject(401, "invalid_token")
        req.state.agent = conn
        if req.method == "POST":
            body = bytearray()
            async for chunk in req.stream():
                if len(body) + len(chunk) > 1024 * 1024:
                    return await reject(413, "request_too_large")
                body.extend(chunk)
            try:
                message = json.loads(body)
            except (ValueError, RecursionError):
                message = None
            if isinstance(message, dict) and message.get("method") == "initialize":
                params = message.get("params")
                if isinstance(params, dict):
                    try:
                        await run_in_threadpool(
                            connections.identify, conn, params.get("clientInfo")
                        )
                    except Exception:
                        return await reject(503, "temporarily_unavailable")
            if isinstance(message, dict) and message.get("method") == "tools/call":
                params = message.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                required = PERMISSIONS.get(name) if isinstance(name, str) else None
                if required and required not in conn["scopes"]:
                    return await reject(403, "insufficient_scope", required)
            sent = False

            async def replay():
                nonlocal sent
                if sent:
                    return await receive()
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await self.server.session_manager.handle_request(scope, replay, send)
        return await self.server.session_manager.handle_request(scope, receive, send)


def install(app: FastAPI):
    app.include_router(connections.router)
    if not settings.MCP_ENABLED:
        return
    resource = settings.MCP_RESOURCE_URL
    server = FastMCP(
        "Basar",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(resource).netloc, "127.0.0.1:8000"],
            allowed_origins=[resource.removesuffix("/mcp")],
        ),
    )
    register(server)
    server.streamable_http_app()
    app.state.mcp = server
    app.router.routes.append(
        Route("/mcp", Endpoint(server), methods=["GET", "POST", "DELETE"])
    )

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/mcp")
    def metadata():
        return {
            "resource": resource,
            "authorization_servers": [settings.CLERK_ISSUER.rstrip("/")],
            "scopes_supported": list(connections.SCOPES),
            "bearer_methods_supported": ["header"],
        }
