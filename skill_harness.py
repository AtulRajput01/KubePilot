import os
import re
import glob
import difflib
import threading
from typing import Dict, List, Any, Optional, Tuple


class SkillHarness:
    """
    Loads KubePilot SKILL.md modules, selects relevant skills per query (progressive disclosure),
    injects structured playbooks into agent prompts, and enforces tool-first grounding checks.
    """

    CONVERSATIONAL_ONLY = {
        "hey", "hi", "hello", "hola", "yo", "sup", "thanks", "thank", "you", "ok", "okay", "cool", "great"
    }

    CREDENTIAL_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
        ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
        ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
        ("Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
        ("OpenAI/DeepSeek Key", re.compile(r"\bsk-(?!lf-)[A-Za-z0-9_-]{24,}\b")),
        ("Langfuse Secret Key", re.compile(r"\bsk-lf-[0-9a-fA-F-]{20,}\b")),
        ("Langfuse Public Key", re.compile(r"\bpk-lf-[0-9a-fA-F-]{20,}\b")),
        ("GitHub PAT", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{25,}\b")),
        ("Private Key PEM", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    )

    @classmethod
    def redact_sensitive_text(cls, text: str) -> Tuple[str, List[str]]:
        """Redact real-looking credential patterns from text and return (redacted, found_labels)."""
        redacted = text or ""
        findings: List[str] = []
        for label, pattern in cls.CREDENTIAL_PATTERNS:
            def _repl(match):
                val = match.group(0)
                if "SYNTHETIC_" in val or "EXAMPLE" in val.upper() or "TEST_ONLY" in val.upper():
                    return val
                findings.append(f"{label} ({val[:6]}...)")
                return "[REDACTED_CREDENTIAL]"

            redacted = pattern.sub(_repl, redacted)
        return redacted, findings

    def __init__(self, skills_dir: Optional[str] = None):
        default_dir = os.path.join(os.path.dirname(__file__), "skills")
        self.skills_dir = skills_dir or os.getenv("KUBEPILOT_SKILLS_DIR", default_dir)
        self._lock = threading.RLock()
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    @staticmethod
    def _parse_frontmatter(raw_text: str, fallback_name: str) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "name": fallback_name,
            "description": "",
            "always_on": False,
            "priority": 50,
            "triggers": [],
            "recommended_tools": [],
        }
        body = raw_text.strip()
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw_text, flags=re.DOTALL)
        if not m:
            return {**meta, "body": body}

        fm_text, body = m.group(1), m.group(2).strip()
        current_list_key: Optional[str] = None
        for raw_line in fm_text.splitlines():
            line = raw_line.rstrip()
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("- ") and current_list_key in {"triggers", "recommended_tools"}:
                val = stripped[2:].strip().strip('"').strip("'").lower() if current_list_key == "triggers" else stripped[2:].strip().strip('"').strip("'")
                if val:
                    meta[current_list_key].append(val)
                continue
            if ":" in stripped:
                key, val = stripped.split(":", 1)
                key = key.strip().lower()
                val = val.strip()
                current_list_key = None
                if val == "[]" and key in {"triggers", "recommended_tools"}:
                    meta[key] = []
                elif not val and key in {"triggers", "recommended_tools"}:
                    current_list_key = key
                elif key == "always_on":
                    meta["always_on"] = val.lower() in {"true", "1", "yes"}
                elif key == "priority":
                    try:
                        meta["priority"] = int(val)
                    except ValueError:
                        pass
                elif key in {"name", "description"}:
                    meta[key] = val.strip('"').strip("'")
        return {**meta, "body": body}

    def load_all_skills(self) -> List[Dict[str, Any]]:
        pattern = os.path.join(self.skills_dir, "*", "SKILL.md")
        paths = sorted(glob.glob(pattern))
        loaded: List[Dict[str, Any]] = []
        with self._lock:
            seen_paths = set(paths)
            for stale in [p for p in self._cache if p not in seen_paths]:
                self._cache.pop(stale, None)

            for path in paths:
                try:
                    mtime = os.path.getmtime(path)
                    cached = self._cache.get(path)
                    if cached and cached[0] == mtime:
                        loaded.append(cached[1])
                        continue
                    with open(path, "r", encoding="utf-8") as f:
                        raw = f.read()
                    folder_name = os.path.basename(os.path.dirname(path))
                    parsed = self._parse_frontmatter(raw, fallback_name=f"kubepilot-{folder_name}")
                    parsed["path"] = os.path.relpath(path, os.path.dirname(self.skills_dir))
                    self._cache[path] = (mtime, parsed)
                    loaded.append(parsed)
                except Exception:
                    continue

        loaded.sort(key=lambda s: (not s["always_on"], -s["priority"], s["name"]))
        return loaded

    def list_skills(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": s["name"],
                "description": s["description"],
                "always_on": s["always_on"],
                "priority": s["priority"],
                "triggers": s["triggers"],
                "recommended_tools": s["recommended_tools"],
                "path": s.get("path", ""),
            }
            for s in self.load_all_skills()
        ]

    def select_skills(self, query: str, write_mode: bool = False, max_specialized: int = 2) -> List[Dict[str, Any]]:
        all_skills = self.load_all_skills()
        q_lower = (query or "").lower()
        raw_words = set(re.findall(r"[a-zA-Z0-9_-]{2,}", q_lower))

        all_triggers = sorted({t for s in all_skills for t in s.get("triggers", [])})
        norm_words = set(raw_words)
        for w in raw_words:
            if len(w) >= 4 and w not in all_triggers:
                close = difflib.get_close_matches(w, all_triggers, n=1, cutoff=0.72)
                if close:
                    norm_words.add(close[0])

        always_skills = [s for s in all_skills if s["always_on"]]
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for s in all_skills:
            if s["always_on"]:
                continue
            triggers = s.get("triggers", [])
            hits = sum(1 for t in triggers if t in norm_words or (len(t) > 3 and t in q_lower))
            if hits > 0:
                score = hits * 10 + s["priority"] // 10
                if write_mode and "rbac" in s["name"]:
                    score += 5
                scored.append((score, s))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        selected = list(always_skills) + [s for _, s in scored[:max_specialized]]
        return selected

    @staticmethod
    def format_prompt_block(selected_skills: List[Dict[str, Any]]) -> str:
        if not selected_skills:
            return ""
        sections = []
        for s in selected_skills:
            tools_str = ", ".join(s.get("recommended_tools") or [])
            header = f"### Skill: {s['name']}" + (f" (tools: {tools_str})" if tools_str else "")
            sections.append(f"{header}\n{s['body'][:1400]}")
        return "\n\nActive KubePilot Skill Harness & Grounding Rules:\n" + "\n\n".join(sections)

    def requires_grounding_tools(self, query: str, selected_skills: List[Dict[str, Any]]) -> bool:
        q_lower = (query or "").lower().strip()
        raw_words = set(re.findall(r"\b\w+\b", q_lower))
        if not raw_words or raw_words.issubset(self.CONVERSATIONAL_ONLY):
            return False
        if any(phrase in q_lower for phrase in (
            "who are you", "what can you do", "where did we leave off", "recap", "session summary"
        )):
            return False
        # Require at least one tool call if a specialized diagnostic/context/traffic/rbac skill activated
        if any(not s["always_on"] for s in selected_skills):
            return True
        return bool(raw_words.intersection({
            "pod", "pods", "deployment", "deployments", "service", "services", "ingress",
            "node", "nodes", "cluster", "event", "events", "log", "logs", "metric", "metrics",
            "secret", "secrets", "config", "namespace", "pvc", "health", "status", "why"
        }))

    def check_grounding_compliance(
        self, query: str, tools_called: List[str], selected_skills: List[Dict[str, Any]]
    ) -> Optional[str]:
        if tools_called:
            return None
        if not self.requires_grounding_tools(query, selected_skills):
            return None
        rec_tools = sorted({t for s in selected_skills for t in s.get("recommended_tools", [])})
        tools_hint = ", ".join(rec_tools[:8]) if rec_tools else "get_cluster_health_summary, get_pods, get_project_architecture"
        return (
            "GROUNDING CHECK FAILED: Do NOT answer cluster, architecture, or diagnostic questions from memory. "
            f"Call relevant tools first ({tools_hint}) and cite the observed tool results in your response."
        )


skill_harness = SkillHarness()
