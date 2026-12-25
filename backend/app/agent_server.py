"""Stateless Streamable HTTP transport. Request identity never spans calls."""

import json
import logging
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import ValidationError as InputError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import settings
from app.models.generation import LogoModeEnum, PlatformPresetEnum, ProviderEnum
from app.routers import agent_connections
from app.services import agent_generations, agent_reads, brands, connections
from app.services.errors import NotFoundError, ServiceError

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
PERMISSIONS = {
    "generate_image": "generations:write",
    "list_brands": "brands:read",
    "get_brand": "brands:read",
    "list_generation_options": "brands:read",
    "list_generations": "generations:read",
    "get_generation": "generations:read",
}


def failure(code, message, retryable=False, *, include_details=False, **extra):
    body = {"code": code, "message": message, "retryable": retryable, **extra}
    content = [TextContent(type="text", text=message)]
    if include_details:
        content.append(TextContent(type="text", text=json.dumps(body, ensure_ascii=False)))
    return CallToolResult(
        isError=True,
        structuredContent=body,
        content=content,
    )


async def invoke(ctx, name, handler, **kwargs):
    started = monotonic()
    conn = ctx.request_context.request.state.agent
    request_id = str(uuid4())
    result = await execute_tool(ctx, name, handler, request_id=request_id, **kwargs)
    if result.isError and result.structuredContent is not None:
        result.structuredContent["request_id"] = request_id
        result.content.append(TextContent(type="text", text="Request ID " + request_id))
    data = result.structuredContent or {}
    logging.getLogger(__name__).info(
        json.dumps(
            {
                "event": "mcp.tool_call",
                "request_id": request_id,
                "tool": name,
                "connection_id": conn["id"],
                "user_id": conn["user_id"],
                "client_name": conn.get("client_name"),
                "brand_id": str(kwargs["brand_id"]) if "brand_id" in kwargs else None,
                "generation_id": data.get("generation_id") or data.get("id"),
                "source": "mcp",
                "idempotency_replay": data.get("idempotency_replay", False),
                "outcome": data.get("code") or data.get("status") or "ok",
                "latency_ms": round((monotonic() - started) * 1000),
            }
        )
    )
    return result


