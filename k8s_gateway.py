import os
import copy
import logging
from typing import Dict, List, Any, Optional
from datetime import datetime, timezone

try:
    from kubernetes import client, config
    from kubernetes.client.rest import ApiException
    HAS_K8S_SDK = True
except ImportError:
    HAS_K8S_SDK = False
    ApiException = Exception

logger = logging.getLogger("kubepilot.k8s_gateway")


class K8sGateway:
    """
    RBAC-Aware Kubernetes Gateway.
    Provides read-only inspection across pods, logs, events, nodes, services, ingresses,
    secrets metadata, and configs, plus RBAC-gated remediation actions verified at runtime
    via SelfSubjectAccessReview. Falls back to stateful generic mock mode locally.
    """

    ACTION_SPECS = {
        "restart_pod": {"verb": "delete", "group": "", "resource": "pods"},
        "rollout_restart_deployment": {"verb": "patch", "group": "apps", "resource": "deployments"},
        "rollout_undo_deployment": {"verb": "patch", "group": "apps", "resource": "deployments"},
        "scale_deployment": {"verb": "patch", "group": "apps", "resource": "deployments", "subresource": "scale"},
        "update_deployment_image": {"verb": "patch", "group": "apps", "resource": "deployments"},
    }

    def __init__(self, in_cluster: bool = True, default_namespace: Optional[str] = None):
        self.default_namespace = default_namespace or os.getenv("DEFAULT_NAMESPACE", "all")
        self.allow_actions = os.getenv("KUBEPILOT_ALLOW_ACTIONS", "true").lower() == "true"
        self.mock_rbac_actions_enabled = os.getenv("KUBEPILOT_MOCK_RBAC_ACTIONS", "true").lower() == "true"
        self.k8s_available = False
        self._mock_state = self._build_initial_mock_state()
        self._init_k8s_client(in_cluster)

    def _init_k8s_client(self, in_cluster: bool):
        if not HAS_K8S_SDK:
            logger.warning("Kubernetes Python SDK not installed. Operating in generic mock mode.")
            return

        try:
            if in_cluster:
                try:
                    config.load_incluster_config()
                    self.k8s_available = True
                    logger.info("Loaded in-cluster Kubernetes configuration.")
                except Exception:
                    config.load_kube_config()
                    self.k8s_available = True
                    logger.info("Loaded local kubeconfig file.")
            else:
                config.load_kube_config()
                self.k8s_available = True
                logger.info("Loaded local kubeconfig configuration.")
        except Exception as e:
            logger.warning(f"Could not initialize Kubernetes client: {e}. Falling back to generic mock state.")
            self.k8s_available = False

        if self.k8s_available:
            self.core_v1 = client.CoreV1Api()
            self.apps_v1 = client.AppsV1Api()
            self.networking_v1 = client.NetworkingV1Api()
            self.auth_v1 = client.AuthorizationV1Api()
            self.custom_api = client.CustomObjectsApi()

    @staticmethod
    def _is_all_namespaces(namespace: Optional[str]) -> bool:
        return not namespace or namespace.strip().lower() in {"all", "*", "cluster"}

    def _resolve_pod_namespace(self, pod_name: str, namespace: Optional[str]) -> str:
        ns = namespace or self.default_namespace
        if not self._is_all_namespaces(ns):
            return ns
        for pod in self.get_pods("all"):
            if pod["name"] == pod_name:
                return pod["namespace"]
        return "default"

    def _resolve_resource_namespace(self, rtype: str, resource_name: str, namespace: Optional[str]) -> str:
        ns = namespace or self.default_namespace
        if not self._is_all_namespaces(ns):
            return ns

        if rtype in ["deployment", "deployments"]:
            for d in self.get_all_deployments("all"):
                if d["name"] == resource_name:
                    return d["namespace"]
        elif rtype in ["service", "services", "svc"]:
            for s in self.get_services("all"):
                if s["name"] == resource_name:
                    return s["namespace"]
        return "default"

    # ------------------------------------------------------------------
    # Read-Only Inspection Methods
    # ------------------------------------------------------------------
    def get_namespaces(self) -> List[str]:
        if not self.k8s_available:
            return ["app-gateway", "app-services", "app-data", "kubepilot"]
        try:
            ns_list = self.core_v1.list_namespace()
            return sorted(ns.metadata.name for ns in ns_list.items if ns.metadata and ns.metadata.name)
        except Exception as e:
            logger.error(f"Error listing namespaces: {e}")
            return ["default"]

    def get_nodes(self) -> List[Dict[str, Any]]:
        if not self.k8s_available:
            return copy.deepcopy(self._mock_state["nodes"])
        try:
            node_list = self.core_v1.list_node()
            nodes = []
            for n in node_list.items:
                conditions = {}
                for cond in (n.status.conditions or []):
                    conditions[cond.type] = cond.status
                labels = n.metadata.labels or {}
                roles = [k.replace("node-role.kubernetes.io/", "") for k in labels if k.startswith("node-role.kubernetes.io/")]
                nodes.append({
                    "name": n.metadata.name,
                    "ready": conditions.get("Ready") == "True",
                    "roles": roles or ["worker"],
                    "kubelet_version": n.status.node_info.kubelet_version if n.status.node_info else "unknown",
                    "capacity": n.status.capacity or {},
                    "allocatable": n.status.allocatable or {},
                    "conditions": conditions,
                })
            return nodes
        except Exception as e:
            logger.error(f"Error listing nodes: {e}")
            return copy.deepcopy(self._mock_state["nodes"])

    def get_pods(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["pods"]), ns)

        try:
            if self._is_all_namespaces(ns):
                pod_list = self.core_v1.list_pod_for_all_namespaces()
            else:
                pod_list = self.core_v1.list_namespaced_pod(namespace=ns)

            pods = []
            for pod in pod_list.items:
                containers = []
                total_restarts = 0
                if pod.status.container_statuses:
                    for cs in pod.status.container_statuses:
                        restarts = cs.restart_count or 0
                        total_restarts += restarts
                        state_str = "running"
                        if cs.state.waiting:
                            state_str = f"waiting ({cs.state.waiting.reason})"
                        elif cs.state.terminated:
                            state_str = f"terminated ({cs.state.terminated.reason})"

                        containers.append({
                            "name": cs.name,
                            "ready": cs.ready,
                            "restart_count": restarts,
                            "state": state_str,
                            "image": cs.image
                        })

                pods.append({
                    "name": pod.metadata.name,
                    "namespace": pod.metadata.namespace,
                    "phase": pod.status.phase,
                    "pod_ip": pod.status.pod_ip,
                    "node_name": pod.spec.node_name,
                    "start_time": str(pod.status.start_time) if pod.status.start_time else None,
                    "total_restarts": total_restarts,
                    "containers": containers,
                    "labels": pod.metadata.labels or {}
                })
            return pods
        except Exception as e:
            logger.error(f"Error fetching pods: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["pods"]), ns)

    def get_pod_logs(
        self,
        pod_name: str,
        namespace: Optional[str] = None,
        container: Optional[str] = None,
        tail_lines: int = 150,
        previous: bool = False
    ) -> Dict[str, Any]:
        resolved_ns = self._resolve_pod_namespace(pod_name, namespace)
        if not self.k8s_available:
            return self._mock_logs(pod_name, resolved_ns, container, tail_lines, previous=previous)

        try:
            kwargs = {
                "name": pod_name,
                "namespace": resolved_ns,
                "tail_lines": tail_lines,
                "timestamps": True,
                "previous": previous,
            }
            if container:
                kwargs["container"] = container

            log_text = self.core_v1.read_namespaced_pod_log(**kwargs)
            previous_logs = None
            if not previous:
                try:
                    prev_kwargs = dict(kwargs, previous=True, tail_lines=min(tail_lines, 60))
                    previous_logs = self.core_v1.read_namespaced_pod_log(**prev_kwargs)
                except Exception:
                    previous_logs = None

            return {
                "pod_name": pod_name,
                "namespace": resolved_ns,
                "container": container,
                "tail_lines": tail_lines,
                "previous": previous,
                "logs": log_text,
                "previous_logs": previous_logs,
            }
        except Exception as e:
            logger.error(f"Error reading pod logs for {pod_name} in {resolved_ns}: {e}")
            return self._mock_logs(pod_name, resolved_ns, container, tail_lines, previous=previous, error=str(e))

    def get_metrics(self, namespace: Optional[str] = None) -> Dict[str, Any]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            pods = self.get_pods(ns)
            return {
                "metrics_available": True,
                "source": "mock",
                "pods": [
                    {
                        "name": p["name"],
                        "namespace": p["namespace"],
                        "containers": [
                            {"name": c["name"], "cpu": "35m", "memory": "128Mi"}
                            for c in p.get("containers", [])
                        ],
                    }
                    for p in pods
                ],
            }

        try:
            if self._is_all_namespaces(ns):
                data = self.custom_api.list_cluster_custom_object("metrics.k8s.io", "v1beta1", "pods")
            else:
                data = self.custom_api.list_namespaced_custom_object("metrics.k8s.io", "v1beta1", ns, "pods")
            items = data.get("items", [])
            return {
                "metrics_available": True,
                "source": "metrics.k8s.io",
                "pods": [
                    {
                        "name": it["metadata"]["name"],
                        "namespace": it["metadata"]["namespace"],
                        "containers": [
                            {"name": c["name"], "cpu": c["usage"].get("cpu"), "memory": c["usage"].get("memory")}
                            for c in it.get("containers", [])
                        ],
                    }
                    for it in items
                ],
            }
        except Exception as e:
            return {"metrics_available": False, "error": f"metrics.k8s.io unavailable: {e}", "pods": []}

    def get_pvcs(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return []
        try:
            if self._is_all_namespaces(ns):
                pvc_list = self.core_v1.list_persistent_volume_claim_for_all_namespaces()
            else:
                pvc_list = self.core_v1.list_namespaced_persistent_volume_claim(namespace=ns)
            return [
                {
                    "name": p.metadata.name,
                    "namespace": p.metadata.namespace,
                    "phase": p.status.phase if p.status else "Unknown",
                    "storage_class": p.spec.storage_class_name,
                    "capacity": (p.status.capacity or {}).get("storage") if p.status else None,
                }
                for p in pvc_list.items
            ]
        except Exception as e:
            logger.error(f"Error listing PVCs: {e}")
            return []

    def get_events(self, namespace: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["events"]), ns)[:limit]

        try:
            if self._is_all_namespaces(ns):
                event_list = self.core_v1.list_event_for_all_namespaces()
            else:
                event_list = self.core_v1.list_namespaced_event(namespace=ns)

            events = []
            sorted_events = sorted(
                event_list.items,
                key=lambda x: x.last_timestamp or x.event_time or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True
            )
            for event in sorted_events[:limit]:
                events.append({
                    "reason": event.reason,
                    "message": event.message,
                    "type": event.type,
                    "namespace": event.involved_object.namespace or event.metadata.namespace,
                    "object_kind": event.involved_object.kind,
                    "object_name": event.involved_object.name,
                    "count": event.count or 1,
                    "last_timestamp": str(event.last_timestamp or event.event_time or "")
                })
            return events
        except Exception as e:
            logger.error(f"Error fetching events: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["events"]), ns)[:limit]

    def get_configs(self, resource_type: str, resource_name: str, namespace: Optional[str] = None) -> Dict[str, Any]:
        rtype = resource_type.lower()
        ns = self._resolve_resource_namespace(rtype, resource_name, namespace)
        if not self.k8s_available:
            return self._mock_config(resource_type, resource_name, ns)

        try:
            if rtype in ["deployment", "deployments"]:
                obj = self.apps_v1.read_namespaced_deployment(name=resource_name, namespace=ns)
            elif rtype in ["configmap", "configmaps", "cm"]:
                obj = self.core_v1.read_namespaced_config_map(name=resource_name, namespace=ns)
            elif rtype in ["service", "services", "svc"]:
                obj = self.core_v1.read_namespaced_service(name=resource_name, namespace=ns)
            elif rtype in ["statefulset", "statefulsets", "sts"]:
                obj = self.apps_v1.read_namespaced_stateful_set(name=resource_name, namespace=ns)
            else:
                return {"error": f"Unsupported resource type '{resource_type}'"}

            data = client.ApiClient().sanitize_for_serialization(obj)
            return {
                "resource_type": resource_type,
                "name": resource_name,
                "namespace": ns,
                "spec": data.get("spec", {}),
                "data": data.get("data", {}) if rtype in ["configmap", "cm"] else {}
            }
        except Exception as e:
            logger.error(f"Error fetching config for {resource_type}/{resource_name} in {ns}: {e}")
            return self._mock_config(resource_type, resource_name, ns, error=str(e))

    def get_cluster_health_summary(self, namespace: Optional[str] = None) -> Dict[str, Any]:
        ns = namespace or self.default_namespace
        pods = self.get_pods(ns)
        events = self.get_events(ns, limit=100)

        total_pods = len(pods)
        running_pods = sum(1 for p in pods if p["phase"] == "Running")
        pending_pods = sum(1 for p in pods if p["phase"] == "Pending")
        failed_pods = sum(1 for p in pods if p["phase"] in ["Failed", "Unknown"])

        crashloop_pods = []
        high_restart_pods = []
        for p in pods:
            if p["total_restarts"] > 5:
                high_restart_pods.append({
                    "name": p["name"],
                    "namespace": p["namespace"],
                    "restarts": p["total_restarts"]
                })
            for c in p["containers"]:
                if any(flag in c["state"] for flag in ("CrashLoopBackOff", "OOMKilled", "Error", "ImagePullBackOff", "ErrImagePull")):
                    crashloop_pods.append({
                        "name": p["name"],
                        "namespace": p["namespace"],
                        "container": c["name"],
                        "state": c["state"]
                    })

        warning_events = [e for e in events if e["type"] == "Warning"]

        health_status = "HEALTHY"
        if len(crashloop_pods) > 0 or failed_pods > 0:
            health_status = "CRITICAL"
        elif pending_pods > 0 or len(high_restart_pods) > 0:
            health_status = "DEGRADED"

        return {
            "health_status": health_status,
            "namespace": ns,
            "metrics": {
                "total_pods": total_pods,
                "running_pods": running_pods,
                "pending_pods": pending_pods,
                "failed_pods": failed_pods,
                "total_warning_events": len(warning_events),
            },
            "unhealthy_pods": crashloop_pods,
            "high_restart_pods": high_restart_pods,
            "recent_warnings": warning_events[:5]
        }

    def get_all_deployments(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["deployments"]), ns)
        try:
            if self._is_all_namespaces(ns):
                deploy_list = self.apps_v1.list_deployment_for_all_namespaces()
            else:
                deploy_list = self.apps_v1.list_namespaced_deployment(namespace=ns)

            results = []
            for d in deploy_list.items:
                results.append({
                    "name": d.metadata.name,
                    "namespace": d.metadata.namespace,
                    "replicas_desired": d.spec.replicas or 0,
                    "replicas_ready": d.status.ready_replicas or 0,
                    "replicas_updated": d.status.updated_replicas or 0,
                    "image": d.spec.template.spec.containers[0].image if d.spec.template.spec.containers else "N/A",
                    "strategy": d.spec.strategy.type if d.spec.strategy else "RollingUpdate",
                    "creation_timestamp": str(d.metadata.creation_timestamp) if d.metadata.creation_timestamp else None
                })
            return results
        except Exception as e:
            logger.error(f"Error listing deployments: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["deployments"]), ns)

    def get_secrets_overview(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["secrets"]), ns)
        try:
            if self._is_all_namespaces(ns):
                sec_list = self.core_v1.list_secret_for_all_namespaces()
            else:
                sec_list = self.core_v1.list_namespaced_secret(namespace=ns)

            results = []
            for s in sec_list.items:
                keys = list((s.data or {}).keys())
                results.append({
                    "name": s.metadata.name,
                    "namespace": s.metadata.namespace,
                    "type": s.type,
                    "key_count": len(keys),
                    "keys": keys,
                    "creation_timestamp": str(s.metadata.creation_timestamp) if s.metadata.creation_timestamp else None
                })
            return results
        except Exception as e:
            logger.error(f"Error listing secrets: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["secrets"]), ns)

    def get_services(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["services"]), ns)
        try:
            if self._is_all_namespaces(ns):
                svc_list = self.core_v1.list_service_for_all_namespaces()
            else:
                svc_list = self.core_v1.list_namespaced_service(namespace=ns)

            results = []
            for s in svc_list.items:
                ports = [{"port": p.port, "target_port": p.target_port, "protocol": p.protocol} for p in s.spec.ports] if s.spec.ports else []
                results.append({
                    "name": s.metadata.name,
                    "namespace": s.metadata.namespace,
                    "type": s.spec.type,
                    "cluster_ip": s.spec.cluster_ip,
                    "ports": ports,
                    "selector": s.spec.selector or {}
                })
            return results
        except Exception as e:
            logger.error(f"Error listing services: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["services"]), ns)

    def get_ingresses(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state["ingresses"]), ns)
        try:
            if self._is_all_namespaces(ns):
                ing_list = self.networking_v1.list_ingress_for_all_namespaces()
            else:
                ing_list = self.networking_v1.list_namespaced_ingress(namespace=ns)

            results = []
            for ing in ing_list.items:
                hosts = []
                backends = []
                for rule in (ing.spec.rules or []):
                    if rule.host:
                        hosts.append(rule.host)
                    if rule.http and rule.http.paths:
                        for p in rule.http.paths:
                            svc = p.backend.service if p.backend else None
                            if svc:
                                port_val = svc.port.number if svc.port and svc.port.number else (svc.port.name if svc.port else "")
                                backends.append(f"{rule.host or '*'}{p.path or '/'} -> {svc.name}:{port_val}")
                results.append({
                    "name": ing.metadata.name,
                    "namespace": ing.metadata.namespace,
                    "ingress_class": ing.spec.ingress_class_name or "default",
                    "hosts": hosts,
                    "routes": backends
                })
            return results
        except Exception as e:
            logger.error(f"Error listing ingresses: {e}")
            return self._filter_by_ns(copy.deepcopy(self._mock_state["ingresses"]), ns)

    def _list_custom_objects(self, group: str, versions: List[str], plural: str, namespace: Optional[str]) -> List[Dict[str, Any]]:
        if not self.k8s_available:
            return []
        is_all = self._is_all_namespaces(namespace)
        for ver in versions:
            try:
                if is_all:
                    res = self.custom_api.list_cluster_custom_object(group=group, version=ver, plural=plural)
                else:
                    res = self.custom_api.list_namespaced_custom_object(
                        group=group, version=ver, namespace=namespace, plural=plural
                    )
                return res.get("items") or []
            except Exception:
                continue
        return []

    def get_gateway_routes(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        """Inspect Kubernetes Gateway API (Gateway, HTTPRoute) and Istio (Gateway, VirtualService) objects."""
        ns = namespace or self.default_namespace
        if not self.k8s_available:
            return self._filter_by_ns(copy.deepcopy(self._mock_state.get("gateway_routes", [])), ns)

        results: List[Dict[str, Any]] = []

        # 1. Kubernetes Gateway API (gateway.networking.k8s.io)
        for gw in self._list_custom_objects("gateway.networking.k8s.io", ["v1", "v1beta1"], "gateways", ns):
            meta = gw.get("metadata") or {}
            spec = gw.get("spec") or {}
            listeners = spec.get("listeners") or []
            hosts = sorted({l.get("hostname") or "*" for l in listeners})
            routes = [
                f"{l.get('hostname') or '*'}:{l.get('port', '')}/{l.get('protocol', 'HTTP')} -> GatewayClass:{spec.get('gatewayClassName', 'default')}"
                for l in listeners
            ]
            results.append({
                "kind": "Gateway",
                "api_group": "gateway.networking.k8s.io",
                "name": meta.get("name", ""),
                "namespace": meta.get("namespace", "default"),
                "ingress_class": spec.get("gatewayClassName", "gateway-api"),
                "hosts": hosts,
                "routes": routes,
                "gateways": [meta.get("name", "")],
            })

        for hr in self._list_custom_objects("gateway.networking.k8s.io", ["v1", "v1beta1"], "httproutes", ns):
            meta = hr.get("metadata") or {}
            spec = hr.get("spec") or {}
            hosts = list(spec.get("hostnames") or ["*"])
            parents = [p.get("name", "") for p in (spec.get("parentRefs") or []) if p.get("name")]
            routes: List[str] = []
            for rule in (spec.get("rules") or []):
                matches = rule.get("matches") or [{}]
                paths = [((m.get("path") or {}).get("value") or "/") for m in matches]
                for br in (rule.get("backendRefs") or []):
                    bname = br.get("name", "backend")
                    bport = br.get("port", "")
                    bns = br.get("namespace") or meta.get("namespace", "default")
                    svc_ref = f"{bns}/{bname}:{bport}" if bport else f"{bns}/{bname}"
                    for host in hosts[:4]:
                        for path in paths[:4]:
                            routes.append(f"{host}{path} -> {svc_ref}")
            results.append({
                "kind": "HTTPRoute",
                "api_group": "gateway.networking.k8s.io",
                "name": meta.get("name", ""),
                "namespace": meta.get("namespace", "default"),
                "ingress_class": f"parent:{','.join(parents) or 'gateway'}",
                "hosts": hosts,
                "routes": routes,
                "gateways": parents,
            })

        # 2. Istio Networking (networking.istio.io)
        for igw in self._list_custom_objects("networking.istio.io", ["v1", "v1beta1", "v1alpha3"], "gateways", ns):
            meta = igw.get("metadata") or {}
            spec = igw.get("spec") or {}
            hosts: List[str] = []
            routes = []
            for srv in (spec.get("servers") or []):
                srv_hosts = srv.get("hosts") or ["*"]
                hosts.extend(srv_hosts)
                port = srv.get("port") or {}
                for h in srv_hosts[:4]:
                    routes.append(f"{h}:{port.get('number', '')}/{port.get('protocol', 'HTTP')} -> IstioGateway:{meta.get('name', '')}")
            results.append({
                "kind": "IstioGateway",
                "api_group": "networking.istio.io",
                "name": meta.get("name", ""),
                "namespace": meta.get("namespace", "default"),
                "ingress_class": "istio",
                "hosts": sorted(set(hosts)) or ["*"],
                "routes": routes,
                "gateways": [meta.get("name", "")],
            })

        for vs in self._list_custom_objects("networking.istio.io", ["v1", "v1beta1", "v1alpha3"], "virtualservices", ns):
            meta = vs.get("metadata") or {}
            spec = vs.get("spec") or {}
            hosts = list(spec.get("hosts") or ["*"])
            gws = list(spec.get("gateways") or ["mesh"])
            routes = []
            for http_rule in (spec.get("http") or []):
                matches = http_rule.get("match") or [{}]
                paths = []
                for m in matches:
                    uri = m.get("uri") or {}
                    paths.append(uri.get("prefix") or uri.get("exact") or uri.get("regex") or "/")
                for dst_entry in (http_rule.get("route") or []):
                    dst = dst_entry.get("destination") or {}
                    dhost = dst.get("host", "backend")
                    dport = (dst.get("port") or {}).get("number", "")
                    target = f"{dhost}:{dport}" if dport else dhost
                    for host in hosts[:4]:
                        for path in paths[:4]:
                            routes.append(f"{host}{path} -> {target}")
            results.append({
                "kind": "VirtualService",
                "api_group": "networking.istio.io",
                "name": meta.get("name", ""),
                "namespace": meta.get("namespace", "default"),
                "ingress_class": f"istio ({','.join(gws)})",
                "hosts": hosts,
                "routes": routes,
                "gateways": gws,
            })

        return results

    # ------------------------------------------------------------------
    # RBAC Introspection & Gated Actions
    # ------------------------------------------------------------------
    def check_rbac_permission(
        self,
        verb: str,
        resource: str,
        group: str = "",
        namespace: Optional[str] = None,
        subresource: Optional[str] = None
    ) -> Dict[str, Any]:
        target_ns = None if self._is_all_namespaces(namespace) else namespace

        if not self.allow_actions and verb not in {"get", "list", "watch"}:
            return {
                "allowed": False,
                "verb": verb,
                "group": group,
                "resource": resource,
                "subresource": subresource,
                "namespace": target_ns or "cluster-wide",
                "reason": "KUBEPILOT_ALLOW_ACTIONS is disabled (read-only mode enforced by configuration)."
            }

        if not self.k8s_available:
            is_read = verb in {"get", "list", "watch"}
            allowed = is_read or self.mock_rbac_actions_enabled
            reason = (
                "Allowed by attached ServiceAccount permissions (mock mode)."
                if allowed
                else (
                    f"Attached ServiceAccount lacks RBAC permission `{verb}` on `{group or 'core'}/{resource}"
                    f"{'/' + subresource if subresource else ''}`."
                )
            )
            return {
                "allowed": allowed,
                "verb": verb,
                "group": group,
                "resource": resource,
                "subresource": subresource,
                "namespace": target_ns or "cluster-wide",
                "reason": reason
            }

        try:
            attrs = client.V1ResourceAttributes(
                namespace=target_ns,
                verb=verb,
                group=group,
                resource=resource,
                subresource=subresource,
            )
            review = client.V1SelfSubjectAccessReview(
                spec=client.V1SelfSubjectAccessReviewSpec(resource_attributes=attrs)
            )
            resp = self.auth_v1.create_self_subject_access_review(body=review)
            allowed = bool(resp.status and resp.status.allowed)
            reason = (resp.status.reason if resp.status and resp.status.reason else None) or (
                "RBAC SelfSubjectAccessReview allowed."
                if allowed
                else f"RBAC denied `{verb}` on `{group or 'core'}/{resource}` in `{target_ns or 'cluster-wide'}`."
            )
            return {
                "allowed": allowed,
                "verb": verb,
                "group": group,
                "resource": resource,
                "subresource": subresource,
                "namespace": target_ns or "cluster-wide",
                "reason": reason
            }
        except Exception as e:
            logger.error(f"SelfSubjectAccessReview failed: {e}")
            return {
                "allowed": False,
                "verb": verb,
                "group": group,
                "resource": resource,
                "subresource": subresource,
                "namespace": target_ns or "cluster-wide",
                "reason": f"RBAC check failed: {e}"
            }

    def get_rbac_capabilities(self, namespace: Optional[str] = None) -> Dict[str, Any]:
        ns = namespace or self.default_namespace
        checks = {
            "read_pods": self.check_rbac_permission("list", "pods", "", ns),
            "read_logs": self.check_rbac_permission("get", "pods", "", ns, subresource="log"),
            "restart_pod": self.check_rbac_permission("delete", "pods", "", ns),
            "patch_deployment": self.check_rbac_permission("patch", "deployments", "apps", ns),
            "scale_deployment": self.check_rbac_permission("patch", "deployments", "apps", ns, subresource="scale"),
        }
        can_mutate = any(
            checks[k]["allowed"] for k in ("restart_pod", "patch_deployment", "scale_deployment")
        )
        return {
            "mode": "operator" if (self.allow_actions and can_mutate) else "read-only",
            "allow_actions_config": self.allow_actions,
            "k8s_connected": self.k8s_available,
            "namespace": ns,
            "permissions": checks,
        }

    def check_action_permission(self, action_type: str, namespace: Optional[str] = None) -> Dict[str, Any]:
        spec = self.ACTION_SPECS.get(action_type)
        if not spec:
            return {"allowed": False, "reason": f"Unsupported action type: {action_type}"}
        return self.check_rbac_permission(
            verb=spec["verb"],
            resource=spec["resource"],
            group=spec.get("group", ""),
            namespace=namespace,
            subresource=spec.get("subresource"),
        )

    def execute_action(self, action: Dict[str, Any], write_mode: bool = False) -> Dict[str, Any]:
        if not write_mode:
            return {
                "success": False,
                "write_mode_disabled": True,
                "error": "Write Mode is disabled (Read-Only). Enable Write Mode in the top-right to perform write or delete operations."
            }

        action_type = action.get("action_type", "")
        target = action.get("target", "")
        ns = action.get("namespace") or self.default_namespace
        params = action.get("params") or {}

        if action_type == "restart_pod":
            return self.restart_pod(pod_name=target, namespace=ns)
        if action_type == "rollout_restart_deployment":
            return self.rollout_restart_deployment(deployment_name=target, namespace=ns)
        if action_type == "rollout_undo_deployment":
            return self.rollout_undo_deployment(deployment_name=target, namespace=ns)
        if action_type == "scale_deployment":
            replicas = int(params.get("replicas", 1))
            return self.scale_deployment(deployment_name=target, replicas=replicas, namespace=ns)
        if action_type == "update_deployment_image":
            image = params.get("image", "")
            container = params.get("container")
            return self.update_deployment_image(
                deployment_name=target,
                image=image,
                container_name=container,
                namespace=ns
            )
        return {"success": False, "error": f"Unknown action type '{action_type}'"}

    def rollout_undo_deployment(self, deployment_name: str, namespace: Optional[str] = None) -> Dict[str, Any]:
        resolved_ns = self._resolve_resource_namespace("deployment", deployment_name, namespace)
        perm = self.check_action_permission("rollout_undo_deployment", resolved_ns)
        if not perm["allowed"]:
            return {"success": False, "rbac_denied": True, "error": perm["reason"], "permission": perm}

        if not self.k8s_available:
            for d in self._mock_state["deployments"]:
                if d["name"] == deployment_name and d["namespace"] == resolved_ns:
                    d["replicas_ready"] = d["replicas_desired"]
                    return {
                        "success": True,
                        "action": "rollout_undo_deployment",
                        "target": f"{resolved_ns}/{deployment_name}",
                        "message": f"Rolled back deployment `{resolved_ns}/{deployment_name}` to previous revision (mock cluster)."
                    }
            return {"success": False, "error": f"Deployment `{resolved_ns}/{deployment_name}` not found."}

        try:
            dep = self.apps_v1.read_namespaced_deployment(name=deployment_name, namespace=resolved_ns)
            selector = dep.spec.selector.match_labels or {}
            label_sel = ",".join(f"{k}={v}" for k, v in selector.items())
            rs_list = self.apps_v1.list_namespaced_replica_set(namespace=resolved_ns, label_selector=label_sel).items
            owned = []
            for rs in rs_list:
                owners = rs.metadata.owner_references or []
                if any(o.kind == "Deployment" and o.name == deployment_name for o in owners):
                    rev = int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "0"))
                    owned.append((rev, rs))
            owned.sort(key=lambda x: x[0], reverse=True)
            if len(owned) < 2:
                return {"success": False, "error": f"No previous ReplicaSet revision found for `{resolved_ns}/{deployment_name}`."}

            prev_rev, prev_rs = owned[1]
            prev_containers = prev_rs.spec.template.spec.containers or []
            patch_containers = [{"name": c.name, "image": c.image} for c in prev_containers]
            self.apps_v1.patch_namespaced_deployment(
                name=deployment_name,
                namespace=resolved_ns,
                body={"spec": {"template": {"spec": {"containers": patch_containers}}}},
            )
            return {
                "success": True,
                "action": "rollout_undo_deployment",
                "target": f"{resolved_ns}/{deployment_name}",
                "message": f"Rolled back `{resolved_ns}/{deployment_name}` to revision {prev_rev} container image(s)."
            }
        except ApiException as e:
            return {"success": False, "rbac_denied": e.status == 403, "error": f"Kubernetes API error ({e.status}): {e.reason}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def restart_pod(self, pod_name: str, namespace: Optional[str] = None) -> Dict[str, Any]:
        resolved_ns = self._resolve_pod_namespace(pod_name, namespace)
        perm = self.check_action_permission("restart_pod", resolved_ns)
        if not perm["allowed"]:
            return {"success": False, "rbac_denied": True, "error": perm["reason"], "permission": perm}

        if not self.k8s_available:
            for p in self._mock_state["pods"]:
                if p["name"] == pod_name and p["namespace"] == resolved_ns:
                    p["total_restarts"] = 0
                    p["phase"] = "Running"
                    p["start_time"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    for c in p["containers"]:
                        c["restart_count"] = 0
                        c["ready"] = True
                        c["state"] = "running"
                    return {
                        "success": True,
                        "action": "restart_pod",
                        "target": f"{resolved_ns}/{pod_name}",
                        "message": f"Pod `{resolved_ns}/{pod_name}` deleted and recreated cleanly (mock cluster)."
                    }
            return {"success": False, "error": f"Pod `{resolved_ns}/{pod_name}` not found."}

        try:
            self.core_v1.delete_namespaced_pod(name=pod_name, namespace=resolved_ns)
            return {
                "success": True,
                "action": "restart_pod",
                "target": f"{resolved_ns}/{pod_name}",
                "message": f"Pod `{resolved_ns}/{pod_name}` deleted; its controller will recreate a fresh pod."
            }
        except ApiException as e:
            return {"success": False, "rbac_denied": e.status == 403, "error": f"Kubernetes API error ({e.status}): {e.reason}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def rollout_restart_deployment(self, deployment_name: str, namespace: Optional[str] = None) -> Dict[str, Any]:
        resolved_ns = self._resolve_resource_namespace("deployment", deployment_name, namespace)
        perm = self.check_action_permission("rollout_restart_deployment", resolved_ns)
        if not perm["allowed"]:
            return {"success": False, "rbac_denied": True, "error": perm["reason"], "permission": perm}

        restarted_at = datetime.now(timezone.utc).isoformat()
        if not self.k8s_available:
            for d in self._mock_state["deployments"]:
                if d["name"] == deployment_name and d["namespace"] == resolved_ns:
                    d["replicas_ready"] = d["replicas_desired"]
                    for p in self._mock_state["pods"]:
                        if p.get("labels", {}).get("app") == deployment_name and p["namespace"] == resolved_ns:
                            p["total_restarts"] = 0
                            for c in p["containers"]:
                                c["restart_count"] = 0
                                c["ready"] = True
                                c["state"] = "running"
                    return {
                        "success": True,
                        "action": "rollout_restart_deployment",
                        "target": f"{resolved_ns}/{deployment_name}",
                        "restarted_at": restarted_at,
                        "message": f"Rollout restart triggered for deployment `{resolved_ns}/{deployment_name}` (mock cluster)."
                    }
            return {"success": False, "error": f"Deployment `{resolved_ns}/{deployment_name}` not found."}

        try:
            patch_body = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": restarted_at
                            }
                        }
                    }
                }
            }
            self.apps_v1.patch_namespaced_deployment(name=deployment_name, namespace=resolved_ns, body=patch_body)
            return {
                "success": True,
                "action": "rollout_restart_deployment",
                "target": f"{resolved_ns}/{deployment_name}",
                "restarted_at": restarted_at,
                "message": f"Rollout restart triggered for deployment `{resolved_ns}/{deployment_name}`."
            }
        except ApiException as e:
            return {"success": False, "rbac_denied": e.status == 403, "error": f"Kubernetes API error ({e.status}): {e.reason}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def scale_deployment(self, deployment_name: str, replicas: int, namespace: Optional[str] = None) -> Dict[str, Any]:
        if replicas < 0 or replicas > 50:
            return {"success": False, "error": "Replica count must be between 0 and 50."}

        resolved_ns = self._resolve_resource_namespace("deployment", deployment_name, namespace)
        perm = self.check_action_permission("scale_deployment", resolved_ns)
        if not perm["allowed"]:
            return {"success": False, "rbac_denied": True, "error": perm["reason"], "permission": perm}

        if not self.k8s_available:
            for d in self._mock_state["deployments"]:
                if d["name"] == deployment_name and d["namespace"] == resolved_ns:
                    prev = d["replicas_desired"]
                    d["replicas_desired"] = replicas
                    d["replicas_ready"] = replicas
                    d["replicas_updated"] = replicas
                    return {
                        "success": True,
                        "action": "scale_deployment",
                        "target": f"{resolved_ns}/{deployment_name}",
                        "message": f"Scaled deployment `{resolved_ns}/{deployment_name}` from {prev} to {replicas} replica(s) (mock cluster)."
                    }
            return {"success": False, "error": f"Deployment `{resolved_ns}/{deployment_name}` not found."}

        try:
            patch_body = {"spec": {"replicas": replicas}}
            self.apps_v1.patch_namespaced_deployment_scale(name=deployment_name, namespace=resolved_ns, body=patch_body)
            return {
                "success": True,
                "action": "scale_deployment",
                "target": f"{resolved_ns}/{deployment_name}",
                "message": f"Scaled deployment `{resolved_ns}/{deployment_name}` to {replicas} replica(s)."
            }
        except ApiException as e:
            return {"success": False, "rbac_denied": e.status == 403, "error": f"Kubernetes API error ({e.status}): {e.reason}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def update_deployment_image(
        self,
        deployment_name: str,
        image: str,
        container_name: Optional[str] = None,
        namespace: Optional[str] = None
    ) -> Dict[str, Any]:
        if not image:
            return {"success": False, "error": "Target container image cannot be empty."}

        resolved_ns = self._resolve_resource_namespace("deployment", deployment_name, namespace)
        perm = self.check_action_permission("update_deployment_image", resolved_ns)
        if not perm["allowed"]:
            return {"success": False, "rbac_denied": True, "error": perm["reason"], "permission": perm}

        if not self.k8s_available:
            for d in self._mock_state["deployments"]:
                if d["name"] == deployment_name and d["namespace"] == resolved_ns:
                    old_img = d["image"]
                    d["image"] = image
                    return {
                        "success": True,
                        "action": "update_deployment_image",
                        "target": f"{resolved_ns}/{deployment_name}",
                        "message": f"Updated `{resolved_ns}/{deployment_name}` image from `{old_img}` to `{image}` (mock cluster)."
                    }
            return {"success": False, "error": f"Deployment `{resolved_ns}/{deployment_name}` not found."}

        try:
            dep = self.apps_v1.read_namespaced_deployment(name=deployment_name, namespace=resolved_ns)
            containers = dep.spec.template.spec.containers or []
            if not containers:
                return {"success": False, "error": f"Deployment `{resolved_ns}/{deployment_name}` has no containers."}
            target_container = container_name or containers[0].name
            patch_body = {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [{"name": target_container, "image": image}]
                        }
                    }
                }
            }
            self.apps_v1.patch_namespaced_deployment(name=deployment_name, namespace=resolved_ns, body=patch_body)
            return {
                "success": True,
                "action": "update_deployment_image",
                "target": f"{resolved_ns}/{deployment_name}",
                "message": f"Updated container `{target_container}` image on `{resolved_ns}/{deployment_name}` to `{image}`."
            }
        except ApiException as e:
            return {"success": False, "rbac_denied": e.status == 403, "error": f"Kubernetes API error ({e.status}): {e.reason}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Generic Mock State Helpers
    # ------------------------------------------------------------------
    def _filter_by_ns(self, items: List[Dict[str, Any]], ns: str) -> List[Dict[str, Any]]:
        if self._is_all_namespaces(ns):
            return items
        return [item for item in items if item.get("namespace") == ns]

    def _build_initial_mock_state(self) -> Dict[str, Any]:
        return {
            "nodes": [
                {
                    "name": "worker-node-01",
                    "ready": True,
                    "roles": ["worker"],
                    "kubelet_version": "v1.31.2",
                    "capacity": {"cpu": "4", "memory": "16Gi"},
                    "allocatable": {"cpu": "3900m", "memory": "15Gi"},
                    "conditions": {"Ready": "True", "MemoryPressure": "False", "DiskPressure": "False", "PIDPressure": "False"}
                },
                {
                    "name": "worker-node-02",
                    "ready": True,
                    "roles": ["worker"],
                    "kubelet_version": "v1.31.2",
                    "capacity": {"cpu": "4", "memory": "16Gi"},
                    "allocatable": {"cpu": "3900m", "memory": "15Gi"},
                    "conditions": {"Ready": "True", "MemoryPressure": "False", "DiskPressure": "False", "PIDPressure": "False"}
                },
                {
                    "name": "worker-node-03",
                    "ready": True,
                    "roles": ["worker"],
                    "kubelet_version": "v1.31.2",
                    "capacity": {"cpu": "4", "memory": "16Gi"},
                    "allocatable": {"cpu": "3900m", "memory": "15Gi"},
                    "conditions": {"Ready": "True", "MemoryPressure": "False", "DiskPressure": "False", "PIDPressure": "False"}
                },
            ],
            "deployments": [
                {"name": "api-gateway", "namespace": "app-gateway", "replicas_desired": 2, "replicas_ready": 2, "replicas_updated": 2, "image": "ghcr.io/example-org/api-gateway:v1.4.2", "strategy": "RollingUpdate"},
                {"name": "auth-service", "namespace": "app-gateway", "replicas_desired": 1, "replicas_ready": 1, "replicas_updated": 1, "image": "ghcr.io/example-org/auth-service:v2.1.0", "strategy": "RollingUpdate"},
                {"name": "web-frontend", "namespace": "app-gateway", "replicas_desired": 2, "replicas_ready": 2, "replicas_updated": 2, "image": "ghcr.io/example-org/web-frontend:v3.0.1", "strategy": "RollingUpdate"},
                {"name": "user-service", "namespace": "app-services", "replicas_desired": 2, "replicas_ready": 2, "replicas_updated": 2, "image": "ghcr.io/example-org/user-service:v1.8.0", "strategy": "RollingUpdate"},
                {"name": "order-service", "namespace": "app-services", "replicas_desired": 2, "replicas_ready": 2, "replicas_updated": 2, "image": "ghcr.io/example-org/order-service:v1.9.4", "strategy": "RollingUpdate"},
                {"name": "payment-service", "namespace": "app-services", "replicas_desired": 1, "replicas_ready": 1, "replicas_updated": 1, "image": "ghcr.io/example-org/payment-service:v1.5.2", "strategy": "RollingUpdate"},
                {"name": "notification-worker", "namespace": "app-services", "replicas_desired": 1, "replicas_ready": 0, "replicas_updated": 1, "image": "ghcr.io/example-org/notification-worker:v1.3.0", "strategy": "RollingUpdate"},
                {"name": "kubepilot", "namespace": "kubepilot", "replicas_desired": 1, "replicas_ready": 1, "replicas_updated": 1, "image": "kubepilot/kubepilot:latest", "strategy": "RollingUpdate"},
            ],
            "secrets": [
                {
                    "name": "app-runtime-secrets",
                    "namespace": "app-services",
                    "type": "Opaque",
                    "key_count": 7,
                    "keys": ["DATABASE_URL", "REDIS_PASSWORD", "JWT_SIGNING_KEY", "STRIPE_API_KEY", "SMTP_PASSWORD", "QUEUE_ACCESS_KEY", "S3_BUCKET_KEY"],
                    "bound_deployments": ["user-service", "order-service", "payment-service", "notification-worker"]
                },
                {
                    "name": "gateway-tls-cert",
                    "namespace": "app-gateway",
                    "type": "kubernetes.io/tls",
                    "key_count": 2,
                    "keys": ["tls.crt", "tls.key"],
                    "bound_deployments": ["api-gateway", "web-frontend", "auth-service"]
                },
                {
                    "name": "kubepilot-secrets",
                    "namespace": "kubepilot",
                    "type": "Opaque",
                    "key_count": 2,
                    "keys": ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"],
                    "bound_deployments": ["kubepilot"]
                }
            ],
            "services": [
                {"name": "api-gateway-svc", "namespace": "app-gateway", "type": "ClusterIP", "cluster_ip": "10.96.12.45", "ports": [{"port": 80, "target_port": 8080, "protocol": "TCP"}]},
                {"name": "auth-service-svc", "namespace": "app-gateway", "type": "ClusterIP", "cluster_ip": "10.96.14.89", "ports": [{"port": 8080, "target_port": 8080, "protocol": "TCP"}]},
                {"name": "web-frontend-svc", "namespace": "app-gateway", "type": "ClusterIP", "cluster_ip": "10.96.10.12", "ports": [{"port": 80, "target_port": 80, "protocol": "TCP"}]},
                {"name": "user-service-svc", "namespace": "app-services", "type": "ClusterIP", "cluster_ip": "10.96.18.21", "ports": [{"port": 8080, "target_port": 8080, "protocol": "TCP"}]},
                {"name": "order-service-svc", "namespace": "app-services", "type": "ClusterIP", "cluster_ip": "10.96.18.44", "ports": [{"port": 8080, "target_port": 8080, "protocol": "TCP"}]},
                {"name": "redis-cache-svc", "namespace": "app-data", "type": "ClusterIP", "cluster_ip": "10.96.22.10", "ports": [{"port": 6379, "target_port": 6379, "protocol": "TCP"}]},
                {"name": "kubepilot-service", "namespace": "kubepilot", "type": "LoadBalancer", "cluster_ip": "10.96.30.15", "ports": [{"port": 8080, "target_port": 8080, "protocol": "TCP"}]}
            ],
            "ingresses": [
                {
                    "name": "public-gateway-ingress",
                    "namespace": "app-gateway",
                    "ingress_class": "alb",
                    "hosts": ["api.example.com", "auth.example.com", "app.example.com"],
                    "routes": [
                        "api.example.com/ -> api-gateway-svc:80",
                        "auth.example.com/ -> auth-service-svc:8080",
                        "app.example.com/ -> web-frontend-svc:80"
                    ]
                }
            ],
            "gateway_routes": [
                {
                    "kind": "Gateway",
                    "api_group": "gateway.networking.k8s.io",
                    "name": "public-envoy-gateway",
                    "namespace": "app-gateway",
                    "ingress_class": "envoy-gateway",
                    "hosts": ["*.example.com"],
                    "routes": ["*.example.com:443/HTTPS -> GatewayClass:envoy-gateway"],
                    "gateways": ["public-envoy-gateway"],
                },
                {
                    "kind": "HTTPRoute",
                    "api_group": "gateway.networking.k8s.io",
                    "name": "api-httproute",
                    "namespace": "app-gateway",
                    "ingress_class": "parent:public-envoy-gateway",
                    "hosts": ["api.example.com"],
                    "routes": ["api.example.com/v1 -> app-gateway/api-gateway-svc:80"],
                    "gateways": ["public-envoy-gateway"],
                },
                {
                    "kind": "VirtualService",
                    "api_group": "networking.istio.io",
                    "name": "orders-vs",
                    "namespace": "app-services",
                    "ingress_class": "istio (mesh)",
                    "hosts": ["order-service-svc"],
                    "routes": ["order-service-svc/ -> order-service-svc:8080"],
                    "gateways": ["mesh"],
                },
            ],
            "pods": [
                {
                    "name": "api-gateway-7b89f5c49d-xk29p",
                    "namespace": "app-gateway",
                    "phase": "Running",
                    "pod_ip": "10.244.1.45",
                    "node_name": "worker-node-01",
                    "start_time": "2026-12-04 06:12:00",
                    "total_restarts": 0,
                    "containers": [
                        {"name": "api-gateway", "ready": True, "restart_count": 0, "state": "running", "image": "ghcr.io/example-org/api-gateway:v1.4.2"},
                        {"name": "istio-proxy", "ready": True, "restart_count": 0, "state": "running", "image": "docker.io/istio/proxyv2:1.24.0"},
                    ],
                    "labels": {"app": "api-gateway"}
                },
                {
                    "name": "auth-service-5c96799484-9lz4x",
                    "namespace": "app-gateway",
                    "phase": "Running",
                    "pod_ip": "10.244.2.89",
                    "node_name": "worker-node-02",
                    "start_time": "2026-12-04 06:15:30",
                    "total_restarts": 1,
                    "containers": [
                        {"name": "auth-service", "ready": True, "restart_count": 1, "state": "running", "image": "ghcr.io/example-org/auth-service:v2.1.0"}
                    ],
                    "labels": {"app": "auth-service"}
                },
                {
                    "name": "order-service-64d7b89c4f-m9x2q",
                    "namespace": "app-services",
                    "phase": "Running",
                    "pod_ip": "10.244.2.104",
                    "node_name": "worker-node-02",
                    "start_time": "2026-12-04 06:18:10",
                    "total_restarts": 0,
                    "containers": [
                        {"name": "order-service", "ready": True, "restart_count": 0, "state": "running", "image": "ghcr.io/example-org/order-service:v1.9.4"}
                    ],
                    "labels": {"app": "order-service"}
                },
                {
                    "name": "notification-worker-696f8c7b4f-tr7p8",
                    "namespace": "app-services",
                    "phase": "Running",
                    "pod_ip": "10.244.1.99",
                    "node_name": "worker-node-01",
                    "start_time": "2026-12-04 07:00:12",
                    "total_restarts": 14,
                    "containers": [
                        {"name": "worker", "ready": False, "restart_count": 14, "state": "waiting (CrashLoopBackOff)", "image": "ghcr.io/example-org/notification-worker:v1.3.0"}
                    ],
                    "labels": {"app": "notification-worker"}
                },
                {
                    "name": "redis-cache-0",
                    "namespace": "app-data",
                    "phase": "Running",
                    "pod_ip": "10.244.3.12",
                    "node_name": "worker-node-03",
                    "start_time": "2026-12-03 10:00:00",
                    "total_restarts": 0,
                    "containers": [
                        {"name": "redis", "ready": True, "restart_count": 0, "state": "running", "image": "redis:7.2-alpine"}
                    ],
                    "labels": {"app": "redis-cache"}
                }
            ],
            "events": [
                {
                    "reason": "BackOff",
                    "message": "Back-off restarting failed container worker in pod notification-worker-696f8c7b4f-tr7p8_app-services",
                    "type": "Warning",
                    "namespace": "app-services",
                    "object_kind": "Pod",
                    "object_name": "notification-worker-696f8c7b4f-tr7p8",
                    "count": 14,
                    "last_timestamp": "2026-12-04T08:10:35Z"
                },
                {
                    "reason": "Unhealthy",
                    "message": "Liveness probe failed: HTTP probe failed with statuscode 500",
                    "type": "Warning",
                    "namespace": "app-services",
                    "object_kind": "Pod",
                    "object_name": "notification-worker-696f8c7b4f-tr7p8",
                    "count": 3,
                    "last_timestamp": "2026-12-04T08:08:12Z"
                },
                {
                    "reason": "Started",
                    "message": "Started container auth-service",
                    "type": "Normal",
                    "namespace": "app-gateway",
                    "object_kind": "Pod",
                    "object_name": "auth-service-5c96799484-9lz4x",
                    "count": 1,
                    "last_timestamp": "2026-12-04T06:15:31Z"
                },
                {
                    "reason": "Pulled",
                    "message": "Container image \"redis:7.2-alpine\" already present on machine",
                    "type": "Normal",
                    "namespace": "app-data",
                    "object_kind": "Pod",
                    "object_name": "redis-cache-0",
                    "count": 1,
                    "last_timestamp": "2026-12-03T10:00:05Z"
                }
            ]
        }

    def _mock_logs(
        self,
        pod_name: str,
        ns: str,
        container: Optional[str] = None,
        tail_lines: int = 150,
        previous: bool = False,
        error: Optional[str] = None
    ) -> Dict[str, Any]:
        if "notification-worker" in pod_name or "worker" in pod_name:
            logs = """2026-12-04T08:10:01.129384Z INFO [queue.consumer] Starting notification queue consumer...
2026-12-04T08:10:02.482019Z INFO [secrets.loader] Resolving external credentials from mounted secret store...
2026-12-04T08:10:03.901284Z ERROR [secrets.loader] Failed to load SMTP_PASSWORD from secret 'app-runtime-secrets': KeyError('SMTP_PASSWORD')
2026-12-04T08:10:04.019283Z WARNING [queue.consumer] Missing required notification provider credentials; retrying connection...
2026-12-04T08:10:34.000000Z ERROR [healthcheck] Startup probe failed: provider client not initialized
2026-12-04T08:10:34.005000Z CRITICAL [sys] Process exited with code 1 (CrashLoopBackOff)"""
        elif "api-gateway" in pod_name:
            if container == "istio-proxy":
                logs = """[2026-12-04T08:12:00.120Z] "GET /api/v1/health HTTP/1.1" 200 - via_upstream - "-" 0 42 4 3 "-" "kube-probe/1.34" "app-gateway/api-gateway:8080"
[2026-12-04T08:13:45.981Z] "POST /v1/orders HTTP/2" 200 - via_upstream - "-" 184 512 28 27 "-" "EnvoyProxy/1.31" "outbound|8080||order-service-svc.app-services.svc.cluster.local" """
            else:
                logs = """2026-12-04T08:00:00.000000Z INFO [gateway] API Gateway started on port 8080
2026-12-04T08:12:00.123456Z INFO [router] GET /api/v1/health 200 OK (4ms)
2026-12-04T08:13:45.981273Z INFO [router] Forwarded request -> http://order-service-svc.app-services.svc.cluster.local:8080 (28ms)
2026-12-04T08:14:10.512391Z INFO [redis] Connected to redis-cache-svc.app-data.svc.cluster.local:6379"""
        else:
            logs = f"2026-12-04T08:15:00Z INFO Standard container logs for {pod_name} ({ns}). Status: OK. Operating normally."

        if error:
            logs = f"[Gateway Fallback: {error}]\n{logs}"

        return {
            "pod_name": pod_name,
            "namespace": ns,
            "container": container,
            "tail_lines": tail_lines,
            "previous": previous,
            "logs": logs,
            "previous_logs": logs if ("notification-worker" in pod_name or "worker" in pod_name) else None,
        }

    def _mock_config(self, resource_type: str, resource_name: str, ns: str, error: Optional[str] = None) -> Dict[str, Any]:
        resolved_ns = ns if not self._is_all_namespaces(ns) else "app-gateway"
        dep = next(
            (d for d in self._mock_state["deployments"] if d["name"] == resource_name and d["namespace"] == resolved_ns),
            None
        )
        replicas = dep["replicas_desired"] if dep else 2
        image = dep["image"] if dep else f"ghcr.io/example-org/{resource_name}:v1.4.2"
        return {
            "resource_type": resource_type,
            "name": resource_name,
            "namespace": resolved_ns,
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": resource_name}},
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": resource_name,
                                "image": image,
                                "ports": [{"containerPort": 8080}],
                                "envFrom": [{"configMapRef": {"name": f"{resource_name}-config"}}],
                                "resources": {
                                    "requests": {"cpu": "250m", "memory": "512Mi"},
                                    "limits": {"cpu": "1000m", "memory": "1536Mi"}
                                }
                            }
                        ]
                    }
                }
            },
            "data": {
                "APP_ENV": "production",
                "REDIS_HOST": "redis-cache-svc.app-data.svc.cluster.local",
                "REDIS_PORT": "6379",
                "USER_SERVICE_URL": "http://user-service-svc.app-services.svc.cluster.local:8080",
                "ORDER_SERVICE_URL": "http://order-service-svc.app-services.svc.cluster.local:8080"
            }
        }


# Global singleton instance (keep ReadOnlyK8sGateway alias for compatibility)
ReadOnlyK8sGateway = K8sGateway
k8s_gateway = K8sGateway()
