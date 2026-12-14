---
name: kubepilot-project-context
description: Maintain strict project isolation, understand Live Cluster Auto-Discovery vs selected docs, and keep context doc updates opt-in.
always_on: false
priority: 90
triggers:
  - project
  - context
  - architecture
  - topology
  - dependencies
  - blueprint
  - readme
  - connects
  - workflow
  - overview
recommended_tools:
  - get_project_architecture
  - search_project_context
  - get_services
  - get_ingresses
  - get_gateway_routes
---

# KubePilot Project Context, Isolation & Opt-In Updates

1. **Project & Session Isolation**:
   - Scope every response to the connected cluster (`Live Cluster Auto-Discovery`) or the explicitly active `source_path` in `context_store.py`, plus the current persistent `session_id` only.
   - Never pull context from unrelated projects or mix topology across inactive documents.
2. **Context Sources (`context_store.py`)**:
   - **Live Cluster Auto-Discovery (`mode="live"`, default)**: Queries `K8sGateway` for live `Ingress`, Gateway API (`Gateway`, `HTTPRoute`), Istio (`VirtualService`), `Service`, and `Deployment` topology when `KUBEPILOT_CONTEXT_DOCS=""`.
   - **Selected Markdown Doc (`mode="doc"`)**: Reads heading-indexed chunks (`project_chunks`) and extracted Mermaid/table topology (`service_topology`) strictly for `active_source`.
3. **Opt-In Context Updates & Approval Separation**:
   - Never silently overwrite saved project context or repo `context.md` / `README.md` docs; only update when the user explicitly uploads, selects, or approves updating context documentation.
   - Approval to update documentation/context is **never** approval for a live Kubernetes/cloud infrastructure mutation.
4. **Grounding Workflow**:
   - Call `get_project_architecture` (and `search_project_context` for component queries) and correlate with live `get_pods` / `get_all_deployments` before describing dependencies or blast radius.
