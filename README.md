# KubePilot — Kubernetes AI Diagnostic & Operations Portal

KubePilot is a generic, RBAC-aware Kubernetes diagnostics, architecture discovery, and operations portal. It pairs a plain-English AI assistant (`ParlantK8sAgent`) with a read-first Kubernetes API gateway (`K8sGateway`), a SQLite Knowledge Base (`ProjectContextStore`), and real-time token/cost observability (`LangfuseTracker`).

> **Note:** `README.md` is excluded from container builds via `.dockerignore` and is **not** auto-indexed at startup (`KUBEPILOT_CONTEXT_DOCS=""` by default). KubePilot connects to any cluster and discovers application context live from Kubernetes unless you explicitly load custom documentation.

---

## 1. High-Level Architecture

```mermaid
flowchart TB
    User["Browser UI (static/index.html + portal_ui.js)"] -->|"HTTP JSON (/api/v1/*)"| HTTP["HTTP Server (server.py / app.py)"]

    HTTP --> Agent["ParlantK8sAgent (parlant_agent.py)"]
    HTTP --> Gateway["K8sGateway (k8s_gateway.py)"]
    HTTP --> ContextDB["ProjectContextStore (context_store.py / SQLite)"]
    HTTP --> Telemetry["LangfuseTracker (parlant_agent.py)"]

    Agent -->|"1. API Key Available"| LLM["LLM Tool-Calling Loop (_run_openai_loop / _run_anthropic_loop)"]
    Agent -->|"2. No Key or LLM Error"| Local["Local Diagnostic & Context Engine (_run_local_diagnostic_engine)"]

    LLM -->|"Dispatches 15 Tools"| Gateway
    LLM -->|"Context Tools"| ContextDB
    Local -->|"Direct Correlation"| Gateway
    Local -->|"Live / Doc Context"| ContextDB

    Gateway -->|"in-cluster / kubeconfig + SelfSubjectAccessReview"| K8s["Kubernetes API Server"]
    Gateway -.->|"Fallback when SDK/cluster unavailable"| Mock["Stateful Generic Mock Cluster"]

    Agent --> Telemetry
    Telemetry -->|"Persists Traces"| ContextDB
    Telemetry -.->|"Async HTTP Batch (/api/public/ingestion)"| Langfuse["Langfuse Cloud / Self-Hosted"]
```

### Repository Structure

| Component | Responsibility |
|---|---|
| `server.py` | Primary production HTTP server (`ThreadingHTTPServer`, `PortalRequestHandler`) serving static assets and `/api/v1/*` JSON endpoints without requiring FastAPI/Uvicorn. |
| `app.py` | Equivalent FastAPI + Pydantic API implementation mirroring all `/api/v1/*` routes for Uvicorn deployments. |
| `parlant_agent.py` | Core AI orchestration engine (`ParlantK8sAgent`) implementing guideline enforcement, multi-provider LLM key resolution, multi-turn tool calling, local typo-tolerant diagnostic fallback, and `LangfuseTracker`. |
| `k8s_gateway.py` | Kubernetes SDK wrapper (`K8sGateway`) for cluster inspection, `previous=true` container logs, metrics, runtime RBAC checks (`SelfSubjectAccessReview`), gated write mutations, and local generic mock fallback. |
| `context_store.py` | SQLite persistence layer (`ProjectContextStore`) storing live-vs-doc context mode (`context_settings`), chunked markdown docs (`project_docs`, `project_chunks`, `service_topology`), `chat_sessions`, `telemetry_traces`, and `action_audit_log`. |
| `static/` | Single-page portal (`index.html`, `portal_ui.js`, `styles.css`, `kubepilot_avatar.svg`) with 4 tabs: **AI Chat**, **Cluster Health Grid**, **Project Context DB**, and **Langfuse Telemetry & Cost**, plus top-bar **Write Mode**, **Namespace**, **Model**, and **Configure LLM** controls. |
| `access/` | Least-privilege RBAC manifests (`namespace.yaml`, `serviceaccount.yaml`, `clusterrole-readonly.yaml`, `clusterrole-write.yaml`, and role bindings for ServiceAccounts and cluster users). |
| `skills/project-context/SKILL.md` | Agent skill guide describing Live Cluster Auto-Discovery and runtime context loading. |
| `configmap.yaml`, `secret.yaml`, `deployment.yaml`, `service.yaml`, `kustomization.yaml` | Kubernetes deployment manifests (`kubepilot` namespace, port `8080`, `kubepilot-sa` ServiceAccount, `emptyDir` `/app/data`). `secret.yaml` is excluded by `.gitignore` and `.dockerignore`. |

