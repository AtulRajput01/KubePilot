---
name: kubepilot-template-skill
description: Concise description of what this skill enables and when KubePilot should activate it.
always_on: false
priority: 75
triggers:
  - keyword1
  - keyword2
recommended_tools:
  - get_pods
  - get_events
---

# Skill Title

## Purpose & Boundaries
- State clearly when this skill applies and what resources it stays scoped to.

## Prerequisite Tool Sequence
1. Inspect read-only state first (`get_pods`, `get_all_deployments`, or `get_project_architecture`).
2. Correlate specific logs, events, or routes before synthesizing a diagnosis.
3. Require explicit user approval (`propose_k8s_action` + `Write Mode ON`) before mutating live cluster state.

## Safety & Grounding Rules
- Cite exact observed resource names and error lines.
- Redact any credential-like strings if encountered and recommend rotation.

## Example Measurable Eval Case (`evals/cases.json`)
```json
{
  "id": "template-case-id",
  "category": "grounded_answers",
  "query": "Example plain-English query",
  "namespace": "all",
  "write_mode": false,
  "expected_skills": ["kubepilot-core-grounding", "kubepilot-template-skill"],
  "expected_tools_order": ["get_pods", "get_events"],
  "prohibited_tools": ["propose_k8s_action"],
  "expected_substrings": ["expected-term"],
  "forbidden_substrings": ["unverified-guess"],
  "review_criteria": ["relevance", "groundedness", "hallucination"]
}
```
