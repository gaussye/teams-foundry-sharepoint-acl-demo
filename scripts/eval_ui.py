"""Interactive Web UI for running and inspecting Azure AI Search / Foundry KB Recall & ACL evaluations.

Run locally with:
    python scripts/eval_ui.py --port 8765
Then open http://127.0.0.1:8765 in a browser.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from scripts.eval_runner import (
    ALL_MODES,
    DEFAULT_DATASET_PATH,
    DEFAULT_REPORTS_DIR,
    PROD_INDEX_NAME,
    PROD_KB_NAME,
    PROD_KS_NAME,
    QUALITY_GATES,
    SEARCH_ENDPOINT,
    list_saved_reports,
    load_golden_dataset,
    run_evaluation,
)

app = FastAPI(title="Azure AI Search & Foundry KB Recall Evaluation UI", version="1.0.0")


class EvalRunRequest(BaseModel):
    backend: str = Field(default="offline", pattern="^(offline|live)$")
    modes: List[str] = Field(default_factory=lambda: ["kb"])
    top_k: int = Field(default=5, ge=1, le=20)
    latency_sla_ms: float = Field(default=2500.0, ge=100.0, le=30000.0)
    user_a_token: str = ""
    user_b_token: str = ""
    elevated_read: bool = False
    save_report: bool = True


@app.get("/api/health")
def api_health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "search_endpoint": SEARCH_ENDPOINT,
        "index_name": PROD_INDEX_NAME,
        "kb_name": PROD_KB_NAME,
        "ks_name": PROD_KS_NAME,
        "supported_modes": list(ALL_MODES),
        "quality_gates": QUALITY_GATES,
    }


@app.get("/api/dataset")
def api_dataset() -> Dict[str, Any]:
    rows = load_golden_dataset(DEFAULT_DATASET_PATH)
    modality_counts: Dict[str, int] = {}
    for r in rows:
        m = r.get("modality", "text")
        modality_counts[m] = modality_counts.get(m, 0) + 1
    return {
        "path": str(DEFAULT_DATASET_PATH),
        "count": len(rows),
        "modality_counts": modality_counts,
        "rows": rows,
    }


@app.post("/api/run")
def api_run(req: EvalRunRequest) -> Dict[str, Any]:
    invalid = [m for m in req.modes if m not in ALL_MODES]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Invalid modes: {invalid}")
    if not req.modes:
        raise HTTPException(status_code=400, detail="At least one retrieval mode is required")

    user_tokens: Dict[str, str] = {}
    if req.user_a_token.strip():
        user_tokens["user_a"] = req.user_a_token.strip()
    if req.user_b_token.strip():
        user_tokens["user_b"] = req.user_b_token.strip()

    report = run_evaluation(
        dataset_path=DEFAULT_DATASET_PATH,
        backend=req.backend,
        modes=req.modes,
        top_k=req.top_k,
        latency_sla_ms=req.latency_sla_ms,
        user_tokens=user_tokens or None,
        elevated_read=req.elevated_read,
        save_report=req.save_report,
        reports_dir=DEFAULT_REPORTS_DIR,
    )
    return report


@app.get("/api/reports")
def api_list_reports() -> Dict[str, Any]:
    return {"reports": list_saved_reports(DEFAULT_REPORTS_DIR)}


@app.get("/api/reports/{run_id}")
def api_get_report(run_id: str) -> Dict[str, Any]:
    if not run_id.startswith("eval-") or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise HTTPException(status_code=400, detail="Invalid run_id")
    path = DEFAULT_REPORTS_DIR / f"{run_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Report not found")
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/", response_class=HTMLResponse)
def index_page() -> str:
    return HTML_PAGE


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Azure AI Search / Foundry KB 召回率 & ACL 评测台</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-alt: #162033;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-hover: #0ea5e9;
    --pass: #22c55e;
    --fail: #ef4444;
    --warn: #f59e0b;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  header {
    background: linear-gradient(135deg, #0f172a 0%, #1e1b4b 100%);
    border-bottom: 1px solid var(--border);
    padding: 18px 28px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
  }
  header h1 { margin: 0; font-size: 20px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  header .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .pill {
    display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
    background: rgba(56,189,248,0.15); color: var(--accent); border: 1px solid rgba(56,189,248,0.35);
  }
  .pill.pass { background: rgba(34,197,94,0.15); color: var(--pass); border-color: rgba(34,197,94,0.4); }
  .pill.fail { background: rgba(239,68,68,0.15); color: var(--fail); border-color: rgba(239,68,68,0.4); }
  .pill.warn { background: rgba(245,158,11,0.15); color: var(--warn); border-color: rgba(245,158,11,0.4); }
  main { max-width: 1400px; margin: 0 auto; padding: 22px 24px 60px; }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px 20px;
    margin-bottom: 18px;
  }
  .card h2 { margin: 0 0 14px; font-size: 15px; font-weight: 600; color: #e2e8f0; display: flex; align-items: center; justify-content: space-between; }
  .controls-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 14px;
    align-items: end;
  }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 5px; font-weight: 500; }
  select, input[type="text"], input[type="number"], input[type="password"] {
    width: 100%;
    padding: 9px 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    font-size: 13px;
  }
  .btn {
    padding: 10px 18px;
    border-radius: 8px;
    border: none;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s;
  }
  .btn-primary { background: var(--accent); color: #0f172a; }
  .btn-primary:hover { background: var(--accent-hover); }
  .btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-secondary { background: #334155; color: var(--text); font-size: 13px; padding: 8px 14px; }
  .btn-secondary:hover { background: #475569; }
  .mode-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 4px; }
  .mode-chip {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 11px; border-radius: 8px; font-size: 12px;
    background: var(--bg); border: 1px solid var(--border); cursor: pointer; user-select: none;
  }
  .mode-chip input { margin: 0; }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(165px, 1fr));
    gap: 12px;
  }
  .kpi {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
  }
  .kpi .k-label { font-size: 12px; color: var(--muted); }
  .kpi .k-val { font-size: 24px; font-weight: 700; margin-top: 4px; }
  .kpi .k-sub { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .kpi.ok .k-val { color: var(--pass); }
  .kpi.bad .k-val { color: var(--fail); }
  .kpi.info .k-val { color: var(--accent); }
  .gate-bar {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    padding: 12px 16px; border-radius: 10px; margin-bottom: 16px;
    background: var(--panel-alt); border: 1px solid var(--border);
  }
  .gate-bar.pass { border-color: rgba(34,197,94,0.5); background: rgba(34,197,94,0.08); }
  .gate-bar.fail { border-color: rgba(239,68,68,0.5); background: rgba(239,68,68,0.08); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; background: rgba(15,23,42,0.45); }
  tr:hover td { background: rgba(56,189,248,0.04); }
  .bar-wrap { width: 110px; height: 8px; background: #0f172a; border-radius: 4px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }
  .bar-fill { height: 100%; background: var(--accent); border-radius: 4px; }
  .bar-fill.pass { background: var(--pass); }
  .bar-fill.fail { background: var(--fail); }
  .tabs { display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }
  .tab {
    padding: 7px 14px; border-radius: 8px; background: var(--panel-alt); border: 1px solid var(--border);
    color: var(--muted); cursor: pointer; font-size: 13px; font-weight: 600;
  }
  .tab.active { background: var(--accent); color: #0f172a; border-color: var(--accent); }
  .filter-row { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; align-items: center; }
  .doc-tag {
    display: inline-block; padding: 2px 7px; margin: 2px 4px 2px 0; border-radius: 5px; font-size: 11px;
    background: #0f172a; border: 1px solid var(--border); font-family: ui-monospace, Consolas, monospace;
  }
  .doc-tag.hit { border-color: rgba(34,197,94,0.6); color: #86efac; }
  .doc-tag.leak { border-color: rgba(239,68,68,0.8); color: #fca5a5; background: rgba(239,68,68,0.15); }
  .live-opts { display: none; margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--border); }
  .live-opts.show { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }
  .spinner { display: inline-block; width: 14px; height: 14px; border: 2px solid #0f172a; border-top-color: transparent; border-radius: 50%; animation: spin 0.7s linear infinite; vertical-align: middle; margin-right: 6px; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .muted { color: var(--muted); }
  .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Azure AI Search &amp; Foundry KB 召回率 / ACL 评测台</h1>
    <div class="sub">
      双层架构：<code>azure-ai-evaluation</code> (DocumentRetrievalEvaluator) + 业界标准 IR 指标 (Recall@K / MRR / MAP / NDCG) + ACL 零泄漏红线
    </div>
  </div>
  <div style="display:flex; gap:8px; align-items:center;">
    <span class="pill" id="datasetBadge">数据集加载中...</span>
    <span class="pill" id="targetBadge">KB: teams-acl-demo-sp-native-kb</span>
  </div>
</header>

<main>
  <!-- Run Control Panel -->
  <div class="card">
    <h2>
      <span>1. 评测配置与一键执行</span>
      <div style="display:flex; gap:8px; align-items:center;">
        <select id="historySelect" style="width:260px;" onchange="loadHistoryReport(this.value)">
          <option value="">-- 加载历史评测报告 --</option>
        </select>
        <button class="btn btn-secondary" onclick="toggleDatasetModal()">查看 30 条黄金评测集</button>
      </div>
    </h2>

    <div class="controls-grid">
      <div>
        <label>执行后端 (Execution Backend)</label>
        <select id="backendSelect" onchange="onBackendChange()">
          <option value="offline" selected>Offline Simulator（基于 7 份真实测试文档，秒出结果）</option>
          <option value="live">Live Azure AI Search（直连 search-service-ypy2 云端）</option>
        </select>
      </div>

      <div>
        <label>快捷方案预设 (Preset)</label>
        <select id="presetSelect" onchange="applyPreset(this.value)">
          <option value="kb_only">方式 B 默认：仅跑 Knowledge Base Retrieve (生产验收)</option>
          <option value="all_compare" selected>完整对比：方式 A (BM25/Vector/Hybrid/Semantic) vs 方式 B (KB)</option>
          <option value="direct_ablation">方式 A 排障：BM25 vs Vector vs Hybrid vs Hybrid+Semantic</option>
        </select>
      </div>

      <div>
        <label>Top-K</label>
        <input type="number" id="topKInput" value="5" min="1" max="20" />
      </div>

      <div>
        <label>P95 延迟 SLA (ms)</label>
        <input type="number" id="slaInput" value="2500" min="100" max="30000" step="100" />
      </div>

      <div>
        <button class="btn btn-primary" id="runBtn" style="width:100%;" onclick="runEval()">
          ▶ 点击执行评测
        </button>
      </div>
    </div>

    <div style="margin-top:12px;">
      <label>检索模式勾选（可单选或多选对比）</label>
      <div class="mode-chips">
        <label class="mode-chip"><input type="checkbox" name="mode" value="bm25" checked /> Mode A: BM25 (纯关键词)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="vector" checked /> Mode A: Vector (纯向量)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="hybrid" checked /> Mode A: Hybrid (RRF)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="hybrid_semantic" checked /> Mode A: Hybrid + Semantic</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="kb" checked /> Mode B: KB Retrieve (默认生产链路)</label>
      </div>
    </div>

    <div class="live-opts" id="liveOpts">
      <div>
        <label>User A Entra Token（可选，用于云端真实 ACL 过滤）</label>
        <input type="password" id="userAToken" placeholder="留空则使用环境变量 EVAL_USER_A_TOKEN 或 az CLI token" />
      </div>
      <div>
        <label>User B Entra Token（可选，用于云端真实 ACL 过滤）</label>
        <input type="password" id="userBToken" placeholder="留空则使用环境变量 EVAL_USER_B_TOKEN 或 az CLI token" />
      </div>
      <div style="display:flex; align-items:center; gap:8px; padding-top:20px;">
        <input type="checkbox" id="elevatedRead" />
        <label for="elevatedRead" style="margin:0; cursor:pointer;">Elevated Read（需账号具备 elevatedOperations/read 权限）</label>
      </div>
      <div style="grid-column: 1 / -1; font-size:12px; color:var(--warn); background:rgba(245,158,11,0.08); border:1px solid rgba(245,158,11,0.3); border-radius:8px; padding:8px 12px;">
        提示：当前 <code>az</code> CLI 登录账号 <code>admin</code> 不在内容安全组（sg-teams-acl-demo-*）中，按 SharePoint ACL Fail-Closed 策略直接查会返回 0 条文档。如需在线验证真实用户召回，请填入 User A / User B 的 Entra Token（<code>https://search.azure.com</code>）。
      </div>
    </div>
  </div>

  <!-- Results Area -->
  <div id="resultsContainer" style="display:none;">
    <!-- Mode comparison table (shown when >= 2 modes) -->
    <div class="card" id="comparisonCard" style="display:none;">
      <h2>
        <span>2. 多模式横向对比 &amp; 统计显著性检验 (Paired Randomization Test vs Baseline)</span>
        <span class="muted mono" id="runMeta"></span>
      </h2>
      <div style="overflow-x:auto;">
        <table id="comparisonTable"></table>
      </div>
    </div>

    <!-- Active mode selector tabs -->
    <div class="card">
      <h2>
        <span>3. 单模式详细指标与质量门禁</span>
        <span class="muted" style="font-size:12px;">点击下方模式标签切换详细视图</span>
      </h2>
      <div class="tabs" id="modeTabs"></div>

      <div id="gateBanner" class="gate-bar"></div>
      <div class="kpi-grid" id="kpiGrid"></div>
    </div>

    <!-- Modality Slices -->
    <div class="card">
      <h2>4. 分模态召回率诊断 (Text / Table / Image / ACL Negative)</h2>
      <div style="overflow-x:auto;">
        <table id="modalityTable"></table>
      </div>
    </div>

    <!-- Per-Query Drill-Down & Bad Case Explorer -->
    <div class="card">
      <h2>
        <span>5. 逐条 Query 明细与 Bad Case 归因排查</span>
        <span class="pill warn" id="badCaseCountBadge">0 Bad Cases</span>
      </h2>
      <div class="filter-row">
        <select id="filterStatus" style="width:180px;" onchange="renderQueryTable()">
          <option value="all">显示全部 Query</option>
          <option value="bad">仅看 Bad Cases / 未满分</option>
          <option value="leak">仅看 ACL 泄漏</option>
        </select>
        <select id="filterModality" style="width:180px;" onchange="renderQueryTable()">
          <option value="all">全部模态</option>
          <option value="text">Text (纯文本)</option>
          <option value="table">Table (表格/数值对比)</option>
          <option value="image">Image (图表/图片)</option>
          <option value="acl_negative">ACL Negative / 无答案</option>
        </select>
        <select id="filterPersona" style="width:160px;" onchange="renderQueryTable()">
          <option value="all">全部用户</option>
          <option value="user_a">User A (Public+Finance)</option>
          <option value="user_b">User B (Public+HR)</option>
        </select>
      </div>
      <div style="overflow-x:auto;">
        <table id="queryTable"></table>
      </div>
    </div>
  </div>

  <!-- Dataset preview collapsible card -->
  <div class="card" id="datasetCard" style="display:none;">
    <h2>
      <span>黄金评测集预览 (tests/fixtures/evaluation/golden_dataset.jsonl)</span>
      <button class="btn btn-secondary" onclick="toggleDatasetModal()">收起</button>
    </h2>
    <div style="overflow-x:auto; max-height:420px; overflow-y:auto;">
      <table id="datasetTable"></table>
    </div>
  </div>
</main>

<script>
let currentReport = null;
let activeMode = null;
let datasetCache = null;

const MODE_LABELS = {
  bm25: "Mode A · BM25",
  vector: "Mode A · Vector",
  hybrid: "Mode A · Hybrid (RRF)",
  hybrid_semantic: "Mode A · Hybrid + Semantic",
  kb: "Mode B · KB Retrieve",
};

function fmtPct(v) {
  if (v === null || v === undefined) return "N/A";
  return (v * 100).toFixed(1) + "%";
}
function fmtNum(v, digits = 3) {
  if (v === null || v === undefined) return "N/A";
  return Number(v).toFixed(digits);
}

function onBackendChange() {
  const b = document.getElementById("backendSelect").value;
  document.getElementById("liveOpts").classList.toggle("show", b === "live");
}

function applyPreset(preset) {
  const boxes = document.querySelectorAll('input[name="mode"]');
  const sets = {
    kb_only: new Set(["kb"]),
    all_compare: new Set(["bm25", "vector", "hybrid", "hybrid_semantic", "kb"]),
    direct_ablation: new Set(["bm25", "vector", "hybrid", "hybrid_semantic"]),
  };
  const chosen = sets[preset] || sets.all_compare;
  boxes.forEach(cb => { cb.checked = chosen.has(cb.value); });
}

async function init() {
  try {
    const [dsRes, repRes] = await Promise.all([
      fetch("/api/dataset").then(r => r.json()),
      fetch("/api/reports").then(r => r.json()),
    ]);
    datasetCache = dsRes;
    const mc = dsRes.modality_counts || {};
    document.getElementById("datasetBadge").textContent =
      `黄金集: ${dsRes.count} 条 (Text ${mc.text||0} / Table ${mc.table||0} / Image ${mc.image||0} / ACL负样本 ${mc.acl_negative||0})`;
    populateHistory(repRes.reports || []);
  } catch (e) {
    console.error(e);
  }
}

function populateHistory(reports) {
  const sel = document.getElementById("historySelect");
  sel.innerHTML = '<option value="">-- 加载历史评测报告 (' + reports.length + ') --</option>';
  reports.forEach(r => {
    const opt = document.createElement("option");
    opt.value = r.run_id;
    const status = r.overall_pass ? "PASS" : "FAIL";
    opt.textContent = `[${status}] ${r.run_id} (${r.backend}, R@5=${fmtPct(r.recall_at_5)})`;
    sel.appendChild(opt);
  });
}

async function loadHistoryReport(runId) {
  if (!runId) return;
  const data = await fetch(`/api/reports/${encodeURIComponent(runId)}`).then(r => r.json());
  renderReport(data);
}

function toggleDatasetModal() {
  const card = document.getElementById("datasetCard");
  const show = card.style.display === "none";
  card.style.display = show ? "block" : "none";
  if (show && datasetCache) {
    const tbl = document.getElementById("datasetTable");
    tbl.innerHTML = `
      <thead><tr><th>ID</th><th>模态</th><th>用户</th><th>Query</th><th>期望文档 (Relevance)</th><th>禁止文档 (ACL)</th></tr></thead>
      <tbody>${datasetCache.rows.map(r => `
        <tr>
          <td class="mono">${r.query_id}</td>
          <td><span class="pill">${r.modality}</span></td>
          <td class="mono">${r.user_persona}</td>
          <td>${r.query}</td>
          <td>${(r.ground_truth_docs||[]).map(g => `<span class="doc-tag hit">${g.doc_id} (${g.relevance})</span>`).join("") || '<span class="muted">无 (负样本)</span>'}</td>
          <td>${(r.forbidden_docs||[]).map(f => `<span class="doc-tag">${f}</span>`).join("")}</td>
        </tr>`).join("")}
      </tbody>`;
  }
}

async function runEval() {
  const btn = document.getElementById("runBtn");
  const modes = Array.from(document.querySelectorAll('input[name="mode"]:checked')).map(cb => cb.value);
  if (modes.length === 0) {
    alert("请至少勾选一种检索模式");
    return;
  }
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>正在执行评测...';

  try {
    const payload = {
      backend: document.getElementById("backendSelect").value,
      modes,
      top_k: parseInt(document.getElementById("topKInput").value || "5", 10),
      latency_sla_ms: parseFloat(document.getElementById("slaInput").value || "2500"),
      user_a_token: document.getElementById("userAToken").value || "",
      user_b_token: document.getElementById("userBToken").value || "",
      elevated_read: document.getElementById("elevatedRead").checked,
      save_report: true,
    };
    const res = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || res.statusText);
    }
    const report = await res.json();
    renderReport(report);
    const repRes = await fetch("/api/reports").then(r => r.json());
    populateHistory(repRes.reports || []);
  } catch (e) {
    alert("评测执行失败: " + e.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = '▶ 点击执行评测';
  }
}

function renderReport(report) {
  currentReport = report;
  document.getElementById("resultsContainer").style.display = "block";
  document.getElementById("runMeta").textContent =
    `${report.run_id} | backend=${report.backend} | queries=${report.dataset_size} | MS SDK=${report.ms_evaluator_enabled ? "ON" : "OFF"}`;

  // Comparison table
  const compCard = document.getElementById("comparisonCard");
  if (report.modes.length >= 2) {
    compCard.style.display = "block";
    const sigByCand = {};
    (report.comparisons || []).forEach(c => { sigByCand[c.candidate] = c; });
    const rowsHtml = report.modes.map((m, idx) => {
      const s = report.mode_results[m].summary;
      const sig = sigByCand[m];
      const sigCell = idx === 0
        ? '<span class="muted">Baseline</span>'
        : (sig && sig.recall_at_5 && sig.recall_at_5.p_value !== null
            ? `<span class="pill ${sig.recall_at_5.significant ? 'pass' : ''}">ΔR@5 ${(sig.recall_at_5.delta >= 0 ? '+' : '') + (sig.recall_at_5.delta * 100).toFixed(1)}% (p=${sig.recall_at_5.p_value})</span>`
            : "N/A");
      return `
        <tr style="cursor:pointer;" onclick="selectMode('${m}')">
          <td><strong>${MODE_LABELS[m] || m}</strong></td>
          <td><span class="pill ${s.overall_pass ? 'pass' : 'fail'}">${s.overall_pass ? 'PASS' : 'FAIL'}</span></td>
          <td><strong>${fmtPct(s.recall_at_5)}</strong></td>
          <td>${fmtPct(s.recall_at_1)}</td>
          <td>${fmtNum(s.mrr_at_10)}</td>
          <td>${fmtNum(s.map_at_10)}</td>
          <td>${fmtNum(s.ms_ndcg_at_3)}</td>
          <td>${fmtNum(s.ms_fidelity)}</td>
          <td><span class="pill ${s.acl_leakage_total === 0 ? 'pass' : 'fail'}">${s.acl_leakage_total}</span></td>
          <td>${s.latency_p95_ms !== null ? s.latency_p95_ms + ' ms' : 'N/A'}</td>
          <td>${s.semantic_ranker_calls}</td>
          <td>${sigCell}</td>
        </tr>`;
    }).join("");
    document.getElementById("comparisonTable").innerHTML = `
      <thead><tr>
        <th>检索模式</th><th>门禁</th><th>Recall@5</th><th>Recall@1</th><th>MRR@10</th><th>MAP@10</th>
        <th>MS NDCG@3</th><th>MS Fidelity</th><th>ACL 泄漏</th><th>P95 延迟</th><th>Semantic 调用</th><th>显著性 (vs Baseline)</th>
      </tr></thead>
      <tbody>${rowsHtml}</tbody>`;
  } else {
    compCard.style.display = "none";
  }

  // Mode tabs (default to 'kb' if present, else last mode)
  activeMode = report.modes.includes("kb") ? "kb" : report.modes[report.modes.length - 1];
  renderModeTabs();
  renderActiveMode();
}

function renderModeTabs() {
  const tabs = document.getElementById("modeTabs");
  tabs.innerHTML = currentReport.modes.map(m => {
    const pass = currentReport.mode_results[m].summary.overall_pass;
    return `<div class="tab ${m === activeMode ? 'active' : ''}" onclick="selectMode('${m}')">
      ${MODE_LABELS[m] || m} ${pass ? '✓' : '✗'}
    </div>`;
  }).join("");
}

function selectMode(mode) {
  activeMode = mode;
  renderModeTabs();
  renderActiveMode();
}

function renderActiveMode() {
  const mres = currentReport.mode_results[activeMode];
  const s = mres.summary;
  const g = s.quality_gates || {};

  // Quality Gate Banner
  const banner = document.getElementById("gateBanner");
  banner.className = "gate-bar " + (s.overall_pass ? "pass" : "fail");
  banner.innerHTML = `
    <span class="pill ${s.overall_pass ? 'pass' : 'fail'}" style="font-size:13px;">
      ${s.overall_pass ? '✅ 质量门禁通过 (PASS)' : '❌ 质量门禁未通过 (FAIL)'}
    </span>
    <span class="pill ${g.acl_leakage ? 'pass' : 'fail'}">ACL 泄漏 = ${s.acl_leakage_total} (红线 0)</span>
    <span class="pill ${g.recall_at_5 ? 'pass' : 'fail'}">Recall@5 ${fmtPct(s.recall_at_5)} (≥90%)</span>
    <span class="pill ${g.mrr_at_10 ? 'pass' : 'fail'}">MRR@10 ${fmtNum(s.mrr_at_10)} (≥0.80)</span>
    <span class="pill ${g.ndcg_at_3 ? 'pass' : 'fail'}">MS NDCG@3 ${fmtNum(s.ms_ndcg_at_3)} (≥0.80)</span>
    <span class="pill ${g.fidelity ? 'pass' : 'fail'}">MS Fidelity ${fmtNum(s.ms_fidelity)} (≥0.75)</span>
    <span class="pill ${g.latency_p95 ? 'pass' : 'fail'}">P95 ${s.latency_p95_ms} ms</span>
  `;

  // KPI Grid
  const kpis = [
    { label: "ACL Leakage (硬红线)", val: s.acl_leakage_total, sub: `ACL 通过率 ${fmtPct(s.acl_pass_rate)}`, cls: s.acl_leakage_total === 0 ? "ok" : "bad" },
    { label: "Recall@5 (核心召回)", val: fmtPct(s.recall_at_5), sub: `R@1 ${fmtPct(s.recall_at_1)} · R@3 ${fmtPct(s.recall_at_3)}`, cls: g.recall_at_5 ? "ok" : "bad" },
    { label: "MRR@10 (首条命中)", val: fmtNum(s.mrr_at_10), sub: `HitRate@3 ${fmtPct(s.hit_rate_at_3)}`, cls: g.mrr_at_10 ? "ok" : "bad" },
    { label: "MAP@10 (多文档精度)", val: fmtNum(s.map_at_10), sub: `Precision@3 ${fmtPct(s.precision_at_3)}`, cls: "info" },
    { label: "MS NDCG@3 (微软内置)", val: fmtNum(s.ms_ndcg_at_3), sub: `XDCG@3 ${fmtNum(s.ms_xdcg_at_3, 1)}`, cls: g.ndcg_at_3 ? "ok" : "bad" },
    { label: "MS Fidelity (排序保真)", val: fmtNum(s.ms_fidelity), sub: `Holes Ratio ${fmtPct(s.ms_holes_ratio)}`, cls: g.fidelity ? "ok" : "bad" },
    { label: "P95 检索延迟", val: (s.latency_p95_ms ?? "N/A") + " ms", sub: `P50 ${s.latency_p50_ms ?? "N/A"} ms`, cls: g.latency_p95 ? "ok" : "bad" },
    { label: "Semantic Ranker 调用", val: s.semantic_ranker_calls, sub: `共 ${s.total_queries} 条 Query`, cls: "info" },
  ];
  document.getElementById("kpiGrid").innerHTML = kpis.map(k => `
    <div class="kpi ${k.cls}">
      <div class="k-label">${k.label}</div>
      <div class="k-val">${k.val}</div>
      <div class="k-sub">${k.sub}</div>
    </div>`).join("");

  // Modality Slices Table
  const slices = mres.modality_slices || {};
  const modNames = { text: "Text (纯文本)", table: "Table (表格/对比)", image: "Image (图表/图片)", acl_negative: "ACL Negative / 无答案" };
  document.getElementById("modalityTable").innerHTML = `
    <thead><tr>
      <th>模态切片</th><th>Query 数</th><th>Recall@5</th><th>Recall@1</th><th>MRR@10</th><th>MS NDCG@3</th><th>MS Fidelity</th><th>ACL 泄漏</th>
    </tr></thead>
    <tbody>${Object.entries(slices).map(([mod, ms]) => {
      const r5 = ms.recall_at_5;
      const pct = r5 !== null ? Math.round(r5 * 100) : 0;
      const barCls = r5 === null ? "" : (r5 >= 0.9 ? "pass" : "fail");
      return `<tr>
        <td><strong>${modNames[mod] || mod}</strong></td>
        <td>${ms.total_queries}</td>
        <td>${r5 === null ? '<span class="muted">N/A (负样本)</span>' : `<span class="bar-wrap"><span class="bar-fill ${barCls}" style="width:${pct}%"></span></span>${fmtPct(r5)}`}</td>
        <td>${fmtPct(ms.recall_at_1)}</td>
        <td>${fmtNum(ms.mrr_at_10)}</td>
        <td>${fmtNum(ms.ms_ndcg_at_3)}</td>
        <td>${fmtNum(ms.ms_fidelity)}</td>
        <td><span class="pill ${ms.acl_leakage_total === 0 ? 'pass' : 'fail'}">${ms.acl_leakage_total}</span></td>
      </tr>`;
    }).join("")}</tbody>`;

  document.getElementById("badCaseCountBadge").textContent = `${mres.bad_cases_count} Bad Cases`;
  renderQueryTable();
}

function renderQueryTable() {
  const mres = currentReport.mode_results[activeMode];
  const st = document.getElementById("filterStatus").value;
  const mod = document.getElementById("filterModality").value;
  const per = document.getElementById("filterPersona").value;

  const filtered = mres.per_query.filter(r => {
    if (st === "bad" && !r.diagnosis) return false;
    if (st === "leak" && r.acl_leakage_count === 0) return false;
    if (mod !== "all" && r.modality !== mod) return false;
    if (per !== "all" && r.user_persona !== per) return false;
    return true;
  });

  document.getElementById("queryTable").innerHTML = `
    <thead><tr>
      <th>ID</th><th>模态 / 用户</th><th>Query</th><th>期望文档</th><th>实际召回 Top-K</th>
      <th>R@5 / MRR</th><th>MS NDCG@3</th><th>延迟</th><th>诊断状态</th>
    </tr></thead>
    <tbody>${filtered.map(r => {
      const gtSet = new Set((r.ground_truth_docs || []).map(g => g.doc_id));
      const leakSet = new Set(r.leaked_docs || []);
      const retHtml = (r.retrieved_docs || []).map((d, i) => {
        const cls = leakSet.has(d.document_id) ? "leak" : (gtSet.has(d.document_id) ? "hit" : "");
        return `<span class="doc-tag ${cls}">#${i+1} ${d.document_id} (${d.relevance_score})</span>`;
      }).join("") || '<span class="muted">[] (空)</span>';
      const gtHtml = (r.ground_truth_docs || []).map(g => `<span class="doc-tag hit">${g.doc_id}</span>`).join("") || '<span class="muted">无 (负样本)</span>';
      const diagHtml = r.diagnosis
        ? `<span class="pill fail">${r.diagnosis}</span>`
        : `<span class="pill pass">PASS</span>`;
      return `<tr>
        <td class="mono">${r.query_id}</td>
        <td><span class="pill">${r.modality}</span><div class="mono muted" style="margin-top:4px;">${r.user_persona}</div></td>
        <td>${r.query}${r.error ? `<div style="color:var(--fail);font-size:11px;margin-top:4px;">${r.error}</div>` : ''}</td>
        <td>${gtHtml}</td>
        <td>${retHtml}</td>
        <td class="mono">${fmtPct(r.recall_at_5)} / ${fmtNum(r.mrr_at_10, 2)}</td>
        <td class="mono">${fmtNum(r.ms_ndcg_at_3, 2)}</td>
        <td class="mono">${r.latency_ms} ms</td>
        <td>${diagHtml}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="9" class="muted" style="text-align:center;padding:20px;">无匹配记录</td></tr>'}</tbody>`;
}

init();
</script>
</body>
</html>
"""


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Launch the Azure AI Search / Foundry KB Evaluation Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    print(f"Starting Evaluation Web UI at http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":  # pragma: no cover
    main()