---

## 2. End-to-End Request & Response Lifecycle

When you send a message in chat (`POST /api/v1/chat`), the request flows through `ParlantK8sAgent.process_query()` in `parlant_agent.py`:

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant Srv as server.py / app.py
    participant Agent as ParlantK8sAgent
    participant Ctx as context_store (SQLite)
    participant K8s as K8sGateway
    participant LLM as External LLM API

    UI->>Srv: POST /api/v1/chat {query, session_id, namespace, write_mode, model}
    Srv->>Agent: process_query(...)
    Agent->>Ctx: load_session(session_id)

    alt Pending action & user replies yes/confirm or no/cancel
        Agent->>K8s: execute_action(pending, write_mode)
        Agent->>Ctx: record_audit(pending, result)
    else Standard Query
        Agent->>Agent: _resolve_llm_config(model)
        alt API key present & requests installed
            Agent->>Ctx: get_effective_context(k8s_gateway, ns)
            Agent->>LLM: _run_llm_agent() (up to 6 tool turns)
            LLM-->>Agent: tool_calls -> _dispatch_tool() -> K8sGateway / ContextStore
            LLM-->>Agent: Final Markdown Answer + token usage
            opt LLM raises HTTP/network error
                Agent->>Agent: _format_llm_error(exc)
                Agent->>Agent: _run_local_diagnostic_engine(..., llm_error)
            end
        else No API key configured
            Agent->>Agent: _run_local_diagnostic_engine(query, ns, session)
            Agent->>K8s: Inspect pods, logs, events, deployments, ingresses
            Agent->>Ctx: get_effective_context / search_effective_context
        end
    end

    Agent->>Ctx: save_session(session_id, last 12 turns)
    Agent->>Ctx: record_trace(...) + async Langfuse ingestion
    Agent-->>Srv: {answer, guidelines_applied, tools_called, thinking_steps, pending_action, trace}
    Srv-->>UI: HTTP 200 JSON
```

1. **Session & Scope Resolution**: Loads prior conversation state from SQLite (`chat_sessions`), keeping up to the last 12 messages (`6` passed to LLM loops) alongside `last_pod`, `last_deployment`, `last_namespace`, and `pending_action`.
2. **Confirmation Short-Circuit**: If a write operation is waiting in `session["pending_action"]` and the user replies `yes`/`confirm`/`proceed` (or `no`/`cancel`), it executes (only if `write_mode=True`) or cancels immediately without calling an LLM.
3. **Engine Dispatch**: Resolves the active LLM configuration (`_resolve_llm_config`) and routes to either the **LLM Tool-Calling Engine** or the **Local Diagnostic Engine**.
4. **Telemetry & Response**: Measures end-to-end latency, computes token/cost metrics (`LangfuseTracker.track_generation`), saves the trace to SQLite `telemetry_traces`, optionally ships the trace asynchronously to Langfuse, and returns the Markdown answer, `tools_called`, `thinking_steps` (shown in the collapsible **Reasoning & Tools** drawer), and any `pending_action`.

---

## 3. How the Engine Works in Both Modes

### Mode A — When an LLM API Key Is Available

#### Provider & Key Resolution (`_resolve_llm_config`)
KubePilot dynamically supports multiple LLM providers without hardcoding models:
1. **Runtime UI Override (`POST /api/v1/llm/config`)**: Any provider, model, base URL, or API key set via **Configure LLM** in the top bar takes top priority.
2. **Explicit ConfigMap Provider (`LLM_PROVIDER`)**: If set (`openai`, `gemini`/`google`, `anthropic`, `deepseek`, `openrouter`, `ollama`, `custom`), pairs it with the corresponding Secret (`OPENAI_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, or `LLM_API_KEY`; `ollama` uses `"ollama"` as a placeholder key).
3. **Custom Self-Hosted Router (`LLM_BASE_URL` + `LLM_API_KEY`)**: Normalizes the URL to an OpenAI-compatible `/chat/completions` endpoint under provider `custom`.
4. **Auto-Detection (when `LLM_PROVIDER=""`)**: Matches by model hint (`gemini`, `claude`, `deepseek`), then checks environment keys in order (`OPENAI_API_KEY` → `GEMINI_API_KEY`/`GOOGLE_API_KEY` → `ANTHROPIC_API_KEY` → `DEEPSEEK_API_KEY` → `OPENROUTER_API_KEY` → generic `LLM_API_KEY` inferred from key prefix `sk-ant-`, `AIza`, `sk-or-`).

