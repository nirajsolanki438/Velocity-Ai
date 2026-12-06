"""Supabase authentication, device-lock enforcement, and Admin user management for VELOCITY AI."""

import hashlib
import json
import logging
import os
import platform
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.paths import AUTH_SESSION_PATH

logger = logging.getLogger(__name__)

SUPABASE_URL = os.environ.get("VELOCITY_SUPABASE_URL", "https://qemasuhszpozpdvscptg.supabase.co").rstrip("/")
SUPABASE_PUBLISHABLE_KEY = os.environ.get(
    "VELOCITY_SUPABASE_KEY",
    "sb_publishable_kBrFVp8gK-gFAwpnw9bt9g_0s5fQI-R",
).strip()


def get_device_id() -> str:
    """Return a deterministic machine identifier (Windows MachineGuid SHA-256) for anti-sharing locks."""
    raw_id = ""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                val, _ = winreg.QueryValueEx(key, "MachineGuid")
                if val:
                    raw_id = str(val).strip()
        except Exception:
            raw_id = ""
    if not raw_id:
        import uuid
        raw_id = f"{platform.node()}-{uuid.getnode()}"
    digest = hashlib.sha256(f"velocity-ai:{raw_id}".encode("utf-8")).hexdigest()[:24]
    return f"win_{digest}"


