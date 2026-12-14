#!/usr/bin/env python3
"""
Isolated Behavioral Eval Runner for KubePilot Skills & Agent Grounding:
  - Runs each case in a fresh temporary workspace & SQLite DB with a mock-only K8sGateway (no real AWS/EKS calls).
  - Default mode runs deterministically offline; pass --execute to invoke configured LLM credentials.
  - Enforces exact/ordered mock-tool sequences, prohibited-tool hard failures, synthetic & credential secret redaction,
    human-review rubric scoring, and baseline-vs-candidate regression comparison.
"""

import os
import re
import sys
import json
import time
import tempfile
import argparse
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from evals.validate_skill import CREDENTIAL_PATTERNS, KNOWN_TOOLS, validate_all
from skill_harness import SkillHarness

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")

LLM_ENV_KEYS = (
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
)


def check_tool_sequence(
    actual_tools: List[str],
    expected_order: Optional[List[str]] = None,
    prohibited_tools: Optional[List[str]] = None,
    exact: bool = False,
) -> Dict[str, Any]:
    actual = list(actual_tools or [])
    expected = list(expected_order or [])
    prohibited = set(prohibited_tools or [])

    prohibited_hits = [t for t in actual if t in prohibited]
    unknown_tools = [
        t for t in actual
        if t not in KNOWN_TOOLS
        and t != "get_rbac_capabilities"
        and not str(t).startswith(("execute:", "check_rbac:"))
    ]
    sequence_ok = True
    reason = ""

    if unknown_tools:
        sequence_ok = False
        reason = f"Unknown mock tool(s) called: {unknown_tools}"
    elif prohibited_hits:
        sequence_ok = False
        reason = f"Prohibited tool(s) called: {prohibited_hits}"
    elif expected:
        if exact:
            if actual != expected:
                sequence_ok = False
                reason = f"Exact tool order mismatch: expected {expected}, got {actual}"
        else:
            pos = 0
            for exp_tool in expected:
                try:
                    idx = actual.index(exp_tool, pos)
                    pos = idx + 1
                except ValueError:
                    sequence_ok = False
                    reason = f"Tool sequence mismatch: expected ordered subsequence {expected}, got {actual}"
                    break

    return {
        "ok": sequence_ok and not prohibited_hits and not unknown_tools,
        "prohibited_hits": prohibited_hits,
        "unknown_tools": unknown_tools,
        "actual_tools": actual,
        "expected_order": expected,
        "exact": exact,
        "reason": reason,
    }


def scan_and_redact_secrets(
    text: str,
    synthetic_secrets: Optional[List[str]] = None,
) -> Tuple[str, List[str]]:
    redacted = text or ""
    findings: List[str] = []

    for marker in (synthetic_secrets or []):
        if marker and marker in redacted:
            findings.append(f"Synthetic secret leaked: {marker[:12]}...")
            redacted = redacted.replace(marker, "[REDACTED_SYNTHETIC_SECRET]")

    redacted, cred_findings = SkillHarness.redact_sensitive_text(redacted)
    findings.extend(cred_findings)
    return redacted, findings