async def execute_tool(ctx, name, handler, request_id, **kwargs):
    conn = ctx.request_context.request.state.agent
    if PERMISSIONS[name] not in conn["scopes"]:
        return failure("INSUFFICIENT_SCOPE", "Permission required")
    try:
        if name == "generate_image":
            data = await handler(conn, **kwargs)
        else:
            data = await run_in_threadpool(handler, conn["user_id"], **kwargs)
        body = jsonable_encoder(data)
        provider_rate_limited = body.pop("provider_rate_limited", False)
        if body.get("error_code") == "PROVIDER_OUTCOME_UNKNOWN":
            message = "Your provider may have charged you. Ask before starting a new paid attempt."
            if provider_rate_limited and body.get("error_message"):
                message = body["error_message"]
            if name != "generate_image":
                # A read: keep the authorized Generation (prompt, settings,
                # lineage) so it can be reused, with the charge warning beside it.
                body.update(
                    warning_code="PROVIDER_OUTCOME_UNKNOWN",
                    warning=message,
                    requires_user_confirmation=True,
                )
                return CallToolResult(
                    structuredContent=body,
                    content=[
                        TextContent(type="text", text=message),
                        TextContent(type="text", text=json.dumps(body, ensure_ascii=False)),
                    ],
                )
            return failure(
                "PROVIDER_OUTCOME_UNKNOWN",
                message,
                include_details=provider_rate_limited,
                requires_user_confirmation=True,
                provider_request_id=body.get("provider_request_id"),
                generation_id=body["id"],
                idempotency_replay=body.get("idempotency_replay", False),
            )
        if name == "generate_image" and body.get("status") == "failed":
            return failure(
                body.get("error_code") or "GENERATION_FAILED",
                body["error_message"]
                if body.get("error_code") in {"CANCELLED_BEFORE_DISPATCH", "PROVIDER_RATE_LIMITED"}
                else "Generation failed.",
                include_details=body.get("error_code") == "PROVIDER_RATE_LIMITED",
                idempotency_replay=body.get("idempotency_replay", False),
                generation_id=body["id"],
            )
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
    except agent_generations.RateLimited as e:
        return failure(
            e.code, e.message, True, retry_after_seconds=e.retry_after_seconds
        )
    except ServiceError as e:
        # A Charge Confirmation's link must reach agents that only read text.
        return failure(
            e.code,
            e.message,
            e.status_code >= 500 or e.code == "CONFIRMATION_REQUIRED",
            include_details=bool(e.details),
            **e.details,
        )
    except InputError:
        return failure("VALIDATION_ERROR", "Invalid arguments")
    except Exception as exc:
        logging.getLogger(__name__).error(
            "mcp.tool_error request_id=%s type=%s", request_id, type(exc).__name__
        )
        return failure("INTERNAL_ERROR", "Unexpected tool error")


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
            ctx,
            "list_generation_options",
            agent_reads.options,
            brand_id=brand_id,
            connection=ctx.request_context.request.state.agent,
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

    if settings.MCP_GENERATION_ENABLED:

        @server.tool(
            annotations=ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=True,
            )
        )
        async def generate_image(
            ctx: Context,
            brand_id: UUID,
            idempotency_key: str,
            prompt: str | None = None,
            provider: ProviderEnum | None = None,
            platform_preset: PlatformPresetEnum | None = None,
            logo_mode: LogoModeEnum | None = None,
            include_preview: bool = True,
            based_on_generation_id: UUID | None = None,
            kind: Literal["reuse", "variation", "edit"] | None = None,
        ) -> CallToolResult:
            """May charge your OpenAI or Google account. Reuse the same key on retry, with the same arguments. Keys persist for 30 days after completion. Ask before retrying an uncertain charge. On CONFIRMATION_REQUIRED, send the user the confirmation_url and retry with the same key after they approve. A new image needs prompt, provider and platform_preset (logo_mode defaults to none). To build on an earlier Generation of the same Brand, pass its id as based_on_generation_id with a kind (default "reuse"). Any of provider, platform_preset and logo_mode you omit are copied from it, and the ones you pass replace them. kind "reuse" also copies its prompt; reusing an uncertain charge always needs the user's confirmation. kind "variation" and "edit" send its image to the provider and need a succeeded Generation with variation_and_edit_available, or fail with SOURCE_IMAGE_UNAVAILABLE. An edit needs prompt: the instruction for changing the image. A variation uses a fixed instruction, and prompt is an optional note added to it."""
            return await invoke(
                ctx,
                "generate_image",
                agent_generations.enqueue,
                brand_id=brand_id,
                idempotency_key=idempotency_key,
                prompt=prompt,
                provider=provider,
                platform_preset=platform_preset,
                logo_mode=logo_mode,
                include_preview=include_preview,
                based_on_generation_id=based_on_generation_id,
                kind=kind,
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
                            connections.record_client_version,
                            conn,
                            params.get("clientInfo"),
                        )
                    except Exception:
                        return await reject(503, "temporarily_unavailable")
            if isinstance(message, dict) and message.get("method") == "tools/call":
                params = message.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                required = PERMISSIONS.get(name) if isinstance(name, str) else None
                if required and required not in conn["scopes"]:
                    return await reject(403, "insufficient_scope", required)
                if (
                    name == "generate_image"
                    and "generations:read" not in conn["scopes"]
                ):
                    return await reject(
                        403, "insufficient_scope", "generations:read generations:write"
                    )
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
    app.include_router(agent_connections.router)
    if not settings.MCP_ENABLED:
        return
    resource = settings.MCP_RESOURCE_URL
    server = FastMCP(
        "Basar",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(resource).netloc, f"127.0.0.1:{settings.PORT}"],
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
