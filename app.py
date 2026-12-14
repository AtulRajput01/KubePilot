import os
import logging
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from k8s_gateway import k8s_gateway
from parlant_agent import parlant_agent, langfuse_tracker
from context_store import context_store
from auth import auth_manager, COOKIE_NAME
from skill_harness import skill_harness

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("kubepilot")

app = FastAPI(
    title="KubePilot — Kubernetes Parlant AI Portal & Langfuse Telemetry",
    description="Plain-English Kubernetes Health & Operations Assistant over RBAC-Aware Gateway with Project Context DB & Langfuse Telemetry",
    version="1.4.0"
)


class ChatQueryRequest(BaseModel):
    query: str
    session_id: Optional[str] = "web-user-session"
    model: Optional[str] = None
    namespace: Optional[str] = None
    write_mode: bool = False


class ExecuteActionRequest(BaseModel):
    action_type: str
    target: str
    namespace: Optional[str] = None
    params: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = "web-user-session"
    write_mode: bool = False


class LLMConfigRequest(BaseModel):
    provider: Optional[str] = None
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    clear: bool = False


class ContextDocRequest(BaseModel):
    source_path: str = "README.md"
    title: Optional[str] = None
    markdown: Optional[str] = None
    replace_all: bool = False


class ContextDeleteRequest(BaseModel):
    source_path: Optional[str] = None
    clear_all: bool = False


class ContextSelectRequest(BaseModel):
    mode: str = "live"
    source_path: Optional[str] = None


class ContextDiscoverRequest(BaseModel):
    namespace: Optional[str] = None


class ChatSessionDeleteRequest(BaseModel):
    session_id: str


class LoginRequest(BaseModel):
    username: str = ""
    password: str = ""


PUBLIC_API_PATHS = {
    "/api/v1/health",
    "/api/v1/auth/status",
    "/api/v1/auth/login",
    "/api/v1/auth/logout",
}


