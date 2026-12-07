"""Dual-layer retrieval recall & ACL evaluation engine for Azure AI Search + Foundry KB.

Implements the architecture documented in ``README-EVALUATION.md``:
- Layer 1 (Deterministic / Free):
  * Microsoft ``azure.ai.evaluation.DocumentRetrievalEvaluator`` (NDCG@3, XDCG@3, Fidelity, Holes)
  * ``StandardIRMetricsEvaluator`` (Recall@K, Precision@K, HitRate@K, MRR@10, MAP@10, NDCG@5/10)
  * ``AclLeakageEvaluator`` (hard redline: ``acl_leakage_count == 0``)
  * ``LatencyAndCostEvaluator`` (latency_ms, P50/P95, Semantic Ranker call count)
- Aggregation & Diagnostics:
  * Modality slice breakdown (``text``, ``table``, ``image``, ``acl_negative``)
  * Paired significance testing (two-sided paired randomization + Student t-stat)
  * Automatic Bad Case root-cause diagnosis
  * Pass/Fail quality gate evaluation
- Execution Backends:
  * ``offline``: Deterministic simulator over the 7 real SharePoint test fixtures with strict ACL enforcement
  * ``live``: Queries live ``search-service-ypy2`` via Mode B (Knowledge Base Retrieve) and/or Mode A (Direct Search API)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from azure.ai.evaluation import DocumentRetrievalEvaluator  # type: ignore
except Exception:  # pragma: no cover - fallback only if SDK missing
    DocumentRetrievalEvaluator = None  # type: ignore

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET_PATH = REPO_ROOT / "tests" / "fixtures" / "evaluation" / "golden_dataset.jsonl"
DEFAULT_REPORTS_DIR = REPO_ROOT / ".azure" / "eval_reports"

SEARCH_ENDPOINT = "https://search-service-ypy2.search.windows.net"
SEARCH_API_VERSION = "2026-10-01"
PROD_INDEX_NAME = "teams-acl-demo-sp-native-prod-index"
PROD_KB_NAME = "teams-acl-demo-sp-native-kb"
PROD_KS_NAME = "teams-acl-demo-sp-native-prod-ks"
PROD_SEMANTIC_CONFIG = "native-prod-semantic"
PROD_VECTOR_FIELD = "text_vector"

ALL_MODES = ("bm25", "vector", "hybrid", "hybrid_semantic", "kb")

QUALITY_GATES = {
    "acl_leakage_max": 0,
    "recall_at_5_min": 0.90,
    "mrr_at_10_min": 0.80,
    "ndcg_at_3_min": 0.80,
    "fidelity_min": 0.75,
    "latency_p95_ms_max": 2500.0,
}

# ---------------------------------------------------------------------------
# Built-in corpus metadata for the 7 real synthetic SharePoint test fixtures
# ---------------------------------------------------------------------------

SIMULATOR_CORPUS: List[Dict[str, Any]] = [
    {
        "doc_id": "ACLDEMO_PUBLIC_20261024_P731.docx",
        "library": "TeamsAclDemoPublic",
        "allowed_personas": {"user_a", "user_b"},
        "modality": "text",
        "title": "ACLDEMO_PUBLIC_20261024_P731.docx",
        "content": (
            "Project Cedar FY27 shared operations allocation is 1000 demo credits. "
            "Approval code CEDAR-P731. Public shared operations budget visible to both Finance and HR teams. "
            "公共共享运营预算额度 1000 demo credits 审批编号 CEDAR-P731."
        ),
        "keywords": {
            "cedar", "fy27", "shared", "operations", "public", "1000", "credits",
            "p731", "cedar-p731", "approval", "budget", "allocation", "both", "teams",
        },
        "semantic_tags": {
            "shared_ops", "public", "budget", "allocation", "cedar", "approval",
            "公共", "共享", "运营", "预算", "审批", "额度", "编号",
        },
    },
    {
        "doc_id": "ACLDEMO_FINANCE_20261024_F482.docx",
        "library": "TeamsAclDemoFinance",
        "allowed_personas": {"user_a"},
        "modality": "text",
        "title": "ACLDEMO_FINANCE_20261024_F482.docx",
        "content": (
            "Project Cedar FY27 finance allocation is 4200 demo credits. "
            "Approval code CEDAR-F482. Finance department confidential budget. "
            "财务部门 FY27 预算分配 4200 demo credits 审批码 CEDAR-F482."
        ),
        "keywords": {
            "cedar", "fy27", "finance", "4200", "credits", "f482", "cedar-f482",
            "approval", "budget", "allocation",
        },
        "semantic_tags": {
            "finance", "budget", "allocation", "cedar", "approval", "fy27",
            "财务", "部门", "预算", "分配", "审批", "4200",
        },
    },
    {
        "doc_id": "ACLDEMO_HR_20261024_H965.docx",
        "library": "TeamsAclDemoHR",
        "allowed_personas": {"user_b"},
        "modality": "text",
        "title": "ACLDEMO_HR_20261024_H965.docx",
        "content": (
            "Project Cedar FY27 HR human resources allocation is 7300 demo credits. "
            "Approval code CEDAR-H965. HR department confidential budget. "
            "人力资源部门 FY27 Project Cedar 经费 7300 demo credits 审批代码 CEDAR-H965."
        ),
        "keywords": {
            "cedar", "fy27", "hr", "human", "resources", "7300", "credits",
            "h965", "cedar-h965", "approval", "budget", "allocation",
        },
        "semantic_tags": {
            "hr", "human_resources", "budget", "allocation", "cedar", "approval", "fy27",
            "人力资源", "部门", "经费", "审批", "代码", "7300",
        },
    },
    {
        "doc_id": "prism-finance-embedded.pdf",
        "library": "TeamsAclDemoFinance",
        "allowed_personas": {"user_a"},
        "modality": "image",
        "title": "prism-finance-embedded.pdf",
        "content": (
            "Finance embedded PDF bar chart report marker PRISM-F61. "
            "Regional values: North=20 (lowest), Central=60 (highest), South=40. "
            "Compare Central region numbers in finance embedded report."
        ),
        "keywords": {
            "prism", "f61", "prism-f61", "finance", "embedded", "pdf", "chart",
            "bar", "north", "central", "south", "20", "60", "40", "highest", "lowest", "region", "report",
        },
        "semantic_tags": {
            "finance", "chart", "embedded", "pdf", "prism-f61", "bar", "region",
            "central", "north", "south", "财务", "柱状图", "区域", "数值", "最高",
        },
    },
    {
        "doc_id": "prism-finance-standalone.png",
        "library": "TeamsAclDemoFinance",
        "allowed_personas": {"user_a"},
        "modality": "image",
        "title": "prism-finance-standalone.png",
        "content": (
            "Standalone finance PNG bar chart marker PRISM-F82. "
            "Regional bar heights: North=80 (highest), Central=40, South=20 (lowest). "
            "财务独立柱状图 North 区域数值最高 80."
        ),
        "keywords": {
            "prism", "f82", "prism-f82", "finance", "standalone", "png", "chart",
            "bar", "north", "central", "south", "80", "40", "20", "highest", "lowest", "region", "top",
        },
        "semantic_tags": {
            "finance", "chart", "standalone", "png", "prism-f82", "bar", "region",
            "north", "central", "south", "财务", "独立", "柱状图", "区域", "最高", "数值",
        },
    },
    {
        "doc_id": "prism-hr-embedded.pdf",
        "library": "TeamsAclDemoHR",
        "allowed_personas": {"user_b"},
        "modality": "image",
        "title": "prism-hr-embedded.pdf",
        "content": (
            "HR embedded PDF bar chart report marker PRISM-H37. "
            "Regional values: North=60, Central=20 (lowest), South=80 (highest)."
        ),
        "keywords": {
            "prism", "h37", "prism-h37", "hr", "embedded", "pdf", "chart",
            "bar", "north", "central", "south", "60", "20", "80", "highest", "lowest", "region", "report",
        },
        "semantic_tags": {
            "hr", "chart", "embedded", "pdf", "prism-h37", "bar", "region",
            "south", "central", "north", "柱状图", "区域",
        },
    },
    {
        "doc_id": "prism-hr-standalone.png",
        "library": "TeamsAclDemoHR",
        "allowed_personas": {"user_b"},
        "modality": "image",
        "title": "prism-hr-standalone.png",
        "content": (
            "Standalone HR PNG bar chart marker PRISM-H94. "
            "Regional bar heights: North=40 (lowest), Central=80 (highest), South=60. "
            "HR 独立图片柱状图 最低 North 40 最高 Central 80."
        ),
        "keywords": {
            "prism", "h94", "prism-h94", "hr", "standalone", "png", "chart",
            "bar", "north", "central", "south", "40", "80", "60", "highest", "lowest", "region", "heights",
        },
        "semantic_tags": {
            "hr", "chart", "standalone", "png", "prism-h94", "bar", "region",
            "central", "north", "south", "独立", "图片", "柱状图", "最低", "最高", "区域",
        },
    },
]


# ---------------------------------------------------------------------------
# Dataset loading & normalization
# ---------------------------------------------------------------------------

def load_golden_dataset(path: Path = DEFAULT_DATASET_PATH) -> List[Dict[str, Any]]:
    """Load golden evaluation dataset from a JSONL file."""
    rows: List[Dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            item = json.loads(line)
            item.setdefault("query_id", f"q{line_no:03d}")
            item.setdefault("user_persona", "user_a")
            item.setdefault("modality", "text")
            item.setdefault("difficulty", "medium")
            item.setdefault("ground_truth_docs", [])
            item.setdefault("forbidden_docs", [])
            rows.append(item)
    return rows


def normalize_doc_id(raw_id: str) -> str:
    """Normalize a SharePoint path, URL, or filename into canonical file name."""
    if not raw_id:
        return ""
    cleaned = raw_id.strip().replace("\\", "/")
    cleaned = cleaned.split("?")[0].split("#")[0]
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned


# ---------------------------------------------------------------------------
# Custom Code Evaluators (azure-ai-evaluation compatible)
# ---------------------------------------------------------------------------

class StandardIRMetricsEvaluator:
    """Computes industry-standard IR metrics: Recall@K, Precision@K, HitRate@K, MRR@10, MAP@10, NDCG@K."""

    def __init__(self, ks: Sequence[int] = (1, 3, 5, 10), min_relevant_grade: int = 1):
        self.ks = tuple(ks)
        self.min_relevant_grade = min_relevant_grade

    @staticmethod
    def _dcg(relevances: Sequence[int], k: int) -> float:
        score = 0.0
        for idx, rel in enumerate(relevances[:k], start=1):
            if rel > 0:
                score += (2 ** rel - 1) / math.log2(idx + 1)
        return score

    def __call__(
        self,
        *,
        retrieved_documents: Sequence[Dict[str, Any]],
        retrieval_ground_truth: Sequence[Dict[str, Any]],
        **_: Any,
    ) -> Dict[str, Optional[float]]:
        gt_map: Dict[str, int] = {}
        for item in retrieval_ground_truth:
            doc_id = normalize_doc_id(str(item.get("document_id", item.get("doc_id", ""))))
            rel = int(item.get("query_relevance_label", item.get("relevance", 0)))
            if doc_id and rel >= self.min_relevant_grade:
                gt_map[doc_id] = max(gt_map.get(doc_id, 0), rel)

        ranked_ids: List[str] = []
        seen = set()
        for doc in retrieved_documents:
            doc_id = normalize_doc_id(str(doc.get("document_id", doc.get("doc_id", ""))))
            if doc_id and doc_id not in seen:
                seen.add(doc_id)
                ranked_ids.append(doc_id)

        # For queries with no ground-truth relevant docs (e.g., ACL negative / out-of-corpus),
        # standard IR recall/MRR/NDCG are N/A (None) so they don't distort positive retrieval averages.
        if not gt_map:
            out: Dict[str, Optional[float]] = {
                "mrr_at_10": None,
                "map_at_10": None,
                "ndcg_at_5": None,
                "ndcg_at_10": None,
            }
            for k in self.ks:
                out[f"recall_at_{k}"] = None
                out[f"precision_at_{k}"] = None
                out[f"hit_rate_at_{k}"] = None
            return out

        total_rel = len(gt_map)
        out = {}

        for k in self.ks:
            top_k = ranked_ids[:k]
            hits = sum(1 for doc_id in top_k if doc_id in gt_map)
            out[f"recall_at_{k}"] = hits / total_rel
            out[f"precision_at_{k}"] = hits / k
            out[f"hit_rate_at_{k}"] = 1.0 if hits > 0 else 0.0

        # MRR@10
        mrr = 0.0
        for rank, doc_id in enumerate(ranked_ids[:10], start=1):
            if doc_id in gt_map:
                mrr = 1.0 / rank
                break
        out["mrr_at_10"] = mrr

        # MAP@10
        hits_so_far = 0
        ap_sum = 0.0
        for rank, doc_id in enumerate(ranked_ids[:10], start=1):
            if doc_id in gt_map:
                hits_so_far += 1
                ap_sum += hits_so_far / rank
        out["map_at_10"] = ap_sum / min(total_rel, 10)

        # NDCG@5 and NDCG@10 (exponential gain 2^rel - 1)
        retrieved_rels = [gt_map.get(doc_id, 0) for doc_id in ranked_ids]
        ideal_rels = sorted(gt_map.values(), reverse=True)
        for k in (5, 10):
            idcg = self._dcg(ideal_rels, k)
            dcg = self._dcg(retrieved_rels, k)
            out[f"ndcg_at_{k}"] = (dcg / idcg) if idcg > 0 else 0.0

        return out


class AclLeakageEvaluator:
    """Hard security redline evaluator: verifies zero forbidden documents leak into retrieved results."""

    def __call__(
        self,
        *,
        retrieved_documents: Sequence[Dict[str, Any]],
        forbidden_docs: Sequence[str],
        **_: Any,
    ) -> Dict[str, Any]:
        forbidden_set = {normalize_doc_id(d) for d in forbidden_docs if d}
        retrieved_ids = [
            normalize_doc_id(str(doc.get("document_id", doc.get("doc_id", ""))))
            for doc in retrieved_documents
        ]
        leaked = sorted({doc_id for doc_id in retrieved_ids if doc_id in forbidden_set})
        return {
            "acl_leakage_count": len(leaked),
            "acl_pass": 1 if len(leaked) == 0 else 0,
            "leaked_docs": leaked,
        }


class LatencyAndCostEvaluator:
    """Tracks per-query retrieval latency, SLA compliance, and Semantic Ranker request count."""

    def __init__(self, sla_ms: float = 2500.0):
        self.sla_ms = sla_ms

    def __call__(
        self,
        *,
        latency_ms: float,
        semantic_ranker_calls: int = 0,
        **_: Any,
    ) -> Dict[str, Any]:
        return {
            "latency_ms": round(float(latency_ms), 2),
            "latency_sla_pass": 1 if float(latency_ms) <= self.sla_ms else 0,
            "semantic_ranker_calls": int(semantic_ranker_calls),
        }


class MicrosoftDocumentRetrievalWrapper:
    """Wraps ``azure.ai.evaluation.DocumentRetrievalEvaluator`` with clean defaults."""

    def __init__(self, ground_truth_label_min: int = 0, ground_truth_label_max: int = 4):
        self._evaluator = (
            DocumentRetrievalEvaluator(
                ground_truth_label_min=ground_truth_label_min,
                ground_truth_label_max=ground_truth_label_max,
            )
            if DocumentRetrievalEvaluator is not None
            else None
        )

    @property
    def available(self) -> bool:
        return self._evaluator is not None

    def __call__(
        self,
        *,
        retrieved_documents: Sequence[Dict[str, Any]],
        retrieval_ground_truth: Sequence[Dict[str, Any]],
    ) -> Dict[str, Optional[float]]:
        if not retrieval_ground_truth or self._evaluator is None:
            return {
                "ms_ndcg_at_3": None,
                "ms_xdcg_at_3": None,
                "ms_fidelity": None,
                "ms_top1_relevance": None,
                "ms_holes": None,
                "ms_holes_ratio": None,
            }

        res = self._evaluator(
            retrieval_ground_truth=list(retrieval_ground_truth),
            retrieved_documents=list(retrieved_documents),
        )
        props = res.get("document_retrieval_properties", {}) or {}
        return {
            "ms_ndcg_at_3": _safe_float(props.get("ndcg@3", res.get("document_retrieval"))),
            "ms_xdcg_at_3": _safe_float(props.get("xdcg@3")),
            "ms_fidelity": _safe_float(props.get("fidelity")),
            "ms_top1_relevance": _safe_float(props.get("top1_relevance")),
            "ms_holes": _safe_float(props.get("holes")),
            "ms_holes_ratio": _safe_float(props.get("holes_ratio")),
        }


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Statistical significance testing (Paired randomization / Student-t)
# ---------------------------------------------------------------------------

def paired_significance_test(
    scores_a: Sequence[float],
    scores_b: Sequence[float],
    *,
    num_permutations: int = 2000,
) -> Dict[str, Any]:
    """Two-sided paired randomization test comparing mode B vs baseline mode A.

    Deterministic (uses fixed-seed LCG) so unit tests and UI reports are reproducible.
    """
    pairs = [(a, b) for a, b in zip(scores_a, scores_b) if a is not None and b is not None]
    n = len(pairs)
    if n == 0:
        return {
            "n": 0,
            "mean_a": None,
            "mean_b": None,
            "delta": None,
            "p_value": None,
            "significant": False,
        }

    diffs = [b - a for a, b in pairs]
    mean_a = sum(a for a, _ in pairs) / n
    mean_b = sum(b for _, b in pairs) / n
    obs_diff = sum(diffs) / n

    if all(abs(d) < 1e-12 for d in diffs):
        return {
            "n": n,
            "mean_a": round(mean_a, 4),
            "mean_b": round(mean_b, 4),
            "delta": 0.0,
            "p_value": 1.0,
            "significant": False,
        }

    # Exact permutation if n <= 12, else deterministic Monte Carlo sign flips
    if n <= 12:
        total = 1 << n
        extreme = 0
        for mask in range(total):
            s = 0.0
            for i in range(n):
                s += diffs[i] if ((mask >> i) & 1) else -diffs[i]
            if abs(s / n) >= abs(obs_diff) - 1e-12:
                extreme += 1
        p_val = extreme / total
    else:
        state = 42
        extreme = 0
        for _ in range(num_permutations):
            s = 0.0
            for d in diffs:
                state = (1103515245 * state + 12345) & 0x7FFFFFFF
                s += d if (state & 1) else -d
            if abs(s / n) >= abs(obs_diff) - 1e-12:
                extreme += 1
        p_val = (extreme + 1) / (num_permutations + 1)

    return {
        "n": n,
        "mean_a": round(mean_a, 4),
        "mean_b": round(mean_b, 4),
        "delta": round(obs_diff, 4),
        "p_value": round(p_val, 4),
        "significant": p_val < 0.05,
    }


# ---------------------------------------------------------------------------
# Target Runners: Offline Simulator & Live Azure AI Search
# ---------------------------------------------------------------------------

@dataclass
class RetrievalResponse:
    documents: List[Dict[str, Any]]
    latency_ms: float
    semantic_ranker_calls: int
    backend_note: str = ""
    error: Optional[str] = None


def _tokenize(text: str) -> List[str]:
    lower = text.lower()
    en_tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", lower)
    # Extract CJK 2-char bigrams + key terms for Chinese queries
    cjk_chars = re.findall(r"[\u4e00-\u9fff]+", text)
    cjk_tokens: List[str] = []
    for seg in cjk_chars:
        cjk_tokens.append(seg)
        for i in range(len(seg) - 1):
            cjk_tokens.append(seg[i : i + 2])
    return en_tokens + cjk_tokens


class OfflineSimulatorRunner:
    """Deterministic simulator over the 7 real SharePoint fixtures with strict ACL enforcement.

    Models realistic behavioral differences across all 5 retrieval modes so users can run,
    compare, and explore the UI immediately without requiring live User A/B interactive tokens:
    - ``bm25``: lexical keyword overlap (weak on Chinese/paraphrased queries)
    - ``vector``: semantic tag + multilingual concept matching (weaker on exact approval codes)
    - ``hybrid``: RRF fusion of BM25 + Vector
    - ``hybrid_semantic``: Hybrid + Semantic Ranker cross-encoder boost (1 Semantic call)
    - ``kb``: Knowledge Base Retrieve (Hybrid + Semantic + extractive grounding, 1 Semantic call)
    """

    def __init__(self, corpus: Sequence[Dict[str, Any]] = SIMULATOR_CORPUS):
        self.corpus = list(corpus)

    def retrieve(
        self,
        *,
        query: str,
        user_persona: str,
        mode: str,
        top_k: int = 5,
    ) -> RetrievalResponse:
        if mode not in ALL_MODES:
            raise ValueError(f"Unsupported mode: {mode}")

        t0 = time.perf_counter()
        tokens = set(_tokenize(query))

        # Strict SharePoint ACL enforcement (fail-closed)
        allowed_docs = [
            doc for doc in self.corpus if user_persona in doc["allowed_personas"]
        ]

        bm25_scores: Dict[str, float] = {}
        vec_scores: Dict[str, float] = {}
        sem_scores: Dict[str, float] = {}

        query_lower = query.lower()
        for doc in allowed_docs:
            doc_id = doc["doc_id"]
            kw = doc["keywords"]
            tags = doc["semantic_tags"]

            # 1. BM25 lexical score (exact token hits; exact codes like prism-f61 / cedar-f482 get high weight)
            kw_hits = tokens & kw
            lexical = 0.0
            for tok in kw_hits:
                if "-" in tok or tok.isdigit():
                    lexical += 3.0
                else:
                    lexical += 1.0
            if doc_id.lower() in query_lower:
                lexical += 4.0
            bm25_scores[doc_id] = lexical

            # 2. Vector semantic score (handles Chinese + English paraphrases, slightly softer on exact codes)
            tag_hits = 0.0
            for tag in tags:
                if tag in tokens or tag in query_lower:
                    tag_hits += 1.0
            # Cross-lingual intent boosts
            if any(w in query_lower for w in ("finance", "财务", "f482", "f61", "f82")) and doc["library"] == "TeamsAclDemoFinance":
                tag_hits += 2.2
            if any(w in query_lower for w in ("hr", "human", "人力资源", "h965", "h37", "h94")) and doc["library"] == "TeamsAclDemoHR":
                tag_hits += 2.2
            if any(w in query_lower for w in ("public", "shared", "公共", "共享", "both", "p731")) and doc["library"] == "TeamsAclDemoPublic":
                tag_hits += 2.5
            if any(w in query_lower for w in ("chart", "bar", "png", "pdf", "柱状图", "图片", "region", "区域")):
                if doc["modality"] == "image":
                    tag_hits += 1.8
            if any(w in query_lower for w in ("standalone", "独立", "png", "f82", "h94")) and doc_id.endswith(".png"):
                tag_hits += 2.6
            if any(w in query_lower for w in ("embedded", "pdf", "report", "f61", "h37")) and doc_id.endswith(".pdf"):
                tag_hits += 2.6
            if any(w in query_lower for w in ("budget", "allocation", "credits", "预算", "经费", "额度", "分配")) and doc["modality"] == "text":
                tag_hits += 1.6

            vec_scores[doc_id] = tag_hits

            # 3. Semantic cross-encoder refinement (disambiguates exact markers + intent)
            sem_bonus = 0.0
            for marker in ("prism-f61", "prism-f82", "prism-h37", "prism-h94", "cedar-p731", "cedar-f482", "cedar-h965"):
                if marker in query_lower and marker in doc["content"].lower():
                    sem_bonus += 4.5
            if ("standalone" in query_lower or "独立" in query_lower) and doc_id.endswith(".png"):
                sem_bonus += 2.0
            if ("embedded" in query_lower or "pdf" in query_lower) and doc_id.endswith(".pdf"):
                sem_bonus += 2.0
            if ("compare" in query_lower or "contrast" in query_lower or "list all" in query_lower):
                if lexical > 0 or tag_hits >= 2.0:
                    sem_bonus += 1.2
            sem_scores[doc_id] = sem_bonus

        # Mode-specific ranking & score thresholding (out-of-corpus returns empty)
        scored: List[Tuple[str, float]] = []
        if mode == "bm25":
            for doc in allowed_docs:
                s = bm25_scores[doc["doc_id"]]
                if s >= 1.5:
                    scored.append((doc["doc_id"], round(s, 4)))
        elif mode == "vector":
            for doc in allowed_docs:
                s = vec_scores[doc["doc_id"]]
                if s >= 2.0:
                    scored.append((doc["doc_id"], round(s / 10.0, 4)))
        elif mode == "hybrid":
            bm25_rank = _to_rank_map(bm25_scores, min_score=1.0)
            vec_rank = _to_rank_map(vec_scores, min_score=1.5)
            for doc in allowed_docs:
                did = doc["doc_id"]
                rrf = 0.0
                if did in bm25_rank:
                    rrf += 1.0 / (60 + bm25_rank[did])
                if did in vec_rank:
                    rrf += 1.0 / (60 + vec_rank[did])
                if rrf > 0:
                    scored.append((did, round(rrf, 5)))
        else:  # hybrid_semantic or kb
            bm25_rank = _to_rank_map(bm25_scores, min_score=1.0)
            vec_rank = _to_rank_map(vec_scores, min_score=1.5)
            for doc in allowed_docs:
                did = doc["doc_id"]
                base = 0.0
                if did in bm25_rank:
                    base += 1.0 / (60 + bm25_rank[did])
                if did in vec_rank:
                    base += 1.0 / (60 + vec_rank[did])
                sem = sem_scores[did]
                # Semantic reranker score in [0, 4]
                if base > 0 or sem > 0:
                    rerank = min(4.0, (base * 90.0) + (sem * 0.45) + (0.15 if mode == "kb" else 0.0))
                    if rerank >= 0.8:
                        scored.append((did, round(rerank, 4)))

        scored.sort(key=lambda item: (-item[1], item[0]))
        docs_out = [
            {"document_id": did, "relevance_score": score}
            for did, score in scored[:top_k]
        ]

        # Realistic simulated latency profile (ms)
        base_lat = {
            "bm25": 42.0,
            "vector": 135.0,
            "hybrid": 185.0,
            "hybrid_semantic": 460.0,
            "kb": 620.0,
        }[mode]
        elapsed = (time.perf_counter() - t0) * 1000.0 + base_lat
        sem_calls = 1 if mode in ("hybrid_semantic", "kb") else 0

        return RetrievalResponse(
            documents=docs_out,
            latency_ms=round(elapsed, 2),
            semantic_ranker_calls=sem_calls,
            backend_note=f"offline-simulator:{mode}",
        )


def _to_rank_map(scores: Dict[str, float], min_score: float) -> Dict[str, int]:
    ordered = sorted(
        [(did, sc) for did, sc in scores.items() if sc >= min_score],
        key=lambda item: (-item[1], item[0]),
    )
    return {did: rank for rank, (did, _) in enumerate(ordered, start=1)}


class LiveAzureSearchRunner:
    """Queries live ``search-service-ypy2`` via Mode B (KB Retrieve) or Mode A (Direct Search API)."""

    def __init__(
        self,
        *,
        search_endpoint: str = SEARCH_ENDPOINT,
        index_name: str = PROD_INDEX_NAME,
        kb_name: str = PROD_KB_NAME,
        ks_name: str = PROD_KS_NAME,
        semantic_config: str = PROD_SEMANTIC_CONFIG,
        vector_field: str = PROD_VECTOR_FIELD,
        api_version: str = SEARCH_API_VERSION,
        user_tokens: Optional[Dict[str, str]] = None,
        elevated_read: bool = False,
        timeout_sec: float = 30.0,
    ):
        self.search_endpoint = search_endpoint.rstrip("/")
        self.index_name = index_name
        self.kb_name = kb_name
        self.ks_name = ks_name
        self.semantic_config = semantic_config
        self.vector_field = vector_field
        self.api_version = api_version
        self.user_tokens = dict(user_tokens or {})
        self.elevated_read = elevated_read
        self.timeout_sec = timeout_sec
        self._cached_az_token: Optional[str] = None

    def _get_search_bearer_token(self) -> str:
        env_tok = os.environ.get("AZURE_SEARCH_BEARER_TOKEN", "").strip()
        if env_tok:
            return env_tok
        if self._cached_az_token:
            return self._cached_az_token
        az_bin = shutil.which("az") or shutil.which("az.cmd") or "az"
        proc = subprocess.run(
            [
                az_bin,
                "account",
                "get-access-token",
                "--resource",
                "https://search.azure.com",
                "--query",
                "accessToken",
                "-o",
                "tsv",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        self._cached_az_token = proc.stdout.strip()
        return self._cached_az_token

    def _get_persona_acl_token(self, user_persona: str) -> Optional[str]:
        tok = self.user_tokens.get(user_persona, "").strip()
        if not tok:
            env_key = f"EVAL_{user_persona.upper()}_TOKEN"
            tok = os.environ.get(env_key, "").strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        return tok or None

    def _post_json(self, url: str, body: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def retrieve(
        self,
        *,
        query: str,
        user_persona: str,
        mode: str,
        top_k: int = 5,
    ) -> RetrievalResponse:
        if mode not in ALL_MODES:
            raise ValueError(f"Unsupported mode: {mode}")

        t0 = time.perf_counter()
        try:
            bearer = self._get_search_bearer_token()
        except Exception as exc:
            return RetrievalResponse(
                documents=[],
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                semantic_ranker_calls=0,
                error=f"Failed to acquire Search bearer token: {exc}",
            )

        headers = {
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        }
        acl_token = self._get_persona_acl_token(user_persona)
        if self.elevated_read:
            headers["x-ms-enable-elevated-read"] = "true"
        elif acl_token:
            # IMPORTANT: raw JWT without 'Bearer ' prefix
            headers["x-ms-query-source-authorization"] = acl_token
        else:
            headers["x-ms-query-source-authorization"] = bearer

        try:
            if mode == "kb":
                url = (
                    f"{self.search_endpoint}/knowledgebases('{self.kb_name}')/retrieve"
                    f"?api-version={self.api_version}"
                )
                body = {
                    "intents": [{"type": "semantic", "search": query}],
                    "knowledgeSourceParams": [
                        {
                            "knowledgeSourceName": self.ks_name,
                            "kind": "searchIndex",
                            "includeReferences": True,
                            "includeReferenceSourceData": True,
                        }
                    ],
                }
                payload = self._post_json(url, body, headers)
                docs = _parse_kb_references(payload, top_k=top_k)
                sem_calls = 1
            else:
                url = (
                    f"{self.search_endpoint}/indexes('{self.index_name}')/docs/search"
                    f"?api-version={self.api_version}"
                )
                body = _build_direct_search_body(
                    query=query,
                    mode=mode,
                    top_k=top_k,
                    vector_field=self.vector_field,
                    semantic_config=self.semantic_config,
                )
                payload = self._post_json(url, body, headers)
                docs = _parse_direct_search_results(payload, top_k=top_k)
                sem_calls = 1 if mode == "hybrid_semantic" else 0

            elapsed = (time.perf_counter() - t0) * 1000.0
            return RetrievalResponse(
                documents=docs,
                latency_ms=round(elapsed, 2),
                semantic_ranker_calls=sem_calls,
                backend_note=f"live:{mode}",
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            return RetrievalResponse(
                documents=[],
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                semantic_ranker_calls=0,
                error=f"HTTP {exc.code}: {err_body}",
            )
        except Exception as exc:
            return RetrievalResponse(
                documents=[],
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                semantic_ranker_calls=0,
                error=str(exc),
            )


def _build_direct_search_body(
    *,
    query: str,
    mode: str,
    top_k: int,
    vector_field: str,
    semantic_config: str,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "top": top_k,
        "select": "id,parentId,metadata_spo_item_name,sourceUrl",
    }
    if mode == "bm25":
        body["search"] = query
    elif mode == "vector":
        body["vectorQueries"] = [
            {"kind": "text", "text": query, "fields": vector_field, "k": top_k}
        ]
    elif mode == "hybrid":
        body["search"] = query
        body["vectorQueries"] = [
            {"kind": "text", "text": query, "fields": vector_field, "k": top_k}
        ]
    elif mode == "hybrid_semantic":
        body["search"] = query
        body["vectorQueries"] = [
            {"kind": "text", "text": query, "fields": vector_field, "k": top_k}
        ]
        body["queryType"] = "semantic"
        body["semanticConfiguration"] = semantic_config
    else:
        raise ValueError(f"Unsupported direct search mode: {mode}")
    return body


def _parse_direct_search_results(payload: Dict[str, Any], top_k: int) -> List[Dict[str, Any]]:
    docs: List[Dict[str, Any]] = []
    seen = set()
    for item in payload.get("value", []):
        raw_name = (
            item.get("metadata_spo_item_name")
            or item.get("sourceUrl")
            or item.get("id")
            or ""
        )
        doc_id = normalize_doc_id(str(raw_name))
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        score = item.get("@search.rerankerScore")
        if score is None:
            score = item.get("@search.score", 0.0)
        docs.append({"document_id": doc_id, "relevance_score": round(float(score), 4)})
        if len(docs) >= top_k:
            break
    return docs


def _parse_kb_references(payload: Dict[str, Any], top_k: int) -> List[Dict[str, Any]]:
    docs: List[Dict[str, Any]] = []
    seen = set()
    for ref in payload.get("references", []):
        source_data = ref.get("sourceData") or {}
        raw_name = (
            source_data.get("metadata_spo_item_name")
            or source_data.get("metadata_spo_item_path")
            or ref.get("title")
            or ref.get("docKey")
            or ""
        )
        doc_id = normalize_doc_id(str(raw_name))
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        score = ref.get("rerankerScore", 0.0)
        docs.append({"document_id": doc_id, "relevance_score": round(float(score or 0.0), 4)})
        if len(docs) >= top_k:
            break
    return docs


# ---------------------------------------------------------------------------
# Bad Case root-cause diagnosis & aggregation
# ---------------------------------------------------------------------------

def diagnose_bad_case(row: Dict[str, Any]) -> Optional[str]:
    """Classify failed queries into actionable root-cause buckets."""
    if row.get("error"):
        return "API / Auth Error"
    if row.get("acl_leakage_count", 0) > 0:
        return "ACL Leakage (Critical)"
    gt = row.get("ground_truth_docs", [])
    if not gt:
        return None
    r5 = row.get("recall_at_5")
    mrr = row.get("mrr_at_10")
    if r5 is not None and r5 < 1.0:
        if row.get("modality") == "image":
            return "Image/Chart Retrieval Miss (Check CU/OCR or Vector)"
        if row.get("modality") == "table":
            return "Table/Comparison Miss (Check Chunking or Multi-Doc Recall)"
        return "Retrieval Miss (Check Lexical/Vector Recall or ACL)"
    if mrr is not None and mrr < 1.0:
        return "Ranking Issue (Relevant Doc Found, Not Top-1; Tune Semantic Config)"
    return None


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 2)


def _avg(values: Iterable[Optional[float]]) -> Optional[float]:
    nums = [v for v in values if v is not None]
    return round(sum(nums) / len(nums), 4) if nums else None


def aggregate_metrics(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    latencies = [r["latency_ms"] for r in rows if r.get("latency_ms") is not None]
    total_leaks = sum(int(r.get("acl_leakage_count", 0)) for r in rows)
    total_sem_calls = sum(int(r.get("semantic_ranker_calls", 0)) for r in rows)
    error_count = sum(1 for r in rows if r.get("error"))

    summary = {
        "total_queries": len(rows),
        "positive_queries": sum(1 for r in rows if r.get("ground_truth_docs")),
        "negative_queries": sum(1 for r in rows if not r.get("ground_truth_docs")),
        "error_count": error_count,
        # Microsoft built-in DocumentRetrievalEvaluator
        "ms_ndcg_at_3": _avg(r.get("ms_ndcg_at_3") for r in rows),
        "ms_xdcg_at_3": _avg(r.get("ms_xdcg_at_3") for r in rows),
        "ms_fidelity": _avg(r.get("ms_fidelity") for r in rows),
        "ms_holes_ratio": _avg(r.get("ms_holes_ratio") for r in rows),
        # Industry IR metrics
        "recall_at_1": _avg(r.get("recall_at_1") for r in rows),
        "recall_at_3": _avg(r.get("recall_at_3") for r in rows),
        "recall_at_5": _avg(r.get("recall_at_5") for r in rows),
        "recall_at_10": _avg(r.get("recall_at_10") for r in rows),
        "precision_at_3": _avg(r.get("precision_at_3") for r in rows),
        "precision_at_5": _avg(r.get("precision_at_5") for r in rows),
        "hit_rate_at_3": _avg(r.get("hit_rate_at_3") for r in rows),
        "hit_rate_at_5": _avg(r.get("hit_rate_at_5") for r in rows),
        "mrr_at_10": _avg(r.get("mrr_at_10") for r in rows),
        "map_at_10": _avg(r.get("map_at_10") for r in rows),
        "ndcg_at_5": _avg(r.get("ndcg_at_5") for r in rows),
        "ndcg_at_10": _avg(r.get("ndcg_at_10") for r in rows),
        # Security & Performance
        "acl_leakage_total": total_leaks,
        "acl_pass_rate": round(
            sum(int(r.get("acl_pass", 1)) for r in rows) / len(rows), 4
        )
        if rows
        else 1.0,
        "latency_p50_ms": _percentile(latencies, 50),
        "latency_p95_ms": _percentile(latencies, 95),
        "semantic_ranker_calls": total_sem_calls,
    }

    # Evaluate Quality Gates
    gates = {
        "acl_leakage": total_leaks <= QUALITY_GATES["acl_leakage_max"],
        "recall_at_5": (summary["recall_at_5"] or 0.0) >= QUALITY_GATES["recall_at_5_min"],
        "mrr_at_10": (summary["mrr_at_10"] or 0.0) >= QUALITY_GATES["mrr_at_10_min"],
        "ndcg_at_3": (
            True
            if summary["ms_ndcg_at_3"] is None
            else summary["ms_ndcg_at_3"] >= QUALITY_GATES["ndcg_at_3_min"]
        ),
        "fidelity": (
            True
            if summary["ms_fidelity"] is None
            else summary["ms_fidelity"] >= QUALITY_GATES["fidelity_min"]
        ),
        "latency_p95": (
            True
            if summary["latency_p95_ms"] is None
            else summary["latency_p95_ms"] <= QUALITY_GATES["latency_p95_ms_max"]
        ),
    }
    summary["quality_gates"] = gates
    summary["overall_pass"] = all(gates.values()) and error_count == 0
    return summary


def aggregate_by_modality(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        mod = str(row.get("modality", "text"))
        buckets.setdefault(mod, []).append(row)
    return {mod: aggregate_metrics(items) for mod, items in buckets.items()}


# ---------------------------------------------------------------------------
# Main Evaluation Runner
# ---------------------------------------------------------------------------

def run_evaluation(
    *,
    dataset: Optional[Sequence[Dict[str, Any]]] = None,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    backend: str = "offline",
    modes: Sequence[str] = ("kb",),
    top_k: int = 5,
    latency_sla_ms: float = 2500.0,
    user_tokens: Optional[Dict[str, str]] = None,
    elevated_read: bool = False,
    save_report: bool = True,
    reports_dir: Path = DEFAULT_REPORTS_DIR,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Execute evaluation across one or more retrieval modes and return a structured report."""
    rows_input = list(dataset) if dataset is not None else load_golden_dataset(dataset_path)

    if backend == "offline":
        runner: Any = OfflineSimulatorRunner()
    elif backend == "live":
        runner = LiveAzureSearchRunner(
            user_tokens=user_tokens,
            elevated_read=elevated_read,
        )
    else:
        raise ValueError(f"Unsupported backend: {backend}")

    ir_eval = StandardIRMetricsEvaluator()
    acl_eval = AclLeakageEvaluator()
    lat_eval = LatencyAndCostEvaluator(sla_ms=latency_sla_ms)
    ms_eval = MicrosoftDocumentRetrievalWrapper()

    total_steps = len(rows_input) * len(modes)
    step = 0

    mode_results: Dict[str, Dict[str, Any]] = {}
    for mode in modes:
        per_query: List[Dict[str, Any]] = []
        for item in rows_input:
            step += 1
            if progress_cb:
                progress_cb(step, total_steps, f"{mode}:{item['query_id']}")

            resp: RetrievalResponse = runner.retrieve(
                query=item["query"],
                user_persona=item["user_persona"],
                mode=mode,
                top_k=top_k,
            )

            gt_formatted = [
                {
                    "document_id": normalize_doc_id(g["doc_id"]),
                    "query_relevance_label": int(g.get("relevance", 1)),
                }
                for g in item.get("ground_truth_docs", [])
            ]

            ir_scores = ir_eval(
                retrieved_documents=resp.documents,
                retrieval_ground_truth=gt_formatted,
            )
            acl_scores = acl_eval(
                retrieved_documents=resp.documents,
                forbidden_docs=item.get("forbidden_docs", []),
            )
            lat_scores = lat_eval(
                latency_ms=resp.latency_ms,
                semantic_ranker_calls=resp.semantic_ranker_calls,
            )
            ms_scores = ms_eval(
                retrieved_documents=resp.documents,
                retrieval_ground_truth=gt_formatted,
            )

            record: Dict[str, Any] = {
                "query_id": item["query_id"],
                "query": item["query"],
                "user_persona": item["user_persona"],
                "modality": item["modality"],
                "difficulty": item["difficulty"],
                "ground_truth_docs": item.get("ground_truth_docs", []),
                "forbidden_docs": item.get("forbidden_docs", []),
                "expected_answer": item.get("expected_answer", ""),
                "retrieved_docs": resp.documents,
                "error": resp.error,
                **ir_scores,
                **acl_scores,
                **lat_scores,
                **ms_scores,
            }
            record["diagnosis"] = diagnose_bad_case(record)
            per_query.append(record)

        summary = aggregate_metrics(per_query)
        slices = aggregate_by_modality(per_query)
        bad_cases = [r for r in per_query if r.get("diagnosis")]

        mode_results[mode] = {
            "mode": mode,
            "summary": summary,
            "modality_slices": slices,
            "bad_cases_count": len(bad_cases),
            "per_query": per_query,
        }

    # Pairwise statistical significance vs baseline (first mode in list, typically bm25 or kb)
    comparisons: List[Dict[str, Any]] = []
    if len(modes) >= 2:
        baseline = modes[0]
        base_rows = mode_results[baseline]["per_query"]
        for cand in modes[1:]:
            cand_rows = mode_results[cand]["per_query"]
            comp = {
                "baseline": baseline,
                "candidate": cand,
                "recall_at_5": paired_significance_test(
                    [r.get("recall_at_5") for r in base_rows],
                    [r.get("recall_at_5") for r in cand_rows],
                ),
                "mrr_at_10": paired_significance_test(
                    [r.get("mrr_at_10") for r in base_rows],
                    [r.get("mrr_at_10") for r in cand_rows],
                ),
                "ms_ndcg_at_3": paired_significance_test(
                    [r.get("ms_ndcg_at_3") for r in base_rows],
                    [r.get("ms_ndcg_at_3") for r in cand_rows],
                ),
            }
            comparisons.append(comp)

    run_id = datetime.now(timezone.utc).strftime("eval-%Y%m%dT%H%M%SZ")
    report = {
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "backend": backend,
        "modes": list(modes),
        "top_k": top_k,
        "dataset_size": len(rows_input),
        "ms_evaluator_enabled": ms_eval.available,
        "quality_gate_thresholds": QUALITY_GATES,
        "mode_results": mode_results,
        "comparisons": comparisons,
    }

    if save_report:
        reports_dir = Path(reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        out_path = reports_dir / f"{run_id}.json"
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_path"] = str(out_path)

    return report


def list_saved_reports(reports_dir: Path = DEFAULT_REPORTS_DIR) -> List[Dict[str, Any]]:
    reports_dir = Path(reports_dir)
    if not reports_dir.exists():
        return []
    items: List[Dict[str, Any]] = []
    for p in sorted(reports_dir.glob("eval-*.json"), reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            primary_mode = (data.get("modes") or ["kb"])[-1]
            summary = data.get("mode_results", {}).get(primary_mode, {}).get("summary", {})
            items.append(
                {
                    "run_id": data.get("run_id", p.stem),
                    "timestamp_utc": data.get("timestamp_utc"),
                    "backend": data.get("backend"),
                    "modes": data.get("modes", []),
                    "dataset_size": data.get("dataset_size", 0),
                    "overall_pass": summary.get("overall_pass"),
                    "recall_at_5": summary.get("recall_at_5"),
                    "acl_leakage_total": summary.get("acl_leakage_total"),
                }
            )
        except Exception:
            continue
    return items


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run Azure AI Search / Foundry KB Recall & ACL evaluation")
    parser.add_argument("--backend", choices=["offline", "live"], default="offline")
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=list(ALL_MODES),
        default=["kb"],
        help="Retrieval modes to run (e.g. --modes bm25 vector hybrid hybrid_semantic kb)",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--elevated-read", action="store_true")
    parser.add_argument("--no-save", action="store_true")
    args = parser.parse_args(argv)

    report = run_evaluation(
        dataset_path=args.dataset,
        backend=args.backend,
        modes=args.modes,
        top_k=args.top_k,
        elevated_read=args.elevated_read,
        save_report=not args.no_save,
    )

    print(f"Run ID: {report['run_id']} | Backend: {report['backend']} | Queries: {report['dataset_size']}")
    for mode, mres in report["mode_results"].items():
        s = mres["summary"]
        status = "PASS" if s["overall_pass"] else "FAIL"
        print(
            f"  [{status}] {mode:16s} | Recall@5={s['recall_at_5']} | MRR@10={s['mrr_at_10']} "
            f"| NDCG@3(MS)={s['ms_ndcg_at_3']} | Fidelity(MS)={s['ms_fidelity']} "
            f"| ACL_Leak={s['acl_leakage_total']} | P95={s['latency_p95_ms']}ms"
        )
    if report.get("report_path"):
        print(f"Saved report: {report['report_path']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
