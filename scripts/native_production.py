"""Production-grade native SharePoint + Content Understanding pipeline.

Generates and manages Azure AI Search REST API 2026-10-01 objects for:
- Document & image ingestion via SharePoint Indexer + ContentUnderstandingSkill
  (layout-aware semantic chunking + optional built-in image descriptions),
- Optional AzureOpenAIEmbeddingSkill + HNSW vectorSearch + query vectorizer for
  hybrid + semantic retrieval,
- One-to-many indexProjections propagating SharePoint ACLs (userIds, groupIds,
  SharePointSiteUrl) and location metadata onto every chunk,
- Production indexer settings (allowSkillsetToReadFileData, incremental schedule,
  bounded fault tolerance),
- Stage-driven preflight / deploy / ingest / cutover / rollback with strict
  ETag concurrency guards and readback verification.

Inert by default: only `definitions` runs without `--execute-approved`.
"""

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time

from indexed_verify import matches
from native_agent_deploy import CLIENT, KB
from native_chart_live import conditional_search_put, permission_signature, verify_identity
from native_indexer_experiment import (
    GRAPH, LIBRARIES, MI_CLIENT, SITE, SITE_ID, TENANT, VERSION,
    require, request, search, status_evidence,
)
from native_unified import KS as UNIFIED_KS

PREFIX = "teams-acl-demo-sp-native-prod"
INDEX = PREFIX + "-index"
DS = PREFIX + "-ds"
INDEXER = PREFIX + "-indexer"
SKILLSET = PREFIX + "-skillset"
KS = PREFIX + "-ks"
EVIDENCE = Path(__file__).resolve().parents[1] / ".azure" / "indexed"

DEFAULT_FOUNDRY_URI = "https://admin-3283-resource.services.ai.azure.com"
DEFAULT_DESCRIPTION_MODEL = "gpt-6-luna"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-large"
DEFAULT_EMBEDDING_DIMENSIONS = 3072
DEFAULT_SCHEDULE_INTERVAL = "PT15M"

# Formats supported by BOTH SharePoint Indexer and AI Search ContentUnderstandingSkill.
SUPPORTED_CU_DOCUMENT_EXTENSIONS = (
    ".docx", ".xlsx", ".pptx", ".pdf",
    ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff",
    ".html", ".txt", ".md", ".rtf", ".eml",
)

# Video formats are NOT supported by SharePoint Indexer or ContentUnderstandingSkill.
UNSUPPORTED_VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".wmv", ".asf", ".flv", ".webm",
})

_ISO_DURATION_RE = re.compile(r"^PT(?:\d+H)?(?:\d+M)?(?:\d+S)?$|^P\d+D$")


@dataclass(frozen=True)
class ChunkingConfig:
    method: str = "semantic"
    maximum_length: int = 500
    overlap_length: int = 0

    def to_skill_payload(self):
        require(self.method in ("semantic", "fixedSize"),
                "chunking method must be 'semantic' or 'fixedSize'")
        if self.method == "semantic":
            require(100 <= self.maximum_length <= 8000,
                    "semantic chunking maximumLength must be between 100 and 8000 tokens")
            require(self.overlap_length == 0,
                    "semantic chunking does not support non-zero overlapLength")
            return {
                "method": "semantic",
                "unit": "tokens",
                "maximumLength": self.maximum_length,
            }
        require(300 <= self.maximum_length <= 50000,
                "fixedSize chunking maximumLength must be between 300 and 50000 characters")
        require(0 <= self.overlap_length < self.maximum_length // 2,
                "fixedSize overlapLength must be >= 0 and < half of maximumLength")
        return {
            "method": "fixedSize",
            "unit": "characters",
            "maximumLength": self.maximum_length,
            "overlapLength": self.overlap_length,
        }