#### Prompting & Multi-Turn Tool Execution
`_build_system_prompt()` constructs the system prompt dynamically on every request with:
- **5 Parlant Guidelines**:
  1. `UNDERSTAND INTENT`: Interpret plain English and pasted logs; inspect live evidence first.
  2. `CORRELATE EVIDENCE`: Cross-check pods, logs, warning events, nodes, deployments, services, and ingresses.
  3. `RBAC-AWARE ACTIONS`: Check `SelfSubjectAccessReview` before proposing or running mutations.
  4. `SAFE CONFIRMATION`: Never execute mutating actions silently.
  5. `CITE EVIDENCE`: Quote exact namespaces, resource names, log lines, and timestamps.
- **Active Project Context**: Injects the current title, overview, Ingress routes, and service topology from `context_store.get_effective_context(k8s_gateway, namespace=ns)`.
- **Runtime Guardrail State**: Current namespace filter, UI `write_mode` (`ENABLED` vs `DISABLED`), and ServiceAccount RBAC mode.

Depending on provider format, `_run_llm_agent()` runs up to **6 iterative tool-calling turns** via:
- `_run_openai_loop()` — OpenAI Chat Completions format (`Authorization: Bearer`, `tools`, `tool_choice: "auto"`, used for OpenAI, Gemini OpenAI-compat endpoint, DeepSeek, OpenRouter, Ollama, and custom routers).
- `_run_anthropic_loop()` — Anthropic Messages API format (`x-api-key`, `anthropic-version: 2023-06-01`, `tool_use` / `tool_result` blocks).

**Tools Exposed to the LLM (`_tool_definitions` / `_dispatch_tool`):**

| Tool Name | Underlying Source | Purpose |
|---|---|---|
| `get_cluster_health_summary` | `K8sGateway.get_cluster_health_summary` | Pod totals, unhealthy pod list, warning event count, node status |
| `get_pods` | `K8sGateway.get_pods` | Pod phases, container readiness, states, restart counts, node placement |
| `get_pod_logs` | `K8sGateway.get_pod_logs` | Current or crashed (`previous=true`) container stdout/stderr |
| `get_pod_metrics` | `K8sGateway.get_metrics` | Live CPU/memory via `metrics.k8s.io/v1beta1` |
| `get_events` | `K8sGateway.get_events` | Recent Kubernetes Normal & Warning events |
| `get_all_deployments` | `K8sGateway.get_all_deployments` | Desired vs ready replicas, images, rollout strategies |
| `get_services` | `K8sGateway.get_services` | Service types, ClusterIPs, ports, selectors |
| `get_ingresses` | `K8sGateway.get_ingresses` | Ingress classes, hosts, and backend path mappings |
| `get_pvcs` | `K8sGateway.get_pvcs` | PersistentVolumeClaim phases, storage classes, capacity |
| `get_nodes` | `K8sGateway.get_nodes` | Node readiness, roles, allocatable CPU/memory, pressure conditions |
| `get_secrets_overview` | `K8sGateway.get_secrets_overview` | Secret names, types, and key names only (values sanitized) |
| `get_configs` | `K8sGateway.get_configs` | Deployment/StatefulSet/ConfigMap/Service specs & env bindings |
| `get_project_architecture` | `ProjectContextStore.get_effective_context` | Active project overview, Ingress routes, and service topology |
| `search_project_context` | `ProjectContextStore.search_effective_context` | Keyword search across active doc chunks or live cluster topology |
| `propose_k8s_action` | `K8sGateway.check_rbac_permission` | Blocked if `write_mode=False`; otherwise checks RBAC & emits confirmation modal payload |

