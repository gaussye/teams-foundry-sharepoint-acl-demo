"""ACL-safe image resolution and Teams Adaptive Card attachment builder.

This module ONLY resolves image paths explicitly returned inside chunks that have
already passed Azure AI Search Entra ACL filtering (`x-ms-query-source-authorization`).
It never generates anonymous public URLs or long-lived SAS tokens.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple
import urllib.parse

import httpx

MAX_INLINE_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MiB guard for Teams inline attachments
DEFAULT_MAX_IMAGES_PER_REPLY = 3

_ALLOWED_IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


@dataclass(frozen=True)
class AuthorizedChunk:
    """A single chunk already authorized by Azure AI Search ACL trimming."""

    chunk_id: str
    content: str
    document_name: str
    source_url: str = ""
    image_path: str = ""
    page_number_from: Optional[int] = None
    page_number_to: Optional[int] = None
    reranker_score: Optional[float] = None


@dataclass(frozen=True)
class ResolvedImage:
    """Private image bytes resolved for an authorized chunk."""

    relative_path: str
    content_type: str
    data: bytes
    document_name: str
    source_url: str = ""
    page_number_from: Optional[int] = None
    page_number_to: Optional[int] = None

    def to_data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.content_type};base64,{encoded}"


class ImageStore(Protocol):
    """Abstract reader for private Knowledge Store normalized_images blobs."""

    def read_image(self, relative_path: str) -> Optional[Tuple[bytes, str]]:
        """Return (image_bytes, mime_type) if found, or None."""
        ...


def sanitize_image_path(raw_path: str) -> Optional[str]:
    """Validate and normalize a relative Knowledge Store image path.

    Rejects path traversal (`..`), absolute paths, URL schemes, and non-image paths.
    """
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or "://" in cleaned or cleaned.startswith("/") or cleaned.startswith("~"):
        return None
    if any(ord(ch) < 32 for ch in cleaned):
        return None
    parts = [p for p in cleaned.split("/") if p != ""]
    if not parts or any(part in (".", "..") for part in parts):
        return None
    normalized = "/".join(parts)
    suffix = PurePosixPath(normalized).suffix.lower()
    if suffix and suffix not in _ALLOWED_IMAGE_EXTENSIONS:
        return None
    return normalized


def parse_image_paths(image_path_field: Optional[str]) -> List[str]:
    """Parse ContentUnderstandingSkill semicolon-separated `imagePath` values safely."""
    if not image_path_field:
        return []
    seen = set()
    results: List[str] = []
    for token in str(image_path_field).split(";"):
        safe = sanitize_image_path(token)
        if safe and safe not in seen:
            seen.add(safe)
            results.append(safe)
    return results


def detect_image_mime(data: bytes, relative_path: str = "") -> Optional[str]:
    """Detect supported image MIME type from magic bytes with extension fallback."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    suffix = PurePosixPath(relative_path).suffix.lower()
    return _ALLOWED_IMAGE_EXTENSIONS.get(suffix)


class LocalDirectoryImageStore:
    """Local directory implementation for unit tests and offline previews."""

    def __init__(self, root_dir: Path | str):
        self.root_dir = Path(root_dir).resolve()

    def read_image(self, relative_path: str) -> Optional[Tuple[bytes, str]]:
        safe = sanitize_image_path(relative_path)
        if not safe:
            return None
        candidate = (self.root_dir / safe).resolve()
        try:
            candidate.relative_to(self.root_dir)
        except ValueError:
            return None
        if not candidate.is_file():
            return None
        data = candidate.read_bytes()
        mime = detect_image_mime(data, safe)
        if not mime:
            return None
        return data, mime


