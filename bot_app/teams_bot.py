"""Lightweight custom Teams Bot backend (Scheme A) for ACL-trimmed RAG + inline images.

Architecture:
    Teams -> Azure Bot Service -> POST /api/messages (this service)
      1. Extract user question + delegated Entra user token (fail closed if missing)
      2. Retrieve ACL-trimmed chunks (including `imagePath`) from Azure AI Search / Foundry KB
      3. Generate grounded text response strictly from authorized chunks
      4. Resolve `imagePath` from private Blob Knowledge Store via Managed Identity
      5. Return Teams Bot Activity with text + Adaptive Card inline image attachments

Run locally:
    PYTHONPATH=. uvicorn bot_app.teams_bot:app --host 127.0.0.1 --port 8780
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any, Dict, List, Literal, Optional, Protocol, Sequence

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
import httpx
from pydantic import BaseModel, Field

from bot_app.graph_extractor import (
    DEFAULT_EPHEMERAL_TTL_SECONDS,
    DocumentFetcher,
    EphemeralImageCache,
    ExtractedImage,
    GraphSharePointFetcher,
    build_copilot_studio_adaptive_card,
    extract_images_from_document,
)
from bot_app.image_resolver import (
    AuthorizedChunk,
    AzureBlobImageStore,
    DEFAULT_MAX_IMAGES_PER_REPLY,
    ImageStore,
    LocalDirectoryImageStore,
    build_teams_image_attachments,
    resolve_authorized_images,
)

DEFAULT_SEARCH_ENDPOINT = os.environ.get(
    "SEARCH_ENDPOINT", "https://search-service-ypy2.search.windows.net"
)
DEFAULT_KB_NAME = os.environ.get("KB_NAME", "teams-acl-demo-sp-native-kb")
DEFAULT_SEARCH_API_VERSION = os.environ.get("SEARCH_API_VERSION", "2026-10-01")
DEFAULT_STORAGE_ACCOUNT = os.environ.get("IMAGE_STORAGE_ACCOUNT", "strorageypytest")
DEFAULT_STORAGE_CONTAINER = os.environ.get("IMAGE_STORAGE_CONTAINER", "native-prod-images")
DEFAULT_FOUNDRY_OPENAI_ENDPOINT = os.environ.get(
    "FOUNDRY_OPENAI_ENDPOINT", "https://admin-3283-resource.openai.azure.com"
)
DEFAULT_CHAT_DEPLOYMENT = os.environ.get("CHAT_DEPLOYMENT", "gpt-4.1-mini")

NO_ACCESS_MESSAGE = (
    "I could not find any documents you are authorized to access that answer this question."
)
MISSING_USER_TOKEN_MESSAGE = (
    "Sign-in is required to verify your SharePoint permissions before searching enterprise files."
)


class Retriever(Protocol):
    def retrieve(self, question: str, user_token: str, top_k: int = 5) -> List[AuthorizedChunk]:
        ...


class AnswerGenerator(Protocol):
    def generate(self, question: str, chunks: Sequence[AuthorizedChunk]) -> str:
        ...


class FoundryKbRetriever:
    """Calls Azure AI Search Knowledge Base `/retrieve` with delegated user ACL token."""

    def __init__(
        self,
        search_endpoint: str = DEFAULT_SEARCH_ENDPOINT,
        kb_name: str = DEFAULT_KB_NAME,
        api_version: str = DEFAULT_SEARCH_API_VERSION,
        service_token_provider: Optional[Any] = None,
        timeout_seconds: float = 20.0,
    ):
        self.search_endpoint = search_endpoint.rstrip("/")
        self.kb_name = kb_name
        self.api_version = api_version
        self._service_token_provider = service_token_provider
        self.timeout_seconds = timeout_seconds

    def _service_bearer(self) -> str:
        if self._service_token_provider is not None:
            return self._service_token_provider()
        from azure.identity import DefaultAzureCredential
        return DefaultAzureCredential().get_token("https://search.azure.com/.default").token

    def retrieve(self, question: str, user_token: str, top_k: int = 5) -> List[AuthorizedChunk]:
        if not user_token or not user_token.strip():
            raise PermissionError("Delegated user token is required for ACL-trimmed retrieval")

        url = (
            f"{self.search_endpoint}/knowledgebases('{self.kb_name}')/retrieve"
            f"?api-version={self.api_version}"
        )
        headers = {
            "Authorization": f"Bearer {self._service_bearer()}",
            "x-ms-query-source-authorization": f"Bearer {user_token.strip()}",
            "Content-Type": "application/json",
        }
        payload = {
            "intents": [{"type": "semantic", "search": question}],
            "retrievalReasoningEffort": {"kind": "minimal"},
            "includeActivity": False,
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()

        chunks: List[AuthorizedChunk] = []
        for ref in body.get("references", [])[:top_k]:
            source = ref.get("sourceData") or {}
            chunks.append(
                AuthorizedChunk(
                    chunk_id=str(ref.get("docKey") or source.get("id") or ""),
                    content=str(source.get("content") or ""),
                    document_name=str(source.get("metadata_spo_item_name") or "Unknown document"),
                    source_url=str(source.get("sourceUrl") or ""),
                    image_path=str(source.get("imagePath") or ""),
                    page_number_from=source.get("pageNumberFrom"),
                    page_number_to=source.get("pageNumberTo"),
                    reranker_score=ref.get("rerankerScore"),
                )
            )
        return chunks


class ExtractiveFallbackAnswerGenerator:
    """Deterministic grounded answer builder used when no LLM endpoint is configured."""

    def generate(self, question: str, chunks: Sequence[AuthorizedChunk]) -> str:
        if not chunks:
            return NO_ACCESS_MESSAGE
        lines = ["Based on the documents you are authorized to access:"]
        for idx, chunk in enumerate(chunks[:3], start=1):
            snippet = " ".join(chunk.content.split())[:260]
            lines.append(f"[{idx}] {chunk.document_name}: {snippet}")
        return "\n".join(lines)


class FoundryChatAnswerGenerator:
    """Generates grounded answers via Azure OpenAI / Foundry using Entra Managed Identity."""

    def __init__(
        self,
        openai_endpoint: str = DEFAULT_FOUNDRY_OPENAI_ENDPOINT,
        deployment: str = DEFAULT_CHAT_DEPLOYMENT,
        api_version: str = "2024-10-21",
        timeout_seconds: float = 30.0,
    ):
        self.openai_endpoint = openai_endpoint.rstrip("/")
        self.deployment = deployment
        self.api_version = api_version
        self.timeout_seconds = timeout_seconds

    def generate(self, question: str, chunks: Sequence[AuthorizedChunk]) -> str:
        if not chunks:
            return NO_ACCESS_MESSAGE
        from azure.identity import DefaultAzureCredential

        token = DefaultAzureCredential().get_token("https://cognitiveservices.azure.com/.default").token
        context_blocks = []
        for idx, chunk in enumerate(chunks, start=1):
            context_blocks.append(
                f"[{idx}] File: {chunk.document_name}\n"
                f"URL: {chunk.source_url}\n"
                f"Content:\n{chunk.content}"
            )
        url = (
            f"{self.openai_endpoint}/openai/deployments/{self.deployment}"
            f"/chat/completions?api-version={self.api_version}"
        )
        body = {
            "temperature": 0.1,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Answer strictly using the provided authorized document excerpts. "
                        "Cite source document names. If the excerpts do not contain the answer, "
                        "say you do not have authorized information to answer."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Question: {question}\n\nAuthorized excerpts:\n"
                    + "\n\n---\n\n".join(context_blocks),
                },
            ],
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=body,
            )
        resp.raise_for_status()
        choices = resp.json().get("choices") or []
        if not choices:
            return NO_ACCESS_MESSAGE
        return str(choices[0].get("message", {}).get("content") or NO_ACCESS_MESSAGE)


@dataclass
class BotDependencies:
    retriever: Retriever
    answer_generator: AnswerGenerator
    image_store: ImageStore
    max_images: int = DEFAULT_MAX_IMAGES_PER_REPLY
    document_fetcher: DocumentFetcher = field(default_factory=GraphSharePointFetcher)
    image_cache: EphemeralImageCache = field(
        default_factory=lambda: EphemeralImageCache(
            ttl_seconds=int(os.environ.get("EPHEMERAL_IMAGE_TTL_SECONDS", str(DEFAULT_EPHEMERAL_TTL_SECONDS)))
        )
    )


class ExtractDocumentImagesRequest(BaseModel):
    sourceUrl: str = Field(..., description="SharePoint HTTPS URL of the authorized document or image.")
    queryHint: str = Field(
        default="",
        description="Optional user question or matched chunk text used to locate the most relevant figure or page.",
    )
    pageNumber: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional 1-based page or slide number to prioritize.",
    )
    maxImages: int = Field(default=3, ge=1, le=5, description="Maximum number of images to return.")
    pdfMode: Literal["auto", "embedded", "render_page"] = Field(
        default="auto",
        description="PDF extraction mode: auto (embedded images or page render fallback), embedded, or render_page.",
    )


class SearchAndExtractImagesRequest(BaseModel):
    question: str = Field(..., min_length=1, description="User question to run against ACL-trimmed Foundry KB.")
    topK: int = Field(default=5, ge=1, le=10, description="Number of authorized chunks to retrieve.")
    maxImages: int = Field(default=3, ge=1, le=5, description="Maximum number of images to return.")
    pdfMode: Literal["auto", "embedded", "render_page"] = Field(default="auto")


class TeamsActivity(BaseModel):
    type: str = "message"
    id: Optional[str] = None
    text: str = ""
    serviceUrl: Optional[str] = None
    conversation: Optional[Dict[str, Any]] = None
    from_: Optional[Dict[str, Any]] = Field(default=None, alias="from")
    channelData: Optional[Dict[str, Any]] = None
    value: Optional[Dict[str, Any]] = None

    model_config = {"populate_by_name": True}


class PreviewRequest(BaseModel):
    question: str
    user_token: str = ""
    top_k: int = Field(default=5, ge=1, le=20)


def _extract_delegated_user_token(
    activity: TeamsActivity,
    header_token: Optional[str] = None,
) -> Optional[str]:
    """Extract the signed-in user's delegated token from header or Teams SSO payload."""
    if header_token:
        raw = header_token.strip()
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        if raw:
            return raw
    if isinstance(activity.value, dict):
        token = activity.value.get("token")
        if isinstance(token, str) and token.strip():
            return token.strip()
    if isinstance(activity.channelData, dict):
        token = activity.channelData.get("userAccessToken")
        if isinstance(token, str) and token.strip():
            return token.strip()
    return None