@app.middleware("http")
async def enforce_portal_auth(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/v1/") and path not in PUBLIC_API_PATHS and request.method != "OPTIONS":
        status = auth_manager.get_auth_status(
            cookie_header=request.headers.get("cookie"),
            auth_header=request.headers.get("authorization"),
        )
        if not status["authenticated"]:
            code = 503 if status.get("misconfigured") else 401
            detail = (
                "Authentication enabled but KUBEPILOT_AUTH_PASSWORD is not configured."
                if status.get("misconfigured")
                else "Authentication required."
            )
            return JSONResponse({"detail": detail}, status_code=code)
    return await call_next(request)


@app.get("/api/v1/auth/status")
def get_auth_status(request: Request):
    return auth_manager.get_auth_status(
        cookie_header=request.headers.get("cookie"),
        auth_header=request.headers.get("authorization"),
    )


@app.post("/api/v1/auth/login")
def login_portal(req: LoginRequest, request: Request, response: Response):
    ok, detail = auth_manager.verify_credentials(req.username, req.password)
    if not ok:
        raise HTTPException(
            status_code=503 if auth_manager.is_misconfigured() else 401,
            detail=detail,
        )
    token = auth_manager.create_token(detail)
    is_https = (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=auth_manager.get_ttl_seconds(),
        path="/",
        secure=is_https,
    )
    return {"authenticated": True, "username": detail, "auth_enabled": auth_manager.is_enabled()}


@app.post("/api/v1/auth/logout")
def logout_portal(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"authenticated": False}


@app.get("/api/v1/health")
def get_portal_health(request: Request):
    status = auth_manager.get_auth_status(
        cookie_header=request.headers.get("cookie"),
        auth_header=request.headers.get("authorization"),
    )
    if not status["authenticated"]:
        return {
            "status": "healthy",
            "service": "kubepilot",
            "auth_enabled": status["auth_enabled"],
            "authenticated": False,
        }
    rbac = k8s_gateway.get_rbac_capabilities()
    return {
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
    }


@app.post("/api/v1/chat")
def chat_with_parlant_agent(req: ChatQueryRequest):
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty.")

    return parlant_agent.process_query(
        query=req.query,
        session_id=req.session_id,
        namespace=req.namespace,
        write_mode=req.write_mode,
        model=req.model,
    )


@app.post("/api/v1/chat/stream")
def stream_chat_with_parlant_agent(req: ChatQueryRequest):
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty.")
    return StreamingResponse(
        parlant_agent.stream_query(
            query=req.query,
            session_id=req.session_id,
            namespace=req.namespace,
            write_mode=req.write_mode,
            model=req.model,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/v1/chat/sessions")
def list_chat_sessions(session_id: Optional[str] = None):
    if session_id:
        state = parlant_agent.get_session_state(session_id)
        if state is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        return {"session_id": session_id, **state}
    return {"sessions": context_store.list_sessions(limit=3), "max_sessions": 3}


@app.get("/api/v1/chat/sessions/{session_id}")
def get_chat_session(session_id: str):
    state = parlant_agent.get_session_state(session_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"session_id": session_id, **state}


@app.post("/api/v1/chat/sessions/delete")
def delete_chat_session(req: ChatSessionDeleteRequest):
    ok = parlant_agent.delete_session(req.session_id)
    return {"deleted": ok, "session_id": req.session_id}


@app.post("/api/v1/k8s/execute")
def execute_k8s_action(req: ExecuteActionRequest):
    action = {
        "action_type": req.action_type,
        "target": req.target,
        "namespace": req.namespace or k8s_gateway.default_namespace,
        "params": req.params or {},
    }
    return parlant_agent.execute_confirmed_action(
        action=action,
        session_id=req.session_id,
        write_mode=req.write_mode
    )


@app.get("/api/v1/k8s/rbac")
def get_k8s_rbac(namespace: Optional[str] = None):
    return k8s_gateway.get_rbac_capabilities(namespace=namespace)


@app.get("/api/v1/k8s/namespaces")
def get_k8s_namespaces():
    return k8s_gateway.get_namespaces()


@app.get("/api/v1/k8s/nodes")
def get_k8s_nodes():
    return k8s_gateway.get_nodes()


@app.get("/api/v1/k8s/pods")
def get_k8s_pods(namespace: Optional[str] = None):
    return k8s_gateway.get_pods(namespace=namespace)


@app.get("/api/v1/k8s/logs")
def get_k8s_logs(
    pod_name: str,
    namespace: Optional[str] = None,
    container: Optional[str] = None,
    tail_lines: int = 150,
    previous: bool = False
):
    return k8s_gateway.get_pod_logs(
        pod_name=pod_name,
        namespace=namespace,
        container=container,
        tail_lines=tail_lines,
        previous=previous
    )


@app.get("/api/v1/k8s/metrics")
def get_k8s_metrics(namespace: Optional[str] = None):
    return k8s_gateway.get_metrics(namespace=namespace)


@app.get("/api/v1/k8s/events")
def get_k8s_events(namespace: Optional[str] = None, limit: int = 50):
    return k8s_gateway.get_events(namespace=namespace, limit=limit)


@app.get("/api/v1/k8s/configs")
def get_k8s_configs(resource_type: str, resource_name: str, namespace: Optional[str] = None):
    return k8s_gateway.get_configs(resource_type=resource_type, resource_name=resource_name, namespace=namespace)


@app.get("/api/v1/k8s/ingresses")
def get_k8s_ingresses(namespace: Optional[str] = None):
    return k8s_gateway.get_ingresses(namespace=namespace)


@app.get("/api/v1/k8s/gateways")
def get_k8s_gateways(namespace: Optional[str] = None):
    return k8s_gateway.get_gateway_routes(namespace=namespace)


@app.get("/api/v1/k8s/summary")
def get_k8s_health_summary(namespace: Optional[str] = None):
    return k8s_gateway.get_cluster_health_summary(namespace=namespace)


@app.get("/api/v1/k8s/audit")
def get_k8s_audit(limit: int = 30):
    return context_store.get_audit_log(limit=limit)


@app.get("/api/v1/langfuse/stats")
def get_langfuse_stats():
    return langfuse_tracker.get_summary()


@app.get("/api/v1/llm/config")
def get_llm_config():
    return parlant_agent.get_llm_status()


@app.get("/api/v1/skills")
def get_loaded_skills():
    return {"skills": skill_harness.list_skills()}


@app.post("/api/v1/llm/config")
def update_llm_config(req: LLMConfigRequest):
    return parlant_agent.configure_llm(
        provider=req.provider,
        api_key=req.api_key,
        base_url=req.base_url,
        model=req.model,
        clear=req.clear,
    )


@app.post("/api/v1/llm/test")
def test_llm_config():
    return parlant_agent.test_llm_connection()


@app.get("/api/v1/context")
def get_project_context(namespace: Optional[str] = None):
    ns = namespace or k8s_gateway.default_namespace
    return context_store.get_effective_context(k8s_gateway, namespace=ns)


@app.get("/api/v1/context/search")
def search_project_context(q: str = "", limit: int = 5, namespace: Optional[str] = None):
    ns = namespace or k8s_gateway.default_namespace
    return context_store.search_effective_context(query=q, k8s_gateway=k8s_gateway, namespace=ns, limit=limit)


@app.post("/api/v1/context/select")
def select_project_context(req: ContextSelectRequest, namespace: Optional[str] = None):
    res = context_store.set_active_context(mode=req.mode, source_path=req.source_path)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    ns = namespace or k8s_gateway.default_namespace
    return context_store.get_effective_context(k8s_gateway, namespace=ns)


@app.post("/api/v1/context/discover")
def discover_live_project_context(req: Optional[ContextDiscoverRequest] = None, namespace: Optional[str] = None):
    ns = (req.namespace if req and req.namespace else None) or namespace or k8s_gateway.default_namespace
    context_store.set_active_context("live")
    return context_store.build_live_cluster_context(k8s_gateway, namespace=ns)


@app.post("/api/v1/context/docs")
def upsert_project_context_doc(req: ContextDocRequest):
    res = context_store.load_doc(
        source_path=req.source_path,
        markdown_text=req.markdown,
        title=req.title,
        replace_all=req.replace_all,
    )
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.post("/api/v1/context/delete")
def delete_project_context_doc(req: ContextDeleteRequest):
    if req.clear_all:
        count = context_store.clear_docs()
        return {"deleted": count}
    if not req.source_path:
        raise HTTPException(status_code=400, detail="Provide source_path or clear_all=true.")
    ok = context_store.delete_doc(req.source_path)
    return {"deleted": 1 if ok else 0, "source_path": req.source_path}


@app.post("/api/v1/context/sync")
def sync_project_context():
    return context_store.sync_default_docs()


static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
def serve_index():
    index_path = os.path.join(static_dir, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return JSONResponse({"message": "KubePilot AI Portal API active. Access /api/v1/health or /static/index.html"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8080, reload=True)
