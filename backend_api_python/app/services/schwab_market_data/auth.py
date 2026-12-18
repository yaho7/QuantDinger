"""OAuth 2.0 token lifecycle and cross-process encrypted storage for Schwab Market Data."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from filelock import FileLock
import requests

from app.config.data_sources import SchwabMarketDataConfig
from app.utils.credential_crypto import decrypt_credential_blob, encrypt_credential_blob
from app.utils.logger import get_logger

logger = get_logger(__name__)

_PROVIDER_KEY = "schwab_market_data"
_DEFAULT_ACCESS_TTL_SEC = 1800
_DEFAULT_REFRESH_TTL_SEC = 7 * 24 * 3600  # Schwab documented 7-day refresh token lifespan
_DEFAULT_REFRESH_MARGIN_SEC = 120


class SchwabAuthError(RuntimeError):
    """Raised when Schwab OAuth credentials or tokens are missing, expired, or rejected."""

    def __init__(self, message: str, *, status_code: int = 401, needs_reauth: bool = False):
        super().__init__(message)
        self.status_code = int(status_code)
        self.needs_reauth = bool(needs_reauth)


@dataclass
class SchwabTokenState:
    access_token: str = ""
    refresh_token: str = ""
    token_type: str = "Bearer"
    scope: str = ""
    expires_at: float = 0.0
    refresh_expires_at: float = 0.0
    updated_at: float = 0.0

    def access_valid(self, *, now: Optional[float] = None, margin_sec: float = _DEFAULT_REFRESH_MARGIN_SEC) -> bool:
        ts = time.time() if now is None else float(now)
        return bool(self.access_token) and self.expires_at > (ts + max(0.0, float(margin_sec)))

    def refresh_expired(self, *, now: Optional[float] = None) -> bool:
        if not self.refresh_token:
            return True
        if self.refresh_expires_at <= 0:
            return False
        ts = time.time() if now is None else float(now)
        return ts >= self.refresh_expires_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_type": self.token_type or "Bearer",
            "scope": self.scope,
            "expires_at": float(self.expires_at or 0.0),
            "refresh_expires_at": float(self.refresh_expires_at or 0.0),
            "updated_at": float(self.updated_at or 0.0),
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SchwabTokenState":
        if not isinstance(raw, dict):
            return cls()
        # Support schwab-py token file structure: {"creation_timestamp": ..., "token": {...}}
        if isinstance(raw.get("token"), dict) and "access_token" not in raw:
            token = raw["token"]
            creation_ts = float(raw.get("creation_timestamp") or time.time())
            expires_at = float(token.get("expires_at") or (creation_ts + float(token.get("expires_in") or _DEFAULT_ACCESS_TTL_SEC)))
            refresh_expires_at = float(
                token.get("refresh_expires_at")
                or (creation_ts + _DEFAULT_REFRESH_TTL_SEC)
            )
            return cls(
                access_token=str(token.get("access_token") or "").strip(),
                refresh_token=str(token.get("refresh_token") or "").strip(),
                token_type=str(token.get("token_type") or "Bearer").strip(),
                scope=str(token.get("scope") or "").strip(),
                expires_at=expires_at,
                refresh_expires_at=refresh_expires_at,
                updated_at=creation_ts,
            )
        return cls(
            access_token=str(raw.get("access_token") or "").strip(),
            refresh_token=str(raw.get("refresh_token") or "").strip(),
            token_type=str(raw.get("token_type") or "Bearer").strip(),
            scope=str(raw.get("scope") or "").strip(),
            expires_at=float(raw.get("expires_at") or 0.0),
            refresh_expires_at=float(raw.get("refresh_expires_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


def parse_authorization_code(code_or_url: str) -> str:
    """Extract an OAuth authorization code from either a raw code or callback URL."""
    raw = str(code_or_url or "").strip()
    if not raw:
        raise ValueError("Authorization code or callback URL is required")
    if "://" in raw or "code=" in raw:
        query = urlsplit(raw).query if "://" in raw else raw.lstrip("?")
        values = parse_qs(query).get("code") or []
        if values and str(values[0]).strip():
            return str(values[0]).strip()
        raise ValueError("Callback URL does not contain an OAuth 'code' parameter")
    return raw


class SchwabTokenManager:
    """Thread-safe and multi-process safe Schwab OAuth 2.0 token manager."""

    def __init__(
        self,
        *,
        app_key: Optional[str] = None,
        app_secret: Optional[str] = None,
        callback_url: Optional[str] = None,
        oauth_base_url: Optional[str] = None,
        token_path: Optional[str] = None,
        storage_mode: Optional[str] = None,
        timeout: Optional[float] = None,
        refresh_margin_sec: float = _DEFAULT_REFRESH_MARGIN_SEC,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._explicit_app_key = app_key
        self._explicit_app_secret = app_secret
        self._explicit_callback_url = callback_url
        self._explicit_oauth_base_url = oauth_base_url
        self._explicit_token_path = token_path
        self._explicit_storage_mode = storage_mode
        self._explicit_timeout = timeout
        self._refresh_margin_sec = max(10.0, float(refresh_margin_sec))
        self._session = session or requests.Session()
        self._lock = threading.RLock()
        self._state = SchwabTokenState()
        self._bootstrap_loaded = False

    @property
    def app_key(self) -> str:
        return (self._explicit_app_key if self._explicit_app_key is not None else SchwabMarketDataConfig.APP_KEY).strip()

    @property
    def app_secret(self) -> str:
        return (self._explicit_app_secret if self._explicit_app_secret is not None else SchwabMarketDataConfig.APP_SECRET).strip()

    @property
    def callback_url(self) -> str:
        return (self._explicit_callback_url if self._explicit_callback_url is not None else SchwabMarketDataConfig.CALLBACK_URL).strip()

    @property
    def oauth_base_url(self) -> str:
        base = self._explicit_oauth_base_url if self._explicit_oauth_base_url is not None else SchwabMarketDataConfig.OAUTH_BASE_URL
        return str(base or "https://api.schwabapi.com/v1/oauth").rstrip("/")

    @property
    def token_path(self) -> str:
        return (self._explicit_token_path if self._explicit_token_path is not None else SchwabMarketDataConfig.TOKEN_PATH).strip()

    @property
    def storage_mode(self) -> str:
        mode = self._explicit_storage_mode if self._explicit_storage_mode is not None else SchwabMarketDataConfig.TOKEN_STORAGE
        normalized = str(mode or "auto").strip().lower()
        if normalized in {"db", "file", "memory"}:
            return normalized
        return "file" if self.token_path else "db"

    @property
    def timeout(self) -> float:
        if self._explicit_timeout is not None:
            return float(self._explicit_timeout)
        return float(SchwabMarketDataConfig.TIMEOUT)

    @property
    def configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    def _basic_auth_header(self) -> str:
        if not self.configured:
            raise SchwabAuthError(
                "Schwab market data app credentials (SCHWAB_APP_KEY / SCHWAB_APP_SECRET) are not configured",
                status_code=401,
                needs_reauth=True,
            )
        raw = f"{self.app_key}:{self.app_secret}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def build_authorize_url(self, *, state: str = "") -> str:
        if not self.app_key:
            raise SchwabAuthError("SCHWAB_APP_KEY is required to build Schwab OAuth URL", status_code=401, needs_reauth=True)
        params: Dict[str, str] = {
            "response_type": "code",
            "client_id": self.app_key,
            "redirect_uri": self.callback_url,
        }
        if state:
            params["state"] = str(state)
        return f"{self.oauth_base_url}/authorize?{urlencode(params)}"

    def exchange_authorization_code(self, code_or_url: str, *, callback_url: Optional[str] = None) -> SchwabTokenState:
        code = parse_authorization_code(code_or_url)
        redirect_uri = str(callback_url or self.callback_url).strip()
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        with self._lock:
            with self._storage_lock() as cur:
                new_state = self._request_token(payload, is_new_refresh=True)
                self._persist_state(new_state, cur)
            self._state = new_state
            return new_state

    def set_token_state(self, state: SchwabTokenState, *, persist: bool = True) -> None:
        with self._lock:
            if persist:
                with self._storage_lock() as cur:
                    self._persist_state(state, cur)
            self._state = state

    def get_valid_access_token(self, *, force_refresh: bool = False, rejected_token: str = "") -> str:
        with self._lock:
            if not force_refresh and self._state.access_valid(margin_sec=self._refresh_margin_sec):
                return self._state.access_token
            with self._storage_lock() as cur:
                self._reload_state(cur)
                # A concurrent worker may already have replaced the rejected token.
                if not force_refresh or (rejected_token and self._state.access_token != rejected_token):
                    if self._state.access_valid(margin_sec=self._refresh_margin_sec):
                        return self._state.access_token
                if self._state.refresh_expired():
                    raise SchwabAuthError(
                        "Schwab refresh token is missing or expired; operator re-authorization required",
                        needs_reauth=True,
                    )
                refreshed = self._request_token(
                    {"grant_type": "refresh_token", "refresh_token": self._state.refresh_token},
                    is_new_refresh=False,
                )
                refreshed.refresh_token = refreshed.refresh_token or self._state.refresh_token
                # Refresh-token rotation must not extend the original authorization.
                deadline = self._state.refresh_expires_at
                if deadline > 0:
                    refreshed.refresh_expires_at = min(deadline, refreshed.refresh_expires_at or deadline)
                self._persist_state(refreshed, cur)
            # Publish only after the durable write and transaction commit succeed.
            self._state = refreshed
            return refreshed.access_token

    def force_refresh(self) -> SchwabTokenState:
        with self._lock:
            self.get_valid_access_token(force_refresh=True)
            return self._state

    def _reload_state(self, cur=None) -> None:
        loaded = self._load_persisted_state(cur)
        if loaded is not None and loaded.updated_at >= self._state.updated_at:
            self._state = loaded
        if not self._bootstrap_loaded:
            self._apply_env_bootstrap()
            self._bootstrap_loaded = True

    def status(self) -> Dict[str, Any]:
        with self._lock:
            self._reload_state()
            now = time.time()
            access_ttl = max(0, int(self._state.expires_at - now)) if self._state.expires_at > 0 else 0
            refresh_ttl = (
                max(0, int(self._state.refresh_expires_at - now))
                if self._state.refresh_expires_at > 0
                else (None if self._state.refresh_token else 0)
            )
            needs_reauth = not self.configured or not self._state.refresh_token or self._state.refresh_expired(now=now)
            return {
                "configured": self.configured,
                "storage_backend": self.storage_mode,
                "has_access_token": bool(self._state.access_token),
                "has_refresh_token": bool(self._state.refresh_token),
                "access_token_valid": self._state.access_valid(now=now, margin_sec=0),
                "access_expires_at": int(self._state.expires_at) if self._state.expires_at > 0 else None,
                "access_expires_in_seconds": access_ttl,
                "refresh_expires_at": int(self._state.refresh_expires_at) if self._state.refresh_expires_at > 0 else None,
                "refresh_expires_in_seconds": refresh_ttl,
                "needs_reauth": needs_reauth,
                "callback_url": self.callback_url,
            }

    def _apply_env_bootstrap(self) -> None:
        if self._state.refresh_token or self._state.access_token:
            return
        env_refresh = SchwabMarketDataConfig.REFRESH_TOKEN
        env_access = SchwabMarketDataConfig.ACCESS_TOKEN
        if env_refresh or env_access:
            now = time.time()
            self._state = SchwabTokenState(
                access_token=env_access,
                refresh_token=env_refresh,
                expires_at=(now + _DEFAULT_ACCESS_TTL_SEC) if env_access else 0.0,
                refresh_expires_at=0.0,
                updated_at=now,
            )

    @contextmanager
    def _storage_lock(self):
        """Serialize exchanges and refreshes, including creation of the first row."""
        mode = self.storage_mode
        if mode == "memory":
            yield None
            return
        try:
            if mode == "file":
                if not self.token_path:
                    raise SchwabAuthError("Schwab file storage requires SCHWAB_TOKEN_PATH", status_code=503)
                Path(self.token_path).parent.mkdir(parents=True, exist_ok=True)
                with FileLock(f"{self.token_path}.lock", timeout=max(5.0, self.timeout)):
                    yield None
                return

            from app.utils.db import get_db_connection

            with get_db_connection() as db:
                cur = db.cursor()
                try:
                    cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (7429, 1))
                    yield cur
                    db.commit()
                finally:
                    cur.close()
        except SchwabAuthError:
            raise
        except Exception as exc:
            raise SchwabAuthError("Schwab token storage unavailable", status_code=503) from exc

    def _request_token(self, form_data: Dict[str, str], *, is_new_refresh: bool) -> SchwabTokenState:
        headers = {
            "Authorization": self._basic_auth_header(),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        url = f"{self.oauth_base_url}/token"
        try:
            resp = self._session.post(url, headers=headers, data=form_data, timeout=self.timeout)
        except requests.Timeout as exc:
            raise SchwabAuthError("Schwab OAuth token request timed out", status_code=504) from exc
        except requests.RequestException as exc:
            raise SchwabAuthError(f"Schwab OAuth network error: {type(exc).__name__}", status_code=503) from exc

        if resp.status_code in (400, 401, 403):
            raise SchwabAuthError(
                "Schwab OAuth rejected token request; re-authorization may be required",
                status_code=401 if resp.status_code in (400, 401) else resp.status_code,
                needs_reauth=True,
            )
        if resp.status_code == 429:
            raise SchwabAuthError("Schwab OAuth rate limited (HTTP 429)", status_code=429)
        if resp.status_code >= 400:
            raise SchwabAuthError(f"Schwab OAuth HTTP error {resp.status_code}", status_code=resp.status_code)

        try:
            data = resp.json()
        except ValueError as exc:
            raise SchwabAuthError("Schwab OAuth returned invalid JSON", status_code=502) from exc

        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise SchwabAuthError("Schwab OAuth response missing access_token", status_code=502)

        now = time.time()
        expires_in = int(data.get("expires_in") or _DEFAULT_ACCESS_TTL_SEC)
        refresh_token = str(data.get("refresh_token") or "").strip()
        refresh_expires_in = int(data.get("refresh_token_expires_in") or _DEFAULT_REFRESH_TTL_SEC)
        if is_new_refresh and (not refresh_token or expires_in <= 0 or refresh_expires_in <= 0):
            raise SchwabAuthError("Incomplete Schwab authorization", status_code=502)
        refresh_expires_at = (now + refresh_expires_in) if (is_new_refresh or refresh_token) else 0.0
        return SchwabTokenState(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type=str(data.get("token_type") or "Bearer").strip(),
            scope=str(data.get("scope") or "").strip(),
            expires_at=now + max(60, expires_in),
            refresh_expires_at=refresh_expires_at,
            updated_at=now,
        )

    def _load_persisted_state(self, cur=None) -> Optional[SchwabTokenState]:
        if self.storage_mode == "memory":
            return None
        if self.storage_mode == "file":
            return self._load_file_state()
        if cur is not None:
            return self._read_db_row(cur)
        from app.utils.db import get_db_connection

        try:
            with get_db_connection() as db:
                cur = db.cursor()
                try:
                    return self._read_db_row(cur)
                finally:
                    cur.close()
        except Exception as exc:
            raise SchwabAuthError("Schwab token storage unavailable", status_code=503) from exc

    def _persist_state(self, state: SchwabTokenState, cur) -> None:
        if self.storage_mode == "file":
            self._save_file_state(state)
        elif self.storage_mode == "db":
            self._write_db_row(cur, state)

    @staticmethod
    def _write_db_row(cur, state: SchwabTokenState) -> None:
        encrypted = encrypt_credential_blob(json.dumps(state.to_dict()))
        cur.execute(
            """
            INSERT INTO qd_market_provider_tokens
                (provider, encrypted_blob, access_expires_at, refresh_expires_at, updated_at)
            VALUES
                (%s, %s, to_timestamp(%s), to_timestamp(%s), NOW())
            ON CONFLICT (provider)
            DO UPDATE SET
                encrypted_blob = EXCLUDED.encrypted_blob,
                access_expires_at = EXCLUDED.access_expires_at,
                refresh_expires_at = EXCLUDED.refresh_expires_at,
                updated_at = NOW()
            """,
            (
                _PROVIDER_KEY,
                encrypted,
                float(state.expires_at or 0.0),
                float(state.refresh_expires_at or 0.0),
            ),
        )

    @staticmethod
    def _read_db_row(cur) -> Optional[SchwabTokenState]:
        cur.execute("SELECT encrypted_blob FROM qd_market_provider_tokens WHERE provider = %s", (_PROVIDER_KEY,))
        row = cur.fetchone()
        if not row:
            return None
        return SchwabTokenState.from_dict(json.loads(decrypt_credential_blob(row["encrypted_blob"])))

    def _load_file_state(self) -> Optional[SchwabTokenState]:
        path = self.token_path
        if not path or not os.path.exists(path):
            return None
        try:
            raw_text = Path(path).read_text(encoding="utf-8").strip()
            if not raw_text:
                return None
            if path.endswith(".enc"):
                raw_text = decrypt_credential_blob(raw_text)
            parsed = json.loads(raw_text)
            return SchwabTokenState.from_dict(parsed) if isinstance(parsed, dict) else None
        except Exception as exc:
            raise SchwabAuthError("Schwab token storage unreadable", status_code=503) from exc

    def _save_file_state(self, state: SchwabTokenState) -> None:
        path = self.token_path
        if not path:
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.endswith(".enc"):
            content = encrypt_credential_blob(json.dumps(state.to_dict()))
        else:
            content = json.dumps(state.to_dict(), indent=2, sort_keys=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete=False) as tmp:
            try:
                tmp.write(content)
                tmp.close()
                os.replace(tmp.name, target)
            finally:
                Path(tmp.name).unlink(missing_ok=True)


_singleton_lock = threading.Lock()
_singleton_manager: Optional[SchwabTokenManager] = None


def get_schwab_token_manager() -> SchwabTokenManager:
    global _singleton_manager
    with _singleton_lock:
        if _singleton_manager is None:
            _singleton_manager = SchwabTokenManager()
        return _singleton_manager


def reset_schwab_token_manager() -> None:
    global _singleton_manager
    with _singleton_lock:
        _singleton_manager = None