@dataclass(frozen=True)
class EmbeddingConfig:
    resource_uri: str = DEFAULT_FOUNDRY_URI
    deployment_id: str = DEFAULT_EMBEDDING_MODEL
    model_name: str = DEFAULT_EMBEDDING_MODEL
    dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS

    def validate(self):
        require(self.resource_uri.startswith("https://") and not self.resource_uri.endswith("/"),
                "embedding resource_uri must be an HTTPS origin without trailing slash")
        require(bool(self.deployment_id) and bool(self.model_name),
                "embedding deployment_id and model_name are required")
        require(isinstance(self.dimensions, int) and self.dimensions > 0,
                "embedding dimensions must be a positive integer")


def _validate_extensions(extensions):
    normalized = []
    seen = set()
    for raw in extensions:
        ext = raw.strip().lower()
        if not ext.startswith("."):
            ext = "." + ext
        require(ext not in UNSUPPORTED_VIDEO_EXTENSIONS,
                f"Video extension '{ext}' is not supported by SharePoint Indexer or "
                "ContentUnderstandingSkill; handle videos in a separate async pipeline.")
        require(ext in SUPPORTED_CU_DOCUMENT_EXTENSIONS,
                f"Unsupported extension '{ext}' for SharePoint + ContentUnderstandingSkill")
        if ext not in seen:
            seen.add(ext)
            normalized.append(ext)
    require(bool(normalized), "At least one supported file extension is required")
    return tuple(normalized)


def _validate_schedule(interval):
    if interval is None:
        return None
    require(isinstance(interval, str) and bool(_ISO_DURATION_RE.match(interval))
            and interval != "PT",
            "schedule_interval must be an ISO-8601 duration such as 'PT15M' or 'PT1H'")
    return {"interval": interval}


DEFAULT_IMAGE_STORE_CONTAINER = "native-prod-images"
_STORAGE_RESOURCE_ID_RE = re.compile(
    r"^/subscriptions/[0-9a-fA-F-]+/resourceGroups/[^/]+/providers/Microsoft\.Storage/storageAccounts/[a-z0-9]{3,24}$"
)
_BLOB_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$")


def _validate_image_store(storage_resource_id, container):
    if storage_resource_id is None:
        return None, None
    require(
        isinstance(storage_resource_id, str)
        and bool(_STORAGE_RESOURCE_ID_RE.match(storage_resource_id)),
        "knowledge_store_storage_resource_id must be a valid Azure Storage ARM resource ID "
        "(use Managed Identity ResourceId, never storage account keys)",
    )
    require(
        isinstance(container, str) and bool(_BLOB_CONTAINER_RE.match(container)) and "--" not in container,
        "knowledge_store_container must be a valid lowercase Azure Blob container name (3-63 chars)",
    )
    return storage_resource_id, container


