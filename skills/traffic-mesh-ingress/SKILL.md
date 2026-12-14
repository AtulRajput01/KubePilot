---
name: kubepilot-traffic-mesh-ingress
description: Diagnose HTTP 502/503/504 errors, DNS issues, Kubernetes Ingress, Gateway API (HTTPRoute/Gateway), and Istio (VirtualService) routing.
always_on: false
priority: 88
triggers:
  - ingress
  - gateway
  - httproute
  - virtualservice
  - istio
  - envoy
  - route
  - routing
  - service
  - svc
  - dns
  - network
  - 502
  - 503
  - 504
  - timeout
  - unreachable
recommended_tools:
  - get_services
  - get_ingresses
  - get_gateway_routes
  - get_pods
  - get_configs
---

# KubePilot Ingress, Gateway API & Service Mesh Skill

Follow this trace order from external entrypoint down to the container port whenever diagnosing traffic or routing issues:

1. **Entrypoint Layer**: Call `get_ingresses` and `get_gateway_routes` (`Gateway`, `HTTPRoute`, `IstioGateway`, `VirtualService`) to verify hosts, paths, parent gateways, and target backend service names/ports.
2. **Service & Port Alignment**: Call `get_services` (and `get_configs(resource_type="service", ...)` if needed) to confirm `ClusterIP`/`LoadBalancer` type, `port` → `targetPort`, and pod label selectors.
3. **Endpoint Readiness & Sidecars**: Call `get_pods` to verify backend pods are `Running` and `ready=True`. If an Istio/Envoy sidecar container exists, inspect its logs (`get_pod_logs(..., container="istio-proxy")`) for upstream connection errors (`UF`, `NR`, `UO`, `503`).
4. **Report Exact Hop Failing**: Clearly indicate which hop breaks (Ingress/HTTPRoute mismatch, Service selector/targetPort mismatch, or zero ready backend pods).
