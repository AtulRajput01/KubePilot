import os
import re
import time
import json
import queue
import difflib
import logging
import random
import threading
from typing import Dict, List, Any, Optional, Tuple
from datetime import datetime, timezone

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

from k8s_gateway import k8s_gateway
from context_store import context_store
from skill_harness import skill_harness

logger = logging.getLogger("kubepilot.parlant_agent")


def _load_dotenv_if_present():
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception as exc:
        logger.warning(f"Failed to read .env file: {exc}")


_load_dotenv_if_present()


class LangfuseTracker:
    """
    Langfuse Telemetry & Cost Tracking Service.
    Tracks whatever active model and provider processed each request (no hardcoded models).
    Optional local cost estimation can be configured via LANGFUSE_MODEL_PRICING_JSON or
    LANGFUSE_INPUT_COST_PER_1K / LANGFUSE_OUTPUT_COST_PER_1K; Langfuse server calculates
    model pricing automatically when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set.
    """

    # Estimated USD pricing per 1K tokens when LANGFUSE_MODEL_PRICING_JSON / env rates are not set
    DEFAULT_MODEL_PRICING: Tuple[Tuple[str, Tuple[float, float]], ...] = (
        ("gemini-2.5-flash", (0.0003, 0.0025)),
        ("gemini-2.5-pro", (0.00125, 0.01)),
        ("gemini-2.0-flash", (0.0001, 0.0004)),
        ("gemini-1.5-flash", (0.000075, 0.0003)),
        ("gemini-1.5-pro", (0.00125, 0.005)),
        ("gpt-4o-mini", (0.00015, 0.0006)),
        ("gpt-4o", (0.0025, 0.01)),
        ("gpt-4.1-mini", (0.0004, 0.0016)),
        ("gpt-4.1", (0.002, 0.008)),
        ("o3-mini", (0.0011, 0.0044)),
        ("o1-mini", (0.0011, 0.0044)),
        ("claude-3-5-haiku", (0.0008, 0.004)),
        ("claude-haiku", (0.0008, 0.004)),
        ("claude-3-7-sonnet", (0.003, 0.015)),
        ("claude-3-5-sonnet", (0.003, 0.015)),
        ("claude-sonnet", (0.003, 0.015)),
        ("claude-3-opus", (0.015, 0.075)),
        ("claude-opus", (0.015, 0.075)),
        ("deepseek-reasoner", (0.00055, 0.00219)),
        ("deepseek-chat", (0.00027, 0.0011)),
    )

    def __init__(self):
        self.traces = []
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cost_usd = 0.0
        self.total_queries = 0
        self.public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
        self.secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
        raw_host = os.getenv("LANGFUSE_BASE_URL", "").strip() or os.getenv("LANGFUSE_HOST", "").strip()
        self.host = (raw_host or "https://cloud.langfuse.com").rstrip("/")
        try:
            context_store.backfill_trace_costs(self._get_cost_rates)
        except Exception as exc:
            logger.debug(f"Trace cost backfill skipped: {exc}")

    @classmethod
    def _get_cost_rates(cls, model: str, provider: str = "local") -> Tuple[float, float]:
        pricing_json = os.getenv("LANGFUSE_MODEL_PRICING_JSON", "").strip()
        if pricing_json:
            try:
                table = json.loads(pricing_json)
                if isinstance(table, dict):
                    entry = table.get(model) or table.get("default")
                    if isinstance(entry, dict):
                        return float(entry.get("input_per_1k", 0.0)), float(entry.get("output_per_1k", 0.0))
            except Exception as exc:
                logger.warning(f"Invalid LANGFUSE_MODEL_PRICING_JSON: {exc}")

        try:
            in_rate = float(os.getenv("LANGFUSE_INPUT_COST_PER_1K", "0") or 0.0)
            out_rate = float(os.getenv("LANGFUSE_OUTPUT_COST_PER_1K", "0") or 0.0)
            if in_rate > 0.0 or out_rate > 0.0:
                return in_rate, out_rate
        except ValueError:
            pass

        prov_l = (provider or "").strip().lower()
        model_l = (model or "").strip().lower()
        if prov_l in {"local", "ollama"} or model_l in {"local-diagnostic-engine", "unconfigured", ""}:
            return 0.0, 0.0

        normalized = model_l.split("/", 1)[-1]
        for prefix, rates in cls.DEFAULT_MODEL_PRICING:
            if normalized.startswith(prefix) or model_l.startswith(prefix):
                return rates
        return 0.0, 0.0

    def track_generation(
        self,
        session_id: str,
        user_query: str,
        agent_response: str,
        model: str,
        provider: str = "local",
        latency_ms: float = 450.0,
        tools_called: Optional[List[str]] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        p_tokens = prompt_tokens if prompt_tokens is not None else int(len(user_query.split()) * 1.33) + 350
        c_tokens = completion_tokens if completion_tokens is not None else int(len(agent_response.split()) * 1.33)

        in_rate, out_rate = self._get_cost_rates(model, provider=provider)
        input_cost = (p_tokens / 1000.0) * in_rate
        output_cost = (c_tokens / 1000.0) * out_rate
        cost_usd = round(input_cost + output_cost, 6)

        self.total_prompt_tokens += p_tokens
        self.total_completion_tokens += c_tokens
        self.total_cost_usd += cost_usd
        self.total_queries += 1

        trace_entry = {
            "trace_id": f"trc-{int(time.time() * 1000)}-{random.randint(100, 999)}",
            "session_id": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "provider": provider,
            "model": model,
            "user_query": user_query[:120],
            "latency_ms": round(latency_ms, 2),
            "prompt_tokens": p_tokens,
            "completion_tokens": c_tokens,
            "total_tokens": p_tokens + c_tokens,
            "cost_usd": cost_usd,
            "tools_called": tools_called or [],
            "status": "SUCCESS"
        }

        self.traces.insert(0, trace_entry)
        if len(self.traces) > 100:
            self.traces.pop()

        logger.info(
            f"[Langfuse Tracing] Trace ID={trace_entry['trace_id']} "
            f"Provider={provider} Model={model} Tokens={p_tokens + c_tokens} Cost=${cost_usd}"
        )
        try:
            context_store.record_trace(trace_entry)
        except Exception as exc:
            logger.debug(f"SQLite trace persistence failed: {exc}")
        if self.public_key and self.secret_key and HAS_REQUESTS:
            threading.Thread(
                target=self._ship_trace_async,
                args=(trace_entry, user_query, agent_response),
                daemon=True,
            ).start()
        return trace_entry

    def _ship_trace_async(self, trace_entry: Dict[str, Any], user_query: str, agent_response: str):
        try:
            now_iso = trace_entry["timestamp"]
            tid = trace_entry["trace_id"]
            batch = [
                {
                    "id": f"evt-trace-{tid}",
                    "type": "trace-create",
                    "timestamp": now_iso,
                    "body": {
                        "id": tid,
                        "name": "kubepilot-chat",
                        "sessionId": trace_entry["session_id"],
                        "input": user_query,
                        "output": agent_response[:4000],
                        "metadata": {
                            "provider": trace_entry.get("provider"),
                            "model": trace_entry.get("model"),
                            "tools_called": trace_entry["tools_called"],
                        },
                    },
                },
                {
                    "id": f"evt-gen-{tid}",
                    "type": "generation-create",
                    "timestamp": now_iso,
                    "body": {
                        "id": f"gen-{tid}",
                        "traceId": tid,
                        "name": "kubepilot-agent",
                        "model": trace_entry["model"],
                        "input": user_query,
                        "output": agent_response[:4000],
                        "metadata": {"provider": trace_entry.get("provider")},
                        "usage": {
                            "input": trace_entry["prompt_tokens"],
                            "output": trace_entry["completion_tokens"],
                            "total": trace_entry["total_tokens"],
                            "unit": "TOKENS",
                        },
                    },
                },
            ]
            requests.post(
                f"{self.host}/api/public/ingestion",
                auth=(self.public_key, self.secret_key),
                json={"batch": batch},
                timeout=5,
            )
        except Exception as exc:
            logger.debug(f"Langfuse ingestion skipped: {exc}")

    def get_summary(self) -> Dict[str, Any]:
        persisted = context_store.get_trace_summary(limit=15)
        return {
            "langfuse_status": "CONNECTED" if (self.public_key and self.secret_key) else "LOCAL TELEMETRY",
            "langfuse_host": self.host,
            "metrics": {
                "total_queries": persisted["total_queries"],
                "total_prompt_tokens": persisted["total_prompt_tokens"],
                "total_completion_tokens": persisted["total_completion_tokens"],
                "total_tokens": persisted["total_tokens"],
                "total_cost_usd": persisted["total_cost_usd"],
                "avg_latency_ms": persisted["avg_latency_ms"],
            },
            "recent_traces": persisted["recent_traces"],
        }


langfuse_tracker = LangfuseTracker()


class ParlantK8sAgent:
    """
    KubePilot Parlant Framework Agent.
    Supports:
    1. Live LLM tool-calling loop (OpenAI / OpenAI-compatible / Anthropic) when an API key is configured.
    2. Smart local plain-English diagnostic & log-correlation engine when running offline/without keys.
    3. RBAC-verified Kubernetes remediation actions with user confirmation.
    """

    GUIDELINES = [
        "1. UNDERSTAND INTENT: Interpret plain-English descriptions, symptoms, and pasted error logs; inspect live cluster evidence before answering.",
        "2. CORRELATE EVIDENCE: Cross-check pods, container logs, warning events, nodes, deployments, services, and ingresses when troubleshooting.",
        "3. RBAC-AWARE ACTIONS: Check runtime RBAC permissions (SelfSubjectAccessReview) before proposing or executing any cluster mutation.",
        "4. SAFE CONFIRMATION: Never execute destructive or mutating actions silently; propose the exact action for user approval unless explicitly confirmed.",
        "5. CITE EVIDENCE: Always state exact namespaces, pod/deployment names, error lines, and timestamps observed from the gateway."
    ]

    ERROR_PATTERNS = [
        ("CrashLoopBackOff", "Container repeatedly starts and exits with a non-zero status.", "Inspect container logs right before exit, check missing env/Secret keys, and verify liveness/startup probes."),
        ("OOMKilled|Exit Code 137|OutOfMemory", "Container exceeded its memory limit (`137` / SIGKILL) and was terminated by the kernel.", "Increase `resources.limits.memory` on the Deployment or investigate memory leaks."),
        ("ImagePullBackOff|ErrImagePull", "Kubelet cannot pull the container image from the registry.", "Verify image name/tag, registry reachability, and `imagePullSecrets`."),
        ("CreateContainerConfigError", "Pod failed before starting because a referenced ConfigMap or Secret key is missing.", "Ensure the referenced ConfigMap/Secret exists in the same namespace with all expected keys."),
        ("Pending|FailedScheduling|Insufficient cpu|Insufficient memory", "Scheduler cannot place the pod on any node.", "Check node capacity (`get_nodes`), taints/tolerations, and PVC bindings."),
        ("502|503|504|Connection refused|ECONNREFUSED|upstream", "Gateway/Ingress cannot reach healthy backend service endpoints.", "Verify backend pod readiness, Service selector labels, and container targetPort alignment."),
        ("KeyError|DefaultCredentialsError|Missing.*secret|authentication failed", "Application failed to load required runtime credentials or configuration keys.", "Check mounted Secret keys (`get_secrets_overview`) and ConfigMap bindings without exposing secret values."),
        ("403|Forbidden|cannot .* in the namespace", "Kubernetes RBAC denied the requested API operation.", "Grant the required Role/ClusterRole permissions on the ServiceAccount attached to KubePilot."),
    ]

    PROVIDER_DEFAULTS = {
        "openai": ("openai_compatible", "https://api.openai.com/v1/chat/completions", "gpt-4o"),
        "gemini": ("openai_compatible", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-2.5-flash"),
        "google": ("openai_compatible", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-2.5-flash"),
        "anthropic": ("anthropic", "https://api.anthropic.com/v1/messages", "claude-3-5-sonnet-latest"),
        "deepseek": ("openai_compatible", "https://api.deepseek.com/v1/chat/completions", "deepseek-chat"),
        "openrouter": ("openai_compatible", "https://openrouter.ai/api/v1/chat/completions", "openai/gpt-4o"),
        "ollama": ("openai_compatible", "http://localhost:11434/v1/chat/completions", "llama3.1"),
        "custom": ("openai_compatible", "https://api.openai.com/v1/chat/completions", "gpt-4o"),
    }

    @staticmethod
    def _env(name: str) -> Optional[str]:
        val = os.getenv(name)
        if val is None:
            return None
        stripped = val.strip()
        return stripped if stripped else None

    @staticmethod
    def _normalize_openai_url(url: str) -> str:
        clean = url.strip().rstrip("/")
        if clean.endswith("/chat/completions") or clean.endswith("/messages"):
            return clean
        if clean.endswith("/v1") or clean.endswith("/openai"):
            return f"{clean}/chat/completions"
        return f"{clean}/v1/chat/completions"

    def __init__(self):
        self.model_name: Optional[str] = None
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.runtime_llm: Dict[str, Optional[str]] = {
            "provider": None,
            "api_key": None,
            "base_url": None,
            "model": None,
        }

    def configure_llm(
        self,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        clear: bool = False,
    ) -> Dict[str, Any]:
        if clear:
            self.runtime_llm = {"provider": None, "api_key": None, "base_url": None, "model": None}
            return self.get_llm_status()

        if provider is not None:
            self.runtime_llm["provider"] = provider.strip().lower() or None
        if api_key is not None and api_key.strip():
            self.runtime_llm["api_key"] = api_key.strip()
        if base_url is not None:
            self.runtime_llm["base_url"] = base_url.strip() or None
        if model is not None:
            self.runtime_llm["model"] = model.strip() or None
        return self.get_llm_status()

    def _get_session(self, session_id: str) -> Dict[str, Any]:
        if session_id not in self.sessions:
            loaded = context_store.load_session(session_id)
            self.sessions[session_id] = loaded or {
                "title": "",
                "history": [],
                "ui_messages": [],
                "last_pod": None,
                "last_deployment": None,
                "last_namespace": None,
                "context_summary": "",
                "recent_actions": [],
                "pending_action": None,
            }
        sess = self.sessions[session_id]
        sess.setdefault("title", "")
        sess.setdefault("history", [])
        sess.setdefault("ui_messages", [])
        sess.setdefault("last_pod", None)
        sess.setdefault("last_deployment", None)
        sess.setdefault("last_namespace", None)
        sess.setdefault("context_summary", "")
        sess.setdefault("recent_actions", [])
        sess.setdefault("pending_action", None)
        return sess

    def get_session_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        loaded = context_store.load_session(session_id)
        if loaded is not None:
            self.sessions[session_id] = loaded
            return self._get_session(session_id)
        return None

    def delete_session(self, session_id: str) -> bool:
        self.sessions.pop(session_id, None)
        return context_store.delete_session(session_id)

    @staticmethod
    def _build_session_context_summary(session: Dict[str, Any]) -> str:
        parts: List[str] = []
        if session.get("last_namespace"):
            parts.append(f"Namespace: {session['last_namespace']}")
        if session.get("last_deployment"):
            parts.append(f"Deployment: {session['last_deployment']}")
        if session.get("last_pod"):
            parts.append(f"Pod: {session['last_pod']}")
        user_prompts = [
            m.get("content", "").strip().replace("\n", " ")[:60]
            for m in (session.get("history") or [])
            if m.get("role") == "user"
        ]
        if user_prompts:
            parts.append("Recent queries: " + " -> ".join(user_prompts[-3:]))
        actions = session.get("recent_actions") or []
        if actions:
            parts.append("Executed actions: " + ", ".join(actions[-3:]))
        return " | ".join(parts)

    def _record_session_turn(
        self,
        session_id: str,
        session: Dict[str, Any],
        user_text: str,
        assistant_text: str,
        ns: Optional[str] = None,
        tools_called: Optional[List[str]] = None,
        thinking_steps: Optional[List[str]] = None,
        trace: Optional[Dict[str, Any]] = None,
        pending_action: Optional[Dict[str, Any]] = None,
        action_executed: Optional[Dict[str, Any]] = None,
    ):
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        clean_user = (user_text or "").strip()
        if not session.get("title") and clean_user and not clean_user.startswith("[Confirmed Action]"):
            session["title"] = clean_user[:46] + ("..." if len(clean_user) > 46 else "")
        if ns and not k8s_gateway._is_all_namespaces(ns):
            session["last_namespace"] = ns
        if action_executed and action_executed.get("action"):
            act = action_executed["action"]
            act_label = f"{act.get('action_type')}({act.get('namespace')}/{act.get('target')})"
            session["recent_actions"] = (session.get("recent_actions") or [])[-4:] + [act_label]

        # Capture pod/deployment references mentioned in query when not already tracked
        q_low = clean_user.lower()
        for pod in k8s_gateway.get_pods(ns or "all"):
            if pod["name"].lower() in q_low:
                session["last_pod"] = pod["name"]
                session["last_namespace"] = pod["namespace"]
                break
        for dep in k8s_gateway.get_all_deployments(ns or "all"):
            if dep["name"].lower() in q_low:
                session["last_deployment"] = dep["name"]
                session["last_namespace"] = dep["namespace"]
                break

        session["history"].append({"role": "user", "content": user_text})
        session["history"].append({"role": "assistant", "content": assistant_text})
        session["history"] = session["history"][-20:]

        session["ui_messages"].append({
            "role": "user",
            "content": user_text,
            "timestamp": now_iso,
            "namespace": ns or "all",
        })
        session["ui_messages"].append({
            "role": "assistant",
            "content": assistant_text,
            "timestamp": now_iso,
            "tools_called": tools_called or [],
            "thinking_steps": thinking_steps or [],
            "trace": trace,
            "pending_action": pending_action,
            "action_executed": action_executed,
        })
        session["ui_messages"] = session["ui_messages"][-40:]
        session["context_summary"] = self._build_session_context_summary(session)

        try:
            context_store.save_session(session_id, session)
        except Exception as exc:
            logger.debug(f"Session persistence skipped: {exc}")

    def test_llm_connection(self) -> Dict[str, Any]:
        fmt, api_key, base_url, api_model, provider_name = self._resolve_llm_config()
        if not api_key or not HAS_REQUESTS:
            return {
                "ok": False,
                "provider": provider_name,
                "model": api_model,
                "error": "No API key configured for the selected LLM provider.",
            }
        start = time.time()
        try:
            if fmt == "anthropic":
                resp = requests.post(
                    base_url,
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json={"model": api_model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply with OK"}]},
                    timeout=20,
                )
            else:
                resp = requests.post(
                    base_url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": api_model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply with OK"}]},
                    timeout=20,
                )
            resp.raise_for_status()
            return {
                "ok": True,
                "provider": provider_name,
                "model": api_model,
                "latency_ms": round((time.time() - start) * 1000.0, 2),
            }
        except Exception as exc:
            detail = str(exc)
            if hasattr(exc, "response") and exc.response is not None:
                detail = f"HTTP {exc.response.status_code}: {exc.response.text[:300]}"
            return {
                "ok": False,
                "provider": provider_name,
                "model": api_model,
                "error": detail,
            }

    def get_llm_status(self) -> Dict[str, Any]:
        provider, api_key, base_url, api_model, provider_name = self._resolve_llm_config()
        connected = bool(api_key and HAS_REQUESTS)
        return {
            "llm_connected": connected,
            "provider": provider_name if connected else "local",
            "api_format": provider if connected else "local",
            "model": api_model if connected else "local-diagnostic-engine",
            "base_url": base_url if connected else None,
            "has_api_key": bool(api_key),
        }

    @staticmethod
    def _clean_model_override(model_override: Optional[str]) -> Optional[str]:
        if not model_override:
            return None
        val = model_override.strip()
        if not val or val.lower() == "auto" or val.lower().startswith("kubepilot-agent ("):
            return None
        return val

    def _resolve_llm_config(self, model_override: Optional[str] = None) -> Tuple[str, Optional[str], str, str, str]:
        override = self._clean_model_override(model_override if model_override is not None else self.model_name)

        # 1. Runtime UI-configured LLM takes precedence
        rt_provider = self.runtime_llm.get("provider")
        if rt_provider:
            fmt, def_url, def_model = self.PROVIDER_DEFAULTS.get(rt_provider, self.PROVIDER_DEFAULTS["custom"])
            key = self.runtime_llm.get("api_key") or self._env("LLM_API_KEY")
            if rt_provider == "ollama" and not key:
                key = "ollama"
            raw_url = self.runtime_llm.get("base_url") or def_url
            final_url = self._normalize_openai_url(raw_url) if fmt == "openai_compatible" else raw_url
            return (
                fmt,
                key,
                final_url,
                override or self.runtime_llm.get("model") or def_model,
                rt_provider,
            )

        # 2. Explicit environment configuration (ConfigMap + Secret)
        env_provider = (self._env("LLM_PROVIDER") or "").lower()
        generic_key = self._env("LLM_API_KEY")
        custom_base = self._env("LLM_BASE_URL")
        custom_model = override or self._env("LLM_MODEL")
        gemini_key = self._env("GEMINI_API_KEY") or self._env("GOOGLE_API_KEY")
        anthropic_key = self._env("ANTHROPIC_API_KEY")
        deepseek_key = self._env("DEEPSEEK_API_KEY")
        openrouter_key = self._env("OPENROUTER_API_KEY")
        openai_key = self._env("OPENAI_API_KEY")

        if env_provider:
            fmt, def_url, def_model = self.PROVIDER_DEFAULTS.get(env_provider, self.PROVIDER_DEFAULTS["custom"])
            provider_key_map = {
                "gemini": gemini_key,
                "google": gemini_key,
                "anthropic": anthropic_key,
                "deepseek": deepseek_key,
                "openrouter": openrouter_key,
                "openai": openai_key,
            }
            key = provider_key_map.get(env_provider) or generic_key
            if env_provider == "ollama" and not key:
                key = "ollama"
            if key:
                raw_url = custom_base or def_url
                final_url = self._normalize_openai_url(raw_url) if fmt == "openai_compatible" else raw_url
                return (fmt, key, final_url, custom_model or def_model, env_provider)

        # 3. Custom self-hosted router endpoint (LLM_BASE_URL + LLM_API_KEY)
        if custom_base and generic_key:
            return (
                "openai_compatible",
                generic_key,
                self._normalize_openai_url(custom_base),
                custom_model or "custom-model",
                "custom",
            )

        # 4. Auto-detect based on whichever provider key is present (or explicit model hint)
        hint = (custom_model or "").lower()
        if "gemini" in hint and (gemini_key or generic_key):
            return ("openai_compatible", gemini_key or generic_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["gemini"][1]), custom_model or "gemini-2.5-flash", "gemini")
        if "claude" in hint and (anthropic_key or generic_key):
            return ("anthropic", anthropic_key or generic_key, custom_base or self.PROVIDER_DEFAULTS["anthropic"][1], custom_model or "claude-3-5-sonnet-latest", "anthropic")
        if "deepseek" in hint and (deepseek_key or generic_key):
            return ("openai_compatible", deepseek_key or generic_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["deepseek"][1]), custom_model or "deepseek-chat", "deepseek")

        if openai_key:
            return ("openai_compatible", openai_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["openai"][1]), custom_model or "gpt-4o", "openai")
        if gemini_key:
            return ("openai_compatible", gemini_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["gemini"][1]), custom_model or "gemini-2.5-flash", "gemini")
        if anthropic_key:
            return ("anthropic", anthropic_key, custom_base or self.PROVIDER_DEFAULTS["anthropic"][1], custom_model or "claude-3-5-sonnet-latest", "anthropic")
        if deepseek_key:
            return ("openai_compatible", deepseek_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["deepseek"][1]), custom_model or "deepseek-chat", "deepseek")
        if openrouter_key:
            return ("openai_compatible", openrouter_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["openrouter"][1]), custom_model or "openai/gpt-4o", "openrouter")
        if generic_key:
            if generic_key.startswith("sk-ant-"):
                return ("anthropic", generic_key, custom_base or self.PROVIDER_DEFAULTS["anthropic"][1], custom_model or "claude-3-5-sonnet-latest", "anthropic")
            if generic_key.startswith("AIza"):
                return ("openai_compatible", generic_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["gemini"][1]), custom_model or "gemini-2.5-flash", "gemini")
            if generic_key.startswith("sk-or-"):
                return ("openai_compatible", generic_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["openrouter"][1]), custom_model or "openai/gpt-4o", "openrouter")
            return ("openai_compatible", generic_key, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["openai"][1]), custom_model or "gpt-4o", "openai")

        return ("openai_compatible", None, self._normalize_openai_url(custom_base or self.PROVIDER_DEFAULTS["openai"][1]), custom_model or "unconfigured", "local")

    @staticmethod
    def _format_llm_error(exc: Exception) -> str:
        resp = getattr(exc, "response", None)
        if resp is not None:
            status_code = getattr(resp, "status_code", "HTTP Error")
            msg = ""
            try:
                body = resp.json()
                if isinstance(body, list) and body:
                    body = body[0]
                if isinstance(body, dict):
                    err = body.get("error")
                    if isinstance(err, dict) and err.get("message"):
                        msg = str(err["message"])
                    elif isinstance(err, str):
                        msg = err
            except Exception:
                pass
            if not msg:
                msg = (getattr(resp, "text", "") or str(exc))[:240]
            return f"HTTP {status_code}: {msg}"
        return str(exc)[:240]

    @staticmethod
    def _normalize_intent_words(raw_words: set) -> set:
        vocab = (
            "context", "project", "architecture", "topology", "dependencies", "blueprint", "readme",
            "overview", "summary", "cluster", "ingress", "ingresses", "service", "services",
            "deployment", "deployments", "workload", "workloads", "pod", "pods", "logs",
            "events", "metrics", "nodes", "secrets", "config", "configs", "rbac",
            "permission", "permissions", "troubleshoot", "diagnose", "health", "status",
        )
        normalized = set(raw_words)
        for w in raw_words:
            if len(w) >= 4 and w not in vocab:
                match = difflib.get_close_matches(w, vocab, n=1, cutoff=0.70)
                if match:
                    normalized.add(match[0])
        return normalized

    @staticmethod
    def _scope_label(namespace: Optional[str]) -> str:
        ns = namespace or k8s_gateway.default_namespace
        if k8s_gateway._is_all_namespaces(ns):
            return "all namespaces"
        return f"namespace `{ns}`"

    @staticmethod
    def _emit_event(event_callback: Optional[Any], event_type: str, payload: Dict[str, Any]):
        if event_callback is not None:
            try:
                event_callback(event_type, payload)
            except Exception:
                pass

    def stream_query(
        self,
        query: str,
        session_id: str = "default-session",
        namespace: Optional[str] = None,
        write_mode: bool = False,
        model: Optional[str] = None,
    ):
        """Yield SSE-formatted chunks (status, step, delta, done/error) using a background worker."""
        q: queue.Queue = queue.Queue()
        sentinel = object()

        def _on_event(ev_type: str, payload: Dict[str, Any]):
            q.put((ev_type, payload))

        def _worker():
            try:
                res = self.process_query(
                    query=query,
                    session_id=session_id,
                    namespace=namespace,
                    write_mode=write_mode,
                    model=model,
                    event_callback=_on_event,
                )
                # Stream answer deltas cleanly if not already streamed token-by-token
                ans = res.get("answer") or ""
                step = 28
                for idx in range(0, len(ans), step):
                    q.put(("delta", {"text": ans[idx:idx + step]}))
                q.put(("done", res))
            except Exception as exc:
                q.put(("error", {"detail": str(exc)}))
            finally:
                q.put(sentinel)

        threading.Thread(target=_worker, daemon=True).start()
        while True:
            item = q.get()
            if item is sentinel:
                break
            ev_type, payload = item
            yield f"event: {ev_type}\ndata: {json.dumps(payload, default=str)}\n\n".encode("utf-8")

    def process_query(
        self,
        query: str,
        session_id: str = "default-session",
        namespace: Optional[str] = None,
        write_mode: bool = False,
        model: Optional[str] = None,
        event_callback: Optional[Any] = None,
    ) -> Dict[str, Any]:
        start_time = time.time()
        ns = namespace or k8s_gateway.default_namespace
        session = self._get_session(session_id)
        tools_called: List[str] = []
        thinking_steps: List[str] = []
        pending_action: Optional[Dict[str, Any]] = None
        action_executed: Optional[Dict[str, Any]] = None
        p_tokens: Optional[int] = None
        c_tokens: Optional[int] = None
        tracked_model = "local-diagnostic-engine"
        tracked_provider = "local"

        selected_skills = skill_harness.select_skills(query, write_mode=write_mode)
        skills_used = [s["name"] for s in selected_skills]
        self._emit_event(event_callback, "status", {"message": f"Loaded session & inspecting {self._scope_label(ns)}..."})
        if skills_used:
            self._emit_event(event_callback, "step", {"step": f"Harnessed skills: {', '.join(skills_used)}"})

        # 1. Handle confirmation of a previously proposed action in plain English
        q_stripped = query.strip().lower()
        if session.get("pending_action") and q_stripped in {
            "yes", "y", "confirm", "approved", "approve", "proceed", "go ahead", "do it", "execute", "yes do it"
        }:
            pending = session.pop("pending_action")
            if not write_mode:
                thinking_steps.append("Checked Write Mode state: disabled (Read-Only).")
                response_text = (
                    "### 🔒 Read-Only Mode Active (Write Mode Disabled)\n\n"
                    f"Cannot execute `{pending['action_type']}` on `{pending['namespace']}/{pending['target']}` "
                    "because **Write Mode** is currently disabled.\n\n"
                    "Click **Enable Write Mode** in the top-right corner and confirm permission first."
                )
            else:
                thinking_steps.append(f"Confirmed pending action `{pending['action_type']}` on `{pending['namespace']}/{pending['target']}`.")
                tools_called.append(f"execute:{pending['action_type']}")
                exec_res = k8s_gateway.execute_action(pending, write_mode=write_mode)
                context_store.record_audit(pending, exec_res)
                action_executed = exec_res
                response_text = self._format_execution_result(pending, exec_res)
        elif session.get("pending_action") and q_stripped in {"no", "n", "cancel", "abort", "stop", "deny"}:
            cancelled = session.pop("pending_action")
            thinking_steps.append("Cancelled pending write operation per user response.")
            response_text = f"### 🛑 Action Cancelled\n\nCancelled pending action `{cancelled['action_type']}` on `{cancelled['namespace']}/{cancelled['target']}`."
        else:
            # 2. Use live LLM tool-calling if configured, otherwise Smart Local Diagnostic Engine
            provider, api_key, base_url, api_model, provider_name = self._resolve_llm_config(model_override=model)
            if api_key and HAS_REQUESTS:
                try:
                    self._emit_event(
                        event_callback,
                        "step",
                        {"step": f"Connecting to {provider_name} ({api_model}) with Parlant tools..."},
                    )
                    llm_result = self._run_llm_agent(
                        query=query,
                        ns=ns,
                        session=session,
                        provider=provider,
                        api_key=api_key,
                        base_url=base_url,
                        api_model=api_model,
                        write_mode=write_mode,
                        event_callback=event_callback,
                        selected_skills=selected_skills,
                    )
                    response_text = llm_result["answer"]
                    tools_called = llm_result["tools_called"]
                    thinking_steps = llm_result.get("thinking_steps", [])
                    pending_action = llm_result.get("pending_action")
                    p_tokens = llm_result.get("prompt_tokens")
                    c_tokens = llm_result.get("completion_tokens")
                    tracked_model = api_model
                    tracked_provider = provider_name
                    if pending_action:
                        session["pending_action"] = pending_action
                except Exception as exc:
                    err_detail = self._format_llm_error(exc)
                    logger.warning(f"LLM invocation failed ({err_detail}); falling back to local diagnostic engine.")
                    self._emit_event(
                        event_callback,
                        "step",
                        {"step": f"LLM failed ({err_detail}); switching to Local Cluster & Context Engine..."},
                    )
                    local_res = self._run_local_diagnostic_engine(
                        query, ns, session, write_mode=write_mode, llm_error=f"{provider_name} / {api_model} failed ({err_detail})"
                    )
                    response_text = local_res["answer"]
                    if not response_text.lstrip().startswith("> ⚠️ **LLM"):
                        response_text = (
                            f"> ⚠️ **LLM (`{provider_name}` / `{api_model}`) Error**: {err_detail} — "
                            f"answered using KubePilot's Cluster & Context Engine.\n\n{response_text}"
                        )
                    tools_called = local_res["tools_called"]
                    thinking_steps = [f"LLM call failed ({err_detail}); fell back to local cluster & context engine."] + local_res.get("thinking_steps", [])
                    for step_msg in local_res.get("thinking_steps", []):
                        self._emit_event(event_callback, "step", {"step": step_msg})
                    pending_action = local_res.get("pending_action")
            else:
                self._emit_event(event_callback, "step", {"step": "Running Local Cluster & Context Engine..."})
                local_res = self._run_local_diagnostic_engine(query, ns, session, write_mode=write_mode)
                response_text = local_res["answer"]
                tools_called = local_res["tools_called"]
                thinking_steps = local_res.get("thinking_steps", [])
                for step_msg in thinking_steps:
                    self._emit_event(event_callback, "step", {"step": step_msg})
                pending_action = local_res.get("pending_action")

        if skills_used:
            skill_step = f"Harnessed skills: {', '.join(skills_used)}."
            if skill_step not in thinking_steps:
                thinking_steps = [skill_step] + thinking_steps

        response_text, cred_hits = skill_harness.redact_sensitive_text(response_text)
        if cred_hits:
            thinking_steps.append(f"Secret safeguard: redacted {len(cred_hits)} sensitive credential pattern(s).")
            response_text += (
                "\n\n> 🔒 **Security Notice:** Sensitive credential-like text in the output was redacted. "
                "If that credential came from logs or config, rotate it immediately."
            )

        latency_ms = (time.time() - start_time) * 1000.0
        if p_tokens is None:
            latency_ms += random.uniform(80, 180)

        trace = langfuse_tracker.track_generation(
            session_id=session_id,
            user_query=query,
            agent_response=response_text,
            model=tracked_model,
            provider=tracked_provider,
            latency_ms=latency_ms,
            tools_called=tools_called,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
        )

        self._record_session_turn(
            session_id=session_id,
            session=session,
            user_text=query,
            assistant_text=response_text,
            ns=ns,
            tools_called=tools_called,
            thinking_steps=thinking_steps,
            trace=trace,
            pending_action=pending_action,
            action_executed=action_executed,
        )

        return {
            "session_id": session_id,
            "session_context": session.get("context_summary", ""),
            "answer": response_text,
            "guidelines_applied": self.GUIDELINES,
            "skills_applied": skills_used,
            "tools_called": tools_called,
            "thinking_steps": thinking_steps,
            "pending_action": pending_action,
            "action_executed": action_executed,
            "llm_status": self.get_llm_status(),
            "trace": trace
        }

    def execute_confirmed_action(
        self,
        action: Dict[str, Any],
        session_id: str = "default-session",
        write_mode: bool = False
    ) -> Dict[str, Any]:
        session = self._get_session(session_id)
        session["pending_action"] = None
        result = k8s_gateway.execute_action(action, write_mode=write_mode)
        context_store.record_audit(action, result)
        answer = self._format_execution_result(action, result)
        status = self.get_llm_status()
        action_prompt = f"[Confirmed Action] {action.get('summary', action.get('action_type'))}"
        trace = langfuse_tracker.track_generation(
            session_id=session_id,
            user_query=action_prompt,
            agent_response=answer,
            model=status["model"],
            provider=status["provider"],
            latency_ms=120.0,
            tools_called=[f"execute:{action.get('action_type')}"],
        )
        self._record_session_turn(
            session_id=session_id,
            session=session,
            user_text=action_prompt,
            assistant_text=answer,
            ns=action.get("namespace"),
            tools_called=[f"execute:{action.get('action_type')}"],
            thinking_steps=[f"Executed confirmed action `{action.get('action_type')}` on `{action.get('namespace')}/{action.get('target')}`."],
            trace=trace,
            action_executed={"action": action, **result},
        )
        return {
            "session_id": session_id,
            "session_context": session.get("context_summary", ""),
            "answer": answer,
            "action_executed": result,
            "tools_called": [f"execute:{action.get('action_type')}"],
            "trace": trace,
        }

    # ------------------------------------------------------------------
    # Tool Registry & Dispatcher (Shared by LLM and Local Engine)
    # ------------------------------------------------------------------
    def _tool_definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "get_cluster_health_summary",
                "description": "Get overall pod counts, health status (HEALTHY/DEGRADED/CRITICAL), crashlooping pods, and recent warnings.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string", "description": "Target namespace or 'all'."}},
                },
            },
            {
                "name": "get_pods",
                "description": "List pods with phase, restarts, container states, images, and node placement.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_project_architecture",
                "description": "Get the loaded target project overview, Ingress routes, and service-to-service connection topology from the SQLite project knowledge base (README.md & docs).",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "search_project_context",
                "description": "Search the loaded project README/architecture database for what this project does, which service connects to what, Ingress/ALB routing, DBs, queues, or secrets.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Search topic or service name."}},
                    "required": ["query"],
                },
            },
            {
                "name": "get_pod_metrics",
                "description": "Fetch live CPU and memory usage for pods from Kubernetes metrics.k8s.io.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_pvcs",
                "description": "List PersistentVolumeClaims and their binding phase/capacity.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_pod_logs",
                "description": "Read stdout/stderr logs for a specific pod (also supports previous=true for crashed containers).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pod_name": {"type": "string"},
                        "namespace": {"type": "string"},
                        "tail_lines": {"type": "integer"},
                        "previous": {"type": "boolean"},
                    },
                    "required": ["pod_name"],
                },
            },
            {
                "name": "get_events",
                "description": "Fetch recent Kubernetes Normal and Warning events.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}, "limit": {"type": "integer"}},
                },
            },
            {
                "name": "get_all_deployments",
                "description": "List deployments with desired vs ready replicas, images, and rollout strategy.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_services",
                "description": "List Kubernetes Services with type, ClusterIP, and ports.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_ingresses",
                "description": "List Kubernetes Ingress routes and hosts.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_gateway_routes",
                "description": "Inspect Kubernetes Gateway API (Gateway, HTTPRoute) and Istio (Gateway, VirtualService) traffic routes.",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_secrets_overview",
                "description": "List Secret names, types, and key names (values are never exposed).",
                "parameters": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                },
            },
            {
                "name": "get_configs",
                "description": "Inspect spec/data for a deployment, configmap, service, or statefulset.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "resource_type": {"type": "string", "enum": ["deployment", "configmap", "service", "statefulset"]},
                        "resource_name": {"type": "string"},
                        "namespace": {"type": "string"},
                    },
                    "required": ["resource_type", "resource_name"],
                },
            },
            {
                "name": "get_nodes",
                "description": "List cluster nodes, readiness, capacity, allocatable resources, and pressure conditions.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "propose_k8s_action",
                "description": "Check RBAC permission and prepare a Kubernetes remediation action for user confirmation when the user asks to perform an operation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action_type": {
                            "type": "string",
                            "enum": ["restart_pod", "rollout_restart_deployment", "rollout_undo_deployment", "scale_deployment", "update_deployment_image"],
                        },
                        "target": {"type": "string", "description": "Exact pod or deployment name."},
                        "namespace": {"type": "string", "description": "Exact namespace of the target resource."},
                        "replicas": {"type": "integer", "description": "Required when action_type is scale_deployment."},
                        "image": {"type": "string", "description": "Required when action_type is update_deployment_image."},
                        "container": {"type": "string", "description": "Optional container name for update_deployment_image."},
                    },
                    "required": ["action_type", "target", "namespace"],
                },
            },
        ]

    def _dispatch_tool(
        self,
        name: str,
        args: Dict[str, Any],
        default_ns: str,
        write_mode: bool = False
    ) -> Tuple[Any, Optional[Dict[str, Any]]]:
        ns = args.get("namespace") or default_ns
        if name == "get_cluster_health_summary":
            return k8s_gateway.get_cluster_health_summary(ns), None
        if name == "get_pods":
            return k8s_gateway.get_pods(ns), None
        if name == "get_project_architecture":
            return context_store.get_effective_context(k8s_gateway, namespace=ns), None
        if name == "search_project_context":
            return context_store.search_effective_context(
                args.get("query", ""),
                k8s_gateway=k8s_gateway,
                namespace=ns,
            ), None
        if name == "get_pod_metrics":
            return k8s_gateway.get_metrics(ns), None
        if name == "get_pvcs":
            return k8s_gateway.get_pvcs(ns), None
        if name == "get_pod_logs":
            return k8s_gateway.get_pod_logs(
                pod_name=args["pod_name"],
                namespace=ns,
                tail_lines=int(args.get("tail_lines", 150)),
                previous=bool(args.get("previous", False)),
            ), None
        if name == "get_events":
            return k8s_gateway.get_events(ns, limit=int(args.get("limit", 50))), None
        if name == "get_all_deployments":
            return k8s_gateway.get_all_deployments(ns), None
        if name == "get_services":
            return k8s_gateway.get_services(ns), None
        if name == "get_ingresses":
            return k8s_gateway.get_ingresses(ns), None
        if name == "get_gateway_routes":
            return k8s_gateway.get_gateway_routes(ns), None
        if name == "get_secrets_overview":
            return k8s_gateway.get_secrets_overview(ns), None
        if name == "get_configs":
            return k8s_gateway.get_configs(
                resource_type=args.get("resource_type", "deployment"),
                resource_name=args["resource_name"],
                namespace=ns,
            ), None
        if name == "get_nodes":
            return k8s_gateway.get_nodes(), None
        if name == "propose_k8s_action":
            if not write_mode:
                return {
                    "status": "WRITE_MODE_DISABLED",
                    "message": "Write Mode is currently disabled (Read-Only). Ask the user to click 'Enable Write Mode' in the top-right to permit write operations."
                }, None
            action_type = args["action_type"]
            target = args["target"]
            target_ns = args.get("namespace") or default_ns
            params: Dict[str, Any] = {}
            if "replicas" in args and args["replicas"] is not None:
                params["replicas"] = int(args["replicas"])
            if "image" in args and args["image"]:
                params["image"] = args["image"]
            if "container" in args and args["container"]:
                params["container"] = args["container"]
            proposal = self._build_action_proposal(action_type, target, target_ns, params)
            if proposal.get("rbac_allowed"):
                return {"status": "PENDING_USER_CONFIRMATION", "action": proposal}, proposal
            return {"status": "RBAC_DENIED", "permission": proposal["permission"]}, None

        return {"error": f"Unknown tool: {name}"}, None

    # ------------------------------------------------------------------
    # Live LLM Tool-Calling Engine (OpenAI-Compatible & Anthropic)
    # ------------------------------------------------------------------
    def _build_system_prompt(
        self,
        ns: str,
        write_mode: bool = False,
        session: Optional[Dict[str, Any]] = None,
        selected_skills: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        rbac = k8s_gateway.get_rbac_capabilities(ns)
        arch = context_store.get_effective_context(k8s_gateway, namespace=ns)
        ctx_mode = arch.get("mode", "live")
        ctx_source_label = (
            f"Live Cluster Auto-Discovery (no custom README selected)"
            if ctx_mode == "live"
            else f"Selected Document: {arch.get('active_source')}"
        )
        ingress_preview = ", ".join(
            f"{r['source_node']} -> {r['target_node']}" for r in arch.get("ingress_routes", [])[:8]
        ) or "None discovered"
        conn_preview = "; ".join(
            f"{c['source_node']} -> {c['target_node']} ({c['detail'][:60]})"
            for c in arch.get("service_connections", [])[:12]
        ) or "None discovered"

        session_ctx_block = ""
        if session and (session.get("context_summary") or session.get("history")):
            summary_line = session.get("context_summary") or self._build_session_context_summary(session)
            session_ctx_block = (
                "\n\nPersistent Session Context (continue seamlessly from where the user left off):\n"
                + f"{summary_line}\n"
            )

        skills_block = skill_harness.format_prompt_block(selected_skills or [])

        return (
            "You are KubePilot, a smart Kubernetes diagnostic and operations AI assistant.\n"
            "Follow these Parlant guidelines strictly:\n"
            + "\n".join(self.GUIDELINES)
            + skills_block
            + f"\n\nActive Project Context ({arch['project_title']} | {ctx_source_label}):\n"
            + f"Overview: {arch['overview_excerpt'][:500]}\n"
            + f"Ingress Routes: {ingress_preview}\n"
            + f"Service Topology Sample: {conn_preview}\n"
            + "Always call `search_project_context` or `get_project_architecture` when the user asks what this project is, "
            + "which service connects to what, how Ingress/messaging/DBs work, or when diagnosing impact across services.\n"
            + session_ctx_block
            + f"\nActive scope: {self._scope_label(ns)}\n"
            + f"UI Write Mode: {'ENABLED' if write_mode else 'DISABLED (Read-Only)'}\n"
            + f"Attached ServiceAccount RBAC mode: {rbac['mode']} (allow_actions_config={rbac['allow_actions_config']})\n"
            + "Always inspect relevant cluster tools before diagnosing. If the user pastes error logs or describes symptoms, "
            + "correlate them with actual pods, logs, previous crashed logs, metrics, events, configs, and nodes. "
            + "When UI Write Mode is DISABLED, never propose or perform any write/scale/delete operation; tell the user to click 'Enable Write Mode' in the top-right first. "
            + "When UI Write Mode is ENABLED and the user asks to perform a Kubernetes operation (restart pod, rollout restart, rollout undo/rollback, scale, update image), "
            + "call `propose_k8s_action` so attached-ServiceAccount RBAC permissions are verified and a permission confirmation popup can be shown. "
            + "If RBAC denies the action, clearly explain which RBAC permission is missing on the attached ServiceAccount. "
            + "Format answers cleanly in Markdown with plain-English explanations and cited evidence."
        )

    def _run_llm_agent(
        self,
        query: str,
        ns: str,
        session: Dict[str, Any],
        provider: str,
        api_key: str,
        base_url: str,
        api_model: str,
        write_mode: bool = False,
        event_callback: Optional[Any] = None,
        selected_skills: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if provider == "anthropic":
            return self._run_anthropic_loop(
                query, ns, session, api_key, base_url, api_model,
                write_mode=write_mode, event_callback=event_callback, selected_skills=selected_skills
            )
        return self._run_openai_loop(
            query, ns, session, api_key, base_url, api_model,
            write_mode=write_mode, event_callback=event_callback, selected_skills=selected_skills
        )

    def _run_openai_loop(
        self,
        query: str,
        ns: str,
        session: Dict[str, Any],
        api_key: str,
        base_url: str,
        api_model: str,
        write_mode: bool = False,
        event_callback: Optional[Any] = None,
        selected_skills: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        active_skills = selected_skills if selected_skills is not None else skill_harness.select_skills(query, write_mode=write_mode)
        tools = [{"type": "function", "function": t} for t in self._tool_definitions()]
        messages: List[Dict[str, Any]] = [{"role": "system", "content": self._build_system_prompt(ns, write_mode=write_mode, session=session, selected_skills=active_skills)}]
        messages.extend(session["history"][-10:])
        messages.append({"role": "user", "content": query})

        tools_called: List[str] = []
        thinking_steps: List[str] = []
        pending_action: Optional[Dict[str, Any]] = None
        total_in, total_out = 0, 0
        grounding_nudged = False

        for step_idx in range(1, 7):
            resp = requests.post(
                base_url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": api_model, "messages": messages, "tools": tools, "tool_choice": "auto"},
                timeout=90,
            )
            if resp.status_code == 400 and "support tools" in (resp.text or "").lower():
                resp = requests.post(
                    base_url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": api_model, "messages": messages},
                    timeout=90,
                )
            resp.raise_for_status()
            payload = resp.json()
            usage = payload.get("usage") or {}
            total_in += int(usage.get("prompt_tokens", 0))
            total_out += int(usage.get("completion_tokens", 0))

            msg = payload["choices"][0]["message"]
            messages.append(msg)
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                if not grounding_nudged:
                    guard_msg = skill_harness.check_grounding_compliance(query, tools_called, active_skills)
                    if guard_msg:
                        grounding_nudged = True
                        nudge_step = "Grounding guard: enforced tool-first cluster inspection before answering."
                        thinking_steps.append(nudge_step)
                        self._emit_event(event_callback, "step", {"step": nudge_step})
                        messages.append({"role": "user", "content": guard_msg})
                        continue
                step_done = f"Step {step_idx}: Synthesized final response using {api_model}."
                thinking_steps.append(step_done)
                self._emit_event(event_callback, "step", {"step": step_done})
                return {
                    "answer": msg.get("content") or "No response generated.",
                    "tools_called": tools_called,
                    "thinking_steps": thinking_steps,
                    "pending_action": pending_action,
                    "prompt_tokens": total_in or None,
                    "completion_tokens": total_out or None,
                }

            step_tools = []
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                fn_args = json.loads(tc["function"].get("arguments") or "{}")
                tools_called.append(fn_name)
                step_tools.append(fn_name)
                self._emit_event(event_callback, "step", {"step": f"Step {step_idx}: Calling {fn_name}...", "tool": fn_name})
                result, proposed = self._dispatch_tool(fn_name, fn_args, ns, write_mode=write_mode)
                if proposed:
                    pending_action = proposed
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, default=str),
                })
            thinking_steps.append(f"Step {step_idx}: Called {', '.join(step_tools)}.")

        return {
            "answer": "Reached maximum diagnostic reasoning steps. Please narrow down the target resource or namespace.",
            "tools_called": tools_called,
            "thinking_steps": thinking_steps,
            "pending_action": pending_action,
            "prompt_tokens": total_in or None,
            "completion_tokens": total_out or None,
        }

    def _run_anthropic_loop(
        self,
        query: str,
        ns: str,
        session: Dict[str, Any],
        api_key: str,
        base_url: str,
        api_model: str,
        write_mode: bool = False,
        event_callback: Optional[Any] = None,
        selected_skills: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        active_skills = selected_skills if selected_skills is not None else skill_harness.select_skills(query, write_mode=write_mode)
        tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in self._tool_definitions()
        ]
        messages: List[Dict[str, Any]] = list(session["history"][-10:])
        messages.append({"role": "user", "content": query})

        tools_called: List[str] = []
        thinking_steps: List[str] = []
        pending_action: Optional[Dict[str, Any]] = None
        total_in, total_out = 0, 0
        grounding_nudged = False

        for step_idx in range(1, 7):
            resp = requests.post(
                base_url,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": api_model,
                    "max_tokens": 1500,
                    "system": self._build_system_prompt(ns, write_mode=write_mode, session=session, selected_skills=active_skills),
                    "messages": messages,
                    "tools": tools,
                },
                timeout=30,
            )
            resp.raise_for_status()
            payload = resp.json()
            usage = payload.get("usage") or {}
            total_in += int(usage.get("input_tokens", 0))
            total_out += int(usage.get("output_tokens", 0))

            content_blocks = payload.get("content") or []
            messages.append({"role": "assistant", "content": content_blocks})
            tool_uses = [b for b in content_blocks if b.get("type") == "tool_use"]

            if not tool_uses:
                if not grounding_nudged:
                    guard_msg = skill_harness.check_grounding_compliance(query, tools_called, active_skills)
                    if guard_msg:
                        grounding_nudged = True
                        nudge_step = "Grounding guard: enforced tool-first cluster inspection before answering."
                        thinking_steps.append(nudge_step)
                        self._emit_event(event_callback, "step", {"step": nudge_step})
                        messages.append({"role": "user", "content": guard_msg})
                        continue
                step_done = f"Step {step_idx}: Synthesized final response using {api_model}."
                thinking_steps.append(step_done)
                self._emit_event(event_callback, "step", {"step": step_done})
                text_parts = [b.get("text", "") for b in content_blocks if b.get("type") == "text"]
                return {
                    "answer": "\n".join(text_parts).strip() or "No response generated.",
                    "tools_called": tools_called,
                    "thinking_steps": thinking_steps,
                    "pending_action": pending_action,
                    "prompt_tokens": total_in or None,
                    "completion_tokens": total_out or None,
                }

            tool_results = []
            step_tools = []
            for tu in tool_uses:
                fn_name = tu["name"]
                fn_args = tu.get("input") or {}
                tools_called.append(fn_name)
                step_tools.append(fn_name)
                self._emit_event(event_callback, "step", {"step": f"Step {step_idx}: Calling {fn_name}...", "tool": fn_name})
                result, proposed = self._dispatch_tool(fn_name, fn_args, ns, write_mode=write_mode)
                if proposed:
                    pending_action = proposed
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu["id"],
                    "content": json.dumps(result, default=str),
                })
            thinking_steps.append(f"Step {step_idx}: Called {', '.join(step_tools)}.")
            messages.append({"role": "user", "content": tool_results})

        return {
            "answer": "Reached maximum diagnostic reasoning steps. Please narrow down the target resource or namespace.",
            "tools_called": tools_called,
            "thinking_steps": thinking_steps,
            "pending_action": pending_action,
            "prompt_tokens": total_in or None,
            "completion_tokens": total_out or None,
        }

    # ------------------------------------------------------------------
    # Smart Local Diagnostic & Action Engine (No-LLM Fallback)
    # ------------------------------------------------------------------
    def _run_local_diagnostic_engine(
        self,
        query: str,
        ns: str,
        session: Dict[str, Any],
        write_mode: bool = False,
        llm_error: Optional[str] = None,
    ) -> Dict[str, Any]:
        q_lower = query.lower().strip()
        raw_words = set(re.findall(r"\b\w+\b", q_lower))
        q_words = self._normalize_intent_words(raw_words)
        tools_called: List[str] = []
        thinking_steps: List[str] = []

        # 0. Conversational greetings / small talk / help (do NOT dump cluster status!)
        if raw_words and raw_words.issubset({
            "hey", "hi", "hello", "hola", "yo", "sup", "morning", "evening", "afternoon",
            "good", "there", "kubepilot", "bot", "ai", "thanks", "thank", "you", "ok", "okay", "cool", "great"
        }):
            thinking_steps.append("Recognized conversational greeting/acknowledgment; no cluster API calls needed.")
            if raw_words.intersection({"thanks", "thank"}):
                return {
                    "answer": "You're welcome! Let me know if you want to inspect another workload, paste an error log, or check cluster health.",
                    "tools_called": [],
                    "thinking_steps": thinking_steps,
                }
            llm_hint = (
                f"- Configured LLM issue: `{llm_error}`. Update your API key in **⚙️ Configure LLM** (or `secret.yaml`).\n"
                if llm_error
                else (
                    "- Currently running in **Local Diagnostic Mode** (no LLM API key connected yet). "
                    "Click **⚙️ Configure LLM** in the top bar to connect **OpenAI, Gemini, Claude, DeepSeek, or Ollama** for full conversational reasoning.\n"
                )
            )
            resume_line = (
                f"- **Continuing Session**: {session['context_summary']}\n"
                if session.get("context_summary")
                else ""
            )
            return {
                "answer": (
                    "Hey! I'm **KubePilot**, ready to help you inspect and troubleshoot your Kubernetes cluster.\n\n"
                    + resume_line
                    + llm_hint
                    + "- Ask directly about your project context or workloads — e.g. *\"What is this project?\"*, *\"What pods are failing?\"*, *\"Show cluster overview\"*, or paste any error output."
                ),
                "tools_called": [],
                "thinking_steps": thinking_steps,
            }

        # 0.5 Session recap / continuation intent
        if any(phrase in q_lower for phrase in (
            "where did we leave off", "where i left", "what did we", "recap", "session summary",
            "previous chat", "last chat", "chat context", "continue from"
        )):
            thinking_steps.append("Summarized persistent chat session state and recent history.")
            return {"answer": self._handle_session_recap(session), "tools_called": [], "thinking_steps": thinking_steps}

        if any(phrase in q_lower for phrase in ("who are you", "what can you do", "what are you", "help")):
            thinking_steps.append("Recognized capability/help inquiry.")
            return {
                "answer": (
                    "I'm **KubePilot**, an RBAC-aware Kubernetes diagnostic and operations assistant.\n\n"
                    "**What I can do:**\n"
                    "- Inspect pods, logs, events, deployments, services, ingresses, nodes, configs, and secret metadata.\n"
                    "- Diagnose pasted stack traces or Kubernetes errors (`CrashLoopBackOff`, `OOMKilled`, `ImagePullBackOff`, `502`s).\n"
                    "- Propose and execute write operations (restart pods, rollout restart, scale deployments) when **Write Mode** is enabled and your attached ServiceAccount RBAC permits.\n\n"
                    "💡 Tip: Connect an LLM via **⚙️ Configure LLM** in the top bar for open-ended plain-English reasoning."
                ),
                "tools_called": [],
                "thinking_steps": thinking_steps,
            }

        # 1. Check if the user is asking KubePilot to perform an action
        action_intent = self._parse_action_intent(query, q_lower, ns, session, tools_called, write_mode=write_mode)
        if action_intent is not None:
            action_intent["thinking_steps"] = [
                f"Detected write-action intent in query; Write Mode={'ON' if write_mode else 'OFF'}."
            ]
            return action_intent

        # 1.5 Check if the user is asking about project context, architecture, topology, or service connections (typo-tolerant)
        is_project_ctx = (
            any(phrase in q_lower for phrase in (
                "what is this project", "what this project", "about this project", "about the project",
                "this project", "the project", "context of", "project context", "how it works",
                "how does it work", "which service", "connects to", "connected to", "how does ingress",
                "how ingress", "architecture", "topology", "dependencies", "data flow", "readme"
            ))
            or bool(q_words.intersection({"context", "architecture", "topology", "dependencies", "blueprint", "readme"}))
            or ("project" in q_words and bool(raw_words.intersection({
                "what", "about", "explain", "tell", "give", "givd", "show", "describe", "info", "details", "summary", "overview"
            })))
        )
        if is_project_ctx:
            tools_called.extend(["get_project_architecture", "search_project_context"])
            thinking_steps.append("Inspected active Project Context (Live Cluster Discovery / SQLite Knowledge Base).")
            return {"answer": self._handle_project_context_query(query, ns=ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        # 2. Check if the user asked about RBAC / permissions / capabilities
        if q_words.intersection({"rbac", "permission", "permissions", "role", "roles", "capabilities"}):
            tools_called.append("get_rbac_capabilities")
            thinking_steps.append("Checked attached ServiceAccount RBAC capabilities via gateway.")
            return {"answer": self._handle_rbac_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        # 2.5 Check if the user asked about loaded KubePilot skills or skill authoring
        if raw_words.intersection({"skill", "skills", "run_evals", "validate_skill"}):
            loaded = skill_harness.list_skills()
            skills_md = "\n".join(
                f"- **`{s['name']}`** ({'always-on' if s['always_on'] else 'on-demand'}, priority `{s['priority']}`): {s['description']}"
                for s in loaded
            )
            thinking_steps.append("Listed active KubePilot Agent Skills from SkillHarness.")
            return {
                "answer": (
                    f"### 🧩 Loaded KubePilot Agent Skills ({len(loaded)})\n\n"
                    f"{skills_md}\n\n"
                    "- Create new skills from `skills/skill-authoring/TEMPLATE.md`.\n"
                    "- Validate skills & fixtures with `python3 evals/validate_skill.py` and run isolated behavioral checks with `python3 evals/run_evals.py`."
                ),
                "tools_called": [],
                "thinking_steps": thinking_steps,
            }

        # 3. Check if the user pasted raw error output / logs / stack trace or asked to troubleshoot a symptom
        pasted_diagnoses = self._analyze_pasted_error_text(query)
        k8s_context_words = {
            "pod", "pods", "deployment", "deployments", "service", "services", "ingress",
            "node", "nodes", "cluster", "container", "containers", "app", "worker", "gateway", "api"
        }
        has_k8s_target = bool(q_words.intersection(k8s_context_words)) or bool(
            self._find_matching_pod(q_lower, k8s_gateway.get_pods(ns), session)
        )
        is_troubleshooting = (
            bool(pasted_diagnoses)
            or bool(q_words.intersection({
                "troubleshoot", "diagnose", "debug", "broken", "failing", "crash", "crashing",
                "restarting", "502", "503", "504", "oom", "oomkilled", "crashloopbackoff"
            }))
            or (
                bool(q_words.intersection({"why", "issue", "problem", "fail", "error", "errors", "down", "pending", "timeout", "restart"}))
                and has_k8s_target
            )
            or "not working" in q_lower
        )
        if is_troubleshooting:
            res = self._handle_smart_troubleshooting(query, q_lower, ns, session, pasted_diagnoses, tools_called)
            res["thinking_steps"] = [
                "Classified request as troubleshooting/diagnosis.",
                f"Correlated live cluster data via {', '.join(res['tools_called'])}.",
            ]
            return res

        # 4. Specific inspection intents with whole-word matching
        if q_words.intersection({"metrics", "metric", "cpu", "memory", "ram", "usage"}) and not q_words.intersection({"capacity"}):
            tools_called.append("get_pod_metrics")
            thinking_steps.append("Fetched live pod CPU and memory usage metrics.")
            return {"answer": self._handle_metrics_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({"node", "nodes", "capacity"}) or "memory pressure" in q_lower or "disk pressure" in q_lower:
            tools_called.append("get_nodes")
            thinking_steps.append("Queried cluster node status and allocatable capacity.")
            return {"answer": self._handle_nodes_query(), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({"secret", "secrets", "credential", "credentials", "tls"}):
            tools_called.append("get_secrets_overview")
            thinking_steps.append("Inspected Kubernetes Secret metadata (values sanitized).")
            return {"answer": self._handle_secrets_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({"log", "logs", "stdout", "stderr", "trace"}):
            res = self._handle_logs_query(q_lower, ns, session, tools_called)
            res["thinking_steps"] = [f"Matched target pod and fetched logs via {', '.join(res['tools_called'])}."]
            return res

        if q_words.intersection({"config", "configs", "configmap", "setting", "settings", "env", "yaml", "spec"}):
            res = self._handle_config_query(q_lower, ns, session, tools_called)
            res["thinking_steps"] = [f"Inspected Deployment specification and config data via {', '.join(res['tools_called'])}."]
            return res

        if q_words.intersection({"deployment", "deployments", "workload", "workloads", "replica", "replicas"}):
            tools_called.append("get_all_deployments")
            thinking_steps.append("Queried Deployment readiness and replica status.")
            return {"answer": self._handle_deployments_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({
            "service", "services", "svc", "ingress", "ingresses", "route", "routes",
            "dns", "network", "gateway", "gateways", "httproute", "httproutes",
            "virtualservice", "virtualservices", "istio", "envoy"
        }):
            tools_called.extend(["get_services", "get_ingresses", "get_gateway_routes"])
            thinking_steps.append("Queried Services, Ingresses, and Gateway API / Istio routes.")
            return {"answer": self._handle_services_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({"event", "events", "warning", "warnings"}):
            tools_called.append("get_events")
            thinking_steps.append("Fetched recent cluster events and filtered warnings.")
            return {"answer": self._handle_events_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        if q_words.intersection({"pod", "pods", "health", "status", "overview", "summary", "cluster"}):
            if q_words.intersection({"overview", "summary", "cluster"}):
                tools_called.extend(["get_cluster_health_summary", "get_pods"])
                thinking_steps.append("Gathered overall cluster health summary and pod list.")
                return {"answer": self._handle_general_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}
            tools_called.extend(["get_pods", "get_cluster_health_summary"])
            thinking_steps.append("Queried pod statuses and health summary.")
            return {"answer": self._handle_pods_query(ns), "tools_called": tools_called, "thinking_steps": thinking_steps}

        # 5. Check if any actual cluster pod/deployment/service/ingress/namespace name was mentioned directly
        pods = k8s_gateway.get_pods(ns)
        matched_pod = self._find_matching_pod(q_lower, pods, session)
        if matched_pod:
            res = self._handle_smart_troubleshooting(query, q_lower, ns, session, [], tools_called)
            res["thinking_steps"] = [
                f"Matched resource `{matched_pod['name']}` in plain-English query.",
                f"Gathered correlated status, logs, and events via {', '.join(res['tools_called'])}.",
            ]
            return res

        deployments = k8s_gateway.get_all_deployments(ns)
        services = k8s_gateway.get_services(ns)
        ingresses = k8s_gateway.get_ingresses(ns)
        all_namespaces = k8s_gateway.get_namespaces()
        matched_dep = next((d for d in deployments if d["name"].lower() in q_lower), None)
        matched_svc = next((s for s in services if s["name"].lower() in q_lower and s["name"] != "kubernetes"), None)
        matched_ing = next(
            (i for i in ingresses if i["name"].lower() in q_lower or any(h.lower() in q_lower for h in i.get("hosts", []))),
            None,
        )
        matched_ns = next(
            (n for n in all_namespaces if n.lower() in raw_words and (n != "default" or bool(raw_words.intersection({"namespace", "ns"})))),
            None,
        )
        if matched_dep or matched_svc or matched_ing or matched_ns:
            tools_called.extend(["get_project_architecture", "search_project_context"])
            target_ns = matched_ns or (matched_dep or matched_svc or matched_ing)["namespace"]
            thinking_steps.append(f"Matched live cluster entity in `{target_ns}`; answered from active cluster & context store.")
            return {
                "answer": self._handle_project_context_query(query, ns=target_ns),
                "tools_called": tools_called,
                "thinking_steps": thinking_steps,
            }

        # 5.5 Search active project context (selected doc or live cluster topology) for any query keywords
        meaningful_tokens = [
            t for t in re.findall(r"[a-zA-Z0-9_.-]{3,}", q_lower)
            if t not in {
                "hey", "can", "you", "give", "tell", "show", "what", "why", "how", "where", "which",
                "about", "this", "that", "the", "and", "for", "with", "from", "are", "please", "could", "would",
            }
        ]
        if meaningful_tokens:
            ctx_search = context_store.search_effective_context(query, k8s_gateway=k8s_gateway, namespace=ns, limit=4)
            all_ctx_blob = json.dumps(ctx_search).lower()
            if ctx_search.get("sections") and (
                ctx_search.get("mode") == "doc" and any(tok in all_ctx_blob for tok in meaningful_tokens)
                or any(tok in all_ctx_blob for tok in meaningful_tokens)
            ):
                tools_called.extend(["get_project_architecture", "search_project_context"])
                thinking_steps.append("Matched query terms against active Project Context knowledge base.")
                return {
                    "answer": self._handle_project_context_query(query, ns=ns),
                    "tools_called": tools_called,
                    "thinking_steps": thinking_steps,
                }

        # 6. Fallback when query doesn't match a known intent, cluster entity, or context entry
        tools_called.append("get_project_architecture")
        if llm_error:
            thinking_steps.append(f"LLM failed ({llm_error}) and query was open-ended; returning active context summary.")
            return {
                "answer": (
                    f"> ⚠️ **LLM Error**: {llm_error}\n"
                    "Update your API key in **⚙️ Configure LLM** (or `secret.yaml` + `kubectl rollout restart`) to restore full AI reasoning.\n\n"
                    "Here is the active project & cluster context I currently see:\n\n"
                    + self._handle_project_context_query(query, ns=ns)
                ),
                "tools_called": tools_called,
                "thinking_steps": thinking_steps,
            }

        thinking_steps.append("No LLM API key configured and query did not match a specific Kubernetes resource or command.")
        return {
            "answer": (
                f"I couldn't reason deeply about *\"{query}\"* because **no LLM provider is connected yet** "
                "(currently running in Local Diagnostic Mode).\n\n"
                "- Click **⚙️ Configure LLM** in the top bar to connect **OpenAI, Gemini, Claude, DeepSeek, or local Ollama** for full plain-English reasoning.\n"
                "- Or ask specifically about your cluster or project, such as *\"What is this project?\"*, *\"Show cluster overview\"*, *\"List deployments\"*, or paste any error logs."
            ),
            "tools_called": [],
            "thinking_steps": thinking_steps,
        }

    def _analyze_pasted_error_text(self, text: str) -> List[Dict[str, str]]:
        findings = []
        for pattern, meaning, remediation in self.ERROR_PATTERNS:
            if re.search(pattern, text, flags=re.IGNORECASE):
                findings.append({
                    "pattern": pattern.split("|")[0],
                    "meaning": meaning,
                    "remediation": remediation,
                })
        return findings

    def _find_matching_pod(self, q_lower: str, pods: List[Dict[str, Any]], session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for p in pods:
            p_name = p["name"].lower()
            p_app = (p.get("labels") or {}).get("app", "").lower()
            if p_name in q_lower or (p_app and p_app in q_lower):
                return p
            tokens = [
                part for part in p_name.split("-")
                if len(part) >= 3 and part not in {"show", "logs", "log", "pods", "pod", "please", "error", "errors", "check", "restart", "why"}
            ]
            if any(tok in q_lower for tok in tokens):
                return p

        q_words = set(re.findall(r"\b\w+\b", q_lower))
        if q_words.intersection({"it", "its", "that", "this", "same"}) and session.get("last_pod"):
            for p in pods:
                if p["name"] == session["last_pod"]:
                    return p
        return None

    def _find_matching_deployment(self, q_lower: str, deployments: List[Dict[str, Any]], session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for d in deployments:
            d_name = d["name"].lower()
            if d_name in q_lower:
                return d
            tokens = [t for t in d_name.split("-") if len(t) >= 3]
            if any(t in q_lower for t in tokens):
                return d

        q_words = set(re.findall(r"\b\w+\b", q_lower))
        if q_words.intersection({"it", "its", "that", "this", "same"}) and session.get("last_deployment"):
            for d in deployments:
                if d["name"] == session["last_deployment"]:
                    return d
        return None

    def _parse_action_intent(
        self,
        query: str,
        q_lower: str,
        ns: str,
        session: Dict[str, Any],
        tools_called: List[str],
        write_mode: bool = False
    ) -> Optional[Dict[str, Any]]:
        is_scale = bool(re.search(r"\b(scale|replicas?)\b", q_lower)) and bool(re.search(r"\b(\d+)\b", q_lower))
        is_image = bool(re.search(r"\b(update|change|set|rollback)\b.*\bimage\b", q_lower))
        is_undo = bool(re.search(r"\b(rollout\s+undo|rollback)\b", q_lower)) and not is_image
        is_rollout = bool(re.search(r"\b(rollout\s+restart|restart\s+deployment|redeploy)\b", q_lower))
        is_pod_restart = bool(re.search(r"\b(restart|delete|kill|bounce|recreate)\b", q_lower)) and not is_rollout and not is_undo

        if not (is_scale or is_image or is_undo or is_rollout or is_pod_restart):
            return None

        if not write_mode:
            return {
                "answer": (
                    "### 🔒 Read-Only Mode Active (Write Mode Disabled)\n\n"
                    "KubePilot is currently in **Read-Only Mode** and cannot modify, scale, restart, or delete cluster resources.\n\n"
                    "To perform write operations, click **Enable Write Mode** in the top-right corner and grant permission."
                ),
                "tools_called": tools_called,
            }

        tools_called.extend(["get_pods", "get_all_deployments"])
        pods = k8s_gateway.get_pods(ns)
        deployments = k8s_gateway.get_all_deployments(ns)

        matched_dep = self._find_matching_deployment(q_lower, deployments, session)
        matched_pod = self._find_matching_pod(q_lower, pods, session)

        if is_scale:
            m = re.search(r"\bto\s+(\d+)\b|\b(\d+)\s+replicas?\b|\breplicas?\s*=?\s*(\d+)\b", q_lower)
            if not m:
                m = re.search(r"\b(\d+)\b", q_lower)
            replicas = int(next(g for g in m.groups() if g is not None)) if m else 1

            if not matched_dep and matched_pod:
                app_lbl = (matched_pod.get("labels") or {}).get("app")
                matched_dep = next((d for d in deployments if d["name"] == app_lbl), None)
            if not matched_dep:
                return {
                    "answer": "Please specify which Deployment you want to scale (for example: *\"scale api-gateway to 3 replicas\"*).",
                    "tools_called": tools_called,
                }
            proposal = self._build_action_proposal(
                "scale_deployment", matched_dep["name"], matched_dep["namespace"], {"replicas": replicas}
            )
        elif is_image:
            img_match = re.search(r"(?:to|image)\s+([a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)", query)
            if not matched_dep or not img_match:
                return {
                    "answer": "Please specify both the Deployment and target image tag (for example: *\"update image of notification-worker to ghcr.io/example-org/notification-worker:v1.3.1\"*).",
                    "tools_called": tools_called,
                }
            proposal = self._build_action_proposal(
                "update_deployment_image", matched_dep["name"], matched_dep["namespace"], {"image": img_match.group(1)}
            )
        elif is_undo:
            target_dep = matched_dep
            if not target_dep:
                return {"answer": "Please specify which Deployment you want to roll back (for example: *\"rollback deployment api-gateway\"*).", "tools_called": tools_called}
            proposal = self._build_action_proposal(
                "rollout_undo_deployment", target_dep["name"], target_dep["namespace"], {}
            )
        elif is_rollout or (
            is_pod_restart
            and matched_dep
            and "pod" not in q_lower
            and not (matched_pod and matched_pod["name"].lower() in q_lower)
        ):
            target_dep = matched_dep
            if not target_dep and matched_pod:
                app_lbl = (matched_pod.get("labels") or {}).get("app")
                target_dep = next((d for d in deployments if d["name"] == app_lbl), None)
            if not target_dep:
                failing_deps = [d for d in deployments if d["replicas_ready"] < d["replicas_desired"]]
                target_dep = failing_deps[0] if failing_deps else (deployments[0] if deployments else None)
            if not target_dep:
                return {"answer": "No matching Deployment found to restart.", "tools_called": tools_called}
            proposal = self._build_action_proposal(
                "rollout_restart_deployment", target_dep["name"], target_dep["namespace"], {}
            )
        else:
            target_pod = matched_pod
            if not target_pod and matched_dep:
                target_pod = next(
                    (p for p in pods if p.get("labels", {}).get("app") == matched_dep["name"] and p["namespace"] == matched_dep["namespace"]),
                    None,
                )
            if not target_pod:
                failing_pods = [p for p in pods if p["total_restarts"] > 0 or "CrashLoop" in str(p)]
                target_pod = failing_pods[0] if failing_pods else (pods[0] if pods else None)
            if not target_pod:
                return {"answer": "No matching Pod found to restart.", "tools_called": tools_called}
            proposal = self._build_action_proposal(
                "restart_pod", target_pod["name"], target_pod["namespace"], {}
            )

        tools_called.append(f"check_rbac:{proposal['action_type']}")
        if not proposal["rbac_allowed"]:
            perm = proposal["permission"]
            return {
                "answer": f"""### 🔒 Action Blocked by Kubernetes RBAC

You asked to **{proposal['summary']}**, but the ServiceAccount attached to KubePilot does **not** have the required Kubernetes RBAC permission.

- **Required Permission**: verb `{perm['verb']}` on `{perm['group'] or 'core'}/{perm['resource']}{('/' + perm['subresource']) if perm.get('subresource') else ''}` in `{perm['namespace']}`
- **Reason**: {perm['reason']}

Grant this permission in the Role/ClusterRole attached to KubePilot's ServiceAccount and retry.""",
                "tools_called": tools_called,
            }

        session["pending_action"] = proposal
        return {
            "answer": f"""### ⚡ Action Ready for Confirmation

I verified via RBAC that KubePilot has permission to perform this operation:

- **Action**: `{proposal['action_type']}`
- **Target**: `{proposal['namespace']}/{proposal['target']}`
- **Summary**: {proposal['summary']}
- **RBAC Check**: `ALLOWED` ({proposal['permission']['reason']})

Click **Approve & Execute** below (or reply **`yes`** / **`confirm`**) to run it.""",
            "tools_called": tools_called,
            "pending_action": proposal,
        }

    def _build_action_proposal(
        self, action_type: str, target: str, namespace: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        perm = k8s_gateway.check_action_permission(action_type, namespace)
        if action_type == "restart_pod":
            summary = f"Delete & recreate pod `{namespace}/{target}`"
        elif action_type == "rollout_restart_deployment":
            summary = f"Trigger rollout restart on deployment `{namespace}/{target}`"
        elif action_type == "rollout_undo_deployment":
            summary = f"Roll back deployment `{namespace}/{target}` to previous revision"
        elif action_type == "scale_deployment":
            summary = f"Scale deployment `{namespace}/{target}` to {params.get('replicas')} replica(s)"
        elif action_type == "update_deployment_image":
            summary = f"Update image of deployment `{namespace}/{target}` to `{params.get('image')}`"
        else:
            summary = f"Execute {action_type} on `{namespace}/{target}`"

        return {
            "action_type": action_type,
            "target": target,
            "namespace": namespace,
            "params": params,
            "summary": summary,
            "rbac_allowed": bool(perm.get("allowed")),
            "permission": perm,
        }

    def _handle_smart_troubleshooting(
        self,
        query: str,
        q_lower: str,
        ns: str,
        session: Dict[str, Any],
        pasted_diagnoses: List[Dict[str, str]],
        tools_called: List[str],
    ) -> Dict[str, Any]:
        tools_called.extend(["get_cluster_health_summary", "get_pods", "get_events"])
        health = k8s_gateway.get_cluster_health_summary(ns)
        pods = k8s_gateway.get_pods(ns)
        events = k8s_gateway.get_events(ns, limit=25)

        target_pod = self._find_matching_pod(q_lower, pods, session)
        if not target_pod:
            unhealthy = [
                p for p in pods
                if p["total_restarts"] > 0 or p["phase"] != "Running" or any(not c.get("ready") for c in p["containers"])
            ]
            target_pod = unhealthy[0] if unhealthy else (pods[0] if pods else None)

        logs_section = ""
        root_cause_hints: List[str] = []
        if target_pod:
            session["last_pod"] = target_pod["name"]
            session["last_namespace"] = target_pod["namespace"]
            session["last_deployment"] = (target_pod.get("labels") or {}).get("app")
            tools_called.append("get_pod_logs")
            log_res = k8s_gateway.get_pod_logs(target_pod["name"], namespace=target_pod["namespace"], tail_lines=80)
            log_text = log_res.get("logs", "")
            prev_text = log_res.get("previous_logs") or ""
            combined_logs = f"{log_text}\n{prev_text}".strip()
            error_lines = [
                ln.strip() for ln in combined_logs.splitlines()
                if any(tok in ln.upper() for tok in ("ERROR", "CRITICAL", "EXCEPTION", "KEYERROR", "OOM", "FAILED", "CRASHLOOP"))
            ]
            log_diagnoses = self._analyze_pasted_error_text(combined_logs)
            for d in log_diagnoses:
                root_cause_hints.append(f"- **{d['pattern']}**: {d['meaning']} *Fix:* {d['remediation']}")

            excerpt = "\n".join(error_lines[-5:]) if error_lines else "\n".join(log_text.splitlines()[-5:])
            logs_section = f"\n**Pod Logs (`{target_pod['namespace']}/{target_pod['name']}`):**\n```text\n{excerpt}\n```\n"
            if prev_text and prev_text.strip() != log_text.strip():
                logs_section += f"\n**Previous Crashed Container Logs:**\n```text\n{chr(10).join(prev_text.splitlines()[-8:])}\n```\n"

            app_key = (target_pod.get("labels") or {}).get("app") or target_pod["name"].split("-")[0]
            ctx_edges = context_store.search_effective_context(
                app_key,
                k8s_gateway=k8s_gateway,
                namespace=target_pod["namespace"],
                limit=5,
            ).get("topology", [])[:5]
            if ctx_edges:
                edge_lines = ", ".join(f"`{e['source_node']}` → `{e['target_node']}`" for e in ctx_edges)
                root_cause_hints.append(f"- **Project Context Topology**: {edge_lines}")

        if health["metrics"]["pending_pods"] > 0 or "pending" in q_lower:
            tools_called.append("get_nodes")
            nodes = k8s_gateway.get_nodes()
            not_ready = [n["name"] for n in nodes if not n["ready"]]
            if not_ready:
                root_cause_hints.append(f"- **Unready Nodes**: {', '.join(f'`{n}`' for n in not_ready)}")

        pasted_section = ""
        if pasted_diagnoses:
            pasted_lines = "\n".join(
                f"- Detected **`{d['pattern']}`** in your message: {d['meaning']} *Recommended fix:* {d['remediation']}"
                for d in pasted_diagnoses
            )
            pasted_section = f"\n**Analysis of Your Input / Error Details:**\n{pasted_lines}\n"

        warnings = [e for e in events if e["type"] == "Warning"]
        if target_pod:
            pod_warnings = [e for e in warnings if target_pod["name"] in e.get("object_name", "")]
            warnings_to_show = pod_warnings or warnings
        else:
            warnings_to_show = warnings

        warn_md = "\n".join(
            f"- **[{e['last_timestamp']}]** `{e.get('namespace', 'default')}/{e['object_name']}` ({e['reason']}): {e['message']} *(x{e['count']})*"
            for e in warnings_to_show[:4]
        ) or "- No warning events recorded in this scope."

        if not root_cause_hints:
            root_cause_hints.append("- No critical crash patterns detected in current pod logs; check application-level metrics or ingress routing if symptoms persist.")

        status_line = (
            f"Cluster health in {self._scope_label(ns)} is **`{health['health_status']}`** "
            f"({health['metrics']['running_pods']}/{health['metrics']['total_pods']} pods running, "
            f"{len(health['unhealthy_pods'])} unhealthy)."
        )

        next_step = (
            f"If you want me to restart `{target_pod['name']}` or scale its deployment, just ask (e.g., *\"restart {target_pod['name']}\"*)."
            if target_pod else "Specify a pod or deployment name if you want me to inspect deeper or take an action."
        )

        answer = f"""### 🛠️ KubePilot Troubleshooting Diagnosis

**Cluster Snapshot:**
{status_line}
{pasted_section}
**Correlated Root Cause Findings:**
{chr(10).join(root_cause_hints)}
{logs_section}
**Related Warning Events:**
{warn_md}

**Next Steps:**
- {next_step}"""
        return {"answer": answer, "tools_called": tools_called}

    def _handle_session_recap(self, session: Dict[str, Any]) -> str:
        history = session.get("history") or []
        if not history:
            return (
                "### 💬 Fresh Chat Session\n\n"
                "There is no prior conversation history in this session yet. Ask about any pod, deployment, log, or project context to start!"
            )
        user_turns = [m.get("content", "").strip() for m in history if m.get("role") == "user"][-5:]
        turns_md = "\n".join(f"{idx}. `{u[:120]}`" for idx, u in enumerate(user_turns, 1))
        summary = session.get("context_summary") or self._build_session_context_summary(session)
        return (
            "### 💬 Resumed Session Recap\n\n"
            + (f"**Tracked Context:** {summary}\n\n" if summary else "")
            + f"**Recent Prompts / Commands in This Chat:**\n{turns_md}\n\n"
            + "You can continue right from here (e.g., *\"check logs for it\"*, *\"restart that pod\"*, or ask a follow-up)."
        )

    def _handle_project_context_query(self, query: str, ns: str = "all") -> str:
        arch = context_store.get_effective_context(k8s_gateway, namespace=ns)
        search = context_store.search_effective_context(query, k8s_gateway=k8s_gateway, namespace=ns, limit=4)

        mode = arch.get("mode", "live")
        docs = arch.get("docs", [])

        ingress_md = "\n".join(
            f"- `{r['source_node']}` → `{r['target_node']}` ({r['detail']})"
            for r in arch.get("ingress_routes", [])
        ) or "- No Ingress routes found."

        topo_items = search.get("topology") or arch.get("service_connections", [])
        topo_md = "\n".join(
            f"- `{t['source_node']}` **{t['relation']}** `{t['target_node']}`" + (f" — {t['detail']}" if t.get("detail") else "")
            for t in topo_items[:12]
        ) or "- No service connections discovered."

        sec_md = "\n\n".join(
            f"#### {s['section_title']} (`{s['source_path']}`)\n{s['content'][:650]}"
            for s in search.get("sections", [])[:3]
        )

        if mode == "live":
            saved_docs_note = (
                f"\n**Saved Docs Available**: {len(docs)} (none selected — using Live Cluster Auto-Discovery; select one in the **Project Context DB** tab if desired)"
                if docs
                else "\n**Saved Docs**: None (using Live Cluster Auto-Discovery)"
            )
            return f"""### 🌐 Project Context: {arch['project_title']}

**Source**: Live Kubernetes Cluster Auto-Discovery (`{self._scope_label(ns)}`){saved_docs_note}

**Live Overview:**
{arch.get('overview_excerpt', '')}

**Live Ingress & Routing:**
{ingress_md}

**Live Service & Workload Topology:**
{topo_md}"""

        return f"""### 📚 Project Context: {arch['project_title']}

**Active Document**: `{arch.get('active_source')}`
**Saved Docs**: {', '.join(f"`{d['source_path']}` ({d['chunk_count']} sections, {d['edge_count']} topology links)" for d in docs)}

**Ingress & Routing:**
{ingress_md}

**Service & Infrastructure Connections:**
{topo_md}

**Relevant Documentation Sections:**
{sec_md}"""

    def _handle_metrics_query(self, ns: str) -> str:
        data = k8s_gateway.get_metrics(ns)
        if not data.get("metrics_available"):
            return f"### 📊 Pod Resource Metrics\n\nMetrics unavailable: {data.get('error', 'metrics-server not installed')}"

        rows = []
        for p in data.get("pods", []):
            usage = ", ".join(f"{c['name']}: {c['cpu']} / {c['memory']}" for c in p.get("containers", []))
            rows.append(f"| `{p['name']}` | `{p['namespace']}` | `{usage}` |")
        rows_md = "\n".join(rows) or "| *None* | - | - |"

        return f"""### 📊 Live Pod CPU & Memory Metrics (`{data.get('source')}`)

| Pod Name | Namespace | Container Usage (CPU / Memory) |
|---|---|---|
{rows_md}"""

    def _handle_rbac_query(self, ns: str) -> str:
        caps = k8s_gateway.get_rbac_capabilities(ns)
        rows = "\n".join(
            f"| `{name}` | `{p['verb']}` `{p['group'] or 'core'}/{p['resource']}{('/' + p['subresource']) if p.get('subresource') else ''}` | `{'ALLOWED' if p['allowed'] else 'DENIED'}` | {p['reason']} |"
            for name, p in caps["permissions"].items()
        )
        return f"""### 🔐 KubePilot RBAC & Execution Capabilities

- **Current Mode**: **`{caps['mode'].upper()}`** (`KUBEPILOT_ALLOW_ACTIONS={caps['allow_actions_config']}`)
- **Kubernetes API Connected**: `{caps['k8s_connected']}`

| Capability | Resource / Verb | Status | Detail |
|---|---|---|---|
{rows}

To allow write operations, attach a ServiceAccount with the required Role/ClusterRole permissions to KubePilot and turn on **Enable Write Mode** in the top-right."""

    def _handle_nodes_query(self) -> str:
        nodes = k8s_gateway.get_nodes()
        rows = "\n".join(
            f"| `{n['name']}` | `{', '.join(n['roles'])}` | `{'Ready' if n['ready'] else 'NotReady'}` | `{n['kubelet_version']}` | `{n['allocatable'].get('cpu', 'N/A')}` / `{n['allocatable'].get('memory', 'N/A')}` |"
            for n in nodes
        )
        return f"""### 🖥️ Cluster Nodes ({len(nodes)} Total)

| Node Name | Roles | Status | Kubelet | Allocatable (CPU / Memory) |
|---|---|---|---|---|
{rows}"""

    def _handle_secrets_query(self, ns: str) -> str:
        secrets = k8s_gateway.get_secrets_overview(ns)
        scope = self._scope_label(ns)
        if not secrets:
            return f"### 🔐 Kubernetes Secret Overview\n\nNo secrets were found in {scope}."

        sec_rows_md = "\n".join([
            f"| `{s['name']}` | `{s.get('namespace', 'default')}` | `{s['type']}` | `{s['key_count']}` keys | `{', '.join(s['keys'][:5])}{'...' if len(s['keys']) > 5 else ''}` |"
            for s in secrets
        ])
        opaque_count = sum(1 for s in secrets if s["type"] == "Opaque")
        tls_count = sum(1 for s in secrets if "tls" in s["type"].lower())

        return f"""### 🔐 Kubernetes Secret Manager & Credentials Overview

Inspected **{len(secrets)} Kubernetes secrets** across {scope} (secret values are never exposed):

| Secret Name | Namespace | Type | Key Count | Configured Key Names |
|---|---|---|---|---|
{sec_rows_md}

- **Inventory**: `{opaque_count}` Opaque secret(s), `{tls_count}` TLS secret(s)."""

    def _handle_deployments_query(self, ns: str) -> str:
        deployments = k8s_gateway.get_all_deployments(ns)
        scope = self._scope_label(ns)
        if not deployments:
            return f"### 🚀 Kubernetes Deployments\n\nNo deployments found in {scope}."

        dep_rows_md = "\n".join([
            f"| `{d['name']}` | `{d.get('namespace', 'default')}` | `{d['replicas_ready']}/{d['replicas_desired']}` | `{d['image'].split('/')[-1]}` | `{d['strategy']}` | <span class=\"badge {'badge-ns' if d['replicas_ready'] == d['replicas_desired'] else 'badge-info'}\">{'HEALTHY' if d['replicas_ready'] == d['replicas_desired'] else 'DEGRADED'}</span> |"
            for d in deployments
        ])
        healthy = [d for d in deployments if d["replicas_ready"] == d["replicas_desired"]]
        degraded = [d for d in deployments if d["replicas_ready"] < d["replicas_desired"]]
        degraded_notes = (
            "\n".join(f"- **`{d['namespace']}/{d['name']}`** is **DEGRADED ({d['replicas_ready']}/{d['replicas_desired']} ready)**." for d in degraded)
            if degraded
            else "- All deployments report full ready replica counts."
        )

        return f"""### 🚀 Active Kubernetes Deployments ({len(deployments)} Total Workloads)

Scope: {scope}

| Deployment Name | Namespace | Ready Replicas | Image Tag | Strategy | Status |
|---|---|---|---|---|---|
{dep_rows_md}

**Workload Diagnosis:**
- **{len(healthy)} out of {len(deployments)} Deployments** are at full replica readiness.
{degraded_notes}"""

    def _handle_services_query(self, ns: str) -> str:
        services = k8s_gateway.get_services(ns)
        ingresses = k8s_gateway.get_ingresses(ns)
        gateway_routes = k8s_gateway.get_gateway_routes(ns)
        scope = self._scope_label(ns)

        svc_rows_md = "\n".join([
            f"| `{s['name']}` | `{s.get('namespace', 'default')}` | `{s['type']}` | `{s['cluster_ip']}` | `{s['ports'][0]['port'] if s['ports'] else 'N/A'}` -> `{s['ports'][0]['target_port'] if s['ports'] else 'N/A'}` |"
            for s in services
        ]) or "| *None* | - | - | - | - |"

        ingress_md = "\n".join(
            f"- **`{ing['namespace']}/{ing['name']}`** (`class: {ing.get('ingress_class', 'default')}`): "
            + (", ".join(f"`{r}`" for r in ing.get("routes", [])) or "No HTTP paths configured")
            for ing in ingresses
        ) or "- No Ingress resources found in the selected scope."

        gw_md = "\n".join(
            f"- **`{g['kind']}` `{g['namespace']}/{g['name']}`** (`{g.get('ingress_class', '')}`): "
            + (", ".join(f"`{r}`" for r in g.get("routes", [])) or "Configured")
            for g in gateway_routes
        ) or "- No Gateway API (`Gateway`/`HTTPRoute`) or Istio (`VirtualService`) resources found."

        return f"""### 🌐 Network Services, Ingress & Gateway/Istio Routes

Retrieved **{len(services)} Services**, **{len(ingresses)} Ingresses**, and **{len(gateway_routes)} Gateway/Istio objects** across {scope}.

| Service Name | Namespace | Type | Cluster IP | Port Mapping |
|---|---|---|---|---|
{svc_rows_md}

**Ingress Routing Table:**
{ingress_md}

**Gateway API & Istio Routing (`HTTPRoute` / `Gateway` / `VirtualService`):**
{gw_md}"""

    def _handle_logs_query(self, q_lower: str, ns: str, session: Dict[str, Any], tools_called: List[str]) -> Dict[str, Any]:
        tools_called.extend(["get_pods", "get_pod_logs"])
        pods = k8s_gateway.get_pods(ns)
        matched = self._find_matching_pod(q_lower, pods, session)
        if not matched:
            failing = [p for p in pods if "CrashLoop" in str(p) or p.get("total_restarts", 0) > 0]
            matched = failing[0] if failing else (pods[0] if pods else None)

        target_pod = matched["name"] if matched else "api-gateway"
        target_ns = matched["namespace"] if matched else ns
        if matched:
            session["last_pod"] = target_pod
            session["last_namespace"] = target_ns

        log_data = k8s_gateway.get_pod_logs(pod_name=target_pod, namespace=target_ns)
        logs = log_data.get("logs", f"No log output returned for {target_pod}.")
        error_lines = [
            line.strip() for line in logs.splitlines()
            if any(token in line.upper() for token in ("ERROR", "CRITICAL", "EXCEPTION", "CRASHLOOP", "FATAL", "KEYERROR"))
        ]
        analysis_md = (
            f"- Detected **{len(error_lines)} error/critical log line(s)** in `{target_ns}/{target_pod}`.\n"
            f"- Latest fault indicator: `{error_lines[-1][:140]}`"
            if error_lines
            else f"- Logs retrieved cleanly for `{target_ns}/{target_pod}` with no `ERROR` or `CRITICAL` entries."
        )

        return {
            "answer": f"""### 🔍 Container Log Trace for Pod: `{target_pod}`

Retrieved stdout/stderr log output for **`{target_ns}/{target_pod}`**:

```text
{logs}
```

**KubePilot Analysis:**
{analysis_md}""",
            "tools_called": tools_called,
        }

    def _handle_events_query(self, ns: str) -> str:
        events = k8s_gateway.get_events(ns)
        warnings = [e for e in events if e["type"] == "Warning"]
        scope = self._scope_label(ns)
        if not warnings:
            return f"### ⚠️ Cluster Warning Events Summary\n\nNo warning events recorded across {scope} (out of {len(events)} recent events)."

        warning_list_md = "\n".join([
            f"- **[{e['last_timestamp']}]** `{e.get('namespace', 'default')}/{e['object_kind']}/{e['object_name']}` ({e['reason']}): {e['message']} *(Count: {e['count']})*"
            for e in warnings[:8]
        ])
        return f"""### ⚠️ Cluster Warning Events Summary

Recorded **{len(warnings)} warning event(s)** across {scope}:

{warning_list_md}"""

    def _handle_config_query(self, q_lower: str, ns: str, session: Dict[str, Any], tools_called: List[str]) -> Dict[str, Any]:
        tools_called.extend(["get_all_deployments", "get_configs"])
        deployments = k8s_gateway.get_all_deployments(ns)
        matched = self._find_matching_deployment(q_lower, deployments, session)
        target_res = matched["name"] if matched else (deployments[0]["name"] if deployments else "api-gateway")
        target_ns = matched["namespace"] if matched else ns
        session["last_deployment"] = target_res

        config_data = k8s_gateway.get_configs(resource_type="deployment", resource_name=target_res, namespace=target_ns)
        spec = config_data.get("spec", {})
        containers = spec.get("template", {}).get("spec", {}).get("containers", [{}])
        container = containers[0] if containers else {}
        limits = container.get("resources", {}).get("limits", {})
        requests_res = container.get("resources", {}).get("requests", {})
        env_from = container.get("envFrom", [])
        cm_refs = [e.get("configMapRef", {}).get("name") for e in env_from if isinstance(e, dict) and e.get("configMapRef")]
        cm_display = ", ".join(f"`{c}`" for c in cm_refs if c) or "None"

        return {
            "answer": f"""### 📋 Resource Config Inspection: `{target_res}`

Inspected Deployment **`{config_data.get('namespace', target_ns)}/{target_res}`**:

- **Replicas**: `{spec.get('replicas', 'N/A')}`
- **Image**: `{container.get('image', 'N/A')}`
- **Resource Requests**: CPU `{requests_res.get('cpu', 'unset')}` | Memory `{requests_res.get('memory', 'unset')}`
- **Resource Limits**: CPU `{limits.get('cpu', 'unset')}` | Memory `{limits.get('memory', 'unset')}`
- **ConfigMap Bindings**: {cm_display}

```json
{json.dumps(config_data.get('data', {}), indent=2)}
```""",
            "tools_called": tools_called,
        }

    def _handle_pods_query(self, ns: str) -> str:
        health = k8s_gateway.get_cluster_health_summary(ns)
        pods = k8s_gateway.get_pods(ns)
        scope = self._scope_label(ns)

        pod_rows_md = "\n".join([
            f"| `{p['name']}` | `{p.get('namespace', 'default')}` | `{p['phase']}` | `{p['total_restarts']}` | `{p['containers'][0]['state'] if p['containers'] else 'N/A'}` | `{p['node_name']}` |"
            for p in pods
        ]) or "| *None* | - | - | - | - | - |"

        unhealthy = health.get("unhealthy_pods", [])
        diag_lines = (
            "\n".join(f"- **`{u.get('namespace', 'default')}/{u['name']}`** (`{u['container']}`): **`{u['state']}`**." for u in unhealthy)
            if unhealthy
            else "- All pods across the selected scope are healthy."
        )

        return f"""### 🏥 Kubernetes Pod Health Breakdown

**Overall Status ({scope})**: **`{health['health_status']}`** (`{health['metrics']['running_pods']}/{health['metrics']['total_pods']}` running)

| Pod Name | Namespace | Status | Restarts | Container State | Node |
|---|---|---|---|---|---|
{pod_rows_md}

**Diagnosis:**
{diag_lines}"""

    def _handle_general_query(self, ns: str) -> str:
        health = k8s_gateway.get_cluster_health_summary(ns)
        pods = k8s_gateway.get_pods(ns)
        rbac = k8s_gateway.get_rbac_capabilities(ns)
        scope = self._scope_label(ns)

        healthy_pods = [p for p in pods if p["total_restarts"] <= 5 and p["phase"] == "Running" and all(c.get("ready") for c in p["containers"])]
        unhealthy_pods = health.get("unhealthy_pods", [])
        healthy_md = "\n".join(
            f"   - `{p.get('namespace', 'default')}/{p['name']}`: Healthy" for p in healthy_pods[:5]
        ) or "   - None"
        attention_md = "\n".join(
            f"   - `{u.get('namespace', 'default')}/{u['name']}`: `{u['state']}`" for u in unhealthy_pods
        ) or "   - None (all monitored pods are healthy)"

        failing_pod = unhealthy_pods[0]["name"] if unhealthy_pods else (pods[0]["name"] if pods else "api-gateway")
        return f"""### 🤖 KubePilot Assistant

I inspected your Kubernetes workloads across {scope} (Gateway mode: **`{rbac['mode']}`**):

1. **Overall Status**: **`{health['health_status']}`** (`{health['metrics']['running_pods']}/{health['metrics']['total_pods']}` running, `{health['metrics']['total_warning_events']}` warning events)
2. **Healthy Workloads**:
{healthy_md}
3. **Attention Required**:
{attention_md}

You can ask in plain English, paste error logs to diagnose, or ask me to restart/scale workloads (subject to RBAC permissions):
- *"Why is {failing_pod} crashing?"*
- *"Restart {failing_pod}"*
- *"Scale api-gateway to 3 replicas"*
- *"Check my RBAC permissions"*"""

    @staticmethod
    def _format_execution_result(action: Dict[str, Any], result: Dict[str, Any]) -> str:
        if result.get("success"):
            return f"""### ✅ Action Executed Successfully

- **Action**: `{action.get('action_type')}`
- **Target**: `{result.get('target')}`
- **Result**: {result.get('message')}"""

        if result.get("write_mode_disabled"):
            return f"""### 🔒 Read-Only Mode Active

- **Action**: `{action.get('action_type')}`
- **Target**: `{action.get('namespace')}/{action.get('target')}`
- **Error**: {result.get('error')}"""

        if result.get("rbac_denied"):
            return f"""### 🔒 Action Denied by Kubernetes RBAC

- **Action**: `{action.get('action_type')}`
- **Target**: `{action.get('namespace')}/{action.get('target')}`
- **Error**: {result.get('error')}

Grant the required RBAC permission on the ServiceAccount attached to KubePilot to allow this operation."""

        return f"""### ❌ Action Failed

- **Action**: `{action.get('action_type')}`
- **Target**: `{action.get('namespace')}/{action.get('target')}`
- **Error**: {result.get('error', 'Unknown error')}"""


# Global agent instance
parlant_agent = ParlantK8sAgent()
