import os
import re
import glob
import json
import hashlib
import sqlite3
import logging
import threading
from typing import Dict, List, Any, Optional, Tuple
from datetime import datetime, timezone

logger = logging.getLogger("kubepilot.context_store")


class ProjectContextStore:
    """
    SQLite-backed Project Context Knowledge Base & Persistence Store.
    Defaults to Live Cluster Auto-Discovery when no custom context document is selected.
    When custom README.md / architecture docs are uploaded or selected, indexes them
    into searchable sections and service/ingress topology edges, and persists sessions,
    Langfuse traces, and audit logs.
    """

    def __init__(self, db_path: Optional[str] = None):
        default_path = os.path.join(os.path.dirname(__file__), "data", "kubepilot.db")
        self.db_path = db_path or os.getenv("KUBEPILOT_DB_PATH", default_path)
        db_dir = os.path.dirname(os.path.abspath(self.db_path))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self.sync_default_docs()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS project_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    raw_markdown TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS project_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL,
                    section_title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    FOREIGN KEY (doc_id) REFERENCES project_docs(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS service_topology (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL,
                    source_node TEXT NOT NULL,
                    target_node TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    FOREIGN KEY (doc_id) REFERENCES project_docs(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telemetry_traces (
                    trace_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    user_query TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    completion_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    tools_called_json TEXT NOT NULL,
                    status TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    target TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS context_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM context_settings WHERE key = ?",
                (key,),
            ).fetchone()
            return row["value"] if row else default

    def _set_setting(self, key: str, value: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO context_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def get_active_context(self) -> Dict[str, str]:
        """Return the currently selected context mode ('live' or 'doc') and source_path."""
        mode = self._get_setting("context_mode", "live")
        active_source = self._get_setting("active_source", "")
        if mode == "doc":
            with self._lock, self._connect() as conn:
                if active_source:
                    row = conn.execute(
                        "SELECT source_path FROM project_docs WHERE source_path = ?",
                        (active_source,),
                    ).fetchone()
                    if row:
                        return {"mode": "doc", "active_source": row["source_path"]}
                # If selected doc no longer exists, revert safely to live cluster discovery
                self._set_setting("context_mode", "live")
                self._set_setting("active_source", "")
        return {"mode": "live", "active_source": ""}

    def set_active_context(self, mode: str, source_path: Optional[str] = None) -> Dict[str, Any]:
        """Switch active context between 'live' cluster discovery and a loaded 'doc'."""
        normalized = (mode or "live").strip().lower()
        if normalized == "live":
            self._set_setting("context_mode", "live")
            self._set_setting("active_source", "")
            return {"mode": "live", "active_source": "", "status": "selected"}

        if normalized != "doc":
            return {"error": f"Invalid context mode '{mode}'. Use 'live' or 'doc'."}

        target = (source_path or "").strip()
        with self._lock, self._connect() as conn:
            if target:
                row = conn.execute(
                    "SELECT source_path, title FROM project_docs WHERE source_path = ?",
                    (target,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT source_path, title FROM project_docs ORDER BY updated_at DESC, id DESC LIMIT 1"
                ).fetchone()
            if not row:
                return {"error": f"Context document '{target or '(none)'}' is not loaded in SQLite."}
            chosen = row["source_path"]

        self._set_setting("context_mode", "doc")
        self._set_setting("active_source", chosen)
        return {"mode": "doc", "active_source": chosen, "status": "selected"}

    def sync_default_docs(self) -> Dict[str, Any]:
        base_dir = os.path.dirname(__file__)
        raw_paths = os.getenv("KUBEPILOT_CONTEXT_DOCS", "").strip()
        if not raw_paths:
            return {"synced_count": 0, "docs": [], "mode": self.get_active_context()["mode"]}

        candidates: List[str] = []
        for pattern in [p.strip() for p in raw_paths.split(",") if p.strip()]:
            resolved = pattern if os.path.isabs(pattern) else os.path.join(base_dir, pattern)
            matched = glob.glob(resolved)
            if matched:
                candidates.extend(sorted(matched))
            elif os.path.exists(resolved):
                candidates.append(resolved)

        has_explicit_mode = bool(self._get_setting("context_mode", ""))
        synced = []
        for path in candidates:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
                rel = os.path.relpath(path, base_dir)
                res = self.upsert_doc(
                    source_path=rel,
                    markdown_text=text,
                    auto_activate=(not has_explicit_mode and not synced),
                )
                synced.append(res)
            except Exception as exc:
                logger.warning(f"Failed to index context doc {path}: {exc}")
        return {"synced_count": len(synced), "docs": synced}

    def upsert_doc(
        self,
        source_path: str,
        markdown_text: str,
        title: Optional[str] = None,
        replace_all: bool = False,
        auto_activate: bool = True,
    ) -> Dict[str, Any]:
        clean_path = source_path.strip() or "custom-context.md"
        content_hash = hashlib.sha256(markdown_text.encode("utf-8")).hexdigest()
        inferred_title = title or self._extract_title(markdown_text, clean_path)
        now = self._now_iso()

        with self._lock, self._connect() as conn:
            if replace_all:
                conn.execute("DELETE FROM project_docs")

            existing = conn.execute(
                "SELECT id, content_hash FROM project_docs WHERE source_path = ?",
                (clean_path,),
            ).fetchone()

            if existing and existing["content_hash"] == content_hash and not replace_all:
                if auto_activate:
                    self._set_setting("context_mode", "doc")
                    self._set_setting("active_source", clean_path)
                return {
                    "source_path": clean_path,
                    "title": inferred_title,
                    "status": "unchanged",
                }

            if existing:
                doc_id = existing["id"]
                conn.execute(
                    "UPDATE project_docs SET title = ?, content_hash = ?, raw_markdown = ?, updated_at = ? WHERE id = ?",
                    (inferred_title, content_hash, markdown_text, now, doc_id),
                )
                conn.execute("DELETE FROM project_chunks WHERE doc_id = ?", (doc_id,))
                conn.execute("DELETE FROM service_topology WHERE doc_id = ?", (doc_id,))
            else:
                cur = conn.execute(
                    "INSERT INTO project_docs (source_path, title, content_hash, raw_markdown, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (clean_path, inferred_title, content_hash, markdown_text, now),
                )
                doc_id = cur.lastrowid

            chunks = self._chunk_markdown(markdown_text, inferred_title)
            for sec_title, body in chunks:
                keywords = " ".join(sorted(set(re.findall(r"[a-zA-Z0-9_.-]{3,}", f"{sec_title} {body}".lower()))))
                conn.execute(
                    "INSERT INTO project_chunks (doc_id, section_title, content, keywords) VALUES (?, ?, ?, ?)",
                    (doc_id, sec_title, body, keywords[:4000]),
                )

            edges = self._extract_topology(markdown_text)
            for src, tgt, rel, detail in edges:
                conn.execute(
                    "INSERT INTO service_topology (doc_id, source_node, target_node, relation, detail) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, src, tgt, rel, detail),
                )

        if auto_activate:
            self._set_setting("context_mode", "doc")
            self._set_setting("active_source", clean_path)

        return {
            "source_path": clean_path,
            "title": inferred_title,
            "status": "replaced" if replace_all else ("updated" if existing else "indexed"),
            "chunks": len(chunks),
            "topology_edges": len(edges),
        }

    def load_doc(
        self,
        source_path: str,
        markdown_text: Optional[str] = None,
        title: Optional[str] = None,
        replace_all: bool = False
    ) -> Dict[str, Any]:
        if markdown_text and markdown_text.strip():
            return self.upsert_doc(
                source_path=source_path,
                markdown_text=markdown_text,
                title=title,
                replace_all=replace_all,
            )

        clean = (source_path or "").strip()
        if not clean:
            return {"error": "Provide a file path, URL, choose a .md file, or paste markdown content."}

        if clean.startswith(("http://", "https://")):
            try:
                import requests
                resp = requests.get(clean, timeout=15)
                resp.raise_for_status()
                return self.upsert_doc(
                    source_path=clean,
                    markdown_text=resp.text,
                    title=title,
                    replace_all=replace_all,
                )
            except Exception as exc:
                return {"error": f"Failed to fetch URL '{clean}': {exc}"}

        base_dir = os.path.dirname(__file__)
        candidate = clean if os.path.isabs(clean) else os.path.join(base_dir, clean)
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    text = f.read()
                return self.upsert_doc(
                    source_path=clean,
                    markdown_text=text,
                    title=title,
                    replace_all=replace_all,
                )
            except Exception as exc:
                return {"error": f"Failed to read file '{candidate}': {exc}"}

        return {
            "error": (
                f"File '{clean}' was not found on the KubePilot server filesystem. "
                "If KubePilot is running inside a cluster pod, use 'Choose .md File' to upload it from your computer or paste the markdown."
            )
        }

    def delete_doc(self, source_path: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM project_docs WHERE source_path = ?", (source_path,))
            deleted = cur.rowcount > 0
        if deleted:
            active = self.get_active_context()
            if active["active_source"] == source_path or not self.list_docs():
                self.set_active_context("live")
        return deleted

    def clear_docs(self) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM project_docs")
            count = cur.rowcount
        self.set_active_context("live")
        return count

    @staticmethod
    def _extract_title(text: str, fallback: str) -> str:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped[2:].strip()
        return fallback

    @staticmethod
    def _chunk_markdown(text: str, default_title: str) -> List[Tuple[str, str]]:
        chunks: List[Tuple[str, str]] = []
        current_title = default_title
        buffer: List[str] = []
        in_code = False

        for line in text.splitlines():
            if line.strip().startswith("```"):
                in_code = not in_code
            if not in_code and re.match(r"^#{1,3}\s+", line.strip()):
                body = "\n".join(buffer).strip()
                if body:
                    chunks.append((current_title, body))
                current_title = re.sub(r"^#{1,3}\s+", "", line.strip())
                buffer = []
            else:
                buffer.append(line)

        tail = "\n".join(buffer).strip()
        if tail:
            chunks.append((current_title, tail))
        return chunks

    @staticmethod
    def _clean_mermaid_node(raw: str) -> str:
        node = raw.strip()
        # Strip Mermaid shapes like Id[Label], Id[(Label)], Id{Label}
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*[\[\(\{]+(.+?)[\]\)\}]+$", node)
        if m:
            return f"{m.group(1)} ({m.group(2).strip()})"
        return node

    def _extract_topology(self, text: str) -> List[Tuple[str, str, str, str]]:
        edges: List[Tuple[str, str, str, str]] = []
        seen = set()

        def add_edge(src: str, tgt: str, rel: str, detail: str):
            key = (src, tgt, rel, detail)
            if key not in seen and src and tgt:
                seen.add(key)
                edges.append(key)

        # 1. Extract Mermaid diagram edges
        mermaid_blocks = re.findall(r"```mermaid\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
        for block in mermaid_blocks:
            for line in block.splitlines():
                ln = line.strip()
                if not ln or ln.startswith(("graph ", "flowchart ", "subgraph ", "end", "%%")):
                    continue
                m = re.match(r"^(.+?)\s*--+>(?:\|([^|]+)\|)?\s*(.+)$", ln)
                if not m:
                    continue
                lhs, via, rhs = m.group(1), (m.group(2) or "").strip(), m.group(3)
                sources = [self._clean_mermaid_node(s) for s in lhs.split("&")]
                targets = [self._clean_mermaid_node(t) for t in rhs.split("&")]
                for s in sources:
                    for t in targets:
                        add_edge(s, t, "connects_to", via or "mermaid-flow")

        # 2. Extract Markdown table rows (Service inventory first, then Ingress tables, then Queues)
        lines = text.splitlines()
        i = 0
        while i < len(lines) - 2:
            if "|" in lines[i] and re.match(r"^\s*\|?[\s:-]+\|", lines[i + 1]):
                headers = [h.strip().lower() for h in lines[i].strip().strip("|").split("|")]
                j = i + 2
                while j < len(lines) and "|" in lines[j] and lines[j].strip():
                    raw_cols = lines[j].strip().strip("|").split("|")
                    cols = [re.sub(r"[*`]", "", c).strip() for c in raw_cols]
                    if len(cols) >= 2:
                        row = dict(zip(headers, cols))
                        if any("service name" in h for h in headers):
                            svc = cols[0]
                            ns = row.get("namespace", "")
                            port = row.get("container port", row.get("port", ""))
                            desc = row.get("primary function & dependencies", row.get("primary function", cols[-1]))
                            svc_ref = f"{ns}/{svc}" if ns else svc

                            ingress_col = next(
                                (row[h] for h in headers if "ingress" in h or "public domain" in h),
                                ""
                            )
                            if ingress_col and ingress_col.lower() not in {"n/a", "none", "-", "internal"}:
                                target_ref = f"{svc_ref}:{port}" if port else svc_ref
                                add_edge(ingress_col, target_ref, "ingress_route", desc[:200])

                            deps = re.findall(r"\*\*([^*]+)\*\*", lines[j])
                            clean_deps = [re.sub(r"[`]", "", d).strip() for d in deps]
                            dep_str = ", ".join(d for d in clean_deps if d and d != svc) or "workload"
                            add_edge(svc_ref, dep_str, "service_spec", desc[:220])
                        elif any("ingress" in h or "domain" in h for h in headers):
                            host = cols[0]
                            target = cols[1]
                            purpose = cols[2] if len(cols) > 2 else ""
                            add_edge(host, target, "ingress_route", purpose)
                        elif any("queue" in h for h in headers):
                            qname = cols[0]
                            dlq = cols[1] if len(cols) > 1 else ""
                            purpose = cols[-1]
                            add_edge(qname, dlq, "sqs_dlq", purpose)
                    j += 1
                i = j
            else:
                i += 1

        return edges

    def list_docs(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT d.source_path, d.title, d.updated_at,
                       (SELECT COUNT(*) FROM project_chunks c WHERE c.doc_id = d.id) AS chunk_count,
                       (SELECT COUNT(*) FROM service_topology t WHERE t.doc_id = d.id) AS edge_count
                FROM project_docs d
                ORDER BY d.updated_at DESC, d.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_topology(self, filter_term: Optional[str] = None, limit: int = 40, source_path: Optional[str] = None) -> List[Dict[str, Any]]:
        target_source = source_path if source_path is not None else self.get_active_context().get("active_source", "")
        with self._lock, self._connect() as conn:
            if not target_source:
                return []
            if filter_term:
                like = f"%{filter_term.lower()}%"
                rows = conn.execute(
                    """
                    SELECT t.source_node, t.target_node, t.relation, t.detail
                    FROM service_topology t
                    JOIN project_docs d ON d.id = t.doc_id
                    WHERE d.source_path = ?
                      AND (lower(t.source_node) LIKE ? OR lower(t.target_node) LIKE ? OR lower(t.detail) LIKE ?)
                    LIMIT ?
                    """,
                    (target_source, like, like, like, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT t.source_node, t.target_node, t.relation, t.detail
                    FROM service_topology t
                    JOIN project_docs d ON d.id = t.doc_id
                    WHERE d.source_path = ?
                    LIMIT ?
                    """,
                    (target_source, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    def search_context(self, query: str, limit: int = 5) -> Dict[str, Any]:
        active = self.get_active_context()
        if active["mode"] != "doc" or not active["active_source"]:
            return {"query": query, "docs": self.list_docs(), "sections": [], "topology": []}

        active_path = active["active_source"]
        tokens = [
            t for t in re.findall(r"[a-zA-Z0-9_.-]{2,}", query.lower())
            if t not in {"what", "which", "how", "why", "where", "does", "this", "that", "the", "and", "for", "with", "are", "is"}
        ]
        with self._lock, self._connect() as conn:
            chunks = conn.execute(
                """
                SELECT d.source_path, d.title, c.section_title, c.content, c.keywords
                FROM project_chunks c
                JOIN project_docs d ON d.id = c.doc_id
                WHERE d.source_path = ?
                """,
                (active_path,),
            ).fetchall()

            scored: List[Tuple[int, Dict[str, Any]]] = []
            for row in chunks:
                title_l = row["section_title"].lower()
                content_l = row["content"].lower()
                kw_l = row["keywords"].lower()
                score = 0
                for tok in tokens:
                    if tok in title_l:
                        score += 5
                    if tok in kw_l:
                        score += 2
                    if tok in content_l:
                        score += 1
                if not tokens or score > 0:
                    scored.append((
                        score,
                        {
                            "source_path": row["source_path"],
                            "doc_title": row["title"],
                            "section_title": row["section_title"],
                            "content": row["content"][:1600],
                        },
                    ))

            scored.sort(key=lambda x: x[0], reverse=True)
            top_chunks = [item for _, item in scored[:limit]]

            topo_rows = conn.execute(
                """
                SELECT t.source_node, t.target_node, t.relation, t.detail
                FROM service_topology t
                JOIN project_docs d ON d.id = t.doc_id
                WHERE d.source_path = ?
                """,
                (active_path,),
            ).fetchall()
            matching_edges = []
            for r in topo_rows:
                blob = f"{r['source_node']} {r['target_node']} {r['relation']} {r['detail']}".lower()
                if not tokens or any(tok in blob for tok in tokens):
                    matching_edges.append(dict(r))

            return {
                "query": query,
                "docs": self.list_docs(),
                "sections": top_chunks,
                "topology": matching_edges[:20],
            }

    def get_architecture_summary(self) -> Dict[str, Any]:
        docs = self.list_docs()
        active = self.get_active_context()
        active_path = active["active_source"] if active["mode"] == "doc" else None
        with self._lock, self._connect() as conn:
            if active_path:
                overview_row = conn.execute(
                    """
                    SELECT d.title, c.section_title, c.content
                    FROM project_chunks c
                    JOIN project_docs d ON d.id = c.doc_id
                    WHERE d.source_path = ?
                    ORDER BY c.id ASC
                    LIMIT 2
                    """,
                    (active_path,),
                ).fetchall()
                ingress_edges = conn.execute(
                    """
                    SELECT t.source_node, t.target_node, t.detail
                    FROM service_topology t
                    JOIN project_docs d ON d.id = t.doc_id
                    WHERE d.source_path = ? AND t.relation = 'ingress_route'
                    LIMIT 25
                    """,
                    (active_path,),
                ).fetchall()
                service_edges = conn.execute(
                    """
                    SELECT t.source_node, t.target_node, t.relation, t.detail
                    FROM service_topology t
                    JOIN project_docs d ON d.id = t.doc_id
                    WHERE d.source_path = ? AND t.relation IN ('service_spec', 'connects_to', 'sqs_dlq')
                    LIMIT 50
                    """,
                    (active_path,),
                ).fetchall()
                active_title = overview_row[0]["title"] if overview_row else active_path
            else:
                overview_row = []
                ingress_edges = []
                service_edges = []
                active_title = "Live Cluster Auto-Discovery"

        overview_text = "\n\n".join(r["content"][:500] for r in overview_row) if overview_row else ""
        return {
            "mode": active["mode"],
            "active_source": active["active_source"],
            "docs": docs,
            "project_title": active_title,
            "overview_excerpt": overview_text[:900],
            "ingress_routes": [dict(r) for r in ingress_edges],
            "service_connections": [dict(r) for r in service_edges],
        }

    def build_live_cluster_context(self, k8s_gateway: Any, namespace: Optional[str] = "all") -> Dict[str, Any]:
        """Synthesize live architecture & topology directly from the connected Kubernetes cluster."""
        docs = self.list_docs()
        ns_scope = (namespace or getattr(k8s_gateway, "default_namespace", "all") or "all").strip()
        is_all = ns_scope.lower() in {"all", "*", "", "all namespaces"}
        effective_ns = "all" if is_all else ns_scope
        if not k8s_gateway:
            return {
                "mode": "live",
                "active_source": "",
                "docs": docs,
                "project_title": "Live Cluster Auto-Discovery (no cluster gateway connected)",
                "overview_excerpt": "No context document is selected and cluster gateway is unavailable.",
                "ingress_routes": [],
                "service_connections": [],
                "topology": [],
                "namespaces": [],
            }

        system_ns = {"kube-system", "kube-public", "kube-node-lease"}
        all_ns = k8s_gateway.get_namespaces() or []
        app_ns = [n for n in all_ns if n and n not in system_ns] if is_all else [effective_ns]

        ingresses = k8s_gateway.get_ingresses(namespace=effective_ns) or []
        gateway_routes = k8s_gateway.get_gateway_routes(namespace=effective_ns) or [] if hasattr(k8s_gateway, "get_gateway_routes") else []
        services = k8s_gateway.get_services(namespace=effective_ns) or []
        deployments = k8s_gateway.get_all_deployments(namespace=effective_ns) or []

        # Focus on application namespaces when scanning all namespaces unless only system namespaces exist
        use_filter = is_all and bool(app_ns)
        if use_filter:
            ingresses = [i for i in ingresses if i.get("namespace") not in system_ns]
            gateway_routes = [g for g in gateway_routes if g.get("namespace") not in system_ns]
            services = [s for s in services if s.get("namespace") not in system_ns]
            deployments = [d for d in deployments if d.get("namespace") not in system_ns]

        dep_by_ns_name: Dict[Tuple[str, str], Dict[str, Any]] = {
            (d.get("namespace", ""), d.get("name", "")): d for d in deployments
        }

        ingress_routes: List[Dict[str, Any]] = []
        for item in ingresses + gateway_routes:
            ns = item.get("namespace", "default")
            item_name = item.get("name", "route")
            item_kind = item.get("kind", "Ingress")
            item_class = item.get("ingress_class", "default")
            routes = item.get("routes") or []
            if routes:
                for rt in routes[:10]:
                    if isinstance(rt, dict):
                        host = rt.get("host") or "*"
                        path = rt.get("path") or "/"
                        backend = rt.get("backend") or "unknown"
                        source_node = f"{host}{path}" if path != "/" else host
                    else:
                        rt_str = str(rt)
                        if "->" in rt_str:
                            left, right = rt_str.split("->", 1)
                            source_node = left.strip()
                            backend = right.strip()
                        else:
                            source_node = ", ".join(item.get("hosts") or ["*"])
                            backend = rt_str
                    target_val = backend if "/" in backend else f"{ns}/{backend}"
                    ingress_routes.append({
                        "source_node": source_node,
                        "target_node": target_val,
                        "relation": "ingress_route",
                        "detail": f"{item_kind}={ns}/{item_name} | class={item_class}",
                    })
            else:
                hosts = ", ".join(item.get("hosts") or ["*"])
                ingress_routes.append({
                    "source_node": hosts,
                    "target_node": f"{ns}/{item_name}",
                    "relation": "ingress_route",
                    "detail": f"{item_kind}={ns}/{item_name} | class={item_class}",
                })

        service_connections: List[Dict[str, Any]] = []
        matched_deployments = set()
        for svc in services[:40]:
            ns = svc.get("namespace", "default")
            svc_name = svc.get("name", "")
            if ns == "default" and svc_name == "kubernetes":
                continue
            formatted_ports = []
            for p in (svc.get("ports") or []):
                if isinstance(p, dict):
                    port_num = p.get("port", "")
                    tgt_port = p.get("target_port", "")
                    proto = p.get("protocol", "TCP")
                    formatted_ports.append(
                        f"{port_num}->{tgt_port}/{proto}" if tgt_port and str(tgt_port) != str(port_num) else f"{port_num}/{proto}"
                    )
                else:
                    formatted_ports.append(str(p))
            ports = ", ".join(formatted_ports) or "none"
            svc_type = svc.get("type", "ClusterIP")
            cip = svc.get("cluster_ip", "-")

            # Heuristic match between Service and Deployment within the same namespace
            dep = dep_by_ns_name.get((ns, svc_name))
            if not dep:
                for (dns, dname), candidate in dep_by_ns_name.items():
                    if dns == ns and (dname in svc_name or svc_name in dname):
                        dep = candidate
                        break

            if dep:
                matched_deployments.add((ns, dep.get("name", "")))
                target_node = f"{ns}/{dep['name']} ({dep.get('replicas_ready', 0)}/{dep.get('replicas_desired', 0)} ready)"
                detail = f"type={svc_type} | ports={ports} | cluster_ip={cip} | image={dep.get('image', 'unknown')}"
            else:
                target_node = f"ports: {ports}"
                detail = f"type={svc_type} | cluster_ip={cip}"

            service_connections.append({
                "source_node": f"{ns}/{svc_name}",
                "target_node": target_node,
                "relation": "service_spec",
                "detail": detail,
            })

        for dep in deployments[:30]:
            ns = dep.get("namespace", "default")
            dname = dep.get("name", "")
            if (ns, dname) in matched_deployments:
                continue
            service_connections.append({
                "source_node": f"{ns}/{dname}",
                "target_node": dep.get("image", "container"),
                "relation": "connects_to",
                "detail": (
                    f"Deployment {dep.get('replicas_ready', 0)}/{dep.get('replicas_desired', 0)} ready | "
                    f"strategy={dep.get('strategy', 'RollingUpdate')}"
                ),
            })

        ns_label = ", ".join(app_ns[:8]) + ("..." if len(app_ns) > 8 else "") if app_ns else "none"
        hosts_summary = sorted({r["source_node"] for r in ingress_routes if r.get("source_node")})
        dep_summary = ", ".join(f"{d.get('namespace')}/{d.get('name')}" for d in deployments[:8])
        overview = (
            f"Live cluster auto-discovery across namespaces: {ns_label}. "
            f"Discovered {len(deployments)} deployments ({dep_summary or 'none'}), "
            f"{len(services)} services, {len(ingresses)} Ingress, and {len(gateway_routes)} Gateway/Istio resources"
            + (f" serving hosts: {', '.join(hosts_summary[:6])}." if hosts_summary else ".")
        )
        scope_label = "all namespaces" if is_all else effective_ns
        return {
            "mode": "live",
            "active_source": "",
            "docs": docs,
            "project_title": f"Live Cluster Auto-Discovery ({scope_label})",
            "overview_excerpt": overview,
            "ingress_routes": ingress_routes[:25],
            "service_connections": service_connections[:50],
            "topology": (ingress_routes + service_connections)[:60],
            "namespaces": all_ns,
        }

    def get_effective_context(self, k8s_gateway: Any = None, namespace: str = "all") -> Dict[str, Any]:
        """Return selected doc context or live cluster auto-discovery context."""
        active = self.get_active_context()
        if active["mode"] == "doc":
            summary = self.get_architecture_summary()
            summary["topology"] = self.get_topology(limit=60, source_path=active["active_source"])
            return summary
        return self.build_live_cluster_context(k8s_gateway, namespace=namespace)

    def search_effective_context(
        self,
        query: str,
        k8s_gateway: Any = None,
        namespace: str = "all",
        limit: int = 5,
    ) -> Dict[str, Any]:
        """Search active doc context or filter live cluster discovery context."""
        active = self.get_active_context()
        if active["mode"] == "doc":
            res = self.search_context(query, limit=limit)
            res["mode"] = "doc"
            res["active_source"] = active["active_source"]
            return res

        live = self.build_live_cluster_context(k8s_gateway, namespace=namespace)
        tokens = [
            t for t in re.findall(r"[a-zA-Z0-9_.-]{2,}", query.lower())
            if t not in {"what", "which", "how", "why", "where", "does", "this", "that", "the", "and", "for", "with", "are", "is"}
        ]
        all_edges = live.get("ingress_routes", []) + live.get("service_connections", [])
        matching_edges = []
        for edge in all_edges:
            blob = f"{edge.get('source_node', '')} {edge.get('target_node', '')} {edge.get('relation', '')} {edge.get('detail', '')}".lower()
            if not tokens or any(tok in blob for tok in tokens):
                matching_edges.append(edge)
        if not matching_edges:
            matching_edges = all_edges[:20]

        sections = [
            {
                "source_path": "live-cluster",
                "doc_title": live["project_title"],
                "section_title": "Live Cluster Overview",
                "content": live["overview_excerpt"],
            }
        ]
        return {
            "mode": "live",
            "active_source": "",
            "query": query,
            "docs": live["docs"],
            "sections": sections[:limit],
            "topology": matching_edges[:20],
        }

    # ------------------------------------------------------------------
    # Persistent Sessions (Last N retained), Traces, and Action Audit Logs
    # ------------------------------------------------------------------
    @staticmethod
    def _max_sessions() -> int:
        try:
            return max(1, int(os.getenv("KUBEPILOT_MAX_SESSIONS", "3") or "3"))
        except ValueError:
            return 3

    def load_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT state_json, updated_at FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row:
                try:
                    data = json.loads(row["state_json"])
                    if isinstance(data, dict):
                        data.setdefault("updated_at", row["updated_at"])
                    return data
                except Exception:
                    return None
        return None

    def save_session(self, session_id: str, state: Dict[str, Any]):
        now = self._now_iso()
        max_keep = self._max_sessions()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (session_id, state_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at
                """,
                (session_id, json.dumps(state, default=str), now),
            )
            conn.execute(
                """
                DELETE FROM chat_sessions
                WHERE session_id NOT IN (
                    SELECT session_id FROM chat_sessions
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT ?
                )
                """,
                (max_keep,),
            )

    def list_sessions(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        max_keep = limit or self._max_sessions()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_id, state_json, updated_at
                FROM chat_sessions
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (max_keep,),
            ).fetchall()

        sessions: List[Dict[str, Any]] = []
        for row in rows:
            try:
                state = json.loads(row["state_json"])
            except Exception:
                state = {}
            ui_msgs = state.get("ui_messages") or []
            history = state.get("history") or []
            first_user = next((m.get("content", "") for m in history if m.get("role") == "user"), "")
            last_user = next((m.get("content", "") for m in reversed(history) if m.get("role") == "user"), "")
            title = (state.get("title") or first_user or row["session_id"]).strip()
            if len(title) > 46:
                title = title[:43] + "..."
            sessions.append({
                "session_id": row["session_id"],
                "title": title,
                "updated_at": row["updated_at"],
                "message_count": len(ui_msgs) if ui_msgs else len(history),
                "last_pod": state.get("last_pod"),
                "last_deployment": state.get("last_deployment"),
                "last_namespace": state.get("last_namespace"),
                "context_summary": state.get("context_summary", ""),
                "preview": last_user[:80] if last_user else "",
            })
        return sessions

    def delete_session(self, session_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))
            return cur.rowcount > 0

    def record_trace(self, trace_entry: Dict[str, Any]):
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO telemetry_traces (
                    trace_id, session_id, timestamp, provider, model, user_query,
                    latency_ms, prompt_tokens, completion_tokens, total_tokens,
                    cost_usd, tools_called_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_entry["trace_id"],
                    trace_entry["session_id"],
                    trace_entry["timestamp"],
                    trace_entry.get("provider", "local"),
                    trace_entry["model"],
                    trace_entry["user_query"],
                    trace_entry["latency_ms"],
                    trace_entry["prompt_tokens"],
                    trace_entry["completion_tokens"],
                    trace_entry["total_tokens"],
                    trace_entry["cost_usd"],
                    json.dumps(trace_entry.get("tools_called", [])),
                    trace_entry.get("status", "SUCCESS"),
                ),
            )

    def backfill_trace_costs(self, rate_resolver: Any) -> int:
        updated = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trace_id, provider, model, prompt_tokens, completion_tokens
                FROM telemetry_traces
                WHERE COALESCE(cost_usd, 0.0) = 0.0
                  AND lower(COALESCE(provider, 'local')) NOT IN ('local', 'ollama')
                """
            ).fetchall()
            for r in rows:
                in_rate, out_rate = rate_resolver(r["model"], r["provider"])
                if in_rate > 0.0 or out_rate > 0.0:
                    cost = round((r["prompt_tokens"] / 1000.0) * in_rate + (r["completion_tokens"] / 1000.0) * out_rate, 6)
                    if cost > 0.0:
                        conn.execute(
                            "UPDATE telemetry_traces SET cost_usd = ? WHERE trace_id = ?",
                            (cost, r["trace_id"]),
                        )
                        updated += 1
        return updated

    def get_trace_summary(self, limit: int = 15) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            agg = conn.execute(
                """
                SELECT COUNT(*) AS total_queries,
                       COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd
                FROM telemetry_traces
                """
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM telemetry_traces ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            ).fetchall()

        recent = []
        for r in rows:
            d = dict(r)
            d["tools_called"] = json.loads(d.pop("tools_called_json", "[]"))
            recent.append(d)

        avg_lat = round(sum(t["latency_ms"] for t in recent[:10]) / max(len(recent[:10]), 1), 2) if recent else 0.0
        return {
            "total_queries": agg["total_queries"],
            "total_prompt_tokens": agg["total_prompt_tokens"],
            "total_completion_tokens": agg["total_completion_tokens"],
            "total_tokens": agg["total_tokens"],
            "total_cost_usd": round(float(agg["total_cost_usd"]), 4),
            "avg_latency_ms": avg_lat,
            "recent_traces": recent,
        }

    def record_audit(self, action: Dict[str, Any], result: Dict[str, Any]):
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO action_audit_log (timestamp, action_type, target, namespace, params_json, success, message)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._now_iso(),
                    action.get("action_type", ""),
                    action.get("target", ""),
                    action.get("namespace", ""),
                    json.dumps(action.get("params") or {}),
                    1 if result.get("success") else 0,
                    result.get("message") or result.get("error") or "",
                ),
            )

    def get_audit_log(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM action_audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["params"] = json.loads(d.pop("params_json", "{}"))
                d["success"] = bool(d["success"])
                out.append(d)
            return out


context_store = ProjectContextStore()