def configuration(
    *,
    foundry_uri=DEFAULT_FOUNDRY_URI,
    description_model_name=DEFAULT_DESCRIPTION_MODEL,
    description_model_deployment=DEFAULT_DESCRIPTION_MODEL,
    chunking=None,
    embedding=None,
    enable_vector_search=True,
    extensions=SUPPORTED_CU_DOCUMENT_EXTENSIONS,
    schedule_interval=DEFAULT_SCHEDULE_INTERVAL,
    batch_size=4,
    max_failed_items=5,
    max_failed_items_per_batch=1,
    disabled=True,
    knowledge_store_storage_resource_id=None,
    knowledge_store_container=DEFAULT_IMAGE_STORE_CONTAINER,
):
    """Build production-grade SharePoint Indexer + ContentUnderstandingSkill definitions."""
    require(foundry_uri.startswith("https://") and not foundry_uri.endswith("/"),
            "foundry_uri must be an HTTPS Foundry endpoint without trailing slash")
    require((description_model_name is None) == (description_model_deployment is None),
            "description_model_name and description_model_deployment must both be set or both omitted")
    require(isinstance(batch_size, int) and 1 <= batch_size <= 100,
            "batch_size must be between 1 and 100")
    require(isinstance(max_failed_items, int) and max_failed_items >= -1,
            "max_failed_items must be >= -1")
    require(isinstance(max_failed_items_per_batch, int) and max_failed_items_per_batch >= -1,
            "max_failed_items_per_batch must be >= -1")

    chunking_cfg = chunking or ChunkingConfig()
    chunking_payload = chunking_cfg.to_skill_payload()
    validated_extensions = _validate_extensions(extensions)
    schedule = _validate_schedule(schedule_interval)
    storage_resource_id, image_container = _validate_image_store(
        knowledge_store_storage_resource_id, knowledge_store_container)

    embedding_cfg = None
    if enable_vector_search:
        embedding_cfg = embedding or EmbeddingConfig(resource_uri=foundry_uri)
        embedding_cfg.validate()

    semantic_name = "native-prod-semantic"
    vector_profile = "native-prod-hnsw-profile"
    vector_algorithm = "native-prod-hnsw"
    vectorizer_name = "native-prod-aoai-vectorizer"

    fields = [
        {"name": "id", "type": "Edm.String", "key": True,
         "searchable": True, "analyzer": "keyword"},
        # SharePoint chunk maintenance reads parentId via $select on update/delete.
        {"name": "parentId", "type": "Edm.String", "filterable": True, "retrievable": True},
        {"name": "content", "type": "Edm.String", "searchable": True},
        {"name": "pageNumberFrom", "type": "Edm.Int32", "filterable": True, "retrievable": True},
        {"name": "pageNumberTo", "type": "Edm.Int32", "filterable": True, "retrievable": True},
        {"name": "ordinalPosition", "type": "Edm.Int32", "filterable": True, "retrievable": True},
        {"name": "metadata_spo_item_name", "type": "Edm.String",
         "searchable": True, "retrievable": True},
        {"name": "metadata_spo_item_path", "type": "Edm.String",
         "filterable": True, "retrievable": False},
        {"name": "sourceUrl", "type": "Edm.String", "retrievable": True},
        {"name": "SharePointSiteUrl", "type": "Edm.String", "sharepointSiteUrl": True,
         "filterable": True, "retrievable": False},
    ] + (
        [{"name": "imagePath", "type": "Edm.String", "searchable": False,
          "filterable": False, "retrievable": True}]
        if storage_resource_id is not None else []
    ) + [
        {"name": name, "type": "Collection(Edm.String)", "permissionFilter": name,
         "filterable": True, "retrievable": False}
        for name in ("userIds", "groupIds")
    ]

    if embedding_cfg is not None:
        fields.append({
            "name": "text_vector",
            "type": "Collection(Edm.Single)",
            "searchable": True,
            "retrievable": False,
            "dimensions": embedding_cfg.dimensions,
            "vectorSearchProfile": vector_profile,
        })

    index = {
        "name": INDEX,
        "fields": fields,
        "permissionFilterOption": "enabled",
        "sharePointConnectorAppRegistration": {
            "applicationId": CLIENT,
            "tenantId": TENANT,
            "federatedCredentialId": MI_CLIENT,
        },
        "semantic": {
            "defaultConfiguration": semantic_name,
            "configurations": [{
                "name": semantic_name,
                "prioritizedFields": {
                    "titleField": {"fieldName": "metadata_spo_item_name"},
                    "prioritizedContentFields": [{"fieldName": "content"}],
                },
            }],
        },
    }
    if embedding_cfg is not None:
        index["vectorSearch"] = {
            "algorithms": [{
                "name": vector_algorithm,
                "kind": "hnsw",
                "hnswParameters": {"metric": "cosine"},
            }],
            "vectorizers": [{
                "name": vectorizer_name,
                "kind": "azureOpenAI",
                "azureOpenAIParameters": {
                    "resourceUri": embedding_cfg.resource_uri,
                    "deploymentId": embedding_cfg.deployment_id,
                    "modelName": embedding_cfg.model_name,
                },
            }],
            "profiles": [{
                "name": vector_profile,
                "algorithm": vector_algorithm,
                "vectorizer": vectorizer_name,
            }],
        }

    cu_skill = {
        "@odata.type": "#Microsoft.Skills.Util.ContentUnderstandingSkill",
        "name": "content-understanding-extract-and-chunk",
        "context": "/document",
        "extractionOptions": ["images", "locationMetadata"],
        "chunkingProperties": chunking_payload,
        "inputs": [{"name": "file_data", "source": "/document/file_data"}],
        "outputs": [
            {"name": "text_sections", "targetName": "text_sections"},
            {"name": "normalized_images", "targetName": "normalized_images"},
        ],
    }
    if description_model_name is not None:
        cu_skill["modelName"] = description_model_name
        cu_skill["modelDeployment"] = description_model_deployment

    skills = [cu_skill]
    projection_mappings = [
        {"name": "content", "source": "/document/text_sections/*/content"},
        {"name": "pageNumberFrom", "source": "/document/text_sections/*/locationMetadata/pageNumberFrom"},
        {"name": "pageNumberTo", "source": "/document/text_sections/*/locationMetadata/pageNumberTo"},
        {"name": "ordinalPosition", "source": "/document/text_sections/*/locationMetadata/ordinalPosition"},
        {"name": "metadata_spo_item_name", "source": "/document/metadata_spo_item_name"},
        {"name": "metadata_spo_item_path", "source": "/document/metadata_spo_item_path"},
        {"name": "sourceUrl", "source": "/document/metadata_spo_item_weburi"},
        {"name": "userIds", "source": "/document/metadata_user_ids"},
        {"name": "groupIds", "source": "/document/metadata_group_ids"},
        {"name": "SharePointSiteUrl", "source": "/document/metadata_spo_site_url"},
    ]
    if storage_resource_id is not None:
        projection_mappings.append(
            {"name": "imagePath", "source": "/document/text_sections/*/imagePath"})

    if embedding_cfg is not None:
        skills.append({
            "@odata.type": "#Microsoft.Skills.Text.AzureOpenAIEmbeddingSkill",
            "name": "embed-content-understanding-chunks",
            "context": "/document/text_sections/*",
            "resourceUri": embedding_cfg.resource_uri,
            "deploymentId": embedding_cfg.deployment_id,
            "modelName": embedding_cfg.model_name,
            "dimensions": embedding_cfg.dimensions,
            "inputs": [{"name": "text", "source": "/document/text_sections/*/content"}],
            "outputs": [{"name": "embedding", "targetName": "text_vector"}],
        })
        projection_mappings.insert(
            1, {"name": "text_vector", "source": "/document/text_sections/*/text_vector"})

    skillset = {
        "name": SKILLSET,
        "description": (
            "Production Content Understanding semantic chunking + optional image descriptions "
            "+ optional chunk embeddings + ACL index projections"
            + ("; private Blob knowledgeStore file projection for normalized_images."
               if storage_resource_id is not None else "; no knowledgeStore.")
        ),
        "skills": skills,
        "cognitiveServices": {
            "@odata.type": "#Microsoft.Azure.Search.AIServicesByIdentity",
            "subdomainUrl": foundry_uri,
            "identity": None,
        },
        "indexProjections": {
            "selectors": [{
                "targetIndexName": INDEX,
                "parentKeyFieldName": "parentId",
                "sourceContext": "/document/text_sections/*",
                "mappings": projection_mappings,
            }],
            "parameters": {"projectionMode": "skipIndexingParentDocuments"},
        },
    }
    if storage_resource_id is not None:
        skillset["knowledgeStore"] = {
            "storageConnectionString": f"ResourceId={storage_resource_id};",
            "projections": [{
                "tables": [],
                "objects": [],
                "files": [{
                    "storageContainer": image_container,
                    "source": "/document/normalized_images/*",
                }],
            }],
        }

    datasource = {
        "name": DS,
        "type": "sharepoint",
        "indexerPermissionOptions": ["userIds", "groupIds"],
        "credentials": {"connectionString": (
            f"SharePointOnlineEndpoint={SITE};ApplicationId={CLIENT};"
            f"FederatedCredentialApplicationId={MI_CLIENT};TenantId={TENANT}")},
        "container": {"name": "useQuery", "query": ";".join(
            "includeLibrary=" + SITE + "/" + library for _, library, _, _ in LIBRARIES)},
    }

    indexer = {
        "name": INDEXER,
        "dataSourceName": DS,
        "targetIndexName": INDEX,
        "skillsetName": SKILLSET,
        "disabled": disabled,
        "schedule": schedule,
        "parameters": {
            "batchSize": batch_size,
            "maxFailedItems": max_failed_items,
            "maxFailedItemsPerBatch": max_failed_items_per_batch,
            "configuration": {
                "allowSkillsetToReadFileData": True,
                "indexedFileNameExtensions": ",".join(validated_extensions),
                "dataToExtract": "contentAndMetadata",
                "parsingMode": "default",
                "failOnUnsupportedContentType": False,
                "failOnUnprocessableDocument": False,
            },
        },
        "fieldMappings": [{
            "sourceFieldName": "metadata_spo_site_library_item_id",
            "targetFieldName": "id",
            "mappingFunction": {"name": "base64Encode"},
        }],
    }

    source_data_fields = [
        "id", "parentId", "metadata_spo_item_name", "sourceUrl",
        "pageNumberFrom", "pageNumberTo", "content",
    ]
    if storage_resource_id is not None:
        source_data_fields.append("imagePath")

    knowledge_source = {
        "name": KS,
        "kind": "searchIndex",
        "searchIndexParameters": {
            "searchIndexName": INDEX,
            "semanticConfigurationName": semantic_name,
            "searchFields": [{"name": "content"}],
            "sourceDataFields": [{"name": name} for name in source_data_fields],
        },
    }

    return {
        "apiVersion": VERSION,
        "status": "local-definitions-only-not-deployed",
        "index": index,
        "skillset": skillset,
        "datasource": datasource,
        "indexer": indexer,
        "knowledgeSource": knowledge_source,
    }