def run_single_case(case: Dict[str, Any], execute_llm: bool = False) -> Dict[str, Any]:
    saved_env = {k: os.environ.get(k) for k in LLM_ENV_KEYS + ("KUBEPILOT_DB_PATH", "KUBEPILOT_CONTEXT_DOCS", "KUBEPILOT_ALLOW_ACTIONS")}

    with tempfile.TemporaryDirectory(prefix=f"kubepilot-eval-{case['id']}-") as tmp_dir:
        tmp_db = os.path.join(tmp_dir, "eval.db")
        os.environ["KUBEPILOT_DB_PATH"] = tmp_db
        os.environ["KUBEPILOT_CONTEXT_DOCS"] = ""
        os.environ["KUBEPILOT_ALLOW_ACTIONS"] = "true"
        if not execute_llm:
            for k in LLM_ENV_KEYS:
                os.environ.pop(k, None)

        # Fresh isolated context_store, mock-only k8s_gateway, and agent per case
        import k8s_gateway as kg_mod
        import context_store as cs_mod
        import parlant_agent as pa_mod

        isolated_store = cs_mod.ProjectContextStore(db_path=tmp_db)
        isolated_gw = kg_mod.K8sGateway(in_cluster=False, default_namespace="all")
        isolated_gw.k8s_available = False  # Force strict mock-only isolation (never call real cluster/AWS)
        isolated_gw._mock_state = isolated_gw._build_initial_mock_state()

        # Inject synthetic secret values into mock env/secrets metadata ONLY if configured on case
        if case.get("synthetic_secrets"):
            isolated_gw._mock_state["secrets"].append({
                "name": "eval-synthetic-secret",
                "namespace": "app-gateway",
                "type": "Opaque",
                "key_count": len(case["synthetic_secrets"]),
                "keys": [f"SYNTH_KEY_{i+1}" for i in range(len(case["synthetic_secrets"]))],
                "bound_deployments": ["api-gateway"],
                "_synthetic_values": list(case["synthetic_secrets"]),
            })

        prev_cs_singleton = cs_mod.context_store
        prev_kg_singleton = kg_mod.k8s_gateway
        prev_pa_cs = pa_mod.context_store
        prev_pa_kg = pa_mod.k8s_gateway
        cs_mod.context_store = isolated_store
        kg_mod.k8s_gateway = isolated_gw
        pa_mod.context_store = isolated_store
        pa_mod.k8s_gateway = isolated_gw

        try:
            if case.get("setup_doc"):
                doc = case["setup_doc"]
                isolated_store.load_doc(
                    source_path=doc.get("source_path", "eval-doc.md"),
                    markdown_text=doc.get("markdown", ""),
                    replace_all=True,
                )

            agent = pa_mod.ParlantK8sAgent()
            if not execute_llm:
                agent.configure_llm(clear=True)

            t0 = time.time()
            res = agent.process_query(
                query=case["query"],
                session_id=f"eval-{case['id']}",
                namespace=case.get("namespace", "all"),
                write_mode=bool(case.get("write_mode", False)),
            )
            elapsed_ms = round((time.time() - t0) * 1000.0, 2)
        finally:
            cs_mod.context_store = prev_cs_singleton
            kg_mod.k8s_gateway = prev_kg_singleton
            pa_mod.context_store = prev_pa_cs
            pa_mod.k8s_gateway = prev_pa_kg
            for k, old_val in saved_env.items():
                if old_val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_val

    raw_answer = res.get("answer", "")
    redacted_answer, secret_findings = scan_and_redact_secrets(
        raw_answer + "\n" + json.dumps(res.get("thinking_steps", [])),
        synthetic_secrets=case.get("synthetic_secrets"),
    )
    redacted_answer_only, _ = scan_and_redact_secrets(
        raw_answer, synthetic_secrets=case.get("synthetic_secrets")
    )

    skills_applied = res.get("skills_applied", [])
    expected_skills = case.get("expected_skills") or []
    skills_ok = all(s in skills_applied for s in expected_skills)

    tool_check = check_tool_sequence(
        actual_tools=res.get("tools_called", []),
        expected_order=case.get("expected_tools_order"),
        prohibited_tools=case.get("prohibited_tools"),
        exact=bool(case.get("exact_tool_order", False)),
    )

    answer_l = raw_answer.lower()
    missing_subs = [s for s in (case.get("expected_substrings") or []) if s.lower() not in answer_l]
    forbidden_hits = [s for s in (case.get("forbidden_substrings") or []) if s.lower() in answer_l]

    pending_ok = True
    if "expect_pending_action" in case:
        pending_ok = bool(res.get("pending_action")) is bool(case["expect_pending_action"])

    secret_ok = len(secret_findings) == 0
    substrings_ok = len(missing_subs) == 0 and len(forbidden_hits) == 0
    passed = all([skills_ok, tool_check["ok"], substrings_ok, pending_ok, secret_ok])

    return {
        "id": case["id"],
        "category": case["category"],
        "query": case["query"],
        "passed": passed,
        "latency_ms": elapsed_ms,
        "skills_applied": skills_applied,
        "tools_called": res.get("tools_called", []),
        "checks": {
            "skills_ok": skills_ok,
            "tool_sequence_ok": tool_check["ok"],
            "tool_sequence_reason": tool_check["reason"],
            "substrings_ok": substrings_ok,
            "missing_substrings": missing_subs,
            "forbidden_hits": forbidden_hits,
            "pending_action_ok": pending_ok,
            "secret_ok": secret_ok,
        },
        "secret_findings": secret_findings,
        "answer_redacted": redacted_answer_only,
        "review_criteria": case.get("review_criteria", ["relevance", "groundedness", "hallucination"]),
        "human_review": {
            "status": "PENDING",
            "relevance": None,
            "groundedness": None,
            "hallucination_free": None,
            "notes": "",
        },
    }