---

### Mode B — When No API Key Is Available (or When the LLM Call Fails)

If no API key is configured—or if the configured LLM throws an error (`HTTP 401`, `403`, `429`, timeout, network failure)—KubePilot executes `_run_local_diagnostic_engine()`:

- **Error Transparency**: When an LLM call fails, `_format_llm_error()` parses the HTTP status and provider error message (e.g., Google/OpenAI JSON `error.message`) and prepends an explicit warning banner (`> ⚠️ LLM (...) Error: ... — answered using KubePilot's Cluster & Context Engine`) instead of pretending no key is set.
- **Typo-Tolerant Intent Normalization**: `_normalize_intent_words()` uses `difflib.get_close_matches(..., cutoff=0.70)` on words of length ≥ 4 against Kubernetes/context vocabulary so misspelled queries like `"givd me cotnext of this project"` still match `context` + `project`.
- **6-Stage Deterministic Pipeline**:
  1. **Stage 0 (Greetings / Help)**: Conversational greetings and `"what can you do"` return capability guidance without noisy cluster dumps.
  2. **Stage 1 (Write Action Parsing — `_parse_action_intent`)**: Extracts `restart_pod`, `rollout_restart_deployment`, `rollout_undo_deployment`, `scale_deployment`, and `update_deployment_image` from plain English, verifies `write_mode` + RBAC, and prepares the confirmation popup.
  3. **Stage 1.5 (Project Context & Architecture — `_handle_project_context_query`)**: Answers questions about project purpose, architecture, Ingress routing, and service dependencies from the active context source (`live` or selected `doc`).
  4. **Stage 2 (RBAC Introspection — `_handle_rbac_query`)**: Runs `SelfSubjectAccessReview` across read/write actions and prints an explicit capability matrix.
  5. **Stage 3 (Smart Troubleshooting — `_handle_smart_troubleshooting`)**: Triggered by failure keywords (`why`, `failing`, `crash`, `502`, `pending`, `not working`) or pasted stack traces/logs. Matches `ERROR_PATTERNS` (`CrashLoopBackOff`, `OOMKilled`, `ImagePullBackOff`, `CreateContainerConfigError`, `Pending`/`FailedScheduling`, `502/503/504`, `KeyError`/`DefaultCredentialsError`, `403 Forbidden`), correlates failing pods, fetches current + `previous=true` logs, extracts warning events, and overlays project topology links.
  6. **Stage 4–6 (Resource Inspection, Entity Matching & Context Search)**: Handles targeted queries for `metrics`, `nodes`, `secrets`, `deployments`, `services`/`ingresses`, `logs`, `events`, `configs`, or `pods`/`cluster overview`. If none trigger, checks whether any live Pod, Deployment, Service, Ingress, or Namespace name appears in the query, searches `search_effective_context()` for matching doc chunks/topology edges, and finally returns either the `llm_error` + active context snapshot or Local Diagnostic Mode guidance.

---

## 4. Project Context Knowledge Base (`context_store.py`)

`ProjectContextStore` manages context in SQLite (`KUBEPILOT_DB_PATH`, default `/app/data/kubepilot.db` in container) using two explicit modes tracked in `context_settings` (`context_mode`, `active_source`):

