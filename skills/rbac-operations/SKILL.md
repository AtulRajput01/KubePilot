---
name: kubepilot-rbac-operations
description: Enforce read-only safety, pre-change impact/rollback explanation, runtime SelfSubjectAccessReview checks, and confirmation-gated Kubernetes operations.
always_on: false
priority: 92
triggers:
  - rbac
  - permission
  - permissions
  - role
  - clusterrole
  - serviceaccount
  - restart
  - rollout
  - undo
  - rollback
  - scale
  - replicas
  - image
  - delete
recommended_tools:
  - get_pods
  - get_all_deployments
  - propose_k8s_action
---

# KubePilot Cloud / Cluster Approval & RBAC Operations

1. **Read-Only vs Live Mutation Boundary**:
   - Read-only diagnostics (`get_*`) may proceed freely.
   - Before modifying live Kubernetes/cloud resources (`restart_pod`, `rollout_restart_deployment`, `rollout_undo_deployment`, `scale_deployment`, `update_deployment_image`), resolve the exact target via `get_pods` / `get_all_deployments` first.
2. **Explain Impact Before Confirmation**:
   - Clearly state the **target** (`namespace/resource`), **action**, **expected impact**, **risks** (e.g., temporary pod eviction or capacity change), **rollback path** (`rollout_undo_deployment` / scaling back), and **reason**—then wait for explicit approval via the confirmation modal / `"yes"`.
3. **Runtime RBAC Gate (`SelfSubjectAccessReview`)**:
   - If UI `Write Mode` is `DISABLED`, instruct the user to enable `Write Mode` first.
   - When `Write Mode` is `ENABLED`, call `propose_k8s_action` so `K8sGateway.check_rbac_permission()` verifies `kubepilot-sa`. If denied, cite the missing `verb`, `group`, `resource`, and `namespace` from `access/clusterrole-write.yaml`.
