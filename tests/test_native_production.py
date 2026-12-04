from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from native_production import (
    ChunkingConfig,
    DEFAULT_EMBEDDING_DIMENSIONS,
    DEFAULT_FOUNDRY_URI,
    DS,
    EmbeddingConfig,
    INDEX,
    INDEXER,
    KB,
    KS,
    SKILLSET,
    UNIFIED_KS,
    configuration,
    cutover,
    deploy,
    ingest,
    kb_cutover_body,
    rollback,
    verify_definition,
)


class NativeProductionConfigurationTests(unittest.TestCase):
    def test_content_understanding_semantic_chunking_embeddings_and_acl_projections(self):
        config = configuration()
        self.assertEqual(config["apiVersion"], "2026-10-01")
        self.assertEqual(config["status"], "local-definitions-only-not-deployed")

        index = config["index"]
        self.assertEqual(index["name"], INDEX)
        self.assertEqual(index["permissionFilterOption"], "enabled")
        fields = {f["name"]: f for f in index["fields"]}
        self.assertTrue(fields["parentId"]["filterable"])
        self.assertTrue(fields["parentId"]["retrievable"])
        for acl_field in ("userIds", "groupIds"):
            self.assertEqual(fields[acl_field]["permissionFilter"], acl_field)
            self.assertTrue(fields[acl_field]["filterable"])
            self.assertFalse(fields[acl_field]["retrievable"])
        self.assertTrue(fields["SharePointSiteUrl"]["sharepointSiteUrl"])
        self.assertFalse(fields["SharePointSiteUrl"]["retrievable"])
        self.assertFalse(fields["metadata_spo_item_path"]["retrievable"])
        self.assertEqual(fields["text_vector"]["dimensions"], DEFAULT_EMBEDDING_DIMENSIONS)
        self.assertFalse(fields["text_vector"]["retrievable"])
        self.assertEqual(index["vectorSearch"]["vectorizers"][0]["kind"], "azureOpenAI")

        skillset = config["skillset"]
        self.assertEqual(skillset["name"], SKILLSET)
        self.assertNotIn("knowledgeStore", skillset)
        self.assertEqual(
            skillset["cognitiveServices"]["@odata.type"],
            "#Microsoft.Azure.Search.AIServicesByIdentity",
        )
        self.assertIsNone(skillset["cognitiveServices"]["identity"])
        self.assertEqual(skillset["cognitiveServices"]["subdomainUrl"], DEFAULT_FOUNDRY_URI)

        cu_skill, embed_skill = skillset["skills"]
        self.assertEqual(cu_skill["@odata.type"], "#Microsoft.Skills.Util.ContentUnderstandingSkill")
        self.assertEqual(cu_skill["inputs"], [{"name": "file_data", "source": "/document/file_data"}])
        self.assertEqual(cu_skill["chunkingProperties"], {
            "method": "semantic", "unit": "tokens", "maximumLength": 500})
        self.assertEqual(cu_skill["modelName"], "gpt-4.1-mini")
        self.assertEqual(cu_skill["modelDeployment"], "gpt-4.1-mini")

        self.assertEqual(embed_skill["@odata.type"], "#Microsoft.Skills.Text.AzureOpenAIEmbeddingSkill")
        self.assertEqual(embed_skill["context"], "/document/text_sections/*")
        self.assertEqual(embed_skill["inputs"], [
            {"name": "text", "source": "/document/text_sections/*/content"}])

        # ACL metadata must never be passed into any skill input
        for skill in skillset["skills"]:
            self.assertNotIn("metadata_user_ids", str(skill))
            self.assertNotIn("metadata_group_ids", str(skill))

        projections = skillset["indexProjections"]
        self.assertEqual(projections["parameters"]["projectionMode"], "skipIndexingParentDocuments")
        selector = projections["selectors"][0]
        self.assertEqual(selector["targetIndexName"], INDEX)
        self.assertEqual(selector["parentKeyFieldName"], "parentId")
        self.assertEqual(selector["sourceContext"], "/document/text_sections/*")
        mapping_by_name = {m["name"]: m["source"] for m in selector["mappings"]}
        self.assertEqual(mapping_by_name["content"], "/document/text_sections/*/content")
        self.assertEqual(mapping_by_name["text_vector"], "/document/text_sections/*/text_vector")
        self.assertEqual(mapping_by_name["userIds"], "/document/metadata_user_ids")
        self.assertEqual(mapping_by_name["groupIds"], "/document/metadata_group_ids")
        self.assertEqual(mapping_by_name["SharePointSiteUrl"], "/document/metadata_spo_site_url")
        self.assertEqual(mapping_by_name["sourceUrl"], "/document/metadata_spo_item_weburi")

        indexer = config["indexer"]
        self.assertEqual(indexer["name"], INDEXER)
        self.assertEqual(indexer["dataSourceName"], DS)
        self.assertTrue(indexer["disabled"])
        self.assertEqual(indexer["schedule"], {"interval": "PT15M"})
        self.assertTrue(indexer["parameters"]["configuration"]["allowSkillsetToReadFileData"])
        self.assertFalse(indexer["parameters"]["configuration"]["failOnUnsupportedContentType"])
        self.assertFalse(indexer["parameters"]["configuration"]["failOnUnprocessableDocument"])
        self.assertEqual(len(indexer["fieldMappings"]), 1)
        self.assertEqual(indexer["fieldMappings"][0]["targetFieldName"], "id")
        self.assertEqual(config["knowledgeSource"]["name"], KS)

    def test_video_extensions_are_rejected_from_sharepoint_cu_indexer(self):
        for ext in (".mp4", "mov", ".MKV", ".webm"):
            with self.subTest(ext=ext), self.assertRaisesRegex(ValueError, "Video extension"):
                configuration(extensions=(".docx", ext))

    def test_opt_out_of_vectors_and_image_descriptions(self):
        config = configuration(
            enable_vector_search=False,
            description_model_name=None,
            description_model_deployment=None,
            chunking=ChunkingConfig(method="fixedSize", maximum_length=1500, overlap_length=200),
            schedule_interval=None,
        )
        self.assertNotIn("vectorSearch", config["index"])
        field_names = {f["name"] for f in config["index"]["fields"]}
        self.assertNotIn("text_vector", field_names)
        self.assertEqual(len(config["skillset"]["skills"]), 1)
        cu_skill = config["skillset"]["skills"][0]
        self.assertNotIn("modelName", cu_skill)
        self.assertNotIn("modelDeployment", cu_skill)
        self.assertIsNone(config["indexer"]["schedule"])
        self.assertEqual(cu_skill["chunkingProperties"], {
            "method": "fixedSize", "unit": "characters",
            "maximumLength": 1500, "overlapLength": 200,
        })

    def test_invalid_chunking_and_mismatched_model_pair_rejected(self):
        with self.assertRaises(ValueError):
            configuration(description_model_name="gpt-4.1-mini", description_model_deployment=None)
        with self.assertRaises(ValueError):
            configuration(chunking=ChunkingConfig(method="semantic", maximum_length=500, overlap_length=50))
        with self.assertRaises(ValueError):
            configuration(chunking=ChunkingConfig(method="fixedSize", maximum_length=1000, overlap_length=500))
        with self.assertRaises(ValueError):
            configuration(schedule_interval="every-5-mins")
        with self.assertRaises(ValueError):
            configuration(embedding=EmbeddingConfig(resource_uri="https://example.com/"))

    def test_verify_definition_redacts_datasource_connection_and_catches_scope_drift(self):
        desired = configuration()["datasource"]
        actual = deepcopy(desired)
        actual["credentials"]["connectionString"] = None
        verify_definition(actual, desired, "datasource")
        actual["container"]["query"] = "includeLibrariesInSite=https://other"
        with self.assertRaises(ValueError):
            verify_definition(actual, desired, "datasource")

    def test_kb_cutover_body_enforces_etag_and_expected_current_source(self):
        baseline = {
            "name": KB,
            "models": [],
            "outputMode": "extractiveData",
            "retrievalReasoningEffort": {"kind": "minimal"},
            "knowledgeSources": [{"name": UNIFIED_KS}],
            "description": "keep",
            "@odata.etag": '"etag-1"',
        }
        body, etag = kb_cutover_body(baseline)
        self.assertEqual(body["knowledgeSources"], [{"name": KS}])
        self.assertEqual(body["description"], "keep")
        self.assertEqual(etag, '"etag-1"')
        for bad in (
            {"name": "other-kb"},
            {"knowledgeSources": [{"name": "unexpected-ks"}]},
            {"@odata.etag": None},
            {"models": [{"name": "extra"}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                kb_cutover_body({**deepcopy(baseline), **bad})

    def test_deploy_blocks_on_collision_before_any_put(self):
        config = configuration()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "native-prod-preflight.json").write_text(
                json.dumps({"status": "success", "definitions": config}), encoding="utf-8")

            def fake_search(method, path, body=None):
                self.assertEqual(method, "GET")
                if path.startswith("indexes"):
                    return {"value": [{"name": INDEX}]}
                return {"value": []}

            with patch("native_production.EVIDENCE", Path(directory)), \
                    patch("native_production.search", side_effect=fake_search):
                with self.assertRaisesRegex(ValueError, "collision"):
                    deploy(Mock(value={}), config)

    def test_ingest_enables_once_and_accepts_projected_chunk_count_gte_source_items(self):
        config = configuration()
        indexer_with_etag = {**deepcopy(config["indexer"]), "@odata.etag": '"ix-etag"'}
        statuses = iter([
            {"executionHistory": [], "lastResult": None},
            {"executionHistory": [{}], "lastResult": {
                "status": "success", "itemsProcessed": 7, "itemsFailed": 0,
                "endTime": "2026-12-01T00:00:00Z"}},
        ])

        def fake_search(method, path, body=None):
            self.assertEqual(method, "GET")
            if path == "indexers/" + INDEXER:
                return indexer_with_etag
            if path == "indexers/" + INDEXER + "/status":
                return next(statuses)
            if path == "indexes/" + INDEX + "/stats":
                return {"documentCount": 24}
            raise AssertionError(path)

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "native-prod-deploy.json").write_text(
                json.dumps({"status": "success"}), encoding="utf-8")
            journal = Mock(value={})
            with patch("native_production.EVIDENCE", Path(directory)), \
                    patch("native_production.search", side_effect=fake_search), \
                    patch("native_production.conditional_search_put") as put:
                ingest(journal, config, poll_interval_seconds=0)
            put.assert_called_once()
            path, body, etag = put.call_args.args
            self.assertEqual(path, "indexers/" + INDEXER)
            self.assertFalse(body["disabled"])
            self.assertEqual(etag, '"ix-etag"')
            self.assertEqual(journal.value["stats"]["documentCount"], 24)

    def test_cutover_requires_verified_ingest_and_rollback_rejects_concurrent_kb_edit(self):
        config = configuration()
        with tempfile.TemporaryDirectory() as directory:
            with patch("native_production.EVIDENCE", Path(directory)), \
                    patch("native_production.search") as network:
                with self.assertRaisesRegex(ValueError, "Verified ingestion required"):
                    cutover(Mock(value={}), config)
                network.assert_not_called()

            before = {
                "name": KB, "models": [], "outputMode": "extractiveData",
                "retrievalReasoningEffort": {"kind": "minimal"},
                "knowledgeSources": [{"name": UNIFIED_KS}], "@odata.etag": '"b"',
            }
            after = {**deepcopy(before), "knowledgeSources": [{"name": KS}], "@odata.etag": '"a"'}
            (Path(directory) / "native-prod-cutover.json").write_text(
                json.dumps({"status": "success", "kbBefore": before, "kbAfter": after}),
                encoding="utf-8")
            drifted = {**deepcopy(after), "knowledgeSources": [{"name": "other"}]}
            with patch("native_production.EVIDENCE", Path(directory)), \
                    patch("native_production.search", return_value=drifted), \
                    patch("native_production.conditional_search_put") as put:
                with self.assertRaises(ValueError):
                    rollback(Mock(value={}))
                put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