def verify_definition(actual, expected, kind):
    desired = deepcopy(expected)
    if kind == "datasource":
        # Search deliberately omits connection strings from GET responses.
        require(actual.get("credentials", {}).get("connectionString") is None,
                "Unexpected datasource credential visibility")
        desired["credentials"]["connectionString"] = None
    matches(actual, desired)


def kb_cutover_body(actual, *, expected_current_ks=UNIFIED_KS):
    """Build an ETag-guarded KB update switching from the expected KS to the prod KS."""
    require(actual.get("name") == KB
            and actual.get("models") == []
            and actual.get("outputMode") == "extractiveData"
            and actual.get("retrievalReasoningEffort") == {"kind": "minimal"},
            "Native KB retrieval settings changed unexpectedly")
    sources = actual.get("knowledgeSources", [])
    require(len(sources) == 1 and sources[0].get("name") == expected_current_ks,
            f"Expected KB to route exclusively to '{expected_current_ks}' before cutover")
    require(isinstance(actual.get("@odata.etag"), str) and actual["@odata.etag"],
            "Fresh KB ETag required")
    body = deepcopy(actual)
    etag = body.pop("@odata.etag")
    body.pop("@odata.context", None)
    body["knowledgeSources"] = [{"name": KS}]
    return body, etag