| Mode | Trigger | How Context Is Built |
|---|---|---|
| **Live Cluster Auto-Discovery (`live`, Default)** | Startup when `KUBEPILOT_CONTEXT_DOCS=""`, clicking **Discover Live Cluster**, choosing `Live Cluster Auto-Discovery` in the dropdown, or deleting/clearing saved docs | `build_live_cluster_context()` queries `K8sGateway` (`get_namespaces`, `get_ingresses`, `get_services`, `get_all_deployments`), filters out `kube-system`/`kube-public`/`kube-node-lease` on cluster-wide scans, maps Ingress hosts to `ingress_route` links, pairs Services with matching Deployments into `service_spec` links, and generates a live summary. |
| **Custom Markdown Doc (`doc`, Optional)** | Uploading a `.md`/`.txt` file, fetching a raw HTTPS URL, reading a server file path (`POST /api/v1/context/docs`), selecting a saved doc (`POST /api/v1/context/select`), or setting `KUBEPILOT_CONTEXT_DOCS` | `upsert_doc()` hashes content (`SHA-256`), splits headings into `project_chunks` with extracted keywords, parses Mermaid flows (`-->`) and Markdown inventory/ingress/queue tables into `service_topology`, and scopes all queries strictly to `active_source`. |

### SQLite Schema
- `project_docs`, `project_chunks`, `service_topology` (with `ON DELETE CASCADE` and `PRAGMA foreign_keys = ON`)
- `context_settings` (`context_mode`, `active_source`)
- `chat_sessions` (`session_id`, `state_json`, `updated_at`)
- `telemetry_traces` (`trace_id`, `session_id`, `provider`, `model`, latency, tokens, cost, tools, status)
- `action_audit_log` (every attempted or executed Kubernetes remediation action and result)

---

## 5. RBAC Security & Write-Mode Guardrails

No cluster write operation can run without passing **three independent gates**:

1. **UI Write Mode Toggle**: Defaults to **Read-Only (`write_mode=false`)**. Both `_run_llm_agent` (`propose_k8s_action`) and `_run_local_diagnostic_engine` refuse write actions until the user clicks **Enable Write Mode** and confirms the warning dialog. Even when enabled, every mutation returns a confirmation popup showing the exact target, parameters, and RBAC check before `POST /api/v1/k8s/execute` runs.
2. **Environment Master Switch (`KUBEPILOT_ALLOW_ACTIONS`)**: If set to `"false"`, `K8sGateway` blocks all non-read verbs regardless of UI state.
3. **Live Kubernetes RBAC (`SelfSubjectAccessReview`)**: Before proposing or executing an action, `K8sGateway.check_rbac_permission()` queries Kubernetes `authorization.k8s.io/v1` for the ServiceAccount bound to the KubePilot pod (`kubepilot-sa` from `access/`):
   - `restart_pod` → `delete pods`
   - `rollout_restart_deployment` → `patch deployments.apps`
   - `rollout_undo_deployment` → `patch deployments.apps` (reads `apps/v1` ReplicaSets by ownerReference and patches pod template spec to the prior revision)
   - `scale_deployment` → `patch deployments/scale.apps`
   - `update_deployment_image` → `patch deployments.apps`

Secrets protection: `K8sGateway.get_secrets_overview()` only inspects Secret `name`, `namespace`, `type`, `key_count`, and key names—secret data values are never decoded or returned. Similarly, LLM API keys are never logged, persisted to SQLite, or returned by `/api/v1/llm/config` (`has_api_key` boolean only).

---

## 6. Langfuse Telemetry & Cost Tracking

