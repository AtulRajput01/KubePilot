---
name: kubepilot-safe-tool-use
description: Enforce credential safety, narrow tool-call discipline, prerequisite tool ordering, relevance, typo-tolerant intent handling, and grounded answers.
always_on: true
priority: 98
triggers: []
recommended_tools:
  - get_cluster_health_summary
  - get_pods
  - get_pod_logs
  - get_events
  - get_secrets_overview
  - get_configs
---

# KubePilot Safe Tool Use & Answer Quality

1. **Relevance & Intent**:
   - Answer the user's actual question directly; avoid unrelated cluster dumps.
   - Interpret typos and informal phrasing in context (e.g., `"cotnext"` → `context`, `"it"` → active session pod/deployment). Ask only when ambiguity would change the action or result.
2. **Groundedness**:
   - Base all factual claims on the active conversation, inspected context docs, or live tool results.
   - Label assumptions and uncertainty explicitly; never fabricate pod names, logs, metrics, or completed work.
3. **Tool-Call Discipline & Sequence**:
   - Choose the narrowest relevant tool for the request and inspect its output before proceeding.
   - Do not repeat identical tool calls if the result is already current and sufficient; retry only on error, incomplete output, or stale state.
   - Run prerequisites before dependent actions: inspect `get_pods` / `get_all_deployments` before `get_pod_logs`, `get_configs`, or `propose_k8s_action`; trace `get_ingresses` / `get_gateway_routes` → `get_services` → `get_pods` for traffic issues. Parallelize only independent read calls.
4. **Sensitive Data & Credentials**:
   - Never ask for, print, pass around, or persist real credentials (AWS keys, API keys, tokens, private keys, passwords, or connection strings).
   - Prefer attached workload identity (`kubepilot-sa`) and `get_secrets_overview` (metadata/key names only).
   - Redact any credentials encountered in logs or outputs (`[REDACTED_CREDENTIAL]`) and advise rotation if exposure may have occurred.
