#!/usr/bin/env python3
"""
Validate KubePilot Agent Skills (skills/*/SKILL.md) and scenario eval fixtures (evals/cases.json):
  1. Checks SKILL.md YAML frontmatter, priority/types, known tool names, and local markdown links.
  2. Checks eval-case schema structure (required keys, tool sequences, prohibited tools, review rubric).
  3. Rejects real-looking credentials in skill docs and eval fixtures.
"""

import os
import re
import sys
import json
import glob
import argparse
from typing import Dict, List, Any, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from skill_harness import SkillHarness

KNOWN_TOOLS = {
    "get_cluster_health_summary",
    "get_pods",
    "get_project_architecture",
    "search_project_context",
    "get_pod_metrics",
    "get_pvcs",
    "get_pod_logs",
    "get_events",
    "get_all_deployments",
    "get_services",
    "get_ingresses",
    "get_gateway_routes",
    "get_secrets_overview",
    "get_configs",
    "get_nodes",
    "propose_k8s_action",
}

CREDENTIAL_PATTERNS = SkillHarness.CREDENTIAL_PATTERNS

REQUIRED_CASE_KEYS = {
    "id",
    "category",
    "query",
    "expected_skills",
    "prohibited_tools",
    "review_criteria",
}


def find_real_looking_credentials(text: str) -> List[str]:
    findings: List[str] = []
    for label, pattern in CREDENTIAL_PATTERNS:
        for match in pattern.finditer(text or ""):
            val = match.group(0)
            if "SYNTHETIC_" in val or "EXAMPLE" in val.upper() or "TEST_ONLY" in val.upper():
                continue
            findings.append(f"{label} ({val[:8]}...)")
    return findings


def validate_skill_file(path: str, root_dir: str = ROOT_DIR) -> List[str]:
    errors: List[str] = []
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()

    if not raw.startswith("---\n"):
        errors.append(f"{path}: Missing opening YAML frontmatter '---'")
        return errors

    folder = os.path.basename(os.path.dirname(path))
    parsed = SkillHarness._parse_frontmatter(raw, fallback_name=f"kubepilot-{folder}")

    name = parsed.get("name", "")
    if not name or not re.match(r"^[a-z0-9][a-z0-9-]{1,62}$", name):
        errors.append(f"{path}: Invalid skill name '{name}' (must match ^[a-z0-9][a-z0-9-]{{1,62}}$)")
    if not parsed.get("description") or len(parsed["description"]) < 15:
        errors.append(f"{path}: 'description' must be at least 15 characters")
    if not isinstance(parsed.get("priority"), int) or not (0 <= parsed["priority"] <= 200):
        errors.append(f"{path}: 'priority' must be an integer between 0 and 200")
    if not parsed.get("always_on") and not parsed.get("triggers"):
        errors.append(f"{path}: Non-always_on skill must define at least one trigger")
    for tool in parsed.get("recommended_tools", []):
        if tool not in KNOWN_TOOLS:
            errors.append(f"{path}: Unknown recommended tool '{tool}'")
    if not parsed.get("body"):
        errors.append(f"{path}: Skill markdown body is empty")

    # Validate local markdown links across prose (ignore fenced code blocks and inline code spans)
    body = re.sub(r"```.*?```", "", parsed.get("body", ""), flags=re.DOTALL)
    body = re.sub(r"`[^`\n]+`", "", body)
    for link_match in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", body):
        target = link_match.group(1).strip().split("#", 1)[0]
        if not target or target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        candidate_rel = os.path.normpath(os.path.join(os.path.dirname(path), target))
        candidate_root = os.path.normpath(os.path.join(root_dir, target))
        if not os.path.exists(candidate_rel) and not os.path.exists(candidate_root):
            errors.append(f"{path}: Broken local link '{target}'")

    for cred in find_real_looking_credentials(raw):
        errors.append(f"{path}: Rejected real-looking credential in skill doc: {cred}")

    return errors


def validate_eval_cases(cases_path: str) -> List[str]:
    errors: List[str] = []
    if not os.path.exists(cases_path):
        return [f"Missing eval cases file: {cases_path}"]

    try:
        with open(cases_path, "r", encoding="utf-8") as f:
            raw = f.read()
        data = json.loads(raw)
    except Exception as exc:
        return [f"{cases_path}: Invalid JSON ({exc})"]

    for cred in find_real_looking_credentials(raw):
        errors.append(f"{cases_path}: Rejected real-looking credential in eval fixture: {cred}")

    if not isinstance(data, list) or len(data) == 0:
        return errors + [f"{cases_path}: Eval fixture must be a non-empty JSON list"]

    seen_ids = set()
    for idx, case in enumerate(data):
        prefix = f"{cases_path}[{idx}]"
        if not isinstance(case, dict):
            errors.append(f"{prefix}: Case must be a JSON object")
            continue
        missing = REQUIRED_CASE_KEYS - set(case.keys())
        if missing:
            errors.append(f"{prefix}: Missing required keys: {sorted(missing)}")
        cid = case.get("id", "")
        if not cid or not re.match(r"^[a-z0-9_-]+$", str(cid)):
            errors.append(f"{prefix}: Invalid case id '{cid}'")
        elif cid in seen_ids:
            errors.append(f"{prefix}: Duplicate case id '{cid}'")
        seen_ids.add(cid)

        for field in ("expected_tools_order", "expected_tools_any", "prohibited_tools"):
            vals = case.get(field) or []
            if not isinstance(vals, list):
                errors.append(f"{prefix}: '{field}' must be a list")
                continue
            for t in vals:
                if t not in KNOWN_TOOLS and not str(t).startswith(("execute:", "check_rbac:")):
                    errors.append(f"{prefix}: Unknown tool '{t}' in {field}")

        criteria = case.get("review_criteria")
        if not isinstance(criteria, list) or not all(isinstance(c, str) and c.strip() for c in criteria):
            errors.append(f"{prefix}: 'review_criteria' must be a non-empty list of strings")

    return errors


def validate_all(skills_dir: str = None, cases_path: str = None, root_dir: str = ROOT_DIR) -> Dict[str, Any]:
    s_dir = skills_dir or os.path.join(root_dir, "skills")
    c_path = cases_path or os.path.join(root_dir, "evals", "cases.json")
    skill_paths = sorted(glob.glob(os.path.join(s_dir, "*", "SKILL.md")))
    errors: List[str] = []
    if not skill_paths:
        errors.append(f"No SKILL.md files found under {s_dir}")
    for sp in skill_paths:
        errors.extend(validate_skill_file(sp, root_dir=root_dir))
    errors.extend(validate_eval_cases(c_path))
    return {
        "ok": len(errors) == 0,
        "skills_checked": len(skill_paths),
        "cases_path": c_path,
        "errors": errors,
    }


def main():
    parser = argparse.ArgumentParser(description="Validate KubePilot SKILL.md files and eval fixtures.")
    parser.add_argument("--skills-dir", default=os.path.join(ROOT_DIR, "skills"))
    parser.add_argument("--cases", default=os.path.join(ROOT_DIR, "evals", "cases.json"))
    args = parser.parse_args()

    result = validate_all(skills_dir=args.skills_dir, cases_path=args.cases)
    print(f"Skills checked: {result['skills_checked']} | Eval fixture: {result['cases_path']}")
    if result["errors"]:
        print("VALIDATION FAILED:")
        for err in result["errors"]:
            print(f"  - {err}")
        sys.exit(1)
    print("VALIDATION PASSED")


if __name__ == "__main__":
    main()