class AuthClient:
    """Client for Supabase Auth + RLS-protected `app_users` device verification & Admin tools."""

    def __init__(self, session_path: Path | str = AUTH_SESSION_PATH):
        self.session_path = Path(session_path)
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self._last_verified: Optional[Dict[str, Any]] = None
        self._last_verified_at: float = 0.0

    def _http(
        self,
        path: str,
        method: str = "GET",
        body: Optional[Dict[str, Any]] = None,
        bearer: Optional[str] = None,
        prefer: Optional[str] = None,
    ) -> tuple[int, Any]:
        url = f"{SUPABASE_URL}{path}"
        headers = {
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Content-Type": "application/json",
        }
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return resp.status, parsed
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {"message": raw}
            return exc.code, parsed
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot reach auth server: {exc.reason}") from exc

    def _load_session(self) -> Optional[Dict[str, Any]]:
        if not self.session_path.exists():
            return None
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("access_token") and data.get("refresh_token"):
                return data
        except Exception:
            pass
        return None

    def _save_session(self, data: Dict[str, Any]):
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _clear_session(self):
        self._last_verified = None
        self._last_verified_at = 0.0
        try:
            if self.session_path.exists():
                self.session_path.unlink()
        except OSError:
            pass

    @staticmethod
    def _extract_error(payload: Any, fallback: str = "Authentication failed") -> str:
        if isinstance(payload, dict):
            return str(
                payload.get("error_description")
                or payload.get("msg")
                or payload.get("message")
                or payload.get("error")
                or fallback
            )
        return fallback

    def _refresh_tokens(self, session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        rt = str(session.get("refresh_token") or "").strip()
        if not rt:
            return None
        status, data = self._http(
            "/auth/v1/token?grant_type=refresh_token",
            method="POST",
            body={"refresh_token": rt},
        )
        if status == 200 and isinstance(data, dict) and data.get("access_token"):
            expires_in = int(data.get("expires_in") or 3600)
            user = data.get("user") or {}
            updated = {
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token") or rt,
                "expires_at_epoch": time.time() + max(60, expires_in - 60),
                "user_id": user.get("id") or session.get("user_id"),
                "email": user.get("email") or session.get("email"),
            }
            self._save_session(updated)
            return updated
        return None

    def _verify_access_rpc(self, access_token: str) -> tuple[bool, Dict[str, Any]]:
        dev_id = get_device_id()
        status, data = self._http(
            "/rest/v1/rpc/verify_and_register_device",
            method="POST",
            body={"p_device_id": dev_id},
            bearer=access_token,
        )
        if status == 200 and isinstance(data, dict):
            if data.get("allowed"):
                return True, {**data, "device_id": dev_id}
            return False, {**data, "device_id": dev_id}
        if status in (401, 403):
            return False, {"allowed": False, "reason": "Session expired — please sign in again."}
        return False, {"allowed": False, "reason": self._extract_error(data, "Verification failed")}

    def _ensure_valid_session(self, force_remote: bool = False) -> Dict[str, Any]:
        """Load saved session, refresh JWT if needed, and check Supabase approval + device lock."""
        if (
            not force_remote
            and self._last_verified
            and (time.time() - self._last_verified_at) < 45.0
        ):
            return dict(self._last_verified)

        session = self._load_session()
        if not session:
            return {"authenticated": False, "allowed": False, "device_id": get_device_id()}

        now = time.time()
        try:
            if float(session.get("expires_at_epoch") or 0) <= now:
                refreshed = self._refresh_tokens(session)
                if not refreshed:
                    self._clear_session()
                    return {
                        "authenticated": False,
                        "allowed": False,
                        "device_id": get_device_id(),
                        "error": "Session expired — please sign in again.",
                    }
                session = refreshed

            ok, info = self._verify_access_rpc(session["access_token"])
            if not ok and "expired" in str(info.get("reason", "")).lower():
                refreshed = self._refresh_tokens(session)
                if refreshed:
                    session = refreshed
                    ok, info = self._verify_access_rpc(session["access_token"])

            if not ok:
                self._clear_session()
                return {
                    "authenticated": False,
                    "allowed": False,
                    "device_id": get_device_id(),
                    "error": info.get("reason") or "Access denied",
                }

            result = {
                "authenticated": True,
                "allowed": True,
                "user_id": session.get("user_id"),
                "email": info.get("email") or session.get("email"),
                "role": info.get("role") or "friend",
                "expires_at": info.get("expires_at"),
                "device_id": get_device_id(),
            }
            self._last_verified = result
            self._last_verified_at = time.time()
            return dict(result)
        except ConnectionError as exc:
            return {
                "authenticated": False,
                "allowed": False,
                "offline": True,
                "device_id": get_device_id(),
                "error": str(exc),
            }

    def get_session_status(self, force_remote: bool = True) -> Dict[str, Any]:
        return self._ensure_valid_session(force_remote=force_remote)

    def login(self, email: str, password: str) -> Dict[str, Any]:
        clean_email = (email or "").strip().lower()
        if not clean_email or not password:
            raise ValueError("Email and password are required.")
        status, data = self._http(
            "/auth/v1/token?grant_type=password",
            method="POST",
            body={"email": clean_email, "password": password},
        )
        if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
            msg = self._extract_error(data, "Invalid email or password")
            if "email not confirmed" in msg.lower():
                msg = "Email not confirmed yet. Click the confirmation link in your inbox or ask Admin to confirm your user in Supabase."
            raise PermissionError(msg)

        ok, info = self._verify_access_rpc(data["access_token"])
        if not ok:
            raise PermissionError(str(info.get("reason") or "Access not approved by Admin."))

        expires_in = int(data.get("expires_in") or 3600)
        user = data.get("user") or {}
        saved = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or "",
            "expires_at_epoch": time.time() + max(60, expires_in - 60),
            "user_id": user.get("id"),
            "email": info.get("email") or user.get("email") or clean_email,
        }
        self._save_session(saved)
        result = {
            "authenticated": True,
            "allowed": True,
            "user_id": saved["user_id"],
            "email": saved["email"],
            "role": info.get("role") or "friend",
            "expires_at": info.get("expires_at"),
            "device_id": get_device_id(),
        }
        self._last_verified = result
        self._last_verified_at = time.time()
        return dict(result)

    def signup(self, email: str, password: str) -> Dict[str, Any]:
        clean_email = (email or "").strip().lower()
        if not clean_email or len(password or "") < 6:
            raise ValueError("Enter a valid email and a password of at least 6 characters.")
        status, data = self._http(
            "/auth/v1/signup",
            method="POST",
            body={"email": clean_email, "password": password},
        )
        if status not in (200, 201):
            raise ValueError(self._extract_error(data, "Could not create account"))
        return {
            "ok": True,
            "email": clean_email,
            "message": "Account created! Confirm email if prompted, then ask the Admin to activate your access.",
        }

    def logout(self):
        session = self._load_session()
        if session and session.get("access_token"):
            try:
                self._http("/auth/v1/logout", method="POST", bearer=session["access_token"])
            except Exception:
                pass
        self._clear_session()

    def require_active_access(self) -> Dict[str, Any]:
        status = self._ensure_valid_session(force_remote=False)
        if not status.get("authenticated") or not status.get("allowed"):
            raise PermissionError(str(status.get("error") or "Sign in required to run VELOCITY AI."))
        return status

    def _require_admin_token(self) -> str:
        status = self._ensure_valid_session(force_remote=True)
        if not status.get("authenticated") or not status.get("allowed"):
            raise PermissionError(str(status.get("error") or "Sign in required."))
        if status.get("role") != "admin":
            raise PermissionError("Admin access required.")
        session = self._load_session()
        if not session or not session.get("access_token"):
            raise PermissionError("Missing session token.")
        return str(session["access_token"])

    def admin_list_users(self) -> List[Dict[str, Any]]:
        token = self._require_admin_token()
        status, data = self._http(
            "/rest/v1/app_users?select=*&order=created_at.desc",
            method="GET",
            bearer=token,
        )
        if status != 200 or not isinstance(data, list):
            raise RuntimeError(self._extract_error(data, "Failed to load users"))
        return data

    def admin_add_friend(
        self,
        email: str,
        password: str,
        max_devices: int = 1,
        expires_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        token = self._require_admin_token()
        clean_email = (email or "").strip().lower()
        if not clean_email or len(password or "") < 6:
            raise ValueError("Friend email and password (min 6 chars) are required.")

        s_status, s_data = self._http(
            "/auth/v1/signup",
            method="POST",
            body={"email": clean_email, "password": password},
        )
        if s_status not in (200, 201) or not isinstance(s_data, dict):
            raise ValueError(self._extract_error(s_data, "Failed to register friend account"))

        user_obj = s_data.get("user") if isinstance(s_data.get("user"), dict) else s_data
        uid = (user_obj or {}).get("id") if isinstance(user_obj, dict) else None
        if not uid:
            raise RuntimeError("Supabase did not return new user id. Add user in Supabase Auth first.")

        row = {
            "id": uid,
            "email": clean_email,
            "role": "friend",
            "is_active": True,
            "max_devices": max(1, int(max_devices)),
            "expires_at": expires_at or None,
        }
        r_status, r_data = self._http(
            "/rest/v1/app_users",
            method="POST",
            body=row,
            bearer=token,
            prefer="resolution=merge-duplicates,return=representation",
        )
        if r_status not in (200, 201):
            raise RuntimeError(self._extract_error(r_data, "Created login, but failed adding to app_users"))
        return r_data[0] if isinstance(r_data, list) and r_data else row

    def admin_update_user(
        self,
        user_id: str,
        is_active: Optional[bool] = None,
        max_devices: Optional[int] = None,
        expires_at: Optional[str] = "__UNSET__",
        reset_devices: bool = False,
    ) -> Dict[str, Any]:
        token = self._require_admin_token()
        patch: Dict[str, Any] = {}
        if is_active is not None:
            patch["is_active"] = bool(is_active)
        if max_devices is not None:
            patch["max_devices"] = max(1, int(max_devices))
        if expires_at != "__UNSET__":
            patch["expires_at"] = expires_at or None
        if reset_devices:
            patch["device_ids"] = []
        if not patch:
            raise ValueError("No changes requested.")

        q_id = urllib.parse.quote(user_id, safe="")
        status, data = self._http(
            f"/rest/v1/app_users?id=eq.{q_id}",
            method="PATCH",
            body=patch,
            bearer=token,
            prefer="return=representation",
        )
        if status not in (200, 204):
            raise RuntimeError(self._extract_error(data, "Failed updating user"))
        return data[0] if isinstance(data, list) and data else patch

    def admin_delete_user(self, user_id: str):
        token = self._require_admin_token()
        q_id = urllib.parse.quote(user_id, safe="")
        status, data = self._http(
            f"/rest/v1/app_users?id=eq.{q_id}",
            method="DELETE",
            bearer=token,
        )
        if status not in (200, 204):
            raise RuntimeError(self._extract_error(data, "Failed removing user"))
