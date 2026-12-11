"""In-memory Microsoft Graph document fetcher, embedded image extractor, and ephemeral signed cache.

Security properties:
- Live SharePoint ACL enforcement: documents are fetched via Microsoft Graph Shares API
  using the signed-in end user's delegated Entra token (or OBO-exchanged Graph token).
  If SharePoint returns 401/403, extraction fails closed with zero bytes returned.
- Zero persistent copies: source files and extracted images stay strictly in process memory
  and expire automatically after a short TTL (default 180 seconds).
- Signed ephemeral URLs: Copilot Studio / Teams Adaptive Cards receive short-lived
  HMAC-SHA256 signed URLs instead of huge Base64 payloads, preventing LLM token bloat
  and Teams 28KB Adaptive Card size overflow.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import io
import os
from pathlib import PurePosixPath
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

import httpx

from bot_app.image_resolver import MAX_INLINE_IMAGE_BYTES, detect_image_mime

MAX_SOURCE_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB guard per downloaded SharePoint file
DEFAULT_EPHEMERAL_TTL_SECONDS = 180
DEFAULT_MAX_CACHE_ENTRIES = 200
MIN_EMBEDDED_IMAGE_BYTES = 512
MIN_PDF_IMAGE_DIMENSION = 80

_DEFAULT_ALLOWED_HOST_SUFFIXES = (
    ".sharepoint.com",
    ".sharepoint.cn",
    ".sharepoint.us",
    ".sharepoint-df.ms",
)

_TOKEN_SPLIT_RE = re.compile(r"[a-zA-Z0-9_\u4e00-\u9fff]+")


@dataclass(frozen=True)
class ExtractedImage:
    """An image extracted in memory from an authorized SharePoint document."""

    data: bytes
    content_type: str
    label: str
    document_name: str
    source_url: str = ""
    page_number: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    extraction_method: str = "embedded"


@dataclass(frozen=True)
class CachedImageRecord:
    data: bytes
    content_type: str
    expires_at: int
    label: str
    document_name: str


class DocumentFetcher(Protocol):
    """Abstract fetcher for retrieving raw SharePoint document bytes under user ACL."""

    def fetch_document(self, source_url: str, user_token: str) -> Tuple[bytes, str, str]:
        """Return (file_bytes, filename, content_type) or raise PermissionError/FileNotFoundError."""
        ...


def _allowed_host_suffixes() -> Tuple[str, ...]:
    raw = os.environ.get("ALLOWED_SHAREPOINT_HOSTS", "").strip()
    if not raw:
        return _DEFAULT_ALLOWED_HOST_SUFFIXES
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def validate_sharepoint_url(source_url: str) -> str:
    """Validate that `source_url` is an HTTPS SharePoint URL (prevents SSRF)."""
    if not isinstance(source_url, str) or not source_url.strip():
        raise ValueError("source_url must be a non-empty HTTPS SharePoint URL")
    cleaned = source_url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("source_url must use https:// with a valid hostname")
    host = parsed.hostname.lower()
    allowed = _allowed_host_suffixes()
    if not any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in allowed):
        raise ValueError(f"Host '{host}' is not in the allowed SharePoint host list")
    return cleaned


def encode_sharepoint_share_id(source_url: str) -> str:
    """Encode a SharePoint URL into the Microsoft Graph Shares API `u!{base64url}` token."""
    validated = validate_sharepoint_url(source_url)
    encoded = base64.urlsafe_b64encode(validated.encode("utf-8")).decode("ascii").rstrip("=")
    return f"u!{encoded}"


def _filename_from_url(source_url: str, content_disposition: str = "") -> str:
    if content_disposition:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', content_disposition, re.IGNORECASE)
        if m:
            candidate = PurePosixPath(urllib.parse.unquote(m.group(1).strip())).name
            if candidate:
                return candidate
    parsed = urllib.parse.urlparse(source_url)
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get("file"):
        candidate = PurePosixPath(urllib.parse.unquote(qs["file"][0])).name
        if candidate:
            return candidate
    name = PurePosixPath(urllib.parse.unquote(parsed.path)).name
    return name or "document"


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    return {tok.lower() for tok in _TOKEN_SPLIT_RE.findall(text) if len(tok) >= 2}


def _overlap_score(text: str, hint_tokens: set[str]) -> int:
    if not hint_tokens or not text:
        return 0
    return len(_tokenize(text) & hint_tokens)


def resolve_graph_token(incoming_token: str, timeout_seconds: float = 15.0) -> str:
    """Return a Microsoft Graph delegated token, optionally via Entra OBO exchange.

    - If `ENTRA_OBO_ENABLED` is truthy and tenant/client credentials are configured,
      exchanges the incoming app-scoped bearer token for a Graph delegated token
      (`https://graph.microsoft.com/Files.Read.All`).
    - Otherwise passes the incoming delegated Graph token through unchanged.
    """
    token = incoming_token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise PermissionError("Delegated user token is required")

    obo_enabled = os.environ.get("ENTRA_OBO_ENABLED", "").lower() in ("1", "true", "yes")
    if not obo_enabled:
        return token

    tenant_id = os.environ.get("ENTRA_TENANT_ID", "").strip()
    client_id = os.environ.get("ENTRA_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ENTRA_CLIENT_SECRET", "").strip()
    scope = os.environ.get("ENTRA_OBO_GRAPH_SCOPE", "https://graph.microsoft.com/Files.Read.All").strip()
    if not (tenant_id and client_id and client_secret):
        raise RuntimeError("ENTRA_OBO_ENABLED is true but ENTRA_TENANT_ID/CLIENT_ID/CLIENT_SECRET are missing")

    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": client_id,
        "client_secret": client_secret,
        "assertion": token,
        "scope": scope,
        "requested_token_use": "on_behalf_of",
    }
    with httpx.Client(timeout=timeout_seconds) as client:
        resp = client.post(token_url, data=form)
    if resp.status_code in (400, 401, 403):
        raise PermissionError(f"Entra OBO token exchange failed (HTTP {resp.status_code})")
    resp.raise_for_status()
    access_token = resp.json().get("access_token")
    if not access_token:
        raise PermissionError("Entra OBO response did not contain an access_token")
    return str(access_token)


class GraphSharePointFetcher:
    """Fetches a SharePoint file in memory via Microsoft Graph Shares API under user ACL."""

    def __init__(
        self,
        *,
        graph_base_url: str = "https://graph.microsoft.com/v1.0",
        timeout_seconds: float = 25.0,
        max_file_bytes: int = MAX_SOURCE_FILE_BYTES,
    ):
        self.graph_base_url = graph_base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_file_bytes = max_file_bytes

    def fetch_document(self, source_url: str, user_token: str) -> Tuple[bytes, str, str]:
        graph_token = resolve_graph_token(user_token)
        share_id = encode_sharepoint_share_id(source_url)
        endpoint = f"{self.graph_base_url}/shares/{share_id}/driveItem/content"
        headers = {"Authorization": f"Bearer {graph_token}"}

        chunks: List[bytes] = []
        total = 0
        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True) as client:
            with client.stream("GET", endpoint, headers=headers) as resp:
                if resp.status_code in (401, 403):
                    raise PermissionError(
                        f"SharePoint denied access to this document for the current user (HTTP {resp.status_code})."
                    )
                if resp.status_code == 404:
                    raise FileNotFoundError("Document not found or inaccessible in SharePoint.")
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
                content_disposition = resp.headers.get("content-disposition", "")
                for part in resp.iter_bytes():
                    total += len(part)
                    if total > self.max_file_bytes:
                        raise ValueError(
                            f"Source document exceeds maximum allowed size ({self.max_file_bytes} bytes)."
                        )
                    chunks.append(part)

        return b"".join(chunks), _filename_from_url(source_url, content_disposition), content_type


def _normalize_zip_target(base_dir: str, target: str) -> str:
    combined = PurePosixPath(base_dir) / target.replace("\\", "/")
    parts: List[str] = []
    for part in combined.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _read_rels_map(zf: zipfile.ZipFile, rels_path: str, base_dir: str) -> Dict[str, str]:
    if rels_path not in zf.namelist():
        return {}
    mapping: Dict[str, str] = {}
    root = ET.fromstring(zf.read(rels_path))
    for rel in root:
        if not rel.tag.endswith("Relationship"):
            continue
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target")
        target_mode = rel.attrib.get("TargetMode", "")
        if rid and target and target_mode.lower() != "external":
            mapping[rid] = _normalize_zip_target(base_dir, target)
    return mapping


def _extract_rids_from_element(elem: ET.Element) -> List[str]:
    rids: List[str] = []
    for node in elem.iter():
        tag_local = node.tag.rsplit("}", 1)[-1]
        if tag_local in ("blip", "imagedata"):
            for attr_k, attr_v in node.attrib.items():
                if attr_k.endswith("}embed") or attr_k.endswith("}id") or attr_k in ("r:embed", "r:id"):
                    if attr_v and attr_v not in rids:
                        rids.append(attr_v)
    return rids


def _extract_docx_images(
    file_bytes: bytes,
    document_name: str,
    source_url: str,
    *,
    query_hint: str,
    max_images: int,
    max_bytes_per_image: int,
) -> List[ExtractedImage]:
    hint_tokens = _tokenize(query_hint)
    candidates: List[Tuple[int, int, str, bytes, str]] = []  # (neg_score, order, member, data, mime)

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        names = set(zf.namelist())
        rels = _read_rels_map(zf, "word/_rels/document.xml.rels", "word")
        ordered_targets: List[Tuple[str, int]] = []  # (zip_member, score)

        if "word/document.xml" in names:
            doc_root = ET.fromstring(zf.read("word/document.xml"))
            paragraphs = [el for el in doc_root.iter() if el.tag.endswith("}p") or el.tag == "p"]
            para_scores = [
                _overlap_score(
                    " ".join(t.text or "" for t in p.iter() if t.tag.endswith("}t") or t.tag == "t"),
                    hint_tokens,
                )
                for p in paragraphs
            ]
            seen_targets: Dict[str, int] = {}
            for idx, p in enumerate(paragraphs):
                rids = _extract_rids_from_element(p)
                if not rids:
                    continue
                same_score = para_scores[idx] * 3
                prev_score = para_scores[idx - 1] * 2 if idx > 0 else 0
                next_score = para_scores[idx + 1] if idx + 1 < len(para_scores) else 0
                window_score = same_score + prev_score + next_score
                for rid in rids:
                    member = rels.get(rid)
                    if member and member in names:
                        if member not in seen_targets or window_score > seen_targets[member]:
                            seen_targets[member] = window_score
            ordered_targets = list(seen_targets.items())

        # Fallback: include any remaining word/media/* images not referenced directly in document.xml
        known = {m for m, _ in ordered_targets}
        for member in sorted(names):
            if member.startswith("word/media/") and member not in known:
                ordered_targets.append((member, 0))

        for order, (member, score) in enumerate(ordered_targets):
            data = zf.read(member)
            if not data or len(data) > max_bytes_per_image:
                continue
            mime = detect_image_mime(data, member)
            if not mime:
                continue
            if len(data) < MIN_EMBEDDED_IMAGE_BYTES and len(ordered_targets) > 1:
                continue
            candidates.append((-score, order, member, data, mime))

    candidates.sort(key=lambda item: (item[0], item[1]))
    results: List[ExtractedImage] = []
    for _, _, member, data, mime in candidates[:max_images]:
        media_name = PurePosixPath(member).name
        results.append(
            ExtractedImage(
                data=data,
                content_type=mime,
                label=f"{document_name} — {media_name}",
                document_name=document_name,
                source_url=source_url,
                extraction_method="docx-embedded",
            )
        )
    return results


def _extract_pptx_images(
    file_bytes: bytes,
    document_name: str,
    source_url: str,
    *,
    query_hint: str,
    page_number: Optional[int],
    max_images: int,
    max_bytes_per_image: int,
) -> List[ExtractedImage]:
    hint_tokens = _tokenize(query_hint)
    candidates: List[Tuple[int, int, int, int, str, bytes, str]] = []
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        names = set(zf.namelist())
        slides: List[Tuple[int, str]] = []
        for name in names:
            m = slide_re.match(name)
            if m:
                slides.append((int(m.group(1)), name))
        slides.sort(key=lambda x: x[0])

        seen_members = set()
        order = 0
        for slide_num, slide_path in slides:
            rels_path = f"ppt/slides/_rels/slide{slide_num}.xml.rels"
            rels = _read_rels_map(zf, rels_path, "ppt/slides")
            slide_root = ET.fromstring(zf.read(slide_path))
            slide_text = " ".join(
                t.text or "" for t in slide_root.iter() if t.tag.endswith("}t") or t.tag == "t"
            )
            score = _overlap_score(slide_text, hint_tokens)
            exact_page_rank = 0 if (page_number is not None and slide_num == page_number) else 1

            for rid in _extract_rids_from_element(slide_root):
                member = rels.get(rid)
                if not member or member not in names or member in seen_members:
                    continue
                seen_members.add(member)
                data = zf.read(member)
                if not data or len(data) > max_bytes_per_image:
                    continue
                mime = detect_image_mime(data, member)
                if not mime:
                    continue
                if len(data) < MIN_EMBEDDED_IMAGE_BYTES and len(slides) > 1:
                    continue
                candidates.append((exact_page_rank, -score, slide_num, order, member, data, mime))
                order += 1

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    results: List[ExtractedImage] = []
    for _, _, slide_num, _, member, data, mime in candidates[:max_images]:
        media_name = PurePosixPath(member).name
        results.append(
            ExtractedImage(
                data=data,
                content_type=mime,
                label=f"{document_name} (Slide {slide_num}) — {media_name}",
                document_name=document_name,
                source_url=source_url,
                page_number=slide_num,
                extraction_method="pptx-embedded",
            )
        )
    return results


def _extract_xlsx_images(
    file_bytes: bytes,
    document_name: str,
    source_url: str,
    *,
    max_images: int,
    max_bytes_per_image: int,
) -> List[ExtractedImage]:
    results: List[ExtractedImage] = []
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        for member in sorted(zf.namelist()):
            if not member.startswith("xl/media/"):
                continue
            data = zf.read(member)
            if not data or len(data) > max_bytes_per_image:
                continue
            mime = detect_image_mime(data, member)
            if not mime:
                continue
            results.append(
                ExtractedImage(
                    data=data,
                    content_type=mime,
                    label=f"{document_name} — {PurePosixPath(member).name}",
                    document_name=document_name,
                    source_url=source_url,
                    extraction_method="xlsx-embedded",
                )
            )
            if len(results) >= max_images:
                break
    return results


def _extract_pdf_images(
    file_bytes: bytes,
    document_name: str,
    source_url: str,
    *,
    query_hint: str,
    page_number: Optional[int],
    pdf_mode: str,
    max_images: int,
    max_bytes_per_image: int,
) -> List[ExtractedImage]:
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError("pymupdf is required for PDF image extraction") from exc

    hint_tokens = _tokenize(query_hint)
    results: List[ExtractedImage] = []
    seen_xrefs = set()

    with pymupdf.open(stream=file_bytes, filetype="pdf") as doc:
        if doc.page_count == 0:
            return []

        page_ranks: List[Tuple[int, int, int]] = []  # (exact_rank, neg_score, zero_based_idx)
        for idx in range(doc.page_count):
            one_based = idx + 1
            exact_rank = 0 if (page_number is not None and one_based == page_number) else 1
            score = _overlap_score(doc[idx].get_text("text"), hint_tokens) if hint_tokens else 0
            page_ranks.append((exact_rank, -score, idx))
        page_ranks.sort(key=lambda item: (item[0], item[1], item[2]))

        for _, _, idx in page_ranks:
            if len(results) >= max_images:
                break
            page = doc[idx]
            one_based = idx + 1
            added_from_page = 0

            if pdf_mode in ("auto", "embedded"):
                for img_info in page.get_images(full=True):
                    if len(results) >= max_images:
                        break
                    xref = img_info[0]
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    extracted = doc.extract_image(xref)
                    img_bytes = extracted.get("image") or b""
                    width = int(extracted.get("width") or 0)
                    height = int(extracted.get("height") or 0)
                    ext = str(extracted.get("ext") or "png").lower()
                    if not img_bytes or len(img_bytes) > max_bytes_per_image:
                        continue
                    if (width < MIN_PDF_IMAGE_DIMENSION or height < MIN_PDF_IMAGE_DIMENSION) and len(img_bytes) < MIN_EMBEDDED_IMAGE_BYTES:
                        continue
                    mime = detect_image_mime(img_bytes, f"img.{ext}")
                    if not mime:
                        continue
                    results.append(
                        ExtractedImage(
                            data=img_bytes,
                            content_type=mime,
                            label=f"{document_name} (Page {one_based})",
                            document_name=document_name,
                            source_url=source_url,
                            page_number=one_based,
                            width=width or None,
                            height=height or None,
                            extraction_method="pdf-embedded",
                        )
                    )
                    added_from_page += 1

            if len(results) < max_images and (
                pdf_mode == "render_page" or (pdf_mode == "auto" and added_from_page == 0)
            ):
                pix = page.get_pixmap(dpi=150)
                png_bytes = pix.tobytes("png")
                if png_bytes and len(png_bytes) <= max_bytes_per_image:
                    results.append(
                        ExtractedImage(
                            data=png_bytes,
                            content_type="image/png",
                            label=f"{document_name} (Page {one_based} preview)",
                            document_name=document_name,
                            source_url=source_url,
                            page_number=one_based,
                            width=pix.width,
                            height=pix.height,
                            extraction_method="pdf-page-render",
                        )
                    )

    return results


def extract_images_from_document(
    file_bytes: bytes,
    document_name: str,
    source_url: str = "",
    *,
    content_type: str = "",
    query_hint: str = "",
    page_number: Optional[int] = None,
    pdf_mode: str = "auto",
    max_images: int = 3,
    max_bytes_per_image: int = MAX_INLINE_IMAGE_BYTES,
) -> List[ExtractedImage]:
    """Extract relevant images in memory from standalone images, DOCX, PPTX, XLSX, or PDF."""
    if not file_bytes or max_images <= 0:
        return []

    # 1. Standalone image (detected by magic bytes or image MIME/extension)
    direct_mime = detect_image_mime(file_bytes, document_name)
    if direct_mime and (
        file_bytes.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a"))
        or (len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP")
        or content_type.lower().startswith("image/")
    ):
        if len(file_bytes) > max_bytes_per_image:
            return []
        return [
            ExtractedImage(
                data=file_bytes,
                content_type=direct_mime,
                label=document_name,
                document_name=document_name,
                source_url=source_url,
                page_number=1,
                extraction_method="standalone-image",
            )
        ]

    suffix = PurePosixPath(document_name).suffix.lower()

    # 2. PDF
    if suffix == ".pdf" or file_bytes.startswith(b"%PDF-") or content_type.lower() == "application/pdf":
        return _extract_pdf_images(
            file_bytes,
            document_name,
            source_url,
            query_hint=query_hint,
            page_number=page_number,
            pdf_mode=pdf_mode,
            max_images=max_images,
            max_bytes_per_image=max_bytes_per_image,
        )

    # 3. Office Open XML (DOCX / PPTX / XLSX)
    if zipfile.is_zipfile(io.BytesIO(file_bytes)):
        if suffix == ".docx":
            return _extract_docx_images(
                file_bytes,
                document_name,
                source_url,
                query_hint=query_hint,
                max_images=max_images,
                max_bytes_per_image=max_bytes_per_image,
            )
        if suffix == ".pptx":
            return _extract_pptx_images(
                file_bytes,
                document_name,
                source_url,
                query_hint=query_hint,
                page_number=page_number,
                max_images=max_images,
                max_bytes_per_image=max_bytes_per_image,
            )
        if suffix == ".xlsx":
            return _extract_xlsx_images(
                file_bytes,
                document_name,
                source_url,
                max_images=max_images,
                max_bytes_per_image=max_bytes_per_image,
            )

    return []


class EphemeralImageCache:
    """Thread-safe, TTL-expiring, HMAC-signed in-memory image store for Copilot Studio cards."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_EPHEMERAL_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        signing_secret: Optional[bytes] = None,
    ):
        self.ttl_seconds = max(10, int(ttl_seconds))
        self.max_entries = max(10, int(max_entries))
        env_secret = os.environ.get("IMAGE_SIGNING_SECRET", "").encode("utf-8")
        self._secret = signing_secret or (env_secret if env_secret else secrets.token_bytes(32))
        self._entries: Dict[str, CachedImageRecord] = {}
        self._lock = threading.Lock()

    def _sign(self, image_id: str, expires_at: int) -> str:
        msg = f"{image_id}:{expires_at}".encode("ascii")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def _evict_expired_locked(self, now: int) -> None:
        expired = [k for k, v in self._entries.items() if v.expires_at <= now]
        for key in expired:
            self._entries.pop(key, None)

    def put(self, image: ExtractedImage) -> Tuple[str, int, str]:
        """Store an extracted image in memory and return (image_id, expires_at, signature)."""
        now = int(time.time())
        expires_at = now + self.ttl_seconds
        image_id = secrets.token_urlsafe(18)
        sig = self._sign(image_id, expires_at)

        with self._lock:
            self._evict_expired_locked(now)
            if len(self._entries) >= self.max_entries:
                oldest_key = min(self._entries, key=lambda k: self._entries[k].expires_at)
                self._entries.pop(oldest_key, None)
            self._entries[image_id] = CachedImageRecord(
                data=image.data,
                content_type=image.content_type,
                expires_at=expires_at,
                label=image.label,
                document_name=image.document_name,
            )
        return image_id, expires_at, sig

    def get(self, image_id: str, expires_at: int, signature: str) -> Optional[CachedImageRecord]:
        """Validate HMAC signature + TTL and return cached image bytes if valid."""
        now = int(time.time())
        if expires_at <= now:
            with self._lock:
                self._entries.pop(image_id, None)
            return None
        expected = self._sign(image_id, expires_at)
        if not hmac.compare_digest(expected, signature or ""):
            return None
        with self._lock:
            self._evict_expired_locked(now)
            rec = self._entries.get(image_id)
            if rec is None or rec.expires_at != expires_at:
                return None
            return rec


def build_copilot_studio_adaptive_card(
    image_items: Sequence[Dict[str, Any]],
    *,
    title: str = "Authorized Document Figures",
    answer_text: str = "",
) -> Dict[str, Any]:
    """Build a compact Teams Adaptive Card using short-lived signed image URLs (not Base64)."""
    body: List[Dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": title,
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        }
    ]
    if answer_text:
        body.append({
            "type": "TextBlock",
            "text": answer_text,
            "wrap": True,
        })

    actions: List[Dict[str, Any]] = []
    seen_urls = set()
    for item in image_items:
        body.append({
            "type": "TextBlock",
            "text": f"Figure {item['index']}: {item['label']}",
            "weight": "Bolder",
            "spacing": "Medium",
            "wrap": True,
        })
        body.append({
            "type": "Image",
            "url": item["imageUrl"],
            "altText": item["label"],
            "size": "Stretch",
        })
        src_url = item.get("sourceUrl") or ""
        if src_url and src_url not in seen_urls:
            seen_urls.add(src_url)
            actions.append({
                "type": "Action.OpenUrl",
                "title": f"Open {item['documentName']}",
                "url": src_url,
            })

    card: Dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.5",
        "body": body,
    }
    if actions:
        card["actions"] = actions
    return card
