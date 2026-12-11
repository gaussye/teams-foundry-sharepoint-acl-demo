"""Tests for Copilot Studio + Microsoft Graph in-memory image extractor tool."""

from __future__ import annotations

import io
from pathlib import Path
import sys
import time
import unittest
import urllib.parse
import zipfile

from fastapi.testclient import TestClient
import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from bot_app.graph_extractor import (
    EphemeralImageCache,
    _filename_from_url,
    encode_sharepoint_share_id,
    extract_images_from_document,
)
from bot_app.image_resolver import AuthorizedChunk, LocalDirectoryImageStore
from bot_app.teams_bot import BotDependencies, ExtractiveFallbackAnswerGenerator, create_app

CHARTS_FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "native-charts"
FINANCE_PNG = (CHARTS_FIXTURE_DIR / "prism-finance-standalone.png").read_bytes()
HR_PNG = (CHARTS_FIXTURE_DIR / "prism-hr-standalone.png").read_bytes()


def _make_docx_with_two_images() -> bytes:
    """Create a valid minimal DOCX containing two distinct embedded PNGs in separate sections."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "word/_rels/document.xml.rels",
            """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/hr_chart.png"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/finance_chart.png"/>
</Relationships>""",
        )
        zf.writestr(
            "word/document.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <w:body>
    <w:p><w:r><w:t>Section 1: HR headcount trends across regions.</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><a:blip r:embed="rId1"/></w:drawing></w:r></w:p>
    <w:p><w:r><w:t>Section 2: Finance Q3 revenue breakdown PRISM-F82.</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><a:blip r:embed="rId2"/></w:drawing></w:r></w:p>
  </w:body>
</w:document>""",
        )
        zf.writestr("word/media/hr_chart.png", HR_PNG)
        zf.writestr("word/media/finance_chart.png", FINANCE_PNG)
    return buf.getvalue()


def _make_pptx_with_two_slides() -> bytes:
    """Create a valid minimal PPTX with distinct images on slide 1 and slide 2."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/hr.png"/>
</Relationships>""",
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
       xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
       xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <p:cSld><p:spTree><a:t>HR Hiring Overview</a:t><a:blip r:embed="rId1"/></p:spTree></p:cSld>
</p:sld>""",
        )
        zf.writestr(
            "ppt/slides/_rels/slide2.xml.rels",
            """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/finance.png"/>
</Relationships>""",
        )
        zf.writestr(
            "ppt/slides/slide2.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
       xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
       xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <p:cSld><p:spTree><a:t>Finance Revenue PRISM-F82</a:t><a:blip r:embed="rId1"/></p:spTree></p:cSld>
</p:sld>""",
        )
        zf.writestr("ppt/media/hr.png", HR_PNG)
        zf.writestr("ppt/media/finance.png", FINANCE_PNG)
    return buf.getvalue()