class Journal:
    def __init__(self, stage):
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.path = EVIDENCE / f"native-prod-{stage}.json"
        require(not self.path.exists(), f"Existing stage evidence at {self.path}; no blind replay")
        self.value = {
            "status": "in-progress",
            "stage": stage,
            "startedAt": datetime.now(timezone.utc).isoformat(),
            "attempts": [],
        }
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.value, indent=2), encoding="utf-8")

    def attempt(self, operation):
        self.value["attempts"].append(
            {"operation": operation, "at": datetime.now(timezone.utc).isoformat()})
        self.save()


def preflight(journal, config, *, expected_current_ks=UNIFIED_KS):
    """Read-only verification of name isolation, KB state, and SharePoint library ACLs."""
    for collection in ("indexes", "skillsets", "datasources", "indexers", "knowledgesources"):
        listing = search("GET", collection + "?$select=name")
        require(not listing.get("@odata.nextLink")
                and not any(x["name"].startswith(PREFIX) for x in listing["value"]),
                f"Production object collision or incomplete listing in {collection}")
    kb = search("GET", "knowledgebases/" + KB)
    kb_cutover_body(kb, expected_current_ks=expected_current_ks)
    journal.value["before"] = {"kb": kb}
    journal.value["sources"] = []
    for _, library, list_id, _ in LIBRARIES:
        drive = request("GET", GRAPH + f"sites/{SITE_ID}/lists/{list_id}/drive?$select=id,name,webUrl")
        require(drive["name"] == library
                and drive["webUrl"].lower() == (SITE + "/" + library).lower(),
                f"Unexpected source library: {library}")
        base = GRAPH + "drives/" + drive["id"]
        permissions = request("GET", base + "/root/permissions")
        journal.value["sources"].append({
            "library": library,
            "drive": drive,
            "permissionCount": len(permissions.get("value", [])),
            "permissionSignatureSize": len(permission_signature(permissions)),
        })
        journal.save()
    journal.value["definitions"] = config


