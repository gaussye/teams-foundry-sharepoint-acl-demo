"""Interactive Web UI for running and inspecting Azure AI Search / Foundry KB Recall & ACL evaluations.

Run locally with:
    python scripts/eval_ui.py --port 8765
Then open http://127.0.0.1:8765 in a browser.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from scripts.eval_runner import (
    ALL_MODES,
    DEFAULT_ANSWER_MODEL,
    DEFAULT_DATASET_PATH,
    DEFAULT_JUDGE_MODEL,
    DEFAULT_REPORTS_DIR,
    FOUNDRY_OPENAI_ENDPOINT,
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

DEFAULT_TENANT_ID = os.environ.get("EVAL_TENANT_ID", "72c10632-ee48-4c08-a16a-e6cea1dbb7ef")
AZURE_CLI_PUBLIC_CLIENT_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"
SEARCH_DELEGATED_SCOPES = ["https://search.azure.com/.default"]
DEFAULT_PERSONA_HINTS = {
    "user_a": os.environ.get("EVAL_USER_A_UPN", "gaussye@MngEnvMCAP566860.onmicrosoft.com"),
    "user_b": os.environ.get("EVAL_USER_B_UPN", "pengyongye@MngEnvMCAP566860.onmicrosoft.com"),
}


class InteractiveAuthRequest(BaseModel):
    persona: str = Field(pattern="^(user_a|user_b)$")
    login_hint: str = ""
    tenant_id: str = ""
    force_refresh: bool = False


# Process-lifetime in-memory token cache (never persisted to disk).
_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
_PERSONA_LABELS = {
    "user_a": "User A (Public + Finance)",
    "user_b": "User B (Public + HR)",
}


def _decode_jwt_claims(token: str) -> Dict[str, Any]:
    """Decode unverified JWT payload claims for local UI display & expiry checks."""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except Exception:
        return {}


def _build_token_entry(persona: str, token: str) -> Dict[str, Any]:
    claims = _decode_jwt_claims(token)
    raw_exp = claims.get("exp")
    exp_ts = int(raw_exp) if isinstance(raw_exp, (int, float)) else None
    expires_at = (
        datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat()
        if exp_ts is not None
        else ""
    )
    return {
        "persona": persona,
        "access_token": token,
        "upn": claims.get("upn") or claims.get("preferred_username") or claims.get("unique_name") or "",
        "oid": claims.get("oid") or "",
        "aud": claims.get("aud") or "",
        "exp_ts": exp_ts,
        "expires_at": expires_at,
        "acquired_at": datetime.now(timezone.utc).isoformat(),
        "invalidated": False,
        "invalid_reason": "",
    }


def _inspect_token_entry(entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return safe UI status metadata (without raw JWT) and expiry status."""
    if not entry:
        return {
            "cached": False,
            "expired": False,
            "invalidated": False,
            "invalid_reason": "",
            "upn": "",
            "expires_at": "",
            "remaining_sec": None,
        }
    exp_ts = entry.get("exp_ts")
    now_ts = int(time.time())
    remaining_sec = (exp_ts - now_ts) if isinstance(exp_ts, int) else None
    expired = bool(remaining_sec is not None and remaining_sec <= 0)
    invalidated = bool(entry.get("invalidated"))
    invalid_reason = str(entry.get("invalid_reason") or "")
    if expired and not invalid_reason:
        invalid_reason = "Token has exceeded its JWT expiration time (exp)"
    return {
        "cached": True,
        "expired": expired,
        "invalidated": invalidated,
        "invalid_reason": invalid_reason,
        "upn": entry.get("upn") or "",
        "expires_at": entry.get("expires_at") or "",
        "remaining_sec": remaining_sec,
    }


