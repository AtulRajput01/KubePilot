import os
import hmac
import json
import time
import base64
import hashlib
import http.cookies
from typing import Dict, Any, Optional, Tuple


COOKIE_NAME = "kubepilot_session"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    padding = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + padding).encode("ascii"))


class PortalAuthManager:
    """
    Stateless HMAC-SHA256 cookie authentication backed by Kubernetes ConfigMap/Secret env vars:
      - KUBEPILOT_AUTH_ENABLED: "true" / "false" (auto-enabled when KUBEPILOT_AUTH_PASSWORD is set)
      - KUBEPILOT_AUTH_USERNAME: predefined login username (default: "admin")
      - KUBEPILOT_AUTH_PASSWORD: predefined login password (stored in secret.yaml)
      - KUBEPILOT_AUTH_TTL_SECONDS: session cookie lifetime in seconds (default: 43200 / 12h)
      - KUBEPILOT_AUTH_SECRET: optional signing secret override
    """

    @staticmethod
    def _env(name: str, default: str = "") -> str:
        val = os.getenv(name)
        return val.strip() if val is not None else default

    def get_credentials(self) -> Tuple[str, str]:
        username = self._env("KUBEPILOT_AUTH_USERNAME", "admin") or "admin"
        password = self._env("KUBEPILOT_AUTH_PASSWORD", "")
        return username, password

    def is_enabled(self) -> bool:
        flag = self._env("KUBEPILOT_AUTH_ENABLED", "").lower()
        if flag in {"true", "1", "yes", "on"}:
            return True
        if flag in {"false", "0", "no", "off"}:
            return False
        _, password = self.get_credentials()
        return bool(password)

    def is_misconfigured(self) -> bool:
        _, password = self.get_credentials()
        return self.is_enabled() and not password

    def get_ttl_seconds(self) -> int:
        try:
            return max(300, int(self._env("KUBEPILOT_AUTH_TTL_SECONDS", "43200") or "43200"))
        except ValueError:
            return 43200

    def _signing_key(self) -> bytes:
        username, password = self.get_credentials()
        explicit = self._env("KUBEPILOT_AUTH_SECRET", "")
        seed = explicit or f"kubepilot-auth::{username}::{password}"
        return hashlib.sha256(seed.encode("utf-8")).digest()

    def verify_credentials(self, username: str, password: str) -> Tuple[bool, str]:
        if self.is_misconfigured():
            return False, "Authentication is enabled but KUBEPILOT_AUTH_PASSWORD is not set in Secret/env."
        expected_user, expected_pass = self.get_credentials()
        user_ok = hmac.compare_digest((username or "").strip().encode("utf-8"), expected_user.encode("utf-8"))
        pass_ok = hmac.compare_digest((password or "").encode("utf-8"), expected_pass.encode("utf-8"))
        if user_ok and pass_ok:
            return True, expected_user
        return False, "Invalid username or password."

    def create_token(self, username: str) -> str:
        now = int(time.time())
        payload = {"u": username, "iat": now, "exp": now + self.get_ttl_seconds()}
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self._signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest()
        return f"{payload_b64}.{_b64url_encode(sig)}"

    def verify_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token or self.is_misconfigured():
            return None
        try:
            payload_b64, sig_b64 = token.strip().split(".", 1)
            expected_sig = hmac.new(self._signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest()
            provided_sig = _b64url_decode(sig_b64)
            if not hmac.compare_digest(expected_sig, provided_sig):
                return None
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            if int(payload.get("exp", 0)) < int(time.time()):
                return None
            expected_user, _ = self.get_credentials()
            if not hmac.compare_digest(str(payload.get("u", "")).encode("utf-8"), expected_user.encode("utf-8")):
                return None
            return payload
        except Exception:
            return None

    @staticmethod
    def extract_token(cookie_header: Optional[str] = None, auth_header: Optional[str] = None) -> Optional[str]:
        if auth_header and auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        if cookie_header:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_header)
            except Exception:
                return None
            morsel = jar.get(COOKIE_NAME)
            if morsel and morsel.value:
                return morsel.value
        return None

    def get_auth_status(self, cookie_header: Optional[str] = None, auth_header: Optional[str] = None) -> Dict[str, Any]:
        if not self.is_enabled():
            return {"auth_enabled": False, "authenticated": True, "username": None, "misconfigured": False}
        if self.is_misconfigured():
            return {"auth_enabled": True, "authenticated": False, "username": None, "misconfigured": True}
        token = self.extract_token(cookie_header=cookie_header, auth_header=auth_header)
        payload = self.verify_token(token)
        if payload:
            return {"auth_enabled": True, "authenticated": True, "username": payload["u"], "misconfigured": False}
        return {"auth_enabled": True, "authenticated": False, "username": None, "misconfigured": False}


auth_manager = PortalAuthManager()