def deploy(journal, config):
    """Create production objects in inert (disabled indexer) state and verify readback."""
    preflight_path = EVIDENCE / "native-prod-preflight.json"
    require(preflight_path.exists(), "Completed preflight required before deploy")
    previous = json.loads(preflight_path.read_text(encoding="utf-8"))
    require(previous["status"] == "success", "Preflight incomplete")
    require(previous["definitions"] == config, "Definitions changed after preflight")
    for collection in ("indexes", "skillsets", "datasources", "indexers", "knowledgesources"):
        listing = search("GET", collection + "?$select=name")
        require(not listing.get("@odata.nextLink")
                and not any(x["name"].startswith(PREFIX) for x in listing["value"]),
                f"Production object collision in {collection}")
    journal.value["created"] = []
    for collection, key in (
        ("indexes", "index"),
        ("skillsets", "skillset"),
        ("datasources", "datasource"),
        ("indexers", "indexer"),
        ("knowledgesources", "knowledgeSource"),
    ):
        body = config[key]
        path = collection + "/" + body["name"]
        journal.attempt("create-" + path)
        search("PUT", path, body)
        readback = search("GET", path)
        verify_definition(readback, body, key)
        journal.value["created"].append({"collection": collection, "name": body["name"]})
        journal.save()


def ingest(journal, config, *, poll_timeout_seconds=900, poll_interval_seconds=10):
    """Enable the production indexer once, poll initial run, and verify chunk projection count."""
    deploy_path = EVIDENCE / "native-prod-deploy.json"
    require(deploy_path.exists(), "Completed deploy required before ingest")
    prior = json.loads(deploy_path.read_text(encoding="utf-8"))
    require(prior["status"] == "success", "Deployment incomplete")
    actual = search("GET", "indexers/" + INDEXER)
    matches(actual, config["indexer"])
    state = search("GET", "indexers/" + INDEXER + "/status")
    require(not state.get("executionHistory") and not state.get("lastResult"),
            "Production ingestion already started; no duplicate model work")
    enabled = deepcopy(actual)
    etag = enabled.pop("@odata.etag")
    enabled.pop("@odata.context", None)
    enabled["disabled"] = False
    journal.attempt("enable-prod-initial-ingestion")
    conditional_search_put("indexers/" + INDEXER, enabled, etag)

    deadline = time.monotonic() + poll_timeout_seconds
    while True:
        state = search("GET", "indexers/" + INDEXER + "/status")
        journal.value["execution"] = status_evidence(state)
        journal.save()
        last = state.get("lastResult")
        if last and last.get("endTime"):
            break
        require(time.monotonic() < deadline, "Observation deadline; do not resubmit ingestion")
        time.sleep(poll_interval_seconds)

    max_failed = config["indexer"]["parameters"]["maxFailedItems"]
    items_processed = last.get("itemsProcessed", 0)
    items_failed = last.get("itemsFailed", 0)
    require(last["status"] == "success" and items_processed > 0
            and (max_failed == -1 or items_failed <= max_failed),
            "Production ingestion failed or exceeded maxFailedItems; KB remains unchanged")

    stats_deadline = time.monotonic() + 120
    while True:
        stats = search("GET", "indexes/" + INDEX + "/stats")
        journal.value["stats"] = stats
        journal.save()
        # With indexProjections, projected chunk count must be >= processed source items.
        if stats.get("documentCount", 0) >= items_processed:
            break
        require(time.monotonic() < stats_deadline,
                "Projected chunk count still below processed source count; do not switch KB")
        time.sleep(5)


