import os
import json
import logging
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from k8s_gateway import k8s_gateway
from parlant_agent import parlant_agent, langfuse_tracker
from context_store import context_store
from auth import auth_manager, COOKIE_NAME
from skill_harness import skill_harness

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("kubepilot.server")

PORT = int(os.getenv("PORT", 8080))
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class PortalRequestHandler(BaseHTTPRequestHandler):
    def _send_json(self, data, status=200, extra_headers=None):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        return proto == "https"

    def _require_auth(self) -> bool:
        status = auth_manager.get_auth_status(
            cookie_header=self.headers.get("Cookie"),
            auth_header=self.headers.get("Authorization"),
        )
        if status["authenticated"]:
            return True
        if status.get("misconfigured"):
            self._send_json(
                {"detail": "Authentication enabled but KUBEPILOT_AUTH_PASSWORD is not configured."},
                status=503,
            )
            return False
        self._send_json({"detail": "Authentication required."}, status=401)
        return False

    def _send_file(self, filepath, content_type):
        if not os.path.exists(filepath):
            self.send_error(404, "File not found")
            return
        with open(filepath, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(content)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        ns = query_params.get("namespace", [None])[0]

        if path == "/api/v1/health":
            status = auth_manager.get_auth_status(
                cookie_header=self.headers.get("Cookie"),
                auth_header=self.headers.get("Authorization"),
            )
            if not status["authenticated"]:
                self._send_json({
                    "status": "healthy",
                    "service": "kubepilot",
                    "auth_enabled": status["auth_enabled"],
                    "authenticated": False,
                })
                return
            rbac = k8s_gateway.get_rbac_capabilities(namespace=ns)
            self._send_json({
                "status": "healthy",
                "service": "kubepilot",
                "framework": "Parlant AI Framework",
                "telemetry": "Langfuse SDK",
                "k8s_connected": k8s_gateway.k8s_available,
                "rbac_mode": rbac["mode"],
                "llm_status": parlant_agent.get_llm_status(),
                "context_docs": len(context_store.list_docs()),
                "default_namespace": k8s_gateway.default_namespace,
                "auth_enabled": status["auth_enabled"],
                "authenticated": True,
                "username": status["username"],
            })
        elif path == "/api/v1/auth/status":
            self._send_json(
                auth_manager.get_auth_status(
                    cookie_header=self.headers.get("Cookie"),
                    auth_header=self.headers.get("Authorization"),
                )
            )
        elif path in ["/", "/index.html"]:
            self._send_file(os.path.join(STATIC_DIR, "index.html"), "text/html")
        elif path.startswith("/static/"):
            filename = path.replace("/static/", "")
            filepath = os.path.normpath(os.path.join(STATIC_DIR, filename))
            if not filepath.startswith(os.path.abspath(STATIC_DIR)):
                self.send_error(403, "Forbidden")
                return
            ctype = "text/html"
            if filename.endswith(".css"):
                ctype = "text/css"
            elif filename.endswith(".js"):
                ctype = "application/javascript"
            elif filename.endswith(".svg"):
                ctype = "image/svg+xml"
            elif filename.endswith(".png"):
                ctype = "image/png"
            elif filename.endswith(".jpg") or filename.endswith(".jpeg"):
                ctype = "image/jpeg"
            elif filename.endswith(".ico"):
                ctype = "image/x-icon"
            self._send_file(filepath, ctype)
        else:
            if path.startswith("/api/v1/") and not self._require_auth():
                return
            if path == "/api/v1/k8s/rbac":
                self._send_json(k8s_gateway.get_rbac_capabilities(namespace=ns))
            elif path == "/api/v1/k8s/namespaces":
                self._send_json(k8s_gateway.get_namespaces())
            elif path == "/api/v1/k8s/nodes":
                self._send_json(k8s_gateway.get_nodes())
            elif path == "/api/v1/k8s/pods":
                self._send_json(k8s_gateway.get_pods(namespace=ns))
            elif path == "/api/v1/k8s/logs":
                pod_name = query_params.get("pod_name", [""])[0]
                container = query_params.get("container", [None])[0]
                previous = query_params.get("previous", ["false"])[0].lower() == "true"
                self._send_json(
                    k8s_gateway.get_pod_logs(pod_name=pod_name, namespace=ns, container=container, previous=previous)
                )
            elif path == "/api/v1/k8s/metrics":
                self._send_json(k8s_gateway.get_metrics(namespace=ns))
            elif path == "/api/v1/k8s/events":
                self._send_json(k8s_gateway.get_events(namespace=ns))
            elif path == "/api/v1/k8s/configs":
                res_type = query_params.get("resource_type", ["deployment"])[0]
                res_name = query_params.get("resource_name", ["api-gateway"])[0]
                self._send_json(k8s_gateway.get_configs(resource_type=res_type, resource_name=res_name, namespace=ns))
            elif path == "/api/v1/k8s/ingresses":
                self._send_json(k8s_gateway.get_ingresses(namespace=ns))
            elif path == "/api/v1/k8s/gateways":
                self._send_json(k8s_gateway.get_gateway_routes(namespace=ns))
            elif path == "/api/v1/k8s/summary":
                self._send_json(k8s_gateway.get_cluster_health_summary(namespace=ns))
            elif path == "/api/v1/k8s/audit":
                self._send_json(context_store.get_audit_log())
            elif path == "/api/v1/langfuse/stats":
                self._send_json(langfuse_tracker.get_summary())
            elif path == "/api/v1/llm/config":
                self._send_json(parlant_agent.get_llm_status())
            elif path == "/api/v1/skills":
                self._send_json({"skills": skill_harness.list_skills()})
            elif path == "/api/v1/context":
                self._send_json(context_store.get_effective_context(k8s_gateway, namespace=ns))
            elif path == "/api/v1/context/search":
                q = query_params.get("q", [""])[0]
                self._send_json(context_store.search_effective_context(query=q, k8s_gateway=k8s_gateway, namespace=ns))
            elif path == "/api/v1/chat/sessions":
                sid = query_params.get("session_id", [None])[0]
                if sid:
                    state = parlant_agent.get_session_state(sid)
                    if state is None:
                        self._send_json({"detail": "Session not found."}, status=404)
                        return
                    self._send_json({"session_id": sid, **state})
                else:
                    self._send_json({"sessions": context_store.list_sessions(limit=3), "max_sessions": 3})
            elif path.startswith("/api/v1/chat/sessions/"):
                sid = urllib.parse.unquote(path.replace("/api/v1/chat/sessions/", "", 1)).strip("/")
                state = parlant_agent.get_session_state(sid)
                if state is None:
                    self._send_json({"detail": "Session not found."}, status=404)
                    return
                self._send_json({"session_id": sid, **state})
            else:
                self.send_error(404, "Not Found")

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length).decode("utf-8")

        if self.path == "/api/v1/auth/login":
            try:
                data = json.loads(post_data or b"{}")
                ok, detail = auth_manager.verify_credentials(
                    username=data.get("username", ""),
                    password=data.get("password", ""),
                )
                if not ok:
                    status_code = 503 if auth_manager.is_misconfigured() else 401
                    self._send_json({"authenticated": False, "detail": detail}, status=status_code)
                    return
                token = auth_manager.create_token(detail)
                cookie_parts = [
                    f"{COOKIE_NAME}={token}",
                    "Path=/",
                    "HttpOnly",
                    "SameSite=Lax",
                    f"Max-Age={auth_manager.get_ttl_seconds()}",
                ]
                if self._is_https_request():
                    cookie_parts.append("Secure")
                self._send_json(
                    {"authenticated": True, "username": detail, "auth_enabled": auth_manager.is_enabled()},
                    extra_headers=[("Set-Cookie", "; ".join(cookie_parts))],
                )
            except Exception as e:
                self._send_json({"detail": str(e)}, status=400)
            return

        if self.path == "/api/v1/auth/logout":
            self._send_json(
                {"authenticated": False},
                extra_headers=[("Set-Cookie", f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")],
            )
            return

        if self.path.startswith("/api/v1/") and not self._require_auth():
            return

        if self.path == "/api/v1/chat":
            try:
                data = json.loads(post_data)
                query = data.get("query", "")
                if not query.strip():
                    self._send_json({"detail": "Query cannot be empty."}, status=400)
                    return
                session_id = data.get("session_id", "portal-session-web")
                model = data.get("model")
                namespace = data.get("namespace")
                write_mode = bool(data.get("write_mode", False))

                result = parlant_agent.process_query(
                    query=query,
                    session_id=session_id,
                    namespace=namespace,
                    write_mode=write_mode,
                    model=model,
                )
                self._send_json(result)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/chat/stream":
            try:
                data = json.loads(post_data)
                query = data.get("query", "")
                if not query.strip():
                    self._send_json({"detail": "Query cannot be empty."}, status=400)
                    return
                session_id = data.get("session_id", "portal-session-web")
                model = data.get("model")
                namespace = data.get("namespace")
                write_mode = bool(data.get("write_mode", False))

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.close_connection = True

                for chunk in parlant_agent.stream_query(
                    query=query,
                    session_id=session_id,
                    namespace=namespace,
                    write_mode=write_mode,
                    model=model,
                ):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except BrokenPipeError:
                pass
            except Exception as e:
                try:
                    err_frame = f"event: error\ndata: {json.dumps({'detail': str(e)})}\n\n".encode("utf-8")
                    self.wfile.write(err_frame)
                    self.wfile.flush()
                except Exception:
                    pass
        elif self.path == "/api/v1/k8s/execute":
            try:
                data = json.loads(post_data)
                session_id = data.get("session_id", "portal-session-web")
                write_mode = bool(data.get("write_mode", False))
                action = {
                    "action_type": data.get("action_type", ""),
                    "target": data.get("target", ""),
                    "namespace": data.get("namespace") or k8s_gateway.default_namespace,
                    "params": data.get("params") or {},
                }
                result = parlant_agent.execute_confirmed_action(
                    action=action,
                    session_id=session_id,
                    write_mode=write_mode
                )
                self._send_json(result)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/llm/config":
            try:
                data = json.loads(post_data)
                status = parlant_agent.configure_llm(
                    provider=data.get("provider"),
                    api_key=data.get("api_key"),
                    base_url=data.get("base_url"),
                    model=data.get("model"),
                    clear=bool(data.get("clear", False)),
                )
                self._send_json(status)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/llm/test":
            self._send_json(parlant_agent.test_llm_connection())
        elif self.path == "/api/v1/context/docs":
            try:
                data = json.loads(post_data)
                res = context_store.load_doc(
                    source_path=data.get("source_path", ""),
                    markdown_text=data.get("markdown"),
                    title=data.get("title"),
                    replace_all=bool(data.get("replace_all", False)),
                )
                if res.get("error"):
                    self._send_json(res, status=400)
                    return
                self._send_json(res)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/context/delete":
            try:
                data = json.loads(post_data)
                if data.get("clear_all"):
                    self._send_json({"deleted": context_store.clear_docs()})
                else:
                    src = data.get("source_path", "")
                    self._send_json({"deleted": 1 if context_store.delete_doc(src) else 0, "source_path": src})
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/context/sync":
            self._send_json(context_store.sync_default_docs())
        elif self.path == "/api/v1/context/select":
            try:
                data = json.loads(post_data or b"{}")
                res = context_store.set_active_context(
                    mode=data.get("mode", "live"),
                    source_path=data.get("source_path"),
                )
                if res.get("error"):
                    self._send_json(res, status=400)
                    return
                ns = data.get("namespace") or k8s_gateway.default_namespace
                self._send_json(context_store.get_effective_context(k8s_gateway, namespace=ns))
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/context/discover":
            try:
                data = json.loads(post_data or b"{}")
                ns = data.get("namespace") or k8s_gateway.default_namespace
                context_store.set_active_context("live")
                self._send_json(context_store.build_live_cluster_context(k8s_gateway, namespace=ns))
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        elif self.path == "/api/v1/chat/sessions/delete":
            try:
                data = json.loads(post_data or b"{}")
                sid = (data.get("session_id") or "").strip()
                if not sid:
                    self._send_json({"error": "session_id is required."}, status=400)
                    return
                ok = parlant_agent.delete_session(sid)
                self._send_json({"deleted": ok, "session_id": sid})
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
        else:
            self.send_error(404, "Not Found")


def run(server_class=ThreadingHTTPServer, handler_class=PortalRequestHandler, port=PORT):
    server_address = ("0.0.0.0", port)
    httpd = server_class(server_address, handler_class)
    logger.info(f"KubePilot AI Health Portal running on http://0.0.0.0:{port}")
    httpd.serve_forever()


if __name__ == "__main__":
    run()