def _is_auth_failure_message(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    if not low:
        return False
    if "http 401" in low or "unauthorized" in low or "invalidauthenticationtoken" in low:
        return True
    if "http 403" in low and any(k in low for k in ("token", "expired", "jwt", "auth", "signature")):
        return True
    return any(k in low for k in ("token has expired", "token is expired", "lifetime validation failed", "idx10223"))


def acquire_interactive_search_token(
    persona: str,
    login_hint: str = "",
    tenant_id: str = "",
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Return valid in-memory cached token, or launch MSAL interactive login and cache it."""
    if not force_refresh:
        with _TOKEN_CACHE_LOCK:
            cached = _TOKEN_CACHE.get(persona)
            status = _inspect_token_entry(cached)
            if cached and not status["expired"] and not status["invalidated"]:
                return {
                    **status,
                    "persona": persona,
                    "from_cache": True,
                }

    try:
        import msal
    except ImportError as exc:
        raise RuntimeError("Python package 'msal' is not installed. Run: pip install msal") from exc

    tid = (tenant_id or DEFAULT_TENANT_ID).strip()
    hint = (login_hint or DEFAULT_PERSONA_HINTS.get(persona, "")).strip() or None
    authority = f"https://login.microsoftonline.com/{tid}"
    # Fresh in-memory PublicClientApplication per call: never writes to disk or mutates `az` CLI state.
    pca = msal.PublicClientApplication(
        client_id=AZURE_CLI_PUBLIC_CLIENT_ID,
        authority=authority,
    )
    result = pca.acquire_token_interactive(
        scopes=SEARCH_DELEGATED_SCOPES,
        login_hint=hint,
        prompt="select_account",
        timeout=180,
    )
    if not isinstance(result, dict) or not result.get("access_token"):
        err = (result or {}).get("error_description") or (result or {}).get("error") or "Interactive sign-in failed"
        raise RuntimeError(str(err))

    entry = _build_token_entry(persona, str(result["access_token"]))
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE[persona] = entry
        status = _inspect_token_entry(entry)
    return {
        **status,
        "persona": persona,
        "from_cache": False,
    }


@app.get("/api/auth/tokens")
def api_get_cached_tokens() -> Dict[str, Any]:
    with _TOKEN_CACHE_LOCK:
        return {
            "user_a": _inspect_token_entry(_TOKEN_CACHE.get("user_a")),
            "user_b": _inspect_token_entry(_TOKEN_CACHE.get("user_b")),
        }


@app.delete("/api/auth/tokens/{persona}")
def api_clear_cached_token(persona: str) -> Dict[str, Any]:
    if persona not in ("user_a", "user_b"):
        raise HTTPException(status_code=400, detail="Invalid persona")
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.pop(persona, None)
    return {"cleared": persona}


@app.post("/api/auth/interactive-token")
def api_interactive_token(req: InteractiveAuthRequest) -> Dict[str, Any]:
    try:
        return acquire_interactive_search_token(
            persona=req.persona,
            login_hint=req.login_hint,
            tenant_id=req.tenant_id,
            force_refresh=req.force_refresh,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Entra interactive sign-in failed: {exc}") from exc


class EvalRunRequest(BaseModel):
    backend: str = Field(default="offline", pattern="^(offline|live)$")
    modes: List[str] = Field(default_factory=lambda: ["kb"])
    top_k: int = Field(default=5, ge=1, le=20)
    latency_sla_ms: float = Field(default=2500.0, ge=100.0, le=30000.0)
    user_a_token: str = ""
    user_b_token: str = ""
    elevated_read: bool = False
    enable_llm_judge: bool = False
    judge_model: str = Field(default=DEFAULT_JUDGE_MODEL)
    answer_model: str = Field(default=DEFAULT_ANSWER_MODEL)
    llm_eval_e2e: bool = True
    llm_max_queries: Optional[int] = Field(default=None, ge=1, le=200)
    save_report: bool = True


@app.get("/api/health")
def api_health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "search_endpoint": SEARCH_ENDPOINT,
        "index_name": PROD_INDEX_NAME,
        "kb_name": PROD_KB_NAME,
        "ks_name": PROD_KS_NAME,
        "foundry_openai_endpoint": FOUNDRY_OPENAI_ENDPOINT,
        "default_judge_model": DEFAULT_JUDGE_MODEL,
        "default_answer_model": DEFAULT_ANSWER_MODEL,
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
    if req.backend == "live" and not req.elevated_read:
        expired_msgs: List[str] = []
        raw_inputs = {
            "user_a": req.user_a_token.strip(),
            "user_b": req.user_b_token.strip(),
        }
        for persona, manual_tok in raw_inputs.items():
            label = _PERSONA_LABELS[persona]
            if manual_tok:
                entry = _build_token_entry(persona, manual_tok)
                status = _inspect_token_entry(entry)
                if status["expired"]:
                    expired_msgs.append(
                        f"Manually pasted token for {label} has expired (expired at {status['expires_at']})"
                    )
                else:
                    with _TOKEN_CACHE_LOCK:
                        _TOKEN_CACHE[persona] = entry
                    user_tokens[persona] = manual_tok
            else:
                with _TOKEN_CACHE_LOCK:
                    cached = _TOKEN_CACHE.get(persona)
                    status = _inspect_token_entry(cached)
                if cached:
                    if status["expired"] or status["invalidated"]:
                        who = f" ({status['upn']})" if status["upn"] else ""
                        reason = status["invalid_reason"] or "Token is no longer valid"
                        expired_msgs.append(f"Cached token for {label}{who} is invalid: {reason}")
                    else:
                        user_tokens[persona] = cached["access_token"]
        if expired_msgs:
            raise HTTPException(
                status_code=401,
                detail="Evaluation aborted due to invalid token(s):\n• "
                + "\n• ".join(expired_msgs)
                + "\nClick 'Sign In Again' for the affected user(s) to refresh the token and retry.",
            )
    else:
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
        enable_llm_judge=req.enable_llm_judge,
        judge_model=req.judge_model.strip() or DEFAULT_JUDGE_MODEL,
        answer_model=req.answer_model.strip() or DEFAULT_ANSWER_MODEL,
        llm_eval_e2e=req.llm_eval_e2e,
        llm_max_queries=req.llm_max_queries,
        save_report=req.save_report,
        reports_dir=DEFAULT_REPORTS_DIR,
    )

    if req.backend == "live" and not req.elevated_read:
        auth_failures: Dict[str, str] = {}
        for mode_data in (report.get("mode_results") or {}).values():
            if not isinstance(mode_data, dict):
                continue
            for q in mode_data.get("per_query_results") or []:
                err = str(q.get("error") or "")
                if err and _is_auth_failure_message(err):
                    p = q.get("user_persona") or "unknown"
                    if p not in auth_failures:
                        auth_failures[p] = err
        if auth_failures:
            with _TOKEN_CACHE_LOCK:
                for p, err in auth_failures.items():
                    if p in _TOKEN_CACHE:
                        _TOKEN_CACHE[p]["invalidated"] = True
                        _TOKEN_CACHE[p]["invalid_reason"] = f"Rejected by Azure AI Search ({err[:120]})"
            lines = [
                f"{_PERSONA_LABELS.get(p, p)}: {err[:160]}"
                for p, err in auth_failures.items()
            ]
            raise HTTPException(
                status_code=401,
                detail="Entra token expired or rejected by Azure AI Search (401/403):\n• "
                + "\n• ".join(lines)
                + "\nClick 'Sign In Again' to acquire a fresh token and re-run the evaluation.",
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
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Azure AI Search &amp; Foundry KB — Recall &amp; ACL Evaluation Workbench</title>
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
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
  }
  @media (max-width: 1024px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 600px) { .kpi-grid { grid-template-columns: 1fr; } }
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
  .kpi-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 6px; }
  .badge-src {
    display: inline-block; padding: 1px 6px; border-radius: 999px; font-size: 10px; font-weight: 700;
    white-space: nowrap; flex-shrink: 0;
  }
  .badge-ms { background: rgba(167,139,250,0.18); color: #c4b5fd; border: 1px solid rgba(167,139,250,0.45); }
  .badge-custom { background: rgba(56,189,248,0.15); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.4); }
  .eval-layers {
    display: grid;
    grid-template-columns: 1.35fr 1fr;
    gap: 14px;
    margin-top: 14px;
  }
  @media (max-width: 980px) { .eval-layers { grid-template-columns: 1fr; } }
  .eval-layer-box {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 13px 14px;
  }
  .eval-layer-box.layer1 { border-top: 3px solid var(--accent); }
  .eval-layer-box.layer2 { border-top: 3px solid var(--purple); }
  .layer-hdr {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    margin-bottom: 10px;
  }
  .layer-title { font-size: 13px; font-weight: 700; color: var(--text); }
  .eval-mini-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }
  .eval-mini-card {
    background: rgba(15,23,42,0.55);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
  }
  .eval-mini-card .em-top { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 3px; }
  .eval-mini-card .em-name { font-size: 12px; font-weight: 600; color: #e2e8f0; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .eval-mini-card .em-desc { font-size: 11px; color: var(--muted); line-height: 1.4; }
  .kpi-group {
    background: rgba(15,23,42,0.35);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    margin-bottom: 12px;
  }
  .kpi-group.layer1 { border-left: 3px solid var(--accent); }
  .kpi-group.layer2 { border-left: 3px solid var(--purple); }
  .kpi-group-hdr {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    margin-bottom: 10px; font-size: 13px; font-weight: 700; color: #e2e8f0;
  }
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
  .l1-list { font-family: ui-monospace, Consolas, monospace; font-size: 11px; line-height: 1.55; white-space: nowrap; }
  .l1-list .k { color: var(--muted); }
  .query-table-wrap {
    overflow: auto;
    max-height: 620px;
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  #queryTable { min-width: 1580px; }
  #queryTable thead th {
    position: sticky;
    top: 0;
    z-index: 2;
    background: #131c31;
    white-space: nowrap;
  }
  .pagination-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-top: 12px;
    padding-top: 10px;
    border-top: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
  }
  .pagination-controls {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }
  .pagination-controls button {
    padding: 4px 10px;
    font-size: 12px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--panel-alt);
    color: var(--text);
    cursor: pointer;
  }
  .pagination-controls button:hover:not(:disabled) {
    border-color: var(--accent);
    color: var(--accent);
  }
  .pagination-controls button:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
  .detail-btn {
    margin-top: 6px;
    padding: 3px 9px;
    font-size: 11px;
    border-radius: 5px;
    border: 1px solid rgba(56,189,248,0.45);
    background: rgba(56,189,248,0.1);
    color: var(--accent);
    cursor: pointer;
    font-weight: 600;
  }
  .detail-btn:hover { background: rgba(56,189,248,0.22); }
  .detail-btn.l2 {
    border-color: rgba(167,139,250,0.5);
    background: rgba(167,139,250,0.12);
    color: var(--purple);
  }
  .detail-btn.l2:hover { background: rgba(167,139,250,0.24); }
  .detail-modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(2, 6, 23, 0.72);
    backdrop-filter: blur(3px);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 9999;
    padding: 20px;
  }
  .detail-modal-backdrop.open { display: flex; }
  .detail-modal {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    width: min(960px, 94vw);
    max-height: 88vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
    overflow: hidden;
  }
  .detail-modal-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    padding: 16px 20px;
    border-bottom: 1px solid var(--border);
    background: var(--panel-alt);
  }
  .detail-modal-close {
    background: transparent;
    border: 1px solid var(--border);
    color: var(--muted);
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 16px;
    cursor: pointer;
    line-height: 1;
  }
  .detail-modal-close:hover { color: var(--text); border-color: var(--accent); }
  .detail-modal-tabs {
    display: flex;
    gap: 8px;
    padding: 10px 20px;
    border-bottom: 1px solid var(--border);
    background: rgba(15,23,42,0.4);
  }
  .detail-modal-body {
    padding: 18px 20px;
    overflow-y: auto;
    flex: 1;
    font-size: 13px;
    line-height: 1.6;
  }
  .calc-section {
    background: rgba(15,23,42,0.45);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    margin-bottom: 14px;
  }
  .calc-section h3 {
    margin: 0 0 10px 0;
    font-size: 13px;
    color: var(--accent);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .calc-table { width: 100%; border-collapse: collapse; font-size: 12px; }
  .calc-table th, .calc-table td {
    padding: 7px 9px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
  }
  .calc-table th { color: var(--muted); background: rgba(15,23,42,0.5); }
  .l2-reason-card {
    background: rgba(15,23,42,0.5);
    border: 1px solid var(--border);
    border-left: 3px solid var(--purple);
    border-radius: 8px;
    padding: 12px 14px;
    margin-bottom: 10px;
  }
  .l2-reason-card .l2-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 6px;
    font-weight: 700;
    color: #e2e8f0;
  }
  .l2-reason-card .l2-text {
    color: #cbd5e1;
    white-space: pre-wrap;
    word-break: break-word;
  }
</style>
</head>
<body>
<header>
  <div>
    <h1>Azure AI Search &amp; Foundry KB — Recall &amp; ACL Evaluation Workbench</h1>
    <div class="sub">
      Dual-Layer Architecture: <code>azure-ai-evaluation</code> (DocumentRetrievalEvaluator) + Standard IR Metrics (Recall@K / MRR / MAP / NDCG) + Zero-Leakage ACL Gate
    </div>
  </div>
  <div style="display:flex; gap:8px; align-items:center;">
    <span class="pill" id="datasetBadge">Loading dataset...</span>
    <span class="pill" id="targetBadge">KB: teams-acl-demo-sp-native-kb</span>
  </div>
</header>

<main>
  <!-- Run Control Panel -->
  <div class="card">
    <h2>
      <span>1. Evaluation Configuration &amp; Execution</span>
      <div style="display:flex; gap:8px; align-items:center;">
        <select id="historySelect" style="width:260px;" onchange="loadHistoryReport(this.value)">
          <option value="">-- Load Saved Evaluation Report --</option>
        </select>
        <button class="btn btn-secondary" onclick="toggleDatasetModal()">View 30-Query Golden Dataset</button>
      </div>
    </h2>

    <div class="controls-grid">
      <div>
        <label>Execution Backend</label>
        <select id="backendSelect" onchange="onBackendChange()">
          <option value="live" selected>Live Azure AI Search (search-service-ypy2 Cloud)</option>
          <option value="offline">Offline Simulator (Local · 7 Test Docs, Instant)</option>
        </select>
      </div>

      <div>
        <label>Preset</label>
        <select id="presetSelect" onchange="applyPreset(this.value)">
          <option value="kb_only">Mode B Default: Knowledge Base Retrieve Only (Production Gate)</option>
          <option value="all_compare" selected>Full Comparison: Mode A (BM25/Vector/Hybrid/Semantic) vs Mode B (KB)</option>
          <option value="direct_ablation">Mode A Ablation: BM25 vs Vector vs Hybrid vs Hybrid+Semantic</option>
        </select>
      </div>

      <div>
        <label>Top-K</label>
        <input type="number" id="topKInput" value="5" min="1" max="20" />
      </div>

      <div>
        <label>P95 Latency SLA (ms)</label>
        <input type="number" id="slaInput" value="2500" min="100" max="30000" step="100" />
      </div>

      <div>
        <button class="btn btn-primary" id="runBtn" style="width:100%;" onclick="runEval()">
          ▶ Run Evaluation
        </button>
      </div>
    </div>

    <div style="margin-top:12px;">
      <label>Retrieval Modes (Select one or more to compare)</label>
      <div class="mode-chips">
        <label class="mode-chip"><input type="checkbox" name="mode" value="bm25" checked /> Mode A: BM25 (Keyword)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="vector" checked /> Mode A: Vector (Dense)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="hybrid" checked /> Mode A: Hybrid (RRF)</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="hybrid_semantic" checked /> Mode A: Hybrid + Semantic</label>
        <label class="mode-chip"><input type="checkbox" name="mode" value="kb" checked /> Mode B: KB Retrieve (Production Default)</label>
      </div>
    </div>

    <div class="eval-layers">
      <!-- Layer 1: Deterministic Evaluators -->
      <div class="eval-layer-box layer1">
        <div class="layer-hdr">
          <span class="layer-title">📏 Layer 1: Deterministic Evaluation (0 Tokens / 100% Reproducible)</span>
          <span class="pill pass">Always Enabled</span>
        </div>
        <div class="eval-mini-grid">
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">AclLeakageEvaluator</span>
              <span class="badge-src badge-custom">Custom</span>
            </div>
            <div class="em-desc">Hard security gate: verifies 0 unauthorized leaks (User A/B cross-library isolation)</div>
          </div>
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">DocumentRetrievalEvaluator</span>
              <span class="badge-src badge-ms">MS Built-in</span>
            </div>
            <div class="em-desc">azure-ai-evaluation built-in: Fidelity, NDCG@3, XDCG@3, Holes</div>
          </div>
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">StandardIRMetricsEvaluator</span>
              <span class="badge-src badge-custom">Custom</span>
            </div>
            <div class="em-desc">Standard IR metrics: Recall@1/3/5, Precision@3, MRR@10, MAP@10</div>
          </div>
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">Latency &amp; Modality</span>
              <span class="badge-src badge-custom">Custom</span>
            </div>
            <div class="em-desc">P50/P95 latency SLA + per-modality (Text/Table/Image/ACL) recall breakdown</div>
          </div>
        </div>
      </div>

      <!-- Layer 2: LLM-as-a-Judge -->
      <div class="eval-layer-box layer2">
        <div class="layer-hdr">
          <label style="margin:0; display:flex; align-items:center; gap:8px; cursor:pointer; color:var(--text); font-size:13px; font-weight:700;">
            <input type="checkbox" id="enableLlmJudge" onchange="onLayer2Toggle()" />
            <span>🧠 Layer 2: LLM-as-a-Judge (Semantic &amp; End-to-End Quality)</span>
          </label>
          <span class="pill" style="background:rgba(167,139,250,0.15); color:var(--purple); border-color:rgba(167,139,250,0.4);">On-Demand · gpt-6.1-sol</span>
        </div>
        <div class="eval-mini-grid">
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">RetrievalEvaluator</span>
              <span class="badge-src badge-ms">MS Built-in</span>
            </div>
            <div class="em-desc">Scores extractiveData chunk relevance &amp; ranking sufficiency directly (1–5)</div>
          </div>
          <div class="eval-mini-card">
            <div class="em-top">
              <span class="em-name">Grounded / Rel / Comp</span>
              <span class="badge-src badge-ms">MS Built-in</span>
            </div>
            <div class="em-desc">Groundedness, Relevance, ResponseCompleteness (1–5 scale)</div>
          </div>
        </div>
        <div id="layer2Opts" style="display:none; margin-top:10px; padding-top:10px; border-top:1px dashed var(--border); grid-template-columns: repeat(2, minmax(0, 1fr)); gap:10px;">
          <div>
            <label>Judge Model (Entra Keyless Auth)</label>
            <select id="judgeModelSelect">
              <option value="gpt-6.1-sol" selected>gpt-6.1-sol (Recommended · Reasoning)</option>
              <option value="gpt-6-sol">gpt-6-sol</option>
              <option value="gpt-6-luna">gpt-6-luna</option>
              <option value="gpt-4.1">gpt-4.1</option>
            </select>
          </div>
          <div>
            <label>Simulated RAG Answer Model (<span style="color:#7dd3fc;">Custom Helper</span>)</label>
            <select id="answerModelSelect">
              <option value="gpt-6-luna" selected>gpt-6-luna (Default)</option>
              <option value="gpt-4.1-mini">gpt-4.1-mini (Matches Production Agent)</option>
              <option value="gpt-6.1-sol">gpt-6.1-sol</option>
              <option value="gpt-4.1">gpt-4.1</option>
            </select>
          </div>
          <div>
            <label>Layer 2 Evaluation Scope</label>
            <select id="llmScopeSelect">
              <option value="e2e" selected>Full 4 Metrics (Retrieval + Groundedness + Relevance + Completeness)</option>
              <option value="retrieval_only">RetrievalEvaluator Only (Score chunks without generating answers)</option>
            </select>
          </div>
          <div>
            <label>Max Sampled Queries (blank = all 30)</label>
            <input type="number" id="llmMaxQueriesInput" value="5" min="1" max="200" placeholder="30" />
          </div>
        </div>
      </div>
    </div>

    <div class="live-opts show" id="liveOpts">
      <div>
        <label>User A Entra Token (Public + Finance)</label>
        <div style="display:flex; gap:6px;">
          <input type="password" id="userAToken" placeholder="Click Sign In on the right, or paste a token manually" style="flex:1;" />
          <button type="button" class="btn btn-secondary" id="loginBtnA" style="white-space:nowrap; padding:8px 12px;" onclick="interactiveLogin('user_a')">🔐 Sign In</button>
        </div>
        <div id="userAStatus" class="muted" style="font-size:11px; margin-top:4px;">Not signed in (falls back to EVAL_USER_A_TOKEN env var or az CLI)</div>
      </div>
      <div>
        <label>User B Entra Token (Public + HR)</label>
        <div style="display:flex; gap:6px;">
          <input type="password" id="userBToken" placeholder="Click Sign In on the right, or paste a token manually" style="flex:1;" />
          <button type="button" class="btn btn-secondary" id="loginBtnB" style="white-space:nowrap; padding:8px 12px;" onclick="interactiveLogin('user_b')">🔐 Sign In</button>
        </div>
        <div id="userBStatus" class="muted" style="font-size:11px; margin-top:4px;">Not signed in (falls back to EVAL_USER_B_TOKEN env var or az CLI)</div>
      </div>
      <div style="display:flex; align-items:center; gap:8px; padding-top:20px;">
        <input type="checkbox" id="elevatedRead" />
        <label for="elevatedRead" style="margin:0; cursor:pointer;">Elevated Read (requires elevatedOperations/read permission)</label>
      </div>
      <div style="grid-column: 1 / -1; font-size:12px; color:var(--warn); background:rgba(245,158,11,0.08); border:1px solid rgba(245,158,11,0.3); border-radius:8px; padding:8px 12px;">
        Note: The default <code>az</code> CLI <code>admin</code> account is not a member of the content security groups (sg-teams-acl-demo-*), so SharePoint ACL Fail-Closed filtering returns 0 documents for it. Click <strong>"🔐 Sign In"</strong> above to launch interactive browser Entra sign-in for each test user. Acquired <code>https://search.azure.com</code> tokens are <strong>cached in server process memory</strong> (no disk storage, no impact on terminal <code>az</code> sessions, and automatic alerts on expiry).
      </div>
      <div id="tokenErrorBanner" style="display:none; grid-column: 1 / -1; font-size:12.5px; color:#fecaca; background:rgba(239,68,68,0.14); border:1px solid rgba(239,68,68,0.55); border-radius:8px; padding:10px 14px; white-space:pre-line; line-height:1.6;"></div>
    </div>
  </div>

  <!-- Results Area -->
  <div id="resultsContainer" style="display:none;">
    <!-- Mode comparison table (shown when >= 2 modes) -->
    <div class="card" id="comparisonCard" style="display:none;">
      <h2>
        <span>2. Multi-Mode Comparison &amp; Statistical Significance (Paired Randomization Test vs Baseline)</span>
        <span class="muted mono" id="runMeta"></span>
      </h2>
      <div style="overflow-x:auto;">
        <table id="comparisonTable"></table>
      </div>
    </div>

    <!-- Active mode selector tabs -->
    <div class="card">
      <h2>
        <span>3. Single-Mode Metrics &amp; Quality Gates</span>
        <span class="muted" style="font-size:12px;">Click a mode tab below to switch the detailed view</span>
      </h2>
      <div class="tabs" id="modeTabs"></div>

      <div id="gateBanner" class="gate-bar"></div>
      <div id="kpiGrid"></div>
    </div>

    <!-- Modality Slices -->
    <div class="card">
      <h2>4. Recall Breakdown by Modality (Text / Table / Image / ACL Negative)</h2>
      <div style="overflow-x:auto;">
        <table id="modalityTable"></table>
      </div>
    </div>

    <!-- Per-Query Drill-Down & Bad Case Explorer -->
    <div class="card">
      <h2>
        <span>5. Per-Query Drill-Down &amp; Bad Case Diagnosis</span>
        <span class="pill warn" id="badCaseCountBadge">0 Bad Cases</span>
      </h2>
      <div class="filter-row">
        <select id="filterStatus" style="width:180px;" onchange="onQueryFilterChange()">
          <option value="all">All Queries</option>
          <option value="bad">Bad Cases / Imperfect Only</option>
          <option value="leak">ACL Leaks Only</option>
        </select>
        <select id="filterModality" style="width:180px;" onchange="onQueryFilterChange()">
          <option value="all">All Modalities</option>
          <option value="text">Text</option>
          <option value="table">Table (Numerical / Comparison)</option>
          <option value="image">Image (Charts / Visuals)</option>
          <option value="acl_negative">ACL Negative / Unanswerable</option>
        </select>
        <select id="filterPersona" style="width:160px;" onchange="onQueryFilterChange()">
          <option value="all">All Personas</option>
          <option value="user_a">User A (Public+Finance)</option>
          <option value="user_b">User B (Public+HR)</option>
        </select>
        <select id="queryPageSize" style="width:130px; margin-left:auto;" onchange="onQueryPageSizeChange()">
          <option value="10" selected>10 per page</option>
          <option value="20">20 per page</option>
          <option value="50">50 per page</option>
          <option value="all">Show All</option>
        </select>
      </div>
      <div class="query-table-wrap">
        <table id="queryTable"></table>
      </div>
      <div id="queryPagination" class="pagination-bar"></div>
    </div>
  </div>

  <!-- Dataset preview collapsible card -->
  <div class="card" id="datasetCard" style="display:none;">
    <h2>
      <span>Golden Dataset Preview (tests/fixtures/evaluation/golden_dataset.jsonl)</span>
      <button class="btn btn-secondary" onclick="toggleDatasetModal()">Collapse</button>
    </h2>
    <div style="overflow-x:auto; max-height:420px; overflow-y:auto;">
      <table id="datasetTable"></table>
    </div>
  </div>
</main>

<!-- Independent Detail Modal (Layer 1 Calculation & Layer 2 Judge Details) -->
<div id="queryDetailModal" class="detail-modal-backdrop" onclick="if(event.target===this) closeQueryDetailModal()">
  <div class="detail-modal" role="dialog" aria-modal="true">
    <div class="detail-modal-header">
      <div id="detailModalTitle"></div>
      <button class="detail-modal-close" onclick="closeQueryDetailModal()" title="Close (Esc)">✕</button>
    </div>
    <div class="detail-modal-tabs">
      <button id="detailTabL1" class="tab" onclick="switchDetailModalTab('layer1')">📏 Layer 1 Calculation Details</button>
      <button id="detailTabL2" class="tab" onclick="switchDetailModalTab('layer2')">🧠 Layer 2 Answer &amp; Judge Reasoning</button>
    </div>
    <div id="detailModalBody" class="detail-modal-body"></div>
  </div>
</div>

<script>
let currentReport = null;
let activeMode = null;
let datasetCache = null;
let queryPage = 1;
let queryPageSize = 10;
let detailModalQueryId = null;
let detailModalTab = "layer1";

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

function onLayer2Toggle() {
  const on = document.getElementById("enableLlmJudge").checked;
  document.getElementById("layer2Opts").style.display = on ? "grid" : "none";
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showTokenErrorBanner(msg) {
  const el = document.getElementById("tokenErrorBanner");
  if (!el) return;
  if (!msg) {
    el.style.display = "none";
    el.textContent = "";
    return;
  }
  el.textContent = "❌ " + msg;
  el.style.display = "block";
}

function renderTokenStatus(persona, info) {
  const isA = persona === "user_a";
  const input = document.getElementById(isA ? "userAToken" : "userBToken");
  const statusEl = document.getElementById(isA ? "userAStatus" : "userBStatus");
  const btn = document.getElementById(isA ? "loginBtnA" : "loginBtnB");
  if (!info || !info.cached) {
    input.placeholder = "Click Sign In on the right, or paste a token manually";
    btn.innerHTML = "🔐 Sign In";
    btn.onclick = () => interactiveLogin(persona, false);
    statusEl.style.color = "var(--muted)";
    statusEl.textContent = isA
      ? "Not signed in (falls back to EVAL_USER_A_TOKEN env var or az CLI)"
      : "Not signed in (falls back to EVAL_USER_B_TOKEN env var or az CLI)";
    return;
  }
  const who = escapeHtml(info.upn || persona);
  const expStr = info.expires_at ? new Date(info.expires_at).toLocaleTimeString() : "unknown";
  if (info.expired || info.invalidated) {
    const reason = escapeHtml(info.invalid_reason || "Token expired");
    input.placeholder = "Cached token expired — click Sign In Again on the right";
    btn.innerHTML = "🔄 Sign In Again";
    btn.onclick = () => interactiveLogin(persona, true);
    statusEl.style.color = "var(--fail)";
    statusEl.innerHTML = `❌ <strong>Token Invalid</strong> <code>${who}</code> (${reason}) <a href="#" style="color:var(--accent); margin-left:6px;" onclick="interactiveLogin('${persona}', true); return false;">Sign In Again</a> <a href="#" style="color:var(--muted); margin-left:6px;" onclick="clearUserToken('${persona}'); return false;">Clear</a>`;
    return;
  }
  const remMin = (typeof info.remaining_sec === "number")
    ? `, ${Math.max(1, Math.floor(info.remaining_sec / 60))} min left`
    : "";
  input.value = "";
  input.placeholder = "Cached in server memory (persists across page reloads)";
  btn.innerHTML = "🔄 Refresh Sign-In";
  btn.onclick = () => interactiveLogin(persona, true);
  statusEl.style.color = "var(--pass)";
  statusEl.innerHTML = `✅ Cached in memory <code>${who}</code> (valid until ${expStr}${remMin}) <a href="#" style="color:var(--muted); margin-left:6px;" onclick="clearUserToken('${persona}'); return false;">Clear</a>`;
}

async function refreshCachedTokens() {
  try {
    const data = await fetch("/api/auth/tokens").then(r => r.json());
    renderTokenStatus("user_a", data.user_a);
    renderTokenStatus("user_b", data.user_b);
    const expiredAlerts = [];
    for (const [key, label] of [["user_a", "User A"], ["user_b", "User B"]]) {
      const item = data[key];
      if (item && item.cached && (item.expired || item.invalidated)) {
        expiredAlerts.push(`${label}${item.upn ? " (" + item.upn + ")" : ""} cached token is invalid: ${item.invalid_reason || "Expired"}`);
      }
    }
    if (expiredAlerts.length > 0) {
      showTokenErrorBanner(expiredAlerts.join("\n") + "\nClick 'Sign In Again' to acquire a fresh Entra token.");
    } else {
      showTokenErrorBanner("");
    }
  } catch (e) {
    console.error("Failed to fetch cached token status:", e);
  }
}

async function interactiveLogin(persona, forceRefresh = false) {
  const isA = persona === "user_a";
  const btn = document.getElementById(isA ? "loginBtnA" : "loginBtnB");
  const statusEl = document.getElementById(isA ? "userAStatus" : "userBStatus");
  const origText = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner" style="border-color:#e2e8f0; border-top-color:transparent;"></span>Signing in...';
  statusEl.style.color = "var(--warn)";
  statusEl.textContent = "Browser sign-in window opened — please complete Entra authentication...";
  try {
    const res = await fetch("/api/auth/interactive-token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ persona, force_refresh: Boolean(forceRefresh) }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || ("HTTP " + res.status));
    }
    renderTokenStatus(persona, data);
    await refreshCachedTokens();
  } catch (err) {
    statusEl.style.color = "var(--fail)";
    statusEl.textContent = "Sign-in failed: " + err.message;
    btn.innerHTML = origText;
  } finally {
    btn.disabled = false;
  }
}

async function clearUserToken(persona) {
  const isA = persona === "user_a";
  document.getElementById(isA ? "userAToken" : "userBToken").value = "";
  try {
    await fetch(`/api/auth/tokens/${encodeURIComponent(persona)}`, { method: "DELETE" });
  } catch (e) {
    console.error(e);
  }
  await refreshCachedTokens();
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
      `Golden Set: ${dsRes.count} Queries (Text ${mc.text||0} / Table ${mc.table||0} / Image ${mc.image||0} / ACL Neg ${mc.acl_negative||0})`;
    populateHistory(repRes.reports || []);
    await refreshCachedTokens();
    setInterval(refreshCachedTokens, 30000);
  } catch (e) {
    console.error(e);
  }
}

function populateHistory(reports) {
  const sel = document.getElementById("historySelect");
  sel.innerHTML = '<option value="">-- Load Saved Evaluation Report (' + reports.length + ') --</option>';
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
      <thead><tr><th>ID</th><th>Modality</th><th>Persona</th><th>Query</th><th>Expected Docs (Relevance)</th><th>Forbidden Docs (ACL)</th></tr></thead>
      <tbody>${datasetCache.rows.map(r => `
        <tr>
          <td class="mono">${r.query_id}</td>
          <td><span class="pill">${r.modality}</span></td>
          <td class="mono">${r.user_persona}</td>
          <td>${r.query}</td>
          <td>${(r.ground_truth_docs||[]).map(g => `<span class="doc-tag hit">${g.doc_id} (${g.relevance})</span>`).join("") || '<span class="muted">None (Negative)</span>'}</td>
          <td>${(r.forbidden_docs||[]).map(f => `<span class="doc-tag">${f}</span>`).join("")}</td>
        </tr>`).join("")}
      </tbody>`;
  }
}

async function runEval() {
  const btn = document.getElementById("runBtn");
  const modes = Array.from(document.querySelectorAll('input[name="mode"]:checked')).map(cb => cb.value);
  if (modes.length === 0) {
    alert("Please select at least one retrieval mode.");
    return;
  }
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>Running Evaluation...';

  try {
    const enableL2 = document.getElementById("enableLlmJudge").checked;
    const maxQRaw = (document.getElementById("llmMaxQueriesInput").value || "").trim();
    const payload = {
      backend: document.getElementById("backendSelect").value,
      modes,
      top_k: parseInt(document.getElementById("topKInput").value || "5", 10),
      latency_sla_ms: parseFloat(document.getElementById("slaInput").value || "2500"),
      user_a_token: document.getElementById("userAToken").value || "",
      user_b_token: document.getElementById("userBToken").value || "",
      elevated_read: document.getElementById("elevatedRead").checked,
      enable_llm_judge: enableL2,
      judge_model: document.getElementById("judgeModelSelect").value || "gpt-6.1-sol",
      answer_model: document.getElementById("answerModelSelect").value || "gpt-6-luna",
      llm_eval_e2e: document.getElementById("llmScopeSelect").value !== "retrieval_only",
      llm_max_queries: (enableL2 && maxQRaw) ? parseInt(maxQRaw, 10) : null,
      save_report: true,
    };
    const res = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      const detail = err.detail || res.statusText;
      if (res.status === 401) {
        showTokenErrorBanner(detail);
        await refreshCachedTokens();
      }
      throw new Error(detail);
    }
    showTokenErrorBanner("");
    const report = await res.json();
    renderReport(report);
    await refreshCachedTokens();
    const repRes = await fetch("/api/reports").then(r => r.json());
    populateHistory(repRes.reports || []);
  } catch (e) {
    alert("Evaluation failed: " + e.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = '▶ Run Evaluation';
  }
}

function renderReport(report) {
  currentReport = report;
  document.getElementById("resultsContainer").style.display = "block";
  const l2Label = report.llm_judge_enabled
    ? `Layer2=${report.llm_judge_model}${report.llm_eval_e2e ? ' (E2E:' + report.llm_answer_model + ')' : ' (Retrieval-only)'}`
    : "Layer2=OFF";
  document.getElementById("runMeta").textContent =
    `${report.run_id} | backend=${report.backend} | queries=${report.dataset_size} | MS SDK=${report.ms_evaluator_enabled ? "ON" : "OFF"} | ${l2Label}`;

  // Comparison table
  const compCard = document.getElementById("comparisonCard");
  if (report.modes.length >= 2) {
    compCard.style.display = "block";
    const hasL2 = !!report.llm_judge_enabled;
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
      const l2Cells = hasL2
        ? `<td>${fmtNum(s.llm_retrieval, 2)}</td><td>${fmtNum(s.llm_groundedness, 2)}</td><td>${fmtNum(s.llm_relevance, 2)}</td><td>${fmtNum(s.llm_completeness, 2)}</td>`
        : "";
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
          ${l2Cells}
          <td><span class="pill ${s.acl_leakage_total === 0 ? 'pass' : 'fail'}">${s.acl_leakage_total}</span></td>
          <td>${s.latency_p95_ms !== null ? s.latency_p95_ms + ' ms' : 'N/A'}</td>
          <td>${s.semantic_ranker_calls}</td>
          <td>${sigCell}</td>
        </tr>`;
    }).join("");
    const l2Headers = hasL2
      ? "<th>LLM Ret</th><th>Grounded</th><th>Relevance</th><th>Complete</th>"
      : "";
    document.getElementById("comparisonTable").innerHTML = `
      <thead><tr>
        <th>Retrieval Mode</th><th>Gate</th><th>Recall@5</th><th>Recall@1</th><th>MRR@10</th><th>MAP@10</th>
        <th>MS NDCG@3</th><th>MS Fidelity</th>${l2Headers}<th>ACL Leaks</th><th>P95 Latency</th><th>Semantic Calls</th><th>Significance (vs Baseline)</th>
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
  let l2GatePills = "";
  if (s.llm_retrieval !== null && s.llm_retrieval !== undefined) {
    l2GatePills += `<span class="pill ${g.llm_retrieval ? 'pass' : 'fail'}">LLM Retrieval ${fmtNum(s.llm_retrieval, 2)}/5 (≥3.5)</span>`;
  }
  if (s.llm_groundedness !== null && s.llm_groundedness !== undefined) {
    l2GatePills += `<span class="pill ${g.llm_groundedness ? 'pass' : 'fail'}">Groundedness ${fmtNum(s.llm_groundedness, 2)}/5 (≥4.0)</span>`;
  }
  if (s.llm_relevance !== null && s.llm_relevance !== undefined) {
    l2GatePills += `<span class="pill ${g.llm_relevance ? 'pass' : 'fail'}">Relevance ${fmtNum(s.llm_relevance, 2)}/5 (≥4.0)</span>`;
  }
  if (s.llm_completeness !== null && s.llm_completeness !== undefined) {
    l2GatePills += `<span class="pill ${g.llm_completeness ? 'pass' : 'fail'}">Completeness ${fmtNum(s.llm_completeness, 2)}/5 (≥3.5)</span>`;
  }
  banner.innerHTML = `
    <span class="pill ${s.overall_pass ? 'pass' : 'fail'}" style="font-size:13px;">
      ${s.overall_pass ? '✅ Quality Gate PASSED' : '❌ Quality Gate FAILED'}
    </span>
    <span class="pill ${g.acl_leakage ? 'pass' : 'fail'}">ACL Leaks = ${s.acl_leakage_total} (Gate 0)</span>
    <span class="pill ${g.recall_at_5 ? 'pass' : 'fail'}">Recall@5 ${fmtPct(s.recall_at_5)} (≥90%)</span>
    <span class="pill ${g.mrr_at_10 ? 'pass' : 'fail'}">MRR@10 ${fmtNum(s.mrr_at_10)} (≥0.80)</span>
    <span class="pill ${g.ndcg_at_3 ? 'pass' : 'fail'}">MS NDCG@3 ${fmtNum(s.ms_ndcg_at_3)} (≥0.80)</span>
    <span class="pill ${g.fidelity ? 'pass' : 'fail'}">MS Fidelity ${fmtNum(s.ms_fidelity)} (≥0.75)</span>
    <span class="pill ${g.latency_p95 ? 'pass' : 'fail'}">P95 ${s.latency_p95_ms} ms</span>
    ${l2GatePills}
  `;

  // KPI Grid grouped strictly by Layer 1 (Deterministic) vs Layer 2 (LLM-as-a-Judge)
  const renderCard = (k) => {
    const badge = k.src === "ms"
      ? '<span class="badge-src badge-ms">MS Built-in</span>'
      : '<span class="badge-src badge-custom">Custom</span>';
    return `<div class="kpi ${k.cls}">
      <div class="kpi-head"><div class="k-label">${k.label}</div>${badge}</div>
      <div class="k-val">${k.val}</div>
      <div class="k-sub">${k.sub}</div>
    </div>`;
  };

  const layer1Kpis = [
    // Row 1: Microsoft built-in DocumentRetrievalEvaluator (all 4 metrics)
    { label: "DocumentRetrieval · NDCG@3", src: "ms", val: fmtNum(s.ms_ndcg_at_3), sub: `Normalized DCG@3 · Gate ≥0.80`, cls: g.ndcg_at_3 ? "ok" : "bad" },
    { label: "DocumentRetrieval · Fidelity", src: "ms", val: fmtNum(s.ms_fidelity), sub: `Ranking Fidelity · Gate ≥0.75`, cls: g.fidelity ? "ok" : "bad" },
    { label: "DocumentRetrieval · XDCG@3", src: "ms", val: fmtNum(s.ms_xdcg_at_3, 2), sub: `Top-1 Relevance ${fmtNum(s.ms_top1_relevance, 2)}`, cls: "info" },
    { label: "DocumentRetrieval · Holes Ratio", src: "ms", val: fmtPct(s.ms_holes_ratio), sub: `Unlabeled Docs Ratio (lower is better)`, cls: "info" },
    // Row 2: Custom StandardIRMetricsEvaluator (all 4 metrics)
    { label: "StandardIR · Recall@5", src: "custom", val: fmtPct(s.recall_at_5), sub: `R@1 ${fmtPct(s.recall_at_1)} · R@3 ${fmtPct(s.recall_at_3)} · Gate ≥90%`, cls: g.recall_at_5 ? "ok" : "bad" },
    { label: "StandardIR · Precision@3", src: "custom", val: fmtPct(s.precision_at_3), sub: `P@5 ${fmtPct(s.precision_at_5)} · HitRate@3 ${fmtPct(s.hit_rate_at_3)}`, cls: "info" },
    { label: "StandardIR · MRR@10", src: "custom", val: fmtNum(s.mrr_at_10), sub: `Mean Reciprocal Rank · Gate ≥0.80`, cls: g.mrr_at_10 ? "ok" : "bad" },
    { label: "StandardIR · MAP@10", src: "custom", val: fmtNum(s.map_at_10), sub: `Mean Avg Precision · HitRate@5 ${fmtPct(s.hit_rate_at_5)}`, cls: "info" },
    // Row 3: Custom AclLeakageEvaluator + Latency & Modality
    { label: "AclLeakage · Unauthorized Leaks", src: "custom", val: s.acl_leakage_total, sub: `Hard Security Gate = 0`, cls: s.acl_leakage_total === 0 ? "ok" : "bad" },
    { label: "AclLeakage · ACL Compliance", src: "custom", val: fmtPct(s.acl_pass_rate), sub: `Cross-Library Isolation Pass Rate`, cls: s.acl_leakage_total === 0 ? "ok" : "bad" },
    { label: "Latency & Modality · P95 Latency", src: "custom", val: (s.latency_p95_ms ?? "N/A") + " ms", sub: `P50 ${s.latency_p50_ms ?? "N/A"} ms · SLA Gate`, cls: g.latency_p95 ? "ok" : "bad" },
    { label: "Latency & Modality · Semantic Calls", src: "custom", val: s.semantic_ranker_calls, sub: `Across ${s.total_queries} Queries`, cls: "info" },
  ];

  let layer2Html = "";
  if (currentReport.llm_judge_enabled) {
    const jm = currentReport.llm_judge_model || "gpt-6.1-sol";
    const am = currentReport.llm_answer_model || "gpt-6-luna";
    const layer2Kpis = [
      { label: "RetrievalEvaluator (1–5)", src: "ms", val: fmtNum(s.llm_retrieval, 2), sub: `extractiveData Sufficiency · Gate ≥3.5`, cls: g.llm_retrieval === false ? "bad" : "ok" },
      { label: "GroundednessEvaluator (1–5)", src: "ms", val: fmtNum(s.llm_groundedness, 2), sub: `Faithfulness / Anti-Hallucination · Gate ≥4.0`, cls: g.llm_groundedness === false ? "bad" : (s.llm_groundedness == null ? "info" : "ok") },
      { label: "RelevanceEvaluator (1–5)", src: "ms", val: fmtNum(s.llm_relevance, 2), sub: `Answer Relevance · Gate ≥4.0`, cls: g.llm_relevance === false ? "bad" : (s.llm_relevance == null ? "info" : "ok") },
      { label: "ResponseCompleteness (1–5)", src: "ms", val: fmtNum(s.llm_completeness, 2), sub: `Completeness vs Ground Truth · Gate ≥3.5`, cls: g.llm_completeness === false ? "bad" : (s.llm_completeness == null ? "info" : "ok") },
    ];
    layer2Html = `
      <div class="kpi-group layer2">
        <div class="kpi-group-hdr">
          <span>🧠 Layer 2: LLM-as-a-Judge (Semantic &amp; End-to-End Quality · All MS Built-in)</span>
          <span class="muted" style="font-size:12px; font-weight:400;">Judge: <code>${escapeHtml(jm)}</code> · Answer Model: <code>${escapeHtml(am)}</code></span>
        </div>
        <div class="kpi-grid">${layer2Kpis.map(renderCard).join("")}</div>
      </div>`;
  } else {
    layer2Html = `
      <div class="kpi-group layer2" style="opacity:0.75;">
        <div class="kpi-group-hdr" style="margin-bottom:0;">
          <span>🧠 Layer 2: LLM-as-a-Judge (Semantic &amp; End-to-End Quality)</span>
          <span class="muted" style="font-size:12px; font-weight:400;">Disabled for this run (enable in the Layer 2 panel above)</span>
        </div>
      </div>`;
  }

  document.getElementById("kpiGrid").innerHTML = `
    <div class="kpi-group layer1">
      <div class="kpi-group-hdr">
        <span>📏 Layer 1: Deterministic Evaluation (0 Tokens / 100% Reproducible)</span>
        <span class="muted" style="font-size:12px; font-weight:400;">1 MS Built-in (DocumentRetrievalEvaluator) + 3 Custom Evaluators</span>
      </div>
      <div class="kpi-grid">${layer1Kpis.map(renderCard).join("")}</div>
    </div>
    ${layer2Html}
  `;

  // Modality Slices Table
  const slices = mres.modality_slices || {};
  const modNames = { text: "Text", table: "Table (Comparison)", image: "Image (Charts)", acl_negative: "ACL Negative / Unanswerable" };
  document.getElementById("modalityTable").innerHTML = `
    <thead><tr>
      <th>Modality Slice</th><th>Queries</th><th>Recall@5</th><th>Recall@1</th><th>MRR@10</th><th>MS NDCG@3</th><th>MS Fidelity</th><th>ACL Leaks</th>
    </tr></thead>
    <tbody>${Object.entries(slices).map(([mod, ms]) => {
      const r5 = ms.recall_at_5;
      const pct = r5 !== null ? Math.round(r5 * 100) : 0;
      const barCls = r5 === null ? "" : (r5 >= 0.9 ? "pass" : "fail");
      return `<tr>
        <td><strong>${modNames[mod] || mod}</strong></td>
        <td>${ms.total_queries}</td>
        <td>${r5 === null ? '<span class="muted">N/A (Negative)</span>' : `<span class="bar-wrap"><span class="bar-fill ${barCls}" style="width:${pct}%"></span></span>${fmtPct(r5)}`}</td>
        <td>${fmtPct(ms.recall_at_1)}</td>
        <td>${fmtNum(ms.mrr_at_10)}</td>
        <td>${fmtNum(ms.ms_ndcg_at_3)}</td>
        <td>${fmtNum(ms.ms_fidelity)}</td>
        <td><span class="pill ${ms.acl_leakage_total === 0 ? 'pass' : 'fail'}">${ms.acl_leakage_total}</span></td>
      </tr>`;
    }).join("")}</tbody>`;

  document.getElementById("badCaseCountBadge").textContent = `${mres.bad_cases_count} Bad Cases`;
  queryPage = 1;
  renderQueryTable();
}

function onQueryFilterChange() {
  queryPage = 1;
  renderQueryTable();
}

function onQueryPageSizeChange() {
  const val = document.getElementById("queryPageSize").value;
  queryPageSize = val === "all" ? "all" : Math.max(1, parseInt(val, 10) || 10);
  queryPage = 1;
  renderQueryTable();
}

function goQueryPage(p) {
  queryPage = p;
  renderQueryTable();
  const wrap = document.querySelector(".query-table-wrap");
  if (wrap) wrap.scrollTop = 0;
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

  const totalCount = filtered.length;
  const effectiveSize = queryPageSize === "all" ? Math.max(1, totalCount) : queryPageSize;
  const totalPages = Math.max(1, Math.ceil(totalCount / effectiveSize));
  if (queryPage > totalPages) queryPage = totalPages;
  if (queryPage < 1) queryPage = 1;
  const startIdx = (queryPage - 1) * effectiveSize;
  const endIdx = Math.min(totalCount, startIdx + effectiveSize);
  const pageRows = queryPageSize === "all" ? filtered : filtered.slice(startIdx, endIdx);

  const hasL2 = !!currentReport.llm_judge_enabled;
  document.getElementById("queryTable").innerHTML = `
    <thead><tr>
      <th>ID</th><th>Modality / Persona</th><th>Query</th><th>Expected Docs</th><th>Retrieved Top-K</th>
      <th>Layer 1 · StandardIR</th><th>Layer 1 · DocRetrieval (MS)</th><th>Layer 1 · ACL &amp; Latency</th><th>Layer 2 · LLM-as-a-Judge (1–5)</th><th>Status</th>
    </tr></thead>
    <tbody>${pageRows.map(r => {
      const gtSet = new Set((r.ground_truth_docs || []).map(g => g.doc_id));
      const leakSet = new Set(r.leaked_docs || []);
      const retHtml = (r.retrieved_docs || []).map((d, i) => {
        const cls = leakSet.has(d.document_id) ? "leak" : (gtSet.has(d.document_id) ? "hit" : "");
        return `<span class="doc-tag ${cls}">#${i+1} ${escapeHtml(d.document_id)} (${d.relevance_score})</span>`;
      }).join("") || '<span class="muted">[] (Empty)</span>';
      const gtHtml = (r.ground_truth_docs || []).map(g => `<span class="doc-tag hit">${escapeHtml(g.doc_id)}</span>`).join("") || '<span class="muted">None (Negative)</span>';
      const diagHtml = r.diagnosis
        ? `<span class="pill fail">${escapeHtml(r.diagnosis)}</span>`
        : `<span class="pill pass">PASS</span>`;
      const qidAttr = escapeHtml(r.query_id).replace(/'/g, "\\'");
      const stdIrHtml = `<div class="l1-list">
        <div><span class="k">R@1/3/5:</span> ${fmtPct(r.recall_at_1)} / ${fmtPct(r.recall_at_3)} / ${fmtPct(r.recall_at_5)}</div>
        <div><span class="k">P@3/5:</span> ${fmtPct(r.precision_at_3)} / ${fmtPct(r.precision_at_5)}</div>
        <div><span class="k">Hit@3/5:</span> ${fmtPct(r.hit_rate_at_3)} / ${fmtPct(r.hit_rate_at_5)}</div>
        <div><span class="k">MRR/MAP:</span> ${fmtNum(r.mrr_at_10, 2)} / ${fmtNum(r.map_at_10, 2)}</div>
      </div>
      <button class="detail-btn" onclick="openQueryDetailModal('${qidAttr}', 'layer1')">Calculation Details</button>`;
      const msRetHtml = `<div class="l1-list">
        <div><span class="k">NDCG@3:</span> ${fmtNum(r.ms_ndcg_at_3, 3)}</div>
        <div><span class="k">Fidelity:</span> ${fmtNum(r.ms_fidelity, 3)}</div>
        <div><span class="k">XDCG@3:</span> ${fmtNum(r.ms_xdcg_at_3, 2)} <span class="k">(Top1:</span> ${fmtNum(r.ms_top1_relevance, 2)}<span class="k">)</span></div>
        <div><span class="k">Holes:</span> ${r.ms_holes != null ? r.ms_holes : 'N/A'} (${fmtPct(r.ms_holes_ratio)})</div>
      </div>`;
      const aclCount = r.acl_leakage_count ?? 0;
      const aclPass = r.acl_pass !== undefined ? Number(r.acl_pass) === 1 : aclCount === 0;
      const aclLatencyHtml = `<div class="l1-list">
        <div><span class="pill ${aclPass && aclCount === 0 ? 'pass' : 'fail'}" style="font-size:11px;padding:1px 7px;">ACL ${aclCount === 0 ? 'Pass (0)' : 'Leak ' + aclCount}</span></div>
        <div style="margin-top:4px;"><span class="k">Latency:</span> ${r.latency_ms != null ? r.latency_ms + ' ms' : 'N/A'}</div>
        <div><span class="k">Semantic:</span> ${r.semantic_ranker_calls ?? 0} calls</div>
      </div>`;
      const hasAnyL2 = r.llm_retrieval != null || r.llm_groundedness != null || r.llm_relevance != null || r.llm_completeness != null;
      let l2Cell = "";
      if (!hasAnyL2 && !r.llm_error) {
        l2Cell = `<td class="muted">${hasL2 ? 'Not Sampled' : 'Disabled'}</td>`;
      } else {
        const hasL2Details = !!(r.generated_answer || r.llm_retrieval_reason || r.llm_groundedness_reason || r.llm_relevance_reason || r.llm_completeness_reason || r.llm_error);
        l2Cell = `<td>
          <div class="l1-list">
            <div><span class="k">Retrieval:</span> ${fmtNum(r.llm_retrieval, 1)}</div>
            <div><span class="k">Groundedness:</span> ${fmtNum(r.llm_groundedness, 1)}</div>
            <div><span class="k">Relevance:</span> ${fmtNum(r.llm_relevance, 1)}</div>
            <div><span class="k">Completeness:</span> ${fmtNum(r.llm_completeness, 1)}</div>
          </div>
          ${hasL2Details ? `<button class="detail-btn l2" onclick="openQueryDetailModal('${qidAttr}', 'layer2')">Answer &amp; Reasoning</button>` : ""}
        </td>`;
      }
      return `<tr>
        <td class="mono">${escapeHtml(r.query_id)}</td>
        <td><span class="pill">${escapeHtml(r.modality)}</span><div class="mono muted" style="margin-top:4px;">${escapeHtml(r.user_persona)}</div></td>
        <td style="min-width:180px;">${escapeHtml(r.query)}${r.error ? `<div style="color:var(--fail);font-size:11px;margin-top:4px;">${escapeHtml(r.error)}</div>` : ''}</td>
        <td>${gtHtml}</td>
        <td style="min-width:220px;">${retHtml}</td>
        <td>${stdIrHtml}</td>
        <td>${msRetHtml}</td>
        <td>${aclLatencyHtml}</td>
        ${l2Cell}
        <td>${diagHtml}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="10" class="muted" style="text-align:center;padding:20px;">No matching records</td></tr>`}</tbody>`;

  const pagEl = document.getElementById("queryPagination");
  if (totalCount === 0) {
    pagEl.innerHTML = `<span>0 records total</span>`;
  } else {
    pagEl.innerHTML = `
      <span>Showing <strong>${startIdx + 1}–${endIdx}</strong> of <strong>${totalCount}</strong> records (Page <strong>${queryPage}</strong> / <strong>${totalPages}</strong>)</span>
      <div class="pagination-controls">
        <button onclick="goQueryPage(1)" ${queryPage <= 1 ? 'disabled' : ''}>First</button>
        <button onclick="goQueryPage(${queryPage - 1})" ${queryPage <= 1 ? 'disabled' : ''}>Prev</button>
        <button onclick="goQueryPage(${queryPage + 1})" ${queryPage >= totalPages ? 'disabled' : ''}>Next</button>
        <button onclick="goQueryPage(${totalPages})" ${queryPage >= totalPages ? 'disabled' : ''}>Last</button>
      </div>`;
  }
}

function openQueryDetailModal(queryId, tab) {
  detailModalQueryId = queryId;
  detailModalTab = tab || "layer1";
  renderDetailModal();
  document.getElementById("queryDetailModal").classList.add("open");
}

function switchDetailModalTab(tab) {
  detailModalTab = tab;
  renderDetailModal();
}

function closeQueryDetailModal() {
  document.getElementById("queryDetailModal").classList.remove("open");
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeQueryDetailModal();
});

function renderDetailModal() {
  if (!currentReport || !activeMode || !detailModalQueryId) return;
  const mres = currentReport.mode_results[activeMode];
  const r = (mres.per_query || []).find(item => item.query_id === detailModalQueryId);
  if (!r) return;

  const diagHtml = r.diagnosis
    ? `<span class="pill fail">${escapeHtml(r.diagnosis)}</span>`
    : `<span class="pill pass">PASS</span>`;
  document.getElementById("detailModalTitle").innerHTML = `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
      <strong class="mono" style="font-size:15px;">${escapeHtml(r.query_id)}</strong>
      <span class="pill">${escapeHtml(MODE_LABELS[activeMode] || activeMode)}</span>
      <span class="pill">${escapeHtml(r.modality)}</span>
      <span class="pill">${escapeHtml(r.user_persona)}</span>
      ${diagHtml}
    </div>
    <div style="font-size:13px;color:#e2e8f0;">${escapeHtml(r.query)}</div>
  `;

  document.getElementById("detailTabL1").classList.toggle("active", detailModalTab === "layer1");
  document.getElementById("detailTabL2").classList.toggle("active", detailModalTab === "layer2");

  const bodyEl = document.getElementById("detailModalBody");
  bodyEl.innerHTML = detailModalTab === "layer1"
    ? renderLayer1DetailHtml(r)
    : renderLayer2DetailHtml(r);
  bodyEl.scrollTop = 0;
}

function renderLayer1DetailHtml(r) {
  const gtDocs = r.ground_truth_docs || [];
  const retDocs = r.retrieved_docs || [];
  const leakSet = new Set(r.leaked_docs || []);

  // Build GT map (doc_id -> relevance label)
  const gtMap = new Map();
  gtDocs.forEach(g => {
    const id = String(g.doc_id || g.document_id || "");
    const rel = Number(g.relevance ?? g.query_relevance_label ?? 1);
    if (id) gtMap.set(id, Math.max(gtMap.get(id) || 0, rel));
  });

  // Deduplicated ranked list (matches StandardIRMetricsEvaluator)
  const ranked = [];
  const seen = new Set();
  retDocs.forEach(d => {
    const id = String(d.document_id || d.doc_id || "");
    if (id && !seen.has(id)) {
      seen.add(id);
      ranked.push({ id, score: d.relevance_score });
    }
  });

  const totalRel = gtMap.size;
  const rankRowsHtml = ranked.map((d, idx) => {
    const rank = idx + 1;
    const isHit = gtMap.has(d.id);
    const isLeak = leakSet.has(d.id);
    const qrel = isHit ? `Relevant (grade=${gtMap.get(d.id)})` : 'Unlabeled (Hole / Non-target)';
    const badge = isLeak
      ? '<span class="pill fail">ACL Leak</span>'
      : (isHit ? '<span class="pill pass">GT Hit</span>' : '<span class="pill">Miss / Hole</span>');
    return `<tr>
      <td class="mono">#${rank}</td>
      <td class="mono">${escapeHtml(d.id)}</td>
      <td class="mono">${d.score ?? 'N/A'}</td>
      <td>${qrel}</td>
      <td>${badge}</td>
    </tr>`;
  }).join("") || '<tr><td colspan="5" class="muted">No documents retrieved</td></tr>';

  const missedGt = [...gtMap.keys()].filter(id => !seen.has(id));
  const gtSummaryHtml = totalRel === 0
    ? '<span class="muted">No expected documents (Negative / ACL isolation test case; StandardIR metrics are N/A)</span>'
    : `<strong>${totalRel}</strong> expected document(s): ` +
      [...gtMap.entries()].map(([id, rel]) => {
        const hitRank = ranked.findIndex(d => d.id === id) + 1;
        return `<span class="doc-tag ${hitRank > 0 ? 'hit' : 'leak'}">${escapeHtml(id)} (rel=${rel}, ${hitRank > 0 ? 'Hit #' + hitRank : 'Missed'})</span>`;
      }).join("");

  // StandardIR step-by-step formulas
  let stdIrRows = "";
  if (totalRel === 0) {
    stdIrRows = '<tr><td colspan="3" class="muted">Negative test case has no Ground Truth; all StandardIR metrics are N/A and excluded from positive recall averages.</td></tr>';
  } else {
    const hitsAt = (k) => ranked.slice(0, k).filter(d => gtMap.has(d.id)).length;
    const h1 = hitsAt(1), h3 = hitsAt(3), h5 = hitsAt(5);
    const firstHitIdx = ranked.slice(0, 10).findIndex(d => gtMap.has(d.id));
    const firstHitRank = firstHitIdx >= 0 ? firstHitIdx + 1 : null;

    // MAP@10 breakdown
    let runningHits = 0;
    const apTerms = [];
    ranked.slice(0, 10).forEach((d, idx) => {
      if (gtMap.has(d.id)) {
        runningHits += 1;
        apTerms.push(`#${idx + 1}: ${runningHits}/${idx + 1} (${(runningHits / (idx + 1)).toFixed(3)})`);
      }
    });

    stdIrRows = `
      <tr>
        <td class="mono">Recall@1 / @3 / @5</td>
        <td class="mono">${fmtPct(r.recall_at_1)} / ${fmtPct(r.recall_at_3)} / ${fmtPct(r.recall_at_5)}</td>
        <td class="mono">Hits / |GT|: R@1 = ${h1}/${totalRel}, R@3 = ${h3}/${totalRel}, R@5 = ${h5}/${totalRel}${missedGt.length ? ` (Missed: ${missedGt.map(escapeHtml).join(', ')})` : ''}</td>
      </tr>
      <tr>
        <td class="mono">Precision@3 / @5</td>
        <td class="mono">${fmtPct(r.precision_at_3)} / ${fmtPct(r.precision_at_5)}</td>
        <td class="mono">Hits in Top-K / fixed K: P@3 = ${h3}/3, P@5 = ${h5}/5 (Note: denominator stays K even if only ${ranked.length} doc(s) returned)</td>
      </tr>
      <tr>
        <td class="mono">HitRate@3 / @5</td>
        <td class="mono">${fmtPct(r.hit_rate_at_3)} / ${fmtPct(r.hit_rate_at_5)}</td>
        <td class="mono">At least 1 hit in Top-K: Top-3 has ${h3} hit(s) → ${h3 > 0 ? '1' : '0'}; Top-5 has ${h5} hit(s) → ${h5 > 0 ? '1' : '0'}</td>
      </tr>
      <tr>
        <td class="mono">MRR@10</td>
        <td class="mono">${fmtNum(r.mrr_at_10, 3)}</td>
        <td class="mono">${firstHitRank ? `First hit at rank #${firstHitRank} → 1 / ${firstHitRank} = ${(1 / firstHitRank).toFixed(3)}` : 'No hit in Top-10 → 0.000'}</td>
      </tr>
      <tr>
        <td class="mono">MAP@10</td>
        <td class="mono">${fmtNum(r.map_at_10, 3)}</td>
        <td>
          <div style="margin-bottom:4px;">Mean Average Precision: for <strong>every relevant document hit in Top-10</strong>, compute Precision@rank at that position, sum them, and divide by |GT|. Unlike MRR (which only checks the first hit), MAP rewards ranking <strong>all</strong> relevant documents near the top and penalizes misses or lower ranks.</div>
          <div class="mono" style="color:var(--accent);">${apTerms.length ? `Σ(P@hit_rank) / |GT| = (${apTerms.join(' + ')}) / ${totalRel} = ${fmtNum(r.map_at_10, 3)}` : `No hit in Top-10 → 0 / ${totalRel} = 0.000`}</div>
        </td>
      </tr>
    `;
  }

  // DocumentRetrieval (MS) exact step-by-step formulas (matches azure.ai.evaluation.DocumentRetrievalEvaluator)
  const holeDocs = ranked.filter(d => !gtMap.has(d.id)).map(d => d.id);
  const holesCount = r.ms_holes != null ? r.ms_holes : holeDocs.length;
  const aclCount = r.acl_leakage_count ?? 0;
  const slaMax = (currentReport.quality_gate_thresholds || {}).latency_p95_ms_max;

  let docRetRowsHtml = "";
  if (totalRel === 0) {
    docRetRowsHtml = '<tr><td colspan="3" class="muted">Negative test case has no qrels labels (Ground Truth is empty); DocumentRetrievalEvaluator metrics are N/A.</td></tr>';
  } else {
    const kDoc = 3;
    const actualTopK = [0, 1, 2].map(i => (ranked[i] && gtMap.has(ranked[i].id)) ? Number(gtMap.get(ranked[i].id)) : 0);
    const allGtRels = [...gtMap.values()].map(Number).sort((a, b) => b - a);
    const idealTopK = [0, 1, 2].map(i => allGtRels[i] ?? 0);

    // 1) NDCG@3
    const dcgTerm = (rel, rank) => (Math.pow(2, rel) - 1) / Math.log2(rank + 1);
    const dcgParts = actualTopK.map((rel, i) => {
      const rank = i + 1;
      const val = dcgTerm(rel, rank);
      return `(2^${rel}-1)/log₂(${rank + 1})=${val.toFixed(3)}`;
    });
    const idcgParts = idealTopK.map((rel, i) => {
      const rank = i + 1;
      const val = dcgTerm(rel, rank);
      return `(2^${rel}-1)/log₂(${rank + 1})=${val.toFixed(3)}`;
    });
    const dcgVal = actualTopK.reduce((acc, rel, i) => acc + dcgTerm(rel, i + 1), 0);
    const idcgVal = idealTopK.reduce((acc, rel, i) => acc + dcgTerm(rel, i + 1), 0);
    const ndcgCalc = idcgVal > 0 ? (dcgVal / idcgVal).toFixed(3) : 'N/A';

    // 2) Fidelity: weight(r) = 2^(r+1) - 1 for r >= 1
    const fidWeight = (rel) => Math.pow(2, rel + 1) - 1;
    const retHitRels = ranked.map(d => gtMap.has(d.id) ? Number(gtMap.get(d.id)) : 0).filter(rel => rel >= 1);
    const gtPosRels = allGtRels.filter(rel => rel >= 1);
    const fidNumTerms = retHitRels.map(rel => `w(${rel})=${fidWeight(rel)}`);
    const fidDenTerms = gtPosRels.map(rel => `w(${rel})=${fidWeight(rel)}`);
    const fidNum = retHitRels.reduce((acc, rel) => acc + fidWeight(rel), 0);
    const fidDen = gtPosRels.reduce((acc, rel) => acc + fidWeight(rel), 0);
    const fidCalc = fidDen > 0 ? (fidNum / fidDen).toFixed(3) : 'N/A';

    // 3) XDCG@3: discount_factor = 0.6, numerator = Σ 25 * rel_i * 0.6^(i-1), denominator = Σ 0.6^(i-1)
    const dFactor = 0.6;
    const xdcgNumTerms = actualTopK.map((rel, i) => {
      const w = Math.pow(dFactor, i);
      const val = 25 * rel * w;
      return `25×${rel}×0.6^${i}=${val.toFixed(2)}`;
    });
    const xdcgDenTerms = [0, 1, 2].map(i => Math.pow(dFactor, i).toFixed(2));
    const xdcgNum = actualTopK.reduce((acc, rel, i) => acc + 25 * rel * Math.pow(dFactor, i), 0);
    const xdcgDen = [0, 1, 2].reduce((acc, i) => acc + Math.pow(dFactor, i), 0);
    const xdcgCalc = (xdcgNum / xdcgDen).toFixed(2);
    const top1Doc = ranked[0] ? `${escapeHtml(ranked[0].id)} (qrel=${actualTopK[0]})` : 'No retrieved doc (0)';

    docRetRowsHtml = `
      <tr>
        <td class="mono">NDCG@3</td>
        <td class="mono">${fmtNum(r.ms_ndcg_at_3, 3)}</td>
        <td>
          <div style="margin-bottom:4px;">Normalized Discounted Cumulative Gain (ratio of actual Top-3 ranking to ideal ranking; misses/empty slots score qrel=0):</div>
          <div class="mono" style="font-size:11.5px; line-height:1.6;">
            Actual Top-3 qrel = [${actualTopK.join(', ')}] → DCG@3 = ${dcgParts.join(' + ')} = <strong>${dcgVal.toFixed(3)}</strong><br/>
            Ideal Top-3 qrel = [${idealTopK.join(', ')}] → IDCG@3 = ${idcgParts.join(' + ')} = <strong>${idcgVal.toFixed(3)}</strong><br/>
            <span style="color:var(--accent);">NDCG@3 = DCG@3 / IDCG@3 = ${dcgVal.toFixed(3)} / ${idcgVal.toFixed(3)} = ${ndcgCalc}</span>
          </div>
        </td>
      </tr>
      <tr>
        <td class="mono">Fidelity</td>
        <td class="mono">${fmtNum(r.ms_fidelity, 3)}</td>
        <td>
          <div style="margin-bottom:4px;">Weighted recall fidelity (ratio of weighted quality across all retrieved relevant docs vs all known GT docs, weight <span class="mono">w(r) = 2^(r+1) - 1</span> for r≥1, e.g., rel=4→31, rel=2→7, rel=1→3):</div>
          <div class="mono" style="font-size:11.5px; line-height:1.6;">
            Retrieved Relevant Sum = ${fidNumTerms.length ? fidNumTerms.join(' + ') : '0'} = <strong>${fidNum}</strong><br/>
            Full GT Sum = ${fidDenTerms.length ? fidDenTerms.join(' + ') : '0'} = <strong>${fidDen}</strong><br/>
            <span style="color:var(--accent);">Fidelity = ${fidNum} / ${fidDen} = ${fidCalc}</span>
          </div>
        </td>
      </tr>
      <tr>
        <td class="mono">XDCG@3 &amp; Top1 Rel</td>
        <td class="mono">${fmtNum(r.ms_xdcg_at_3, 2)} (Top1: ${fmtNum(r.ms_top1_relevance, 2)})</td>
        <td>
          <div style="margin-bottom:4px;">Microsoft Extended DCG (absolute quality score, discount factor <span class="mono">d = 0.6</span>, formula <span class="mono">Σ(25 × rel_i × 0.6^(i-1)) / Σ(0.6^(i-1))</span>):</div>
          <div class="mono" style="font-size:11.5px; line-height:1.6;">
            Numerator = ${xdcgNumTerms.join(' + ')} = <strong>${xdcgNum.toFixed(2)}</strong><br/>
            Denominator = ${xdcgDenTerms.join(' + ')} = <strong>${xdcgDen.toFixed(2)}</strong><br/>
            <span style="color:var(--accent);">XDCG@3 = ${xdcgNum.toFixed(2)} / ${xdcgDen.toFixed(2)} = ${xdcgCalc}</span>; Top-1 Doc: ${top1Doc}
          </div>
        </td>
      </tr>
      <tr>
        <td class="mono">Holes &amp; Holes Ratio</td>
        <td class="mono">${holesCount} (${fmtPct(r.ms_holes_ratio)})</td>
        <td>
          <div style="margin-bottom:4px;">Labeling holes (number of retrieved documents absent from qrels <span class="mono">|Retrieved \\ GT|</span>, lower is better):</div>
          <div class="mono" style="font-size:11.5px; line-height:1.6;">
            <span style="color:var(--accent);">Holes = ${holesCount}, Holes Ratio = ${ranked.length ? `${holesCount} / ${ranked.length} = ${fmtPct(holesCount / ranked.length)}` : 'No docs (0.0%)'}</span>${holeDocs.length ? `<br/>Unlabeled docs: ${holeDocs.map(escapeHtml).join(', ')}` : ''}
          </div>
        </td>
      </tr>
    `;
  }

  return `
    <div class="calc-section">
      <h3>1. Ground Truth vs Retrieved Documents</h3>
      <div style="margin-bottom:10px;">${gtSummaryHtml}</div>
      <table class="calc-table">
        <thead><tr><th>Rank</th><th>Document ID</th><th>Score</th><th>Label (qrel)</th><th>Verdict</th></tr></thead>
        <tbody>${rankRowsHtml}</tbody>
      </table>
    </div>

    <div class="calc-section">
      <h3>2. StandardIRMetricsEvaluator (Custom Standard IR Breakdown)</h3>
      <table class="calc-table">
        <thead><tr><th>Metric</th><th>Value</th><th>Formula &amp; Substitution</th></tr></thead>
        <tbody>${stdIrRows}</tbody>
      </table>
    </div>

    <div class="calc-section">
      <h3>3. DocumentRetrievalEvaluator (MS Built-in Ranking &amp; Label Quality)</h3>
      <table class="calc-table">
        <thead><tr><th>Metric</th><th>Value</th><th>Formula &amp; Step-by-Step Calculation</th></tr></thead>
        <tbody>${docRetRowsHtml}</tbody>
      </table>
    </div>

    <div class="calc-section">
      <h3>4. AclLeakage &amp; Latency (Security Gate &amp; Performance)</h3>
      <table class="calc-table">
        <thead><tr><th>Metric</th><th>Value</th><th>Details</th></tr></thead>
        <tbody>
          <tr>
            <td class="mono">ACL Compliance / Leaks</td>
            <td class="mono">${aclCount === 0 ? 'PASS (0 leaks)' : `FAIL (${aclCount} leaked)`}</td>
            <td>${aclCount === 0 ? 'No forbidden_docs matched; permission isolation verified' : `Leaked docs: ${(r.leaked_docs || []).map(escapeHtml).join(', ')}`}</td>
          </tr>
          <tr>
            <td class="mono">End-to-End Latency</td>
            <td class="mono">${r.latency_ms != null ? r.latency_ms + ' ms' : 'N/A'}</td>
            <td>${slaMax ? `Global P95 SLA gate ≤ ${slaMax} ms` : 'Single-query retrieval latency'}</td>
          </tr>
          <tr>
            <td class="mono">Semantic Ranker Calls</td>
            <td class="mono">${r.semantic_ranker_calls ?? 0} calls</td>
            <td>Number of semantic reranker / KB semantic calls triggered</td>
          </tr>
        </tbody>
      </table>
    </div>
  `;
}

function renderLayer2DetailHtml(r) {
  const hasL2 = !!currentReport.llm_judge_enabled;
  const hasAny = r.llm_retrieval != null || r.llm_groundedness != null || r.llm_relevance != null || r.llm_completeness != null;
  if (!hasAny && !r.llm_error) {
    return `<div class="calc-section"><div class="muted">${hasL2 ? 'This query was not included in the Layer 2 sample for this run.' : 'Layer 2 (LLM-as-a-Judge) was not enabled for this run.'}</div></div>`;
  }

  const answerCard = r.generated_answer
    ? `<div class="calc-section">
         <h3>Generated RAG Answer <span class="muted" style="font-weight:400;">Model: ${escapeHtml(currentReport.llm_answer_model || 'N/A')}</span></h3>
         <div style="white-space:pre-wrap;word-break:break-word;color:#f1f5f9;">${escapeHtml(r.generated_answer)}</div>
       </div>`
    : "";

  const errCard = r.llm_error
    ? `<div class="calc-section" style="border-color:rgba(239,68,68,0.6);">
         <h3 style="color:var(--fail);">Layer 2 Execution Error</h3>
         <div class="mono" style="color:var(--fail);white-space:pre-wrap;">${escapeHtml(r.llm_error)}</div>
       </div>`
    : "";

  const judgeCards = [
    { name: "RetrievalEvaluator (Chunk Relevance & Ranking)", score: r.llm_retrieval, threshold: 3.5, reason: r.llm_retrieval_reason },
    { name: "GroundednessEvaluator (Faithfulness / Anti-Hallucination)", score: r.llm_groundedness, threshold: 4.0, reason: r.llm_groundedness_reason },
    { name: "RelevanceEvaluator (Answer Relevance)", score: r.llm_relevance, threshold: 4.0, reason: r.llm_relevance_reason },
    { name: "ResponseCompletenessEvaluator (Answer Completeness)", score: r.llm_completeness, threshold: 3.5, reason: r.llm_completeness_reason },
  ].map(item => {
    const pass = item.score != null ? item.score >= item.threshold : null;
    const scorePill = item.score != null
      ? `<span class="pill ${pass ? 'pass' : 'fail'}">${fmtNum(item.score, 1)} / 5 (Gate ≥${item.threshold})</span>`
      : '<span class="pill">N/A</span>';
    return `<div class="l2-reason-card">
      <div class="l2-head">
        <span>${item.name}</span>
        ${scorePill}
      </div>
      <div class="l2-text">${item.reason ? escapeHtml(item.reason) : '<span class="muted">No judge reasoning text available</span>'}</div>
    </div>`;
  }).join("");

  return `${errCard}${answerCard}
    <div class="calc-section">
      <h3>LLM-as-a-Judge Scores &amp; Reasoning <span class="muted" style="font-weight:400;">Judge Model: ${escapeHtml(currentReport.llm_judge_model || 'N/A')}</span></h3>
      ${judgeCards}
    </div>`;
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