def _default_dependencies() -> BotDependencies:
    local_dir = os.environ.get("LOCAL_IMAGE_STORE_DIR")
    if local_dir:
        store: ImageStore = LocalDirectoryImageStore(local_dir)
    else:
        store = AzureBlobImageStore(
            account_name=DEFAULT_STORAGE_ACCOUNT,
            container_name=DEFAULT_STORAGE_CONTAINER,
        )
    generator: AnswerGenerator = (
        FoundryChatAnswerGenerator()
        if os.environ.get("USE_LIVE_FOUNDRY_CHAT", "").lower() in ("1", "true", "yes")
        else ExtractiveFallbackAnswerGenerator()
    )
    return BotDependencies(
        retriever=FoundryKbRetriever(),
        answer_generator=generator,
        image_store=store,
    )


def build_reply_activity(
    question: str,
    user_token: Optional[str],
    deps: BotDependencies,
    *,
    top_k: int = 5,
    reply_to_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute ACL-trimmed retrieval, answer generation, and private image attachment assembly."""
    if not user_token:
        return {
            "type": "message",
            "replyToId": reply_to_id,
            "text": MISSING_USER_TOKEN_MESSAGE,
            "attachments": [],
            "aclStatus": "unauthenticated-fail-closed",
        }

    chunks = deps.retriever.retrieve(question, user_token, top_k=top_k)
    if not chunks:
        return {
            "type": "message",
            "replyToId": reply_to_id,
            "text": NO_ACCESS_MESSAGE,
            "attachments": [],
            "aclStatus": "authorized-0-hits",
            "references": [],
        }

    answer_text = deps.answer_generator.generate(question, chunks)
    images = resolve_authorized_images(chunks, deps.image_store, max_images=deps.max_images)
    attachments = build_teams_image_attachments(images)

    return {
        "type": "message",
        "replyToId": reply_to_id,
        "text": answer_text,
        "attachments": attachments,
        "aclStatus": "authorized",
        "references": [
            {
                "documentName": c.document_name,
                "sourceUrl": c.source_url,
                "imagePath": c.image_path,
                "pageNumberFrom": c.page_number_from,
                "pageNumberTo": c.page_number_to,
            }
            for c in chunks
        ],
    }


def _extract_bearer_header(
    authorization: Optional[str] = None,
    x_ms_user_token: Optional[str] = None,
) -> Optional[str]:
    """Extract delegated end-user token from Authorization or x-ms-user-token header."""
    for candidate in (x_ms_user_token, authorization):
        if not candidate:
            continue
        raw = candidate.strip()
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        if raw:
            return raw
    return None


def _public_base_url(request: Request) -> str:
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _cache_extracted_images(
    extracted: Sequence[ExtractedImage],
    cache: EphemeralImageCache,
    base_url: str,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for idx, img in enumerate(extracted, start=1):
        image_id, exp, sig = cache.put(img)
        items.append({
            "index": idx,
            "imageUrl": f"{base_url}/api/images/{image_id}?exp={exp}&sig={sig}",
            "contentType": img.content_type,
            "label": img.label,
            "documentName": img.document_name,
            "sourceUrl": img.source_url,
            "pageNumber": img.page_number,
            "width": img.width,
            "height": img.height,
            "sizeBytes": len(img.data),
            "extractionMethod": img.extraction_method,
        })
    return items


def build_copilot_studio_swagger(host: str) -> Dict[str, Any]:
    """Return a Power Platform / Copilot Studio compatible OpenAPI 2.0 (Swagger) definition."""
    return {
        "swagger": "2.0",
        "info": {
            "title": "SharePoint ACL Image Extractor Tool for Copilot Studio",
            "description": (
                "Fetches SharePoint documents on behalf of the signed-in Teams user via Microsoft Graph "
                "(enforcing live SharePoint ACL), extracts embedded images from DOCX/PPTX/XLSX/PDF or "
                "standalone image files in memory, and returns short-lived signed image URLs + Adaptive Card."
            ),
            "version": "1.0.0",
        },
        "host": host,
        "basePath": "/",
        "schemes": ["https"],
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "securityDefinitions": {
            "oauth2_auth": {
                "type": "oauth2",
                "flow": "accessCode",
                "authorizationUrl": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                "tokenUrl": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                "scopes": {
                    "https://graph.microsoft.com/Files.Read.All": "Read SharePoint files on behalf of the signed-in user",
                    "https://graph.microsoft.com/Sites.Read.All": "Read SharePoint sites on behalf of the signed-in user",
                },
            }
        },
        "security": [{"oauth2_auth": ["https://graph.microsoft.com/Files.Read.All"]}],
        "paths": {
            "/api/tools/extract-document-images": {
                "post": {
                    "operationId": "ExtractDocumentImages",
                    "summary": "Extract authorized inline images from a SharePoint document",
                    "description": (
                        "Use when the user asks about a chart, diagram, screenshot, or visual inside a "
                        "SharePoint document (DOCX, PPTX, XLSX, PDF, PNG, JPG). Enforces live SharePoint ACL "
                        "using the signed-in user's delegated Microsoft Graph token."
                    ),
                    "parameters": [
                        {
                            "in": "body",
                            "name": "body",
                            "required": True,
                            "schema": {
                                "type": "object",
                                "required": ["sourceUrl"],
                                "properties": {
                                    "sourceUrl": {
                                        "type": "string",
                                        "description": "Full SharePoint HTTPS URL of the cited document.",
                                    },
                                    "queryHint": {
                                        "type": "string",
                                        "description": "User question or chunk excerpt to locate the most relevant figure.",
                                    },
                                    "pageNumber": {
                                        "type": "integer",
                                        "description": "Optional 1-based page or slide number.",
                                    },
                                    "maxImages": {
                                        "type": "integer",
                                        "default": 3,
                                        "description": "Maximum images to return (1-5).",
                                    },
                                    "pdfMode": {
                                        "type": "string",
                                        "enum": ["auto", "embedded", "render_page"],
                                        "default": "auto",
                                    },
                                },
                            },
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Extracted short-lived signed image URLs and ready-to-render Teams Adaptive Card.",
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "status": {"type": "string"},
                                    "documentName": {"type": "string"},
                                    "sourceUrl": {"type": "string"},
                                    "imageCount": {"type": "integer"},
                                    "expiresInSeconds": {"type": "integer"},
                                    "images": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "index": {"type": "integer"},
                                                "imageUrl": {"type": "string"},
                                                "contentType": {"type": "string"},
                                                "label": {"type": "string"},
                                                "documentName": {"type": "string"},
                                                "sourceUrl": {"type": "string"},
                                                "pageNumber": {"type": "integer"},
                                                "sizeBytes": {"type": "integer"},
                                            },
                                        },
                                    },
                                    "adaptiveCard": {"type": "object"},
                                },
                            },
                        },
                        "401": {"description": "Missing or invalid delegated user token."},
                        "403": {"description": "SharePoint ACL denied access for the signed-in user."},
                    },
                }
            }
        },
    }


def create_app(deps: Optional[BotDependencies] = None) -> FastAPI:
    app = FastAPI(
        title="Teams ACL RAG Bot & Copilot Studio Image Tool Backend",
        version="2.0.0",
    )
    app.state.deps = deps or _default_dependencies()

    @app.get("/health")
    def health() -> Dict[str, str]:
        return {"status": "ok", "mode": "copilot-studio-graph-image-tool"}

    @app.get("/copilot-studio/openapi.json")
    def copilot_studio_openapi(request: Request) -> Dict[str, Any]:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
        return build_copilot_studio_swagger(host)

    @app.post("/mcp")
    async def mcp_streamable_http(
        request: Request,
        authorization: Optional[str] = Header(default=None, alias="authorization"),
        x_ms_user_token: Optional[str] = Header(default=None, alias="x-ms-user-token"),
    ) -> Response:
        """Streamable HTTP MCP endpoint (JSON-RPC 2.0) for Copilot Studio MCP connector."""
        import json as _json

        try:
            payload = await request.json()
        except Exception:
            return Response(
                content=_json.dumps({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }),
                status_code=400,
                media_type="application/json",
            )

        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        # Notifications have no id and expect 202 Accepted with empty body
        if req_id is None and method.startswith("notifications/"):
            return Response(status_code=202)

        def _ok(result: Any) -> Response:
            return Response(
                content=_json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}),
                media_type="application/json",
            )

        def _err(code: int, message: str) -> Response:
            return Response(
                content=_json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": code, "message": message},
                }),
                media_type="application/json",
            )

        if method == "initialize":
            return _ok({
                "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "sharepoint-acl-image-extractor",
                    "version": "2.0.0",
                },
            })

        if method == "ping":
            return _ok({})

        if method == "tools/list":
            return _ok({
                "tools": [
                    {
                        "name": "extract_document_images",
                        "description": (
                            "Fetches a SharePoint document on behalf of the signed-in Teams user via "
                            "Microsoft Graph (enforcing live SharePoint ACL), extracts embedded images "
                            "from DOCX/PPTX/XLSX/PDF or standalone image files in memory, and returns "
                            "short-lived signed image URLs plus a ready-to-render Teams Adaptive Card."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "required": ["sourceUrl"],
                            "properties": {
                                "sourceUrl": {
                                    "type": "string",
                                    "description": "Full SharePoint HTTPS URL of the cited document or image.",
                                },
                                "queryHint": {
                                    "type": "string",
                                    "description": "User question or matched excerpt to locate the most relevant figure.",
                                },
                                "pageNumber": {
                                    "type": "integer",
                                    "description": "Optional 1-based page or slide number.",
                                },
                                "maxImages": {
                                    "type": "integer",
                                    "default": 3,
                                    "description": "Maximum number of images to return (1-5).",
                                },
                                "pdfMode": {
                                    "type": "string",
                                    "enum": ["auto", "embedded", "render_page"],
                                    "default": "auto",
                                },
                            },
                        },
                    }
                ]
            })

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}
            if tool_name != "extract_document_images":
                return _err(-32601, f"Unknown tool: {tool_name}")

            user_token = _extract_bearer_header(authorization, x_ms_user_token)
            if not user_token:
                return _ok({
                    "isError": True,
                    "content": [{"type": "text", "text": MISSING_USER_TOKEN_MESSAGE}],
                })

            try:
                tool_req = ExtractDocumentImagesRequest(**args)
                file_bytes, doc_name, content_type = app.state.deps.document_fetcher.fetch_document(
                    tool_req.sourceUrl, user_token
                )
            except PermissionError as exc:
                return _ok({"isError": True, "content": [{"type": "text", "text": str(exc)}]})
            except (FileNotFoundError, ValueError) as exc:
                return _ok({"isError": True, "content": [{"type": "text", "text": str(exc)}]})
            except Exception as exc:
                return _ok({"isError": True, "content": [{"type": "text", "text": f"Invalid arguments or fetch error: {exc}"}]})

            extracted = extract_images_from_document(
                file_bytes,
                doc_name,
                tool_req.sourceUrl,
                content_type=content_type,
                query_hint=tool_req.queryHint,
                page_number=tool_req.pageNumber,
                pdf_mode=tool_req.pdfMode,
                max_images=tool_req.maxImages,
            )
            base_url = _public_base_url(request)
            items = _cache_extracted_images(extracted, app.state.deps.image_cache, base_url)
            card = (
                build_copilot_studio_adaptive_card(items, title=f"Figures from {doc_name}")
                if items
                else None
            )
            result_obj = {
                "status": "ok" if items else "no-images-found",
                "documentName": doc_name,
                "sourceUrl": tool_req.sourceUrl,
                "imageCount": len(items),
                "expiresInSeconds": app.state.deps.image_cache.ttl_seconds,
                "images": items,
                "adaptiveCard": card,
            }
            return _ok({
                "content": [{"type": "text", "text": _json.dumps(result_obj, ensure_ascii=False)}],
                "structuredContent": result_obj,
                "isError": False,
            })

        return _err(-32601, f"Method not found: {method}")

    @app.get("/api/images/{image_id}")
    def get_ephemeral_image(
        image_id: str,
        exp: int = Query(..., description="Unix expiration timestamp"),
        sig: str = Query(..., description="HMAC-SHA256 signature"),
    ) -> Response:
        record = app.state.deps.image_cache.get(image_id, exp, sig)
        if record is None:
            raise HTTPException(status_code=404, detail="Image expired or invalid signature")
        return Response(
            content=record.data,
            media_type=record.content_type,
            headers={
                "Cache-Control": "private, no-store, max-age=0",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/tools/extract-document-images")
    def extract_document_images_tool(
        req: ExtractDocumentImagesRequest,
        request: Request,
        authorization: Optional[str] = Header(default=None, alias="authorization"),
        x_ms_user_token: Optional[str] = Header(default=None, alias="x-ms-user-token"),
    ) -> Dict[str, Any]:
        user_token = _extract_bearer_header(authorization, x_ms_user_token)
        if not user_token:
            raise HTTPException(status_code=401, detail=MISSING_USER_TOKEN_MESSAGE)

        try:
            file_bytes, doc_name, content_type = app.state.deps.document_fetcher.fetch_document(
                req.sourceUrl, user_token
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        extracted = extract_images_from_document(
            file_bytes,
            doc_name,
            req.sourceUrl,
            content_type=content_type,
            query_hint=req.queryHint,
            page_number=req.pageNumber,
            pdf_mode=req.pdfMode,
            max_images=req.maxImages,
        )
        base_url = _public_base_url(request)
        items = _cache_extracted_images(extracted, app.state.deps.image_cache, base_url)
        card = (
            build_copilot_studio_adaptive_card(items, title=f"Figures from {doc_name}")
            if items
            else None
        )
        return {
            "status": "ok" if items else "no-images-found",
            "documentName": doc_name,
            "sourceUrl": req.sourceUrl,
            "imageCount": len(items),
            "expiresInSeconds": app.state.deps.image_cache.ttl_seconds,
            "images": items,
            "adaptiveCard": card,
        }

    @app.post("/api/tools/search-and-extract-images")
    def search_and_extract_images_tool(
        req: SearchAndExtractImagesRequest,
        request: Request,
        authorization: Optional[str] = Header(default=None, alias="authorization"),
        x_ms_user_token: Optional[str] = Header(default=None, alias="x-ms-user-token"),
        x_ms_graph_token: Optional[str] = Header(default=None, alias="x-ms-graph-token"),
    ) -> Dict[str, Any]:
        search_token = _extract_bearer_header(authorization, x_ms_user_token)
        if not search_token:
            raise HTTPException(status_code=401, detail=MISSING_USER_TOKEN_MESSAGE)
        graph_token = _extract_bearer_header(None, x_ms_graph_token) or search_token

        chunks = app.state.deps.retriever.retrieve(req.question.strip(), search_token, top_k=req.topK)
        if not chunks:
            return {
                "status": "authorized-0-hits",
                "answer": NO_ACCESS_MESSAGE,
                "imageCount": 0,
                "images": [],
                "references": [],
                "adaptiveCard": None,
            }

        answer_text = app.state.deps.answer_generator.generate(req.question.strip(), chunks)
        all_extracted: List[ExtractedImage] = []
        seen_urls = set()
        for chunk in chunks:
            if len(all_extracted) >= req.maxImages:
                break
            if not chunk.source_url or chunk.source_url in seen_urls:
                continue
            seen_urls.add(chunk.source_url)
            try:
                file_bytes, doc_name, content_type = app.state.deps.document_fetcher.fetch_document(
                    chunk.source_url, graph_token
                )
            except (PermissionError, FileNotFoundError, ValueError):
                continue
            remaining = req.maxImages - len(all_extracted)
            all_extracted.extend(
                extract_images_from_document(
                    file_bytes,
                    doc_name,
                    chunk.source_url,
                    content_type=content_type,
                    query_hint=f"{req.question} {chunk.content[:300]}",
                    page_number=chunk.page_number_from,
                    pdf_mode=req.pdfMode,
                    max_images=remaining,
                )
            )

        base_url = _public_base_url(request)
        items = _cache_extracted_images(all_extracted, app.state.deps.image_cache, base_url)
        card = (
            build_copilot_studio_adaptive_card(
                items,
                title="Authorized Answer & Figures",
                answer_text=answer_text,
            )
            if items
            else None
        )
        return {
            "status": "authorized",
            "answer": answer_text,
            "imageCount": len(items),
            "expiresInSeconds": app.state.deps.image_cache.ttl_seconds,
            "images": items,
            "references": [
                {
                    "documentName": c.document_name,
                    "sourceUrl": c.source_url,
                    "pageNumberFrom": c.page_number_from,
                    "pageNumberTo": c.page_number_to,
                }
                for c in chunks
            ],
            "adaptiveCard": card,
        }

    @app.post("/api/messages")
    def messages(
        activity: TeamsActivity,
        x_ms_user_token: Optional[str] = Header(default=None, alias="x-ms-user-token"),
    ) -> Dict[str, Any]:
        if activity.type != "message":
            return {"type": "ack", "ignoredActivityType": activity.type}
        question = (activity.text or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="Activity text must not be empty")
        user_token = _extract_delegated_user_token(activity, x_ms_user_token)
        return build_reply_activity(
            question=question,
            user_token=user_token,
            deps=app.state.deps,
            reply_to_id=activity.id,
        )

    @app.post("/api/preview")
    def preview(req: PreviewRequest) -> Dict[str, Any]:
        return build_reply_activity(
            question=req.question.strip(),
            user_token=req.user_token.strip() or None,
            deps=app.state.deps,
            top_k=req.top_k,
        )

    @app.get("/preview-ui", response_class=HTMLResponse)
    def preview_ui() -> str:
        return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Teams Bot Inline Image Preview</title>
<style>body{font-family:Segoe UI,sans-serif;max-width:860px;margin:24px auto;padding:0 16px;background:#0f172a;color:#e2e8f0}
textarea,input{width:100%;padding:8px;margin:6px 0 12px;border-radius:6px;border:1px solid #334155;background:#1e293b;color:#f8fafc}
button{padding:10px 18px;border:0;border-radius:6px;background:#2563eb;color:#fff;cursor:pointer;font-weight:600}
.card{margin-top:16px;padding:16px;border-radius:10px;background:#1e293b;border:1px solid #334155}
img{max-width:100%;border-radius:8px;margin-top:8px;border:1px solid #475569}</style></head>
<body><h2>Teams Bot Scheme A — Authorized Inline Image Preview</h2>
<label>Question</label><input id="q" value="What does the Finance standalone bar chart show?">
<label>Delegated User Token (x-ms-query-source-authorization)</label><textarea id="t" rows="2"></textarea>
<button onclick="run()">Send to Bot</button><div id="out"></div>
<script>
async function run(){
  const r = await fetch('/api/preview',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({question:q.value,user_token:t.value})});
  const d = await r.json();
  let html = '<div class="card"><b>ACL Status:</b> '+d.aclStatus+'<pre style="white-space:pre-wrap">'+d.text+'</pre></div>';
  for(const att of (d.attachments||[])){
    const body = (att.content&&att.content.body)||[];
    const title = (body.find(b=>b.type==='TextBlock')||{}).text||'';
    const img = (body.find(b=>b.type==='Image')||{}).url||'';
    html += '<div class="card"><div><b>'+title+'</b></div>'+(img?'<img src="'+img+'">':'')+'</div>';
  }
  out.innerHTML = html;
}
</script></body></html>"""

    return app


app = create_app()