def cutover(journal, config, *, expected_current_ks=UNIFIED_KS):
    """Switch KB to the production KS after verified ingestion."""
    ingest_path = EVIDENCE / "native-prod-ingest.json"
    require(ingest_path.exists(), "Verified ingestion required before cutover")
    ingest_evidence = json.loads(ingest_path.read_text(encoding="utf-8"))
    require(ingest_evidence["status"] == "success"
            and ingest_evidence.get("stats", {}).get("documentCount", 0) > 0,
            "Verified non-empty chunk index required before cutover")
    stats = search("GET", "indexes/" + INDEX + "/stats")
    require(stats.get("documentCount", 0) > 0, "Production index is empty")

    for collection, key in (
        ("indexes", "index"),
        ("skillsets", "skillset"),
        ("datasources", "datasource"),
        ("knowledgesources", "knowledgeSource"),
    ):
        verify_definition(search("GET", collection + "/" + config[key]["name"]), config[key], key)

    kb = search("GET", "knowledgebases/" + KB)
    body, etag = kb_cutover_body(kb, expected_current_ks=expected_current_ks)
    journal.value["kbBefore"] = kb
    journal.attempt("switch-kb-to-prod-ks")
    conditional_search_put("knowledgebases/" + KB, body, etag)
    journal.value["kbAfter"] = search("GET", "knowledgebases/" + KB)
    matches(journal.value["kbAfter"], body)
    journal.save()


def rollback(journal):
    """Restore KB to pre-cutover state and pause production indexer; refuse concurrent edits."""
    cutover_path = EVIDENCE / "native-prod-cutover.json"
    require(cutover_path.exists(), "Completed cutover evidence required for rollback")
    migration = json.loads(cutover_path.read_text(encoding="utf-8"))
    require(migration["status"] == "success", "Cutover state incomplete")

    actual_kb = search("GET", "knowledgebases/" + KB)
    expected_current = deepcopy(migration["kbAfter"])
    expected_current.pop("@odata.context", None)
    expected_current.pop("@odata.etag", None)
    matches(actual_kb, expected_current)

    restored = deepcopy(migration["kbBefore"])
    restored.pop("@odata.context", None)
    restored.pop("@odata.etag", None)
    journal.attempt("restore-kb-before-prod-cutover")
    conditional_search_put("knowledgebases/" + KB, restored, actual_kb["@odata.etag"])
    journal.value["restoredKb"] = search("GET", "knowledgebases/" + KB)
    matches(journal.value["restoredKb"], restored)
    journal.save()

    actual_indexer = search("GET", "indexers/" + INDEXER)
    if not actual_indexer.get("disabled"):
        paused = deepcopy(actual_indexer)
        etag = paused.pop("@odata.etag")
        paused.pop("@odata.context", None)
        paused["disabled"] = True
        journal.attempt("pause-prod-indexer")
        conditional_search_put("indexers/" + INDEXER, paused, etag)
    journal.value["prodIndexer"] = search("GET", "indexers/" + INDEXER)
    require(journal.value["prodIndexer"]["disabled"] is True, "Production indexer pause not verified")


