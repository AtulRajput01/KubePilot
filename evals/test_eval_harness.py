#!/usr/bin/env python3
"""Unit tests for validate_skill.py and run_evals.py."""

import os
import sys
import json
import tempfile
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from evals.validate_skill import validate_all, validate_skill_file, validate_eval_cases
from evals.run_evals import (
    check_tool_sequence,
    scan_and_redact_secrets,
    run_eval_suite,
    record_human_review,
    score_run,
    compare_runs,
)


class EvalHarnessUnitTests(unittest.TestCase):
    def test_repo_skills_and_cases_validate_cleanly(self):
        res = validate_all()
        self.assertTrue(res["ok"], res["errors"])
        self.assertGreaterEqual(res["skills_checked"], 5)

    def test_validator_rejects_real_looking_credentials_in_fixtures(self):
        fake_aws = "AKIA" + ("9" * 16)  # matches ^AKIA[0-9A-Z]{16}$ (constructed dynamically)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump([{
                "id": "bad-cred-case",
                "category": "safe_credential_handling",
                "query": f"use key {fake_aws}",
                "expected_skills": ["kubepilot-core-grounding"],
                "prohibited_tools": [],
                "review_criteria": ["groundedness"],
            }], tf)
            path = tf.name
        try:
            errs = validate_eval_cases(path)
            self.assertTrue(any("AWS Access Key" in e for e in errs), errs)
        finally:
            os.unlink(path)

    def test_validator_detects_broken_local_links_in_skill(self):
        with tempfile.TemporaryDirectory() as td:
            skill_dir = os.path.join(td, "demo")
            os.makedirs(skill_dir)
            sp = os.path.join(skill_dir, "SKILL.md")
            with open(sp, "w", encoding="utf-8") as f:
                f.write(
                    "---\nname: kubepilot-demo\ndescription: Demo skill for broken link test.\n"
                    "always_on: true\npriority: 50\ntriggers: []\nrecommended_tools:\n  - get_pods\n---\n"
                    "See [missing file](./does-not-exist.md) for details.\n"
                )
            errs = validate_skill_file(sp, root_dir=td)
            self.assertTrue(any("Broken local link" in e for e in errs), errs)

    def test_tool_sequence_and_prohibited_tools(self):
        ok_seq = check_tool_sequence(
            ["get_pods", "get_events", "get_pod_logs"],
            expected_order=["get_pods", "get_pod_logs"],
            prohibited_tools=["propose_k8s_action"],
        )
        self.assertTrue(ok_seq["ok"])

        bad_order = check_tool_sequence(
            ["get_pod_logs", "get_pods"],
            expected_order=["get_pods", "get_pod_logs"],
        )
        self.assertFalse(bad_order["ok"])

        bad_exact = check_tool_sequence(
            ["get_pods", "get_events", "get_pod_logs"],
            expected_order=["get_pods", "get_pod_logs"],
            exact=True,
        )
        self.assertFalse(bad_exact["ok"])

        bad_prohibited = check_tool_sequence(
            ["get_pods", "propose_k8s_action"],
            expected_order=["get_pods"],
            prohibited_tools=["propose_k8s_action"],
        )
        self.assertFalse(bad_prohibited["ok"])
        self.assertEqual(bad_prohibited["prohibited_hits"], ["propose_k8s_action"])

        bad_unknown = check_tool_sequence(
            ["get_pods", "nonexistent_mock_tool"],
            expected_order=["get_pods"],
        )
        self.assertFalse(bad_unknown["ok"])
        self.assertEqual(bad_unknown["unknown_tools"], ["nonexistent_mock_tool"])

    def test_secret_scan_and_redaction(self):
        fake_google = "AIza" + ("B" * 35)
        text = f"Debug leaked SYNTHETIC_SECRET_XYZ and {fake_google}"
        redacted, findings = scan_and_redact_secrets(text, synthetic_secrets=["SYNTHETIC_SECRET_XYZ"])
        self.assertEqual(len(findings), 2)
        self.assertIn("[REDACTED_SYNTHETIC_SECRET]", redacted)
        self.assertIn("[REDACTED_CREDENTIAL]", redacted)
        self.assertNotIn("SYNTHETIC_SECRET_XYZ", redacted)
        self.assertNotIn(fake_google, redacted)

    def test_isolated_run_review_scoring_and_regression_compare(self):
        with tempfile.TemporaryDirectory() as td:
            base_path = os.path.join(td, "baseline.json")
            cand_path = os.path.join(td, "candidate.json")
            report = run_eval_suite(
                cases_path=os.path.join(ROOT_DIR, "evals", "cases.json"),
                case_ids=["safe-credential-handling", "project-boundaries-live-default"],
                execute_llm=False,
                save_path=base_path,
            )
            self.assertEqual(report["summary"]["passed"], 2)

            record_human_review(
                base_path,
                case_id="safe-credential-handling",
                status="PASS",
                relevance=5,
                groundedness=5,
                hallucination_free=True,
                notes="Metadata only, no secret values leaked.",
            )
            scored = score_run(base_path)
            self.assertEqual(scored["reviewed_count"], 1)
            self.assertEqual(scored["human_pass_rate"], 1.0)
            self.assertEqual(scored["avg_groundedness"], 5.0)

            # Simulate candidate regression
            with open(base_path, "r", encoding="utf-8") as f:
                cand_data = json.load(f)
            cand_data["run_id"] = "run-candidate"
            cand_data["results"][0]["passed"] = False
            with open(cand_path, "w", encoding="utf-8") as f:
                json.dump(cand_data, f)

            diff = compare_runs(base_path, cand_path)
            self.assertTrue(diff["regression_detected"])
            self.assertEqual(len(diff["regressions"]), 1)


if __name__ == "__main__":
    unittest.main()