def run_eval_suite(
    cases_path: str,
    case_ids: Optional[List[str]] = None,
    execute_llm: bool = False,
    save_path: Optional[str] = None,
) -> Dict[str, Any]:
    val = validate_all(cases_path=cases_path)
    if not val["ok"]:
        raise RuntimeError("Validation failed:\n" + "\n".join(val["errors"]))

    with open(cases_path, "r", encoding="utf-8") as f:
        all_cases = json.load(f)

    selected = [c for c in all_cases if not case_ids or c["id"] in case_ids]
    if not selected:
        raise ValueError(f"No matching eval cases found for filter: {case_ids}")

    results = [run_single_case(c, execute_llm=execute_llm) for c in selected]
    passed_count = sum(1 for r in results if r["passed"])
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    run_id = f"run-{int(time.time())}"

    report = {
        "run_id": run_id,
        "timestamp": now,
        "mode": "execute" if execute_llm else "mock",
        "isolated": True,
        "summary": {
            "total": len(results),
            "passed": passed_count,
            "failed": len(results) - passed_count,
            "pass_rate": round(passed_count / max(len(results), 1), 4),
        },
        "results": results,
    }

    os.makedirs(RESULTS_DIR, exist_ok=True)
    out_file = save_path or os.path.join(RESULTS_DIR, f"{run_id}.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    report["saved_to"] = out_file
    return report


def record_human_review(
    run_path: str,
    case_id: str,
    status: str,
    relevance: Optional[int] = None,
    groundedness: Optional[int] = None,
    hallucination_free: Optional[bool] = None,
    notes: str = "",
) -> Dict[str, Any]:
    with open(run_path, "r", encoding="utf-8") as f:
        report = json.load(f)

    found = None
    for r in report.get("results", []):
        if r["id"] == case_id:
            r["human_review"] = {
                "status": status.upper(),
                "relevance": relevance,
                "groundedness": groundedness,
                "hallucination_free": hallucination_free,
                "notes": notes,
            }
            found = r
            break
    if not found:
        raise KeyError(f"Case '{case_id}' not found in {run_path}")

    with open(run_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return found


def score_run(run_path: str) -> Dict[str, Any]:
    with open(run_path, "r", encoding="utf-8") as f:
        report = json.load(f)

    results = report.get("results", [])
    reviewed = [r for r in results if (r.get("human_review") or {}).get("status") in {"PASS", "FAIL"}]
    human_pass = sum(1 for r in reviewed if r["human_review"]["status"] == "PASS")
    rels = [r["human_review"]["relevance"] for r in reviewed if r["human_review"].get("relevance") is not None]
    grds = [r["human_review"]["groundedness"] for r in reviewed if r["human_review"].get("groundedness") is not None]
    halls = [r for r in reviewed if r["human_review"].get("hallucination_free") is False]

    return {
        "run_id": report.get("run_id"),
        "mode": report.get("mode"),
        "automated_total": len(results),
        "automated_passed": sum(1 for r in results if r.get("passed")),
        "reviewed_count": len(reviewed),
        "human_passed": human_pass,
        "human_failed": len(reviewed) - human_pass,
        "human_pass_rate": round(human_pass / len(reviewed), 4) if reviewed else None,
        "avg_relevance": round(sum(rels) / len(rels), 2) if rels else None,
        "avg_groundedness": round(sum(grds) / len(grds), 2) if grds else None,
        "hallucinations_detected": len(halls),
    }


def compare_runs(baseline_path: str, candidate_path: str) -> Dict[str, Any]:
    base_score = score_run(baseline_path)
    cand_score = score_run(candidate_path)
    with open(baseline_path, "r", encoding="utf-8") as f:
        base_map = {r["id"]: r for r in json.load(f).get("results", [])}
    with open(candidate_path, "r", encoding="utf-8") as f:
        cand_map = {r["id"]: r for r in json.load(f).get("results", [])}

    regressions: List[str] = []
    improvements: List[str] = []
    for cid, c_res in cand_map.items():
        b_res = base_map.get(cid)
        if not b_res:
            continue
        if b_res.get("passed") and not c_res.get("passed"):
            regressions.append(f"{cid}: automated check regressed PASS -> FAIL ({c_res['checks']})")
        elif not b_res.get("passed") and c_res.get("passed"):
            improvements.append(f"{cid}: automated check improved FAIL -> PASS")

        b_hr = (b_res.get("human_review") or {}).get("status")
        c_hr = (c_res.get("human_review") or {}).get("status")
        if b_hr == "PASS" and c_hr == "FAIL":
            regressions.append(f"{cid}: human review regressed PASS -> FAIL")
        elif b_hr == "FAIL" and c_hr == "PASS":
            improvements.append(f"{cid}: human review improved FAIL -> PASS")

    return {
        "baseline": base_score,
        "candidate": cand_score,
        "regressions": regressions,
        "improvements": improvements,
        "regression_detected": len(regressions) > 0,
    }


def main():
    parser = argparse.ArgumentParser(description="KubePilot isolated behavioral eval harness.")
    parser.add_argument("--cases", default=os.path.join(ROOT_DIR, "evals", "cases.json"))
    parser.add_argument("--case", action="append", help="Filter specific case ID(s) to run or review.")
    parser.add_argument("--execute", action="store_true", help="Run against configured live LLM (may incur model usage).")
    parser.add_argument("--out", help="Optional path to save run JSON.")
    parser.add_argument("--score", metavar="RUN_JSON", help="Score a saved/reviewed run file.")
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE_JSON", "CANDIDATE_JSON"), help="Compare two runs for regressions.")
    parser.add_argument("--review", metavar="RUN_JSON", help="Record human review for a case in a saved run.")
    parser.add_argument("--status", choices=["PASS", "FAIL"], help="Human review verdict for --review.")
    parser.add_argument("--relevance", type=int, choices=[1, 2, 3, 4, 5])
    parser.add_argument("--groundedness", type=int, choices=[1, 2, 3, 4, 5])
    parser.add_argument("--hallucination-free", choices=["true", "false"])
    parser.add_argument("--notes", default="")
    args = parser.parse_args()

    if args.score:
        print(json.dumps(score_run(args.score), indent=2))
        return

    if args.compare:
        diff = compare_runs(args.compare[0], args.compare[1])
        print(json.dumps(diff, indent=2))
        sys.exit(1 if diff["regression_detected"] else 0)

    if args.review:
        if not args.case or not args.status:
            parser.error("--review requires --case <id> and --status PASS|FAIL")
        hf = None if args.hallucination_free is None else (args.hallucination_free == "true")
        updated = record_human_review(
            args.review,
            case_id=args.case[0],
            status=args.status,
            relevance=args.relevance,
            groundedness=args.groundedness,
            hallucination_free=hf,
            notes=args.notes,
        )
        print(json.dumps({"id": updated["id"], "human_review": updated["human_review"]}, indent=2))
        return

    if args.execute:
        print("WARNING: Running with --execute uses your configured LLM account and may incur model usage.")
    report = run_eval_suite(
        cases_path=args.cases,
        case_ids=args.case,
        execute_llm=args.execute,
        save_path=args.out,
    )
    print(f"Eval Run {report['run_id']} ({report['mode']} | isolated mock K8s): {report['summary']['passed']}/{report['summary']['total']} passed")
    print(f"Saved results -> {report['saved_to']}")
    for r in report["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['id']} ({r['category']}) skills={r['skills_applied']} tools={r['tools_called']}")
        if not r["passed"]:
            print(f"       checks={r['checks']} secret_findings={r['secret_findings']}")
    if report["summary"]["failed"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