def _config_from_args(args):
    chunking = ChunkingConfig(
        method=args.chunk_method,
        maximum_length=args.chunk_max_length,
        overlap_length=args.chunk_overlap,
    )
    embedding = None
    if not args.no_vectors:
        embedding = EmbeddingConfig(
            resource_uri=args.foundry_uri,
            deployment_id=args.embedding_deployment,
            model_name=args.embedding_model,
            dimensions=args.embedding_dimensions,
        )
    return configuration(
        foundry_uri=args.foundry_uri,
        description_model_name=None if args.no_image_descriptions else args.description_model,
        description_model_deployment=(
            None if args.no_image_descriptions else args.description_deployment),
        chunking=chunking,
        embedding=embedding,
        enable_vector_search=not args.no_vectors,
        schedule_interval=None if args.schedule == "none" else args.schedule,
        batch_size=args.batch_size,
        knowledge_store_storage_resource_id=args.image_store_resource_id,
        knowledge_store_container=args.image_store_container,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage", choices=("definitions", "preflight", "deploy", "ingest", "cutover", "rollback"))
    parser.add_argument("--execute-approved", action="store_true")
    parser.add_argument("--foundry-uri", default=DEFAULT_FOUNDRY_URI)
    parser.add_argument("--description-model", default=DEFAULT_DESCRIPTION_MODEL)
    parser.add_argument("--description-deployment", default=DEFAULT_DESCRIPTION_MODEL)
    parser.add_argument("--no-image-descriptions", action="store_true")
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--embedding-deployment", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--embedding-dimensions", type=int, default=DEFAULT_EMBEDDING_DIMENSIONS)
    parser.add_argument("--no-vectors", action="store_true")
    parser.add_argument("--chunk-method", choices=("semantic", "fixedSize"), default="semantic")
    parser.add_argument("--chunk-max-length", type=int, default=500)
    parser.add_argument("--chunk-overlap", type=int, default=0)
    parser.add_argument(
        "--image-store-resource-id",
        default=None,
        help="Optional Azure Storage ARM resource ID to enable private Blob knowledgeStore "
             "file projections for normalized_images + imagePath index field.",
    )
    parser.add_argument(
        "--image-store-container",
        default=DEFAULT_IMAGE_STORE_CONTAINER,
        help="Blob container name for knowledgeStore normalized_images file projection.",
    )
    parser.add_argument("--schedule", default=DEFAULT_SCHEDULE_INTERVAL)
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()

    config = _config_from_args(args)
    if args.stage == "definitions":
        print(json.dumps(config, indent=2))
        return

    require(args.execute_approved, "Explicit approved stage required")
    verify_identity()
    journal = Journal(args.stage)
    try:
        if args.stage == "preflight":
            preflight(journal, config)
        elif args.stage == "deploy":
            deploy(journal, config)
        elif args.stage == "ingest":
            ingest(journal, config)
        elif args.stage == "cutover":
            cutover(journal, config)
        elif args.stage == "rollback":
            rollback(journal)
        journal.value.update(status="success", completedAt=datetime.now(timezone.utc).isoformat())
        journal.save()
    except Exception as error:
        journal.value.update(status="failed-no-automatic-retry", error=str(error))
        journal.save()
        raise
    print(json.dumps({"status": "success", "evidence": str(journal.path)}))


if __name__ == "__main__":
    main()