def _make_pdf_with_embedded_and_vector_pages() -> bytes:
    """Create a 2-page PDF: Page 1 has text only (vector), Page 2 embeds FINANCE_PNG."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 72), "Page 1: Executive Summary Overview")
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 72), "Page 2: Finance Q3 Revenue Chart PRISM-F82")
    p2.insert_image(pymupdf.Rect(72, 120, 500, 420), stream=FINANCE_PNG)
    data = doc.tobytes()
    doc.close()
    return data


class FakeGraphFetcher:
    def __init__(self):
        self.docx_bytes = _make_docx_with_two_images()

    def fetch_document(self, source_url: str, user_token: str):
        if "TeamsAclDemoFinance" in source_url:
            if user_token != "graph-token-user-a":
                raise PermissionError("SharePoint denied access (HTTP 403)")
            return (
                self.docx_bytes,
                "finance-report.docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        if "TeamsAclDemoHR" in source_url:
            if user_token != "graph-token-user-b":
                raise PermissionError("SharePoint denied access (HTTP 403)")
            return HR_PNG, "prism-hr-standalone.png", "image/png"
        raise FileNotFoundError("Document not found")


class FakeRetriever:
    def retrieve(self, question: str, user_token: str, top_k: int = 5):
        if user_token == "graph-token-user-a" and "finance" in question.lower():
            return [
                AuthorizedChunk(
                    chunk_id="fin-1",
                    content="Finance Q3 revenue breakdown PRISM-F82",
                    document_name="finance-report.docx",
                    source_url="https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx",
                )
            ]
        return []


class GraphExtractorTests(unittest.TestCase):
    def test_sharepoint_url_validation_and_encoding(self):
        url = "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/report.docx"
        share_id = encode_sharepoint_share_id(url)
        self.assertTrue(share_id.startswith("u!"))
        self.assertNotIn("=", share_id)

        # Reject non-HTTPS and non-SharePoint SSRF hosts
        with self.assertRaises(ValueError):
            encode_sharepoint_share_id("http://169.254.169.254/metadata/instance")
        with self.assertRaises(ValueError):
            encode_sharepoint_share_id("https://evil.example.com/secret.docx")

        # SharePoint Doc.aspx webUrl extracts real filename from ?file=
        doc_aspx = "https://mngenvmcap566860.sharepoint.com/sites/test/_layouts/15/Doc.aspx?sourcedoc=%7B123%7D&file=ACLDEMO_FINANCE.docx&action=default"
        self.assertEqual(_filename_from_url(doc_aspx), "ACLDEMO_FINANCE.docx")

    def test_docx_query_hint_ranks_relevant_embedded_image_first(self):
        docx_bytes = _make_docx_with_two_images()
        images = extract_images_from_document(
            docx_bytes,
            "quarterly-review.docx",
            query_hint="Finance Q3 revenue PRISM-F82",
            max_images=1,
        )
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].data, FINANCE_PNG)
        self.assertEqual(images[0].extraction_method, "docx-embedded")

    def test_pptx_page_number_selects_exact_slide_image(self):
        pptx_bytes = _make_pptx_with_two_slides()
        images = extract_images_from_document(
            pptx_bytes,
            "deck.pptx",
            page_number=2,
            max_images=1,
        )
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].page_number, 2)
        self.assertEqual(images[0].data, FINANCE_PNG)

    def test_pdf_extracts_embedded_image_and_supports_page_render(self):
        pdf_bytes = _make_pdf_with_embedded_and_vector_pages()
        embedded = extract_images_from_document(
            pdf_bytes,
            "finance.pdf",
            query_hint="PRISM-F82 revenue chart",
            pdf_mode="auto",
            max_images=1,
        )
        self.assertEqual(len(embedded), 1)
        self.assertEqual(embedded[0].page_number, 2)
        self.assertEqual(embedded[0].extraction_method, "pdf-embedded")

        rendered = extract_images_from_document(
            pdf_bytes,
            "finance.pdf",
            page_number=1,
            pdf_mode="auto",
            max_images=1,
        )
        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0].page_number, 1)
        self.assertEqual(rendered[0].extraction_method, "pdf-page-render")
        self.assertTrue(rendered[0].data.startswith(b"\x89PNG\r\n\x1a\n"))


class CopilotStudioToolApiTests(unittest.TestCase):
    def setUp(self):
        deps = BotDependencies(
            retriever=FakeRetriever(),
            answer_generator=ExtractiveFallbackAnswerGenerator(),
            image_store=LocalDirectoryImageStore(CHARTS_FIXTURE_DIR),
            document_fetcher=FakeGraphFetcher(),
            image_cache=EphemeralImageCache(ttl_seconds=120, signing_secret=b"test-secret-key-32-bytes-minimum"),
        )
        self.client = TestClient(create_app(deps))

    def test_openapi_swagger_for_copilot_studio(self):
        resp = self.client.get("/copilot-studio/openapi.json")
        self.assertEqual(resp.status_code, 200)
        spec = resp.json()
        self.assertEqual(spec["swagger"], "2.0")
        self.assertIn("/api/tools/extract-document-images", spec["paths"])
        self.assertIn("oauth2_auth", spec["securityDefinitions"])

    def test_missing_token_fails_closed_401(self):
        resp = self.client.post(
            "/api/tools/extract-document-images",
            json={"sourceUrl": "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_user_b_denied_finance_doc_returns_403(self):
        resp = self.client.post(
            "/api/tools/extract-document-images",
            headers={"Authorization": "Bearer graph-token-user-b"},
            json={"sourceUrl": "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_user_a_extracts_docx_image_and_fetches_signed_ephemeral_url(self):
        resp = self.client.post(
            "/api/tools/extract-document-images",
            headers={"Authorization": "Bearer graph-token-user-a"},
            json={
                "sourceUrl": "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx",
                "queryHint": "Finance Q3 revenue PRISM-F82",
                "maxImages": 1,
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["imageCount"], 1)
        image_url = body["images"][0]["imageUrl"]
        self.assertIn("/api/images/", image_url)
        self.assertNotIn("data:image/", image_url)  # No Base64 bloat for Copilot Studio

        # Adaptive Card uses the signed short-lived URL
        card_img = next(b for b in body["adaptiveCard"]["body"] if b["type"] == "Image")
        self.assertEqual(card_img["url"], image_url)

        # Fetch the signed URL
        parsed = urllib.parse.urlparse(image_url)
        img_resp = self.client.get(f"{parsed.path}?{parsed.query}")
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.headers["content-type"], "image/png")
        self.assertIn("no-store", img_resp.headers["cache-control"])
        self.assertEqual(img_resp.content, FINANCE_PNG)

        # Tampered signature is rejected
        tampered = self.client.get(f"{parsed.path}?exp={int(time.time()) + 60}&sig=deadbeef")
        self.assertEqual(tampered.status_code, 404)

    def test_search_and_extract_images_end_to_end(self):
        resp = self.client.post(
            "/api/tools/search-and-extract-images",
            headers={"Authorization": "Bearer graph-token-user-a"},
            json={"question": "Show me the Finance Q3 chart", "maxImages": 1},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "authorized")
        self.assertEqual(data["imageCount"], 1)
        self.assertIsNotNone(data["adaptiveCard"])

    def test_mcp_streamable_http_initialize_list_and_call(self):
        init = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init.status_code, 200)
        self.assertEqual(init.json()["result"]["serverInfo"]["name"], "sharepoint-acl-image-extractor")

        listed = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(listed.status_code, 200)
        tool_names = [t["name"] for t in listed.json()["result"]["tools"]]
        self.assertIn("extract_document_images", tool_names)

        # Unauthenticated MCP call fails closed
        unauth = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "extract_document_images",
                    "arguments": {"sourceUrl": "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx"},
                },
            },
        )
        self.assertTrue(unauth.json()["result"]["isError"])

        # Authorized User A gets signed image URL
        ok = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer graph-token-user-a"},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "extract_document_images",
                    "arguments": {
                        "sourceUrl": "https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/finance-report.docx",
                        "queryHint": "Finance Q3 revenue PRISM-F82",
                        "maxImages": 1,
                    },
                },
            },
        )
        res = ok.json()["result"]
        self.assertFalse(res["isError"])
        self.assertEqual(res["structuredContent"]["imageCount"], 1)
        self.assertIn("/api/images/", res["structuredContent"]["images"][0]["imageUrl"])


if __name__ == "__main__":
    unittest.main()
