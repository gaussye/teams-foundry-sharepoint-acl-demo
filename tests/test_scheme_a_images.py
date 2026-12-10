"""Unit and end-to-end tests for Scheme A (Knowledge Store image projections + Custom Teams Bot)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from native_production import (
    DEFAULT_IMAGE_STORE_CONTAINER,
    configuration,
)
from bot_app.image_resolver import (
    AuthorizedChunk,
    LocalDirectoryImageStore,
    build_teams_image_attachments,
    parse_image_paths,
    resolve_authorized_images,
    sanitize_image_path,
)
from bot_app.teams_bot import (
    BotDependencies,
    ExtractiveFallbackAnswerGenerator,
    MISSING_USER_TOKEN_MESSAGE,
    NO_ACCESS_MESSAGE,
    create_app,
)

STORAGE_RESOURCE_ID = (
    "/subscriptions/3456866f-6478-471f-8d59-a29a335d797a"
    "/resourceGroups/aks-test/providers/Microsoft.Storage/storageAccounts/strorageypytest"
)
CHARTS_FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "native-charts"


class FakeAclRetriever:
    """Simulates Azure AI Search Entra ACL trimming for User A (Finance) and User B (HR)."""

    def retrieve(self, question: str, user_token: str, top_k: int = 5):
        q = question.lower()
        if user_token == "token-user-a":
            if "finance" in q or "prism-f82" in q:
                return [
                    AuthorizedChunk(
                        chunk_id="chunk-fin-1",
                        content="Finance standalone bar chart (PRISM-F82) shows Q3 revenue of $4.2M.",
                        document_name="prism-finance-standalone.png",
                        source_url="https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoFinance/prism-finance-standalone.png",
                        image_path="prism-finance-standalone.png;../evil.png",
                        page_number_from=1,
                        page_number_to=1,
                    )
                ]
            return []
        if user_token == "token-user-b":
            if "hr" in q or "prism-h94" in q:
                return [
                    AuthorizedChunk(
                        chunk_id="chunk-hr-1",
                        content="HR standalone chart (PRISM-H94) shows headcount growth across regions.",
                        document_name="prism-hr-standalone.png",
                        source_url="https://mngenvmcap566860.sharepoint.com/sites/test/TeamsAclDemoHR/prism-hr-standalone.png",
                        image_path="prism-hr-standalone.png",
                        page_number_from=1,
                        page_number_to=1,
                    )
                ]
            # User B must NEVER receive Finance chunks.
            return []
        return []


class SchemeAConfigurationTests(unittest.TestCase):
    def test_knowledge_store_and_image_path_projection_configuration(self):
        cfg = configuration(
            knowledge_store_storage_resource_id=STORAGE_RESOURCE_ID,
            knowledge_store_container=DEFAULT_IMAGE_STORE_CONTAINER,
        )

        # Index has retrievable imagePath field and keeps ACL fields hidden
        fields = {f["name"]: f for f in cfg["index"]["fields"]}
        self.assertIn("imagePath", fields)
        self.assertEqual(fields["imagePath"]["type"], "Edm.String")
        self.assertTrue(fields["imagePath"]["retrievable"])
        self.assertFalse(fields["userIds"]["retrievable"])
        self.assertFalse(fields["groupIds"]["retrievable"])

        # Skillset configures Managed-Identity ResourceId knowledgeStore file projection
        ks_store = cfg["skillset"]["knowledgeStore"]
        self.assertEqual(ks_store["storageConnectionString"], f"ResourceId={STORAGE_RESOURCE_ID};")
        self.assertNotIn("AccountKey", ks_store["storageConnectionString"])
        self.assertEqual(
            ks_store["projections"],
            [{
                "tables": [],
                "objects": [],
                "files": [{
                    "storageContainer": DEFAULT_IMAGE_STORE_CONTAINER,
                    "source": "/document/normalized_images/*",
                }],
            }],
        )

        # Index projection maps text_sections/*/imagePath
        mappings = {
            m["name"]: m["source"]
            for m in cfg["skillset"]["indexProjections"]["selectors"][0]["mappings"]
        }
        self.assertEqual(mappings["imagePath"], "/document/text_sections/*/imagePath")

        # Knowledge Source exposes imagePath in sourceDataFields
        source_fields = [
            f["name"] for f in cfg["knowledgeSource"]["searchIndexParameters"]["sourceDataFields"]
        ]
        self.assertIn("imagePath", source_fields)

    def test_rejects_account_key_connection_string_or_invalid_container(self):
        with self.assertRaises(ValueError):
            configuration(
                knowledge_store_storage_resource_id="DefaultEndpointsProtocol=https;AccountName=foo;AccountKey=secret;",
            )
        with self.assertRaises(ValueError):
            configuration(
                knowledge_store_storage_resource_id=STORAGE_RESOURCE_ID,
                knowledge_store_container="Invalid_Container_Name",
            )


class ImageResolverTests(unittest.TestCase):
    def test_sanitize_and_parse_blocks_traversal_and_urls(self):
        self.assertIsNone(sanitize_image_path("../secret.png"))
        self.assertIsNone(sanitize_image_path("/etc/passwd"))
        self.assertIsNone(sanitize_image_path("https://example.com/a.png"))
        self.assertIsNone(sanitize_image_path("doc/file.exe"))
        self.assertEqual(sanitize_image_path("doc1\\img0.png"), "doc1/img0.png")

        parsed = parse_image_paths("a/1.png; ../escape.png; a/1.png ; b/2.jpg")
        self.assertEqual(parsed, ["a/1.png", "b/2.jpg"])

    def test_resolves_real_fixture_png_into_teams_adaptive_card(self):
        store = LocalDirectoryImageStore(CHARTS_FIXTURE_DIR)
        chunks = [
            AuthorizedChunk(
                chunk_id="c1",
                content="Finance chart",
                document_name="prism-finance-standalone.png",
                source_url="https://contoso.sharepoint.com/sites/test/prism-finance-standalone.png",
                image_path="prism-finance-standalone.png",
                page_number_from=1,
            )
        ]
        images = resolve_authorized_images(chunks, store)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].content_type, "image/png")

        attachments = build_teams_image_attachments(images)
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["contentType"], "application/vnd.microsoft.card.adaptive")
        body = attachments[0]["content"]["body"]
        img_block = next(item for item in body if item["type"] == "Image")
        self.assertTrue(img_block["url"].startswith("data:image/png;base64,"))
        self.assertEqual(
            attachments[0]["content"]["actions"][0]["url"],
            "https://contoso.sharepoint.com/sites/test/prism-finance-standalone.png",
        )


class CustomTeamsBotEndToEndTests(unittest.TestCase):
    def setUp(self):
        deps = BotDependencies(
            retriever=FakeAclRetriever(),
            answer_generator=ExtractiveFallbackAnswerGenerator(),
            image_store=LocalDirectoryImageStore(CHARTS_FIXTURE_DIR),
        )
        self.client = TestClient(create_app(deps))

    def test_health_and_preview_ui(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/preview-ui").status_code, 200)

    def test_missing_user_token_fails_closed_with_zero_images(self):
        resp = self.client.post(
            "/api/messages",
            json={"type": "message", "id": "m0", "text": "Show me the Finance chart"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["aclStatus"], "unauthenticated-fail-closed")
        self.assertEqual(data["text"], MISSING_USER_TOKEN_MESSAGE)
        self.assertEqual(data["attachments"], [])

    def test_user_a_gets_finance_answer_and_inline_image_attachment(self):
        resp = self.client.post(
            "/api/messages",
            headers={"x-ms-user-token": "Bearer token-user-a"},
            json={"type": "message", "id": "m1", "text": "What does the Finance chart PRISM-F82 show?"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["aclStatus"], "authorized")
        self.assertIn("prism-finance-standalone.png", data["text"])
        self.assertEqual(len(data["attachments"]), 1)
        img_block = next(
            b for b in data["attachments"][0]["content"]["body"] if b["type"] == "Image"
        )
        self.assertTrue(img_block["url"].startswith("data:image/png;base64,"))

    def test_user_b_denied_finance_gets_zero_images_no_leakage(self):
        resp = self.client.post(
            "/api/messages",
            headers={"x-ms-user-token": "Bearer token-user-b"},
            json={"type": "message", "id": "m2", "text": "What does the Finance chart PRISM-F82 show?"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["aclStatus"], "authorized-0-hits")
        self.assertEqual(data["text"], NO_ACCESS_MESSAGE)
        self.assertEqual(data["attachments"], [])

    def test_user_b_gets_hr_answer_and_inline_hr_image(self):
        resp = self.client.post(
            "/api/preview",
            json={"question": "Show HR chart PRISM-H94", "user_token": "token-user-b"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["aclStatus"], "authorized")
        self.assertIn("prism-hr-standalone.png", data["text"])
        self.assertEqual(len(data["attachments"]), 1)


if __name__ == "__main__":
    unittest.main()