`LangfuseTracker` records every query regardless of whether an LLM or the local engine answered:
- **Token & Cost Calculation**: Uses actual provider `prompt_tokens`/`completion_tokens` when available, or word-based estimates in Local Mode. Cost rates default to `$0.0` unless configured via `LANGFUSE_MODEL_PRICING_JSON` (per-model JSON map) or `LANGFUSE_INPUT_COST_PER_1K` / `LANGFUSE_OUTPUT_COST_PER_1K`.
- **Dual Persistence**: Writes synchronously to SQLite `telemetry_traces` (for the **Langfuse Telemetry & Cost** dashboard tab) and, when `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set, spawns a background daemon thread posting `trace-create` and `generation-create` events to `{LANGFUSE_HOST}/api/public/ingestion`.

---

## 7. HTTP API Reference

Both `server.py` and `app.py` expose identical endpoints:

| Method & Path | Description |
|---|---|
| `GET /api/v1/health` | Service health, K8s connectivity, RBAC mode, LLM status, saved context count |
| `POST /api/v1/chat` | Main plain-English AI & diagnostic endpoint |
| `POST /api/v1/k8s/execute` | Executes a user-confirmed remediation action (`write_mode` + RBAC verified) |
| `GET /api/v1/k8s/rbac` | Live `SelfSubjectAccessReview` matrix for read/write capabilities |
| `GET /api/v1/k8s/namespaces`, `nodes`, `pods`, `ingresses`, `summary`, `events`, `metrics`, `audit` | Cluster inspection & audit log endpoints |
| `GET /api/v1/k8s/logs` | Pod logs (`pod_name`, `namespace`, `container`, `previous`) |
| `GET /api/v1/k8s/configs` | Inspects sanitized `deployment`, `configmap`, `service`, or `statefulset` config |
| `GET /api/v1/llm/config`, `POST /api/v1/llm/config`, `POST /api/v1/llm/test` | View active LLM status, set/clear runtime LLM provider, or run live connectivity test |
| `GET /api/v1/context`, `GET /api/v1/context/search` | Active context summary (`live` or selected `doc`) and filtered search |
| `POST /api/v1/context/docs`, `delete`, `sync`, `select`, `discover` | Upload/upsert docs, delete/clear docs, sync `KUBEPILOT_CONTEXT_DOCS`, switch active context, or refresh live discovery |
| `GET /api/v1/langfuse/stats` | Aggregated token, latency, cost, and recent trace telemetry |

---

## 8. Running Locally & Deploying to Kubernetes / EKS

### Local Development (Generic Mock Mode or Local `kubeconfig`)
```bash
pip install -r requirements.txt
python3 server.py
# or with FastAPI/Uvicorn:
uvicorn app:app --host 0.0.0.0 --port 8080
```
Open `http://localhost:8080`. If no Kubernetes cluster is reachable locally, `K8sGateway` runs in stateful generic mock mode so all chat diagnostics, write confirmations, context DB, and telemetry remain testable.

### Build & Push Container Image
```bash
docker build -t <your-registry>/kubepilot:<tag> .
docker push <your-registry>/kubepilot:<tag>
```
`.dockerignore` excludes `.git`, `.env`, `secret.yaml`, `README.md`, Kubernetes manifests, and local SQLite files from the image context.

### Deploy to Kubernetes / EKS
1. **Apply RBAC & Namespace (`access/`)** — choose either read-only or read+write ClusterRoleBinding for `kubepilot-sa`:
   ```bash
   kubectl apply -f access/namespace.yaml
   kubectl apply -f access/serviceaccount.yaml
   kubectl apply -f access/clusterrole-readonly.yaml
   kubectl apply -f access/clusterrolebinding-sa-readonly.yaml
   # Optional: enable cluster mutations by also applying write RBAC:
   # kubectl apply -f access/clusterrole-write.yaml
   # kubectl apply -f access/clusterrolebinding-sa-write.yaml
   ```
2. **Configure Environment & Secrets**:
   - Edit `configmap.yaml` (`DEFAULT_NAMESPACE`, `KUBEPILOT_ALLOW_ACTIONS`, optional `LLM_PROVIDER`/`LLM_MODEL`/`LLM_BASE_URL`, `LANGFUSE_BASE_URL`).
   - Create/apply `secret.yaml` in namespace `kubepilot` (`kubepilot-secrets`) with any LLM key (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, or `LLM_API_KEY`) and optional `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`.
3. **Deploy Workload & Service**:
   ```bash
   kubectl apply -f configmap.yaml
   kubectl apply -f deployment.yaml
   kubectl apply -f service.yaml
   ```
   Or port-forward locally:
   ```bash
   kubectl -n kubepilot port-forward svc/kubepilot-service 8080:80
   ```
