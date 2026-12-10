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

from dataclasses import dataclass
import os
from typing import Any, Dict, List, Optional, Protocol, Sequence

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field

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


def create_app(deps: Optional[BotDependencies] = None) -> FastAPI:
    app = FastAPI(
        title="Teams ACL RAG Bot Backend (Scheme A — Inline Authorized Images)",
        version="1.0.0",
    )
    app.state.deps = deps or _default_dependencies()

    @app.get("/health")
    def health() -> Dict[str, str]:
        return {"status": "ok", "mode": "scheme-a-inline-images"}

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