class AzureBlobImageStore:
    """Private Azure Blob Storage reader using Entra Managed Identity (no account keys, no SAS).

    Requires `Storage Blob Data Reader` RBAC on the storage account or container.
    """

    def __init__(
        self,
        account_name: str,
        container_name: str,
        token_provider: Optional[Callable[[], str]] = None,
        timeout_seconds: float = 10.0,
    ):
        self.account_name = account_name.strip()
        self.container_name = container_name.strip()
        self._token_provider = token_provider
        self.timeout_seconds = timeout_seconds

    def _get_storage_token(self) -> str:
        if self._token_provider is not None:
            return self._token_provider()
        try:
            from azure.identity import DefaultAzureCredential
        except ImportError as exc:
            raise RuntimeError(
                "azure-identity is required for AzureBlobImageStore without a custom token_provider"
            ) from exc
        credential = DefaultAzureCredential()
        return credential.get_token("https://storage.azure.com/.default").token

    def read_image(self, relative_path: str) -> Optional[Tuple[bytes, str]]:
        safe = sanitize_image_path(relative_path)
        if not safe or not self.account_name or not self.container_name:
            return None
        quoted_blob = "/".join(urllib.parse.quote(part, safe="") for part in safe.split("/"))
        url = f"https://{self.account_name}.blob.core.windows.net/{self.container_name}/{quoted_blob}"
        headers = {
            "Authorization": f"Bearer {self._get_storage_token()}",
            "x-ms-version": "2023-11-03",
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.get(url, headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.content
        mime = detect_image_mime(data, safe)
        if not mime:
            return None
        return data, mime


def resolve_authorized_images(
    chunks: Sequence[AuthorizedChunk],
    store: ImageStore,
    *,
    max_images: int = DEFAULT_MAX_IMAGES_PER_REPLY,
    max_bytes_per_image: int = MAX_INLINE_IMAGE_BYTES,
) -> List[ResolvedImage]:
    """Resolve up to `max_images` unique private images referenced by authorized chunks."""
    if not chunks or max_images <= 0:
        return []
    resolved: List[ResolvedImage] = []
    seen_paths = set()
    for chunk in chunks:
        for rel_path in parse_image_paths(chunk.image_path):
            if rel_path in seen_paths:
                continue
            seen_paths.add(rel_path)
            loaded = store.read_image(rel_path)
            if loaded is None:
                continue
            data, mime = loaded
            if not data or len(data) > max_bytes_per_image:
                continue
            resolved.append(
                ResolvedImage(
                    relative_path=rel_path,
                    content_type=mime,
                    data=data,
                    document_name=chunk.document_name,
                    source_url=chunk.source_url,
                    page_number_from=chunk.page_number_from,
                    page_number_to=chunk.page_number_to,
                )
            )
            if len(resolved) >= max_images:
                return resolved
    return resolved


def build_teams_image_attachments(images: Iterable[ResolvedImage]) -> List[Dict[str, Any]]:
    """Build Teams Adaptive Card attachments that render authorized images inline."""
    attachments: List[Dict[str, Any]] = []
    for idx, img in enumerate(images, start=1):
        page_label = ""
        if img.page_number_from is not None:
            if img.page_number_to and img.page_number_to != img.page_number_from:
                page_label = f" (Pages {img.page_number_from}-{img.page_number_to})"
            else:
                page_label = f" (Page {img.page_number_from})"

        body: List[Dict[str, Any]] = [
            {
                "type": "TextBlock",
                "text": f"Figure {idx}: {img.document_name}{page_label}",
                "weight": "Bolder",
                "wrap": True,
            },
            {
                "type": "Image",
                "url": img.to_data_uri(),
                "altText": f"Authorized figure from {img.document_name}",
                "size": "Stretch",
            },
        ]
        actions: List[Dict[str, Any]] = []
        if img.source_url:
            actions.append({
                "type": "Action.OpenUrl",
                "title": "Open source file in SharePoint",
                "url": img.source_url,
            })

        card: Dict[str, Any] = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.5",
            "body": body,
        }
        if actions:
            card["actions"] = actions

        attachments.append({
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        })
    return attachments
