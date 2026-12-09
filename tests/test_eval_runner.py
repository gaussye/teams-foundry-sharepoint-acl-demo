"""Unit tests for the dual-layer retrieval recall & ACL evaluation engine and Web UI."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from scripts.eval_runner import (
    ALL_MODES,
    AclLeakageEvaluator,
    DEFAULT_DATASET_PATH,
    LatencyAndCostEvaluator,
    MicrosoftDocumentRetrievalWrapper,
    OfflineSimulatorRunner,
    StandardIRMetricsEvaluator,
    load_golden_dataset,
    normalize_doc_id,
    paired_significance_test,
    run_evaluation,
)
from scripts.eval_ui import app


class EvalRunnerTests(unittest.TestCase):
    def test_golden_dataset_structure_and_modality_balance(self) -> None:
        rows = load_golden_dataset(DEFAULT_DATASET_PATH)
        self.assertEqual(len(rows), 30)
        modalities = {r["modality"] for r in rows}
        self.assertEqual(modalities, {"text", "table", "image", "acl_negative"})
        # Ensure all query_ids are unique and no video modality exists
        self.assertEqual(len({r["query_id"] for r in rows}), 30)
        self.assertNotIn("video", modalities)

    def test_normalize_doc_id(self) -> None:
        self.assertEqual(
            normalize_doc_id("https://contoso.sharepoint.com/sites/test/TeamsAclDemoFinance/prism-finance-embedded.pdf?web=1"),
            "prism-finance-embedded.pdf",
        )
        self.assertEqual(
            normalize_doc_id(r"C:\docs\ACLDEMO_PUBLIC_20261024_P731.docx"),
            "ACLDEMO_PUBLIC_20261024_P731.docx",
        )

    def test_standard_ir_metrics_evaluator_exact_values(self) -> None:
        ev = StandardIRMetricsEvaluator()
        gt = [
            {"document_id": "doc_a.docx", "query_relevance_label": 4},
            {"document_id": "doc_b.docx", "query_relevance_label": 2},
        ]
        retrieved = [
            {"document_id": "doc_x.docx", "relevance_score": 0.9},
            {"document_id": "doc_a.docx", "relevance_score": 0.8},
            {"document_id": "doc_b.docx", "relevance_score": 0.7},
        ]
        res = ev(retrieved_documents=retrieved, retrieval_ground_truth=gt)
        self.assertEqual(res["recall_at_1"], 0.0)
        self.assertEqual(res["recall_at_3"], 1.0)
        self.assertAlmostEqual(res["precision_at_3"], 2 / 3)
        self.assertEqual(res["hit_rate_at_3"], 1.0)
        self.assertAlmostEqual(res["mrr_at_10"], 0.5)
        # AP = (1/2 + 2/3) / 2 = 7/12
        self.assertAlmostEqual(res["map_at_10"], (0.5 + 2 / 3) / 2)
        self.assertGreater(res["ndcg_at_5"], 0.5)
        self.assertLess(res["ndcg_at_5"], 1.0)

    def test_standard_ir_metrics_negative_query_returns_none(self) -> None:
        ev = StandardIRMetricsEvaluator()
        res = ev(retrieved_documents=[], retrieval_ground_truth=[])
        self.assertIsNone(res["recall_at_5"])
        self.assertIsNone(res["mrr_at_10"])

    def test_acl_leakage_evaluator_detects_leak_and_clean(self) -> None:
        ev = AclLeakageEvaluator()
        clean = ev(
            retrieved_documents=[{"document_id": "ACLDEMO_PUBLIC_20261024_P731.docx"}],
            forbidden_docs=["ACLDEMO_FINANCE_20261024_F482.docx"],
        )
        self.assertEqual(clean["acl_leakage_count"], 0)
        self.assertEqual(clean["acl_pass"], 1)

        leaked = ev(
            retrieved_documents=[{"document_id": "ACLDEMO_FINANCE_20261024_F482.docx"}],
            forbidden_docs=["ACLDEMO_FINANCE_20261024_F482.docx"],
        )
        self.assertEqual(leaked["acl_leakage_count"], 1)
        self.assertEqual(leaked["acl_pass"], 0)
        self.assertEqual(leaked["leaked_docs"], ["ACLDEMO_FINANCE_20261024_F482.docx"])

    def test_latency_and_microsoft_evaluator_wrapper(self) -> None:
        lat = LatencyAndCostEvaluator(sla_ms=1000.0)
        self.assertEqual(lat(latency_ms=450.5, semantic_ranker_calls=1)["latency_sla_pass"], 1)
        self.assertEqual(lat(latency_ms=1500.0, semantic_ranker_calls=1)["latency_sla_pass"], 0)

        ms = MicrosoftDocumentRetrievalWrapper()
        self.assertTrue(ms.available)
        out = ms(
            retrieved_documents=[{"document_id": "doc_a.docx", "relevance_score": 3.5}],
            retrieval_ground_truth=[{"document_id": "doc_a.docx", "query_relevance_label": 4}],
        )
        self.assertEqual(out["ms_ndcg_at_3"], 1.0)
        self.assertIsNotNone(out["ms_fidelity"])

    def test_paired_significance_test(self) -> None:
        same = paired_significance_test([0.8, 0.9, 1.0], [0.8, 0.9, 1.0])
        self.assertFalse(same["significant"])
        self.assertEqual(same["delta"], 0.0)

        better = paired_significance_test([0.2] * 10, [1.0] * 10)
        self.assertTrue(better["significant"])
        self.assertLess(better["p_value"], 0.01)

    def test_offline_simulator_enforces_acl_and_runs_all_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            report = run_evaluation(
                backend="offline",
                modes=ALL_MODES,
                top_k=5,
                save_report=True,
                reports_dir=Path(tmpdir),
            )
            self.assertEqual(report["dataset_size"], 30)
            self.assertEqual(len(report["comparisons"]), 4)
            # Zero ACL leakage across all 5 modes
            for mode in ALL_MODES:
                summary = report["mode_results"][mode]["summary"]
                self.assertEqual(summary["acl_leakage_total"], 0)
            # Mode B (KB) should pass all quality gates on the offline simulator
            kb_summary = report["mode_results"]["kb"]["summary"]
            self.assertTrue(kb_summary["overall_pass"], f"KB summary failed gates: {kb_summary}")
            self.assertGreaterEqual(kb_summary["recall_at_5"], 0.90)
            self.assertTrue(Path(report["report_path"]).exists())

    def test_eval_ui_fastapi_endpoints(self) -> None:
        client = TestClient(app)

        health = client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["kb_name"], "teams-acl-demo-sp-native-kb")

        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Azure AI Search &amp; Foundry KB", page.text)

        ds = client.get("/api/dataset")
        self.assertEqual(ds.status_code, 200)
        self.assertEqual(ds.json()["count"], 30)

        run_resp = client.post(
            "/api/run",
            json={"backend": "offline", "modes": ["bm25", "kb"], "top_k": 5, "save_report": False},
        )
        self.assertEqual(run_resp.status_code, 200)
        body = run_resp.json()
        self.assertEqual(body["modes"], ["bm25", "kb"])
        self.assertEqual(body["mode_results"]["kb"]["summary"]["acl_leakage_total"], 0)

    def test_interactive_token_endpoint_and_jwt_decoder(self):
        import base64
        import json
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from scripts import eval_ui

        payload = base64.urlsafe_b64encode(
            json.dumps({"upn": "gaussye@MngEnvMCAP566860.onmicrosoft.com", "aud": "https://search.azure.com", "exp": 1800000000}).encode()
        ).decode().rstrip("=")
        fake_jwt = f"eyJhbGciOiJSUzI1NiJ9.{payload}.sig"
        claims = eval_ui._decode_jwt_claims(fake_jwt)
        self.assertEqual(claims["upn"], "gaussye@MngEnvMCAP566860.onmicrosoft.com")
        self.assertEqual(claims["aud"], "https://search.azure.com")

        client = TestClient(eval_ui.app)
        with patch.object(
            eval_ui,
            "acquire_interactive_search_token",
            return_value={
                "persona": "user_a",
                "access_token": fake_jwt,
                "upn": "gaussye@MngEnvMCAP566860.onmicrosoft.com",
                "oid": "oid-a",
                "aud": "https://search.azure.com",
                "expires_at": "2027-01-15T08:00:00+00:00",
            },
        ):
            ok_resp = client.post("/api/auth/interactive-token", json={"persona": "user_a"})
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json()["access_token"], fake_jwt)
            self.assertEqual(ok_resp.json()["upn"], "gaussye@MngEnvMCAP566860.onmicrosoft.com")

        bad_resp = client.post("/api/auth/interactive-token", json={"persona": "user_c"})
        self.assertEqual(bad_resp.status_code, 422)

    def test_layer2_llm_judge_integration_and_gates(self):
        from scripts.eval_runner import (
            Layer2LLMJudgeEvaluator,
            build_context_text,
            is_reasoning_model_name,
        )

        self.assertTrue(is_reasoning_model_name("gpt-6.1-sol"))
        self.assertTrue(is_reasoning_model_name("gpt-5"))
        self.assertFalse(is_reasoning_model_name("gpt-4.1-mini"))

        ctx = build_context_text([{"document_id": "a.docx", "relevance_score": 3.5, "content": "Budget 4200"}])
        self.assertIn("a.docx", ctx)
        self.assertIn("Budget 4200", ctx)

        class _FakeGen:
            def generate(self, *, query: str, context: str) -> str:
                return f"Answer based on: {context[:40]}"

        mock_judge = Layer2LLMJudgeEvaluator(
            judge_model="gpt-6.1-sol",
            answer_model="gpt-4.1-mini",
            eval_e2e=True,
            answer_generator=_FakeGen(),
            retrieval_eval=lambda query, context: {"retrieval": 5.0, "retrieval_reason": "Exact match"},
            groundedness_eval=lambda query, context, response: {"groundedness": 5.0, "groundedness_reason": "Fully grounded"},
            relevance_eval=lambda query, response: {"relevance": 4.5, "relevance_reason": "Directly answers"},
            completeness_eval=lambda response, ground_truth: {"response_completeness": 4.5, "response_completeness_reason": "All facts included"},
        )

        report = run_evaluation(
            backend="offline",
            modes=["kb"],
            top_k=5,
            enable_llm_judge=True,
            judge_model="gpt-6.1-sol",
            answer_model="gpt-4.1-mini",
            llm_eval_e2e=True,
            llm_max_queries=3,
            llm_max_workers=2,
            llm_judge=mock_judge,
            save_report=False,
        )
        self.assertTrue(report["llm_judge_enabled"])
        self.assertEqual(report["llm_judge_model"], "gpt-6.1-sol")
        summary = report["mode_results"]["kb"]["summary"]
        self.assertEqual(summary["llm_evaluated_count"], 3)
        self.assertEqual(summary["llm_retrieval"], 5.0)
        self.assertEqual(summary["llm_groundedness"], 5.0)
        self.assertEqual(summary["llm_relevance"], 4.5)
        self.assertEqual(summary["llm_completeness"], 4.5)
        self.assertTrue(summary["quality_gates"]["llm_retrieval"])
        self.assertTrue(summary["quality_gates"]["llm_groundedness"])
        self.assertTrue(summary["overall_pass"])

        # Low groundedness should trigger Layer 2 Bad Case diagnosis and fail gate
        low_judge = Layer2LLMJudgeEvaluator(
            judge_model="gpt-6.1-sol",
            answer_model="gpt-4.1-mini",
            eval_e2e=True,
            answer_generator=_FakeGen(),
            retrieval_eval=lambda query, context: {"retrieval": 4.0, "retrieval_reason": "Good"},
            groundedness_eval=lambda query, context, response: {"groundedness": 2.0, "groundedness_reason": "Hallucinated"},
            relevance_eval=lambda query, response: {"relevance": 4.0, "relevance_reason": "Relevant"},
            completeness_eval=lambda response, ground_truth: {"response_completeness": 4.0, "response_completeness_reason": "Complete"},
        )
        fail_report = run_evaluation(
            backend="offline",
            modes=["kb"],
            top_k=5,
            enable_llm_judge=True,
            llm_max_queries=2,
            llm_max_workers=1,
            llm_judge=low_judge,
            save_report=False,
        )
        fail_summary = fail_report["mode_results"]["kb"]["summary"]
        self.assertFalse(fail_summary["quality_gates"]["llm_groundedness"])
        self.assertFalse(fail_summary["overall_pass"])
        self.assertIn("Grounding / Hallucination", fail_report["mode_results"]["kb"]["per_query"][0]["diagnosis"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
