---
name: kubepilot-k8s-troubleshooting
description: Systematic root-cause correlation for crashing, pending, slow, or unhealthy Kubernetes pods, containers, and nodes.
always_on: false
priority: 95
triggers:
  - crash
  - crashloopbackoff
  - oom
  - oomkilled
  - imagepullbackoff
  - errimagepull
  - pending
  - failed
  - failing
  - error
  - exception
  - traceback
  - restart
  - restarts
  - logs
  - troubleshoot
  - diagnose
  - debug
  - unhealthy
  - probe
recommended_tools:
  - get_cluster_health_summary
  - get_pods
  - get_pod_logs
  - get_events
  - get_configs
  - get_pod_metrics
  - get_nodes
  - get_secrets_overview
---

# KubePilot Root-Cause Troubleshooting Playbook

When investigating any failing workload, pasted stack trace, or health symptom:

1. **Identify Exact Workload**: Call `get_pods` (or `get_cluster_health_summary`) to confirm exact `namespace/pod_name`, container names, readiness, and restart counts.
2. **Correlate Logs (Current + Previous)**:
   - Always call `get_pod_logs(pod_name, namespace, previous=False)` AND, if `total_restarts > 0` or `CrashLoopBackOff`, **also** call `get_pod_logs(pod_name, namespace, previous=True)` to capture the exit stack trace before restart.
   - For multi-container pods (e.g., `istio-proxy` / `envoy` sidecars), inspect both app and sidecar containers before attributing failure.
3. **Pattern-Specific Evidence Checks**:
   - `CrashLoopBackOff` / missing env / `KeyError` → inspect `get_configs` and `get_secrets_overview` (verify referenced key names exist, never expose values).
   - `OOMKilled` / exit code `137` → inspect `get_configs` (`resources.limits.memory`) + `get_pod_metrics`.
   - `Pending` / `FailedScheduling` → inspect `get_events`, `get_nodes` (pressure/allocatable capacity), and `get_pvcs`.
   - `ImagePullBackOff` → inspect `get_all_deployments` (exact image tag) and `get_events`.
4. **Synthesize Plain-English Diagnosis**: State (a) failing resource, (b) verbatim error evidence, (c) root cause, and (d) concrete remediation command or action.
